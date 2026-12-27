"""Remove whole kinds of records, beyond emptying tool calls: what is left is the conversation itself.

  calls    tool calls, results and thinking, also when already emptied, and skill texts
  mail     agent mail, except one table of the agents this one wrote with
  hooks    hook output (not from the session's start) and repeats of standing reminders
  notices  notices of Claude Code (flags, model changes, retries), command echoes, notes of Simmer

What the user wrote, the agent's text, and what Claude Code needs to run (instructions, tool lists, compact
boundaries, records of finished background tasks) always stay. So does an error that the conversation ended on.
"""
import copy
import os
import re
import uuid as uuids
from collections import Counter
from pathlib import Path

from .attachment_cost import attachment_type
from .chain import is_compact_boundary, load_session, remove_objects_and_rewire
from .fork import read_state
from .keep_range import is_prompt
from .strip_mail import HEADER, PEER_PREFIX, STUB, fields

GROUPS = ("calls", "mail", "hooks", "notices")
HOOKS = frozenset({"hook_success", "hook_additional_context", "hook_blocking_error", "hook_cancelled",
                   "hook_non_blocking_error", "hook_error_during_execution", "hook_system_message",
                   "hook_permission_decision", "silent_turn_reminder", "thinking_drop", "edited_text_file",
                   "task_reminder", "todo_reminder"})
NEWEST = frozenset({"environment", "date", "date_change", "model", "remote_session_change", "total_tokens_reminder",
                    "token_usage"})
MAIL_TABLE = "<agent-mail-summary>"
FILES = "[Simmer] Files this session used before it was slimmed"
NOTICE = ("[Simmer]", "Your response above was stopped", "<command-", "<local-command-", "[Request interrupted")


def _blocks(record):
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


def _origin(record):
    origin = (record.get("attachment") or {}).get("origin") or record.get("origin")
    return origin.get("kind") if isinstance(origin, dict) else origin


def _is_mail(record):
    if _origin(record) == "peer":
        return True
    return any(HEADER.search(owner[key]) or STUB.search(owner[key]) or owner[key].startswith(PEER_PREFIX)
               for owner, key in fields(record))


def group_of(record, seen):
    """The group a record belongs to, or None: it stays. Asked newest first; `seen` holds what came before."""
    group = _group_of(record, seen)
    if (record.get("type") in ("user", "assistant") and group != "notices" and not record.get("isSidechain")
            and not record.get("isMeta")):
        seen.add("message")
    return group


def _group_of(record, seen):
    kind = record.get("type")
    if (not record.get("uuid") or record.get("isSidechain") or is_compact_boundary(record)
            or record.get("isCompactSummary")):
        return None
    if kind == "system":
        return "notices"
    if kind == "attachment":
        a, name = record.get("attachment") or {}, attachment_type(record)
        if _is_mail(record):
            if MAIL_TABLE in str(a) and "table" not in seen:
                seen.add("table")
                return None
            return "mail"
        if name in HOOKS:
            return None if a.get("hookEvent") == "SessionStart" else "hooks"
        key = name if name in NEWEST else (name, str(a.get("content"))) if name == "critical_system_reminder" else None
        if key is None or key not in seen:
            seen.add(key)
            return None
        return "hooks"
    if kind == "assistant":
        if record.get("isApiErrorMessage"):
            # The error the conversation stopped on ("Prompt is too long") says that its last turn is unfinished.
            return "notices" if "message" in seen else None
        return None if any(b.get("type") == "text" and (b.get("text") or "").strip() for b in _blocks(record)) else "calls"
    if kind == "user":
        texts = [b.get("text") or "" for b in _blocks(record) if b.get("type") == "text"]
        first = next((t.lstrip() for t in texts if t.strip()), "")
        if any(b.get("type") == "tool_result" for b in _blocks(record)):
            return "calls"
        if first.startswith("<task-notification") or first.startswith(FILES):
            return None
        if record.get("refusalRetry") or first.startswith(NOTICE):
            return "notices"
        if _is_mail(record):
            if MAIL_TABLE in "".join(texts) and "table" not in seen:
                seen.add("table")
                return None
            return "mail"
        if first.startswith("Stop hook feedback:"):
            return "hooks"
        return None if is_prompt(record) or not record.get("isMeta") else "calls"
    return None


def drop_groups(objects, groups, keep=(), protect=None):
    """-> (records without those groups, how many went per group). Changes the records it is given.
    keep: the untouched messages. Notices go there too: they are nobody's message."""
    remove, seen, count = set(), set(), Counter()
    for record in reversed(objects):
        group = group_of(record, seen)
        if record.get("uuid") in keep and not (group == "notices" and group in groups):
            continue
        if group in groups:
            remove.add(record["uuid"])
            count[group] += 1
        elif "calls" in groups and record.get("type") == "assistant" and group is None and not record.get("isSidechain"):
            words = [b for b in _blocks(record) if b.get("type") == "text"]
            if words and len(words) != len(_blocks(record)):
                record["message"] = {**record["message"], "content": words}
    return remove_objects_and_rewire(objects, remove, protect)[0], dict(count)


