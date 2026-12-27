import json
import os
from pathlib import Path
import random
import subprocess
import tempfile
import threading
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "agent-chat"
ROOM = "-demo"


def functions():
    """The part of the script that reads mail, without its command line."""
    text = SCRIPT.read_text()
    return text[text.index("append_msg() {"):text.index("mail_payload() {")] \
        + text[text.index("set_cursor_eof() {"):text.index("# ---------- commands")]


class UnreadRowsTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for d in ("rooms", "cursors", "agents"):
            (self.base / d).mkdir()
        self.room = self.base / "rooms" / f"{ROOM}.jsonl"
        self.room.touch()

    def bash(self, code, shell="bash"):
        head = f'''BASE="{self.base}"; ROOMS="$BASE/rooms"; CUR="$BASE/cursors"; REG="$BASE/agents"; JQ=jq
            reg_get() {{ :; }}; die() {{ exit 9; }}\n'''
        tail = f'my_rooms() {{ echo "{ROOM}"; }}\n'
        r = subprocess.run([shell, "-c", head + functions() + tail + code], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stderr, "")
        return r.stdout

    def add(self, *messages, to="me"):
        with self.room.open("a") as f:
            for m in messages:
                f.write(json.dumps({"ts": "2026-01-01T10:00:00", "from": "you", "to": to, "msg": m}, ensure_ascii=False) + "\n")

    def read(self, shell="bash"):
        return [line.split(": ", 1)[1] for line in self.bash("deliver me", shell).splitlines()]

    def position(self):
        return (self.base / "cursors" / f".pos-me@{ROOM}").read_text().split()

    def test_every_message_arrives_once_in_order_also_in_the_old_bash_of_macos(self):
        for shell in ("bash", "/bin/bash"):
            rng, sent, got = random.Random(1), [], []
            for n in range(12):
                new = [f"{shell} {n}.{i} żółć Привет 🍲 {'x' * rng.randrange(300)}" for i in range(rng.randrange(4))]
                self.add(*new)
                self.add("not for me", to="other")
                sent += new
                got += self.read(shell)
            self.assertEqual(got, sent)
            self.assertEqual(self.position()[1], str(self.room.stat().st_size))
            self.assertEqual(self.read(shell), [])

    def test_only_the_new_part_is_read(self):
        self.add(*(f"old {i}" for i in range(50)))
        self.bash("set_cursor_eof me " + ROOM)
        data = self.room.read_bytes()
        self.room.write_bytes(b"#" * (len(data) - 1) + b"\n")       # old rows are unreadable now: nobody may look at them
        self.add("new")
        self.assertEqual(self.read(), ["new"])

    def test_a_row_still_being_written_waits(self):
        self.add("one")
        self.read()
        row = json.dumps({"ts": "2026-01-01T10:00:00", "from": "you", "to": "me", "msg": "two"}) + "\n"
        with self.room.open("a") as f:
            f.write(row[:20])
            f.flush()
            self.assertEqual(self.read(), [])
            f.write(row[20:])
        self.assertEqual(self.read(), ["two"])

    def test_no_position_ever_lands_inside_a_row(self):
        row = json.dumps({"ts": "2026-01-01T10:00:00", "from": "you", "to": "me", "msg": "late"}) + "\n"
        for start in ("deliver me", "set_cursor_eof me " + ROOM):       # first read without a position; joining a room
            for f in (self.base / "cursors").iterdir():
                f.unlink()
            self.add("one")
            with self.room.open("a") as f:
                f.write(row[:30])
                f.flush()
                self.bash(start)
                f.write(row[30:])
            self.assertEqual(self.read(), ["late"])

    def test_a_cursor_moved_by_another_program_counts(self):
        self.add("one", "two", "three")
        self.read()
        cursor = self.base / "cursors" / f"me@{ROOM}"
        for value in ("1", "1:17"):       # Codex delivery also writes "<line>:<part>"
            cursor.write_text(value + "\n")
            self.assertEqual(self.read(), ["two", "three"])

    def test_a_shorter_or_missing_position_file_falls_back(self):
        self.add("one", "two")
        self.read()
        pos = self.base / "cursors" / f".pos-me@{ROOM}"
        for value in ("", "2", "2 99999999", "x y"):
            pos.write_text(value)
            self.add("next")
            self.assertEqual(self.read(), ["next"])

    def test_a_deferred_delivery_moves_nothing_until_it_is_committed(self):
        self.add("one")
        pend = self.base / "pend"
        code = f'DELIVER_PENDING="{pend}" deliver me'
        self.assertIn("one", self.bash(code))
        self.assertIn("one", self.bash(f'rm -f "{pend}"; {code}; commit_delivery "{pend}"'))
        self.assertEqual(self.read(), [])

    def test_asking_about_waiting_mail_is_slow_only_once(self):
        self.add(*(f"old {i} żółć" for i in range(30)))
        self.read()
        (self.base / "cursors" / f".pos-me@{ROOM}").unlink()
        at = self.room.stat().st_size
        self.add("waiting ż", "two")
        self.assertIn("waiting ż", self.bash("DELIVER_PENDING=/dev/null deliver me"))
        self.assertEqual(self.position(), ["30", str(at)])
        self.assertEqual(self.read(), ["waiting ż", "two"])

    def test_a_big_room_without_a_position(self):
        self.add(*(f"{i} " + "ż" * 900 for i in range(1500)))        # over 2 MB
        for back in (3, 1200):
            (self.base / "cursors" / f"me@{ROOM}").write_text(str(1500 - back))
            (self.base / "cursors" / f".pos-me@{ROOM}").unlink(missing_ok=True)
            self.assertEqual([m.split()[0] for m in self.read()], [str(i) for i in range(1500 - back, 1500)])

    def test_messages_that_arrive_while_it_reads_are_neither_lost_nor_doubled(self):
        sent = [f"m{i}" for i in range(400)]

        def write():
            for m in sent:
                self.add(m)
        t = threading.Thread(target=write)
        t.start()
        got = []
        while t.is_alive():
            got += self.read()
        t.join()
        got += self.read()
        self.assertEqual(got, sent)


if __name__ == "__main__":
    unittest.main()
