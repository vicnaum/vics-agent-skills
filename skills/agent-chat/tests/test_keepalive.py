"""keepalive: the pure decision (ping / check / skip) and the transcript scan, on record shapes copied from real
Claude Code 2.1.332 transcripts (api-request send times, structured toolUseResult launches, peer prompts with
isMeta + turnOrigin, attachment notifications). Hermetic: temp files only; nothing is sent to any session.

Run: python3 -m unittest discover -s skills/agent-chat/tests -v
"""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import keepalive as ka  # noqa: E402

CFG = dict(ka.CFG, IDLE_CAP_H=0, CHECK_AFTER_H=10)


def d(**kw):
    base = dict(status="idle", age_min=50, ctx=500_000, stripped=False, pending={"work"}, idle_h=1.0, cfg=CFG)
    base.update(kw)
    return ka.decide(**base)


class Decide(unittest.TestCase):
    def test_hold_cannot_cross_accounts(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, SESS_DIR=root):
            sid = "held"
            now = time.time()
            state = Path(root)
            (state / "launched.json").write_text(json.dumps({sid: {"account_history": [{"at": now - 60}]}}))
            with patch.object(ka, "transcript_path", return_value="held.jsonl"), patch.object(
                    ka, "scan_transcript", return_value={"req_sent": now - 2700}):
                self.assertEqual(ka.evaluate(dict(sessionId=sid, status="idle", _proc_start=now - 60),
                                             {sid: now + 600})[0], "skip")
            self.assertTrue(ka.account_cache_ready(sid, now))
            (state / "claude-transfers").mkdir()
            (state / "claude-transfers" / sid).touch()
            self.assertFalse(ka.account_cache_ready(sid, now))

    def test_pings_pending_in_window(self):
        self.assertEqual(d(), ("ping", "work"))

    def test_never_busy_or_waiting(self):
        self.assertEqual(d(status="busy")[0], "skip")
        self.assertEqual(d(status="waiting")[0], "skip")

    def test_shell_status_counts_as_idle(self):
        self.assertEqual(d(status="shell")[0], "ping")

    def test_window_edges(self):
        self.assertEqual(d(age_min=30)[0], "skip")
        self.assertEqual(d(age_min=58)[0], "skip")
        self.assertEqual(d(age_min=45)[0], "ping")
        self.assertEqual(d(age_min=56)[0], "ping")

    def test_stripped_small_or_stale_process(self):
        self.assertEqual(d(stripped=True)[0], "skip")
        self.assertEqual(d(ctx=20_000)[0], "skip")
        self.assertEqual(d(fresh=False)[0], "skip")                      # restart / in-place strip
        # a session Victor holds warm keeps being pinged after a plain restart (API-side cache, same prefix)...
        self.assertEqual(d(fresh=False, hold=time.time() + 3600)[0], "ping")
        # ...but never after an in-place strip, which changes the prefix
        self.assertEqual(d(fresh=False, stripped=True, hold=time.time() + 3600)[0], "skip")

    def test_round2_guards(self):
        self.assertEqual(d(exact=False)[0], "skip")          # send time not proven by an api-request record
        self.assertEqual(d(in_flight=True)[0], "skip")       # a newer request is already out
        self.assertEqual(d(cmd_after=True)[0], "skip")       # /model etc. after the last request
        self.assertEqual(d(unacked=True)[0], "skip")         # last ping got no answer
        self.assertEqual(d(holders=2)[0], "skip")            # two live processes claim the session

    def test_nothing_pending(self):
        self.assertEqual(d(pending=set())[0], "skip")
        self.assertEqual(d(pending=set(), cfg=dict(CFG, IDLE_CAP_H=6))[0], "ping")
        self.assertEqual(d(pending=set(), idle_h=7, cfg=dict(CFG, IDLE_CAP_H=6))[0], "skip")

    def test_check_after_long_wait_then_stop(self):
        self.assertEqual(d(idle_h=9.9)[0], "ping")
        self.assertEqual(d(idle_h=10.5)[0], "check")
        self.assertEqual(d(idle_h=10.5, checked=True)[0], "skip")
        self.assertEqual(d(pending={"coordination"}, idle_h=11)[0], "check")

    def test_victors_hold_overrides(self):
        now = time.time()
        self.assertEqual(d(pending=set(), hold=now + 3600, now=now)[0], "ping")
        self.assertEqual(d(reply="stop", hold=now + 3600, now=now)[0], "ping")
        self.assertEqual(d(idle_h=30, checked=True, hold=now + 3600, now=now)[0], "ping")
        self.assertEqual(d(pending=set(), hold=now - 1, now=now)[0], "skip")
        self.assertEqual(d(age_min=70, hold=now + 3600, now=now)[0], "skip")

    def test_session_answers(self):
        now = time.time()
        self.assertEqual(d(reply="stop")[0], "skip")
        self.assertEqual(d(idle_h=14, checked=True, reply=now + 3600, now=now)[0], "ping")
        self.assertEqual(d(idle_h=14, checked=True, reply=now - 60, now=now)[0], "skip")
        self.assertEqual(d(pending=set(), reply=now + 3600, now=now)[0], "ping")


