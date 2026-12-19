"""Scoped local commands used by the sess CLI and web app."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "scripts" / "sess_api.py"
spec = importlib.util.spec_from_file_location("sess_api", path)
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


class ProfileStopTest(unittest.TestCase):
    def test_explicit_config_a_is_used_for_stop_and_remove(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            rec = {"pid": 42, "sessionId": "fixture", "jobId": "job", "kind": "bg",
                   "_path": str(home / "sessions/42.json"), "_proc_start": 123.0, "status": "idle"}
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/already-set"}), \
                    patch.object(api._ka, "claude_roots", return_value=(home,)), \
                    patch.object(api._ka, "session_record", return_value=rec), \
                    patch.object(api.subprocess, "run") as run:
                run.return_value.returncode = 0
                api.stop_process(rec)
            self.assertEqual([call.args[0][1] for call in run.call_args_list], ["stop", "rm"])
            for call in run.call_args_list:
                self.assertEqual(call.kwargs["env"]["CLAUDE_CONFIG_DIR"], str(home))
