"""Strip tool call inputs and tool result outputs from Claude Code JSONL sessions."""

import json


# Claude Code records every tool result TWICE: as a `tool_result` block inside
# `message.content[]`, and again as a top-level `toolUseResult` field on the
# same record. Clearing only the block leaves the whole payload on disk — one
# surveyed session held 33 MB across 2,125 such sidecars, every one of them
# paired with a `tool_result` block we had already emptied.
#
# The sidecar is local-only (replay/display); it is NOT sent to the model. So
# it is reported on its own line rather than folded into `chars_saved`, which
# would inflate the context saving the caller thinks they got.
TOOL_USE_RESULT_PLACEHOLDER = "[stripped by session-stripper]"

from .chain import (load_session, build_uuid_index, walk_active_chain, resolve_range, restored_records,
                    save_session, estimate_tokens, session_model)
from .image_tokens import content_image_stats, tier_for_model


def _get_content(obj):
    """Get the content field from a message object, handling the message wrapper."""
    msg = obj.get("message", {})
    if isinstance(msg, dict):
        c = msg.get("content")
        if c is not None:
            return c
    return obj.get("content")


def _set_content(obj, content):
    """Set the content field on a message object, handling the message wrapper."""
    msg = obj.get("message", {})
    if isinstance(msg, dict) and "content" in msg:
        msg["content"] = content
    else:
        obj["content"] = content


