"""Trim a conversation by deleting whole lines of the assistant's text. Nothing is ever rewritten.

`rows` numbers every line of the dialogue the model still sees; an outside reader (the sess app's Trim) answers with
line ranges to delete; `apply_ranges` deletes them. A script holds the guarantees, not the reader:
  - only lines of the assistant's own text and of an earlier strip's summary can go, never a word the user typed,
    never mail or anything else that arrived;
  - what stays is unchanged and in order;
  - tool calls stay with their results, and the parent chain stays whole.
"""

import hashlib
import json
import re
from pathlib import Path

from .chain import (build_uuid_index, estimate_tokens, load_session, remove_objects_and_rewire, restored_records,
                    save_session, walk_active_chain)
from .distill import _prompt
from .strip_mail import PING, STUB, fields

# What compact_range writes. A marker carries the origin of the first record it replaced, often the user's, and the
# user can paste one: see `_summary` for the proof that it is no text of his.
SUMMARY = re.compile(r'\A<persisted-range from="\d+" to="\d+" count="(\d+)">\n'
                     r'Saved to: ([0-9a-f-]{36})/persisted/message \(\1 files?\)\n(?:.*\n)?</persisted-range>\s*\Z', re.S)


def _texts(record):
    """[(block index or None for a plain string, text)]"""
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return [(None, content)]
    return [(i, b["text"]) for i, b in enumerate(content or [])
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]


def _summary(record, text, path):
    """True for a summary Claude Code or this tool wrote. Proof for ours: a marker keeps the uuid of the first record
    it replaced, and that very record lies among the saved originals. No typed or pasted message has that."""
    if record.get("isCompactSummary"):
        return True
    match = SUMMARY.match(text)
    if not match:
        return False
    name = Path(match[2]) / "persisted" / "message" / f"{record.get('uuid')}.json"
    project = Path(path).absolute().parent
    for folder in (project, project.parent):                    # beside the transcript, or it waits in a subfolder
        if (folder / name).is_file() or any(folder.glob(f"*/{name}")):
            return True
    return any(project.parent.parent.glob(f"*/{name}"))         # moved to another project, waiting in a subfolder


def _dialogue(objects):
    """Records of the active conversation in order, those beside the parent chain included."""
    chain = walk_active_chain(objects, build_uuid_index(objects))
    beside = {}
    for pos, record in restored_records(objects, chain):
        beside.setdefault(pos, []).append(record)
    for pos, record in enumerate(chain):
        yield record
        yield from beside.get(pos, ())


def _queued(record):
    """What the user typed while the agent worked: it reaches the model as an attachment."""
    a = record.get("attachment") if record.get("type") == "attachment" else None
    if not isinstance(a, dict) or a.get("type") != "queued_command":
        return ""
    origin = a.get("origin") or record.get("origin")
    if (origin.get("kind") if isinstance(origin, dict) else origin) != "human":
        return ""
    prompt = a.get("prompt")
    if isinstance(prompt, list):
        prompt = "\n".join(b.get("text", "") for b in prompt if isinstance(b, dict) and b.get("type") == "text")
    return prompt if isinstance(prompt, str) and prompt.strip() else ""


def _blocks(objects, path):
    """(record, block index, who, first deletable line, lines) for every text block, in order."""
    for record in _dialogue(objects):
        queued = _queued(record)
        if queued:
            yield record, None, "user", None, queued.split("\n")
            continue
        if record.get("type") not in ("user", "assistant") or record.get("isApiErrorMessage"):
            continue
        for index, text in _texts(record):
            if not text.strip():
                continue
            lines = text.split("\n")
            if record["type"] == "assistant":
                yield record, index, "agent", 0, lines
            elif _summary(record, text, path):
                # A strip's marker names the saved files in its first two lines and closes with a tag.
                yield record, index, "summary", 2 if SUMMARY.match(text) else 0, lines
            else:
                prompt = _prompt(record)
                yield record, index, "user" if prompt and prompt[0] and not prompt[1] else "other", None, lines


def rows(objects, path):
    """{"digest", "lines", "blocks": [{"start", "who", "ts", "text", "from"}]}: `start` is the number of the block's
    first line, `from` the first line in it that may be deleted (absent: none)."""
    out, number, digest = [], 1, hashlib.sha256()
    for record, index, who, first, lines in _blocks(objects, path):
        row = {"start": number, "who": who, "ts": record.get("timestamp"), "text": "\n".join(lines)}
        if first is not None:
            row["from"] = number + first
        digest.update(json.dumps([record.get("uuid"), index, who, row["text"]], ensure_ascii=False).encode())
        out.append(row)
        number += len(lines)
    return {"digest": digest.hexdigest(), "lines": number - 1, "blocks": out}


