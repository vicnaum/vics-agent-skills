"""compact-range — collapse N consecutive messages into one survivor carrying
a `<persisted-range>` marker. Originals saved one-per-message to the same
sidecar dir persist-message uses.

Use cases:
  - Drop a topical chunk: pass the default summary (placeholder) — leaves
    one tiny marker in place of N noisy messages.
  - Compress a topical chunk: pass a hand-crafted summary covering the whole
    range — one summary subsumes many messages.

For per-message tailored summaries, use persist-message instead.
"""

from __future__ import annotations

import json
from pathlib import Path

from .chain import (
    build_uuid_index,
    estimate_tokens,
    load_session,
    remove_objects_and_rewire,
    save_session,
    walk_active_chain,
)
from .persist_layout import persist_dir, to_marker_path

PREVIEW_PER_MSG = 200  # chars from each message in the preview
PREVIEW_MAX_MSGS = 5   # cap how many messages contribute to the preview
DEFAULT_SUMMARY = "[range collapsed]"


class RangeRefused(RuntimeError):
    """Raised when compact-range refuses to collapse: leaf inclusion or
    orphaned tool_use/tool_result pair."""


def _content_of(obj):
    msg = obj.get("message", {})
    if isinstance(msg, dict) and "content" in msg:
        return msg, msg["content"]
    return obj, obj.get("content")


def _collect_tool_use_ids(obj):
    _, content = _content_of(obj)
    if not isinstance(content, list):
        return set()
    return {
        b.get("id") for b in content
        if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id")
    }


def _collect_tool_result_ids(obj):
    _, content = _content_of(obj)
    if not isinstance(content, list):
        return set()
    return {
        b.get("tool_use_id") for b in content
        if isinstance(b, dict) and b.get("type") == "tool_result"
        and b.get("tool_use_id")
    }


def _is_already_collapsed(obj) -> bool:
    """A survivor whose only block is a <persisted-range> text marker."""
    _, content = _content_of(obj)
    if not isinstance(content, list) or len(content) != 1:
        return False
    block = content[0]
    if not isinstance(block, dict) or block.get("type") != "text":
        return False
    text = block.get("text", "")
    return isinstance(text, str) and text.lstrip().startswith("<persisted-range")


def _excerpt(obj) -> str:
    """Short human preview line: '[role] first text snippet'."""
    role = obj.get("type", "?")
    _, content = _content_of(obj)
    snippet = ""
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    snippet = b.get("text", "")
                    break
                if b.get("type") == "thinking":
                    snippet = "[thinking]"
                    break
                if b.get("type") == "tool_use":
                    snippet = f"[tool_use {b.get('name', '?')}]"
                    break
                if b.get("type") == "tool_result":
                    snippet = "[tool_result]"
                    break
                if b.get("type") == "image":
                    snippet = "[image]"
                    break
    elif isinstance(content, str):
        snippet = content
    snippet = snippet.replace("\n", " ").strip()[:PREVIEW_PER_MSG]
    return f"[{role}] {snippet}"


# Envelope keys that only make sense on system / attachment / tool-result /
# assistant records; dropped when the survivor is rewritten as a user message.
_NON_USER_KEYS = (
    "subtype", "content", "level", "attachment", "toolUseID",
    "toolUseResult", "sourceToolAssistantUUID", "sourceToolUseID",
    "isMeta", "isCompactSummary", "isVisibleInTranscriptOnly",
    "requestId", "apiError", "error", "isApiErrorMessage",
)


def _make_user_survivor(obj, marker: str) -> None:
    """Rewrite `obj` in place as a visible user message carrying `marker`.

    The survivor inherits the range's FIRST record, which is often a
    `system` (e.g. subtype=informational) or `attachment` envelope. CC never
    sends those to the model and hides them in the UI, so a summary left
    there is silently lost on resume (incident 2026-09-30). A user message
    is always both rendered and sent.
    """
    for k in _NON_USER_KEYS:
        obj.pop(k, None)
    obj["type"] = "user"
    obj["message"] = {"role": "user",
                      "content": [{"type": "text", "text": marker}]}
    obj.setdefault("userType", "external")


def _build_marker(from_pos: int, to_pos: int, count: int,
                  rel_dir: str, summary: str | None,
                  range_objs, include_preview=True) -> str:
    s = summary if summary is not None else DEFAULT_SUMMARY
    header = (f'<persisted-range from="{from_pos}" to="{to_pos}" count="{count}">\n'
              f'Saved to: {rel_dir} ({count} files)\n'
              f'Summary: {s}\n')
    if not include_preview:
        return header + "</persisted-range>"
    head_excerpts = [_excerpt(o) for o in range_objs[:PREVIEW_MAX_MSGS]]
    if count > PREVIEW_MAX_MSGS:
        head_excerpts.append(f"[... {count - PREVIEW_MAX_MSGS} more]")
    preview = "\n".join(head_excerpts)
    return (
        header +
        f'\n'
        f'Preview:\n'
        f'{preview}\n'
        f'</persisted-range>'
    )


