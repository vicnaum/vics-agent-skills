import json
from pathlib import Path
import subprocess
import sys
import unittest

from helpers import build_session


class SlimPreview(unittest.TestCase):
    def test_preview_matches_independent_passes_and_preserves_input(self):
        path, _ = build_session([
            ("user", "start"),
            ("assistant", [dict(type="thinking", thinking="thought" * 100),
                           dict(type="tool_use", id="tool", name="Read", input={"path": "file"})]),
            ("user", [dict(type="tool_result", tool_use_id="tool", content="abc" * 1000)]),
            ("assistant", "done"),
        ])
        self.addCleanup(path.unlink)
        original = path.read_bytes()

        def run(command, *args):
            script = Path(__file__).resolve().parents[1] / "scripts" / "stripper.py"
            return json.loads(subprocess.check_output([sys.executable, str(script), command,
                                                       str(path), "--json", *args]))

        preview = run("strip-all", "--dry-run", "--new-fork", "--preview-min-chars", "100")
        reference = run("strip-all", "--dry-run")
        for key in ("tokens_saved", "tokens_before", "tokens_after"):
            self.assertEqual(preview[key], reference[key])
        self.assertEqual(preview["chain"], run("chain")["chain"])
        self.assertEqual(preview["tool_lengths"], [3000])
        self.assertEqual(path.read_bytes(), original)
