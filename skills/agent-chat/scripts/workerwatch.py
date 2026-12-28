#!/usr/bin/env python3
"""One independent watchdog pass over agent-chat workers."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

import codexd
import keepalive
import workercard


CHAT = Path(__file__).resolve().with_name("agent-chat")
SESS_SCRIPTS = CHAT.parents[2] / "sess" / "scripts"
MAX_IDLE = 48 * 3600
WAIT_LIMIT = 10 * 60
CLEAR_PER_PASS = 40
FINISHED_AFTER = 3 * 86400   # a worker without activity this long leaves the chat's list
DEFAULT_HIBERNATE_AFTER_MIN = 70
TAIL_BYTES = 2_000_000
AGENT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ROOM = re.compile(r"-?[A-Za-z0-9][A-Za-z0-9_-]{0,128}")
SESSION = re.compile(r"[A-Za-z0-9_-]+")
LIVE = {"idle", "busy", "waiting"}
ENDED = {"end_turn", "stop_sequence", "max_tokens"}
CHAT_SENDER = re.compile(r"^\[#[^\]\n]+\] \[[^\]\n]+\] ([a-z0-9_-]+)(?: → you)?: ", re.M)
CLAUDE_PEER_PREFIX = "Another Claude session sent a message:"



def claude_bin():
    """The claude CLI. The keepalive LaunchAgent runs with a minimal PATH (/usr/bin:/bin:...), so look in
    the usual install places too; CLAUDE_BIN overrides."""
    import shutil
    if os.environ.get("CLAUDE_BIN"):
        return os.environ["CLAUDE_BIN"]
    extra = [os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    found = shutil.which("claude", path=os.pathsep.join([os.environ.get("PATH", ""), *extra]))
    return found or "claude"

def hibernate_after_seconds():
    try:
        minutes = float(os.environ.get("HIBERNATE_AFTER_MIN", DEFAULT_HIBERNATE_AFTER_MIN))
    except ValueError:
        minutes = DEFAULT_HIBERNATE_AFTER_MIN
    if not math.isfinite(minutes) or minutes <= 0:
        minutes = DEFAULT_HIBERNATE_AFTER_MIN
    return minutes * 60


def hibernate_blocker(*, status, raw_status, turn_ended, idle_seconds, retire_seconds,
                      background_work, held, stuck_warm, pending_dialog,
                      pending_outbox, attached_viewer, target_ready):
    if status != "idle":
        return f"status {status}"
    if raw_status != "idle":
        return f"raw status {raw_status}"
    if not turn_ended:
        return "turn not ended"
    if idle_seconds <= retire_seconds:
        return "idle under threshold"
    if background_work:
        return background_work if isinstance(background_work, str) else "background work"
    if held:
        return "keepalive hold"
    if stuck_warm:
        return "sess stuck warm"
    if pending_dialog:
        return "pending dialog"
    if pending_outbox:
        return "sess outbox pending"
    if attached_viewer:
        return "attached viewer"
    if not target_ready:
        return "no resumable retirement target"
    return None


def outbox_pending(path, sid):
    items = object_at(path).get(sid) or []
    return isinstance(items, list) and any(
        isinstance(item, dict) and item.get("state") in {"queued", "handed", "sending"} for item in items)


def run_bounded(cmd, timeout=10, env=None):
    """Run a short command; give up after `timeout` WITHOUT waiting for the child to exit.
    subprocess.run(timeout=...) kills and then waits, which never returns when the child is stuck in an
    uninterruptible kernel wait (a frozen `ps` behind a hung network mount). The call runs in a daemon thread
    that is simply abandoned on timeout. -> (returncode, stdout) or None."""
    import threading
    box = {}

    def work():
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, env=env)
            box["r"] = (r.returncode, r.stdout)
        except (OSError, subprocess.SubprocessError):
            box["r"] = None

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    return box.get("r")


def attached_viewer(job):
    if not isinstance(job, str) or not SESSION.fullmatch(job):
        return True
    # A frozen `ps -ax` (a process stuck in the kernel) never finishes, and every retry leaves one more
    # unkillable ps behind. After one freeze, skip full listings for 30 min (marker file) instead of retrying
    # for every worker in every pass.
    marker = os.path.join(os.path.expanduser("~/.claude/agent-chat"), "ps-frozen")
    try:
        if time.time() - os.path.getmtime(marker) < 1800:
            return True
    except OSError:
        pass
    r = run_bounded(["ps", "-axo", "pid=,command="], timeout=10)
    if r is None:
        try:
            open(marker, "w").close()
        except OSError:
            pass
    if not r or r[0]:
        return True      # unknown (frozen ps, error): assume a viewer is attached, so never hibernate on a guess
    for line in r[1].splitlines():
        _, _, command = line.strip().partition(" ")
        try:
            argv = shlex.split(command)
        except ValueError:
            continue
        if not argv:
            continue
        offset = 1
        program = Path(argv[0]).name
        if program in {"node", "nodejs", "bun"} and len(argv) > 1:
            program, offset = Path(argv[1]).name, 2
        is_claude = program in {"claude", "claude.js"} or "/claude/versions/" in argv[offset - 1]
        if is_claude and argv[offset:offset + 2] == ["attach", job]:
            return True
    return False


def stop_claude_job(job, home=None):
    env = os.environ.copy()
    root = Path(home or keepalive.CC)
    env.pop("CLAUDE_CONFIG_DIR", None)
    if root != Path.home() / ".claude":
        env["CLAUDE_CONFIG_DIR"] = str(root)
    if root != Path(keepalive.CC):
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    try:
        result = subprocess.run([claude_bin(), "stop", job], env=env, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        return False, str(error)
    detail = (result.stderr or result.stdout).strip()
    return result.returncode == 0, detail


def request_sess_release(claude_home, sid):
    config = object_at(Path(claude_home) / "sess" / "web.json")
    port, token = config.get("port"), config.get("token")
    if not isinstance(port, int) or not (1 <= port <= 65535) or not isinstance(token, str) or not token:
        return False, "sess web configuration unavailable"
    host = f"127.0.0.1:{port}"
    body = json.dumps({"sid": "codex:" + sid}).encode()
    request = Request(f"http://{host}/api/codex/release", data=body, method="POST", headers={
        "Content-Type": "application/json", "Host": host, "Origin": f"http://{host}",
        "X-Sess-Token": token,
    })
    try:
        with urlopen(request, timeout=15) as response:
            reply = json.loads(response.read())
    except (OSError, URLError, ValueError) as error:
        return False, str(error)
    if not isinstance(reply, dict):
        return False, "sess returned an invalid response"
    if reply.get("ok"):
        return True, ""
    return False, reply.get("error") or "sess refused the release"


def object_at(path):
    value = keepalive.read_json(path, {})
    return value if isinstance(value, dict) else {}


def epoch(value):
    return keepalive.parse_ts(value) or 0


def json_lines(path, tail=None):
    try:
        incoming = path.open("rb")
    except FileNotFoundError:
        return
    with incoming:
        if tail is not None and (size := os.fstat(incoming.fileno()).st_size) > tail:
            incoming.seek(size - tail)
            incoming.readline()
        for number, line in enumerate(incoming, 1):
            if not line.endswith(b"\n"):
                break
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield number, row


@dataclass
class Turn:
    start: float = 0
    end: float = 0
    last: str = ""
    error: str = ""
    error_at: float = 0

    def fail(self, text, stamp):
        if text:
            self.error, self.error_at = text, stamp


def real_prompt(text):
    text = text.strip()
    if text.startswith(CLAUDE_PEER_PREFIX):
        text = text[len(CLAUDE_PEER_PREFIX):].lstrip()
    if not text or text.startswith((keepalive.MARKER, "<task-notification>")):
        return False
    if text.startswith("watchdog:") and "read: agent-chat read" in text:
        return False
    if text.startswith("📨 agent-chat ("):
        senders = CHAT_SENDER.findall(text)
        if senders and all(sender == "watchdog" for sender in senders):
            return False
    return True


def read_turns(path, cli):
    # Keep the actual last turn for liveness/diagnostics and the last real
    # work turn for silent-idle. Ignoring just a prompt lets its reply finish
    # or overwrite the previous work turn.
    turn = Turn()
    work = None
    codex_started = False
    if not path:
        return turn, work
    for _, row in json_lines(Path(path), TAIL_BYTES):
        stamp = epoch(row.get("timestamp"))
        if not stamp or row.get("isSidechain"):
            continue
        kind = row.get("type")
        if cli == "codex":
            payload = row.get("payload") or {}
            event = payload.get("type")
            if kind == "event_msg" and event == "user_message":
                if not turn.start or turn.end:
                    turn = Turn(start=stamp)
                    codex_started = False
                if real_prompt(payload.get("message") or ""):
                    work = turn
            elif kind == "event_msg":
                if event in ("task_started", "turn_started"):
                    if codex_started or not turn.start or turn.end:
                        turn = Turn(start=stamp)
                    codex_started = True
                elif event in ("task_complete", "turn_completed", "turn_aborted"):
                    turn.end = stamp
                    if payload.get("last_agent_message"):
                        turn.last = payload["last_agent_message"]
                elif event == "agent_message":
                    turn.last = payload.get("message") or turn.last
                elif event == "error":
                    if not payload.get("will_retry"):
                        turn.fail(payload.get("message"), stamp)
            elif kind == "response_item" and event == "message" and payload.get("role") == "assistant":
                turn.last = " ".join(block.get("text", "") for block in payload.get("content") or []
                                     if block.get("type") == "output_text") or turn.last
            continue
        msg = row.get("message") or {}
        content = msg.get("content")
        if kind == "user":
            is_result = isinstance(content, list) and any(
                isinstance(block, dict) and block.get("type") == "tool_result" for block in content)
            peer = (row.get("origin") or {}).get("kind") == "peer"
            if is_result or (row.get("isMeta") and not (row.get("turnOrigin") or peer)):
                continue
            prompt = real_prompt(keepalive.prompt_text(content))
            if not turn.start or turn.end or turn.error or not prompt or turn is not work:
                turn = Turn(start=stamp)
            if prompt:
                work = turn
        elif kind == "assistant":
            if msg.get("model") == "<synthetic>":
                if row.get("isApiErrorMessage"):
                    turn.fail(keepalive.text_of(content), stamp)
                continue
            turn.last = keepalive.text_of(content) or turn.last
            if msg.get("stop_reason") in ENDED:
                turn.end = stamp
                turn.error, turn.error_at = "", 0
    return turn, work


@dataclass
class SessionState:
    status: str
    cwd: str = ""
    path: str = ""
    detail: str = ""
    since: float = 0
    proc_start: float = 0
    raw_status: str = ""
    kind: str = ""
    job_id: str = ""
    home: Path = None


class Sessions:
    def __init__(self, claude_home):
        self.home = claude_home
        self.roots = keepalive.claude_roots(claude_home)
        self.holders = defaultdict(list)
        for record in self.discover():
            self.holders[record["sessionId"]].append(record)
        self.rpc = None
        self.daemon_failed = ""       # why Codex can't be asked in this pass

    def discover(self):
        for root in self.roots:
            for record in keepalive.live_sessions(root):
                yield dict(record, _home=root)

    def close(self):
        if self.rpc:
            self.rpc.s.close()

    def get(self, agent, refresh=False):
        sid, cli = agent["session_id"], agent.get("cli") or "claude"
        if cli == "codex":
            if agent.get("delivery") != "codexd" or self.daemon_failed:
                return SessionState("unknown")
            try:
                if self.rpc is None:
                    self.rpc = codexd.RPC()
                    self.rpc.s.settimeout(8)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as error:
                self.daemon_failed = f"no connection: {type(error).__name__}: {error}"
                return SessionState("unknown")
            try:
                thread = self.rpc.call("thread/read", {"threadId": sid, "includeTurns": False})["thread"]
            except OSError as error:
                self.daemon_failed = f"no answer for thread {sid[:8]}: {type(error).__name__}: {error}"
                return SessionState("unknown")
            except (ValueError, RuntimeError, KeyError):
                return SessionState("unknown")
            status = thread.get("status") or {}
            flags = [flag for flag in status.get("activeFlags") or [] if "waiting" in flag.lower()]
            state = {"active": "waiting" if flags else "busy", "idle": "idle",
                     "notLoaded": "stopped", "systemError": "dead"}.get(status.get("type"), "unknown")
            path = thread.get("path") or ""
            if codexd.archived(thread):
                state = "archived"
            return SessionState(state, thread.get("cwd") or "", path, ", ".join(sorted(flags)),
                                thread.get("updatedAt") or 0, raw_status=state)
        if cli != "claude":
            return SessionState("unknown")
        holders = self.holders[sid]
        if refresh:
            holders = [record for record in self.discover() if record["sessionId"] == sid]
        if len(holders) > 1:
            return SessionState("unknown")
        record = holders[0] if holders else {}
        cwd = record.get("cwd") or agent.get("cwd") or ""
        home = record.get("_home")
        job_id = agent.get("term_addr") or ""
        job = {}
        if not home and agent.get("term_backend") == "bg" and SESSION.fullmatch(job_id):
            matches = [(root, state) for root in self.roots
                       if (state := object_at(root / "jobs" / job_id / "state.json")).get("sessionId") == sid]
            if len(matches) > 1:
                return SessionState("unknown")
            if matches:
                home, job = matches[0]
        paths = {Path(hit).resolve() for root in ((home,) if home else self.roots)
                 if (hit := keepalive.transcript_path(sid, cwd, root))}
        if len(paths) > 1:
            return SessionState("unknown")
        path = next(iter(paths), None)
        if record:
            state = record.get("status") or "unknown"
            if state == "shell":
                state = "idle" if record.get("kind") == "bg" and path and keepalive.turn_ended(path) else "busy"
            return SessionState(state, cwd, path, record.get("waitingFor") or "",
                                proc_start=record.get("_proc_start", 0), raw_status=record.get("status") or "unknown",
                                kind=record.get("kind") or "", job_id=record.get("jobId") or "", home=home)
        # A missing holder is authoritative for a registered background job.
        # With a terminal registration alone, absence might mean missing hooks.
        if agent.get("term_backend") == "bg":
            return SessionState("stopped", cwd, path, job.get("detail") or "", raw_status="stopped",
                                kind="bg", job_id=job_id, home=home)
        return SessionState("unknown", cwd, path)

    def background_work(self, agent, live):
        """True or False, or the reason why it can't be told: such a session stays, but the log says why."""
        if agent.get("cli") == "codex":
            try:
                result = self.rpc.call("thread/backgroundTerminals/list", {"threadId": agent["session_id"],
                                                                            "limit": 1})
                if not isinstance(result, dict) or not isinstance(result.get("data"), list):
                    raise ValueError(f"unexpected answer {str(result)[:120]}")
                return bool(result["data"])
            except (OSError, ValueError, RuntimeError, KeyError) as error:
                return f"background terminals unknown: {error}"
        if not live.path:
            return True
        try:
            facts = keepalive.scan_transcript(live.path, live.proc_start)
        except (OSError, ValueError, KeyError):
            return True
        return bool(facts.get("in_flight") or facts.get("pending_tasks"))

    def unload_codex(self, sid):
        ok, detail = request_sess_release(self.home, sid)
        if not ok:
            return False, f"sess release failed: {detail}"
        try:
            self.rpc.call("thread/unsubscribe", {"threadId": sid})
            thread = self.rpc.call("thread/read", {"threadId": sid, "includeTurns": False})["thread"]
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            return False, str(error)
        if (thread.get("status") or {}).get("type") != "notLoaded":
            return False, "still loaded by another client"
        return True, ""


