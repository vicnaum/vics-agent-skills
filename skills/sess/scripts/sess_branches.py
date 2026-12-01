"""Claude fork ancestry shared by the sess CLI and the web collector."""
import json
import os
import re
from collections import defaultdict, deque
from functools import lru_cache
from pathlib import Path

CLAUDE_HOME = Path(os.environ.get("SESS_CLAUDE_HOME", "~/.claude")).expanduser()
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _signature(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_size, getattr(stat, "st_birthtime", 0)


@lru_cache(maxsize=16384)
def _read_fact(path, signature, sidecar, sidecar_signature):
    parent = None
    continuation = False
    if sidecar_signature:
        try:
            source = json.loads(sidecar.read_text()).get("source")
            parent = Path(source).stem if source else None
            continuation = bool(parent)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    if not parent:
        with path.open("rb") as f:
            prefix = f.read(300_000)
        for line in prefix.splitlines():
            if b'"forkedFrom"' not in line:
                continue
            try:
                link = json.loads(line).get("forkedFrom") or {}
                parent = link.get("sessionId")
                continuation = link.get("operation") == "rewind"
            except (ValueError, AttributeError):
                continue
            if parent:
                break
    if not isinstance(parent, str) or not SESSION_ID.fullmatch(parent) or parent == path.stem:
        parent, continuation = None, False
    mtime, _, birth = signature
    return dict(parent=parent, continuation=continuation, birth=birth, mtime=mtime / 1e9)


def transcript_facts(sids, paths=()):
    """Index all forks in the selected projects, even if a kept branch has aged out."""
    if not sids and not paths:
        return {}
    indexed = {p.stem: p for p in (CLAUDE_HOME / "projects").glob("*/*.jsonl") if SESSION_ID.fullmatch(p.stem)}
    indexed.update((p.stem, p) for p in map(Path, paths))
    dirs = {indexed[sid].parent for sid in sids if sid in indexed}
    dirs.update(Path(p).parent for p in paths)
    pending = deque(p for p in indexed.values() if p.parent in dirs)
    facts = {}
    while pending:
        path = pending.popleft()
        if path.stem in facts:
            continue
        sidecar = path.with_suffix(".jsonl.stripper.json")
        try:
            signature = _signature(path)
            if not signature:
                continue
            fact = _read_fact(path, signature, sidecar, _signature(sidecar))
        except OSError:
            continue  # transient file/permission error; the next read can try again
        facts[path.stem] = {**fact, "path": str(path)}
        if fact["parent"] in indexed and fact["parent"] not in facts:
            pending.append(indexed[fact["parent"]])
    return facts


def branch_ids(facts, live=(), tracked=(), splits=(), links=None):
    """Return member -> branch, member -> lineage, new split roots, and abandoned copies.

    Creation order breaks native sibling ties. Once a split has been observed, remember
    it even after the original is removed. Explicit strip/rewind edges always continue.
    """
    live, tracked, splits = set(live), set(tracked), set(splits)
    parents = {sid: f["parent"] for sid, f in facts.items() if f.get("parent")}
    explicit = {sid for sid, f in facts.items() if f.get("continuation")}
    for sid, parent in (links or {}).items():
        if sid not in parents and sid != parent:
            parents[sid] = parent
            explicit.add(sid)
    children = defaultdict(list)
    for child, parent in parents.items():
        children[parent].append(child)

    abandoned = set()
    new_splits = set()
    for parent, siblings in children.items():
        def created(sid):
            f = facts.get(sid, {})
            return f.get("birth") or f.get("mtime", 0), sid

        continuation = False
        for sid in sorted(siblings, key=created):
            if sid in explicit:
                continuation = True
                continue
            if sid in splits:
                continue
            birth = facts.get(sid, {}).get("birth", 0)
            parent_active = parent in live or (birth and facts.get(parent, {}).get("mtime", 0) > birth + 120)
            if not continuation and not parent_active:
                continuation = True
                continue
            own_activity = (not birth or facts.get(sid, {}).get("mtime", 0) > birth + 60)
            if sid in live or sid in tracked or sid in children or own_activity:
                new_splits.add(sid)
            else:
                abandoned.add(sid)

    split_roots = splits | new_splits
    ids, roots = {}, {}
    for sid in sorted(set(facts) | set(parents) | set(parents.values()) | live):
        chain = {}
        node = sid
        while node not in roots and node not in chain and node in parents:
            chain[node] = parents[node]
            node = parents[node]
        # A corrupt cycle is treated as one lineage rooted at its first visited member.
        root = roots.get(node, node)
        bid = ids.get(node, node)
        roots[node], ids[node] = root, bid
        for member in reversed(chain):
            bid = member if member in split_roots else bid
            roots[member], ids[member] = root, bid
    return ids, roots, new_splits, abandoned


def branch_heads(members, facts, live=(), current=None, links=None):
    """Choose a branch's current transcript. A continuation supersedes its source even if the source is idle."""
    members = set(members)
    sources = {facts[s].get("parent") or (links or {}).get(s) for s in members}
    leaves = members - sources or members
    return max(leaves, key=lambda s: (facts[s].get("birth") or facts[s].get("mtime", 0),
                                      s in live, s == current, facts[s].get("mtime", 0), s))