# ---------- realistic record builders ----------

def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def api_req(t, rid):
    return {"type": "api-request", "id": rid, "timestamp": iso(t), "querySource": "repl_main_thread"}


def asst(t, ctx=400_000, ref=None, text=None, **extra):
    content = [{"type": "text", "text": text}] if text else []
    r = {"type": "assistant", "timestamp": iso(t), "requestRef": ref, "message": {
        "id": f"m{t}", "model": "claude-opus-5-5", "content": content,
        "usage": {"input_tokens": 2, "cache_read_input_tokens": ctx - 2, "cache_creation_input_tokens": 0}}}
    r.update(extra)
    return r


def user(t, text):
    return {"type": "user", "timestamp": iso(t), "message": {"role": "user", "content": text}}


def peer(t, text):  # how inbox messages (keep-alive pings, agent-chat DMs) are recorded
    return {"type": "user", "timestamp": iso(t), "isMeta": True, "turnOrigin": "peer", "promptSource": "system",
            "message": {"role": "user", "content": "Another Claude session sent a message:\n" + text}}


def meta(t, text):
    return {"type": "user", "timestamp": iso(t), "isMeta": True, "message": {"role": "user", "content": text}}


def call(t, tid, name, desc):
    return {"type": "assistant", "timestamp": iso(t), "message": {"id": f"c{tid}", "model": "claude-opus-5-5",
            "content": [{"type": "tool_use", "id": tid, "name": name, "input": {"description": desc}}]}}


