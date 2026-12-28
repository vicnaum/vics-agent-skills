#!/usr/bin/env python3
"""codexd: agent-chat's door to the Codex app-server daemon (no terminal involved).

  codexd.py start --dir D --name N [--bypass] [--model M] [--prompt-file F] [PROMPT]
                                   new daemon thread in D named N, first turn = PROMPT; prints the thread id
  codexd.py state <thread-id>      idle | busy | waiting | stopped | offline, TAB, detail
  codexd.py known <thread-id>      exit 0 if the daemon knows this thread
  codexd.py mail <base> <name> <thread-id> <wake:0|1>
  codexd.py read-mail <base> <name> <one-batch:0|1>

The daemon (`codex app-server daemon version`) speaks JSON-RPC over WebSocket on a Unix socket. Messages to an
existing thread go through `codex queue --thread <id> --message ... [--resume]` (agent-chat calls that itself).
Stdlib only, on purpose: agent-chat must not depend on anything else.
"""
import argparse
import base64
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import time


def codex_bin():
    # The keepalive LaunchAgent gets the system PATH, without shell startup files.
    found = shutil.which("codex")
    if found:
        return found
    for path in (Path.home() / ".local/bin/codex", Path.home() / "bin/codex", Path("/opt/homebrew/bin/codex")):
        if os.access(path, os.X_OK):
            return str(path)
    return "codex"


def sock_path():
    out = subprocess.run([codex_bin(), "app-server", "daemon", "version"], capture_output=True, text=True,
                         timeout=20).stdout
    info = json.loads(out or "{}")
    if info.get("status") != "running":
        raise RuntimeError("the Codex app-server daemon isn't running (start: codex app-server daemon start)")
    return info["socketPath"]


class RPC:
    def __init__(self):
        path = sock_path()
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.s.settimeout(5)
            self._upgrade(path)
            self.s.settimeout(60)
            self.n = 0
            # thread/backgroundTerminals/list is refused without this capability.
            self.call("initialize", {"clientInfo": {"name": "agent-chat", "version": "1"},
                                     "capabilities": {"experimentalApi": True}})
            self._send({"jsonrpc": "2.0", "method": "initialized"})
        except BaseException:
            self.s.close()
            raise

    def _upgrade(self, path):
        self.s.connect(path)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        deadline = time.monotonic() + 5
        while b"\r\n\r\n" not in head:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex WebSocket handshake timed out")
            self.s.settimeout(remaining)
            chunk = self.s.recv(4096)
            if not chunk or len(head) > 65536:
                raise ConnectionError("incomplete Codex WebSocket handshake")
            head += chunk
        head, self.buf = head.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise RuntimeError("daemon refused the websocket upgrade")

    def _recv(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise RuntimeError("daemon closed the connection")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send(self, obj):
        self._send_frame(0x1, json.dumps(obj).encode())

    def _send_frame(self, opcode, data):
        n = len(data)
        hdr = bytearray([0x80 | opcode])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.s.sendall(bytes(hdr) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _frame(self):
        parts = []
        while True:
            b1, b2 = self._recv(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv(8))[0]
            payload = self._recv(n)
            op = b1 & 0x0F
            if op == 0x9:
                self._send_frame(0xA, payload)
                continue
            if op == 0xA:
                continue
            if op == 0x8:
                raise RuntimeError("daemon closed the connection")
            parts.append(payload)
            if b1 & 0x80:
                return json.loads(b"".join(parts))

    def call(self, method, params):
        self.n += 1
        rid = self.n
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            msg = self._frame()
            if msg.get("id") == rid and ("result" in msg or "error" in msg):
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error'].get('message', msg['error'])}")
                return msg["result"]
            if "id" in msg and "method" in msg:     # a server request meant for interactive clients: decline it
                self._send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "not handled"}})


def spawn_options(command):
    parser = argparse.ArgumentParser(prog="agent-chat spawn --bg --cmd codex", add_help=False, allow_abbrev=False)
    parser.add_argument("-m", "--model")
    parser.add_argument("-s", "--sandbox", choices=("read-only", "workspace-write", "danger-full-access"))
    parser.add_argument("-a", "--ask-for-approval", choices=("on-request", "never"))
    parser.add_argument("--yolo", "--dangerously-bypass-approvals-and-sandbox", action="store_true")
    try:
        argv = shlex.split(command)
    except ValueError as e:
        parser.error(str(e))
    if not argv or os.path.basename(argv[0]) not in ("codex", "codex.js"):
        parser.error("expected codex followed by supported startup flags")
    options = parser.parse_args(argv[1:])
    if options.yolo and (options.sandbox is not None or options.ask_for_approval is not None):
        parser.error("bypass conflicts with an explicit sandbox or approval policy")
    return options