def lifecycle(path, claude_home, claude_ids, live):
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    entries = dict(data.get("lineages") or {})
    entries.update(data.get("branches") or {})
    current = {entry["current"]: entry for entry in entries.values() if entry.get("current")}
    if SESS_SCRIPTS.is_dir() and claude_ids and any(not key.startswith("codex:") for key in entries):
        # Use the same read-only branch logic as sess, including fork splits.
        # StateStore.view() would also migrate or write state.
        if str(SESS_SCRIPTS) not in sys.path:
            sys.path.insert(0, str(SESS_SCRIPTS))
        from sess_branches import branch_ids, transcript_facts
        tracked = set(entries) | set(current)
        facts = transcript_facts(claude_ids | tracked, claude_home=claude_home,
                                 extra_homes=keepalive.claude_roots(claude_home)[1:])
        ids, _, _, _ = branch_ids(facts, live=live, tracked=tracked, splits=data.get("splits") or (),
                                   links=data.get("links"))
        entries.update({sid: entries[bid] for sid, bid in ids.items() if bid in entries})
    entries.update(current)
    return entries


def registration(base, name):
    if not isinstance(name, str) or not AGENT.fullmatch(name):
        return {}
    reg = object_at(base / "registry" / (name + ".json"))
    sid = reg.get("session_id")
    if reg.get("name") != name or not isinstance(sid, str) or not SESSION.fullmatch(sid):
        return {}
    return reg


