"""Versioned boundary from the vics-agent-skills checkout to the sess web app."""
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILLS = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(SKILLS / "agent-chat" / "scripts"))
import keepalive as _ka  # noqa: E402
from sess_branches import (CLAUDE_HOME, SESSION_ID, branch_heads, first_prompt, lineage_title,  # noqa: E402
                           real_title, transcript_titles)
from sess_state import StateStore  # noqa: E402

API_VERSION = 1
CLAUDE_PROFILES = True
STORE = StateStore(claude_roots=_ka.transcript_roots)
_STRIPPER = SKILLS / "session-stripper" / "scripts" / "stripper.py"

load_holds = _ka.load_holds
parse_ts = _ka.parse_ts
session_record = _ka.session_record


def turn_ended(path):
    """True when the session's last turn has finished (it is at its prompt), even if its record still says
    busy/shell because background shells are running."""
    return bool(_ka.turn_ended(path))


def scan_transcript(path, process_start, *, tail_bytes=4_000_000):
    facts = _ka.scan_transcript(path, process_start, tail_bytes=tail_bytes)
    keys = ("ctx", "model", "stripped", "req_sent", "fresh", "in_flight", "pending_tasks", "idle_h")
    if not isinstance(facts, dict) or not all(k in facts for k in keys):
        raise RuntimeError("skills transcript scanner returned incompatible facts")
    return {k: facts[k] for k in keys}


def prices(model):
    return _ka.PRICES.get(model, (4, 0.2))


def live_sessions():
    for account, root in _ka.claude_accounts().items():
        for rec in _ka.live_sessions(root):
            yield {**rec, "account": account}


def agent_registry():
    return {p.stem: rec for p in (Path(_ka.BASE) / "registry").glob("*.json")
            if isinstance(rec := _ka.read_json(p, None), dict)}


def spawn_records():
    folder = Path(_ka.BASE) / "spawns"
    for pattern in ("*.json", "by-session/*.json"):
        for path in sorted(folder.glob(pattern)):
            record = _ka.read_json(path, None)
            if isinstance(record, dict):
                yield record


def keepalive_lines():
    out = {}
    try:
        with open(_ka.LOG, errors="replace") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 400_000))
            for line in f:
                m = re.match(r"\[([^\]]+)\] (\w+) .*?\[([0-9a-f]{8})\]", line)
                if m:
                    out[m.group(3)] = (m.group(1), m.group(2), line.strip()[22:])
    except OSError:
        pass
    return out


def stop_process(rec, force=False):
    pid = rec["pid"]
    again = _ka.session_record(rec["_path"])
    ok = ("idle", "shell") if force else ("idle",)
    if (not again or again["sessionId"] != rec["sessionId"] or again["pid"] != pid
            or again["_proc_start"] != rec["_proc_start"] or again.get("status") not in ok):
        raise RuntimeError(f"session state changed before stopping (now: {again and again.get('status')})")
    if rec.get("kind") not in (None, "interactive") and rec.get("jobId"):
        job = rec["jobId"]
        root = Path(rec["_path"]).parent.parent.resolve()
        if root not in {home.resolve() for home in _ka.claude_roots()}:
            raise RuntimeError("The live Claude job has an unknown account.")
        env = os.environ.copy()
        env.pop("CLAUDE_CONFIG_DIR", None)
        if root != (Path.home() / ".claude").resolve():
            env["CLAUDE_CONFIG_DIR"] = str(root)
        r = subprocess.run(["claude", "stop", job], capture_output=True, text=True, env=env)
        if r.returncode:
            raise RuntimeError(f"claude stop {job} failed: {r.stderr.strip()}")
        # Attaching the old job would resume the unstripped original.
        for _ in range(10):
            if subprocess.run(["claude", "rm", job], capture_output=True, text=True, env=env).returncode == 0:
                return f"background job {job} stopped and removed from agent view"
            time.sleep(1)
        return f"background job {job} stopped (still listed in agent view: claude rm {job})"
    os.kill(pid, signal.SIGTERM)
    for _ in range(20):
        time.sleep(0.5)
        if _ka.session_record(rec["_path"]) is None:
            return f"process {pid} exited"
    raise RuntimeError(f"process {pid} still running 10 s after SIGTERM (the fork is ready)")


def park(args):
    from sess import cmd_park
    return cmd_park(args)


def _stripper(command, path, *flags, timeout=1200):
    # Generous on purpose: on an overloaded Mac a 90 MB conversation once needed more than 5 minutes, after its session
    # had already been stopped for the slim.
    try:
        result = subprocess.run([sys.executable, str(_STRIPPER), command, str(path), *flags, "--json"],
                                capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"stripper {command} failed: {e}") from e
    try:
        data = json.loads(result.stdout)
    except ValueError:
        detail = (result.stderr or result.stdout).strip()[-500:]
        raise RuntimeError(f"stripper {command} did not return JSON: {detail}") from None
    if not isinstance(data, dict):
        raise RuntimeError(f"stripper {command} returned an invalid response")
    if result.returncode or data.get("ok") is not True:
        raise RuntimeError(data.get("error") or f"stripper {command} failed ({result.returncode})")
    return data


