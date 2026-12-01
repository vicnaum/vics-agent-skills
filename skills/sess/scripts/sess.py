#!/usr/bin/env python3
"""sess: session states for Claude Code sessions, and `park`.

States (per lineage: a session and the forks the stripper made from it):
  active   (default) - you'll be back soon
  parked   - put away: distilled into PARK NOTES, stripped into a fork, process stopped; resume the fork later
  done     - finished; hide it

park <session> [--notes | --no-notes] [--force] [--dry-run]
  1. notes (optional): asks the session, through its inbox, to write PARK NOTES as its reply and end the turn.
     Costs one turn: a cache read when the cache is warm (cents), a full context re-write when it's cold
     (~2x input price, e.g. ~$6 at 760k): sess shows the price and, if cold, needs --notes or --no-notes.
  2. strips the session into a fork with session-stripper (tool output, thinking, superseded attachments go;
     every word of the dialogue stays, including the notes) and verifies the fork
  3. stops the old process (refuses while background work runs or the session is busy, unless --force)
  4. records the lineage as parked, with the notes as its card (~/.claude/sess/cards/)
  Resume later: claude -r <fork-id>   (in its project folder; sess prints it)

state <session> active|parked|done      set a state by hand
ls [--all]                              sessions with state, liveness, context and cache
card <session>                          print the park notes

<session> = agent-chat name | Claude session title | session-id (prefix) | path to a .jsonl
"""
import glob
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.realpath(__file__))
SKILLS = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(SKILLS, "agent-chat", "scripts"))
import keepalive as ka  # noqa: E402  (session discovery, transcript facts, inbox sending)

CC = os.path.expanduser("~/.claude")
SESS = os.path.join(CC, "sess")
STATE = os.path.join(SESS, "state.json")
CARDS = os.path.join(SESS, "cards")
STRIPPER = os.path.join(SKILLS, "session-stripper", "scripts", "stripper.py")
BEGIN, END = "<<<PARK NOTES>>>", "<<<END PARK NOTES>>>"
NOTES_TIMEOUT = 15 * 60


def notes_prompt(orig_sid, agent):
    reg = f"if agent-chat hasn't rebound the name, run `agent-chat register {agent}` first, " if agent else ""
    return (
        f"[sess park] Victor is parking this session: right after your reply it will be stripped of tool output "
        f"and thinking (every word of the dialogue stays) and closed; he'll resume the stripped copy later. "
        f"Write PARK NOTES now as your reply. No tools, no advisor, no subagents. Use exactly this shape:\n"
        f"{BEGIN}\n"
        f"## Where we are\n(2-5 lines)\n"
        f"## Open items / next steps\n"
        f"## Key facts that live only in tool output or files\n(numbers, names, IDs, findings - each with a "
        f"pointer to re-read it: file path[:line], URL, or command)\n"
        f"## Decisions (one line each, with the why)\n"
        f"## Dates / deadlines\n"
        f"## On resume\n({reg}what to re-check first)\n"
        f"{END}\n"
        f"Keep it under ~1500 words. The full pre-park transcript stays on disk as session {orig_sid}, so "
        f"anything else can be looked up there.")


# ---------- state ----------

def load_state():
    return ka.read_json(STATE, {"lineages": {}})


def save_state(st):
    ka.write_json(STATE, st)


def lineage_of(sid, st):
    for lid, l in st["lineages"].items():
        if sid == lid or sid in l.get("sessions", []):
            return lid
    return None


def set_state(st, sid, state, **extra):
    lid = lineage_of(sid, st) or sid
    l = st["lineages"].setdefault(lid, {"sessions": [sid], "current": sid})
    if sid not in l["sessions"]:
        l["sessions"].append(sid)
    l.update(state=state, since=time.time(), **extra)
    return lid


# ---------- resolving a session ----------

def find_transcript(sid):
    hits = glob.glob(os.path.join(CC, "projects", "*", sid + ".jsonl"))
    return hits[0] if hits else None


def resolve(target):
    """-> (sid, transcript path, live record or None)"""
    if target.endswith(".jsonl") and os.path.exists(target):
        sid = os.path.basename(target)[:-6]
        return sid, target, next((r for r in ka.live_sessions() if r["sessionId"] == sid), None)
    sid = ka.resolve_session(target)
    if not sid:
        hits = [os.path.basename(p)[:-6] for p in glob.glob(os.path.join(CC, "projects", "*", target + "*.jsonl"))]
        sid = hits[0] if len(hits) == 1 else None
    if not sid:
        sys.exit(f"sess: no single session matches '{target}'")
    live = [r for r in ka.live_sessions() if r["sessionId"] == sid]
    if len(live) > 1:
        sys.exit(f"sess: {len(live)} live processes hold {sid} - refusing")
    path = find_transcript(sid)
    if not path:
        sys.exit(f"sess: no transcript for {sid}")
    return sid, path, (live[0] if live else None)


