"""Slim to the conversation itself: the user's and the agent's words stay, everything else goes."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from lib.chain import walk_active_chain
from lib.drop_groups import GROUPS, add_files, drop_groups, files_text, files_used


class DropGroups(unittest.TestCase):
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

    def left(self, keep=(), groups=GROUPS):
        rows, _ = drop_groups(self.rows, set(groups), keep)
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

    def test_notices_go_from_the_untouched_messages_and_the_end_too(self):
        flag = self.user("Your response above was stopped by a safety classifier", refusalRetry=True)
        a = self.user("Hi", origin={"kind": "human"}, promptSource="typed")
        end = self.user("<local-command-stdout>Set model</local-command-stdout>")
        rows, count = drop_groups(self.rows, set(GROUPS), {flag, a, end}, protect=set())
        self.assertEqual(([r["uuid"] for r in walk_active_chain(rows)], count), ([a], {"notices": 2}))
        rows = add_files(rows, {"/a/b": "read"}, walk_active_chain(rows), {flag, a, end})
        self.assertEqual(walk_active_chain(rows)[1]["uuid"], a)

    def test_the_error_a_conversation_ended_on_stays(self):
        human = {"origin": {"kind": "human"}, "promptSource": "typed"}
        error = lambda: self.agent({"type": "text", "text": "Prompt is too long"}, isApiErrorMessage=True)
        a = self.user("Hi", **human)
        error()     # answered later: only a notice
        b = self.user("Again", **human)
        self.agent({"type": "tool_use", "id": "t1", "name": "Read", "input": {}})
        self.add("user", message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]})
        error()     # the same turn, tried twice: one is enough
        end = error()
        self.add("system", subtype="informational", content="n")
        self.user("<local-command-stdout>ok</local-command-stdout>")
        for keep in (), {end}:
            rows = [dict(r) for r in self.rows]
            left, _ = drop_groups(rows, set(GROUPS), keep, protect=set())
            self.assertEqual([r["uuid"] for r in walk_active_chain(left)], [a, b, end])

    def test_each_group_alone(self):
        human = {"origin": {"kind": "human"}, "promptSource": "typed"}
        a = self.user("Hi", **human)
        call = self.agent({"type": "tool_use", "id": "t1", "name": "Read", "input": {}})
        result = self.add("user", message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": ""}]})
        mail = self.user("Another Claude session sent a message:\nhello", origin={"kind": "peer"})
        hook = self.add("attachment", attachment={"type": "hook_success", "hookEvent": "Stop", "content": "x"})
        notice = self.add("system", subtype="informational", content="n")
        end = self.agent({"type": "text", "text": "ok"})
        everything = [a, call, result, mail, hook, notice, end]
        for group, gone in dict(calls=[call, result], mail=[mail], hooks=[hook], notices=[notice]).items():
            rows = [dict(r) for r in self.rows]
            self.assertEqual(self.left(groups=[group]), [u for u in everything if u not in gone], group)
            self.rows = rows

    def test_the_file_list_survives_the_next_slim(self):
        here = str(Path(__file__).resolve())
        self.user("Hi", origin={"kind": "human"}, promptSource="typed")
        self.agent({"type": "tool_use", "id": "1", "name": "Edit", "input": {"file_path": "/a/b/c.py"}})
        self.agent({"type": "tool_use", "id": "2", "name": "Bash", "input": {"command": f"cat {here} /no/such.txt | head"}})
        self.agent({"type": "tool_use", "id": "3", "name": "Read", "input": {"file_path": "/a/b/c.py"}})
        kept = self.agent({"type": "text", "text": "ok"})
        used = files_used(self.rows)
        self.assertEqual(used, {here: "read", "/a/b/c.py": "changed"})
        rows, _ = drop_groups(self.rows, set(GROUPS), {kept})
        rows = add_files(rows, used, walk_active_chain(rows), {kept})
        chain = walk_active_chain(rows)
        self.assertEqual([len(chain), chain[1]["message"]["content"], chain[2]["uuid"]], [3, files_text(used), kept])
        self.assertEqual(files_used(rows), {"/a/b/c.py": "changed", here: "read"})
        rows = add_files(rows, files_used(rows), chain)
        self.assertEqual([r["uuid"] == kept for r in walk_active_chain(rows)], [False, True, False])


if __name__ == "__main__":
    unittest.main()
