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

    def test_park_hints_keep_b_in_sess(self):
        import sess
        with tempfile.TemporaryDirectory() as state, patch.object(sess, "SESS_DIR", state):
            owners = Path(state) / "claude-accounts"
            owners.mkdir()
            (owners / "fork").write_text("b")
            for bg in (False, True):
                self.assertEqual(sess.park_resume_hint("fork", bg, "/tmp", "name"), "open fork in sess on Claude B")
                self.assertIn("--dangerously-skip-permissions", sess.park_resume_hint("original", bg, "/tmp", "name"))
                (Path(state) / "claude-permissions.json").write_text('{"source": "plan"}')
                sess.park_permission(state, "child", "source")
                self.assertIn("--permission-mode plan", sess.park_resume_hint("child", bg, "/tmp", "name"))


class AccountsTest(unittest.TestCase):
    def test_every_account_is_listed_with_its_letter(self):
        import json
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        a, b, c, d = (root / name for name in "abcd")
        for home in (a, b, c, d):
            (home / "projects").mkdir(parents=True)
        (b / "projects").rmdir()
        (b / "projects").symlink_to(a / "projects")
        (d / "sessions").symlink_to(a)              # not a separate account: left out
        (a / "sess").mkdir()
        (a / "sess/settings.json").write_text(json.dumps({
            "claude_profile_d": str(d), "claude_profile_c": str(c), "claude_profile_b": str(b), "claude_profile_b_mirror": True}))
        with patch.object(api._ka, "CC", str(a)), patch.dict(os.environ, {"SESS_DIR": str(a / "sess")}), \
                patch.object(api._ka, "live_sessions", side_effect=lambda home: [{"sessionId": home.name}]):
            self.assertEqual(api._ka.claude_accounts(), {"a": a, "b": b, "c": c})
            self.assertEqual(api._ka.transcript_roots(), (a, c))
            self.assertEqual([(r["sessionId"], r["account"]) for r in api.live_sessions()],
                             [("a", "a"), ("b", "b"), ("c", "c")])


class DiscoveryTest(unittest.TestCase):
    def test_listing_changes_and_duplicate_winner(self):
        import sess_branches as branches

        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        first, second = home / "projects/a", home / "projects/b"
        first.mkdir(parents=True)
        second.mkdir()
        sid = "11111111-1111-4111-8111-111111111111"
        sibling = "22222222-2222-4222-8222-222222222222"
        a, b = first / (sid + ".jsonl"), second / (sid + ".jsonl")

        def read():
            return branches.transcript_facts([sid], claude_home=home)

        self.assertEqual(read(), {})
        a.write_text("{}\n")
        b.write_text("{}\n")
        os.utime(a, (100, 100))
        os.utime(b, (101, 101))
        self.assertEqual(read()[sid]["path"], str(b))
        with patch.object(branches.os, "scandir", wraps=os.scandir) as scan:
            os.utime(a, (102, 102))
            self.assertEqual(read()[sid]["path"], str(a))
            self.assertFalse(any(call.args[0] in (first, second) for call in scan.call_args_list))
        other = first / (sibling + ".jsonl")
        other.touch()
        self.assertIn(sibling, read())
        sidecar = a.with_suffix(".jsonl.stripper.json")
        sidecar.write_text('{"source":"' + sibling + '.jsonl"}')
        self.assertEqual(read()[sid]["parent"], sibling)
        sidecar.write_text("{}")
        self.assertIsNone(read()[sid]["parent"])
        a.unlink()
        self.assertEqual(read()[sid]["path"], str(b))
        self.assertNotIn(sibling, read())
        extra = home / "extra"
        duplicate = extra / "projects/c" / b.name
        duplicate.parent.mkdir(parents=True)
        duplicate.touch()
        with self.assertRaisesRegex(ValueError, "Multiple Claude profiles"):
            branches.transcript_facts([sid], claude_home=home, extra_homes=(extra,))
