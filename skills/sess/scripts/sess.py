#!/usr/bin/env python3
"""sess: session states for Claude Code sessions, and `park`.

States (per branch: a session and its continuations):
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
  4. records the branch as parked, with the notes in ~/.claude/sess/state.json
  Resume later: claude -r <fork-id>   (in its project folder; sess prints it)

slim <session>|me [--mode strip|stripmail|offload|distill|smart] [--keep N] [--by <name>] [--wait|--no-wait]
  Asks the running sess web app to slim a session the way its Slim button does: when the session is idle (a busy
  one is queued until its turn ends; `me` always runs after the current turn), stop it and verify it's gone, fork
  it smaller, resume the fork in the same account, and move its agent-chat name, workers and keep-warm. The new copy
  gets one message to continue. Waits for the result when the target is idle; else prints a request id:
  sess slim --status <id> | --cancel <id>.  Exit 3: sess isn't running, so slim by hand (session-stripper + respawn).

state <session> active|parked|done      set a state by hand
done <session>                          archive the branch
ls [--all]                              sessions with state, liveness, context and cache
card <session>                          print the park notes

<session> = agent-chat name | Claude session title | session-id (prefix) | path to a .jsonl
"""
import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from sess_branches import branch_heads, first_prompt, lineage_title, real_title, transcript_titles
from sess_state import SESS_DIR, park_permission
from sess_api import STORE, live_sessions, stop_process, strip_all, verify

HERE = os.path.dirname(os.path.realpath(__file__))
SKILLS = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(SKILLS, "agent-chat", "scripts"))
import keepalive as ka  # noqa: E402  (session discovery, transcript facts, inbox sending)

SESS = str(SESS_DIR)
BEGIN, END = "<<<PARK NOTES>>>", "<<<END PARK NOTES>>>"
NOTES_TIMEOUT = 15 * 60


