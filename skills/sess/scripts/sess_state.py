"""The locked state reducer used by sess and its web app."""
import fcntl
import json
import os
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from sess_branches import CLAUDE_HOME, branch_ids, transcript_facts

SESS_DIR = Path(os.environ.get("SESS_DIR") or CLAUDE_HOME / "sess").expanduser()
STATE_VERSION = 1
_ANY = object()


def _read(path):
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"expected an object in {path}")
    return value


def _write(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def park_permission(directory, fork, source=None):
    """Share the server's session choices and its edit_json lock across a park."""
    path = Path(directory) / "claude-permissions.json"
    if source and path.exists():
        with open(str(path) + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            choices = _read(path)
            if source in choices:
                choices[fork] = choices[source]
                _write(path, json.dumps(choices).encode())
    return _read(path).get(fork, "bypassPermissions")


def _member(key):
    return key.split(":", 1)[-1] if not key.startswith("codex:") else key


@dataclass
class StateView:
    data: dict
    facts: dict
    ids: dict
    roots: dict
    abandoned: set

    def id_of(self, sid):
        return self.ids.get(sid, sid)

    def lineage_members(self, sid):
        root = self.roots.get(sid, sid)
        return (member for member in self.facts if self.roots.get(member, member) == root)


class StateStore:
    def __init__(self, directory=SESS_DIR, *, claude_roots=None):
        self.claude_roots = claude_roots
        self.dir = Path(directory)
        self.path = self.dir / "state.json"
        self._checked_account_forks = False

    def revision(self):
        try:
            return self.path.stat().st_mtime_ns
        except OSError:
            return 0

    @contextmanager
    def _edit(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with (self.dir / "state.json.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = _read(self.path)
            before = json.dumps(data)
            yield data
            if json.dumps(data) != before:
                _write(self.path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())

    def _backup(self, path):
        backup = path.with_suffix(path.suffix + ".pre-branch-ids.bak")
        if path.exists() and not backup.exists():
            _write(backup, path.read_bytes())

    def _facts(self, sids, paths):
        if self.claude_roots is None:
            return transcript_facts(sids, paths)
        home, *extra = self.claude_roots()
        return transcript_facts(sids, paths, claude_home=home, extra_homes=extra)

    def _migrate(self, data, live, candidates, paths):
        old_paths = [self.dir / f for f in ("kept.json", "names.json", "relations.json")]
        kept, names, roles = map(_read, old_paths)
        lineages = data.get("lineages", {})
        links = {}
        for lid, record in lineages.items():
            chain = list(dict.fromkeys([lid, *record.get("sessions", []), record.get("current") or lid]))
            links.update(zip(chain[1:], chain))

        web_keys = (set(kept.get("kept", {})) | set(kept.get("done", {})) |
                    set(names.get("sessions", {})) | set(roles))
        tracked = {_member(k) for k in web_keys} | set(lineages) | set(links)
        facts = self._facts(tracked | set(candidates) | set(live), paths)
        ids, _, splits, _ = branch_ids(facts, live, tracked, links=links)

        def branch(key):
            # The old bare lineage key belongs to its main branch. Split keys follow their member.
            member = _member(key)
            return ids.get(member, member) if member != key else key

        branches, projects = {}, {}
        for lid, old in sorted(lineages.items(), key=lambda item: item[1].get("since", 0)):
            bid = ids.get(old.get("current") or lid, ids.get(lid, lid))
            rec = branches.setdefault(bid, {})
            rec.update({k: v for k, v in old.items() if k not in ("sessions", "card", "name")})
            if old.get("name"):
                rec["park_title"] = old["name"]
            if old.get("card"):
                card = self.dir / "cards" / Path(old["card"]).name
                try:
                    rec["notes"] = card.read_text(errors="replace")
                except FileNotFoundError:
                    pass  # the backup still records the original card reference
        for key in kept.get("kept", {}):
            branches.setdefault(branch(key), {})["kept"] = True
        for key, since in sorted(kept.get("done", {}).items(), key=lambda item: item[1]):
            rec = branches.setdefault(branch(key), {})
            if since >= rec.get("since", 0):
                rec.update(state="done", since=since, kept=False)
        for rec in branches.values():
            if rec.get("state") == "done":
                rec["kept"] = False
        for key, role in sorted(roles.items(), key=lambda item: _member(item[0]) != item[0]):
            if role in ("worker", "session"):
                branches.setdefault(branch(key), {})["role"] = role
        for key, name in sorted(names.get("sessions", {}).items(),
                                key=lambda item: (item[1].get("by") != "haiku", item[1].get("at", 0))):
            if name.get("name"):
                branches.setdefault(branch(key), {}).update(name=name["name"], name_by=name.get("by"))
        for cwd, name in names.get("projects", {}).items():
            if name.get("name"):
                projects.setdefault(cwd, {}).update(name=name["name"], name_by=name.get("by"))
        for bucket, archived in (("projects_archived", True), ("projects_unarchived", False)):
            for cwd in kept.get(bucket, {}):
                projects.setdefault(cwd, {})["archived"] = archived

        for path in (self.path, *old_paths):
            self._backup(path)
        data.clear()
        data.update(version=STATE_VERSION, branches=branches, projects=projects, splits=sorted(splits), links=links)
        if kept.get("seeded"):
            data["kept_seeded"] = kept["seeded"]
        return facts

    def _ready(self, data, live=(), candidates=(), paths=()):
        if "version" not in data:
            return self._migrate(data, live, candidates, paths)
        if data["version"] != STATE_VERSION:
            raise ValueError(f"unsupported sess state version {data['version']}")
        if not (all(isinstance(data.get(key), dict) for key in ("branches", "projects", "links"))
                and isinstance(data.get("splits"), list)):
            raise ValueError("invalid sess state structure")
        return None

    def _restore_account_forks(self, data, facts):
        """Older Continue launches split the stripped transcript as if it were a new task.
        Only a verified move to that exact copy can undo such a split. History can
        contain earlier moves and later same-id switches, so check the direct edge.
        """
        branches = data["branches"]
        copies = [sid for sid in data["splits"] if branches.get(sid, {}).get("forked_from")]
        if not copies:
            return
        try:
            launches = _read(self.dir / "launched.json")
        except (ValueError, OSError):
            return
        moves = {}
        for sid in copies:
            fact = facts.get(sid, {})
            source = fact.get("parent")
            if not source or not fact.get("continuation"):
                continue
            history = launches.get(sid, {}).get("account_history", [])
            move = next((m for m in reversed(history) if m.get("mode") != "asis"), None)
            if move and move.get("sid") == source:
                moves[sid] = move

        # Resolve all old branch keys before modifying any record. Apply edits
        # oldest first so a later rename (even back to the original title) wins.
        plan = []
        for sid, move in moves.items():
            origin, seen = sid, set()
            while origin in moves and origin not in seen:
                seen.add(origin)
                origin = branches[origin]["forked_from"]
            if origin not in seen:
                plan.append((len(seen), sid, origin))
        for _, sid, origin in sorted(plan):
            move = moves[sid]
            self._join_account_copy(data, move["sid"], sid, move.get("title"), origin)

    @staticmethod
    def _join_account_copy(data, source, target, title, origin=None):
        data["links"][target] = source
        if target not in data["splits"]:
            return
        data["splits"].remove(target)
        branches = data["branches"]
        copy = branches.pop(target, {})
        origin = origin or copy.get("forked_from")
        if not origin:
            return
        original = branches.setdefault(origin, {})
        # Keep the original preferences, except for explicit edits on the copy.
        if copy.get("name") and copy["name"] != title:
            original.update(name=copy["name"], name_by=copy.get("name_by"))
        if copy.get("kept"):
            original["kept"] = True
        for field in ("parent", "role"):
            if field in copy and copy[field] != origin:
                original[field] = copy[field]
        for key, rec in branches.items():
            for field in ("parent", "forked_from"):
                if rec.get(field) == target:
                    if key == origin:
                        rec.pop(field)
                    else:
                        rec[field] = origin

    def _view(self, data, live=(), candidates=(), paths=()):
        facts = self._ready(data, live, candidates, paths)
        tracked = set(data["branches"])
        tracked.update(b["current"] for b in data["branches"].values() if b.get("current"))
        tracked.update(data["links"])
        tracked.update(data["links"].values())
        if facts is None:
            facts = self._facts(tracked | set(candidates) | set(live), paths)
        if not self._checked_account_forks:
            self._restore_account_forks(data, facts)
            self._checked_account_forks = True
        ids, roots, splits, abandoned = branch_ids(facts, live, tracked, data["splits"], data["links"])
        if splits:
            data["splits"] = sorted(set(data["splits"]) | splits)
        # Resuming a member activates its parked branch. A running source of a newer
        # closed continuation has already been superseded and doesn't activate it.
        if live:
            parents = {sid: f.get("parent") or data["links"].get(sid) for sid, f in facts.items()}
            superseded = {parent for sid, parent in parents.items()
                          if sid not in abandoned and ids.get(parent) == ids.get(sid)}
            for sid in set(live) - superseded:
                rec = data["branches"].get(ids.get(sid, sid), {})
                if rec.get("state") == "parked":
                    rec.update(state="active", since=time.time())
        return StateView(data, facts, ids, roots, abandoned)

    def view(self, live=(), candidates=(), paths=()):
        with self._edit() as data:
            return self._view(data, live, candidates, paths)

    def _key(self, data, key, *, sid=None, live=(), paths=()):
        if sid:
            if sid.startswith("codex:"):
                self._ready(data)
                return sid
            return self._view(data, live, (sid,), paths).id_of(sid)
        if not isinstance(key, str) or not key:
            raise ValueError("branch key required")
        member = _member(key)
        if member != key:
            return self._view(data, live, (member,)).id_of(member)
        self._ready(data)
        return key

    def set_state(self, state, *, key=None, sid=None, live=(), path=None, **fields):
        if state not in ("active", "parked", "done"):
            raise ValueError("state must be active, parked or done")
        with self._edit() as data:
            bid = self._key(data, key, sid=sid, live=live, paths=(path,) if path else ())
            rec = data["branches"].setdefault(bid, {})
            if rec.get("state") != state or fields:
                rec.update(state=state, since=time.time(), **fields)
            if state == "done":
                rec["kept"] = False
            if sid and fields.get("current") and sid != fields["current"]:
                data["links"][fields["current"]] = sid
            return bid

    def set_kept(self, key, kept):
        with self._edit() as data:
            bid = self._key(data, key)
            data["branches"].setdefault(bid, {})["kept"] = bool(kept)

    def mark_fork(self, sid, source, name):
        """A copy made for another task: its own session, not the next part of the source."""
        with self._edit() as data:
            origin = self._view(data, (), (source, sid)).id_of(source)
            data["splits"] = sorted(set(data["splits"]) | {sid})
            data["links"].pop(sid, None)
            rec = data["branches"].setdefault(sid, {})
            rec.update(forked_from=origin, state="active", since=time.time())
            if name:
                rec.update(name=name, name_by="user")
            return sid

    def stage_account_copy(self, sid):
        """Keep a failed or uncertain launch separate until verification."""
        with self._edit() as data:
            self._ready(data)
            data["splits"] = sorted(set(data["splits"]) | {sid})

    def link_continuation(self, source, target, *, account_move=None):
        """Record the session started by a resume before its transcript exists."""
        if source == target:
            return
        with self._edit() as data:
            self._ready(data, candidates=(source, target))
            if account_move:
                self._join_account_copy(data, source, target, account_move.get("title"))
            else:
                data["links"].setdefault(target, source)

    def seed_kept(self, keys):
        with self._edit() as data:
            self._ready(data)
            if not data.get("kept_seeded"):
                for key in keys:
                    rec = data["branches"].setdefault(key, {})
                    if rec.get("state") != "done":
                        rec.setdefault("kept", True)
                data["kept_seeded"] = time.time()
            return data

    def set_role(self, key, role):
        if role not in (None, "worker", "session"):
            raise ValueError("role must be worker, session or null")
        with self._edit() as data:
            bid = self._key(data, key)
            rec = data["branches"].setdefault(bid, {})
            if role is None:
                rec.pop("role", None)
            else:
                rec["role"] = role

    def set_parent(self, key, parent):
        """The user's choice of lead for a session (shown nested under it as a worker); None removes it.
        Stored as branch ids, so it survives strips and forks of either side."""
        with self._edit() as data:
            bid = self._key(data, key)
            rec = data["branches"].setdefault(bid, {})
            if parent is None:
                rec.pop("parent", None)
            else:
                pid = self._key(data, parent)
                seen, cur = set(), pid
                while cur and cur not in seen:
                    if cur == bid:
                        raise ValueError("that would make the session a worker of its own worker")
                    seen.add(cur)
                    cur = data["branches"].get(cur, {}).get("parent")
                rec["parent"] = pid

    def set_project_archived(self, cwd, archived):
        self.set_project_flags(cwd, archived=bool(archived))

    def set_project_flags(self, cwd, *, archived=None, starred=None):
        with self._edit() as data:
            self._ready(data)
            project = data["projects"].setdefault(cwd, {})
            if archived is not None:
                project["archived"] = bool(archived)
            if starred is not None:
                project["starred"] = bool(starred)

    def rename(self, updates, by, *, project=False, expected=_ANY):
        with self._edit() as data:
            self._ready(data)
            bucket = data["projects" if project else "branches"]
            for ident, name in updates.items():
                key = ident if project else self._key(data, ident)
                rec = bucket.setdefault(key, {})
                if expected is not _ANY:
                    old = expected.get(ident, {})
                    if any(rec.get(k) != old.get(k) for k in ("name", "name_by")):
                        continue
                if name:
                    rec.update(name=name, name_by=by)
                else:
                    rec.pop("name", None)
                    rec.pop("name_by", None)