MAIL_PREVIEW = True
KEEP_MESSAGES = True     # strip_all, slim_preview and trim_rows can leave the newest messages untouched


def _strip_all(path, flags, agents):
    if agents is None:
        return _stripper("strip-all", path, *flags)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", encoding="utf-8") as f:
        json.dump(agents, f)
        f.flush()
        return _stripper("strip-all", path, *flags, "--mail-agents", f.name)


def _keep(messages):
    return ("--keep-messages", str(messages)) if messages else ()


DROP_GROUPS = ("calls", "mail", "hooks", "notices")      # what strip_all(drop=...) can remove as whole records


def strip_all(path, *, dry_run=False, mail=False, agents=None, keep_messages=0, drop=(), file_list=False):
    flags = (("--new-fork", "--dry-run") if dry_run else ("--new-fork",)) + _keep(keep_messages)
    if drop:
        flags += ("--drop", ",".join(drop))
        mail = mail or "mail" in drop
    if file_list:
        flags += ("--file-list",)
    if mail:
        flags += ("--mail",)
    data = _strip_all(path, flags, agents if mail else None)
    if dry_run:
        if type(data.get("tokens_saved")) is not int:
            raise RuntimeError("stripper estimate returned no token savings")
        return data
    return _checked_fork(path, data)


def _checked_fork(path, data):
    fork, filename = data.get("fork"), data.get("path")
    if (not isinstance(fork, str) or not SESSION_ID.fullmatch(fork) or not isinstance(filename, str)
            or Path(filename).resolve() != Path(path).expanduser().with_name(fork + ".jsonl").resolve()
            or fork == Path(path).stem or not Path(filename).is_file()):
        raise RuntimeError("stripper did not return a valid new fork")
    return data


def chain_of(path):
    data = _stripper("chain", path)
    if not isinstance(data.get("chain"), list):
        raise RuntimeError("stripper returned no active chain")
    return data["chain"]


def tool_outputs(path, min_chars):
    data = _stripper("chain", path, "--tool-output-min-chars", str(min_chars))
    if not isinstance(data.get("tool_results"), list):
        raise RuntimeError("stripper returned no tool results list")
    return data["tool_results"]


def persist_tool_summaries(path, summaries):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as file:
        json.dump(summaries, file, ensure_ascii=False)
        file.flush()
        data = _stripper("persist-range", path, "--kinds", "tool", "--only-summarized-tools",
                         "--summaries-file", file.name, "--new-fork", timeout=900)
    return _checked_fork(path, data)


def collapse(path, end, summary=None):
    flags = ["--from", "0", "--to", str(end), "--in-place"]
    if summary is not None:
        flags.extend(["--summary", summary])
    _stripper("compact-range", path, *flags, timeout=900)
    _stripper("reset-usage", str(path) + ".pending", timeout=900)
    _stripper("apply", path, timeout=900)


def trim_rows(path, *, keep_messages=0):
    """The numbered dialogue lines of a transcript: {"digest", "lines", "blocks"}."""
    data = _stripper("trim-rows", path, *_keep(keep_messages))
    if not isinstance(data.get("digest"), str) or not isinstance(data.get("blocks"), list):
        raise RuntimeError("stripper returned no dialogue lines")
    return data


def trim_apply(path, digest, ranges, *, keep=()):
    """Delete those dialogue lines in a fork nobody has resumed yet."""
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as file:
        json.dump({"digest": digest, "ranges": ranges, "keep": list(keep)}, file)
        file.flush()
        data = _stripper("trim-apply", path, "--ranges-file", file.name, timeout=900)
    if Path(data["path"]).resolve() != Path(path).expanduser().resolve():
        raise RuntimeError("stripper trimmed another file than the fork")
    return data


def verify(path):
    """Return normally only when the stripper verified the transcript at path."""
    if _stripper("verify", path).get("valid") is not True:
        raise RuntimeError("stripper did not verify the transcript")


def slim_preview(path, min_chars, *, agents=None, keep_messages=0):
    """Get all Slim inputs from one read of the original session."""
    data = _strip_all(path, ("--new-fork", "--dry-run", "--preview-min-chars", str(min_chars), *_keep(keep_messages)), agents)
    if (type(data.get("tokens_saved")) is not int or not isinstance(data.get("chain"), list)
            or ("tool_error" not in data and not isinstance(data.get("tool_lengths"), list))):
        raise RuntimeError("stripper returned an incomplete Slim preview")
    return data
