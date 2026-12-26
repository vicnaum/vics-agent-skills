"""The newest messages a slim leaves alone, with everything between them.

A message is what someone said: the user, the session itself (every text it wrote), or another agent by mail. Tool
calls, results and reminders between the messages belong to the range but don't count, and neither do automatic pings.

Hidden thinking is the exception, on models that bind it to everything said before (preserved_thinking.py): the API
drops it from any history that was edited further up, so the stripper takes it out of the file as after every slim.
"""
from .attachment_cost import envelope_rendered_chars
from .chain import (chain_token_parts, estimate_tokens, load_session, restored_records, session_model,
                    walk_active_chain)
from .distill import _prompt
from .image_tokens import tier_for_model
from .strip_mail import _stop, deliveries

PING_SENDERS = ("watchdog", "keepalive")
PING_ANSWER = 80        # characters: what a session says to a ping ("ok")


def queued_prompt(record):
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


def _blocks(record):
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


def is_prompt(record):
    if queued_prompt(record):
        return True
    found = _prompt(record)
    if found is None:           # _prompt takes "[agent-chat ..." for mail; from the user himself it is a prompt
        return (record.get("type") == "user" and (record.get("origin") or {}).get("kind") == "human"
                and record.get("turnOrigin") != "peer" and not record.get("isSidechain")
                and not record.get("isCompactSummary")
                and not any(b.get("type") == "tool_result" for b in _blocks(record)))
    return bool(found[0] and not found[1] and found[0] != "[offloaded epoch]")


def message_positions(chain, beside=()):
    """The chain position of every message, oldest first; a record that holds two messages is there twice."""
    out, stops, pinged = [], set(), False
    siblings = {}
    for pos, record in beside:
        siblings.setdefault(pos, []).append(record)
    for i, on_chain in enumerate(chain):
        for record in (on_chain, *siblings.get(i, ())):
            if record.get("type") == "assistant":
                for block in _blocks(record):
                    text = (block.get("text") or "").strip() if block.get("type") == "text" else ""
                    if text and not (pinged and len(text) <= PING_ANSWER):
                        out.append(i)
                    pinged = pinged and not text            # one short answer belongs to the ping
                continue
            if is_prompt(record):
                out.append(i)
                pinged = False
                continue
            found = list(deliveries(record))
            if not found:
                continue
            pinged = all(mail.sender in PING_SENDERS for _, _, mail in found)      # a shortened ping says "keepalive"
            mails = [mail for _, _, mail in found if not mail.stub and mail.sender not in PING_SENDERS]
            raw = tuple(mail.raw for mail in mails)
            if not mails or raw in stops:                   # Claude logs a Stop delivery twice
                continue
            if _stop(record, found[0][0][found[0][1]]):
                stops.add(raw)
            out.extend([i] * len(mails))
    return out


def _whole(chain, beside, start):
    """Move `start` back until it cuts neither a tool call from its result nor one API message in two."""
    call_at, needs = {}, {}
    for i, record in [*enumerate(chain), *beside]:
        for block in _blocks(record):
            if block.get("type") == "tool_use":
                call_at[block.get("id")] = i
            elif block.get("type") == "tool_result":
                needs[i] = min(needs.get(i, i), call_at.get(block.get("tool_use_id"), i))
        mid = (record.get("message") or {}).get("id") if record.get("type") == "assistant" else None
        if mid:
            needs[i] = min(needs.get(i, i), call_at.setdefault(("message", mid), i))
    for i in range(len(chain) - 1, -1, -1):
        if i < start:
            break
        start = min(start, needs.get(i, i))
    return start


def kept_range(objects, messages):
    """-> {"messages", "tokens" (text at chars/4, images priced), "images" (tokens of those), "from_pos" (None: nothing
    is kept), "from_uuid", "uuids"}"""
    chain = walk_active_chain(objects) if messages else []
    if not chain:
        return {"messages": 0, "tokens": 0, "images": 0, "from_pos": None, "from_uuid": None, "uuids": set()}
    beside = restored_records(objects, chain)
    spoken = message_positions(chain, beside)
    # Fewer messages than that: all of it stays.
    start = _whole(chain, beside, spoken[-messages]) if len(spoken) >= messages else 0
    run = chain[start:] + [record for pos, record in beside if pos >= start]
    text, images = chain_token_parts(run, tier_for_model(session_model(chain)))
    return {"messages": min(messages, len(spoken)), "from_pos": start, "from_uuid": chain[start].get("uuid"),
            "tokens": estimate_tokens(text + sum(envelope_rendered_chars(record) for record in run)) + images,
            "images": images, "uuids": {record["uuid"] for record in run if record.get("uuid")}}


def for_args(args, objects=None):
    """The range a command was told to keep, read before its first pass moves any position."""
    wanted = getattr(args, "keep_messages", None)
    if not wanted:
        return None
    return kept_range(objects if objects is not None else load_session(args.session), wanted)