def transcript_meta(path):
    """-> (cwd, title) from the transcript itself (for sessions that aren't running)."""
    cwd = title = title_kind = None
    with open(path, "rb") as f:
        for raw in f:
            if not cwd and b'"cwd"' in raw:
                try:
                    cwd = json.loads(raw).get("cwd")
                except ValueError:
                    pass
            if b'"custom-title"' in raw or b'"ai-title"' in raw or b'"agent-name"' in raw:
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                t = r.get("customTitle") or r.get("aiTitle") or r.get("agentName") or r.get("title")
                if t and (r.get("type") == "custom-title" or not title or title_kind != "custom-title"):
                    title, title_kind = t, r.get("type")
    return cwd, title


def money(facts):
    pin, prd = ka.PRICES.get(facts["model"], (4, 0.2))
    return facts["ctx"] * prd / 1e6 + 0.05, facts["ctx"] * pin * 2 / 1e6   # warm turn, cold re-write


def notes_in(path, after_ts=0):
    """latest PARK NOTES text written by the assistant (after after_ts), or None."""
    found = None
    with open(path, "rb") as f:
        for raw in f:
            if END.encode() not in raw or b'"assistant"' not in raw:
                continue
            try:
                r = json.loads(raw)
            except ValueError:
                continue
            if r.get("type") != "assistant" or (ka.parse_ts(r.get("timestamp")) or 0) < after_ts:
                continue
            for b in (r.get("message") or {}).get("content") or []:
                t = b.get("text", "") if isinstance(b, dict) else ""
                if BEGIN in t and END in t:
                    found = t[t.index(BEGIN):t.index(END) + len(END)]
    return found


# ---------- park ----------

def stop_process(rec, force=False):
    pid = rec["pid"]
    again = ka.session_record(rec["_path"])
    ok = ("idle", "shell") if force else ("idle",)   # "shell" = idle prompt while a background shell runs
    if not again or again["sessionId"] != rec["sessionId"] or again.get("status") not in ok:
        raise RuntimeError(f"session state changed before stopping (now: {again and again.get('status')})")
    if rec.get("kind") not in (None, "interactive") and rec.get("jobId"):
        r = subprocess.run(["claude", "stop", rec["jobId"]], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"claude stop {rec['jobId']} failed: {r.stderr.strip()}")
        # drop the old job from agent view: `claude attach <job>` would resume the UNSTRIPPED original.
        # The transcript stays on disk (claude --resume still finds it).
        for _ in range(10):
            if subprocess.run(["claude", "rm", rec["jobId"]], capture_output=True, text=True).returncode == 0:
                return f"background job {rec['jobId']} stopped and removed from agent view"
            time.sleep(1)
        return f"background job {rec['jobId']} stopped (still listed in agent view: claude rm {rec['jobId']})"
    os.kill(pid, signal.SIGTERM)
    for _ in range(20):
        time.sleep(0.5)
        if ka.session_record(rec["_path"]) is None:
            return f"process {pid} exited"
    raise RuntimeError(f"process {pid} still running 10 s after SIGTERM - left as is (the fork is ready)")


