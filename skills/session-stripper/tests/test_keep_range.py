"""The newest exchanges stay exactly as they are: words, tool calls, results, thinking, reminders and mail."""
import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import helpers  # noqa: E402,F401
from test_trim_lines import HUMAN, STRIPPER, session, text  # noqa: E402

from lib.chain import load_session, walk_active_chain  # noqa: E402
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

    def test_the_last_two_prompts_stay_exactly(self):
        data, after = self.strip("--keep-prompts", 2)
        self.assertEqual(after[-10:], self.before[-10:])
        self.assertNotIn("y" * 100, json.dumps(after[:-10]))
        self.assertNotIn("a long report " * 10, json.dumps(after[:-10]))
        self.assertEqual(data["kept"]["prompts"], 2)

    def test_zero_strips_everything_as_before(self):
        self.assertEqual(self.strip()[1], self.strip("--keep-prompts", 0)[1])

    def test_more_prompts_than_there_are_keeps_all(self):
        self.assertEqual(self.strip("--keep-prompts", 50)[1], self.before)

    def test_the_preview_counts_the_same_range(self):
        dry = run("strip-all", self.path, "--new-fork", "--dry-run", "--preview-min-chars", 4000, "--keep-prompts", 2)
        real = run("strip-all", self.path, "--new-fork", "--keep-prompts", 2)
        self.assertLessEqual(abs(dry["tokens_saved"] - real["tokens_saved"]), 5)
        self.assertEqual(dry["kept"]["prompts"], 2)

    def test_auto_takes_up_to_three_and_leaves_the_first_prompt_free(self):
        self.assertEqual(kept_range(load_session(self.path), "auto")["prompts"], 3)
        self.assertEqual(kept_range(load_session(session(turn(1))), "auto")["prompts"], 0)
        big = turn(9)
        big[2][1][0]["content"] = "z" * 500_000
        self.assertEqual(kept_range(load_session(session(turn(1) + big + turn(3))), "auto")["prompts"], 1)

    def test_a_prompt_typed_while_the_agent_worked_counts(self):
        queued = ("attachment", {"type": "queued_command", "prompt": "And this?", "origin": {"kind": "human"}}, {})
        kept = kept_range(load_session(session(turn(1) + [queued, ("assistant", text("Yes."), {})])), 1)
        self.assertEqual(kept["from_pos"], 5)

    def test_trim_can_not_touch_the_range(self):
        view = run("trim-rows", self.path, "--keep-prompts", 2)
        open_lines = [n for b in view["blocks"] if "from" in b for n in range(b["from"], b["start"] + b["text"].count("\n") + 1)]
        self.assertEqual(len(open_lines), 6)
        spec = self.path.with_suffix(".ranges")
        spec.write_text(json.dumps({"digest": view["digest"], "ranges": [[1, view["lines"]]], "keep": view["keep"]}))
        data = run("trim-apply", self.path, "--new-fork", "--ranges-file", spec)
        self.assertEqual(data["deleted_lines"], 6)
        self.assertEqual(bodies(data["path"])[-10:], self.before[-10:])


if __name__ == "__main__":
    unittest.main()