def compact_range(session_path, from_pos: int, to_pos: int,
                  summary: str | None = None,
                  dry_run: bool = False, no_backup: bool = False, *,
                  detached_fork: bool = False):
    """Collapse messages [from_pos..to_pos] (inclusive) to one survivor.

    Returns a stats dict.
    """
    if from_pos > to_pos:
        raise ValueError(f"from_pos ({from_pos}) > to_pos ({to_pos})")

    objects = load_session(session_path)
    chain = walk_active_chain(objects, build_uuid_index(objects))
    n = len(chain)
    if from_pos < 0 or to_pos >= n:
        raise IndexError(f"range {from_pos}..{to_pos} out of chain (0-{n-1})")

    if to_pos == n - 1 and not detached_fork:
        raise RangeRefused(
            f"refusing: range {from_pos}..{to_pos} includes the leaf message"
        )

    range_objs = chain[from_pos:to_pos + 1]

    # Idempotency: single-message range that's already a <persisted-range>
    if len(range_objs) == 1 and _is_already_collapsed(range_objs[0]) and not detached_fork:
        o = range_objs[0]
        if o.get("type") != "user":
            # Survivor from an older build left on a hidden envelope type:
            # re-home the existing marker onto a user message.
            _, content = _content_of(o)
            old_type = o.get("type")
            _make_user_survivor(o, content[0]["text"])
            if not dry_run:
                save_session(session_path, objects, create_backup=not no_backup)
            print(f"{'[DRY RUN] ' if dry_run else ''}Range already collapsed "
                  f"— survivor converted from {old_type!r} to user.")
            return {"collapsed_count": 0, "chars_saved": 0,
                    "est_tokens_saved": 0, "converted": True}
        if not dry_run:
            print("Range already collapsed — no-op.")
        return {"collapsed_count": 0, "chars_saved": 0, "est_tokens_saved": 0}

    # tool_use / tool_result orphan check
    range_uuids = {o.get("uuid") for o in range_objs}
    inside_tool_uses: set = set()
    inside_tool_results: set = set()
    for o in range_objs:
        inside_tool_uses |= _collect_tool_use_ids(o)
        inside_tool_results |= _collect_tool_result_ids(o)

    # Any tool_use whose result lives outside?
    outside_results: set = set()
    outside_uses: set = set()
    for o in chain:
        if o.get("uuid") in range_uuids:
            continue
        outside_results |= _collect_tool_result_ids(o)
        outside_uses |= _collect_tool_use_ids(o)

    orphaned_uses = inside_tool_uses - inside_tool_results
    if orphaned_uses & outside_results:
        raise RangeRefused(
            f"refusing: range contains tool_use(s) {orphaned_uses & outside_results} "
            f"whose tool_result lives outside the range"
        )
    orphaned_results = inside_tool_results - inside_tool_uses
    if orphaned_results & outside_uses:
        raise RangeRefused(
            f"refusing: range contains tool_result(s) {orphaned_results & outside_uses} "
            f"whose tool_use lives outside the range"
        )

    # Save sidecars (one JSON per original message)
    out_dir = persist_dir(session_path, "message")
    rel_dir = to_marker_path(out_dir, session_path)
    sidecar_paths: list[Path] = []
    if not dry_run:
        for o in range_objs:
            uid = o.get("uuid", "unknown")
            p = out_dir / f"{uid}.json"
            if detached_fork and (p.parent != out_dir or Path(str(uid)).name != uid):
                raise ValueError("invalid message UUID for an offload")
            p.write_text(json.dumps(o, ensure_ascii=False, indent=2),
                         encoding="utf-8")
            sidecar_paths.append(p)

    # Build the marker
    marker = _build_marker(from_pos, to_pos, len(range_objs), rel_dir,
                           summary, range_objs, include_preview=not detached_fork)

    # Compute survivor: the FIRST message in the range. Replace its content
    # with the marker and turn it into a plain user message; keep uuid,
    # parentUuid and timestamp so descendants chain through it.
    survivor_uuid = range_objs[0].get("uuid")

    # Mutate `objects` in place: rewrite survivor's content, mark others for removal.
    drop_uuids = {o.get("uuid") for o in range_objs[1:]}

    chars_before = 0
    for o in objects:
        uid = o.get("uuid")
        if uid == survivor_uuid:
            _, content = _content_of(o)
            chars_before += len(json.dumps(content, ensure_ascii=False))
            _make_user_survivor(o, marker)
        elif uid in drop_uuids:
            chars_before += len(json.dumps(o, ensure_ascii=False))

    if not dry_run:
        survivors, _, rewired, _ = remove_objects_and_rewire(objects, drop_uuids)
        save_session(session_path, survivors, create_backup=not no_backup)

    chars_after = len(marker)
    chars_saved = max(0, chars_before - chars_after)

    print(f"{'[DRY RUN] ' if dry_run else ''}Range {from_pos}..{to_pos} "
          f"({len(range_objs)} messages) collapsed to 1 survivor")
    print(f"Sidecars saved: {len(sidecar_paths) if not dry_run else len(range_objs)} "
          f"-> {rel_dir}/")
    print(f"Chars saved:    {chars_saved:,}")
    print(f"Est. tokens:    {estimate_tokens(chars_saved):,}")

    return {
        "collapsed_count": len(range_objs),
        "sidecars": [str(p) for p in sidecar_paths],
        "chars_saved": chars_saved,
        "est_tokens_saved": estimate_tokens(chars_saved),
    }
