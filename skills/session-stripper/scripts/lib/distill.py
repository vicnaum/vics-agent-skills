"""Size and collapse complete prompt ranges in a detached, verified fork."""

import hashlib
import json
import re
import shutil
import uuid
from collections import Counter

from .analyze import _extract_text_from_content, health_check
from .chain import (build_uuid_index, calibration, compute_active_chain_tokens, count_content_chars,
                    estimate_tokens, load_session, obj_image_tokens, reset_usage_metadata, restored_records,
                    save_session, session_model, walk_active_chain)
from .compact_range import compact_range
from .fork import fork_session
from .image_tokens import tier_for_model

TOKEN_KEYS = ("user", "assistant_final", "assistant_mid", "thinking", "tools", "images")
SNIPPET_SIZES = (120, 100, 80, 60, 40)
NOISE_PREFIXES = ("<system-reminder>", "<task-notification>", "<local-command", "<command-name>",
                  "<command-message>", "[Request interrupted", "[Context from", "[Prior context")
LOCAL_COMMAND = re.compile(r"^/(?:cd|rename|model|effort|exit|quit|status|clear|compact|help|rewind)(?:\s|$)")


def _preview(text, length=SNIPPET_SIZES[0]):
    text = " ".join(text.split())
    return text if len(text) <= length else text[:length - 1] + "…"


def _prompt(record):
    """Return a preview and kind for standalone user messages, including background notices."""
    if record.get("type") != "user" or record.get("isSidechain") or record.get("isCompactSummary"):
        return None
    content = (record.get("message") or {}).get("content")
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return None
    text = _extract_text_from_content(content).strip()
    if text.startswith("<persisted-range"):
        return "[offloaded epoch]", False
    origin = (record.get("origin") or {}).get("kind")
    if origin == "plugin" and record["origin"].get("asUser") is True and record["origin"].get("name") in ("sess", "simmer"):
        origin = "human"        # the user's own words, sent through the sess app's mod
    keepalive = "[agent-chat keepalive]" in text and (
        origin == "peer" or record.get("turnOrigin") == "peer" or text.startswith("[agent-chat keepalive]"))
    if (record.get("isMeta") or origin == "task-notification" or keepalive
            or text.startswith(NOISE_PREFIXES) or LOCAL_COMMAND.match(text)):
        return "", True
    if origin not in (None, "human") or record.get("turnOrigin") == "peer" or text.startswith("[agent-chat"):
        return None
    if text:
        return _preview(text), False
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "image" for b in content):
        return "[image]", False
    return "", True


