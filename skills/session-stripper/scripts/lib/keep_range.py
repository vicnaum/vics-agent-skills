"""The newest exchanges a slim leaves alone: every record from the user's Nth last prompt on.

Hidden thinking is the exception, on models that bind it to everything said before (preserved_thinking.py): the API
drops it from any history that was edited further up, so the stripper takes it out of the file as after every slim.
"""
from .attachment_cost import envelope_rendered_chars
from .chain import (chain_token_parts, estimate_tokens, load_session, restored_records, session_model,
                    walk_active_chain)
from .distill import _prompt
from .image_tokens import tier_for_model

AUTO_PROMPTS = 3
AUTO_TOKENS = 100_000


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


def is_prompt(record):
    if queued_prompt(record):
        return True
    found = _prompt(record)
    if found is None:           # _prompt takes "[agent-chat ..." for mail; from the user himself it is a prompt
        content = (record.get("message") or {}).get("content")
        return (record.get("type") == "user" and (record.get("origin") or {}).get("kind") == "human"
                and record.get("turnOrigin") != "peer" and not record.get("isSidechain")
                and not record.get("isCompactSummary") and not (isinstance(content, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_result" for b in content)))
    return bool(found[0] and not found[1] and found[0] != "[offloaded epoch]")


def kept_range(objects, prompts):
    """prompts: a number, or "auto" for the newest few that fit AUTO_TOKENS.
    -> {"prompts", "tokens", "from_pos" (None: nothing is kept), "uuids"}"""
    chain = walk_active_chain(objects)
    starts = [i for i, record in enumerate(chain) if is_prompt(record)]
    beside = restored_records(objects, chain)
    tier = tier_for_model(session_model(chain))

    def records(start):
        return chain[start:] + [record for pos, record in beside if pos >= start]

    def tokens(start):
        run = records(start)
        text, images = chain_token_parts(run, tier)
        return estimate_tokens(text + sum(envelope_rendered_chars(record) for record in run)) + images
    nothing = {"prompts": 0, "tokens": 0, "from_pos": None, "uuids": set()}
    if prompts == "auto":
        best = nothing
        for count, start in enumerate(reversed(starts[-AUTO_PROMPTS:]), 1):
            size = tokens(start)
            if size > AUTO_TOKENS or not start:
                break
            best = {"prompts": count, "tokens": size, "from_pos": start}
    elif not prompts or not starts:
        best = nothing
    else:
        start = starts[-prompts] if len(starts) >= prompts else 0        # fewer prompts than that: all of it stays
        best = {"prompts": min(prompts, len(starts)), "tokens": tokens(start), "from_pos": start}
    if best["from_pos"] is not None:
        best["uuids"] = {record["uuid"] for record in records(best["from_pos"]) if record.get("uuid")}
    return best


def for_args(args, objects=None):
    """The range a command was told to keep, read before its first pass moves any position."""
    wanted = getattr(args, "keep_prompts", None)
    if wanted in (None, 0):
        return None
    return kept_range(objects if objects is not None else load_session(args.session), wanted)


def prompts_arg(value):
    if value == "auto":
        return value
    number = int(value)
    if number < 0:
        raise ValueError(value)
    return number
