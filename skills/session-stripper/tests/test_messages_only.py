"""Slim to the conversation itself: the user's and the agent's words stay, everything else goes."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from lib.chain import walk_active_chain
from lib.messages_only import messages_only


class MessagesOnly(unittest.TestCase):
    def setUp(self):
        self.rows, self.last = [], None

    def add(self, kind, **more):
        uid = f"u{len(self.rows)}"
        self.rows.append({"type": kind, "uuid": uid, "parentUuid": self.last, "sessionId": "s",
                          "timestamp": f"2026-12-27T10:00:{len(self.rows):02}Z", **more})
        self.last = uid
        return uid

    def user(self, text, **more):
        return self.add("user", message={"role": "user", "content": text}, **more)

    def agent(self, *blocks, **more):
        return self.add("assistant", message={"role": "assistant", "id": f"m{len(self.rows)}", "content": list(blocks)}, **more)

    def left(self, keep=()):
        rows, _ = messages_only(self.rows, keep)
        return [r["uuid"] for r in walk_active_chain(rows)]

    def test_only_words_of_the_user_and_the_agent_stay(self):
        human = {"origin": {"kind": "human"}, "promptSource": "typed"}
        a = self.user("Please look", **human)
        b = self.agent({"type": "text", "text": "Looking"}, {"type": "tool_use", "id": "t1", "name": "Read", "input": {}})
        self.add("user", message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]})
        self.agent({"type": "thinking", "thinking": "hm", "signature": "s"})
        self.add("system", subtype="model_refusal_fallback", content="flagged")
        self.user("<command-name>/model</command-name>")
        self.user("Another Claude session sent a message:\nhello", origin={"kind": "peer"})
        self.add("attachment", attachment={"type": "hook_success", "hookEvent": "UserPromptSubmit", "content": "time"})
        self.user("[Simmer] You are back on Opus 5.6.", **human)
        typed = self.add("attachment", attachment={"type": "queued_command", "prompt": "And this", "origin": {"kind": "human"}})
        c = self.agent({"type": "text", "text": "Done"})
        self.assertEqual(self.left(), [a, b, typed, c])
        self.assertEqual([x["type"] for x in self.rows[1]["message"]["content"]], ["text"])

    def test_what_claude_code_runs_on_stays_and_reminders_once(self):
        tools = self.add("attachment", attachment={"type": "deferred_tools_delta", "addedNames": ["X"]})
        self.add("attachment", attachment={"type": "critical_system_reminder", "content": "same"})
        other = self.add("attachment", attachment={"type": "critical_system_reminder", "content": "other"})
        newest = self.add("attachment", attachment={"type": "critical_system_reminder", "content": "same"})
        task = self.user("<task-notification>done</task-notification>")
        c = self.agent({"type": "text", "text": "ok"})
        self.assertEqual(self.left(), [tools, other, newest, task, c])

    def test_the_untouched_messages_stay_whole(self):
        call = self.agent({"type": "tool_use", "id": "t1", "name": "Read", "input": {}})
        result = self.add("user", message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]})
        c = self.agent({"type": "text", "text": "ok"})
        self.assertEqual(self.left({call, result, c}), [call, result, c])


if __name__ == "__main__":
    unittest.main()
