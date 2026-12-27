"""Claude fork ancestry shared by the sess CLI and the web collector."""
import json
import os
import re
from collections import defaultdict, deque
from datetime import datetime
from functools import lru_cache
from pathlib import Path

CLAUDE_HOME = Path(os.environ.get("SESS_CLAUDE_HOME", "~/.claude")).expanduser()
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_title_cache = {}
# Transcripts only grow, so the scan state (offset + titles found so far) is kept on disk: after a restart
# only the bytes added since are read. Keyed by path; identity/signature guard against replaced files.
_TITLE_CACHE_FILE = Path(os.environ.get("SESS_DIR") or CLAUDE_HOME / "sess").expanduser() / "title-cache.json"
_title_cache_dirty = [False, 0.0]


def _load_title_cache():
    try:
        with open(_TITLE_CACHE_FILE) as f:
            raw = json.load(f)
        for path, (identity, signature, offset, titles) in raw.items():
            _title_cache[path] = (tuple(identity), tuple(signature), offset, titles)
    except (OSError, ValueError, TypeError):
        pass


def save_title_cache(force=False):
    import time
    if not _title_cache_dirty[0] or (not force and time.time() - _title_cache_dirty[1] < 30):
        return
    try:
        _TITLE_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _TITLE_CACHE_FILE.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump({p: list(v) for p, v in _title_cache.items()}, f)
        os.replace(tmp, _TITLE_CACHE_FILE)
        _title_cache_dirty[:] = [False, time.time()]
    except OSError:
        pass


_load_title_cache()
_stripped_suffix = re.compile(r" \(Stripped(?: \d+)?\)$")


def auto_name(name, cwd):
    folder = Path(cwd).name if cwd else ""
    return bool(folder and re.fullmatch(re.escape(folder) + r"-[0-9a-f]{2,4}", name or ""))


def real_title(title, cwd, first=None):
    if not isinstance(title, str) or not title.strip() or auto_name(title, cwd):
        return None
    title = title.strip()
    if title.lower().startswith(("<", "[prior context", "[context from")):
        return None
    # Claude and session-stripper can store a preview as a custom-title.
    preview = _stripped_suffix.sub("", title)
    if preview == "Untitled session" and preview != title:
        return None
    if first:
        normalized = " ".join(first.split())
        if " ".join(preview.split()) in {normalized, " ".join(first.strip()[:80].split()), normalized[:80]}:
            return None
    return title


def first_prompt(row):
    if row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain"):
        return None
    content = (row.get("message") or {}).get("content")
    if isinstance(content, str):
        text = content.strip()
    elif isinstance(content, list):
        if any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
            return None
        text = " ".join(block.get("text", "") for block in content
                        if isinstance(block, dict) and block.get("type") == "text").strip()
    else:
        return None
    if text and not text.startswith(("<", "[Context from", "[Prior context")):
        return text[:600]
    return None


