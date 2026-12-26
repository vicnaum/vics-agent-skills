"""Trim agent-chat deliveries on the active chain, keeping their envelopes."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import re
import shlex

from .chain import compute_active_chain_tokens, load_session, restored_records, walk_active_chain
from .fork import read_state

HEADER = re.compile(r"(?m)^📨 agent-chat \([^\n)]+\):\n")
ENTRY = re.compile(r"(?m)^\[#[^\n\]]+\] \[(\d{4}-\d\d-\d\d \d\d:\d\d)\] ([\w.-]+)(?: → you)?: ?")
# Shared with dialogue trimming. Groups are sender, timestamp and recovery id.
STUB = re.compile(r"(?m)^\[mail from ([\w.-]+), ([\d :\-]+), [\d,]+ characters, removed: id ([\w-]+)\]$")
PING = "[automatic ping]"
PING_STUB = re.compile(r"(?m)^\[automatic ping\]$")
PEER_PREFIX = "Another Claude session sent a message:\n"
PEER_WARNING = "\n\nThis came from another Claude session"
TABLE = re.compile(r"\n<agent-mail-summary>\n.*?\n</agent-mail-summary>", re.S)
END = re.compile(r"\n\nThis came from another Claude session|\nIf nothing is actionable, acknowledge briefly and stop\.|\n</system-reminder|\n(?=📨 agent-chat )")
KEEPALIVE = re.compile(r"(?m)^(?:\[agent-chat keepalive\]|watchdog: [^\n]*read: agent-chat read)")


def _strings(parent, key):
    value = parent.get(key)
    if isinstance(value, str):
        yield parent, key
    elif isinstance(value, list):
        for i, block in enumerate(value):
            if isinstance(block, str):
                yield value, i
            elif isinstance(block, dict):
                if block.get("type") == "text":
                    yield from _strings(block, "text")
                elif "content" in block and "type" not in block:
                    yield from _strings(block, "content")


def fields(record):
    """Text alone is never evidence that a typed or queued prompt is mail."""
    a = record.get("attachment") or {}
    if (record.get("promptSource") in ("typed", "queued") or a.get("humanTurn")
            or a.get("promptSource") in ("typed", "queued")):
        return
    kind = None
    for origin in (record.get("origin"), a.get("origin")):
        if origin is not None:
            kind = origin.get("kind") if isinstance(origin, dict) else origin
            if kind != "peer":
                return
    if record.get("type") == "user":
        for owner, key in _strings(record.get("message") or {}, "content"):
            # A restored result can carry other text blocks beside the delivery.
            block = owner if isinstance(owner, dict) else {}
            origin = block.get("origin") or {}
            source = origin.get("kind") if isinstance(origin, dict) else origin
            if (source and source != "peer") or block.get("promptSource") in ("typed", "queued"):
                continue
            meta = record.get("isMeta") is True or block.get("isMeta") is True
            if kind == "peer" or source == "peer" or (meta and owner[key].startswith("Stop hook feedback:")):
                yield owner, key
    elif record.get("type") == "attachment":
        if a.get("type") == "queued_command" and kind == "peer":
            yield from _strings(a, "prompt")
        elif a.get("type") == "hook_additional_context":
            yield from _strings(a, "content")
        elif a.get("type") == "hook_blocking_error":
            error = a.get("blockingError")
            yield from _strings(error if isinstance(error, dict) else a, "blockingError")


@dataclass
class Mail:
    raw: str
    sender: str
    date: str
    body: str
    stub: bool = False
    ident: str = ""
    start: int = 0


def parse(text):
    """A hook list can include unrelated entries. Only split inside the mail payload."""
    text = TABLE.sub("", text)
    parts = []
    for header in HEADER.finditer(text):
        end = END.search(text, header.end())
        stop = end.start() if end else len(text)
        entries = list(ENTRY.finditer(text, header.end(), stop))
        stubs = list(STUB.finditer(text, header.end(), stop))
        pings = list(PING_STUB.finditer(text, header.end(), stop))
        starts = sorted(entries + stubs + pings, key=lambda match: match.start())
        if not starts or starts[0].start() != header.end():
            continue
        for i, match in enumerate(starts):
            if match.re == PING_STUB:
                parts.append((match.start(), Mail(PING, "keepalive", "", "", True)))
            elif match.re == STUB:
                parts.append((match.start(), Mail(match[0], match[1], match[2], "", True, match[3])))
            else:
                last = starts[i + 1].start() - 1 if i + 1 < len(starts) else stop
                parts.append((match.start(), Mail(text[match.start():last], match[2], match[1], text[match.end():last])))
    # A fully removed batch no longer has the agent-chat envelope. Its
    # stubs still occupy their original positions when numbering the record.
    if not HEADER.search(text):
        for match in STUB.finditer(text):
            parts.append((match.start(), Mail(match[0], match[1], match[2], "", True, match[3])))
        for match in PING_STUB.finditer(text):
            parts.append((match.start(), Mail(PING, "keepalive", "", "", True)))
    for ping in KEEPALIVE.finditer(text):
        if any(start <= ping.start() < start + len(m.raw) for start, m in parts):
            continue
        end = END.search(text, ping.end())
        parts.append((ping.start(), Mail(text[ping.start():end.start() if end else None], "keepalive", "", "")))
    for start, mail in sorted(parts, key=lambda item: item[0]):
        mail.start = start
        yield mail


def deliveries(record):
    number = 0
    for owner, key in fields(record):
        for mail in parse(owner[key]):
            number += 1
            if mail.stub and mail.ident and not mail.ident.startswith(record["uuid"][:8] + "-"):
                continue
            if not mail.stub:
                mail.ident = f"{record['uuid'][:8]}-{number}"
            yield owner, key, mail


def active_records(objects):
    """Include the parallel calls and results Claude restores at each chain position."""
    chain = walk_active_chain(objects)
    siblings = {}
    for pos, record in restored_records(objects, chain):
        siblings.setdefault(pos, []).append(record)
    for pos, record in enumerate(chain):
        yield record
        yield from siblings.get(pos, ())


def show_mail(path, ident):
    seen = set()
    while path and path not in seen:
        seen.add(path)
        matches = [mail.raw for record in active_records(load_session(path))
                   if record.get("uuid", "")[:8] == ident.split("-")[0]
                   for _, _, mail in deliveries(record) if mail.ident == ident and not mail.stub]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise SystemExit("Ambiguous mail id")
        path = (read_state(path) or {}).get("source")
    raise SystemExit("Mail id not found in session or its sources")


def recipients(record):
    blocks = (record.get("message") or {}).get("content")
    if not isinstance(blocks, list):
        return
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        inputs = block.get("input")
        command = inputs.get("command") if isinstance(inputs, dict) else None
        if not isinstance(command, str) or "agent-chat" not in command:
            continue
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            continue
        sending = False
        for i, token in enumerate(tokens):
            if token.split("/")[-1] == "agent-chat":
                sending = tokens[i + 1:i + 2] == ["send"]
            elif token in (";", "|", "||", "&&", "&"):
                sending = False
            elif sending and (token == "--to" or token.startswith("--to=")):
                name = (tokens[i + 1:i + 2] or [""])[0] if token == "--to" else token[5:]
                if re.fullmatch(r"[\w.-]+", name):
                    yield name


def summary(contacts, agents):
    rows = ["<agent-mail-summary>", "State at slim time (may be stale). Read originals with stripper.py show-mail <session> <id>.",
            "Agent | received / sent | first | last | last mail | task | state"]
    names = sorted(contacts, key=lambda n: -contacts[n]["received"])
    for name in names[:15]:
        c = contacts[name]
        agent = agents.get(name, {})
        task = (agent.get("task") or "")[:120]
        state = agent.get("state", "gone" if agents else "")
        rows.append(f"{name} | {c['received']} / {c['sent']} | {c['first']} | {c['last']} | "
                    f"{c['body']} | {task} | {state}")
    if len(names) > 15:
        rows.append(f"and {len(names)-15} more")
    return "\n" + "\n".join(rows + ["</agent-mail-summary>"])


def _stop(record, text):
    return ((record.get("attachment") or {}).get("type") == "hook_blocking_error"
            or text.startswith("Stop hook feedback:"))


def timestamp(record):
    try:
        return datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError, AttributeError):
        return None


def strip_mail(objects, path, hours=6, each=3, agents=None, *, undo=None, before=None, keep=()):
    """Edit in memory. Preview can undo just the mail edits to price both Strip choices."""
    chain = active_records(objects)
    end = next((t for t in map(timestamp, reversed(objects)) if t is not None), None)
    prior = read_state(path) or {}
    visited = set()
    while "mail_contacts" not in prior and prior.get("source") and prior["source"] not in visited:
        visited.add(prior["source"])
        prior = read_state(prior["source"]) or {}
    # Outgoing commands disappear from tool inputs. With --mail-keep-each 0
    # even the latest excerpt can disappear. Carry just those facts forward.
    history = prior.get("mail_contacts", {})
    contacts, items, remaining = {}, [], Counter()
    seen_stop, counted = {}, set()
    chars = count = 0
    staying = {}
    for r in chain:
        if r.get("type") == "assistant":
            for name in recipients(r):
                date = r.get("timestamp", "")[:16].replace("T", " ")
                # A send that stays in the transcript is counted again next time: only the others are carried on.
                row = (staying if r.get("uuid") in keep else history).setdefault(name, {})
                row.setdefault("first", date)
                row.update(last=date, count=row.get("count", 0) + 1)
            continue
        for owner, key, mail in deliveries(r):
            ping = mail.sender in ("watchdog", "keepalive")
            # Stop can be logged both as feedback and as a blocking attachment.
            kind = (r.get("attachment") or {}).get("type")
            duplicate = False
            identity = mail.raw.split("removed: id ")[0] if mail.stub else mail.raw
            if _stop(r, owner[key]):
                duplicate = identity in seen_stop and seen_stop[identity] != kind
                if duplicate:
                    del seen_stop[identity]
                else:
                    seen_stop[identity] = kind
            if not mail.stub:
                chars += len(mail.raw)
                field = (id(owner), key)
                if field not in counted:
                    counted.add(field)
                    text = owner[key]
                    if text.startswith(PEER_PREFIX) and PEER_WARNING in text:
                        chars += len(PEER_PREFIX) + len(text) - text.index(PEER_WARNING)
                    chars += sum(len(h[0]) for h in HEADER.finditer(text))
                count += int(not duplicate)
            if not ping and not duplicate:
                row = contacts.setdefault(mail.sender, dict(first=mail.date, received=0, sent=0, body=""))
                row.update(last=mail.date, received=row["received"] + 1)
                if not mail.stub:
                    row["body"] = mail.body[:90]
                    remaining[mail.sender] += 1
            items.append((r, owner, key, mail, ping, duplicate))

    for name, row in contacts.items():
        s = history.get(name, {})
        for sends in (s, staying.get(name, {})):
            if sends.get("count"):
                row.update(sent=row["sent"] + sends["count"], first=min(row["first"], sends["first"]),
                           last=max(row["last"], sends["last"]))

        if not row["body"]:
            row["body"] = s.get("excerpt", "")
        if each == 0:
            history.setdefault(name, {})["excerpt"] = row["body"]

    if not items:
        return dict(tokens=0, tokens_saved=0, count=0, share=0), False, history
    if before is None:
        before = compute_active_chain_tokens(objects)
    changes, newest, decisions = {}, None, {}
    # A Stop delivery logged twice, once on each side of the untouched range: both copies stay, or the next slim
    # would take the line and the original for two mails.
    held = {m.raw for r, owner, key, m, _, _ in items if r.get("uuid") in keep and _stop(r, owner[key])}
    for r, owner, key, m, ping, duplicate in items:
        if r.get("uuid") in keep or not m.stub and m.raw in held and _stop(r, owner[key]):
            decisions.setdefault(m.raw, False)
            continue
        field = (id(owner), key)
        if field not in changes:
            changes[field] = (r, owner, key, [])
        edits = changes[field][3]
        if m.stub:
            stub = m.raw
        else:
            when = timestamp(r)
            if duplicate:
                remove = decisions[m.raw]
            else:
                if not ping:
                    remaining[m.sender] -= 1
                remove = ping or (when is not None and end is not None and end - when > hours * 3600
                                  and remaining[m.sender] >= each)
                decisions[m.raw] = remove
            if not remove:
                continue
            stub = PING if ping else (f"[mail from {m.sender}, {m.date}, {len(m.body):,} characters, "
                                      f"removed: id {m.ident}]")
        edits.append((m.start, m.start + len(m.raw), stub))
        if not ping:
            newest = stub

    changed = False
    for r, owner, key, edits in changes.values():
        if not edits:
            continue
        old = owner[key]
        text = TABLE.sub("", old)
        for start, stop, stub in reversed(edits):
            if stub == newest:
                stub += summary(contacts, agents or {})
            text = text[:start] + stub + text[stop:]
        if r["type"] == "user" and text.startswith(PEER_PREFIX) and PEER_WARNING in text:
            payload = text[len(PEER_PREFIX):text.index(PEER_WARNING)]
            # Keep Claude's peer warning whenever any original message survives.
            if not ENTRY.search(TABLE.sub("", payload)) and not KEEPALIVE.search(payload):
                text = payload
        # Drop the envelope only if it contains exclusively our placeholders.
        payload = TABLE.sub("", text)
        header = HEADER.search(payload)
        if header and not HEADER.search(payload, header.end()):
            end_marker = END.search(payload, header.end())
            lines = payload[header.end():end_marker.start() if end_marker else None].splitlines()
            if lines and all(line == PING or STUB.fullmatch(line) for line in lines):
                text = text.replace(header[0], "", 1)
        if text != old:
            changed = True
            if undo is not None:
                undo.append((owner, key, old))
            owner[key] = text
            for mirror, k in _strings(r, "rendered"):
                if old in mirror[k]:
                    if undo is not None:
                        undo.append((mirror, k, mirror[k]))
                    mirror[k] = mirror[k].replace(old, text, 1)
    saved = before - compute_active_chain_tokens(objects) if changed and undo is None else 0
    return dict(tokens=chars // 4, tokens_saved=saved, count=count,
                share=min(1, (chars // 4) / max(1, before))), changed, history