def _build_tool_use_id_to_name(objects):
    """Scan all objects for tool_use blocks and build a map of tool_use_id -> tool_name."""
    mapping = {}
    for obj in objects:
        content = _get_content(obj) if isinstance(obj, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool_id = block.get("id")
                tool_name = block.get("name")
                if tool_id and tool_name:
                    mapping[tool_id] = tool_name
    return mapping


def _content_char_count(content):
    """Count the total characters in a content field (string, list of dicts, etc.)."""
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    if isinstance(content, dict):
        return len(json.dumps(content, ensure_ascii=False))
    if isinstance(content, list):
        total = 0
        for item in content:
            if isinstance(item, str):
                total += len(item)
            elif isinstance(item, dict):
                total += len(json.dumps(item, ensure_ascii=False))
        return total
    return len(str(content))


def _keep_last_lines(text, n):
    """Keep only the last N lines of a text string.

    n <= 0 means keep nothing. (Without the guard, ``lines[-0:]`` slices the
    WHOLE list, silently turning ``--keep-last-lines 0`` into a no-op.)
    """
    if n <= 0:
        return ""
    lines = text.split("\n")
    if len(lines) <= n:
        return text
    return "\n".join(lines[-n:])


def strip_tools(session_path, dry_run=False, no_backup=False,
                from_pos=None, to_pos=None,
                only_inputs=False, only_results=False,
                tool_names=None, keep_last_lines=None, *, preview_objects=None):
    """Strip tool call inputs and/or tool result outputs from a session.

    Returns a stats dict with counts and character savings.
    """
    if preview_objects is not None and not dry_run:
        raise ValueError("preview objects require dry run")
    objects = load_session(session_path) if preview_objects is None else preview_objects
    uuid_index = build_uuid_index(objects)
    chain = walk_active_chain(objects, uuid_index)

    if not chain:
        print("No active chain found.")
        return {"tool_use_cleared": 0, "tool_result_cleared": 0, "images_cleared": 0,
                "nested_images_cleared": 0, "image_tokens_saved": 0,
                "tool_use_result_cleared": 0, "sidecar_chars_saved": 0,
                "chars_saved": 0, "est_tokens_saved": 0, "by_tool": {}}

    start, end = resolve_range(chain, from_pos, to_pos)
    target_uuids = {chain[i]["uuid"] for i in range(start, end + 1)}
    # Parallel calls and results off the parent chain are sent too.
    target_uuids |= {r["uuid"] for pos, r in restored_records(objects, chain) if start <= pos <= end}
    tier = tier_for_model(session_model(chain))

    # Build tool_use_id -> tool_name mapping from the entire session
    tool_id_to_name = _build_tool_use_id_to_name(objects)

    # Convert tool_names to a set for fast lookup
    tool_name_set = set(tool_names) if tool_names else None

    stats = {
        "tool_use_cleared": 0,
        "tool_result_cleared": 0,
        "images_cleared": 0,          # every image removed, top-level or nested
        "nested_images_cleared": 0,   # of those, inside a tool_result
        "image_tokens_saved": 0,      # pixel formula, not chars/4
        "tool_use_result_cleared": 0,
        "sidecar_chars_saved": 0,
        "chars_saved": 0,
        "est_tokens_saved": 0,
        "by_tool": {},
    }
    image_chars = 0  # serialized image chars inside chars_saved

    def _count_removed_images(content):
        nonlocal image_chars
        s = content_image_stats(content, tier)
        stats["images_cleared"] += s["count"]
        stats["nested_images_cleared"] += s["nested"]
        stats["image_tokens_saved"] += s["tokens"]
        image_chars += s["chars"]

    for obj in objects:
        obj_uuid = obj.get("uuid")
        if obj_uuid not in target_uuids:
            continue

        content = _get_content(obj)
        if not isinstance(content, list):
            continue

        new_content = []
        cleared_result_tools = []
        for block in content:
            if not isinstance(block, dict):
                new_content.append(block)
                continue

            block_type = block.get("type")

            # --- image blocks: always strip (unless scoped to only_inputs/only_results) ---
            if block_type == "image":
                if only_inputs or only_results:
                    # If user explicitly scoped to only inputs or only results,
                    # images aren't tools — pass them through
                    new_content.append(block)
                else:
                    chars = _content_char_count(block)
                    _count_removed_images([block])
                    stats["chars_saved"] += chars
                continue

            # --- tool_use blocks ---
            if block_type == "tool_use":
                tool_name = block.get("name", "unknown")

                if tool_name_set and tool_name not in tool_name_set:
                    new_content.append(block)
                    continue

                if only_results:
                    new_content.append(block)
                    continue

                old_input = block.get("input")
                old_chars = _content_char_count(old_input)

                block["input"] = {}
                new_chars = _content_char_count(block["input"])
                saved = max(0, old_chars - new_chars)

                stats["tool_use_cleared"] += 1
                stats["chars_saved"] += saved

                by_tool = stats["by_tool"].setdefault(tool_name, {"cleared": 0, "chars_saved": 0})
                by_tool["cleared"] += 1
                by_tool["chars_saved"] += saved

                new_content.append(block)
                continue

            # --- tool_result blocks ---
            if block_type == "tool_result":
                tool_use_id = block.get("tool_use_id")
                tool_name = tool_id_to_name.get(tool_use_id, "unknown")

                if tool_name_set and tool_name not in tool_name_set:
                    new_content.append(block)
                    continue

                if only_inputs:
                    new_content.append(block)
                    continue

                result_content = block.get("content")
                old_chars = _content_char_count(result_content)
                if isinstance(result_content, list):
                    # Images a tool returned (Read on an image, screenshots)
                    # sit INSIDE the result. Every branch below removes them:
                    # they are not "lines", so --keep-last-lines drops them too.
                    # (Counted via the block itself, so they register as nested.)
                    _count_removed_images([block])

                if keep_last_lines is not None:
                    # Preserve last N lines
                    if isinstance(result_content, str):
                        block["content"] = _keep_last_lines(result_content, keep_last_lines)
                    elif isinstance(result_content, list):
                        new_items = []
                        for item in result_content:
                            if isinstance(item, dict) and item.get("type") == "image":
                                continue
                            if isinstance(item, dict) and item.get("type") == "text":
                                trimmed = _keep_last_lines(item.get("text", ""), keep_last_lines)
                                if not trimmed:
                                    # drop the block: the API rejects empty text
                                    # blocks, and a list of blank ones would be
                                    # "semantically empty" content — truthy, so
                                    # it would sneak past the is_error guard below
                                    continue
                                item = dict(item)
                                item["text"] = trimmed
                            new_items.append(item)
                        block["content"] = new_items if new_items else ""
                    else:
                        block["content"] = ""
                else:
                    block["content"] = ""

                # Drop is_error when content is empty — the API rejects
                # tool_result with is_error=true and empty content. Once we've
                # cleared the error message itself, the error flag is meaningless.
                if block.get("is_error") is True and not block.get("content"):
                    block.pop("is_error", None)

                new_chars = _content_char_count(block["content"])
                saved = max(0, old_chars - new_chars)

                stats["tool_result_cleared"] += 1
                stats["chars_saved"] += saved
                cleared_result_tools.append(tool_name)

                by_tool = stats["by_tool"].setdefault(tool_name, {"cleared": 0, "chars_saved": 0})
                by_tool["cleared"] += 1
                by_tool["chars_saved"] += saved

                new_content.append(block)
                continue

            # All other block types pass through
            new_content.append(block)

        _set_content(obj, new_content)

        # --- toolUseResult sidecar: strip in lockstep with its sibling block ---
        # Keyed implicitly by tool_use_id: CC writes the sidecar on the very
        # record that carries the matching tool_result block, so if we cleared a
        # result here, the sidecar on this record is its duplicate.
        sidecar = obj.get("toolUseResult")
        if (cleared_result_tools and sidecar is not None
                and sidecar != TOOL_USE_RESULT_PLACEHOLDER):
            old_chars = _content_char_count(sidecar)
            obj["toolUseResult"] = TOOL_USE_RESULT_PLACEHOLDER
            saved = max(0, old_chars - len(TOOL_USE_RESULT_PLACEHOLDER))
            stats["tool_use_result_cleared"] += 1
            stats["sidecar_chars_saved"] += saved
            by_tool = stats["by_tool"].setdefault(
                cleared_result_tools[0], {"cleared": 0, "chars_saved": 0})
            by_tool["sidecar_chars_saved"] = by_tool.get("sidecar_chars_saved", 0) + saved

    # Text sized at chars/4; images by the pixel formula (their base64 at
    # chars/4 would claim 20-100x what the model was actually charged).
    stats["est_tokens_saved"] = (estimate_tokens(max(0, stats["chars_saved"] - image_chars))
                                 + stats["image_tokens_saved"])

    # Print summary
    print(f"Tool use inputs cleared:  {stats['tool_use_cleared']}")
    print(f"Tool results cleared:     {stats['tool_result_cleared']}")
    nested = stats["nested_images_cleared"]
    print(f"Images removed:           {stats['images_cleared']}"
          + (f" ({nested} inside tool results)" if nested else "")
          + (f", ~{stats['image_tokens_saved']:,} tokens ({tier.name} tier)"
             if stats["images_cleared"] else ""))
    print(f"Characters saved:         {stats['chars_saved']:,}")
    print(f"Est. tokens saved:        {stats['est_tokens_saved']:,}")
    if stats["tool_use_result_cleared"]:
        print(f"toolUseResult sidecars:   {stats['tool_use_result_cleared']} cleared, "
              f"{stats['sidecar_chars_saved']:,} chars (on-disk only — this payload "
              f"is not sent to the model, so it is NOT in the token figure above)")
    if stats["by_tool"]:
        print("\nBy tool:")
        for name in sorted(stats["by_tool"]):
            t = stats["by_tool"][name]
            print(f"  {name:30s}  cleared: {t['cleared']:4d}  chars: {t['chars_saved']:>10,}")

    if dry_run:
        print("\n[dry run] No changes written.")
    else:
        save_session(session_path, objects, create_backup=not no_backup)
        print(f"\nSession saved: {session_path}")

    return stats