def _answered(positions, record_order, kept_agent):
    """Positions of `positions` (records that hold only removed mail) with an agent's word or tool call in their turn."""
    result = set()
    for start in positions:
        for record in record_order[start + 1:]:
            if record.get("type") == "user" and not _is_result(record):
                break
            if record.get("uuid") in kept_agent:
                result.add(start)
                break
    return result


def _is_result(record):
    content = (record.get("message") or {}).get("content")
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def apply_ranges(session_path, digest, ranges, dry_run=False):
    """Delete the lines in `ranges` ([[first, last], ...], numbers from `rows`). -> stats"""
    objects = load_session(session_path)
    current = rows(objects, session_path)
    if current["digest"] != digest:
        raise ValueError("the conversation changed since it was read")
    drop = set()
    for pair in ranges:
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2 or any(type(n) is not int for n in pair)
                or not 1 <= pair[0] <= pair[1] <= current["lines"]):
            raise ValueError(f"invalid line range {pair!r}")
        drop.update(range(pair[0], pair[1] + 1))

    number, deleted, refused, chars, edits = 1, 0, 0, 0, {}
    for record, index, who, first, lines in _blocks(objects, session_path):
        kept = []
        for offset, line in enumerate(lines):
            if number + offset not in drop:
                kept.append(line)
            elif first is None or offset < first or line.strip().startswith("</persisted-range>"):
                refused += 1
                kept.append(line)
            else:
                deleted += 1
                chars += len(line) + 1
        number += len(lines)
        if len(kept) != len(lines):
            edits.setdefault(id(record), (record, {}))[1][index] = "\n".join(kept)

    order = list(_dialogue(objects))
    before = _evidence(order, session_path)
    # Claude restores parallel tool calls through a record of the same message on the chain: that record must stay.
    beside = {(r.get("message") or {}).get("id") for _, r in
              restored_records(objects, walk_active_chain(objects, build_uuid_index(objects)))
              if r.get("type") == "assistant"} - {None}
    empty = set()
    for record, texts in edits.values():
        if (record["message"].get("id") in beside and not any(t.strip() for t in texts.values())):
            lost = sum(len(old.split("\n")) for i, old in _texts(record) if i in texts)
            deleted, refused = deleted - lost, refused + lost
            continue
        content = record["message"]["content"]
        if isinstance(content, str):
            record["message"] = {**record["message"], "content": texts[None]}
            if not texts[None].strip():
                empty.add(record["uuid"])
            continue
        content = [{**b, "text": texts[i]} if i in texts else b for i, b in enumerate(content)
                   if i not in texts or texts[i].strip()]
        record["message"] = {**record["message"], "content": content}
        if not any(b.get("type") not in ("thinking", "redacted_thinking") for b in content if isinstance(b, dict)):
            empty.add(record["uuid"])

    # A removed mail that nothing is left of in the agent's own words says nothing any more.
    speaking = {r["uuid"] for r in order if r.get("type") == "assistant" and r.get("uuid") not in empty
                and any(isinstance(b, dict) and b.get("type") in ("text", "tool_use")
                        for b in (r.get("message") or {}).get("content") or [])}
    stubs = [i for i, r in enumerate(order) if r.get("type") == "user" and _only_stubs(r)]
    answered = _answered(stubs, order, speaking)
    orphans = {order[i]["uuid"] for i in stubs if i not in answered}

    objects, removed, _, _ = remove_objects_and_rewire(objects, empty | orphans)
    if _evidence(_dialogue(objects), session_path) != before:
        raise RuntimeError("the trim would lose more than the agent's lines; nothing was changed")
    if not dry_run:
        save_session(session_path, objects, create_backup=False)
    return {"deleted_lines": deleted, "refused_lines": refused, "removed_records": removed,
            "removed_mail_lines": len(orphans), "est_tokens_saved": estimate_tokens(chars)}


def _evidence(records, path):
    """What a trim must never change: every word the user typed, and every tool call and result, in order."""
    out = []
    for record in records:
        content = (record.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict) and block.get("type") in ("tool_use", "tool_result"):
                out.append((block["type"], block.get("id") or block.get("tool_use_id")))
        if _queued(record):
            out.append(("queued", _queued(record)))
        elif record.get("type") == "user" and not _is_result(record) and not _delivered(record):
            out.extend(("user", text) for _, text in _texts(record) if text.strip() and not _summary(record, text, path))
    return out


def _delivered(record):
    """True when agent-chat brought every text of this record; its words alone are no evidence of that."""
    content = (record.get("message") or {}).get("content")
    if isinstance(content, list) and any(not isinstance(b, dict) or b.get("type") != "text" for b in content):
        return False
    texts = _texts(record)
    return bool(texts) and sum(1 for _ in fields(record)) == len(texts)


def _only_stubs(record):
    if not _delivered(record):
        return False
    lines = [line.strip() for _, text in _texts(record) for line in text.split("\n") if line.strip()]
    return bool(lines) and all(line == PING or STUB.fullmatch(line) for line in lines)