def cmd_park(args):
    if "--self" in args:  # /park inside a session: this session, notes already written in this turn
        sid_env = os.environ.get("CLAUDE_CODE_SESSION_ID")
        if not sid_env:
            sys.exit("sess: --self needs CLAUDE_CODE_SESSION_ID (run it from inside a Claude Code session)")
        args = [a for a in args if a != "--self"] + [sid_env, "--notes-written"]
    if "--detach" in args:  # outlive the calling session: it gets stopped at the end
        os.makedirs(SESS, exist_ok=True)
        log = open(os.path.join(SESS, "park.log"), "a")
        log.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] park {' '.join(args)}\n")
        log.flush()
        subprocess.Popen([sys.executable, os.path.realpath(__file__), "park"] + [a for a in args if a != "--detach"],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        print(f"sess: parking in the background once this turn ends (log: {os.path.join(SESS, 'park.log')})")
        return
    target = next((a for a in args if not a.startswith("--")), None)
    if not target:
        sys.exit("usage: sess park <session> [--notes|--no-notes] [--force] [--dry-run]")
    want_notes = True if "--notes" in args else False if "--no-notes" in args else None
    force, dry = "--force" in args, "--dry-run" in args
    written = "--notes-written" in args
    sid, path, rec = resolve(target)
    if written:
        return park_after_own_notes(sid, path, rec)
    st = load_state()
    facts = ka.scan_transcript(path, rec["_proc_start"] if rec else 0)
    warm_cost, cold_cost = money(facts)
    age = facts["age_min"]
    warm = bool(rec and age is not None and facts["exact"] and facts["fresh"] and age < 50 and not facts["stripped"])
    status = rec.get("status") if rec else "not running"
    name = (rec or {}).get("name") or transcript_meta(path)[1] or sid[:8]
    agent = ka.agent_name(sid)
    print(f"{name} [{sid[:8]}]: {status}, context {facts['ctx'] // 1000}k, last request "
          f"{'-' if age is None else f'{age:.0f} min ago'} -> cache {'WARM' if warm else 'cold'}")

    # refusals
    if rec and status not in ("idle",) and not force:
        sys.exit(f"sess: it is {status} - park it when it's idle (or --force)")
    if facts["pending_tasks"] and not force:
        sys.exit("sess: background work is still running: " + "; ".join(facts["pending_tasks"].values())
                 + "\n  stopping the session would kill it. Wait for it, or --force.")
    if agent and ka.recent_dm(agent, 12):
        print(f"  note: '{agent}' exchanged agent-chat DMs in the last 12 h. "
              "New DMs will wait for the agent to resume and rebind its name.")

    # notes: price it
    if want_notes is None:
        if not rec:
            want_notes = False
        elif warm:
            want_notes = True
            print(f"  park notes: one turn on a warm cache, ~${warm_cost:.2f}")
        else:
            sys.exit(f"sess: the cache is cold. Park notes would re-write the whole context first: ~${cold_cost:.2f}.\n"
                     f"  sess park {target} --notes      pay it, and get notes\n"
                     f"  sess park {target} --no-notes   strip only ($0); the full original stays on disk as {sid}")
    if want_notes and not rec:
        sys.exit("sess: it isn't running, so it can't write notes - use --no-notes")
    if dry:
        print(f"  dry run: would {'ask for park notes, then ' if want_notes else ''}strip into a fork, "
              f"{'stop the process, ' if rec else ''}and mark it parked")
        return

    # 1. notes
    notes = None
    if want_notes:
        if not ka.inbound_ok(rec.get("cwd"), agent):
            sys.exit("sess: its inbox won't take outside messages (crossSessionInbound) - ask it yourself to write "
                     "park notes, then run: sess park <session> --no-notes")
        asked = time.time()
        ka.send_message(rec["messagingSocketPath"], notes_prompt(sid, agent))
        print("  asked for park notes ...", flush=True)
        deadline = asked + NOTES_TIMEOUT
        while time.time() < deadline:
            time.sleep(5)
            again = ka.session_record(rec["_path"])
            if not again:
                sys.exit("sess: the session exited while writing notes - nothing was stripped")
            notes = notes_in(path, asked - 5)
            if notes and again.get("status") in ("idle", "shell"):
                break
        if not notes:
            sys.exit("sess: no park notes after 15 min - nothing was stripped")
        print(f"  notes written ({len(notes)} chars)")
    finish_park(sid, path, rec, facts, name, agent, notes, st, force)


def park_after_own_notes(sid, path, rec):
    """/park flow: the session wrote its PARK NOTES this turn and started us detached. Wait for its turn to
    end, then strip, verify and stop it."""
    print(f"[{datetime.now():%H:%M:%S}] waiting for {sid[:8]} to finish its turn", flush=True)
    deadline = time.time() + NOTES_TIMEOUT
    while time.time() < deadline:
        time.sleep(3)
        rec = next((r for r in ka.live_sessions() if r["sessionId"] == sid), None)
        if not rec:
            break  # already gone: strip anyway, the notes are on disk
        if rec.get("status") == "idle":
            time.sleep(2)  # let the last records land
            break
    else:
        sys.exit("sess: the session never went idle - nothing was stripped")
    notes = notes_in(path, time.time() - 3600)
    if not notes:
        sys.exit("sess: no PARK NOTES found in this session's last hour - nothing was stripped")
    facts = ka.scan_transcript(path, rec["_proc_start"] if rec else 0)
    if facts["pending_tasks"]:
        sys.exit("sess: background work is still running: " + "; ".join(facts["pending_tasks"].values())
                 + " - not parking (run `sess park <session> --no-notes --force` to override)")
    name = (rec or {}).get("name") or sid[:8]
    finish_park(sid, path, rec, facts, name, ka.agent_name(sid), notes, load_state())


def finish_park(sid, path, rec, facts, name, agent, notes, st, force=False):
    # 2. strip into a fork
    r = subprocess.run([sys.executable, STRIPPER, "strip-all", path, "--new-fork"], capture_output=True, text=True)
    m = re.search(r"claude -r ([0-9a-f-]{36})", r.stdout + r.stderr)
    if r.returncode or not m:
        sys.exit(f"sess: strip failed - nothing else was done\n{(r.stdout + r.stderr)[-1500:]}")
    fork = m.group(1)
    fork_path = find_transcript(fork)
    v = subprocess.run([sys.executable, STRIPPER, "verify", fork_path], capture_output=True, text=True)
    if v.returncode:
        sys.exit(f"sess: the fork {fork} fails verify - the original is untouched and still running\n{v.stdout[-800:]}")
    if notes and not notes_in(fork_path):
        sys.exit(f"sess: the park notes are not in the fork {fork} - not stopping anything")
    fk = ka.scan_transcript(fork_path, 0)
    print(f"  stripped: {facts['ctx'] // 1000}k -> ~{fk['ctx'] // 1000}k (fork {fork})")

    # 3. stop the old process
    stopped = "was not running"
    if rec:
        try:
            stopped = stop_process(rec, force)
        except Exception as e:
            sys.exit(f"sess: park failed while stopping the original: {e}")

    # 4. record
    cwd = (rec or {}).get("cwd") or transcript_meta(path)[0] or ""
    lid = set_state(st, sid, "parked", current=fork, name=name, agent=agent, cwd=cwd,
                    parked_ctx=facts["ctx"], fork_ctx=fk["ctx"])
    l = st["lineages"][lid]
    if fork not in l["sessions"]:
        l["sessions"].append(fork)
    if notes:
        os.makedirs(CARDS, exist_ok=True)
        card = os.path.join(CARDS, f"{lid}.md")
        with open(card, "w") as f:
            f.write(f"# {name}\nparked {datetime.now():%Y-%m-%d %H:%M} · resume: claude -r {fork}\n\n{notes}\n")
        l["card"] = card
    save_state(st)
    bg = bool(rec and rec.get("kind") not in (None, "interactive") and rec.get("jobId"))
    l["background"] = bg
    save_state(st)
    how = f"claude --bg --resume {fork}" if bg else f"claude -r {fork}"
    print(f"  {stopped}; parked.\n  resume: cd {cwd} && {how}")


# ---------- the rest ----------

def cmd_state(args):
    if len(args) != 2 or args[1] not in ("active", "parked", "done"):
        sys.exit("usage: sess state <session> active|parked|done")
    sid, _, _ = resolve(args[0])
    st = load_state()
    lid = set_state(st, sid, args[1])
    save_state(st)
    print(f"{sid[:8]} (lineage {lid[:8]}): {args[1]}")


def cmd_card(args):
    sid, _, _ = resolve(args[0])
    st = load_state()
    l = st["lineages"].get(lineage_of(sid, st) or "", {})
    if not l.get("card"):
        sys.exit("sess: no park notes for that session")
    print(open(l["card"]).read())


def cmd_ls(args):
    st = load_state()
    live = {r["sessionId"]: r for r in ka.live_sessions()}
    rows = []
    for sid, r in live.items():
        lid = lineage_of(sid, st)
        state = st["lineages"][lid]["state"] if lid else "active"
        if state == "parked":   # resumed after parking: it's active again
            set_state(st, sid, "active")
            state = "active"
        rows.append((sid, r.get("name") or sid[:8], state, r.get("status", "?"), r.get("cwd", "")))
    for lid, l in st["lineages"].items():
        cur = l.get("current", lid)
        if cur in live or (l.get("state") == "done" and "--all" not in args):
            continue
        rows.append((cur, l.get("name") or cur[:8], l.get("state", "active"), "closed", l.get("cwd") or ""))
    save_state(st)
    for sid, name, state, status, cwd in sorted(rows, key=lambda x: (x[2] != "active", x[3] == "closed", x[1])):
        p = find_transcript(sid)
        info = ""
        if p:
            f = ka.scan_transcript(p, live[sid]["_proc_start"] if sid in live else 0, tail_bytes=4_000_000)
            # warm only if THIS process sent the request (a resumed fork carries the original's old timestamps)
            cache = ("warm %dm left" % max(0, 60 - f["age_min"])) if (sid in live and f["age_min"] is not None
                                                                      and f["fresh"] and f["age_min"] < 60) else "cold"
            info = f"{f['ctx'] // 1000:>4}k  {cache}"
        mark = {"active": "🟢", "parked": "⏸ ", "done": "✅"}.get(state, "  ")
        print(f"{mark} {state:7s} {status:9s} {info:18s} {name[:40]:40s} {sid[:8]}  {cwd.replace(os.path.expanduser('~'), '~')}")


def main():
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help", "help"):
        print(__doc__)
        return
    cmd, args = sys.argv[1], sys.argv[2:]
    {"park": cmd_park, "state": cmd_state, "card": cmd_card, "ls": cmd_ls}.get(
        cmd, lambda a: sys.exit(f"sess: unknown command {cmd}"))(args)


if __name__ == "__main__":
    main()