def session_key(sid, cli):
    return "codex:" + sid if cli == "codex" else sid


def sess_entry(entries, agent):
    return entries.get(session_key(agent["session_id"], agent.get("cli")), {})


def inactive(entries, agent):
    return sess_entry(entries, agent).get("state") in {"parked", "done", "archived", "stopped"}


def worker_role(spawn, child_dir, parent_dir, entry):
    role = entry.get("role")
    if role in {"worker", "session"}:
        return role == "worker"
    role = spawn.get("role") or "auto"
    if role == "worker":
        return True
    if spawn.get("explicit") or spawn.get("backfilled"):
        return False
    return bool(parent_dir and (child_dir == parent_dir or child_dir.startswith(parent_dir.rstrip("/") + "/")))


@dataclass(frozen=True)
class Report:
    room: str
    line: int
    stamp: float

    @property
    def signature(self):
        return [self.room, self.line, self.stamp]


def parent_rooms(parent):
    return [room for room in parent.get("rooms") or [] if isinstance(room, str) and ROOM.fullmatch(room)]


def read_mailbox(base, parent):
    """Index the latest qualifying report by sender across the parent's joined rooms."""
    cursors, reports = {}, {}
    name = parent["name"]
    for room in parent_rooms(parent):
        try:
            cursors[room] = int((base / "cursors" / f"{name}@{room}").read_text().split(":", 1)[0])
        except (FileNotFoundError, ValueError):
            cursors[room] = 0
        for number, row in json_lines(base / "rooms" / (room + ".jsonl")):
            sender, recipient = row.get("from"), row.get("to")
            if recipient != name and (recipient != "*" or room != parent.get("home_room")):
                continue
            if not isinstance(sender, str) or not AGENT.fullmatch(sender):
                continue
            stamp = epoch(row.get("ts"))
            previous = reports.get(sender)
            if stamp and (not previous or (stamp, number, room) >= (previous.stamp, previous.line, previous.room)):
                reports[sender] = Report(room, number, stamp)
    return cursors, reports