# ---------- the list of files ----------

_PATH = re.compile(r"(?<![\w$])(?:~|\.{1,2})?/?[\w.@+-]+(?:/[\w.@+-]+)*\.[A-Za-z]\w{0,7}(?![\w/])")
MAX_FILES = 200


def _listed(record):
    text = next((b.get("text") or "" for b in _blocks(record) if b.get("type") == "text"), "")
    return text if record.get("type") == "user" and text.startswith(FILES) else ""


def files_used(objects):
    """{path: "changed" | "read"}, the one used last at the end. Paths in shell commands count if the file exists."""
    used = {}

    def add(path, how):
        path = os.path.normpath(path)
        used[path] = "changed" if "changed" in (how, used.pop(path, "")) else "read"
    for record in objects:
        if listed := _listed(record):
            how = folder = None
            for line in listed.splitlines()[1:]:
                if line in ("Changed:", "Read:"):
                    how = line[:-1].lower()
                elif how and ": " in line:
                    folder, names = line.split(": ", 1)
                    for name in names.split(", "):
                        add(os.path.join(os.path.expanduser(folder), name), how)
        if record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        for block in _blocks(record):
            given = block.get("input") if block.get("type") == "tool_use" else None
            if not isinstance(given, dict):
                continue
            path = given.get("file_path") or given.get("notebook_path")
            if isinstance(path, str) and os.path.isabs(path):
                add(path, "read" if block.get("name") == "Read" else "changed")
            elif isinstance(given.get("command"), str):
                for found in dict.fromkeys(_PATH.findall(given["command"])):
                    path = os.path.join(record.get("cwd") or "/", os.path.expanduser(found))
                    if os.path.isfile(path):
                        add(path, "read")
    return used


def files_of_session(path, objects):
    """An already slimmed copy no longer names its files: then its originals do."""
    used, seen, at = files_used(objects), set(), Path(path)
    if any(_listed(r) for r in objects):
        return used
    while source := (read_state(at) or {}).get("source"):
        at = Path(source)
        if source in seen or not at.is_file():
            break
        seen.add(source)
        older = load_session(at)
        before = files_used(older)
        for name, how in used.items():
            before[name] = "changed" if "changed" in (how, before.pop(name, "")) else "read"
        used = before
        if any(_listed(r) for r in older):
            break
    return used


def files_text(used):
    newest = list(used)[-MAX_FILES:]
    home = os.path.expanduser("~")
    lines = [FILES + " (their contents were removed: read them again when you need them; shell reads may be missing)."]
    if len(used) > len(newest):
        lines[0] += f" The {len(newest)} used last of {len(used)}."
    for how in ("changed", "read"):
        folders = {}
        for path in newest:
            if used[path] == how:
                folder, name = os.path.split(path)
                folders.setdefault("~" + folder[len(home):] if folder.startswith(home + "/") else folder, []).append(name)
        if folders:
            lines.append(how.capitalize() + ":")
            lines += [f"{folder}: {', '.join(names)}" for folder, names in folders.items()]
    return "\n".join(lines)


def add_files(objects, used, chain, keep=()):
    """Put the list right before the untouched messages, or at the end. An older list goes: this one includes it."""
    old = {r["uuid"] for r in objects if r.get("uuid") and _listed(r)}
    if not used or not chain:
        return objects
    at = next((r for r in chain if r["uuid"] in keep), None)
    model = next((r for r in reversed(chain) if r.get("type") in ("user", "assistant")), chain[-1])
    note = {k: copy.deepcopy(model[k]) for k in ("sessionId", "cwd", "version", "userType", "entrypoint", "gitBranch",
                                                "timestamp", "isSidechain") if k in model}
    note.update(type="user", uuid=str(uuids.uuid4()), isMeta=True, message={"role": "user", "content": files_text(used)},
                parentUuid=at.get("parentUuid") if at else chain[-1]["uuid"])
    if at:
        at["parentUuid"] = note["uuid"]
        note["timestamp"] = at.get("timestamp") or note.get("timestamp")
    place = next(i for i, r in enumerate(objects) if r is (at or chain[-1])) + (0 if at else 1)
    objects.insert(place, note)
    for record in objects:
        if not at and record.get("type") == "last-prompt" and record.get("leafUuid") == chain[-1]["uuid"]:
            record["leafUuid"] = note["uuid"]
    return remove_objects_and_rewire(objects, old)[0] if old else objects