def _tool_spans(chain):
    """Deltas for boundaries that would cut a tool call away from its result."""
    calls, deltas = {}, Counter()
    for pos, record in enumerate(chain):
        content = (record.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else ():
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id"):
                calls[block["id"]] = pos
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                deltas[calls[block["tool_use_id"]] + 1] += 1
                deltas[pos + 1] -= 1
    return deltas


def _turn_rows(chain, factor, tier, start, end, preview, noise_positions, restored=()):
    first, last = chain[start], chain[end - 1]
    sizes = dict.fromkeys(TOKEN_KEYS, 0)
    assistant_groups = {}
    for record in chain[start:end]:
        chars = count_content_chars(record)
        tokens = round(estimate_tokens(chars["text"] + chars["other"]) * factor)
        sizes["thinking"] += round(estimate_tokens(chars["thinking"]) * factor)
        sizes["tools"] += round(estimate_tokens(chars["tool_use"] + chars["tool_result"]) * factor)
        sizes["images"] += obj_image_tokens(record, tier)
        if record["type"] == "assistant":
            sizes["assistant_mid"] += tokens
            message = record.get("message") or {}
            if not noise_positions and message.get("model") != "<synthetic>":
                group = assistant_groups.setdefault(message.get("id") or record["uuid"],
                                                    {"text": "", "tokens": 0, "has_tool": False})
                text = _extract_text_from_content(message.get("content")).strip()
                if text and len(group["text"]) < SNIPPET_SIZES[0]:
                    group["text"] = _preview(group["text"] + " " + text)
                group["tokens"] += tokens
                group["has_tool"] |= bool(chars["tool_use"])
        else:
            sizes["user"] += tokens
    for pos, record in restored:        # parallel calls and results that sit beside the chain
        if start <= pos < end:
            chars = count_content_chars(record)
            sizes["thinking"] += round(estimate_tokens(chars["thinking"]) * factor)
            sizes["tools"] += round(estimate_tokens(chars["tool_use"] + chars["tool_result"]) * factor)
            sizes["assistant_mid"] += round(estimate_tokens(chars["text"] + chars["other"]) * factor)
            sizes["images"] += obj_image_tokens(record, tier)
    # Claude may emit a tool preamble and its tool_use in separate records
    # with the same API message ID. Count that entire group as mid-turn text.
    final = next((g for g in reversed(assistant_groups.values()) if g["text"] and not g["has_tool"]), None)
    if final:
        sizes["assistant_final"] = final["tokens"]
        sizes["assistant_mid"] -= final["tokens"]
    return {"first_uuid": first["uuid"], "last_uuid": last["uuid"], "start": start, "end": end - 1,
            "time": first.get("timestamp"), "preview": preview, "reply_preview": final["text"] if final else "",
            "tokens": sizes, "noise_count": len(noise_positions),
            "last_notice_uuid": chain[noise_positions[-1]]["uuid"] if noise_positions else None}


def _turns(chain, factor, records=()):
    tier = tier_for_model(session_model(chain))
    deltas = _tool_spans(chain)
    restored = restored_records(records, chain) if records else ()
    turns, start, preview, notices, active = [], None, "", [], 0
    for pos, record in enumerate(chain):
        active += deltas[pos]
        prompt = _prompt(record)
        if prompt is None or active:
            continue
        next_preview, noise = prompt
        if noise and notices:
            notices.append(pos)
            continue
        if start is not None:
            turns.append(_turn_rows(chain, factor, tier, start, pos, preview, notices, restored))
        start, preview, notices = pos, next_preview, [pos] if noise else []
    if start is not None:
        turns.append(_turn_rows(chain, factor, tier, start, len(chain), preview, notices, restored))
    keys = {key: key.replace("-", "") for r in turns for key in (r["first_uuid"], r["last_notice_uuid"]) if key}
    counts = Counter(key[:8] for key in keys.values())
    ids = {uid: "#" + (key[:8] if counts[key[:8]] == 1 else key) for uid, key in keys.items()}
    for index, row in enumerate(turns, 1):
        row.update(index=index, id=ids[row["first_uuid"]], last_id=ids[row["last_notice_uuid"] or row["first_uuid"]])
    return turns


def _map_line(row, chars):
    if row["noise_count"]:
        span = row["id"] if row["id"] == row["last_id"] else f'{row["id"]}-{row["last_id"]}'
        total = sum(row["tokens"].values())
        count = row["noise_count"]
        return f'{span} ({count} background {"notice" if count == 1 else "notices"}, {total} tok)'
    stamp = (row["time"] or "")[5:16].replace("T", " ")
    counts = "/".join(str(row["tokens"][key]) for key in TOKEN_KEYS)
    return (f'{row["id"]} {stamp or "-"} {counts} '
            f'{_preview(row["preview"], chars)} → {_preview(row["reply_preview"], chars) or "-"}')


def _render_map(turns, free):
    budget = 10_000 if free is None else min(10_000, max(0, free) * 15 // 100)
    for chars in SNIPPET_SIZES:
        lines = [_map_line(row, chars) for row in turns]
        tokens = (len(json.dumps(lines, ensure_ascii=False).encode("utf-8")) + 3) // 4
        if tokens <= budget:
            break
    return {"lines": lines, "estimated_tokens": tokens, "snippet_chars": chars, "budget_tokens": budget,
            "noise_rows": sum(bool(r["noise_count"]) for r in turns),
            "noise_count": sum(r["noise_count"] for r in turns), "over_budget": tokens > budget}


def _source(path, end, leaf):
    with open(path, "rb") as stream:
        prefix = stream.read() if end is None else stream.read(end)
    if end is not None and (len(prefix) != end or not prefix.endswith(b"\n")):
        raise ValueError("the transcript snapshot is incomplete")
    if end is None and not prefix.endswith(b"\n"):
        prefix = prefix[:prefix.rfind(b"\n") + 1]
    records = [json.loads(line) for line in prefix.split(b"\n") if line.strip()]
    normal = walk_active_chain(records)
    if not normal:
        raise ValueError("the source has no active conversation")
    chain = normal
    if leaf:
        index = build_uuid_index(records)
        # Sess also tracks system envelopes, but Claude resumes at the nearest
        # user or assistant ancestor. Match compact-range's frame of reference.
        found = walk_active_chain(records, index, leaf_uuid=leaf)
        while found and found[-1].get("type") not in ("user", "assistant"):
            found.pop()
        if not found:
            raise ValueError("the selected rewind has no conversation leaf")
        chain = found
    if chain[-1]["uuid"] != normal[-1]["uuid"]:
        # A native rewind can leave later attempts in the append-only file.
        # Publish only the selected branch, and reduce from the same chain we sized.
        active = {r["uuid"] for r in chain} | {r["uuid"] for _, r in restored_records(records, chain)}
        records = [r for r in records if r.get("uuid") in active or "uuid" not in r]
    return records, chain, hashlib.sha256(prefix).hexdigest()


def size_map(path, end=None, leaf=None, free=None, retained=(), retained_ends=()):
    records, chain, digest = _source(path, end, leaf)
    factor = (calibration(records) or {}).get("factor", 1.0)
    turns = _turns(chain, factor, records)
    continuation = 0
    for old, new in zip(retained, turns):
        if (old != new["first_uuid"] or
                (continuation < len(retained_ends) and retained_ends[continuation] != new["last_uuid"])):
            break
        continuation += 1
    return {"turns": turns, "context": compute_active_chain_tokens(records, factor=factor), "digest": digest,
            "unchanged_turns": continuation, "map": _render_map(turns[continuation:], free)}


def build_ranges(path, end, leaf, digest, epochs, title, tail=None):
    """epochs cover the snapshot (end, leaf). tail = (end, leaf) of a later state of the same conversation: whatever
    was said after the snapshot is kept word for word behind it."""
    records, chain, actual = _source(path, end, leaf)
    if actual != digest:
        raise ValueError("the original transcript changed since Smart distill started")
    factor = (calibration(records) or {}).get("factor", 1.0)
    turns = _turns(chain, factor, records)
    last_by_uuid = {r["last_uuid"]: r for r in turns}
    ranges, next_turn = [], 0
    for epoch in epochs:
        first = turns[next_turn] if next_turn < len(turns) else None
        last = last_by_uuid.get(epoch["last_uuid"])
        decision = epoch["decision"]
        if (not first or not last or first["first_uuid"] != epoch["first_uuid"]
                or last["index"] < first["index"] or decision not in ("keep", "summarize", "drop")):
            raise ValueError("epochs must cover complete turns exactly once, in order")
        if decision != "keep":
            summary = epoch.get("summary", "").strip() if decision == "summarize" else "Offloaded by Smart distill."
            if not summary:
                raise ValueError("a summarized epoch must have a summary")
            ranges.append((first["start"], last["end"], summary))
        next_turn = last["index"]
    if not epochs or next_turn != len(turns):
        raise ValueError("epochs must cover every turn")

    if tail and tail["end"] > end:
        later, whole, _ = _source(path, tail["end"], tail.get("leaf"))
        if [r["uuid"] for r in whole[:len(chain)]] != [r["uuid"] for r in chain]:
            raise ValueError("the conversation went back to an earlier point since Smart distill started")
        records = later     # the ranges only touch positions inside the snapshot

    fork = str(uuid.uuid4())
    stage = fork_session(path, new_session_id=fork, custom_title=title, envelopes=records,
                         operation="smart-distill", staged=True)
    # Right to left keeps the positions of all remaining ranges stable.
    try:
        for first, last, summary in reversed(ranges):
            compact_range(stage, first, last, summary, no_backup=True, detached_fork=True)
        output = load_session(stage)
        ctx = compute_active_chain_tokens(output, factor=factor)
        reset_usage_metadata(output, ctx)
        save_session(stage, output, create_backup=False)
        if not health_check(stage):
            raise ValueError("Smart distill fork did not pass chain verification")
    except Exception:
        stage.unlink(missing_ok=True)
        shutil.rmtree(stage.parent / fork, ignore_errors=True)
        raise
    return {"stage": str(stage), "fork": fork, "context": ctx}