def push_mail(base, parent):
    sid, name = parent["session_id"], parent["name"]
    if parent.get("cli") == "codex":
        cmd = [sys.executable, str(CHAT.with_name("codexd.py")), "mail", str(base), name, sid, "1", "idle-only"]
    else:
        cmd = ["/bin/bash", str(CHAT), "_watchdog-push", name, sid]
    return subprocess.run(cmd, env={**os.environ, "AGENT_CHAT_HOME": str(base)}, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=30).returncode


def classify(base, text):
    if not text:
        return "", ""
    result = subprocess.run(["/bin/bash", str(CHAT), "_watchdog-classify"], input=text, text=True,
                            env={**os.environ, "AGENT_CHAT_HOME": str(base)}, capture_output=True, timeout=5)
    kind, _, line = result.stdout.strip().partition("\t")
    return kind, line


def last_line(text):
    lines = str(text or "").strip().splitlines()
    return lines[-1].strip()[:180] if lines else "unavailable"


def waiting_stamp(base, name, earliest, now):
    try:
        status, stamp = (base / "status" / name).read_text().split()
        stamp = int(stamp)
    except (FileNotFoundError, ValueError):
        return 0
    return stamp if status == "waiting" and int(earliest) <= stamp <= now else 0


def warm_prompt_cache(parent, live, now):
    # Claude request telemetry is the same evidence keepalive uses. When
    # warmth can't be established (including Codex), leave the notice in-room.
    if parent.get("cli") == "codex" or not live.path:
        return False
    try:
        facts = keepalive.scan_transcript(live.path, live.proc_start, tail_bytes=4_000_000)
    except (OSError, ValueError):
        return False
    if not facts["exact"] or not facts["fresh"] or any(facts[key] for key in ("in_flight", "cmd_after", "stripped")):
        return False
    return 0 <= now - facts["req_sent"] <= keepalive.CFG["WINDOW_MAX"] * 60


