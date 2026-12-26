"""Parallel tool calls: Claude Code sends the calls and results that sit beside the parentUuid chain, so the
stripper must strip and count them too."""

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from helpers import build_session

from lib.chain import compute_active_chain_tokens, load_session, restored_records, walk_active_chain
from lib.distill import size_map
from lib.strip_tools import strip_tools

BIG = "result text " * 4000


def session():
    """One message with two calls. Its first result hangs under the first call, beside the chain."""
    path, info = build_session([
        ("user", "look at both"),
        ("assistant", [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/a"}}]),
        ("assistant", [{"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "/b"}}]),
        ("user", [{"type": "tool_result", "tool_use_id": "t2", "content": "small"}]),
        ("assistant", "done"),
        ("user", "thanks"),
        ("assistant", "ok"),
    ])
    objects = load_session(path)
    by = {o.get("uuid"): o for o in objects}
    u = info["uuids"]
    for i in (1, 2):
        by[u[i]]["message"]["id"] = "msg_same"

    def beside(uid, parent, content, **extra):
        return {**by[u[3]], "uuid": uid, "parentUuid": parent, "toolUseResult": content,
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": content}]}, **extra}
    at = objects.index(by[u[3]])
    objects[at:at] = [beside("aaaaaaaa-0000-4000-8000-000000000001", u[1], BIG),
                      beside("aaaaaaaa-0000-4000-8000-000000000002", u[1], BIG, isSidechain=True)]
    Path(path).write_text("".join(json.dumps(o, ensure_ascii=False) + "\n" for o in objects))
    return path


class ParallelResults(unittest.TestCase):
    def test_found_beside_the_chain(self):
        objects = load_session(session())
        chain = walk_active_chain(objects)
        self.assertEqual([(pos, r["uuid"][-1]) for pos, r in restored_records(objects, chain)], [(1, "1")])

    def test_counted_and_stripped(self):
        path = session()
        before = compute_active_chain_tokens(load_session(path))
        self.assertGreater(before, len(BIG) // 4)
        self.assertGreater(sum(t["tokens"]["tools"] for t in size_map(path)["turns"]), len(BIG) // 4)
        with contextlib.redirect_stdout(io.StringIO()):
            stats = strip_tools(path, no_backup=True)
        self.assertEqual(stats["tool_result_cleared"], 2)
        after = load_session(path)
        self.assertLess(compute_active_chain_tokens(after), 1000)
        kept = [r for r in after if r.get("isSidechain")]
        self.assertEqual(kept[0]["message"]["content"][0]["content"], BIG)     # a subagent's own history stays


if __name__ == "__main__":
    unittest.main()