def notes_prompt(orig_sid, agent):
    reg = f"if agent-chat hasn't rebound the name, run `agent-chat register {agent}` first, " if agent else ""
    return (
        f"[sess park] The user is parking this session: right after your reply it will be stripped of tool output "
        f"and thinking (every word of the dialogue stays) and closed; they'll resume the stripped copy later. "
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


# ---------- resolving a session ----------

def find_transcript(sid):
    return ka.transcript_path(sid, None)


def resolve(target):
    """-> (sid, transcript path, live record or None)"""
    if target.endswith(".jsonl") and os.path.exists(target):
        sid = os.path.basename(target)[:-6]
        return sid, target, next((r for r in live_sessions() if r["sessionId"] == sid), None)
    sid = ka.resolve_session(target)
    if not sid:
        hits = [path.stem for root in ka.transcript_roots() for path in (root / "projects").glob("*/" + target + "*.jsonl")]
        sid = hits[0] if len(hits) == 1 else None
    if not sid:
        sys.exit(f"sess: no single session matches '{target}'")
    live = [r for r in live_sessions() if r["sessionId"] == sid]
    if len(live) > 1:
        sys.exit(f"sess: {len(live)} live processes hold {sid} - refusing")
    path = find_transcript(sid)
    if not path:
        sys.exit(f"sess: no transcript for {sid}")
    return sid, path, (live[0] if live else None)


def transcript_meta(path):
    """Find the project and first prompt used to distinguish previews from actual titles."""
    cwd = first = None
    with open(path, "rb") as f:
        for raw in f.read(300_000).splitlines():
            if b'"cwd"' not in raw and b'"user"' not in raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if isinstance(row, dict):
                cwd = cwd or row.get("cwd")
                first = first or first_prompt(row)
            if cwd and first:
                break
    return cwd, first


def park_title(sid, path, rec):
    view = STORE.view(candidates=(sid,), paths=(path,))
    branch = view.data["branches"].get(view.id_of(sid), {})
    if branch.get("name"):
        return branch["name"]
    heads = {}
    for member in view.lineage_members(sid):
        filename = view.facts[member]["path"]
        try:
            cwd, first = transcript_meta(filename)
            heads[member] = dict(mtime=view.facts[member]["mtime"], **transcript_titles(filename, cwd, first))
        except OSError:
            continue
    cwd, first = transcript_meta(path)
    live = real_title(rec.get("name"), cwd, first) if rec and rec.get("nameSource") == "user" else None
    return lineage_title(heads, sid, live_title=live, parked=real_title(branch.get("park_title"), cwd, first))[0]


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
    facts = ka.scan_transcript(path, rec["_proc_start"] if rec else 0)
    warm_cost, cold_cost = money(facts)
    age = facts["age_min"]
    warm = bool(rec and age is not None and facts["exact"] and facts["fresh"] and age < 50 and not facts["stripped"])
    status = rec.get("status") if rec else "not running"
    name = park_title(sid, path, rec) or sid[:8]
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
        if not ka.inbound_ok(rec.get("cwd"), agent, os.path.dirname(os.path.dirname(rec["_path"]))):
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
    finish_park(sid, path, rec, facts, name, agent, notes, force)


def park_after_own_notes(sid, path, rec):
    """/park flow: the session wrote its PARK NOTES this turn and started us detached. Wait for its turn to
    end, then strip, verify and stop it."""
    print(f"[{datetime.now():%H:%M:%S}] waiting for {sid[:8]} to finish its turn", flush=True)
    deadline = time.time() + NOTES_TIMEOUT
    while time.time() < deadline:
        time.sleep(3)
        rec = next((r for r in live_sessions() if r["sessionId"] == sid), None)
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
    name = park_title(sid, path, rec) or sid[:8]
    finish_park(sid, path, rec, facts, name, ka.agent_name(sid), notes)


def park_resume_hint(fork, bg, cwd, name):
    owner = next((path for folder in ("claude-accounts-more", "claude-accounts")
                  if (path := Path(SESS_DIR) / folder / fork).exists()), None)
    if owner and (account := owner.read_text().strip()) != "a":
        return f"open {fork} in sess on Claude {account.upper()}"
    how = f"claude --bg --resume {fork}" if bg else f"claude -r {fork}"
    mode = park_permission(SESS_DIR, fork)
    how += " --dangerously-skip-permissions" if mode == "bypassPermissions" else " --permission-mode " + shlex.quote(mode)
    if name:
        how += f" -n {shlex.quote(name[:80])}"
    return f"cd {shlex.quote(cwd)} && {how}"


def finish_park(sid, path, rec, facts, name, agent, notes, force=False):
    # 2. strip into a fork
    live = {r["sessionId"] for r in live_sessions()}
    STORE.view(live=live, candidates=(sid,), paths=(path,))
    try:
        result = strip_all(path)
    except RuntimeError as e:
        sys.exit(f"sess: strip failed - nothing else was done\n{e}")
    fork, fork_path = result["fork"], result["path"]
    try:
        verify(fork_path)
    except RuntimeError as e:
        sys.exit(f"sess: the fork {fork} fails verify - the original is untouched\n{e}")
    if notes and not notes_in(fork_path):
        sys.exit(f"sess: the park notes are not in the fork {fork} - not stopping anything")
    park_permission(SESS_DIR, fork, sid)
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
    park_card = {}
    bg = bool(rec and rec.get("kind") not in (None, "interactive") and rec.get("jobId"))
    how = park_resume_hint(fork, bg, cwd, name if name != sid[:8] else None)
    if notes:
        park_card["notes"] = f"# {name}\nparked {datetime.now():%Y-%m-%d %H:%M} · resume: {how}\n\n{notes}\n"
    STORE.set_state("parked", sid=sid, path=path, live={r["sessionId"] for r in live_sessions()},
                    current=fork, park_title=name if name != sid[:8] else None, agent=agent, cwd=cwd, parked_ctx=facts["ctx"],
                    fork_ctx=fk["ctx"], background=bg, **park_card)
    print(f"  {stopped}; parked.\n  resume: {how}")


# ---------- slim through sess ----------

SLIM_USAGE = ("usage: sess slim <agent-name|session-id|title|me> [--mode strip|stripmail|offload|distill|smart] [--keep N] "
              "[--by <your name>] [--wait|--no-wait]\n       sess slim --status <id> | --cancel <id>")
NOT_RUNNING = 3      # exit code: sess isn't running here, so slim by hand (session-stripper + respawn)


class SessDown(Exception):
    pass


def sess_call(path, body, timeout=30):
    """POST to the local sess web app with its per-launch token. Raises SessDown fast when it isn't running."""
    import urllib.error
    import urllib.request
    try:
        conf = json.loads((Path(SESS_DIR) / "web.json").read_text())
        port, token, pid = int(conf["port"]), str(conf["token"]), int(conf["pid"])
        os.kill(pid, 0)
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SessDown("sess is not running") from e
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Sess-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read() or b"{}")
        except ValueError:
            detail = {}
        if e.code == 404:
            raise SessDown("this sess has no agent slim yet (update sess)") from e
        raise ValueError(detail.get("error") or f"sess answered {e.code}") from e
    except urllib.error.URLError as e:
        if isinstance(e.reason, (ConnectionRefusedError, FileNotFoundError)):
            raise SessDown(f"sess does not answer on port {port}") from e
        raise ValueError(f"sess did not answer ({e.reason}). The request may still be queued: check sess in a "
                         f"moment, and do not slim by hand meanwhile") from e
    except ConnectionRefusedError as e:
        raise SessDown(f"sess does not answer on port {port}") from e
    except (TimeoutError, OSError) as e:
        raise ValueError(f"sess did not answer within {timeout} s ({e}). The request may still be queued: check "
                         f"sess in a moment, and do not slim by hand meanwhile") from e