class Watchdog:
    def __init__(self, base, claude_home, now, dry):
        self.base, self.now, self.dry = base, now, dry
        self.dry_notices = 0
        self.dry_retirements = 0
        self.retire_seconds = hibernate_after_seconds()
        self.reaper_paused = (base / "workerreaper.off").exists()
        self.state_path = base / "workerwatch-sent.json"
        self.sess_dir = Path(os.environ.get("SESS_DIR") or claude_home / "sess")
        self.lifecycle_path = self.sess_dir / "state.json"
        self.state = object_at(self.state_path)
        self.sessions = Sessions(claude_home)
        self.spawn_ids = set()
        self.nonworker_spawn_ids = set()
        self.worker_ids = set()
        self.mailboxes = {}
        self.parents = {}
        self.agents = defaultdict(list)
        for path in (base / "registry").glob("*.json"):
            reg = registration(base, path.stem)
            if reg:
                self.agents[session_key(reg["session_id"], reg.get("cli"))].append(reg)
        self.claude_ids = {key for key in self.agents if not key.startswith("codex:")}
        self.lifecycle_stamp = None
        self.entries = {}
        self.refresh_lifecycle()

    def refresh_lifecycle(self):
        try:
            stat = self.lifecycle_path.stat()
            stamp = (stat.st_ino, stat.st_mtime_ns)
        except FileNotFoundError:
            stamp = None
        if stamp != self.lifecycle_stamp:
            self.entries = lifecycle(self.lifecycle_path, self.sessions.home, self.claude_ids, self.sessions.holders)
            self.lifecycle_stamp = stamp

    def save(self):
        if not self.dry:
            keepalive.write_json(str(self.state_path), self.state)

    def log(self, message):
        if self.dry:
            print(message)
        else:
            with (self.base / "workerwatch.log").open("a") as out:
                print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}", file=out)

    def parent_status(self, parent):
        sid = parent["session_id"]
        if sid not in self.parents:
            self.parents[sid] = self.sessions.get(parent)
        return self.parents[sid]

    def find_parent(self, by):
        named = registration(self.base, by.get("name"))
        sid = by.get("session_id")
        if not sid:
            return named
        key = session_key(sid, by.get("cli"))
        if named and key == session_key(named["session_id"], named.get("cli")):
            return named
        matches = self.agents.get(key, [])
        if len(matches) == 1:
            return matches[0]
        # A registered name can move to a verified continuation of the same branch.
        if named and key in self.entries and self.entries[key] is sess_entry(self.entries, named):
            return named
        return {}

    def unread(self, parent, live, report):
        name, room = parent["name"], report.room
        count, _ = codexd.cursor_position(self.base / "cursors" / f"{name}@{room}")
        if report.line > count:
            return True
        if parent.get("cli") != "codex" or live.status != "idle":
            return False
        turn, _ = read_turns(live.path, "codex")
        return codexd.mail_waiting_for_wake(self.base, name, parent["session_id"], room, report.line, turn.start)

    def notify(self, parent, notices, seen):
        name, sid = parent["name"], parent["session_id"]
        room = parent.get("home_room")
        if room not in parent_rooms(parent):
            return
        path = self.base / "rooms" / (room + ".jsonl")
        # One room append per notice, separate from delivery. If a pass dies after the
        # append, the room remains the durable copy and prevents a duplicate notice.
        existing = {row.get("watchdog_id") for _, row in json_lines(path) if row.get("from") == "watchdog"}
        self.refresh_lifecycle()
        if registration(self.base, name) != parent or inactive(self.entries, parent):
            return
        live = self.sessions.get(parent, refresh=True)
        if live.status not in LIVE:
            return
        notices = [notice for notice in notices if not notice[-1] or self.unread(parent, live, notice[-1])]
        if not notices:
            return
        priority = any(condition != "silent" for condition, *_ in notices)
        if self.dry:
            wake = live.status == "idle" and (priority or warm_prompt_cache(parent, live, self.now))
        for condition, sig, message, marker, _ in notices:
            if self.dry:
                self.log(f"would alert {name} ({'wake' if wake else 'store quietly'}): {message}")
                self.dry_notices += 1
                continue
            if marker not in existing:
                record = {"ts": datetime.fromtimestamp(self.now, timezone.utc).isoformat(), "from": "watchdog",
                          "to": name, "msg": f"watchdog: {message}. read: agent-chat read", "watchdog_id": marker}
                with path.open("ab", buffering=0) as out:
                    out.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
                    os.fsync(out.fileno())
            seen[condition] = sig
            self.log(f"alert {name} [{sid[:8]}]: {condition}")
        self.refresh_lifecycle()
        if not self.dry and registration(self.base, name) == parent and not inactive(self.entries, parent):
            current = self.sessions.get(parent, refresh=True)
            if current.status == "idle" and (priority or warm_prompt_cache(parent, current, self.now)):
                rc = push_mail(self.base, parent)
                if rc not in (0, 1):
                    self.log(f"delivery to {name} returned {rc}; alert stored in #{room}")
        self.save()

    def hibernation_facts(self, reg, *, restart_since=0):
        live = self.sessions.get(reg, refresh=True)
        turn_ended = False
        background = True
        if reg.get("cli") == "codex":
            activity = max(live.since, restart_since)
            idle_seconds = max(0, self.now - activity) if activity else 0
            turn_ended = live.status == "idle"
            background = self.sessions.background_work(reg, live) if live.status == "idle" else True
        else:
            try:
                facts = keepalive.scan_transcript(live.path, live.proc_start)
                request = max(facts.get("req_sent") or 0, restart_since, live.proc_start or 0)
                idle_seconds = max(0, self.now - request) if request else 0
                turn_ended = bool(live.path and keepalive.turn_ended(live.path))
                background = bool(facts.get("in_flight") or facts.get("pending_tasks"))
            except (OSError, ValueError, KeyError, TypeError):
                idle_seconds = 0
        holds = object_at(self.base / "keepalive-holds.json")
        held = isinstance(holds.get(reg["session_id"]), (int, float)) and holds[reg["session_id"]] > self.now
        stuck = object_at(self.lifecycle_path).get("stuck_warm") or {}
        stuck_warm = isinstance(stuck, dict) and bool(stuck.get(reg["session_id"]))
        target_ready = (reg.get("cli") == "codex" or
                        (reg.get("term_backend") == "bg" and live.kind == "bg" and live.job_id
                         and SESSION.fullmatch(live.job_id) and live.job_id == reg.get("term_addr")))
        blocker = hibernate_blocker(
            status=live.status, raw_status=live.raw_status or live.status, turn_ended=turn_ended,
            idle_seconds=idle_seconds, retire_seconds=self.retire_seconds, background_work=background,
            held=held, stuck_warm=stuck_warm,
            pending_dialog=live.status == "waiting" or bool(live.detail and "waiting" in live.detail.lower()),
            pending_outbox=outbox_pending(self.sess_dir / "outbox.json", reg["session_id"]),
            attached_viewer=(reg.get("cli") != "codex" and bool(live.job_id)
                             and attached_viewer(live.job_id)),
            target_ready=target_ready)
        if reg.get("cli") != "codex" and (self.sess_dir / "claude-transfers" / reg["session_id"]).exists():
            blocker = "account transfer pending"
        if reg["session_id"] in self.open_distillers():
            # A Smart distill waits for the user's feedback or Apply; stopping its distiller strands the plan.
            blocker = "Smart distill open"
        return blocker, live, idle_seconds

    def open_distillers(self):
        """Session ids of distillers whose Smart distill is still open (sess keeps <source>.work.json)."""
        found = set()
        for path in (self.sess_dir / "distill").glob("*.work.json"):
            actor = object_at(path).get("actor")
            if isinstance(actor, str):
                found.add(actor)
        return found

    def letter(self, live):
        """The Claude account that holds this session, None when its folder isn't known."""
        return next((letter for letter, root in keepalive.claude_accounts(self.sessions.home).items()
                     if live.home and root == Path(live.home)), None)

    def write_card(self, reg, spawn, parent, live, born):
        """What the stopped worker leaves behind (see workercard). A failure here must not undo the stop."""
        path = self.base / "cards" / (reg["session_id"] + ".json")
        by = spawn.get("spawned_by") or {}
        to = parent or {"name": by.get("name"), "session_id": by.get("session_id"), "rooms": reg.get("rooms")}
        try:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            found = workercard.reports(lambda room: json_lines(self.base / "rooms" / (room + ".jsonl")),
                                       parent_rooms(to), to.get("home_room"), reg["name"], to["name"],
                                       born, epoch)
            account = spawn.get("account") or self.letter(live) or "a" if reg.get("cli") != "codex" else None
            card = workercard.build(reg=reg, spawn=spawn, parent=to, path=live.path, account=account,
                                    stopped=datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                                    reports=found, earlier=object_at(path))
            keepalive.write_json(str(path), card)
        except Exception as error:
            self.log(f"no card for {reg['name']} [{reg['session_id'][:8]}]: {type(error).__name__}: {error}")

    def store_retirement(self, parent, reg, live, hours):
        room = parent.get("home_room")
        if room not in parent_rooms(parent):
            raise RuntimeError("parent has no writable home room")
        hint = (f"claude attach {live.job_id}" if reg.get("cli") != "codex"
                else f"codex resume {reg['session_id']}")
        letter = self.letter(live)
        resume = f"resume from sess on {letter.upper()}" if letter not in (None, "a") else f"resume from sess, or `{hint}`"
        message = f"watchdog: retired idle worker {reg['name']} after {hours}h ({resume})"
        marker = json.dumps([reg["session_id"], parent["session_id"], "retired"], separators=(",", ":"))
        path = self.base / "rooms" / (room + ".jsonl")
        existing = {row.get("watchdog_id") for _, row in json_lines(path) if row.get("from") == "watchdog"}
        if marker not in existing:
            record = {"ts": datetime.fromtimestamp(self.now, timezone.utc).isoformat(), "from": "watchdog",
                      "to": parent["name"], "msg": message, "watchdog_id": marker}
            with path.open("ab", buffering=0) as out:
                out.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
                os.fsync(out.fileno())

    def note_unknown(self, reg, blocker, tracked):
        """Say it when nobody can tell whether a worker is finished: once, not in every pass."""
        unknown = blocker if blocker and blocker.startswith("background terminals unknown") else None
        if not unknown:
            tracked.pop("unknown", None)
        elif tracked.get("unknown") != unknown:
            tracked["unknown"] = unknown
            self.log(f"can't tell whether worker {reg['name']} [{reg['session_id'][:8]}] is finished: {unknown}")

    def retire(self, reg, spawn, parent, seen, born, tracked):
        if (self.reaper_paused and not self.dry) or tracked.get("retired"):
            return False
        if seen.status != "idle":        # nothing to stop: spare the fresh look at every session
            if self.dry and seen.status in LIVE:
                self.log(f"keeps worker {reg['name']}: status {seen.status}")
            return False
        since = tracked.get("restart_since", 0)
        blocker, live, idle_seconds = self.hibernation_facts(reg, restart_since=since)
        self.note_unknown(reg, blocker, tracked)
        if blocker:
            if self.dry and live.status in LIVE:
                self.log(f"keeps worker {reg['name']}: {blocker} (idle {int(idle_seconds // 60)}m)")
            return False
        hours = max(1, int(idle_seconds // 3600))
        if self.dry:
            self.log(f"would retire idle worker {reg['name']} after {hours}h")
            self.dry_retirements += 1
            return False
        # Re-read every volatile gate immediately before the external stop/unload.
        current = registration(self.base, reg["name"])
        if current and current != reg:
            return False
        self.refresh_lifecycle()
        if parent and (registration(self.base, parent["name"]) != parent or inactive(self.entries, parent)):
            return False
        blocker, live, idle_seconds = self.hibernation_facts(reg, restart_since=since)
        self.note_unknown(reg, blocker, tracked)
        if blocker:
            return False
        hours = max(1, int(idle_seconds // 3600))
        if reg.get("cli") == "codex":
            retired, detail = self.sessions.unload_codex(reg["session_id"])
        elif live.kind == "bg" and live.job_id and live.job_id == reg.get("term_addr"):
            retired, detail = stop_claude_job(live.job_id, live.home)
            if retired and self.sessions.get(reg, refresh=True).status != "stopped":
                retired, detail = False, "claude stop returned but the job is still running"
        else:
            retired, detail = False, "not a verified Claude background job"
        if not retired:
            self.log(f"could not retire idle worker {reg['name']} [{reg['session_id'][:8]}]: {detail}")
            return False
        self.write_card(reg, spawn, parent, live, born)
        if parent:
            self.store_retirement(parent, reg, live, hours)
        tracked["retired"] = {"at": self.now, "hours": hours}
        self.log(f"retired idle worker {reg['name']} [{reg['session_id'][:8]}] after {hours}h")
        self.save()
        return True

    def check(self, path):
        spawn = object_at(path)
        born = epoch(spawn.get("at"))
        sid = spawn.get("session_id")
        name = spawn.get("name")
        if (not born or sid != path.stem or not SESSION.fullmatch(path.stem)
                or not isinstance(name, str) or not AGENT.fullmatch(name)):
            return
        by = spawn.get("spawned_by") or {}
        parent = self.find_parent(by)
        # A worker whose parent is gone or done gets no notices, but it still ends when it is idle.
        orphan = not parent or inactive(self.entries, parent)
        if orphan and spawn.get("role") != "worker":
            return
        if parent and (parent["name"] == name or parent["session_id"] == sid):
            return
        reg = registration(self.base, name)
        if reg and reg["session_id"] != sid:
            return  # the worker's name now belongs to another task/session
        if not reg:
            reg = {"name": name, "session_id": sid, "cli": spawn.get("cli"), "cwd": spawn.get("dir")}
            if spawn.get("placement") == "bg":
                reg.update(delivery="codexd", term_backend="bg")
        if inactive(self.entries, reg):
            return
        parent_live = SessionState("unknown") if orphan else self.parent_status(parent)
        live = self.sessions.get(reg)
        is_worker = worker_role(spawn, live.cwd or spawn.get("dir") or "", parent_live.cwd or parent.get("cwd"),
                                sess_entry(self.entries, reg))
        if not is_worker:
            self.nonworker_spawn_ids.add(sid)
            return
        self.worker_ids.add(sid)
        tracked = self.state.setdefault(sid, {})
        previous = tracked.get("status")
        if live.status == "unknown" and previous in LIVE and reg.get("cli") == "claude":
            # A previously verified holder disappeared. An ambiguous holder is
            # still a live claimant and is insufficient proof of a dead worker.
            if not self.sessions.holders[sid]:
                live.status = "dead"
        if live.status not in LIVE | {"dead", "stopped"}:
            return
        turn, work = read_turns(live.path, reg.get("cli"))
        retired = tracked.get("retired") or {}
        if retired:
            if live.status in {"dead", "stopped"}:
                tracked.update(status=live.status, state_since=self.now)
                return
            if previous in {"dead", "stopped"}:
                tracked.update(status=live.status, state_since=self.now, restart_since=self.now)
                tracked.pop("retired", None)
            elif max(turn.start, live.since) > retired.get("at", 0):
                tracked["restart_since"] = max(turn.start, live.since)
                tracked.pop("retired", None)
            else:
                return
        if live.status in {"busy", "waiting"} and previous not in {"busy", "waiting"}:
            tracked["busy_since"] = self.now
        if live.status == "waiting":
            stamp = waiting_stamp(self.base, name, max(born, turn.start), self.now)
            spell = [turn.start, live.detail, stamp]
            if previous != "waiting" or tracked.get("waiting_spell") != spell:
                tracked.update(wait_since=stamp or self.now, waiting_spell=spell)
        if live.status != previous:
            tracked.update(status=live.status, state_since=self.now)
        start = turn.start or tracked.get("busy_since", 0)
        if self.retire(reg, spawn, None if orphan else parent, live, born, tracked) or orphan:
            return
        if parent_live.status not in LIVE:
            return
        if live.status in {"idle", "dead", "stopped"}:
            activity = max(born, turn.start, turn.end, turn.error_at, live.since, tracked.get("busy_since", 0))
            if self.now - activity > MAX_IDLE:
                return

        if parent["name"] not in self.mailboxes:
            self.mailboxes[parent["name"]] = read_mailbox(self.base, parent)
        cursors, reports = self.mailboxes[parent["name"]]
        report = reports.get(name)
        if report and int(report.stamp) < int(born):
            report = None
        reported = report and (not start or int(report.stamp) >= int(start))
        seen = tracked.setdefault("sent", {})
        notices = []

        def alert(condition, sig, message, report=None):
            if seen.get(condition) != sig:
                marker = json.dumps([sid, parent["session_id"], condition, sig], separators=(",", ":"))
                notices.append((condition, sig, message, marker, report))

        if live.status == "idle":
            if report and (report.line > cursors[report.room] or self.unread(parent, parent_live, report)):
                alert("report", report.signature, f"{name} has an unread report", report)
            if (work and work.end and int(work.start) >= int(max(born, tracked.get("restart_since", 0)))
                    and self.now - work.end <= MAX_IDLE
                    and (not report or int(report.stamp) < int(work.start))):
                alert("silent", work.start, f"{name} went idle without reporting (last line: {last_line(work.last)})")
        if live.status == "waiting" and self.now - tracked["wait_since"] > WAIT_LIMIT:
            reason = last_line(live.detail) if live.detail else "a dialog or approval"
            alert("waiting", tracked["wait_since"], f"{name} has been waiting over 10 min for {reason}")
        # A cleanly stopped worker (e.g. hibernated by the reaper after a follow-up turn) that has reported at
        # least once is not an alarm; a dead (crashed) one still is unless it reported in this turn.
        if (live.status == "dead" and not reported) or (live.status == "stopped" and not report):
            alert("stopped", tracked["state_since"], f"{name} {live.status} before reporting; inspect: agent-chat status {name}")
        if live.status not in {"busy", "waiting"}:
            kind, line = classify(self.base, turn.error or live.detail)
            if kind in {"error", "limit"}:
                label = "hit a usage limit" if kind == "limit" else "encountered a stream error"
                alert(kind, start or turn.error_at or tracked["state_since"],
                      f"{name} {label} ({last_line(line)})")
        if notices:
            self.notify(parent, notices, seen)

    def hibernate_background_sessions(self):
        if self.reaper_paused and not self.dry:
            return
        for sid, holders in sorted(self.sessions.holders.items()):
            if len(holders) != 1 or sid in self.worker_ids:
                continue
            if sid in self.spawn_ids and sid not in self.nonworker_spawn_ids:
                continue
            record = holders[0]
            job = record.get("jobId") or ""
            if record.get("kind") != "bg" or not SESSION.fullmatch(job):
                continue
            matches = self.agents.get(sid, [])
            if len(matches) == 1:
                reg = dict(matches[0])
            else:
                reg = {"name": sid[:8], "session_id": sid, "cli": "claude",
                       "cwd": record.get("cwd") or ""}
            reg.update(term_backend="bg", term_addr=job)
            blocker, live, idle_seconds = self.hibernation_facts(reg)
            if blocker:
                continue
            minutes = max(1, int(idle_seconds // 60))
            label = reg.get("name") or sid[:8]
            if self.dry:
                self.log(f"would hibernate cold background session {label} [{sid[:8]}] after {minutes}m")
                self.dry_retirements += 1
                continue
            blocker, live, idle_seconds = self.hibernation_facts(reg)
            if blocker:
                continue
            minutes = max(1, int(idle_seconds // 60))
            retired, detail = stop_claude_job(live.job_id, live.home)
            if retired and self.sessions.get(reg, refresh=True).status != "stopped":
                retired, detail = False, "claude stop returned but the job is still running"
            if not retired:
                self.log(f"could not hibernate background session {label} [{sid[:8]}]: {detail}")
                continue
            self.log(f"hibernated cold background session {label} [{sid[:8]}] after {minutes}m")

    def clear_finished_workers(self, spawns):
        """Take workers off the chat's list after days without activity: nobody can wake them by accident any
        more. agent-chat puts one back (without its old mail) when it is written to by name or wakes up."""
        if self.reaper_paused and not self.dry:
            return
        left = CLEAR_PER_PASS       # each one may cost a question to Codex; the next pass goes on
        for path in sorted((self.base / "registry").glob("*.json")):
            if not left:
                return
            reg = registration(self.base, path.stem)
            if not reg:
                continue
            sid = reg["session_id"]
            spawn = object_at(spawns[sid]) if sid in spawns else {}
            if spawn.get("role") != "worker" and sid not in self.worker_ids:
                continue
            seen = [path.stat().st_mtime]
            status = self.base / "status" / path.stem
            if status.exists():
                seen.append(status.stat().st_mtime)
            if self.now - max(seen) < FINISHED_AFTER:
                continue
            left -= 1
            if self.sessions.holders.get(sid) or self.sessions.get(reg).status in {"busy", "waiting"}:
                continue
            days = int((self.now - max(seen)) // 86400)
            if self.dry:
                self.log(f"would take finished worker {path.stem} off the list after {days} days")
                continue
            (self.base / "retired").mkdir(exist_ok=True)
            os.replace(path, self.base / "retired" / path.name)
            self.log(f"took finished worker {path.stem} off the list after {days} days")

    def run(self):
        try:
            folder = self.base / "spawns"
            paths = {path.stem: path for path in folder.glob("*.json")}
            for path in folder.glob("by-session/*.json"):
                paths.setdefault(path.stem, path)
            self.spawn_ids = set(paths)
            for path in paths.values():
                spawn = object_at(path)
                if spawn.get("role") == "session" and spawn.get("explicit") is True:
                    self.nonworker_spawn_ids.add(path.stem)
            self.state = {sid: value for sid, value in self.state.items() if sid in paths and isinstance(value, dict)}
            for path in paths.values():
                try:
                    self.check(path)
                except Exception as error:
                    self.log(f"could not process {path.stem}: {type(error).__name__}: {error}")
            self.hibernate_background_sessions()
            self.clear_finished_workers(paths)
            if self.sessions.daemon_failed:
                self.log(f"Codex workers not looked at in this pass, {self.sessions.daemon_failed}")
            self.save()
            if self.dry:
                self.log(f"workerwatch dry run: {self.dry_notices} proposed notices from {len(paths)} spawn records; "
                         f"{self.dry_retirements} proposed retirements")
        finally:
            self.sessions.close()


def run(base=None, claude_home=None, *, now=None, dry=False):
    base = Path(base or keepalive.BASE)
    claude_home = Path(claude_home or keepalive.CC)
    if (base / "workerwatch.off").exists():
        if dry:
            print("workerwatch dry run: paused")
        return
    now = time.time() if now is None else now
    if dry:
        Watchdog(base, claude_home, now, True).run()
        return
    with (base / "workerwatch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        Watchdog(base, claude_home, now, False).run()


if __name__ == "__main__":
    run(dry="--dry-run" in sys.argv)
