"""Trim deletes whole lines of the agent's words. Everything it must never do is checked here."""
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import CC_VERSION, assert_chain_valid  # noqa: E402

from lib.chain import load_session, restored_records, walk_active_chain  # noqa: E402
from lib.trim_lines import apply_ranges, rows  # noqa: E402

STRIPPER = Path(__file__).resolve().parents[1] / "scripts" / "stripper.py"


def session(records):
    """[(type, content, extra fields)] -> path of a transcript with one unbroken chain"""
    path = Path(tempfile.mkdtemp(prefix="ss-trim-")) / f"{uuid.uuid4()}.jsonl"
    parent, lines = None, []
    for n, (kind, content, extra) in enumerate(records):
        record = {"parentUuid": parent, "isSidechain": False, "type": kind, "uuid": str(uuid.uuid4()),
                  "timestamp": f"2026-01-15T10:{n:02}:00.000Z", "sessionId": path.stem, "version": CC_VERSION, "slug": "s"}
        if kind == "attachment":
            record["attachment"] = content
        elif kind == "assistant":
            record["message"] = {"role": kind, "id": f"m{n}", "content": content}
        else:
            record["message"] = {"role": kind, "content": content}
        record.update(extra)
        parent = record["uuid"]
        lines.append(json.dumps(record, separators=(",", ":")))
    path.write_text("\n".join(lines) + "\n")
    return path


def text(t):
    return [{"type": "text", "text": t}]


SID = "11111111-1111-4111-8111-111111111111"
HUMAN = {"origin": {"kind": "human"}, "promptSource": "typed"}


def spoken(path):
    out = []
    for r in walk_active_chain(load_session(path)):
        c = (r.get("message") or {}).get("content")
        out.append((r["type"], c if isinstance(c, str) else [b.get("text", b["type"]) for b in c or []]))
    return out


def trim(path, *ranges):
    return apply_ranges(path, rows(load_session(path), path)["digest"], list(ranges))


