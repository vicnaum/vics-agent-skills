#!/usr/bin/env python3
"""agent-chat keepalive: keep the prompt cache of idle Claude Code sessions warm while a wake is coming.

Why: the main conversation uses Anthropic's 1-hour prompt-cache TTL, counted from the START of the request
that last read or wrote the cache. When an idle session is woken after it expired (a background agent or
command finishing, a peer's agent-chat DM), Claude Code re-writes the WHOLE context at 2x the input price:
~$5-7 for a 700-900k session. A small keep-alive turn sent before the hour is up only READS the cache
(~0.05x input on Opus/Sonnet 5.5: ~$0.15 at 760k) and restarts the timer.

One pass (launchd runs it every 5 min; passes never overlap):
  for every LIVE Claude Code session (~/.claude/sessions/<pid>.json, pid + start time verified)
    - status idle, or "shell" (a background shell runs while the prompt is idle); never busy/waiting
    - its last main-thread request was SENT 45-56 min ago, by THIS process (send time = Claude Code's own
      `api-request` record; without one, the newest earlier user record, which can only overstate the age;
      past ~57 min the cache may be gone and a ping would pay the re-write itself)
    - not rewritten by session-stripper, context >= MIN_CTX
    - and it is waiting for something:
        work          a background Bash / agent / Monitor / Workflow launched by this process has no terminal
                      completion yet (structured toolUseResult ids, replayed in order: revivals, TaskStop)
        coordination  it sent or received an agent-chat DM within DM_WINDOW_H hours
        hold          the user asked to keep it warm (`keepalive hold <session> [hours]`)
        idle          nothing pending: only when IDLE_CAP_H > 0
  -> one keep-alive turn per request through the session's inbox socket (never typed into a terminal),
     re-checked right before sending. The ping says what it is waiting on, so the session can answer
     "KEEPALIVE: stop" when that's no longer true.
  After CHECK_AFTER_H hours of waiting the pass sends one CHECK instead: look at the work (tools allowed) and
  end with "KEEPALIVE: <N>h" (keep waiting N more hours: a long planned run, the user's reply in the morning)
  or "KEEPALIVE: stop". No answer = no more pings until the session does real work again.
  For an active hold, each skip reason is logged once per API request, even if the worker has disappeared.

Usage: keepalive.py [--dry-run] [--any-age] [--verbose]
       keepalive.py hold <session> [hours] | release <session> | holds
       keepalive.py install | uninstall          (the launchd job)
Kill switch: touch ~/.claude/agent-chat/keepalive.off      Log: ~/.claude/agent-chat/keepalive.log
Config (optional): ~/.claude/agent-chat/keepalive.json, e.g. {"IDLE_CAP_H": 6, "CHECK_AFTER_H": 10}
"""
import fcntl
import glob
import json
import os
import plistlib
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HOME = os.path.expanduser("~")
CC = os.path.expanduser(os.environ.get("SESS_CLAUDE_HOME", "~/.claude"))
BASE = os.environ.get("AGENT_CHAT_HOME") or os.path.join(CC, "agent-chat")
LOG = os.path.join(BASE, "keepalive.log")
KILL = os.path.join(BASE, "keepalive.off")
HOLDS = os.path.join(BASE, "keepalive-holds.json")
SENT = os.path.join(BASE, "keepalive-sent.json")    # session -> send time of the request last pinged for
LOCK = os.path.join(BASE, "keepalive.lock")
LABEL = "com.agent-chat.keepalive"
PLIST = os.path.join(HOME, "Library", "LaunchAgents", LABEL + ".plist")
MARKER = "[agent-chat keepalive]"
CHECK_TAG = "CHECK:"
CACHE_EXPIRED = "cache likely expired - a ping would re-write it"
NO_HOLDER = "no live process holds this session"
MULTIPLE_HOLDERS = "multiple live processes claim this session"

CFG = {
    "WINDOW_MIN": 45,      # ping when the last request was sent this many minutes ago...
    "WINDOW_MAX": 56,      # ...and not longer ago
    "MIN_CTX": 50_000,     # smaller contexts are cheap to re-write anyway
    "CHECK_AFTER_H": 10,   # waiting this long -> ask the session to check on the work instead of pinging
    "KEEP_AWAKE": True,    # plugged in, don't let the Mac sleep while a held session is still warm
    "MAX_EXTEND_H": 48,    # longest wait a session may ask for in one CHECK answer
    "DM_WINDOW_H": 12,     # an agent-chat DM within this many hours counts as coordinating
    "IDLE_CAP_H": 0,       # 0 = never keep a session with nothing pending warm
}
try:
    CFG.update(json.load(open(os.path.join(BASE, "keepalive.json"))))
except (OSError, ValueError):
    pass

PRICES = {  # $/MTok input, cache read (for the log's cost estimate only)
    "claude-opus-5-6": (4, 0.2), "claude-sonnet-5-6": (2, 0.1),
    "claude-opus-5-5": (4, 0.2), "claude-sonnet-5-5": (2, 0.1), "claude-fable-5-2": (8, 0.2),
    "claude-haiku-5-5": (0.1, 0.01),
}
# a directive must be a whole line of its own (optionally in backticks), so quoting it mid-sentence is ignored
REPLY = re.compile(r"^[ \t`*]*KEEPALIVE:[ \t]*(stop|(\d+(?:\.\d+)?)[ \t]*h)[ \t`*.]*$", re.I | re.M)
TERMINAL = {"completed", "failed", "stopped", "killed", "error", "errored", "cancelled", "canceled", "timeout",
            "timed_out"}