def slim_line(entry):
    if entry["state"] == "done":
        return (f"slimmed {entry['sid'][:8]} -> {entry['fork']} ({entry['before'] // 1000}k -> "
                f"~{entry['after'] // 1000}k); the new copy was told to continue")
    if entry["state"] == "failed":
        return f"slim failed: {entry.get('error')}" + (f" (fork {entry['fork']})" if entry.get("fork") else "")
    if entry["state"] == "cancelled":
        return "slim cancelled"
    return f"slim {entry['state']}" + (f": {entry['reason']}" if entry.get("reason") else "")


def cmd_slim(args):
    opts, rest = {}, []
    it = iter(args)
    for a in it:
        if a in ("--mode", "--keep", "--by", "--status", "--cancel"):
            opts[a] = next(it, None)
            if opts[a] is None:
                sys.exit(SLIM_USAGE)
        elif a in ("--wait", "--no-wait"):
            opts[a] = True
        elif a.startswith("--"):
            sys.exit(SLIM_USAGE)
        else:
            rest.append(a)
    try:
        if opts.get("--status") or opts.get("--cancel"):
            path = "/agent/slim-status" if opts.get("--status") else "/agent/slim-cancel"
            entry = sess_call(path, {"id": opts.get("--status") or opts.get("--cancel")})
            print(slim_line(entry))
            sys.exit(1 if entry["state"] == "failed" else 0)
        if len(rest) != 1:
            sys.exit(SLIM_USAGE)
        caller = os.environ.get("CLAUDE_CODE_SESSION_ID")
        target = rest[0]
        if target == "me":
            if not caller:
                sys.exit("sess: `sess slim me` runs inside a Claude Code session (CLAUDE_CODE_SESSION_ID is unset)")
            target = caller
        try:
            keep = int(opts.get("--keep") or 10)
        except ValueError:
            sys.exit(SLIM_USAGE)
        by = opts.get("--by") or (ka.agent_name(caller) if caller else None) or (caller[:8] if caller else "the user")
        entry = sess_call("/agent/slim", {"target": target, "mode": opts.get("--mode") or "strip", "keep": keep,
                                          "by": by, "caller": caller})
        who = entry.get("agent") or entry.get("title") or entry["sid"][:8]
        if entry["self"]:
            if opts.get("--wait"):
                print("sess: not waiting for your own slim: it runs after this turn ends", file=sys.stderr)
            print(f"sess: queued (id {entry['id']}): this session is slimmed as soon as this turn ends. "
                  f"End your turn now; the slimmed copy gets a message to continue.")
            return
        wait = opts.get("--wait") or (entry.get("ready") and not opts.get("--no-wait"))
        if not wait:
            print(f"sess: queued a {entry['mode']} slim of {who} (id {entry['id']}): it runs when its turn ends "
                  f"and any dialog is answered. Check: sess slim --status {entry['id']}")
            return
        print(f"sess: slimming {who} ...", flush=True)
        deadline = time.time() + 15 * 60
        while time.time() < deadline:
            time.sleep(2)
            entry = sess_call("/agent/slim-status", {"id": entry["id"]})
            if entry["state"] not in ("waiting", "running"):
                print("sess: " + slim_line(entry))
                sys.exit(1 if entry["state"] == "failed" else 0)
        print(f"sess: still {slim_line(entry)}; it stays queued. Check: sess slim --status {entry['id']}")
    except SessDown as e:
        print(f"sess: {e}. Slim by hand instead (session-stripper, then respawn).", file=sys.stderr)
        sys.exit(NOT_RUNNING)
    except ValueError as e:
        sys.exit(f"sess: {e}")


