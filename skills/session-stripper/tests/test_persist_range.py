"""TDD tests for persist-range — the dispatcher that persists multiple
kinds across a chain-position range in one command.

Contract:
    persist_range(session, from_pos, to_pos, kinds, ...)
where kinds is a sequence drawn from {"tool", "thinking", "text", "image",
"message"}. Internally fans out to per-kind helpers; honors --keep-recent and
--min-chars; supports --summaries-file mapping ids/positions → summaries.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).parent))
from helpers import build_session, iter_persisted_markers, assert_chain_valid


def _long(n: int = 3000) -> str:
    return "x" * n


class TestPersistRangeMixed(unittest.TestCase):

    def setUp(self):
        self.session_path, self.info = build_session([
            ("user", "first"),
            ("assistant", [
                {"type": "text", "text": _long()},
                {"type": "thinking", "thinking": "deep thoughts " * 200},
            ]),
            ("user", "ack"),
            ("assistant", _long()),
            ("user", "tail"),
            ("assistant", "live tail msg"),
        ])

    def tearDown(self):
        self.session_path.unlink(missing_ok=True)

    def test_dispatches_to_text_and_thinking(self):
        from lib.persist_range import persist_range
        persist_range(self.session_path, from_pos=0, to_pos=4,
                      kinds=("text", "thinking"), min_chars=500)
        kinds_seen = {f["kind"] for *_, f in iter_persisted_markers(self.session_path)}
        self.assertIn("text", kinds_seen)
        self.assertIn("thinking", kinds_seen)

    def test_kinds_filter_excludes_others(self):
        from lib.persist_range import persist_range
        # Only thinking — text blocks should be untouched
        persist_range(self.session_path, from_pos=0, to_pos=4,
                      kinds=("thinking",), min_chars=500)
        kinds_seen = {f["kind"] for *_, f in iter_persisted_markers(self.session_path)}
        self.assertEqual(kinds_seen, {"thinking"})

    def test_range_filter_excludes_outside(self):
        from lib.persist_range import persist_range
        # Range 0-1 only — pos 3 (long text) should not be touched
        persist_range(self.session_path, from_pos=0, to_pos=1,
                      kinds=("text", "thinking"), min_chars=500)
        positions = {pos for pos, *_ in iter_persisted_markers(self.session_path)}
        self.assertTrue(all(p <= 1 for p in positions))

    def test_keep_recent_protects_tail(self):
        from lib.persist_range import persist_range
        persist_range(self.session_path, from_pos=0, to_pos=5,
                      kinds=("text",), min_chars=500, keep_recent=1)
        # With keep_recent=1, the last qualifying text block (pos 3) is
        # skipped — only pos 1 should be persisted. pos 5 is below
        # min_chars and never qualifies.
        marked_positions = [p for p, *_ in iter_persisted_markers(self.session_path)]
        self.assertEqual(marked_positions, [1],
                         f"keep_recent=1 should leave the last qualifying block "
                         f"intact; got {marked_positions}")

    def test_chain_remains_valid(self):
        from lib.persist_range import persist_range
        persist_range(self.session_path, from_pos=0, to_pos=4,
                      kinds=("text", "thinking"), min_chars=500)
        assert_chain_valid(self.session_path)


class TestPersistRangeSummariesFile(unittest.TestCase):
    """The --summaries-file JSON map allows the caller to provide per-block
    summaries without invoking AI inside session-stripper."""

    def setUp(self):
        self.session_path, self.info = build_session([
            ("user", "hi"),
            ("assistant", _long()),
            ("user", "second"),
            ("assistant", _long()),
            ("user", "tail"),
        ])
        # A summary keyed by chain position.
        self.summaries_file = Path("/tmp") / "ss-test-summaries.json"
        self.summaries_file.write_text(json.dumps({
            "pos:1": "first long reply",
            "pos:3": "second long reply",
        }))

    def tearDown(self):
        self.session_path.unlink(missing_ok=True)
        self.summaries_file.unlink(missing_ok=True)

    def test_summaries_inserted_into_markers(self):
        from lib.persist_range import persist_range
        persist_range(self.session_path, from_pos=0, to_pos=4,
                      kinds=("text",), min_chars=500,
                      summaries_file=self.summaries_file)
        markers = list(iter_persisted_markers(self.session_path))
        summaries = {f["summary"] for *_, f in markers if f.get("summary")}
        self.assertIn("first long reply", summaries)
        self.assertIn("second long reply", summaries)


class TestToolSummaries(unittest.TestCase):
    def test_only_summarized_tools_keep_full_output_in_session_sidecar(self):
        from lib.chain import load_session

        calls = [{"type": "tool_use", "id": tid, "name": "Bash", "input": {}}
                 for tid in ("toolu_large", "toolu_small")]
        results = [{"type": "tool_result", "tool_use_id": tid, "content": output}
                   for tid, output in (("toolu_large", _long()), ("toolu_small", "short"))]
        with tempfile.TemporaryDirectory() as tmp:
            path, _ = build_session([("user", "go"), ("assistant", calls), ("user", results),
                                     ("assistant", "done")])
            target = Path(tmp) / path.name
            path.replace(target)
            original = target.read_bytes()
            summaries = Path(tmp) / "summaries.json"
            summaries.write_text(json.dumps({"toolu_large": "individual summary"}))
            cli = Path(__file__).resolve().parents[1] / "scripts" / "stripper.py"
            command = [sys.executable, str(cli), "persist-range", str(target), "--kinds", "tool",
                       "--summaries-file", str(summaries), "--only-summarized-tools", "--new-fork", "--json"]
            output = subprocess.run(command, capture_output=True, text=True, check=True)
            stats = json.loads(output.stdout)
            self.assertEqual(target.read_bytes(), original)
            fork = Path(stats["path"])
            self.assertNotEqual(fork, target)
            self.assertEqual(stats["tool"]["persisted_count"], 1)
            self.assertEqual(stats["tool"]["persisted_tools"][0]["tool_use_id"], "toolu_large")
            blocks = load_session(fork)[2]["message"]["content"]
            marker = blocks[0]["content"]
            self.assertIn("individual summary", marker)
            saved = marker.split("Full output saved to: ", 1)[1].splitlines()[0]
            self.assertEqual(Path(saved).read_text(), _long())
            self.assertEqual(Path(saved).parent.name, "tool-results")
            self.assertEqual(blocks[1]["content"], "short")
            assert_chain_valid(fork)

    def test_selects_parallel_results_claude_restores_on_resume(self):
        from lib.chain import load_session, save_session
        from lib.persist_tools import tool_outputs

        with tempfile.TemporaryDirectory() as tmp:
            path, _ = build_session([
                ("user", "go"),
                ("assistant", [{"type": "tool_use", "id": "toolu_first", "name": "Bash", "input": {}}]),
                ("assistant", [{"type": "tool_use", "id": "toolu_second", "name": "Bash", "input": {}}]),
                ("user", [{"type": "tool_result", "tool_use_id": "toolu_first", "content": _long()}]),
                ("user", [{"type": "tool_result", "tool_use_id": "toolu_second", "content": _long()}]),
                ("assistant", "done"),
            ])
            target = Path(tmp) / path.name
            path.replace(target)
            rows = load_session(target)
            rows[1]["message"]["id"] = rows[2]["message"]["id"] = "msg_parallel"
            rows[3]["parentUuid"] = rows[1]["uuid"]
            rows[4]["parentUuid"] = rows[2]["uuid"]
            save_session(target, rows, create_backup=False)
            self.assertEqual({row["id"] for row in tool_outputs(target, 1000)},
                             {"toolu_first", "toolu_second"})


if __name__ == "__main__":
    unittest.main()