NOTIF = re.compile(r"<task-notification>(.*?)(?:</task-notification>|$)", re.S)


def log(line):
    os.makedirs(BASE, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {line}\n")


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(data, f)
    os.replace(path + ".tmp", path)


# ---------- pure decision (unit-tested) ----------

def decide(*, status, age_min, ctx, stripped, pending, idle_h, reply=None, checked=False, hold=None, fresh=True,
           exact=True, in_flight=False, cmd_after=False, unacked=False, holders=1, now=None, cfg=CFG):
    """-> (action, reason). action: "ping" | "check" | "skip".
    pending: subset of {"work", "coordination"}; reply: None | "stop" | <epoch until which to keep waiting>;
    checked: a CHECK was already sent since the session's last real activity;
    hold: <epoch> until which the user asked to keep this session warm, overriding pending/answers/caps;
    fresh: the last request was sent by the CURRENT process (after a restart or an in-place strip the cache
    may not match the transcript any more); exact: its send time comes from Claude Code's api-request record;
    in_flight: a newer request was already dispatched; cmd_after: a local slash command (/model, /effort, ...)
    ran after the last request; unacked: the last ordinary ping got no answer; holders: live processes that
    claim this session id."""
    now = now or time.time()
    if status not in ("idle", "shell"):
        return "skip", f"status {status}"
    if holders != 1:
        return "skip", MULTIPLE_HOLDERS if holders else NO_HOLDER
    if age_min is None:
        return "skip", "no API request on record"
    if stripped:
        return "skip", "last request rewritten by session-stripper (cache prefix gone)"
    if not fresh and not (hold and hold > now):
        # A held session keeps being pinged after a plain restart: the prompt cache lives on the API side and
        # the transcript prefix is unchanged (a strip is excluded above), so the ping still hits it.
        return "skip", "no request since this process started (restart / in-place strip: cache state unknown)"
    if not exact:
        return "skip", "no api-request record for the last request: its send time can't be bounded safely"
    if in_flight:
        return "skip", "a newer request is already in flight"
    if cmd_after:
        return "skip", "a slash command (/model, /effort, ...) ran since the last request: cache state unknown"
    if age_min < cfg["WINDOW_MIN"]:
        return "skip", "cache warm, not yet due"
    if age_min > cfg["WINDOW_MAX"]:
        return "skip", CACHE_EXPIRED
    if ctx < cfg["MIN_CTX"]:
        return "skip", "small context"
    if hold and hold > now:
        return "ping", f"held warm by the user until {datetime.fromtimestamp(hold):%a %H:%M}"
    return waiting_decision(pending, idle_h, reply, checked, unacked, now, cfg)


def waiting_decision(pending, idle_h, reply, checked, unacked, now, cfg):
    """The policy for keeping a session warm without a hold, once sending is safe."""
    if reply == "stop":
        return "skip", "the session said nothing is pending (KEEPALIVE: stop)"
    if unacked:
        return "skip", "the last keep-alive got no answer (no ok / KEEPALIVE line): not pinging again"
    if isinstance(reply, (int, float)) and reply > now:
        return "ping", f"session asked to keep waiting until {datetime.fromtimestamp(reply):%a %H:%M}"
    if not pending:
        if cfg["IDLE_CAP_H"] > 0 and idle_h <= cfg["IDLE_CAP_H"]:
            return "ping", "idle"
        return "skip", "nothing pending"
    why = "+".join(sorted(pending))
    if idle_h < cfg["CHECK_AFTER_H"]:
        return "ping", why
    if not checked:
        return "check", f"{why}: waiting {idle_h:.1f} h"
    return "skip", f"{why}: checked after {cfg['CHECK_AFTER_H']} h and the session didn't ask to keep waiting"


def ping_text(waiting_on, idle_h):
    return (f"{MARKER} Keeping your prompt cache warm (idle {idle_h:.1f} h) because you seem to be waiting on: "
            f"{waiting_on}. If that is still right, reply exactly: ok. If nothing is pending for you anymore, "
            f"reply with the single line: KEEPALIVE: stop. This is not a task: no tools, no advisor.")


def check_text(waiting_on, idle_h):
    return (f"{MARKER} {CHECK_TAG} you have been idle {idle_h:.1f} h, apparently waiting on: {waiting_on}. "
            f"Please check (tools allowed, keep it short, no advisor) whether that is still running and making "
            f"progress, or is stuck or finished, and deal with what you find. End your reply with one line on "
            f"its own: `KEEPALIVE: <N>h` if you should keep waiting N more hours (a long planned run, or "
            f"waiting for the user's reply in the morning), or `KEEPALIVE: stop` if nothing is pending.")


# ---------- holds (the user's override) ----------

def load_holds():
    now = time.time()
    return {sid: t for sid, t in read_json(HOLDS, {}).items() if t > now}


def resolve_session(target):
    """agent-chat name | Claude session name | session-id prefix -> live session id (or None)."""
    reg = read_json(os.path.join(BASE, "registry", target + ".json"), {})
    if reg.get("session_id"):
        return reg["session_id"]
    hits = [r["sessionId"] for r in live_sessions()
            if r["sessionId"].startswith(target) or (r.get("name") or "").lower() == target.lower()]
    return hits[0] if len(hits) == 1 else None


def cmd_hold(args):
    holds = load_holds()
    if args[0] == "holds":
        for sid, t in holds.items():
            print(f"{sid}  warm until {datetime.fromtimestamp(t):%a %d %H:%M}")
        return
    if len(args) < 2:
        sys.exit("usage: keepalive hold <agent-name|session name|session-id> [hours] | release <...> | holds")
    sid = resolve_session(args[1])
    if not sid:
        sys.exit(f"no single live session matches '{args[1]}'")
    if args[0] == "release":
        holds.pop(sid, None)
        print(f"released {sid}")
    else:
        hours = float(args[2]) if len(args) > 2 else 24
        holds[sid] = time.time() + hours * 3600
        print(f"{sid} kept warm until {datetime.fromtimestamp(holds[sid]):%a %d %H:%M} (if its cache is still warm)")
    write_json(HOLDS, holds)


# ---------- launchd job ----------

def cmd_install(args):
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True)
    if args[0] == "uninstall":
        if os.path.exists(PLIST):
            os.unlink(PLIST)
        print("uninstalled")
        return
    py = sys.executable  # the interpreter that ran `install` (not realpath: survives Homebrew Cellar bumps)
    os.makedirs(os.path.dirname(PLIST), exist_ok=True)
    os.makedirs(BASE, exist_ok=True)
    with open(PLIST, "wb") as f:
        plistlib.dump({
            "Label": LABEL,
            "ProgramArguments": [py, os.path.realpath(__file__), "--workerwatch"],
            "StartInterval": 300,
            "RunAtLoad": True,
            "EnvironmentVariables": {"AGENT_CHAT_HOME": BASE, "PATH": ":".join([
                os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin", "/usr/local/bin",
                "/usr/bin", "/bin", "/usr/sbin", "/sbin"])},   # claude, codex and jq live outside the system dirs
            "StandardErrorPath": os.path.join(BASE, "keepalive.err"),
        }, f)
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", PLIST], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"launchctl bootstrap failed: {r.stderr.strip()}")
    print(f"installed: a keep-alive pass every 5 min ({py}; log {LOG}; pause: touch {KILL})")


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