# ---------- the rest ----------

def cmd_state(args):
    if len(args) != 2 or args[1] not in ("active", "parked", "done"):
        sys.exit("usage: sess state <session> active|parked|done")
    sid, path, _ = resolve(args[0])
    bid = STORE.set_state(args[1], sid=sid, path=path, live={r["sessionId"] for r in live_sessions()})
    print(f"{sid[:8]} (branch {bid[:8]}): {args[1]}")


def cmd_done(args):
    if len(args) != 1:
        sys.exit("usage: sess done <session>")
    cmd_state([args[0], "done"])


def cmd_card(args):
    if len(args) != 1:
        sys.exit("usage: sess card <session>")
    sid, path, _ = resolve(args[0])
    view = STORE.view(candidates=(sid,), paths=(path,))
    notes = view.data["branches"].get(view.id_of(sid), {}).get("notes")
    if not notes:
        sys.exit("sess: no park notes for that session")
    print(notes.rstrip())


def cmd_ls(args):
    live = {r["sessionId"]: r for r in live_sessions()}
    view = STORE.view(live=live)
    branches = view.data["branches"]
    facts = {**{sid: {} for sid in live}, **view.facts}
    bids = {bid for bid, entry in branches.items() if entry.get("state")} | {view.id_of(sid) for sid in live}
    groups = {bid: [] for bid in bids}
    for sid in facts.keys() - view.abandoned:
        bid = view.id_of(sid)
        if bid in groups:
            groups[bid].append(sid)
    rows = []
    for bid, members in groups.items():
        if bid.startswith("codex:"):
            continue
        b = branches.get(bid, {})
        cur = (branch_heads(members, facts, live, b.get("current"), view.data["links"])
               if members else b.get("current", bid))
        rec = live.get(cur, {})
        state = b.get("state", "active")
        if state == "done" and "--all" not in args:
            continue
        name = b.get("name") or rec.get("name") or b.get("park_title") or cur[:8]
        cwd = rec.get("cwd") or b.get("cwd") or ""
        rows.append((cur, name, state, rec.get("status", "closed"), cwd))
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
    {"park": cmd_park, "slim": cmd_slim, "state": cmd_state, "done": cmd_done, "card": cmd_card, "ls": cmd_ls}.get(
        cmd, lambda a: sys.exit(f"sess: unknown command {cmd}"))(args)


if __name__ == "__main__":
    main()
