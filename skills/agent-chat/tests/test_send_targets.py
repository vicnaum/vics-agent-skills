"""Who a message reaches: name patterns, and room posts that must not wake agents finished days ago."""
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

CHAT = Path(__file__).parents[1] / "scripts/agent-chat"


class SendTargets(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        for name in ("registry", "status", "rooms", "cursors"):
            (self.home / name).mkdir()
        for name, days in (("lead", 0), ("eng-a", 0), ("eng-b", 5), ("other", 0), ("done", 5)):
            record = dict(name=name, session_id="s-" + name, cli="codex", term_backend="", term_addr="", cwd="/p",
                          home_room="-p", rooms=["-p", "general"], registered_at="2026-01-01T00:00:00+0000")
            path = self.home / "registry" / (name + ".json")
            path.write_text(json.dumps(record))
            then = time.time() - days * 86400
            os.utime(path, (then, then))

    def send(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "OPENCODE", "ITERM", "TMUX"))}
        env.update(AGENT_CHAT_HOME=str(self.home), CODEX_THREAD_ID="s-lead")
        done = subprocess.run(["bash", str(CHAT), "send", *args], env=env, capture_output=True, text=True, timeout=60)
        rows = [json.loads(line) for line in (self.home / "rooms/-p.jsonl").read_text().splitlines()
                ] if (self.home / "rooms/-p.jsonl").exists() else []
        return done, [row["to"] for row in rows if row["from"] == "lead"]

    def test_pattern_reaches_only_matching_agents(self):
        done, to = self.send("--to", "eng-*", "pull main")
        self.assertEqual((done.returncode, sorted(to)), (0, ["eng-a", "eng-b"]), done.stderr)

    def test_unknown_pattern_sends_nothing(self):
        done, to = self.send("--to", "nobody-*", "hello")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(to, [])

    def test_room_post_leaves_long_finished_agents_asleep(self):
        done, to = self.send("--nudge", "to everyone")
        self.assertEqual(to, ["*"], done.stderr)
        self.assertIn("2 member(s) inactive for over a day were NOT woken", done.stdout)
        self.assertNotIn("done", done.stdout.replace("done days", ""))


if __name__ == "__main__":
    unittest.main()