# ---------- facts about one session ----------

def proc_start_epoch(pid):
    try:  # ps renders lstart in local time: ask for UTC so DST fall-back can't make it ambiguous
        r = run_bounded(["ps", "-o", "lstart=", "-p", str(pid)], timeout=10,
                        env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
        out = (r[1] if r else "").strip()
        if not out:
            return None
        return datetime.strptime(" ".join(out.split()), "%a %b %d %H:%M:%S %Y").replace(
            tzinfo=timezone.utc).timestamp()
    except (ValueError, OSError):
        return None


def session_record(path):
    r = read_json(path, None)
    if not isinstance(r, dict) or not isinstance(r.get("sessionId"), str) or not isinstance(r.get("procStart"), str):
        return None
    pid, started = r.get("pid"), r.get("procStart")
    if not pid or not started or not r["sessionId"] or os.path.basename(path) != f"{pid}.json":
        return None
    try:  # procStart is UTC in the ctime format
        rec = datetime.strptime(" ".join(started.split()), "%a %b %d %H:%M:%S %Y").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
    real = proc_start_epoch(pid)
    if real is None or abs(real - rec) > 2:
        return None  # pid reused or process gone
    r["_proc_start"], r["_path"] = real, path
    return r


def claude_accounts(home=None):
    """letter -> config folder. "a" is Claude's usual one; sess's settings name the others (claude_profile_b, _c ...)."""
    a = Path(home or CC).absolute()
    state = Path(os.environ.get("SESS_DIR") or a / "sess").expanduser()
    settings = read_json(state / "settings.json", {})
    found = {"a": a}
    for key in sorted(settings) if isinstance(settings, dict) else ():
        extra = settings[key]
        if (not re.fullmatch(r"claude_profile_[b-z]", key) or not isinstance(extra, str) or not extra
                or any(c in extra for c in "\0\r\n")):
            continue
        b = Path(extra).expanduser()
        if (b.is_absolute() and b == b.resolve()
                and not any(b.is_relative_to(other.resolve()) or other.resolve().is_relative_to(b) for other in found.values())
                and not any((b / name).is_symlink() for name in
                            ("sessions", "jobs", "daemon", ".claude.json", ".config.json", "settings.json"))
                and all(not (b / name).is_symlink() or (b / name).resolve() == (a / name).resolve()
                        for name in ("projects", "history.jsonl"))):
            found[key[-1]] = b
    return found


def claude_roots(home=None):
    return tuple(claude_accounts(home).values())


def transcript_roots():
    """Each projects folder once: an account that links the first one's adds nothing."""
    first, *others = claude_roots()
    return (first, *(root for root in others if not (root / "projects").is_symlink()))


def live_sessions(claude_home=None):
    for root in (Path(claude_home),) if claude_home else claude_roots():
        for path in (root / "sessions").glob("*.json"):
            try:
                rec = session_record(str(path))
            except Exception:  # one malformed record never stops discovery
                rec = None
            if rec:
                yield rec


def transcript_path(sid, cwd, claude_home=None):
    roots = (Path(claude_home),) if claude_home else transcript_roots()
    matches = []
    for root in roots:
        projects = root / "projects"
        exact = projects / re.sub(r"[^A-Za-z0-9]", "-", cwd or "") / (sid + ".jsonl")
        if cwd and exact.exists() and exact.resolve().is_relative_to(projects.resolve()):
            matches.append(exact)
            continue
        hits = [path for path in projects.glob(f"*/{sid}.jsonl")
                if path.resolve().is_relative_to(projects.resolve())]
        if hits:
            matches.append(hits[0])
    if len(matches) > 1:
        raise ValueError(f"Multiple Claude profiles contain session {sid}")
    return str(matches[0]) if matches else None


def text_of(content):
    if isinstance(content, str):
        return content
    out = []
    for b in content or []:
        if isinstance(b, dict):
            if b.get("type") == "text":
                out.append(b.get("text", ""))
            elif b.get("type") == "tool_result":
                c = b.get("content")
                out.append(c if isinstance(c, str) else " ".join(
                    x.get("text", "") for x in c or [] if isinstance(x, dict)))
    return " ".join(out)


def strings_in(obj):
    """all string values inside a JSON value, newline-joined (attachment payloads, unescaped)."""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        return "\n".join(strings_in(v) for v in obj.values())
    if isinstance(obj, list):
        return "\n".join(strings_in(v) for v in obj)
    return ""


def prompt_text(content):
    """text of a user record WITHOUT tool results."""
    if isinstance(content, str):
        return content
    return " ".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def describe_call(block):
    i = block.get("input") or {}
    d = i.get("description") or i.get("command") or i.get("prompt") or ""
    d = " ".join(str(d).split())
    return f"{block.get('name', 'task')} \"{d[:70]}\"" if d else block.get("name", "task")


def completions(text):
    """task ids that reached a terminal state in the <task-notification> blocks of one record's text."""
    done = set()
    for block in NOTIF.findall(text):
        st = re.search(r"<status>\s*([A-Za-z_]+)", block)
        terminal = (st and st.group(1).lower() in TERMINAL) or "Monitor expired" in block
        if terminal:
            done.update(i.strip() for i in re.findall(r"<task-id>([A-Za-z0-9_:-]+)</task-id>", block))
    return done


def launch_of(tur):
    """structured toolUseResult -> (launched_id | None, revived_id | None, stopped_id | None)"""
    if not isinstance(tur, dict):
        return None, None, None
    if tur.get("backgroundTaskId"):                              # Bash (flagged or auto-backgrounded)
        return tur["backgroundTaskId"], None, None
    if tur.get("agentId") and tur.get("status") == "async_launched":   # background Agent
        return tur["agentId"], None, None
    if tur.get("taskId") and ((tur.get("status") == "async_launched") or "timeoutMs" in tur):
        return tur["taskId"], None, None                         # Workflow (async_launched) / Monitor
    rev = tur.get("revivedAgentId") or tur.get("resumedAgentId")   # SendMessage resumed a finished agent
    if rev:
        return None, rev, None
    if tur.get("task_id") and "stopped" in str(tur.get("message", "")).lower():   # TaskStop
        return None, None, tur["task_id"]
    return None, None, None


def scan_transcript(path, proc_start, tail_bytes=None):
    """-> dict(age_min, req_sent, ctx, model, stripped, idle_h, pending_tasks{id: desc}, reply, checked, fresh,
    partial). age_min is measured from when the last main-thread request was SENT. tail_bytes: read only the
    end of the file (cheap pre-pass; `partial` says when facts may be missing)."""
    req_sent = last_real = last_prompt_ts = None
    api_req = {}                                 # api-request id -> send time
    last_dispatch = last_dispatch_id = None      # newest main-thread api-request (even without a response yet)
    last_ref = None                              # api-request id the last response belongs to
    exact = False                                # the last response's send time came from its api-request
    cmd_ts = None                                # newest local slash command (/model, /effort, ...)
    started = {}                                 # task id -> when its current launch / revival happened
    launched_by = {}                             # task id -> tool_use id of that launch / revival
    finished_calls = set()                       # (task id, tool_use id) named by a completion
    event_ts = {}                                # notification event -> when it was first queued or shown
    ctx, model, stripped = 0, "", False
    state, desc, calls = {}, {}, {}              # task id -> "running"/"done"; descriptions; tool_use descs
    seen_events = set()                          # each notification event applies once (attachments repeat)
    last_prompt_is_ping = last_prompt_is_check = False
    last_check_ts = last_ping_ts = None
    acked = True                                 # the last ordinary ping got an answer
    stop_seen, extend_until = False, None        # answers since the last real activity
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        partial = bool(tail_bytes and size > tail_bytes)
        if partial:
            f.seek(size - tail_bytes)
            f.readline()  # drop the partial first line (only after a nonzero seek)
        for raw in f:
            try:
                r = json.loads(raw)
            except ValueError:
                continue
            kind = r.get("type")
            ts = parse_ts(r.get("timestamp"))
            if kind == "api-request":
                if r.get("querySource", "repl_main_thread") == "repl_main_thread" and r.get("id") and ts:
                    api_req[r["id"]] = ts
                    if ts >= (last_dispatch or 0):
                        last_dispatch, last_dispatch_id = ts, r["id"]
                continue
            msg = r.get("message") or {}
            # completions: only real notification records (a user turn's own prompt text, or the attachment
            # that delivers a queued one); queue-operation records only tell WHEN an event was first queued;
            # tool results that merely PRINT a notification never complete anything. Each distinct event
            # applies once, and only to a launch/revival that happened before the event itself.
            if b"<task-notification>" in raw and not r.get("isSidechain"):
                if kind == "queue-operation":
                    for block in NOTIF.findall(strings_in(r.get("content")) + "\n" + strings_in(r.get("attachment"))):
                        key = " ".join(block.split())
                        if ts and key not in event_ts:
                            event_ts[key] = ts
                elif kind in ("user", "attachment"):
                    body = prompt_text(msg.get("content")) if kind == "user" else strings_in(r.get("attachment"))
                    for block in NOTIF.findall(body):
                        # same text whether shown as a prompt or inside an attachment; a revived agent's NEW
                        # completion carries a different result, so it is a different event
                        key = " ".join(block.split())
                        if key in seen_events:
                            continue
                        seen_events.add(key)
                        when = event_ts.setdefault(key, ts or 0)
                        # A command that fails at once is queued as finished before its launch is logged:
                        # then the call it names decides, not the time.
                        call_id = re.search(r"<tool-use-id>([A-Za-z0-9_-]+)</tool-use-id>", block)
                        for tid in completions("<task-notification>" + block):
                            if call_id:
                                finished_calls.add((tid, call_id[1]))
                            if when >= started.get(tid, 0) or (tid, launched_by.get(tid)) in finished_calls:
                                state[tid] = "done"
            if kind not in ("user", "assistant") or r.get("isSidechain"):
                continue
            if kind == "user":
                content = msg.get("content")
                is_result = isinstance(content, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
                if ts and is_result is False and not r.get("isMeta"):
                    last_prompt_ts = ts
                if "<command-name>" in prompt_text(content) and ts:
                    cmd_ts = ts  # /model, /effort, /fast, /compact ...: the next request may not hit
                # a new turn's prompt: typed, or from a peer / notification (isMeta + turnOrigin); plain meta
                # records (command caveats, hook context) don't start a turn and must not reset the ping flag
                if not is_result and (not r.get("isMeta") or r.get("turnOrigin")):
                    t = text_of(content)
                    last_prompt_is_ping = MARKER in t
                    last_prompt_is_check = last_prompt_is_ping and CHECK_TAG in t
                    if last_prompt_is_ping:
                        last_ping_ts = ts
                        if last_prompt_is_check:
                            last_check_ts = ts
                        else:
                            acked = False
                if is_result and ts and ts >= proc_start:
                    tid = next((b.get("tool_use_id") for b in content if isinstance(b, dict)
                                and b.get("type") == "tool_result"), None)
                    launched, revived, stopped = launch_of(r.get("toolUseResult"))
                    if launched:
                        state[launched] = "done" if (launched, tid) in finished_calls else "running"
                        started[launched], launched_by[launched] = ts, tid
                        desc[launched] = calls.get(tid, "a background task")
                    if revived:
                        state[revived], started[revived] = "running", ts
                        launched_by[revived] = tid
                        desc.setdefault(revived, f"agent {revived[:8]} (resumed)")
                    if stopped:
                        state[stopped] = "done"
                continue
            # assistant
            for b in msg.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    calls[b.get("id")] = describe_call(b)
                if last_prompt_is_ping and isinstance(b, dict) and b.get("type") == "text":
                    if b.get("text", "").strip().strip("`*.!").lower() == "ok" or REPLY.search(b.get("text", "")):
                        acked = True
                    for m in REPLY.finditer(b.get("text", "")):
                        if m.group(1).lower() == "stop":
                            stop_seen, extend_until = True, None
                        else:
                            extend_until = max(extend_until or 0, (ts or time.time())
                                               + min(float(m.group(2)), CFG["MAX_EXTEND_H"]) * 3600)
                            stop_seen = False
            if r.get("isApiErrorMessage"):
                # the newest dispatch was answered, with an error (usage limit, overload): nothing is in flight
                last_ref = last_dispatch_id
                continue
            u = msg.get("usage")
            if not u or msg.get("model") in (None, "<synthetic>"):
                continue
            ref = r.get("requestRef")
            exact = ref in api_req
            last_ref = ref
            if exact:
                req_sent = api_req[ref]
            else:  # no telemetry (older Claude Code): informational only - decide() refuses to ping on it
                req_sent = min(x for x in (last_prompt_ts, ts) if x) if (last_prompt_ts or ts) else None
            stripped = bool(r.get("strippedBy"))
            model = msg.get("model", "")
            its = [i for i in u.get("iterations") or [] if i.get("type") == "message"]
            src = its[-1] if its else u
            ctx = sum(src.get(k, 0) or 0 for k in
                      ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            if not last_prompt_is_ping:
                last_real = ts
                stop_seen, extend_until = False, None   # real activity: old answers no longer apply
                acked = True
    now = time.time()
    pending = {i: desc.get(i, "a background task") for i, s in state.items() if s == "running" and i in desc}
    return dict(age_min=(now - req_sent) / 60 if req_sent else None, req_sent=req_sent, ctx=ctx, model=model,
                stripped=stripped, idle_h=(now - last_real) / 3600 if last_real else 0.0, pending_tasks=pending,
                reply="stop" if stop_seen else extend_until,
                checked=bool(last_check_ts and (not last_real or last_check_ts > last_real)),
                fresh=bool(req_sent and req_sent >= proc_start), partial=partial, exact=exact,
                # in flight: the newest main-thread dispatch is not the request the last response belongs to
                in_flight=bool(last_dispatch_id and last_dispatch_id != last_ref),
                # a slash command counts until a request DISPATCHED after it has answered
                cmd_after=bool(cmd_ts and (not req_sent or not exact or req_sent <= cmd_ts)),
                unacked=not acked, last_dispatch=last_dispatch)


def turn_ended(path, tail_bytes=2_000_000):
    """True when the main thread's last turn has finished: its newest record is an assistant message that
    stopped for good (end_turn / stop_sequence / max_tokens) with no user prompt or tool result after it.
    A background session whose record says "shell" while this holds is idle at its prompt with a
    background shell running (it has no screen to tell that from a foreground command)."""
    last = None   # "ended" | "open"
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size > tail_bytes:
            f.seek(size - tail_bytes)
            f.readline()
        for raw in f:
            if b'"assistant"' not in raw and b'"user"' not in raw:
                continue
            try:
                r = json.loads(raw)
            except ValueError:
                continue
            if r.get("isSidechain") or r.get("type") not in ("user", "assistant"):
                continue
            if r["type"] == "user":
                if r.get("isMeta") and not r.get("turnOrigin"):
                    continue  # hook context / caveats don't start or continue a turn
                last = "open"
                continue
            msg = r.get("message") or {}
            if r.get("isApiErrorMessage"):
                last = "ended"   # the turn stopped on an API error (usage limit, overload...): Claude is at its prompt
                continue
            if msg.get("model") == "<synthetic>":
                continue
            last = "ended" if msg.get("stop_reason") in ("end_turn", "stop_sequence", "max_tokens") else "open"
    return last == "ended"


def agent_name(sid):
    for f in glob.glob(os.path.join(BASE, "registry", "*.json")):
        r = read_json(f, {})
        if r.get("session_id") == sid:
            return r.get("name")
    return None


def recent_dm(name, hours):
    """-> (peer, hours_ago) of <name>'s latest DM (sent or received) within <hours>, else None."""
    if not name:
        return None
    now = time.time()
    cutoff, best = now - hours * 3600, None
    for f in glob.glob(os.path.join(BASE, "rooms", "*.jsonl")):
        try:
            if os.path.getmtime(f) < cutoff:
                continue
            with open(f, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                if size > 400_000:
                    fh.seek(size - 400_000)
                    fh.readline()
                lines = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            continue
        for l in reversed(lines):
            try:
                m = json.loads(l)
            except ValueError:
                continue
            t = parse_ts(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", m.get("ts", "")))
            if t is None or t < cutoff:
                break
            if m.get("to") not in (None, "*") and name in (m.get("to"), m.get("from")):
                peer = m["from"] if m.get("to") == name else m["to"]
                if not best or t > best[1]:
                    best = (peer, t)
                break
    return (best[0], (now - best[1]) / 3600) if best else None


def inbound_ok(cwd, name, claude_home=None):
    """Same rule as agent-chat's cc_inbound_accepts: prompting modes deliver; bypass needs an explicit accept."""
    try:
        mode = open(os.path.join(BASE, "status", f"{name}.mode")).read().strip() if name else ""
    except OSError:
        mode = ""
    if mode in ("default", "acceptEdits", "auto", "dontAsk"):
        return True
    for f in (os.path.join(cwd or "", ".claude", "settings.local.json"),
              os.path.join(cwd or "", ".claude", "settings.json"), os.path.join(claude_home or CC, "settings.json")):
        v = read_json(f, {}).get("crossSessionInbound") if os.path.exists(f) else None
        if v == "accept":
            return True
        if v in ("hold", "refuse"):
            return False
        # anything else (unset / unrecognised): keep looking, like the shell helper
    return False


def send_message(sock_path, text):
    payload = json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect(sock_path)
        s.sendall(payload.encode())
    finally:
        s.close()


def account_cache_ready(sid, request):
    state = Path(os.environ.get("SESS_DIR") or Path(CC) / "sess").expanduser()
    if (state / "claude-transfers" / sid).exists():
        return False
    moves = read_json(state / "launched.json", {}).get(sid, {}).get("account_history", [])
    return not moves or (request or 0) > moves[-1]["at"]


def evaluate(r, holds, holders=1, full=False):
    """-> (action, line, text, facts, reason) for one live session record."""
    sid, cwd, status = r["sessionId"], r.get("cwd"), r.get("status", "?")
    label = session_label(sid, r.get("name"))
    root = Path(r["_path"]).parent.parent if r.get("_path") else None
    path = transcript_path(sid, cwd, root)
    if not path:
        return "skip", f"{label}: no transcript", None, None, "no transcript"
    hold = holds.get(sid)
    if status == "busy" and turn_ended(path):
        # "False busy": Claude keeps status busy while subagents/background work run, but the main turn has
        # ended and the prompt is idle; nothing keeps the cache warm, so treat it like a background shell.
        status = "shell"
    blocked = None
    if status not in ("idle", "shell"):
        blocked = f"status {status}"
    elif holders != 1:
        blocked = MULTIPLE_HOLDERS if holders else NO_HOLDER
    if blocked and not hold:
        return "skip", f"{label}: skip ({blocked})", None, None, blocked
    # Held skips need the request identity and the ordinary waiting decision for their diagnostics.
    if not full and not hold:
        facts = scan_transcript(path, r["_proc_start"], tail_bytes=4_000_000)
        # the tail pre-pass may miss facts (an old launch, the request record): it only rules a session OUT
        # on a send time proven by its api-request record that is clearly outside the window
        margin = 20
        if facts["exact"] and facts["age_min"] is not None and (
                facts["stripped"] or not (CFG["WINDOW_MIN"] - margin <= facts["age_min"] <= CFG["WINDOW_MAX"] + margin)):
            _, why = decide(status=status, age_min=facts["age_min"], ctx=10**9, stripped=facts["stripped"],
                            pending={"work"}, idle_h=0)
            return "skip", f"{label}: request sent {facts['age_min']:.0f}m ago -> SKIP ({why})", None, None, why
    facts = scan_transcript(path, r["_proc_start"])
    if not account_cache_ready(sid, facts["req_sent"]):
        reason = "waiting for a request on the new account"
        return "skip", f"{label}: {reason}", None, None, reason
    name = agent_name(sid)
    pending, waiting = set(), []
    if hold:
        waiting.append("the user asked to keep this session warm until they are back")
    if facts["pending_tasks"]:
        pending.add("work")
        waiting += list(facts["pending_tasks"].values())[:4]
    if status == "shell":
        pending.add("work")
        if not facts["pending_tasks"]:
            waiting.append("a background shell")
    dm = recent_dm(name, CFG["DM_WINDOW_H"])
    if dm:
        pending.add("coordination")
        waiting.append(f"agent-chat with {dm[0]} (last DM {dm[1]:.1f} h ago)")
    if hold:
        ordinary, _ = waiting_decision(pending, facts["idle_h"], facts["reply"], facts["checked"],
                                       facts["unacked"], time.time(), CFG)
        facts["hold_only"] = ordinary == "skip"
    action, why = decide(status=status, age_min=facts["age_min"], ctx=facts["ctx"], stripped=facts["stripped"],
                         pending=pending, idle_h=facts["idle_h"], reply=facts["reply"], checked=facts["checked"],
                         hold=hold, fresh=facts["fresh"], exact=facts["exact"], in_flight=facts["in_flight"],
                         cmd_after=facts["cmd_after"], unacked=facts["unacked"], holders=holders)
    if action != "skip" and not inbound_ok(cwd, name, root):
        action, why = "skip", "inbox won't accept outside messages (crossSessionInbound)"
    sock = r.get("messagingSocketPath")
    if action != "skip" and not (sock and os.path.basename(sock) == f"{r['pid']}.sock" and os.path.exists(sock)):
        action, why = "skip", "no live inbox socket"
    waiting_on = "; ".join(waiting) or "nothing specific (idle keep-alive)"
    pin, prd = PRICES.get(facts["model"], (4, 0.2))
    cost = f"ping ~${facts['ctx'] * prd / 1e6 + 0.01:.2f} vs re-write ~${facts['ctx'] * pin * 2 / 1e6:.2f}"
    age = "-" if facts["age_min"] is None else f"{facts['age_min']:.0f}m"
    line = (f"{label}: {status}, request sent {age} ago, ctx {facts['ctx'] // 1000}k, idle "
            f"{facts['idle_h']:.1f}h, waiting on: {waiting_on} -> {action.upper()} ({why}) [{cost}]")
    text = (check_text if action == "check" else ping_text)(waiting_on, facts["idle_h"]) if action != "skip" else None
    return action, line, text, facts, why


def session_label(sid, name=None):
    return f"{name or sid[:8]} [{sid[:8]}]"


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "turn-ended":   # used by agent-chat for background sessions
        sys.exit(0 if os.path.exists(sys.argv[2]) and turn_ended(sys.argv[2]) else 1)
    if len(sys.argv) > 1 and sys.argv[1] in ("hold", "release", "holds"):
        return cmd_hold(sys.argv[1:])
    if len(sys.argv) > 1 and sys.argv[1] in ("install", "uninstall"):
        return cmd_install(sys.argv[1:])
    dry = "--dry-run" in sys.argv
    verbose = dry or "--verbose" in sys.argv
    try:
        run_keepalive(dry, verbose)
    finally:
        if "--workerwatch" in sys.argv:
            # The installed job drives both passes. Either can be paused independently.
            try:
                import workerwatch
                workerwatch.run(BASE, CC, dry=dry)
            except Exception as error:
                worker_log = os.path.join(BASE, "workerwatch.log")
                with open(worker_log, "a") as out:
                    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] pass failed: {error}", file=out)


def run_keepalive(dry, verbose):
    if dry and "--any-age" in sys.argv:  # test aid: show the full decision for every session, ignoring cache age
        CFG["WINDOW_MIN"], CFG["WINDOW_MAX"] = 0, 10**9
    if os.path.exists(KILL) and not dry:
        if verbose:
            print(f"keepalive disabled ({KILL} exists)")
        return
    os.makedirs(BASE, exist_ok=True)
    with open(LOCK, "a") as lock:
        if not dry:
            try:  # never two passes at once (launchd + a manual run): no double pings
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                verbose and print("another keepalive pass is running")
                return
        run_pass(dry, verbose)


AWAKE_SECS = 900    # outlives a late pass; without holds the last assertion simply runs out


def keep_awake():
    """Plugged in, stop the Mac from idle-sleeping until well past the next pass: a sleeping Mac sends no pings
    and every held cache expires. -s only applies on AC power, and the display may still turn off.
    A new session: launchd ends what is left in the job's process group when the pass exits."""
    try:
        subprocess.Popen(["/usr/bin/caffeinate", "-s", "-t", str(AWAKE_SECS)], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        log(f"could not keep the Mac awake: {e}")


def run_pass(dry, verbose):
    holds = load_holds()
    held_warm = False
    sent = read_json(SENT, {})
    skip_path = os.path.join(BASE, "keepalive-skipped.json")
    previous_skips = read_json(skip_path, {})
    skipped = {}
    if isinstance(previous_skips, dict):
        skipped = {sid: entry for sid, entry in previous_skips.items() if sid in holds and isinstance(entry, dict)}

    def record_skip(sid, label, reason, facts=None, recheck=False):
        if dry:
            return
        if sid not in holds:
            if recheck:
                log(f"SKIP {label}: {reason}")
            return
        has_facts = facts is not None
        facts = facts or {}
        previous = skipped.get(sid, {})
        request = facts.get("last_dispatch") or facts.get("req_sent")
        if request is None:  # retain the last known request if the process or transcript vanished
            request = max(previous.get("request") or 0, sent.get(sid) or 0) or None
        reasons = previous.get("reasons", []) if previous.get("request") == request else []
        if reason in reasons:
            return
        skipped[sid] = {"request": request, "reasons": [*reasons, reason]}
        write_json(skip_path, skipped)
        note = "hold ignored" if facts.get("hold_only", not has_facts) else "held"
        age = facts.get("age_min")
        timing = f" (request sent {age:.0f}m ago)" if age is not None else ""
        log(f"SKIP {label}: {note}: {reason}{timing}")

    sessions = list(live_sessions())
    holders = {}
    for r in sessions:
        holders[r["sessionId"]] = holders.get(r["sessionId"], 0) + 1
    for r in sessions:
        sid = r["sessionId"]
        label = session_label(sid, r.get("name"))
        try:
            action, line, _, facts, reason = evaluate(r, holds, holders[sid])
            if sid in holds and not held_warm and facts and facts["age_min"] is not None \
                    and facts["age_min"] <= CFG["WINDOW_MAX"]:
                held_warm = True
                if not dry and CFG["KEEP_AWAKE"]:
                    keep_awake()
            if action != "skip" and sent.get(sid) == facts["req_sent"]:
                action, reason = "skip", "already pinged for this request"
                line += f" - {reason}"
            if verbose:
                print(("* " if action != "skip" else "- ") + line)
            if action == "skip":
                record_skip(sid, label, reason, facts)
                continue
            if dry:
                continue
            # re-check everything right before sending (the pass may have been slow, a turn may have started):
            # fresh session record, a unique live holder, then the full decision again on a fresh full scan
            again = session_record(r["_path"])
            now_holders = sum(1 for x in live_sessions() if x["sessionId"] == sid)
            if not again or again.get("sessionId") != sid:
                record_skip(sid, label, "session record changed just before sending", facts, recheck=True)
                continue
            action2, line2, text2, facts2, reason2 = evaluate(again, holds, now_holders, full=True)
            if action2 == "skip":
                record_skip(sid, label, reason2, facts2 or facts, recheck=True)
                continue
            if facts2["req_sent"] != facts["req_sent"]:
                record_skip(sid, label, "request changed during the re-check", facts2, recheck=True)
                continue
            # the slow reads are done: sample status / holder once more, then the deadline AT the write
            last = session_record(r["_path"])
            if (not last or last.get("sessionId") != sid or last.get("status") not in ("idle", "shell")
                    or sum(1 for x in live_sessions() if x["sessionId"] == sid) != 1):
                record_skip(sid, label, "session changed during the re-check", facts2, recheck=True)
                continue
            if not account_cache_ready(sid, facts2["req_sent"]):
                record_skip(sid, label, "account changed before sending", facts2, recheck=True)
                continue
            # reserve first (under the pass lock): a failed state write can never lead to a second ping
            sent[sid] = facts2["req_sent"]
            write_json(SENT, sent)
            if (time.time() - facts2["req_sent"]) / 60 > CFG["WINDOW_MAX"]:
                record_skip(sid, label, CACHE_EXPIRED, facts2, recheck=True)
                continue
            try:
                send_message(last["messagingSocketPath"], text2)
            except (FileNotFoundError, ConnectionRefusedError) as e:  # certainly not delivered: release
                sent.pop(sid, None)
                write_json(SENT, sent)
                raise e
            log(f"{action2.upper()} {line2}")
        except Exception as e:  # one broken session (vanished transcript, odd record) never aborts the pass
            log(f"FAIL {r.get('name') or sid[:8]} [{sid[:8]}]: {type(e).__name__}: {e}")
            verbose and print(f"- {sid[:8]}: error {type(e).__name__}: {e}")
    for sid in holds.keys() - holders.keys():
        label = session_label(sid, agent_name(sid))
        if verbose:
            print(f"- {label}: {NO_HOLDER}")
        record_skip(sid, label, NO_HOLDER)


if __name__ == "__main__":
    main()