def result(t, tid, text, tur=None):
    r = {"type": "user", "timestamp": iso(t), "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text}]}}
    if tur is not None:
        r["toolUseResult"] = tur
    return r


def notif_attachment(t, ids, status="completed"):
    tags = "".join(f"<task-id>{i}</task-id>" for i in ids)
    return {"type": "attachment", "timestamp": iso(t),
            "attachment": {"type": "queued_command", "prompt": f"<task-notification>\n{tags}\n<status>{status}</status>"}}


class Scan(unittest.TestCase):
    def write(self, recs):
        f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        for r in recs:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def scan(self, recs, proc_start=0, **kw):
        return ka.scan_transcript(self.write(recs), proc_start, **kw)

    def test_send_time_from_api_request(self):
        now = time.time()
        # prompt 58 min ago, a late attachment, request sent 55 min ago, long generation answered 47 min ago
        f = self.scan([user(now - 58 * 60, "long task"), meta(now - 30 * 60, "<late hook context>"),
                       api_req(now - 55 * 60, "r1"), asst(now - 47 * 60, ref="r1")])
        self.assertAlmostEqual(f["age_min"], 55, delta=0.5)

    def test_send_time_fallback_overstates(self):
        now = time.time()
        # no api-request record: the newest earlier user record bounds the send from below (age >= truth)
        f = self.scan([user(now - 58 * 60, "go"), asst(now - 47 * 60, ref="missing")])
        self.assertAlmostEqual(f["age_min"], 58, delta=0.5)
        self.assertFalse(f["exact"])                        # and decide() refuses to ping on it

    def test_in_flight_and_slash_command(self):
        now = time.time()
        base = [user(now - 50 * 60, "go"), api_req(now - 50 * 60, "r1"), asst(now - 49 * 60, ref="r1")]
        f = self.scan(base + [api_req(now - 60, "r2")])     # dispatched, no response yet
        self.assertTrue(f["in_flight"])
        f = self.scan(base + [user(now - 120, "<command-name>/model</command-name>\n<command-args>opus</command-args>")])
        self.assertTrue(f["cmd_after"])
        self.assertFalse(self.scan(base)["cmd_after"] or self.scan(base)["in_flight"])

    def test_in_flight_by_id_and_command_cleared_only_by_later_dispatch(self):
        now = time.time()
        base = [user(now - 50 * 60, "go"), api_req(now - 50 * 60, "r1")]
        # a second dispatch only 0.5 s later, no response yet: still in flight
        f = self.scan(base + [asst(now - 49 * 60, ref="r1"), api_req(now - 50 * 60 + 0.5, "r2")])
        self.assertTrue(f["in_flight"])
        # /model after r1 was dispatched; a late block of the OLD request r1 must not clear it
        f = self.scan(base + [user(now - 49.5 * 60, "<command-name>/model</command-name>"),
                              asst(now - 49 * 60, ref="r1")])
        self.assertTrue(f["cmd_after"])
        f = self.scan(base + [user(now - 49.5 * 60, "<command-name>/model</command-name>"),
                              api_req(now - 48 * 60, "r3"), asst(now - 47 * 60, ref="r3")])
        self.assertFalse(f["cmd_after"])

    def test_completion_queued_before_revival_does_not_retire_it(self):
        now = time.time()
        old = "<task-notification>\n<task-id>a2</task-id>\n<status>completed</status>\n<result>r1</result>"
        recs = [call(now - 9000, "t1", "Agent", "audit"),
                result(now - 8990, "t1", "launched", {"agentId": "a2", "status": "async_launched"}),
                {"type": "queue-operation", "timestamp": iso(now - 8000), "operation": "enqueue", "content": old},
                call(now - 7000, "t2", "SendMessage", "more"),
                result(now - 6990, "t2", "Resuming agent a2", {"resumedAgentId": "a2"}),
                # first DELIVERY of the old completion happens only after the revival
                {"type": "attachment", "timestamp": iso(now - 6800), "attachment": {"type": "queued", "prompt": old}},
                api_req(now - 3010, "r1"), asst(now - 3000, ref="r1")]
        self.assertEqual(set(self.scan(recs)["pending_tasks"]), {"a2"})

    def test_unanswered_ping_beats_extension(self):
        self.assertEqual(d(unacked=True, reply=time.time() + 3600)[0], "skip")

    def test_unanswered_ping(self):
        now = time.time()
        base = [user(now - 3 * 3600, "real"), api_req(now - 3 * 3600, "r0"), asst(now - 3 * 3600 + 60, ref="r0"),
                peer(now - 3600, f"{ka.MARKER} ping"), api_req(now - 3600, "r1")]
        self.assertTrue(self.scan(base + [asst(now - 3550, ref="r1", text="Sure, I'll keep waiting.")])["unacked"])
        self.assertFalse(self.scan(base + [asst(now - 3550, ref="r1", text="ok")])["unacked"])

    def test_notification_repeated_as_attachment_applies_once(self):
        now = time.time()
        old = ("<task-notification>\n<task-id>a2</task-id>\n<status>completed</status>\n"
               "<result>first \"report\"</result>")
        new = old.replace("first", "second")
        recs = [call(now - 9000, "t1", "Agent", "audit"),
                result(now - 8990, "t1", "launched", {"agentId": "a2", "status": "async_launched"}),
                peer(now - 8000, old),                                            # first completion
                call(now - 7000, "t2", "SendMessage", "more"),
                result(now - 6990, "t2", "Resuming agent a2", {"resumedAgentId": "a2"}),
                {"type": "queue-operation", "timestamp": iso(now - 6900), "operation": "remove", "content": old},
                {"type": "attachment", "timestamp": iso(now - 6800), "attachment": {"type": "queued", "prompt": old}},
                api_req(now - 3010, "r1"), asst(now - 3000, ref="r1")]
        self.assertEqual(set(self.scan(recs)["pending_tasks"]), {"a2"})           # still running after revival
        f = self.scan(recs + [peer(now - 2000, new)])                            # its NEW completion
        self.assertEqual(f["pending_tasks"], {})

    def test_launches_completions_revival_stop(self):
        now = time.time()
        f = self.scan([
            user(now - 7200, "go"),
            call(now - 7150, "t1", "Bash", "build trainer 8"),
            result(now - 7100, "t1", "Command running in background with ID: b1", {"backgroundTaskId": "b1"}),
            call(now - 7050, "t2", "Agent", "Audit UI"),
            result(now - 7000, "t2", "Async agent launched", {"agentId": "a2", "status": "async_launched"}),
            call(now - 6990, "t3", "Monitor", "watch log"),
            result(now - 6980, "t3", "Monitor started", {"taskId": "m3", "timeoutMs": 1800000, "persistent": False}),
            call(now - 6970, "t4", "Workflow", "review"),
            result(now - 6960, "t4", "launched", {"taskId": "w4", "status": "async_launched", "runId": "wf_x"}),
            call(now - 6950, "t5", "Bash", "timed out, auto-backgrounded"),
            result(now - 6940, "t5", "...", {"backgroundTaskId": "b5", "timedOutAfterMs": 120000}),
            notif_attachment(now - 6000, ["b1", "a2"]),
            peer(now - 5950, "<task-notification><task-id>m3</task-id><summary>Monitor event: x</summary>"
                             "<event>line</event>"),                        # progress, not terminal
            call(now - 5900, "t6", "TaskStop", "stop"),
            result(now - 5890, "t6", "Successfully stopped task: b5", {"task_id": "b5", "message": "Successfully stopped task: b5"}),
            call(now - 5800, "t7", "SendMessage", "follow-up"),
            result(now - 5790, "t7", "Resuming agent a2", {"resumedAgentId": "a2", "success": True}),
            api_req(now - 3010, "r1"), asst(now - 3000, ref="r1"),
        ])
        self.assertEqual(set(f["pending_tasks"]), {"a2", "m3", "w4"})
        self.assertEqual(f["pending_tasks"]["w4"], 'Workflow "review"')

    def test_command_that_fails_before_its_launch_is_logged_is_finished(self):
        now = time.time()
        end = ("<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>t1</tool-use-id>\n"
               "<status>failed</status>\n</task-notification>")
        launch = result(now - 7100, "t1", "Command running in background with ID: b1", {"backgroundTaskId": "b1"})
        queued = {"type": "queue-operation", "timestamp": iso(now - 7100.08), "operation": "enqueue", "content": end}
        shown = {"type": "attachment", "timestamp": iso(now - 7100.08),
                 "attachment": {"type": "queued_command", "prompt": end}}
        tail = [api_req(now - 3010, "r1"), asst(now - 3000, ref="r1")]
        first = call(now - 7150, "t1", "Bash", "upload")
        self.assertEqual(self.scan([first, queued, launch, shown, *tail])["pending_tasks"], {})
        self.assertEqual(self.scan([first, queued, shown, launch, *tail])["pending_tasks"], {})
        other = {**shown, "attachment": {"type": "queued_command", "prompt": end.replace(">t1<", ">t0<")}}
        self.assertEqual(set(self.scan([first, launch, other, *tail])["pending_tasks"]), {"b1"})   # another call's end

    def test_quoted_launches_and_notifications_are_ignored(self):
        now = time.time()
        f = self.scan([
            call(now - 4000, "f1", "Bash", "grep transcripts"),
            result(now - 3990, "f1", "Command running in background with ID: bX\nagentId: aY\n"
                                     "<task-notification><task-id>b1</task-id><status>completed</status>",
                   {"stdout": "...", "interrupted": False}),           # foreground: no backgroundTaskId
            call(now - 3980, "f2", "Bash", "real bg"),
            result(now - 3970, "f2", "Command running in background with ID: b1", {"backgroundTaskId": "b1"}),
            call(now - 3960, "f3", "Bash", "print a fake completion"),
            result(now - 3950, "f3", "<task-notification><task-id>b1</task-id><status>completed</status>",
                   {"stdout": "..."}),
            api_req(now - 3010, "r1"), asst(now - 3000, ref="r1"),
        ])
        self.assertEqual(set(f["pending_tasks"]), {"b1"})

    def test_launches_before_process_start_ignored(self):
        now = time.time()
        f = self.scan([call(now - 9010, "t", "Bash", "old"),
                       result(now - 9000, "t", "bg", {"backgroundTaskId": "bOLD"}),
                       api_req(now - 3010, "r1"), asst(now - 3000, ref="r1")], proc_start=now - 5000)
        self.assertEqual(f["pending_tasks"], {})
        self.assertTrue(f["fresh"])

    def test_not_fresh_after_restart(self):
        now = time.time()
        f = self.scan([api_req(now - 3010, "r1"), asst(now - 3000, ref="r1")], proc_start=now - 600)
        self.assertFalse(f["fresh"])

    def test_peer_ping_turns_do_not_reset_idle_time(self):
        now = time.time()
        f = self.scan([user(now - 4 * 3600, "real work"), asst(now - 4 * 3600 + 60),
                       peer(now - 3600, ka.MARKER + " keep-alive"), meta(now - 3599, "<hook context>"),
                       api_req(now - 3598, "r9"), asst(now - 3540, ref="r9", text="ok")])
        self.assertAlmostEqual(f["idle_h"], 4, delta=0.1)
        self.assertIsNone(f["reply"])
        self.assertFalse(f["checked"])

    def test_check_extension_survives_later_ok(self):
        now = time.time()
        f = self.scan([user(now - 12 * 3600, "real work"), asst(now - 12 * 3600 + 60),
                       peer(now - 7200, f"{ka.MARKER} {ka.CHECK_TAG} you have been idle"),
                       asst(now - 7100, text="Still building.\nKEEPALIVE: 6h"),
                       peer(now - 3600, f"{ka.MARKER} keep-alive"), asst(now - 3550, text="ok")])
        self.assertTrue(f["checked"])
        self.assertAlmostEqual(f["reply"], now - 7100 + 6 * 3600, delta=5)

    def test_stop_answer_and_quoted_directive(self):
        now = time.time()
        base = [user(now - 3 * 3600, "real"), asst(now - 3 * 3600 + 60), peer(now - 3600, f"{ka.MARKER} ping")]
        self.assertEqual(self.scan(base + [asst(now - 3550, text="It finished.\nKEEPALIVE: stop")])["reply"], "stop")
        quoted = self.scan(base + [asst(now - 3550, text="I could say KEEPALIVE: stop but work is running. ok")])
        self.assertIsNone(quoted["reply"])

    def test_real_activity_clears_old_answers(self):
        now = time.time()
        f = self.scan([peer(now - 5 * 3600, f"{ka.MARKER} ping"), asst(now - 5 * 3600 + 30, text="KEEPALIVE: stop"),
                       peer(now - 3600, "<task-notification><task-id>x</task-id><status>completed</status>"),
                       asst(now - 3500)])
        self.assertIsNone(f["reply"])
        self.assertAlmostEqual(f["idle_h"], 3500 / 3600, delta=0.05)

    def test_stripped_last_record(self):
        now = time.time()
        self.assertTrue(self.scan([asst(now - 3000, strippedBy={"tool": "session-stripper"})])["stripped"])

    def test_advisor_iterations_use_last_executor_context(self):
        now = time.time()
        r = asst(now - 3000)
        r["message"]["usage"] = {"input_tokens": 4, "cache_read_input_tokens": 900_000,
                                 "cache_creation_input_tokens": 0, "iterations": [
                                     {"type": "message", "input_tokens": 2, "cache_read_input_tokens": 449_000,
                                      "cache_creation_input_tokens": 1000},
                                     {"type": "advisor_message", "input_tokens": 450_000},
                                     {"type": "message", "input_tokens": 2, "cache_read_input_tokens": 450_000,
                                      "cache_creation_input_tokens": 500}]}
        self.assertEqual(self.scan([r])["ctx"], 450_502)

    def test_tail_prepass_marks_partial(self):
        now = time.time()
        recs = [user(now - 9000, "x" * 5000)] * 50 + [api_req(now - 3010, "r1"), asst(now - 3000, ref="r1")]
        f = self.scan(recs, tail_bytes=10_000)
        self.assertTrue(f["partial"])
        self.assertAlmostEqual(f["age_min"], 50, delta=0.5)


class HeldPass(unittest.TestCase):
    sid = "test-held-session"
    sent_at = 1_800_000_000

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.cwd = root / "project"
        self.cc = root / "claude"
        self.sessions = self.cc / "sessions"
        self.sessions.mkdir(parents=True)
        chat = root / "agent-chat"
        chat.mkdir()
        self.log = chat / "keepalive.log"
        self.sent = chat / "keepalive-sent.json"
        holds = chat / "keepalive-holds.json"
        holds.write_text(json.dumps({self.sid: self.sent_at + 86_400}))
        (self.cc / "settings.json").write_text('{"crossSessionInbound":"accept"}')
        self.transcript = self.cc / "projects" / "project" / (self.sid + ".jsonl")
        self.transcript.parent.mkdir(parents=True)
        self.proc_start = self.sent_at - 10_000  # the worker was pre-spawned before it claimed the job
        self.start_patcher(patch.multiple(ka, CC=str(self.cc), BASE=str(chat), LOG=str(self.log),
                                         SENT=str(self.sent), LOCK=str(chat / "keepalive.lock"),
                                         KILL=str(chat / "keepalive.off"), HOLDS=str(holds)))
        self.start_patcher(patch.dict(ka.CFG, WINDOW_MIN=45, WINDOW_MAX=56, MIN_CTX=50_000, IDLE_CAP_H=0))
        self.start_patcher(patch.object(ka, "proc_start_epoch", return_value=self.proc_start))
        self.start_patcher(patch.object(sys, "argv", ["keepalive.py"]))
        self.send = self.start_patcher(patch.object(ka, "send_message"))
        self.record(1001)
        self.ping_reply(self.sent_at)

    def start_patcher(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def record(self, pid, **overrides):
        sock = self.cc / f"{pid}.sock"
        sock.touch()
        record = dict(pid=pid, sessionId=self.sid, kind="bg", jobId="job-held", status="idle",
                      cwd=str(self.cwd), messagingSocketPath=str(sock),
                      procStart=datetime.fromtimestamp(self.proc_start, timezone.utc).ctime())
        record.update(overrides)
        (self.sessions / f"{pid}.json").write_text(json.dumps(record))

    def ping_reply(self, sent_at):
        rid = f"ping-{sent_at}"
        reply = asst(sent_at + 16, ref=rid, text="ok")
        reply["message"]["stop_reason"] = "end_turn"
        records = [peer(sent_at - 1, ka.MARKER + " ping"),
                   {"type": "attachment", "timestamp": iso(sent_at - 0.5),
                    "attachment": {"type": "hook_success", "hookEvent": "UserPromptSubmit"}},
                   api_req(sent_at, rid), reply,
                   {"type": "system", "subtype": "stop_hook_summary", "timestamp": iso(sent_at + 19)},
                   {"type": "system", "subtype": "turn_duration", "timestamp": iso(sent_at + 20)}]
        with self.transcript.open("a") as f:
            for record in records:
                f.write(json.dumps(record) + "\n")

    def run_pass(self, age):
        with patch.object(ka.time, "time", return_value=self.sent_at + age * 60), \
                patch.object(ka, "keep_awake") as self.keep_awake:
            ka.main()

    def test_keeps_the_mac_awake_only_while_a_held_session_is_warm(self):
        self.run_pass(5)
        self.keep_awake.assert_called_once()
        self.run_pass(90)
        self.keep_awake.assert_not_called()
        with patch.object(ka, "load_holds", return_value={}):
            self.run_pass(5)
        self.keep_awake.assert_not_called()

    def read_log(self):
        return self.log.read_text() if self.log.exists() else ""

    def test_pings_again_after_completed_peer_reply_on_claimed_spare(self):
        (self.sessions / "1002.json").write_text('{"pid":1002,"kind":"bg"}')  # unclaimed spare
        self.sent.write_text(json.dumps({self.sid: self.sent_at - 46 * 60}))
        self.run_pass(47)
        self.assertIn("PING", self.read_log())
        self.assertEqual(json.loads(self.sent.read_text()), {self.sid: self.sent_at})

    def test_ignores_misnamed_record_claiming_the_same_worker(self):
        original = self.sessions / "1001.json"
        (self.sessions / "1002.json").write_bytes(original.read_bytes())
        self.run_pass(47)
        self.assertIn("PING", self.read_log())

    def test_freshness_uses_verified_process_start_within_timestamp_tolerance(self):
        recorded = datetime.fromtimestamp(self.sent_at + 1, timezone.utc).ctime()
        self.record(1001, procStart=recorded)
        with patch.object(ka, "proc_start_epoch", return_value=self.sent_at - 1):
            self.run_pass(47)
        self.assertIn("PING", self.read_log())

    def test_skip_with_independent_waiting_reason_is_logged_as_held(self):
        self.record(1001, status="shell")
        self.run_pass(60)
        log = self.read_log()
        self.assertIn("held: cache likely expired", log)
        self.assertNotIn("hold ignored", log)

    def test_logs_each_skip_reason_once_per_request_across_passes(self):
        self.run_pass(5)
        self.run_pass(10)
        self.run_pass(60)
        self.run_pass(65)
        self.ping_reply(self.sent_at + 66 * 60)
        self.run_pass(70)
        log = self.read_log()
        self.assertEqual(log.count("SKIP"), 3, log)
        self.assertEqual(log.count("cache warm"), 2, log)
        self.assertEqual(log.count("hold ignored: cache likely expired"), 1, log)
        self.send.assert_not_called()

    def test_logs_duplicate_holders_and_missing_holder(self):
        self.record(1002)
        self.run_pass(47)
        self.record(1003)
        self.run_pass(48)
        for path in self.sessions.iterdir():
            path.unlink()
        self.run_pass(49)
        self.run_pass(50)
        log = self.read_log()
        self.assertEqual(log.count("SKIP"), 2, log)
        self.assertIn("multiple live processes claim this session", log)
        self.assertIn("no live process holds this session", log)
        self.send.assert_not_called()

    def test_logs_recheck_skip_with_no_inbox_as_hold_ignored(self):
        # The first scan sees its verified socket. The second sees it gone.
        record = ka.session_record(str(self.sessions / "1001.json"))

        def recheck(path):
            Path(record["messagingSocketPath"]).unlink(missing_ok=True)
            return record

        with patch.object(ka, "live_sessions", return_value=[record]), patch.object(ka, "session_record", recheck):
            self.run_pass(47)
        self.run_pass(48)
        log = self.read_log()
        self.assertEqual(log.count("SKIP"), 1, log)
        self.assertIn("hold ignored: no live inbox socket", log)
        self.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