def transcript_titles(path, cwd, first):
    """Find the last real custom and AI titles, including records between the head and tail."""
    with open(path, "rb") as stream:
        stat = os.fstat(stream.fileno())
        stripped = os.path.isfile(f"{path}.stripper.json")
        identity = (stat.st_dev, stat.st_ino, cwd, first, stripped)
        signature = (stat.st_mtime_ns, stat.st_size)
        old = _title_cache.get(path)
        titles = {}
        if old and old[0] == identity:
            if old[1] == signature:
                return old[3]
            if old[1][1] < stat.st_size:
                stream.seek(old[2])
                titles.update(old[3])
        # Read big chunks and let bytes.find locate the rare title records; only those lines are parsed.
        # (A Python loop over every line of every transcript made a cold sess start take ~15 s.)
        offset = stream.tell()
        remaining = stat.st_size - offset
        carry = b""
        while remaining > 0:
            chunk = stream.read(min(8 << 20, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            buf = carry + chunk
            end = buf.rfind(b"\n") + 1          # only complete lines; the rest waits for the next chunk
            complete, carry = buf[:end], buf[end:]
            hits = []
            for marker in (b'"custom-title"', b'"ai-title"'):
                at = complete.find(marker)
                while at != -1:
                    start = complete.rfind(b"\n", 0, at) + 1
                    stop = complete.find(b"\n", at) + 1
                    hits.append((start, complete[start:stop]))
                    at = complete.find(marker, stop)
            for _, raw in sorted(set(hits)):
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("type") not in ("custom-title", "ai-title"):
                    continue
                title = real_title(row.get("customTitle") or row.get("aiTitle") or row.get("title"), cwd, first)
                if title and not (stripped and _stripped_suffix.search(title)):
                    titles[row["type"]] = title
            offset += len(complete)
        _title_cache[path] = (identity, signature, offset, titles)
        _title_cache_dirty[0] = True
    save_title_cache()
    return titles


def lineage_title(heads, sid, *, live_title=None, parked=None):
    ordered = sorted(heads, key=lambda member: (heads[member].get("mtime", 0), member == sid, member),
                     reverse=True)
    for member in ordered:
        if heads[member].get("custom-title"):
            return heads[member]["custom-title"], "user"
    if live_title or parked:
        return live_title or parked, "user"
    for member in ordered:
        if heads[member].get("ai-title"):
            return heads[member]["ai-title"], "ai"
    return None, "id"


def _signature(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_size, getattr(stat, "st_birthtime", 0)


@lru_cache(maxsize=16384)
def _read_fact(path, signature, sidecar, sidecar_signature):
    sid = path.stem

    def valid(value):
        return isinstance(value, str) and value != sid and SESSION_ID.fullmatch(value)

    stripped = None
    if sidecar_signature:
        try:
            source = json.loads(sidecar.read_text()).get("source")
            if source and valid(candidate := Path(source).stem):
                stripped = candidate
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    copied = derived = forked = first_own = None
    offset = 0
    with path.open("rb") as f:
        for line in f:
            if first_own is not None and (copied or offset >= 300_000):
                break
            offset += len(line)
            if first_own is not None and b'"derived-from"' not in line and (forked or b'"forkedFrom"' not in line):
                continue
            if b'"sessionId"' not in line and b'"derived-from"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            owner, kind = row.get("sessionId"), row.get("type")
            # Claude can write its new title and settings before replaying the source's messages.
            if (first_own is None and not row.get("isSidechain")
                    and (kind in ("user", "assistant") or (row.get("uuid") and row.get("timestamp")))):
                if owner == sid:
                    first_own = row.get("timestamp") or ""
                elif valid(owner):
                    copied = owner
            if owner == sid and not forked:
                link = row.get("forkedFrom")
                if isinstance(link, dict) and valid(link.get("sessionId")):
                    forked = link
            if kind == "derived-from" and owner in (None, sid) and isinstance(row.get("sessions"), list):
                # Claude writes the ancestry oldest first. The last fork entry is the direct source.
                derived = next((entry["id"] for entry in reversed(row["sessions"])
                                if isinstance(entry, dict) and entry.get("type") == "claude_code_session"
                                and entry.get("via") == "fork" and valid(entry.get("id"))), derived)

    fork_marker = (forked or {}).get("sessionId")
    parent = copied or stripped or derived or fork_marker
    continuation = bool(parent and (parent == stripped or (forked and parent == forked["sessionId"]
                                                            and forked.get("operation") == "rewind")))
    mtime, _, birth = signature
    if copied and first_own:
        try:
            birth = datetime.fromisoformat(first_own.replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError, OverflowError):
            pass
    marked_parent = stripped or fork_marker
    return dict(parent=parent, continuation=continuation, birth=birth, mtime=mtime / 1e9,
                parent_corrected=bool(marked_parent and parent != marked_parent), marked=marked_parent)


@lru_cache(maxsize=1024)
def _project_transcripts(directory, stamp):
    """Only the directory listing is reusable. An append changes no directory times."""
    with os.scandir(directory) as entries:
        return tuple((e.name[:-6], directory / e.name) for e in entries
                     if e.name.endswith(".jsonl") and SESSION_ID.fullmatch(e.name[:-6]))


def _transcripts(root):
    for directory in root.glob("*"):
        try:
            st = directory.stat()
            stamp = st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns
            for sid, path in _project_transcripts(directory, stamp):
                yield sid, directory, path
        except OSError:
            continue  # like glob, skip missing, unreadable and non-directory entries


def transcript_facts(sids, paths=(), *, claude_home=CLAUDE_HOME, extra_homes=()):
    """Index all forks in the selected projects, even if a kept branch has aged out."""
    if not sids and not paths:
        return {}
    # Reconsider duplicate paths on every pass: either copy can become the newest.
    indexed = {}
    for home in (claude_home, *extra_homes):
        root = home / "projects"
        for sid, directory, path in _transcripts(root):
            if home != claude_home and not path.resolve().is_relative_to(root):
                continue
            other = indexed.get(sid)
            if other:
                previous = other[1]
                if not previous.is_relative_to(home):
                    raise ValueError(f"Multiple Claude profiles contain session {sid}")
                try:
                    if path.stat().st_mtime <= previous.stat().st_mtime:
                        continue
                except OSError:
                    continue
            indexed[sid] = directory, path
    dirs = set()
    for path in map(Path, paths):
        indexed[path.stem] = path.parent, path
        dirs.add(path.parent)
    dirs.update(indexed[sid][0] for sid in sids if sid in indexed)
    pending = deque((sid, path) for sid, (directory, path) in indexed.items() if directory in dirs)
    facts = {}
    while pending:
        sid, path = pending.popleft()
        if sid in facts:
            continue
        sidecar = path.with_suffix(".jsonl.stripper.json")
        try:
            signature = _signature(path)
            if not signature:
                continue
            fact = _read_fact(path, signature, sidecar, _signature(sidecar))
        except OSError:
            continue  # transient file/permission error; the next read can try again
        facts[sid] = {**fact, "path": str(path)}
        parent = fact["parent"]
        if parent in indexed and parent not in facts:
            pending.append((parent, indexed[parent][1]))
    return facts


def branch_ids(facts, live=(), tracked=(), splits=(), links=None):
    """Return member -> branch, member -> lineage, new split roots, and abandoned copies.

    Creation order breaks native sibling ties. Once a split has been observed, remember
    it even after the original is removed. If ancestry corrects a stale parent marker,
    apply the continuation rule to the actual parent. Explicit strip/rewind edges continue, unless the user made
    the copy for another task (a recorded split).
    """
    live, tracked, splits = set(live), set(tracked), set(splits)
    parents = {sid: f["parent"] for sid, f in facts.items() if f.get("parent")}
    # A copy the user made for another task stays its own session, even when a strip made it.
    explicit = {sid for sid, f in facts.items() if f.get("continuation")} - splits
    links = links or {}

    def ancestors(node):
        """The source chain above node, by Claude's evidence and sess's own links."""
        seen = []
        while len(seen) < 64:
            node = links.get(node) or facts.get(node, {}).get("parent")
            if not node or node in seen:
                break
            seen.append(node)
        return seen

    via_ancestor = {}
    for sid, parent in links.items():
        # sess's own link wins when Claude's evidence names the same source: a Smart distill keeps old eras,
        # so its first copied rows can belong to a much older ancestor than the session it was made from.
        detected = parents.get(sid, parent)
        if sid != parent and (detected == parent or facts.get(sid, {}).get("marked") == parent):
            parents[sid] = parent
            explicit.add(sid)
        elif sid != parent and detected in ancestors(parent):
            # A strip renames the source's own fork marker (naming the source's parent) to the copy, so the
            # copy's evidence names an older session of the same chain. Decided below, once all links are in.
            via_ancestor[sid] = (parent, detected)
    for sid, (parent, detected) in via_ancestor.items():
        # Only when nothing else already continues that source: two diverged lines stay two rows.
        if not any(other != sid and parents.get(other) == parent and other in explicit for other in parents):
            parents[sid] = parent
            explicit.add(sid)
    children = defaultdict(list)
    for child, parent in parents.items():
        children[parent].append(child)

    abandoned = set()
    new_splits = set()
    corrected_splits = set()
    for parent, siblings in children.items():
        def created(sid):
            f = facts.get(sid, {})
            return f.get("birth") or f.get("mtime", 0), sid

        continuation = False
        for sid in sorted(siblings, key=created):
            if sid in explicit:
                continuation = True
                continue
            fact = facts.get(sid, {})
            birth = fact.get("birth", 0)
            parent_active = parent in live or (birth and facts.get(parent, {}).get("mtime", 0) > birth + 120)
            if sid in splits and not (fact.get("parent_corrected") and birth and parent in facts and not parent_active):
                continue
            if not continuation and not parent_active:
                continuation = True
                if sid in splits:
                    corrected_splits.add(sid)
                continue
            own_activity = (not birth or fact.get("mtime", 0) > birth + 60)
            if sid in live or sid in tracked or sid in children or own_activity:
                new_splits.add(sid)
            else:
                abandoned.add(sid)

    split_roots = (splits | new_splits) - explicit - corrected_splits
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
