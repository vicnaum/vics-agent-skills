"""Invented deliveries and sessions only."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers import build_session
from lib.chain import load_session, save_session
from lib.fork import fork_session
from lib.strip_mail import strip_mail

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "stripper.py"
HEADER = "📨 agent-chat (reader):\n"
STOP = "Stop hook feedback:\n"
PEER = {"kind": "peer"}


def line(i, name="writer"):
    return f"[#test] [2026-01-01 00:0{i}] {name} → you: report {i} " + "x" * 800


def cli(path, *args):
    return json.loads(subprocess.check_output([sys.executable, SCRIPT, "strip-all", path,
                                               "--json", "--new-fork", *args]))


class MailTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        session, info = build_session([
            ("user", "start"),
            ("assistant", [dict(type="thinking", thinking="a thought", signature="abc"),
                           dict(type="tool_use", name="Bash", id="send",
                                input={"command": 'agent-chat send --to writer "thanks"'})]),
            ("user", [dict(type="tool_result", tool_use_id="send", content="ok")]),
            ("user", HEADER + "\n".join(line(i) for i in range(6))),
            ("assistant", "done"),
        ])
        self.addCleanup(session.unlink)
        self.path = Path(folder.name) / (info["session_id"] + ".jsonl")
        self.records = load_session(session)
        self.records[3]["origin"] = PEER
        self.records[-1]["timestamp"] = "2026-01-02T00:00:00Z"
        save_session(self.path, self.records, create_backup=False)

    def test_preview_fork_recovery_second_slim(self):
        agents = self.path.with_suffix(".json")
        agents.write_text(json.dumps({"writer": {"task": "audit", "state": "running"}}))
        flags = ["--mail-agents", agents]
        preview = cli(self.path, "--dry-run", "--preview-min-chars", "20", *flags)
        self.assertEqual(preview["mail"]["count"], 6)
        self.assertEqual(preview["tokens_after"], cli(self.path)["tokens_after"])
        first = cli(self.path, "--mail", *flags)
        self.assertEqual(preview["tokens_after"] - preview["mail"]["tokens_saved"], first["tokens_after"])
        fork = Path(first["path"])
        content = load_session(fork)[3]["message"]["content"][0]["text"]
        self.assertEqual(content.count("[mail from writer"), 3)
        self.assertIn("writer | 6 / 1", content)
        self.assertIn("audit | running", content)
        self.assertIn(line(3), content)
        ident = self.records[3]["uuid"][:8] + "-2"
        self.assertIn("removed: id " + ident, content)
        second = Path(cli(fork, "--mail", "--mail-keep-each", "2", *flags)["path"])
        content2 = load_session(second)[3]["message"]["content"][0]["text"]
        self.assertEqual(content2.count("[mail from writer"), 4)
        self.assertEqual(content2.count("<agent-mail-summary>"), 1)
        self.assertIn("writer | 6 / 1", content2)
        self.assertIn("removed: id " + ident, content2)
        subprocess.check_call([sys.executable, SCRIPT, "verify", second])
        self.assertEqual(subprocess.check_output([sys.executable, SCRIPT, "show-mail", second, ident],
                                                 text=True).strip(), line(1))

    def test_human_typed_and_queued_untouched(self):
        r = self.records[3]
        text = STOP + HEADER + line(1)
        for origin in (None, {"kind": "human"}):
            r.update(type="user", message={"content": text}, origin=origin)
            before = json.dumps(self.records)
            self.assertFalse(strip_mail(self.records, self.path, each=0)[1])
            self.assertEqual(json.dumps(self.records), before)
            r.update(type="attachment", attachment=dict(type="queued_command", prompt=text, origin=origin))
            before = json.dumps(self.records)
            self.assertFalse(strip_mail(self.records, self.path, each=0)[1])
            self.assertEqual(json.dumps(self.records), before)

    def test_explicit_human_sources_override_meta(self):
        r = self.records[3]
        for source in ("typed", "queued"):
            r.update(promptSource=source, isMeta=True, message=dict(content=STOP + HEADER + line(1)))
            self.assertFalse(strip_mail(self.records, self.path, each=0)[1])

    def test_hooks_and_mirrors(self):
        r = self.records[3]
        text = HEADER + line(1)
        for a in (dict(type="hook_additional_context", content=["foreign", text, "other"]),
                  dict(type="hook_blocking_error", blockingError={"blockingError": text}),
                  dict(type="queued_command", prompt=text, origin=PEER)):
            r.update(type="attachment", attachment=a, rendered=[dict(content="prefix " + text + " suffix")])
            r.pop("message", None)
            r.pop("origin", None)
            self.assertTrue(strip_mail(self.records, self.path, each=0)[1])
            self.assertNotIn(line(1), str(r))
            self.assertIn("prefix ", str(r))
            self.assertIn(" suffix", str(r))
            if "content" in a:
                self.assertEqual(a["content"][::2], ["foreign", "other"])

    def test_stop_recent_ping_and_no_mail(self):
        r = self.records[3]
        r.pop("origin")
        r.update(isMeta=True, message={"content": STOP + HEADER + line(0)})
        self.assertFalse(strip_mail(self.records, self.path, hours=25, each=0)[1])
        self.assertTrue(strip_mail(self.records, self.path, each=0)[1])
        r.update(origin=PEER, message={"content": "[agent-chat keepalive] check"})
        strip_mail(self.records, self.path)
        self.assertEqual(r["message"]["content"], "[automatic ping]")
        r.update(message={"content": "ordinary"})
        save_session(self.path, self.records, create_backup=False)
        self.assertEqual(cli(self.path, "--dry-run")["tokens_after"],
                         cli(self.path, "--mail", "--dry-run")["tokens_after"])

    def test_no_mail_identical_fork_bytes(self):
        import argparse
        from unittest.mock import patch
        import stripper

        self.records[3]["message"] = {"content": "ordinary"}
        save_session(self.path, self.records, create_backup=False)
        # Fix the fork identity, timestamp and title, the three independent
        # differences between forks of the same original.
        def fixed_fork(path, **kw):
            return fork_session(path, new_session_id="11111111-2222-4333-8444-555555555555",
                                operation=kw["operation"], custom_title="fixture", at="2026-01-03T00:00:00Z")

        def run(mail):
            with patch.object(stripper, "fork_session", fixed_fork):
                args = argparse.Namespace(session=str(self.path), new_fork=True, dry_run=False, mail=mail,
                                          from_pos=None, to_pos=None, tools=None, only_inputs=False,
                                          only_results=False, keep_last_lines=None, mail_keep_hours=6,
                                          mail_keep_each=3, mail_agents=None)
                stripper.cmd_strip_all(args)
                result = Path(args.session).read_bytes()
                Path(args.session).unlink()
                return result
        self.assertEqual(run(True), run(False))

    def test_table_cap_and_exact_excerpts(self):
        self.records[3]["message"]["content"] = HEADER + "\n".join(line(0, f"peer{i}") for i in range(17))
        strip_mail(self.records, self.path, each=0, agents={"peer0": {"task": "z"*130, "state": "running"}})
        table = self.records[3]["message"]["content"].split("<agent-mail-summary>")[1]
        self.assertIn("and 2 more", table)
        self.assertIn("report 0 " + "x"*81 + " | " + "z"*120 + " | running", table)
        self.assertNotIn("peer15", table)

    def test_stop_pair_and_watchdog_do_not_change_counts_on_repeat(self):
        feedback, attachment = self.records[2:4]
        text = HEADER + line(1, "watchdog") + "\n" + line(2) + "\n" + line(3)
        feedback.update(isMeta=True, message=dict(content=STOP + text))
        attachment.update(type="attachment", attachment=dict(type="hook_blocking_error",
                                                            blockingError=dict(blockingError=text)))
        attachment.pop("message")
        attachment.pop("origin")
        stats, changed, _ = strip_mail(self.records, self.path, each=1)
        self.assertTrue(changed)
        self.assertEqual(stats["count"], 3)
        self.assertIn("[automatic ping]", str(feedback))
        self.assertIn("writer | 2 / 1", str(attachment))
        self.assertFalse(strip_mail(self.records, self.path, each=1)[1])

    def test_side_branch_and_retention_by_sender(self):
        r = self.records[3]
        text = HEADER + line(0, "visitor") + "\n" + line(1) + "\n" + line(2)
        r["message"]["content"] = text
        off = dict(r, uuid="unrelated", isSidechain=True, message=dict(content=text))
        self.records.insert(4, off)
        strip_mail(self.records, self.path, each=1)
        self.assertEqual(off["message"]["content"], text)
        self.assertIn(line(0, "visitor"), r["message"]["content"])
        self.assertNotIn(line(1), r["message"]["content"])
        self.assertIn(line(2), r["message"]["content"])

    def test_inbox_envelope_only_drops_when_batch_is_fully_removed(self):
        r = self.records[3]
        r["message"]["content"] = ("Another Claude session sent a message:\n" + HEADER + line(1)
                                   + "\n\nThis came from another Claude session. Example warning.")
        strip_mail(self.records, self.path, each=0)
        content = r["message"]["content"]
        self.assertTrue(content.startswith("[mail from writer,"))
        self.assertNotIn("Example warning.", content)
        self.assertIn("report 1", content)

    def test_zero_retention_keeps_the_last_excerpt_over_two_forks(self):
        flags = ["--mail", "--mail-keep-each", "0"]
        first = Path(cli(self.path, *flags)["path"])
        second = Path(cli(first, *flags)["path"])
        self.assertIn("report 5", second.read_text())
        self.assertIn("writer | 6 / 1", second.read_text())

    def test_restored_send_and_mixed_result_are_counted_edited_and_recoverable(self):
        prompt, call, result, inbox, last = self.records
        call["message"]["id"] = "parallel"
        sibling = dict(call, uuid="aaaaaaaa-0000-4000-8000-000000000001",
                       message=dict(call["message"], content=[
                           dict(type="tool_use", name="Bash", id="parallel-send",
                                input={"command": "agent-chat send --to writer thanks"})]))
        text = HEADER + line(0)
        restored = dict(result, uuid="bbbbbbbb-0000-4000-8000-000000000002",
                        parentUuid=sibling["uuid"], message=dict(role="user", content=[
                            dict(type="tool_result", tool_use_id="parallel-send", content="ok"),
                            dict(type="text", text="other feedback"),
                            dict(type="text", text=text, origin=PEER),
                            dict(type="text", text=STOP + text, origin={"kind": "human"})]))
        save_session(self.path, [prompt, call, sibling, restored, result, inbox, last], create_backup=False)
        preview = cli(self.path, "--dry-run", "--preview-min-chars", "10")
        self.assertEqual(preview["mail"]["count"], 7)
        fork = cli(self.path, "--mail")
        self.assertEqual(fork["tokens_after"], preview["tokens_after"] - preview["mail"]["tokens_saved"])
        records = load_session(fork["path"])
        blocks = records[3]["message"]["content"]
        self.assertEqual(blocks[0]["tool_use_id"], "parallel-send")
        self.assertEqual(blocks[1]["text"], "other feedback")
        self.assertIn("removed: id bbbbbbbb-1", blocks[2]["text"])
        self.assertEqual(blocks[3]["text"], STOP + text)
        self.assertIn("writer | 7 / 2", str(records[5]))
        self.assertEqual(subprocess.check_output([sys.executable, SCRIPT, "show-mail", fork["path"],
                                                 "bbbbbbbb-1"], text=True).strip(), line(0))
        subprocess.check_call([sys.executable, SCRIPT, "verify", fork["path"]])
