"""The card of a stopped worker: what it was asked, what it reported, which files it edited.

Written by the worker watchdog without a model, one JSON file per session in <agent-chat home>/cards/.
Texts are kept word for word, each with the record it comes from, so that a finding can be quoted and checked."""
import json
from pathlib import Path
import re

MAX_TEXT = 100_000
MAX_FILES = 200
TASK = " Your task: "        # where the spawn kickoff ends and the parent's own words begin
PATCH = re.compile(r"\*\*\* Begin Patch\n(.*?)(?:\n\*\*\* End Patch|\Z)", re.S)
PATCHED = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: ([^\n]+)", re.M)
WORKED = re.compile(r"\AScript completed\b|\bExit code: 0\b|\"exit_code\": ?0\b|\ASuccess\b|\ADone!", re.I)
EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}


def quote(text, **source):
    """A text with its source. A text that has to be cut says so, with its full length."""
    out = {"text": text[:MAX_TEXT], **{k: v for k, v in source.items() if v is not None}}
    if len(text) > MAX_TEXT:
        out.update(cut=True, length=len(text))
    return out


def _text(content, kinds):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text") or "" for b in content or [] if isinstance(b, dict) and b.get("type") in kinds)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _claude(row):
    """-> (speaker, text, record id, {call id: paths it wants to edit}, {call id: did it work})."""
    kind, msg = row.get("type"), row.get("message") or {}
    if (kind not in ("user", "assistant") or row.get("isSidechain") or row.get("isMeta")
            or msg.get("model") == "<synthetic>"):
        return None, "", None, {}, {}
    content = msg.get("content")
    calls, done = {}, {}
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        if kind == "assistant" and b.get("type") == "tool_use" and b.get("name") in EDIT_TOOLS:
            value = b.get("input") or {}
            calls[b.get("id")] = [value.get("file_path") or value.get("notebook_path")]
        elif kind == "user" and b.get("type") == "tool_result":
            done[b.get("tool_use_id")] = not b.get("is_error")
    return kind, _text(content, {"text"}), row.get("uuid"), calls, done


def _codex(row):
    p = row.get("payload") or {}
    if row.get("type") != "response_item":
        return None, "", None, {}, {}
    kind = p.get("type")
    if kind == "message" and p.get("role") in ("user", "assistant"):
        return p["role"], _text(p.get("content"), {"input_text", "output_text"}), p.get("id"), {}, {}
    if kind in ("custom_tool_call", "function_call"):
        value = p.get("input") or p.get("arguments") or ""
        try:
            value = json.loads(value)       # a function call carries its arguments as JSON
        except (TypeError, ValueError):
            pass
        texts = [text.replace("\\n", "\n") for text in _strings(value)]
        # Only what is handed to apply_patch as a patch, not a command that merely mentions its headers.
        found = [path for text in texts for block in PATCH.findall(text) for path in PATCHED.findall(block)
                 ] if p.get("name") == "apply_patch" or any("apply_patch" in text for text in texts) else []
        return None, "", None, {p.get("call_id"): found} if found else {}, {}
    if kind in ("custom_tool_call_output", "function_call_output"):
        head = _text(p.get("output"), {"input_text", "output_text", "text"})[:400]
        return None, "", None, {}, {p.get("call_id"): bool(WORKED.search(head))}
    return None, "", None, {}, {}


def read_transcript(path, cli):
    """-> (task, last message, edited files). A file counts once the result says that the edit worked. Files
    changed through shell commands are not known here."""
    task = last = None
    files, calls = {}, {}
    read = _codex if cli == "codex" else _claude
    with Path(path).open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            speaker, text, record, wanted, done = read(row)
            calls.update(wanted)
            for call, worked in done.items():
                paths = calls.pop(call, [])
                if worked:
                    files.update((p.strip(), None) for p in paths if isinstance(p, str) and p.strip())
            if not text.strip():
                continue
            if speaker == "assistant":
                last = quote(text, ts=row.get("timestamp"), record=record)
            # Codex opens with its own instructions and environment as user messages.
            elif speaker == "user" and task is None and not text.lstrip().startswith(("<", "# AGENTS.md")):
                task = quote(text.split(TASK, 1)[-1], ts=row.get("timestamp"), record=record)
    return task, last, list(files)


def reports(rows_of, rooms, home_room, worker, parent, born, epoch):
    """All messages of the worker to its parent since it was started, oldest first."""
    found = []
    for room in rooms:
        for number, row in rows_of(room):
            to = row.get("to")
            if row.get("from") != worker or (to != parent and (to != "*" or room != home_room)):
                continue
            stamp = epoch(row.get("ts"))
            if stamp and int(stamp) >= int(born) and isinstance(row.get("msg"), str):
                found.append((stamp, quote(row["msg"], ts=row["ts"], room=room, line=number)))
    return [report for _, report in sorted(found, key=lambda item: item[0])]


def merge(old, new):
    """Reports of an earlier stop stay, even when the room was cut or the parent changed its name since."""
    seen = {(r.get("room"), r.get("ts"), r.get("text")) for r in new}
    kept = [r for r in old if isinstance(r, dict) and (r.get("room"), r.get("ts"), r.get("text")) not in seen]
    return sorted(kept + new, key=lambda r: str(r.get("ts") or ""))


def build(*, reg, spawn, parent, path, account, stopped, reports, earlier):
    task = last = None
    files, problem = [], None
    if path:
        try:
            task, last, files = read_transcript(path, reg.get("cli"))
        except OSError as error:
            problem = f"transcript not readable: {error}"
    card = {"v": 1, "name": reg["name"], "session_id": reg["session_id"], "cli": reg.get("cli"), "account": account,
            "parent": {"name": parent["name"], "session_id": parent["session_id"]},
            "dir": spawn.get("dir") or reg.get("cwd"), "transcript": str(path) if path else None,
            "started": spawn.get("at"), "stopped": stopped, "task": task,
            "reports": merge(earlier.get("reports") or [], reports), "last_message": last,
            "files_edited": files[:MAX_FILES]}
    if len(files) > MAX_FILES:
        card["files_edited_total"] = len(files)
    if problem:
        card["problem"] = problem
    return card