def daybreak_model(models, wanted):
    """The model for a Daybreak thread: the wanted one if it offers Daybreak, else the first that does."""
    def offers(m):
        return (m.get("availableAccessPrograms") or {}).get("daybreakAvailability") == "available"
    names = [m.get("model") or m.get("id") for m in models if offers(m)]
    if not names:
        raise ValueError("Daybreak is not available for this Codex account")
    if wanted and wanted not in names:
        raise ValueError(f"{wanted} does not offer Daybreak. These do: {', '.join(names)}")
    return wanted or names[0]


def cmd_start(args):
    parser = argparse.ArgumentParser(prog="codexd.py start", allow_abbrev=False)
    parser.add_argument("--dir", required=True)
    parser.add_argument("--name")
    parser.add_argument("--bypass", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--daybreak", action="store_true")
    parser.add_argument("--codex-command")
    parser.add_argument("--prompt-file", type=Path)
    parser.add_argument("prompt", nargs="?", default="")
    options = parser.parse_args(args)
    d, name = options.dir, options.name
    spawn = spawn_options(options.codex_command) if options.codex_command is not None else None
    prompt = options.prompt_file.read_text() if options.prompt_file else options.prompt
    if not d or not os.path.isdir(d):
        sys.exit(f"codexd: no such directory: {d}")
    params = {"cwd": os.path.realpath(d), "serviceName": "agent-chat"}
    if options.bypass or (spawn and spawn.yolo):
        params.update(approvalPolicy="never", sandbox="danger-full-access")
    if spawn and spawn.ask_for_approval:
        params["approvalPolicy"] = spawn.ask_for_approval
    if spawn and spawn.sandbox:
        params["sandbox"] = spawn.sandbox
    model = spawn.model if spawn else options.model
    if model:
        params["model"] = model
    try:
        r = RPC()
        if options.daybreak:
            params["model"] = daybreak_model(r.call("model/list", {"includeHidden": False}).get("data") or [], model)
            params["daybreakEnabled"] = True
        tid = r.call("thread/start", params)["thread"]["id"]
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as e:
        sys.exit(f"codexd: thread/start failed: {e}")
    print(tid, flush=True)
    if name:
        try:
            r.call("thread/name/set", {"threadId": tid, "name": name})
        except (OSError, ValueError, RuntimeError):
            pass
    if prompt.strip():
        try:
            r.call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": prompt}]})
        except (OSError, ValueError, RuntimeError) as e:
            sys.exit(f"codexd: kickoff turn/start failed for thread {tid}: {e}\n  recover: codex resume {tid}")


def read_thread(tid):
    rpc = RPC()
    try:
        return rpc.call("thread/read", {"threadId": tid, "includeTurns": False})["thread"]
    finally:
        rpc.s.close()


def archived(thread):
    return bool(thread.get("archived") or "archived_sessions" in Path(thread.get("path") or "").parts)


def thread_status(tid):
    return read_thread(tid).get("status") or {}


def cmd_state(args):
    try:
        st = thread_status(args[0])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as e:
        print(f"offline\t{e}")
        return
    typ, flags = st.get("type"), st.get("activeFlags") or []
    if typ == "active":
        if any("waiting" in f.lower() for f in flags):
            print(f"waiting\tcodex daemon: {', '.join(flags)}")
        else:
            print("busy\tcodex daemon")
    elif typ == "idle":
        print("idle\tcodex daemon")
    elif typ == "notLoaded":
        print("stopped\tcodex daemon: thread not loaded (a message with --resume wakes it)")
    else:
        print(f"offline\tcodex daemon: {typ}")


def cmd_known(args):
    try:
        thread_status(args[0])
    except Exception:
        sys.exit(1)


# 16,000 Unicode code points plus the header fit below 64 KiB in UTF-8.
# Even Linux's per-argument limit is larger, regardless of ARG_MAX.
MAIL_BATCH_CHARS = 16_000
WAKE_HISTORY_S = 48 * 3600


def cursor_position(cursor):
    try:
        parts = cursor.read_text().strip().split(":", 1)
        return int(parts[0]), int(parts[1]) if len(parts) == 2 else 0
    except (FileNotFoundError, ValueError):
        return 0, 0


def mail_records(base, name, rooms):
    for room in rooms:
        log = base / "rooms" / f"{room}.jsonl"
        if not log.is_file():
            continue
        cursor = base / "cursors" / f"{name}@{room}"
        consumed, offset = cursor_position(cursor)
        with log.open(encoding="utf-8") as incoming:
            for number, line in enumerate(incoming, 1):
                if number <= consumed:
                    continue
                if not line.endswith("\n"):
                    break  # an append is still in progress
                item = ""
                try:
                    msg = json.loads(line)
                    if msg["from"] != name and msg["to"] in ("*", name):
                        stamp = msg["ts"].replace("T", " ", 1)[:16]
                        address = " → you" if msg["to"] != "*" else ""
                        item = f"[#{room}] [{stamp}] {msg['from']}{address}: {msg['msg']}\n"
                except (KeyError, TypeError, ValueError):
                    pass
                yield cursor, number, item, offset
                offset = 0


def mail_batches(base, name, rooms):
    text, moves = "", {}
    for cursor, number, item, offset in mail_records(base, name, rooms):
        item = item[offset:]
        # Leave ordinary messages intact. Only split a record bigger than a batch.
        if text and len(text) + len(item) > MAIL_BATCH_CHARS:
            yield text, moves
            text, moves = "", {}
        while len(item) > MAIL_BATCH_CHARS:
            offset += MAIL_BATCH_CHARS
            yield item[:MAIL_BATCH_CHARS], {**moves, cursor: f"{number - 1}:{offset}"}
            item, moves = item[MAIL_BATCH_CHARS:], {}
        text += item
        moves[cursor] = str(number)
    if moves:
        yield text, moves


def commit_mail(moves):
    for cursor, position in moves.items():
        tmp = cursor.with_name(f".{cursor.name}.{os.getpid()}")
        tmp.write_text(position + "\n")
        tmp.replace(cursor)


def wake_history_path(base, name):
    return base / "cursors" / f".codex-{name}.unwoken.json"


def wake_history(path, tid):
    try:
        value = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return []
    return value.get("batches", []) if isinstance(value, dict) and value.get("session_id") == tid else []


def mail_waiting_for_wake(base, name, tid, room, line, after):
    history = wake_history(wake_history_path(base, name), tid)
    return any(batch["at"] > after and batch["ranges"].get(room) is not None
               and batch["ranges"][room][0] < line <= batch["ranges"][room][1] for batch in history)


def remember_queue(base, name, tid, moves, woke):
    """Keep cursor ranges accepted by the queue without a successful resume."""
    path = wake_history_path(base, name)
    if woke and not path.exists():
        return
    now = time.time()
    batches = [] if woke else [r for r in wake_history(path, tid) if now - r["at"] <= WAKE_HISTORY_S]
    if not woke:
        ranges = {}
        for cursor, through in moves.items():
            end, _, offset = through.partition(":")
            room = cursor.name.split("@", 1)[1]
            ranges[room] = [cursor_position(cursor)[0], int(end) + bool(offset)]
        batches.append({"at": now, "ranges": ranges})
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"session_id": tid, "batches": batches}))
    tmp.replace(path)