class TrimLines(unittest.TestCase):
    def test_numbers_and_owners(self):
        path = session([("user", "Which color?\nBlue or red?", HUMAN), ("assistant", text("Looking.\nBlue."), {}),
                        ("attachment", {"type": "queued_command", "prompt": "and the size?", "origin": {"kind": "human"}}, {}),
                        ("assistant", text("Small."), {})])
        blocks = rows(load_session(path), path)["blocks"]
        self.assertEqual([(b["start"], b["who"], b.get("from")) for b in blocks],
                         [(1, "user", None), (3, "agent", 3), (5, "user", None), (6, "agent", 6)])

    def test_deletes_only_named_lines_of_the_agent(self):
        path = session([("user", "Which color?", HUMAN), ("assistant", text("Let me look.\nBlue, because it is readable."), {})])
        stats = trim(path, [1, 2])
        self.assertEqual((stats["deleted_lines"], stats["refused_lines"]), (1, 1))
        self.assertEqual(spoken(path), [("user", "Which color?"), ("assistant", ["Blue, because it is readable."])])

    def test_the_users_words_and_mail_can_not_go(self):
        path = session([("user", "Keep this.", HUMAN), ("assistant", text("Yes."), {}),
                        ("user", "a peer wrote", {"origin": {"kind": "peer"}}), ("assistant", text("Noted."), {})])
        before = spoken(path)
        self.assertEqual(trim(path, [1, 1], [3, 3])["refused_lines"], 2)
        self.assertEqual(spoken(path), before)

    def test_an_emptied_message_leaves_an_unbroken_chain(self):
        path = session([("user", "Go on.", HUMAN), ("assistant", text("On it."), {}), ("assistant", text("Done: 12 files."), {}),
                        ("user", "Thanks.", HUMAN), ("assistant", text("Bye."), {})])
        self.assertEqual(trim(path, [2, 2])["removed_records"], 1)
        assert_chain_valid(path)
        self.assertEqual([c for _, c in spoken(path)], ["Go on.", ["Done: 12 files."], "Thanks.", ["Bye."]])

    def test_the_last_record_stays_addressable(self):
        path = session([("user", "Go on.", HUMAN), ("assistant", text("Ok."), {})])
        last = load_session(path)[-1]["uuid"]
        trim(path, [2, 2])
        self.assertEqual(load_session(path)[-1]["uuid"], last)

    def test_tool_calls_keep_their_results(self):
        call = [{"type": "text", "text": "Let me check."}, {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]
        path = session([("user", "Check it.", HUMAN), ("assistant", call, {}),
                        ("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}], {}),
                        ("assistant", text("Fine."), {})])
        trim(path, [2, 2])
        self.assertEqual([c for _, c in spoken(path)], ["Check it.", ["tool_use"], ["tool_result"], ["Fine."]])

    def test_an_earlier_summary_keeps_its_frame(self):
        marker = '<persisted-range from="0" to="9" count="10">\nSaved to: ' + SID + '/persisted/message (10 files)\nSummary: one\ntwo\n</persisted-range>'
        path = session([("user", marker, HUMAN), ("assistant", text("Ok."), {})])
        before = spoken(path)
        self.assertEqual(trim(path, [1, 5])["refused_lines"], 5)        # without its saved original it may be pasted
        self.assertEqual(spoken(path), before)
        saved = path.parent / SID / "persisted" / "message"
        saved.mkdir(parents=True)
        (saved / (load_session(path)[0]["uuid"] + ".json")).write_text("{}")
        stats = trim(path, [1, 5])
        self.assertEqual((stats["deleted_lines"], stats["refused_lines"]), (2, 3))
        self.assertEqual(spoken(path)[0][1], '<persisted-range from="0" to="9" count="10">\nSaved to: ' + SID + '/persisted/message (10 files)\n</persisted-range>')

    def test_removed_mail_goes_with_the_answer_to_it(self):
        peer = {"origin": {"kind": "peer"}}
        stub = "[mail from worker, 2026-01-15 10:02, 1,067 characters, removed: id 1a2b3c4d-1]"
        path = session([("user", "Go on.", HUMAN), ("assistant", text("Started."), {}),
                        ("user", stub, peer), ("assistant", text("Ok, noted."), {}),
                        ("user", "[automatic ping]", peer), ("assistant", text("ok"), {}),
                        ("user", stub, peer), ("assistant", text("The test failed: 3 of 9."), {}),
                        ("user", stub + "\n<agent-mail-summary>\nx\n</agent-mail-summary>", peer), ("assistant", text("ok"), {}),
                        ("user", "Bye.", HUMAN), ("assistant", text("Bye."), {})])
        stats = trim(path, [4, 4], [6, 6], [13, 13])
        self.assertEqual((stats["deleted_lines"], stats["removed_mail_lines"]), (3, 2))
        self.assertEqual([c for _, c in spoken(path)][:4], ["Go on.", ["Started."], stub, ["The test failed: 3 of 9."]])
        self.assertIn("<agent-mail-summary>", spoken(path)[4][1])
        assert_chain_valid(path)

    def test_claudes_own_compact_summary_can_be_trimmed(self):
        path = session([("user", "Done so far:\nold\nnew", {"isCompactSummary": True}), ("assistant", text("Ok."), {})])
        self.assertEqual(trim(path, [2, 2])["deleted_lines"], 1)
        self.assertEqual(spoken(path)[0][1], "Done so far:\nnew")

    def test_a_marker_the_user_typed_is_his_text(self):
        path = session([("user", "<persisted-range>\nwhat is this?\nkeep me", HUMAN), ("assistant", text("A marker."), {})])
        before = spoken(path)
        self.assertEqual(trim(path, [2, 3])["refused_lines"], 2)
        self.assertEqual(spoken(path), before)

    def test_only_delivered_stubs_can_go(self):
        for content, extra in (("[automatic ping]", HUMAN), ("[automatic ping]", {})):
            path = session([("user", "Go on.", HUMAN), ("assistant", text("Started."), {}), ("user", content, extra),
                            ("assistant", text("ok"), {}), ("user", "Bye.", HUMAN), ("assistant", text("Bye."), {})])
            trim(path, [4, 4])
            self.assertIn(("user", content), spoken(path))

    def test_a_result_beside_blank_text_stays(self):
        path = session([("user", "Go on.", HUMAN), ("assistant", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}], {}),
                        ("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}, {"type": "text", "text": " "}], {}),
                        ("assistant", text("ok"), {}), ("user", "Bye.", HUMAN), ("assistant", text("Bye."), {})])
        trim(path, [2, 2])
        self.assertEqual([c for _, c in spoken(path)][1:3], [["tool_use"], ["tool_result", " "]])

    def test_parallel_calls_beside_the_chain_survive(self):
        path = session([("user", "Go on.", HUMAN), ("assistant", text("Looking."), {}), ("user", "Bye.", HUMAN),
                        ("assistant", text("Bye."), {})])
        records = load_session(path)
        call = {**records[1], "uuid": str(uuid.uuid4()), "parentUuid": records[1]["uuid"], "message": {
            "role": "assistant", "id": records[1]["message"]["id"], "content": [{"type": "tool_use", "id": "t9", "name": "Bash", "input": {}}]}}
        result = {**records[0], "uuid": str(uuid.uuid4()), "parentUuid": call["uuid"], "message": {
            "role": "user", "content": [{"type": "tool_result", "tool_use_id": "t9", "content": "x"}]}}
        records[2:2] = [call, result]
        path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records))
        chain = walk_active_chain(load_session(path))
        self.assertEqual(len(restored_records(load_session(path), chain)), 2)
        stats = trim(path, [2, 2])
        self.assertEqual((stats["deleted_lines"], stats["refused_lines"]), (0, 1))
        after = load_session(path)
        self.assertEqual(len(restored_records(after, walk_active_chain(after))), 2)

    def test_refuses_a_changed_conversation_and_bad_ranges(self):
        path = session([("user", "Hi.", HUMAN), ("assistant", text("Hello."), {})])
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            apply_ranges(path, "0" * 64, [[2, 2]])
        for bad in ([0, 1], [2, 1], [1, 99], [1], ["1", 2]):
            with self.assertRaises(ValueError):
                trim(path, bad)
        self.assertEqual(path.read_bytes(), before)

    def test_nothing_named_changes_nothing(self):
        path = session([("user", "Hi.", HUMAN), ("assistant", text("Hello.\nThere."), {})])
        before = spoken(path)
        self.assertEqual(trim(path)["deleted_lines"], 0)
        self.assertEqual(spoken(path), before)


if __name__ == "__main__":
    unittest.main()
