"""Leave the conversation itself: what the user wrote and what the agent wrote. Everything else goes.

Gone: tool calls and results, thinking, agent mail, hook output, command echoes, notices of Claude Code (flags, model
changes, retries), notes of Simmer. Kept besides the conversation: what Claude Code needs to run it (instructions, tool
lists, compact boundaries, records of finished background tasks), the newest of each standing reminder, and one table
of the agents this one wrote with.
"""
from collections import Counter

from .attachment_cost import attachment_type, envelope_rendered_chars
from .chain import (estimate_tokens, is_compact_boundary, load_session, remove_objects_and_rewire, save_session)
from .keep_range import is_prompt

GONE = frozenset({"hook_success", "hook_additional_context", "hook_blocking_error", "hook_cancelled",
                  "hook_non_blocking_error", "hook_error_during_execution", "hook_system_message",
                  "hook_permission_decision", "silent_turn_reminder", "thinking_drop", "edited_text_file",
                  "task_reminder", "todo_reminder"})
NEWEST = frozenset({"environment", "date", "date_change", "model", "remote_session_change", "total_tokens_reminder",
                    "token_usage"})
NEWEST_OF_EACH_TEXT = frozenset({"critical_system_reminder"})
MAIL_TABLE = "<agent-mail-summary>"
TOOL_NOTE = "<task-notification"
SIMMER = "[Simmer]"


def _texts(record):
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return [content]
    return [b.get("text") or "" for b in content or [] if isinstance(b, dict) and b.get("type") == "text"]


def _drop_attachment(record, seen):
    a, kind = record.get("attachment") or {}, attachment_type(record)
    if kind == "queued_command":        # typed while the agent worked, or a finished task: both have no other copy
        origin = a.get("origin") or record.get("origin")
        return (origin.get("kind") if isinstance(origin, dict) else origin) == "peer"
    if kind in GONE:
        return a.get("hookEvent") != "SessionStart"
    key = kind if kind in NEWEST else (kind, str(a.get("content"))) if kind in NEWEST_OF_EACH_TEXT else None
    if key is None:
        return False
    if key in seen:
        return True
    seen.add(key)
    return False


def messages_only(objects, keep=()):
    """-> (records without the rest, stats). Changes the records it is given."""
    remove, seen, stats = set(), set(), Counter()
    table = False
    for record in reversed(objects):        # newest first: the newest of a kind stays
        uid, kind = record.get("uuid"), record.get("type")
        if not uid or record.get("isSidechain") or is_compact_boundary(record) or record.get("isCompactSummary"):
            continue
        if uid in keep:
            if kind == "attachment":
                _drop_attachment(record, seen)
            continue
        if kind == "system":
            remove.add(uid)
            stats["notices"] += 1
        elif kind == "attachment":
            if MAIL_TABLE in str(record.get("attachment")) and not table:
                table = True
            elif _drop_attachment(record, seen):
                remove.add(uid)
                stats["hooks and reminders"] += 1
                stats["chars"] += envelope_rendered_chars(record)
        elif kind == "assistant":
            content = (record.get("message") or {}).get("content")
            blocks = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
            texts = [b for b in blocks if isinstance(b, dict) and b.get("type") == "text" and (b.get("text") or "").strip()]
            stats["chars"] += sum(len(str(b)) for b in blocks if b not in texts)
            if record.get("isApiErrorMessage") or not texts:
                remove.add(uid)
                stats["tool calls and thinking"] += 1
            elif len(texts) != len(blocks):
                record["message"]["content"] = texts
        elif kind == "user":
            texts = _texts(record)
            first = next((t.lstrip() for t in texts if t.strip()), "")
            if first.startswith(TOOL_NOTE):
                continue
            if MAIL_TABLE in "".join(texts) and not table:
                table = True
                continue
            if is_prompt(record) and not first.startswith(SIMMER) and not record.get("refusalRetry"):
                continue
            remove.add(uid)
            stats["tool results, mail, commands"] += 1
            stats["chars"] += len(str((record.get("message") or {}).get("content")))
    objects, *_ = remove_objects_and_rewire(objects, remove)
    return objects, {**stats, "removed": len(remove), "est_tokens_saved": estimate_tokens(stats["chars"])}


def apply(path, dry_run=False, keep=()):
    objects, stats = messages_only(load_session(path), keep)
    if not dry_run:
        save_session(path, objects, create_backup=False)
    return stats