def cmd_mail(args, push):
    base, name = Path(args[0]), args[1]
    with (base / "cursors" / f".codex-{name}.lock").open("a") as lock:
        # Pushes wait their turn. A hook fired during a push can leave the
        # mailbox to the sender and pick up any remaining mail at its next event.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if push else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        reg = json.loads((base / "registry" / f"{name}.json").read_text())
        batches = iter(mail_batches(base, name, reg["rooms"]))
        if not push:
            for text, moves in batches:
                print(text, end="", flush=True)
                commit_mail(moves)
                if text and args[2] == "1":
                    break
            return
        tid, wake, *options = args[2:]
        if reg["session_id"] != tid:
            sys.exit(2)
        if options == ["idle-only"]:
            # The watchdog must never resume a thread that was stopped or
            # archived between the pass's parent check and the mailbox lock.
            try:
                thread = read_thread(tid)
                if archived(thread) or (thread.get("status") or {}).get("type") != "idle":
                    sys.exit(4)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError):
                sys.exit(4)
        sent = False
        wake_failed = False
        batch = next(batches, None)
        while batch:
            text, moves = batch
            batch = next(batches, None)
            if text:
                cmd = [codex_bin(), "queue", "--thread", tid, "--message", f"📨 agent-chat ({name}):\n{text}"]
                if wake == "1" and (batch is None or not batch[0]):
                    cmd.append("--resume")
                try:
                    result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                except OSError:
                    sys.exit(2)
                if result.returncode:
                    sys.exit(2)
                sent = True
                resumed = "--resume" in cmd
                wake_failed = resumed and "message was queued, but could not resume" in result.stderr.lower()
                remember_queue(base, name, tid, moves, resumed and not wake_failed)
            commit_mail(moves)
        sys.exit(3 if wake_failed else 0 if sent else 1)


if __name__ == "__main__":
    if len(sys.argv) < 3 and not (len(sys.argv) >= 2 and sys.argv[1] == "start"):
        sys.exit(__doc__)
    {"start": cmd_start, "state": cmd_state, "known": cmd_known,
     "mail": lambda a: cmd_mail(a, push=True), "read-mail": lambda a: cmd_mail(a, push=False)}.get(
        sys.argv[1], lambda a: sys.exit(__doc__))(sys.argv[2:])
