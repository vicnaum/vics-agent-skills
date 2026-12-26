"""The newest exchanges stay exactly as they are: words, tool calls, results, reminders and mail."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import helpers  # noqa: E402,F401
from test_trim_lines import HUMAN, STRIPPER, session, text  # noqa: E402

from lib.chain import compute_active_chain_tokens, load_session, walk_active_chain  # noqa: E402
from lib.keep_range import kept_range  # noqa: E402

MAIL = "📨 agent-chat (lead):\n[#room] [2026-01-01 10:00] worker → you: " + "a long report " * 40


def turn(n):
    return [("user", f"Prompt {n}.", HUMAN),
            ("assistant", [{"type": "tool_use", "id": f"t{n}", "name": "Bash", "input": {"command": "x" * 900}}], {}),
            ("user", [{"type": "tool_result", "tool_use_id": f"t{n}", "content": "y" * 4000}], {}),
            ("attachment", {"type": "hook_additional_context", "content": [MAIL], "hookEvent": "PostToolUse"}, {}),
            ("assistant", text(f"Answer {n}.\nmore"), {})]


def run(*args):
    done = subprocess.run([sys.executable, str(STRIPPER), *map(str, args), "--json"], capture_output=True, text=True)
    data = json.loads(done.stdout)
    assert data["ok"], data
    return data


def bodies(path):
    return [(r.get("message") or {}).get("content") or r.get("attachment") for r in walk_active_chain(load_session(path))]


class KeepRange(unittest.TestCase):
    def setUp(self):
        self.path = session([r for n in range(1, 6) for r in turn(n)])
        self.before = bodies(self.path)

    def strip(self, *flags):
        data = run("strip-all", self.path, "--new-fork", "--mail", "--mail-keep-hours", 0, "--mail-keep-each", 0, *flags)
        return data, bodies(data["path"])

    def test_the_last_six_messages_stay_exactly(self):
        data, after = self.strip("--keep-messages", 6)
        self.assertEqual(after[-10:], self.before[-10:])
        self.assertNotIn("y" * 100, json.dumps(after[:-10]))
        self.assertNotIn("a long report " * 10, json.dumps(after[:-10]))
        self.assertEqual(data["kept"]["messages"], 6)

    def test_zero_strips_everything_as_before(self):
        self.assertEqual(self.strip()[1], self.strip("--keep-messages", 0)[1])

    def test_more_messages_than_there_are_keeps_all(self):
        self.assertEqual(self.strip("--keep-messages", 50)[1], self.before)

    def test_the_preview_counts_the_same_range(self):
        dry = run("strip-all", self.path, "--new-fork", "--dry-run", "--preview-min-chars", 4000, "--keep-messages", 6)
        real = run("strip-all", self.path, "--new-fork", "--keep-messages", 6)
        self.assertLessEqual(abs(dry["tokens_saved"] - real["tokens_saved"]), 5)
        self.assertEqual(dry["kept"]["messages"], 6)

    def test_the_users_own_words_about_agent_chat_are_a_prompt(self):
        path = session([("user", "[agent-chat] how do I turn this off?", HUMAN)] + turn(1)[1:])
        self.assertEqual(kept_range(load_session(path), 5)["messages"], 3)

    def test_slimming_again_counts_every_sent_mail_once(self):
        send = [{"type": "tool_use", "id": "s1", "name": "Bash", "input": {"command": "agent-chat send --to worker hello"}}]
        result = [{"type": "tool_result", "tool_use_id": "s1", "content": "ok"}]
        path = session([r for n in range(1, 4) for r in turn(n)] + [("user", "Tell it.", HUMAN), ("assistant", send, {}),
                       ("user", result, {}), ("assistant", text("Sent."), {})])
        for _ in range(3):
            path = Path(run("strip-all", path, "--new-fork", "--mail", "--mail-keep-hours", 0, "--mail-keep-each", 0,
                            "--keep-messages", 2)["path"])
            self.assertIn("worker | 3 / 1 |", json.dumps(bodies(path), ensure_ascii=False))

    def test_one_delivery_logged_on_both_sides_of_the_edge_stays_one(self):
        first = ("user", "Stop hook feedback:\n" + MAIL, {"isMeta": True})
        second = ("attachment", {"type": "hook_blocking_error", "hookEvent": "Stop", "blockingError": {"blockingError": MAIL}}, {})
        path = session(turn(1)[:3] + [first, ("user", "Go on.", HUMAN), second, ("assistant", text("Yes."), {})])
        for _ in range(2):
            path = Path(run("strip-all", path, "--new-fork", "--mail", "--mail-keep-hours", 0, "--mail-keep-each", 0,
                            "--keep-messages", 2)["path"])
            self.assertEqual(json.dumps(bodies(path), ensure_ascii=False).count("[#room]"), 2)

    def test_everyone_counts_but_not_tools_and_pings(self):
        peer = {"origin": {"kind": "peer"}}
        ping = ("user", "Another Claude session sent a message:\n📨 agent-chat (lead):\n[#room] [2026-01-01 10:00] watchdog → you: still there?", peer)
        path = session(turn(1) + [ping, ("assistant", text("ok"), {}), ping, ("assistant", text("ok"), {}),
                                  ("user", MAIL, peer), ("assistant", text("Noted: the worker is done."), {})])
        objects = load_session(path)
        self.assertEqual([kept_range(objects, n)["from_pos"] for n in range(1, 6)], [10, 9, 4, 3, 0])

    def test_a_ping_takes_one_answer_only_and_a_second_slim_agrees(self):
        peer = {"origin": {"kind": "peer"}}
        ping = ("user", "Another Claude session sent a message:\n📨 agent-chat (lead):\n[#room] [2026-01-01 10:00] watchdog → you: still there?", peer)
        path = session([("user", "Go on.", HUMAN), ping, ("assistant", text("ok"), {}), ("assistant", text("Now the long part. " * 9), {}),
                        ("assistant", text("Finished."), {})])
        for _ in range(2):
            self.assertEqual([kept_range(load_session(path), n)["from_pos"] for n in (1, 2, 3)], [4, 3, 0])
            path = Path(run("strip-all", path, "--new-fork", "--mail", "--keep-messages", 1)["path"])
        self.assertIn("[automatic ping]", json.dumps(bodies(path)))

    def test_no_message_at_all_keeps_all(self):
        peer = {"origin": {"kind": "peer"}}
        ping = ("user", "Another Claude session sent a message:\n📨 agent-chat (lead):\n[#room] [2026-01-01 10:00] watchdog → you: still there?", peer)
        path = session([ping] + turn(1)[1:3] + [("assistant", text("ok"), {})])
        before = bodies(path)
        self.assertEqual(bodies(run("strip-all", path, "--new-fork", "--mail", "--keep-messages", 200)["path"]), before)

    def test_two_messages_in_one_record_count_twice(self):
        both = MAIL + "\n[#room] [2026-01-01 10:05] writer → you: done"
        hook = ("attachment", {"type": "hook_additional_context", "content": [both], "hookEvent": "PostToolUse"}, {})
        path = session(turn(1)[:3] + [hook, ("assistant", text("One.") + text("Two."), {})])
        self.assertEqual([kept_range(load_session(path), n)["from_pos"] for n in (1, 2, 3, 4, 5)], [4, 4, 3, 3, 0])

    def test_the_edge_never_cuts_a_call_from_its_result(self):
        queued = ("attachment", {"type": "queued_command", "prompt": "And this?", "origin": {"kind": "human"}}, {})
        records = turn(1)
        path = session(records[:2] + [queued] + records[2:3] + [("assistant", text("Yes."), {})])
        self.assertEqual(kept_range(load_session(path), 2)["from_pos"], 1)

    def test_the_preview_speaks_in_claudes_own_numbers(self):
        path = session([r for n in range(1, 6) for r in turn(n)] + [("user", "Last.", HUMAN), ("assistant", text("Bye."), {})])
        records = load_session(path)
        size = compute_active_chain_tokens(records[:-1])
        records[-1]["message"].update(model="claude-opus-5-6", usage={"input_tokens": 1, "cache_read_input_tokens": size * 2, "output_tokens": 1})
        path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records))
        real = run("strip-all", path, "--new-fork", "--dry-run", "--preview-min-chars", 4000)["calibrated"]
        self.assertAlmostEqual(real["factor"], 2, 1)
        self.assertLess(abs(real["before"] - 2 * size), 30)
        fork = run("strip-all", path, "--new-fork")["path"]
        self.assertLess(abs(real["after"] - 2 * compute_active_chain_tokens(load_session(fork))), 30)

    def test_a_prompt_typed_while_the_agent_worked_counts(self):
        queued = ("attachment", {"type": "queued_command", "prompt": "And this?", "origin": {"kind": "human"}}, {})
        kept = kept_range(load_session(session(turn(1) + [queued, ("assistant", text("Yes."), {})])), 2)
        self.assertEqual(kept["from_pos"], 5)

    def test_trim_can_not_touch_the_range(self):
        view = run("trim-rows", self.path, "--keep-messages", 6)
        open_lines = [n for b in view["blocks"] if "from" in b for n in range(b["from"], b["start"] + b["text"].count("\n") + 1)]
        self.assertEqual(len(open_lines), 6)
        spec = self.path.with_suffix(".ranges")
        spec.write_text(json.dumps({"digest": view["digest"], "ranges": [[1, view["lines"]]], "keep": view["keep"]}))
        data = run("trim-apply", self.path, "--new-fork", "--ranges-file", spec)
        self.assertEqual(data["deleted_lines"], 6)
        self.assertEqual(bodies(data["path"])[-10:], self.before[-10:])


if __name__ == "__main__":
    unittest.main()
