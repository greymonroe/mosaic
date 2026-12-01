"""History: a document's checkpoints, kept by the app (not in the file), as git keeps a project's.

Both apps keep one store each, in their settings folder (`Store(root)`): a git repository (dulwich,
pure Python) holding every document's history, plus a small record per document. People never see
git words: what they see is a **checkpoint** (the document as it was then), the **History** list,
**Restore**, **Open as Copy**, **alternate versions**, **Compare** and **Combine**.

What's where, under the store's folder:

    store.git/            the repository (bare). A checkpoint is a commit; its tree is the document
                          unpacked: what its file holds, each figure its own file, so a figure kept
                          by a hundred checkpoints (or documents) is stored once
    documents/<id>.json   each document's record: its file's name and path, its alternate versions
                          and which one is current, checkpoint names, the document it was copied from
    lock                  held while the store is written (one app, several windows, one at a time)

Inside the repository, each document's refs are its own:

    refs/docs/<doc>/v/<version>       the newest checkpoint of each alternate version
    refs/docs/<doc>/trash/<version>-<t>  a deleted alternate version (kept 30 days, then pruned)

Each checkpoint has its own **checkpoint ID** (`20261201-101500-123`, the time it was made), which
never changes: thinning rewrites the line of commits behind it, so git's commit IDs do change, and
nothing outside this module ever sees them. prose's earlier versions keep their IDs when imported, so
what a document remembers of them (the version sent to Google Docs) still finds them.

The engine knows nothing about figures or manuscripts: an app hands it the files a checkpoint holds
({"document.json": bytes, "assets/<name>": a file's path or bytes}) and reads them back the same way.
It never writes a checkpoint unless the app asks; whether History is on, and every rule it follows,
is the person's (`settings`), off until they turn it on.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager

from . import kept as _kept
from .oslock import try_lock, unlock

HOUR, DAY = 3600, 86400
MAIN = "v1"                      # every document's first alternate version
MAIN_NAME = "Main"               # …and its name, until the person renames it
TRASH_DAYS = 30                  # days a deleted alternate version can still be brought back
SMALL = 1024 * 1024              # loose objects up to this size go into packs (figures stay loose)
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_CID_RE = re.compile(r"\d{8}-\d{6}-\d{3}(-\d+)?")
_VERSION_RE = re.compile(r"v\d{1,6}")


# The person's settings -------------------------------------------------------------------------

# Every knob, with what it is once History is on. History itself is off until they turn it on.
DEFAULTS: dict = {
    "enabled": False,            # keep a history of my documents
    "on_save": True,             # a checkpoint each time the document is saved
    "every_minutes": 10,         # a checkpoint every N minutes of unsaved editing (0: never)
    "keep_all_hours": 1,         # every checkpoint from the last N hours
    "hourly_days": 1,            # then one an hour, up to N days old
    "daily_days": 30,            # then one a day, up to N days old
    "weekly_days": 365,          # then one a week, up to N days old
    "after": "monthly",          # then one a month ("monthly"), or none ("delete")
    "warn_gb": 2.0,              # say so when all history together passes this (0: never)
    "thin_imported": False,      # thin the copies imported from before History like the rest
    "duplicates": "own",         # a Finder-duplicated document: "own" history from the original's,
                                 # "share" the original's, "empty" (its own, from nothing), "ask"
    "backup": False,             # back up to GitHub (each document its own private repository)
    "backup_when": "named",      # "named" checkpoints, "daily", or "manual" (only when asked)
}
_CHOICES = {"every_minutes": (0, 5, 10, 30), "after": ("monthly", "delete"),
            "duplicates": ("own", "share", "empty", "ask"), "backup_when": ("named", "daily", "manual")}


def settings(given: dict | None) -> dict:
    """The person's history settings, whole: what they set, where it's sensible, else the default."""
    out = dict(DEFAULTS)
    for k, v in (given or {}).items():
        if k not in DEFAULTS:
            continue
        d = DEFAULTS[k]
        if isinstance(d, bool):
            if isinstance(v, bool):
                out[k] = v
        elif k in _CHOICES:
            if v in _CHOICES[k] or (k == "every_minutes" and isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 24 * 60):
                out[k] = v
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = type(d)(v)
    return out


def thin(items: list[dict], now: float, rules: dict | None = None, time_key: str = "t",
         keep_key: str = "keep") -> list[dict]:
    """Which checkpoints to keep (newest first), by the person's rules (`settings`): every one from
    the last keep_all_hours, then the newest of each hour up to hourly_days old, of each day up to
    daily_days, of each week up to weekly_days, then of each month (or none: after "delete"). One
    with a true `keep_key` (named, or another version started from it) is kept whatever its age."""
    r = settings(rules)
    all_for, hourly, daily, weekly = r["keep_all_hours"] * HOUR, r["hourly_days"] * DAY, r["daily_days"] * DAY, r["weekly_days"] * DAY
    out, taken = [], set()
    for e in sorted(items, key=lambda e: e[time_key], reverse=True):
        age = now - e[time_key]
        if age < all_for or e.get(keep_key):
            out.append(e)
            continue
        when = _dt.datetime.fromtimestamp(e[time_key])
        if age < hourly:
            bucket = ("hour", when.strftime("%Y%m%d%H"))
        elif age < daily:
            bucket = ("day", when.strftime("%Y%m%d"))
        elif age < weekly:
            year, week, _ = when.isocalendar()
            bucket = ("week", f"{year}-{week}")
        elif r["after"] == "monthly":
            bucket = ("month", when.strftime("%Y%m"))
        else:
            continue
        if bucket not in taken:
            taken.add(bucket)
            out.append(e)
    return out


def editing_due(last: float | None, now: float, rules: dict | None) -> bool:
    """Whether unsaved editing has gone on long enough since the last checkpoint for another."""
    r = settings(rules)
    if not r["enabled"] or not r["every_minutes"]:
        return False
    return last is None or now - last >= r["every_minutes"] * 60


def json_bytes(data, indent: int | None = 1) -> bytes:
    """JSON as a checkpoint keeps it: the same content always the same bytes (keys in the order
    given, as the app's own file has them; no ASCII escapes; a newline at the end)."""
    return (json.dumps(data, ensure_ascii=False, indent=indent) + "\n").encode("utf-8")


def new_document_id() -> str:
    return uuid.uuid4().hex


class HistoryError(Exception):
    """Something a person can be told: a checkpoint or version that isn't there, a name taken."""


# The store ---------------------------------------------------------------------------------------

class Store:
    """One app's history of all its documents (see the module's notes). Safe to use from several
    threads; another process using the same folder waits its turn (the `lock` file)."""

    def __init__(self, root: str, app: str = "app", author: str | None = None, lock_wait: float = 60):
        self.root = os.path.abspath(root)
        self.app = app
        self.author = author or app
        self.lock_wait = lock_wait
        self._guard = threading.RLock()
        self._depth = 0
        self._fd: int | None = None
        self._repo = None
        self._blobs: dict[tuple, bytes] = {}        # (path, size, mtime_ns, inode) -> blob id
        self._index: dict[str, tuple] = {}          # doc -> (refs it was made from, {cid: commit id})
        self._busy = 0                              # checkpoints being added out of line (add_older)

    # Opening, locking ------------------------------------------------------------------------

    @property
    def repo(self):
        if self._repo is None:
            with self._guard:
                if self._repo is None:
                    from dulwich.repo import Repo
                    path = os.path.join(self.root, "store.git")
                    if os.path.isdir(os.path.join(path, "objects")):
                        self._repo = Repo(path)
                    else:
                        os.makedirs(self.root, exist_ok=True)
                        self._repo = Repo.init_bare(path, mkdir=True)
        return self._repo

    @contextmanager
    def _locked(self):
        """This thread alone, and this process alone, while the store changes."""
        with self._guard:
            if self._depth == 0:
                os.makedirs(self.root, exist_ok=True)
                fd = os.open(os.path.join(self.root, "lock"), os.O_RDWR | os.O_CREAT, 0o600)
                deadline = time.monotonic() + self.lock_wait
                while not try_lock(fd):
                    if time.monotonic() > deadline:
                        os.close(fd)
                        raise HistoryError("The history is busy in another window or app; try again in a moment.")
                    time.sleep(0.05)
                self._fd = fd
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0 and self._fd is not None:
                    unlock(self._fd)
                    os.close(self._fd)
                    self._fd = None

    def close(self) -> None:
        if self._repo is not None:
            self._repo.close()
            self._repo = None

    # Document records ------------------------------------------------------------------------

    def _record_path(self, doc: str) -> str:
        if not _ID_RE.fullmatch(doc or ""):
            raise ValueError(f"not a document id: {doc!r}")
        return os.path.join(self.root, "documents", doc + ".json")

    def record(self, doc: str) -> dict | None:
        """A document's record, or None if the store has never seen it. One that's there but can't
        be read just now (on Windows, while it's being replaced) is tried again, never taken for
        none: that would start the document's record afresh, without its names and versions."""
        path = self._record_path(doc)
        deadline = time.monotonic() + 5
        while True:
            try:
                with open(path, encoding="utf-8") as fh:
                    got = json.load(fh)
                return got if isinstance(got, dict) else None
            except FileNotFoundError:
                return None
            except (PermissionError, ValueError) as exc:
                if time.monotonic() > deadline:
                    raise HistoryError("The history of this document can't be read just now; try again.") from exc
                time.sleep(0.02)

    def _save_record(self, rec: dict) -> None:
        os.makedirs(os.path.join(self.root, "documents"), exist_ok=True)
        _kept.write_json(self._record_path(rec["id"]), rec, indent=1)

    def _new_record(self, doc: str, name: str | None, path: str | None, now: float) -> dict:
        return {"id": doc, "app": self.app, "created": now, "name": name, "path": path,
                "parent": None, "current": MAIN,
                "versions": {MAIN: {"name": MAIN_NAME, "created": now, "from": None}},
                "labels": {}, "trash": [], "next_version": 2}

    def _need(self, doc: str) -> dict:
        rec = self.record(doc)
        if rec is None:
            raise HistoryError("This document has no history yet.")
        return rec

    def documents(self) -> list[dict]:
        """Every document the store keeps, newest record first: {"id", "name", "path"}."""
        folder = os.path.join(self.root, "documents")
        out = []
        for n in os.listdir(folder) if os.path.isdir(folder) else []:
            if n.endswith(".json") and _ID_RE.fullmatch(n[:-5]):
                rec = self.record(n[:-5])
                if isinstance(rec, dict) and rec.get("id"):
                    out.append(rec)
        out.sort(key=lambda r: r.get("created") or 0, reverse=True)
        return [{"id": r["id"], "name": r.get("name"), "path": r.get("path")} for r in out]

    def find_by_path(self, path: str) -> str | None:
        """The document last saved at this path (for a file that doesn't carry its id yet)."""
        want = _kept.same_path(path)
        for d in self.documents():
            if d.get("path") and _kept.same_path(d["path"]) == want:
                return d["id"]
        return None

    def claim(self, doc: str, path: str, id_at=None) -> str:
        """A document about to be saved at `path`: whether the store knows it ("new"), it's where
        it was ("same"), it was renamed or moved ("moved": its record follows), or it's a copy of
        the file at its old path, which is still there with the same id ("duplicate": the app then
        asks for a new id, settings' "duplicates"). `id_at(path)` reads the id of the file at a path."""
        rec = self.record(doc)
        if rec is None:
            return "new"
        old = rec.get("path")
        if not old or _kept.same_path(old) == _kept.same_path(path):
            return "same"
        if id_at is not None and os.path.exists(old):
            try:
                if id_at(old) == doc:
                    return "duplicate"
            except Exception:   # noqa: BLE001 (unreadable: not the same document's file)
                pass
        with self._locked():
            rec = self._need(doc)
            rec["path"] = os.path.abspath(path)
            rec["name"] = os.path.basename(path)
            self._save_record(rec)
        return "moved"

    # Writing objects ---------------------------------------------------------------------------

    def _blob(self, content, write: bool = True) -> bytes:
        """A file's content stored (once), its blob id. `content`: bytes, or a file's path.
        write False: only its id worked out."""
        from dulwich.objects import Blob
        store = self.repo.object_store
        if isinstance(content, (bytes, bytearray)):
            blob = Blob.from_string(bytes(content))
            if write and blob.id not in store:
                store.add_object(blob)
            return blob.id
        st = os.stat(content)
        key = (os.path.realpath(content), st.st_size, st.st_mtime_ns, st.st_ino)
        known = self._blobs.get(key)
        if known and known in store:
            return known
        with open(content, "rb") as fh:
            blob = Blob.from_string(fh.read())
        if not write:
            return blob.id
        if blob.id not in store:
            store.add_object(blob)
        self._blobs[key] = blob.id
        return blob.id

    def _tree(self, files: dict, write: bool = True) -> bytes:
        """The files ({"a/b.json": bytes or path}) as a tree, stored (write False: only its id
        worked out); its id."""
        from dulwich.objects import Tree
        nested: dict = {}
        for name, content in files.items():
            parts = [p for p in str(name).replace("\\", "/").split("/") if p]
            if not parts or any(p in (".", "..") for p in parts):
                raise ValueError(f"not a file name for a checkpoint: {name!r}")
            node = nested
            for p in parts[:-1]:
                node = node.setdefault(p, {})
                if not isinstance(node, dict):
                    raise ValueError(f"both a file and a folder: {name!r}")
            node[parts[-1]] = content

        def build(node: dict) -> bytes:
            tree = Tree()
            for k, v in node.items():
                if isinstance(v, dict):
                    tree.add(k.encode("utf-8"), 0o040000, build(v))
                else:
                    tree.add(k.encode("utf-8"), 0o100644, self._blob(v, write))
            if write:
                self.repo.object_store.add_object(tree)
            return tree.id

        return build(nested)

    def _commit(self, tree: bytes, parents: list[bytes], meta: dict, title: str) -> bytes:
        from dulwich.objects import Commit
        c = Commit()
        c.tree = tree
        c.parents = list(parents)
        who = f"{self.author} <{self.app}@history>".encode("utf-8")
        c.author = c.committer = who
        t = float(meta["t"])
        c.author_time = c.commit_time = int(t)
        tz = int(time.localtime(t).tm_gmtoff or 0)
        c.author_timezone = c.commit_timezone = tz
        c.encoding = b"UTF-8"
        c.message = (title.strip() + "\n\nHistory: " + json.dumps(meta, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        self.repo.object_store.add_object(c)
        return c.id

    @staticmethod
    def _meta(commit) -> dict:
        """A commit's checkpoint details: {"id", "t", "kind", "note", "words", "name", "version", ...}."""
        text = commit.message.decode("utf-8", "replace")
        for line in reversed(text.splitlines()):
            if line.startswith("History: "):
                try:
                    got = json.loads(line[len("History: "):])
                    if isinstance(got, dict) and got.get("id"):
                        return got
                except ValueError:
                    pass
        # (a commit made elsewhere: what git says of it)
        return {"id": commit.id.decode()[:12], "t": float(commit.commit_time), "kind": "other",
                "note": text.splitlines()[0] if text else ""}

    # Refs and the index --------------------------------------------------------------------------

    @staticmethod
    def _vref(doc: str, version: str) -> bytes:
        return f"refs/docs/{doc}/v/{version}".encode()

    def _refs(self, doc: str) -> dict[bytes, bytes]:
        """The document's refs (versions and trash): {name: commit id}."""
        prefix = f"refs/docs/{doc}/".encode()
        return {k: v for k, v in self.repo.refs.as_dict().items() if k.startswith(prefix)} if self.record(doc) else {}

    def _head(self, doc: str, version: str) -> bytes | None:
        try:
            return self.repo.refs[self._vref(doc, version)]
        except KeyError:
            return None

    def _chain(self, head: bytes | None) -> list:
        """The commits along first parents from head back to the start, newest first."""
        out, sha = [], head
        while sha:
            c = self.repo.object_store[sha]
            out.append(c)
            sha = c.parents[0] if c.parents else None
        return out

    def _all_commits(self, heads) -> dict[bytes, object]:
        """Every commit reachable from these, by id."""
        seen: dict[bytes, object] = {}
        todo = [h for h in heads if h]
        while todo:
            sha = todo.pop()
            if sha in seen:
                continue
            c = self.repo.object_store[sha]
            seen[sha] = c
            todo.extend(c.parents)
        return seen

    def _cids(self, doc: str) -> dict[str, bytes]:
        """Checkpoint id -> a commit holding it, over all the document's versions (the current
        version's own commit first, then other versions', then deleted versions')."""
        refs = self._refs(doc)
        key = tuple(sorted(refs.items()))
        got = self._index.get(doc)
        if got and got[0] == key:
            return got[1]
        rec = self.record(doc) or {}
        cur = refs.get(self._vref(doc, rec.get("current") or MAIN))
        order = [cur] + [v for k, v in sorted(refs.items()) if b"/v/" in k and v != cur] + [v for k, v in sorted(refs.items()) if b"/trash/" in k]
        out: dict[str, bytes] = {}
        for head in order:
            for sha, c in self._all_commits([head]).items():
                out.setdefault(self._meta(c)["id"], sha)
        self._index[doc] = (key, out)
        return out

    def _commit_of(self, doc: str, cid: str):
        sha = self._cids(doc).get(cid)
        if not sha:
            raise HistoryError("That checkpoint isn't in the history any more.")
        return self.repo.object_store[sha]

    def _new_cid(self, doc: str, t: float) -> str:
        base = _dt.datetime.fromtimestamp(t).strftime("%Y%m%d-%H%M%S-") + f"{int(round(t * 1000)) % 1000:03d}"
        taken, cid, n = self._cids(doc), base, 1
        while cid in taken:
            n += 1
            cid = f"{base}-{n}"
        return cid

    # Checkpoints --------------------------------------------------------------------------------

    def checkpoint(self, doc: str, files: dict, *, kind: str = "save", note: str | None = None,
                   named: bool = False, t: float | None = None, name: str | None = None,
                   path: str | None = None, words: int | None = None, version: str | None = None,
                   cid: str | None = None, extra_parents: list[str] | None = None,
                   info: dict | None = None, skip_same: bool = True) -> dict:
        """Keep the document as it is (`files`) as a checkpoint on its current alternate version
        (or `version`). kind: "save", "editing" (unsaved work, every few minutes), "named",
        "restore", "combine", "import". named: kept until deleted, under `note`. A first checkpoint
        makes the document's record. Unless skip_same is False, a checkpoint identical to the
        newest one isn't made again (that one is returned, named now if this one was to be and it had
        no name; one with another name already stays as it is, and this one is made beside it).
        Returns its entry (see `entries`)."""
        t = time.time() if t is None else float(t)
        if cid is not None and not _CID_RE.fullmatch(cid):
            raise ValueError(f"not a checkpoint id: {cid!r}")
        with self._locked():
            rec = self.record(doc)
            if rec is None:
                rec = self._new_record(doc, name or (os.path.basename(path) if path else None),
                                       os.path.abspath(path) if path else None, t)
                self._save_record(rec)
            version = version or rec.get("current") or MAIN
            if version not in rec["versions"]:
                raise HistoryError("That alternate version isn't there any more.")
            head = self._head(doc, version)
            tree = self._tree(files)
            if skip_same and head and not extra_parents:
                last = self.repo.object_store[head]
                m = self._meta(last)
                has = rec["labels"].get(m["id"])
                if last.tree == tree and not (named and note and has and has != note):
                    if named and note and not has:
                        rec["labels"][m["id"]] = note   # (the newest, unnamed, takes the name)
                        self._save_record(rec)
                    return self._entry(m, rec, version)
            cid = cid or self._new_cid(doc, t)
            if cid in self._cids(doc):
                raise HistoryError(f"There is already a checkpoint {cid}.")
            parents = [head] if head else []
            for other in extra_parents or []:
                parents.append(self._commit_of(doc, other).id)
            meta = {"id": cid, "t": t, "kind": kind, "version": version}
            if words is not None:
                meta["words"] = words
            if name or path:
                meta["name"] = name or os.path.basename(path)
            if note:
                meta["note"] = note
            if extra_parents:
                meta["combined"] = list(extra_parents)
            meta.update(info or {})
            title = note or {"save": "Saved", "editing": "While editing", "restore": "Restored",
                             "combine": "Combined", "import": "Saved"}.get(kind, kind.capitalize())
            sha = self._commit(tree, parents, meta, title)
            ref = self._vref(doc, version)
            if head is None:
                if not self.repo.refs.add_if_new(ref, sha):
                    raise HistoryError("The history changed meanwhile; try again.")
            elif not self.repo.refs.set_if_equals(ref, head, sha):
                raise HistoryError("The history changed meanwhile; try again.")
            if named and note:
                rec["labels"][cid] = note
            if not (info or {}).get("imported"):
                rec.pop("adopt_path", None)   # (the app's own checkpoint: the file carries the id now)
            if path:
                rec["path"], rec["name"] = os.path.abspath(path), name or os.path.basename(path)
            self._save_record(rec)
            return self._entry(meta, rec, version)

    def add_older(self, doc: str, items, version: str | None = None, skip_same: bool = False) -> list[str]:
        """Checkpoints from before (an import), put into the version's line by their times: under
        checkpoints made since, between others where their times fall. `items`: dicts {"files",
        "t", and as `checkpoint` takes them: "cid", "kind", "note", "named", "name", "path",
        "words", "info"}, oldest first, read one at a time. They're stored without holding the
        store (saves go on meanwhile) and joined into the line at the end. skip_same: one identical
        to the one before it is left out. The checkpoint ids added."""
        from dulwich.objects import Commit
        made: list[tuple[float, bytes, dict]] = []
        taken: set[str] = set()
        with self._guard:
            self._busy += 1
        try:
            have = set(self._cids(doc)) if self.record(doc) else set()
            last_tree = None
            for it in items:
                t = float(it["t"])
                cid = it.get("cid")
                if cid is not None and not _CID_RE.fullmatch(cid):
                    raise ValueError(f"not a checkpoint id: {cid!r}")
                if cid in have or cid in taken:
                    continue
                tree = self._tree(it["files"])
                if skip_same and tree == last_tree:
                    continue
                last_tree = tree
                if cid is None:
                    base = _dt.datetime.fromtimestamp(t).strftime("%Y%m%d-%H%M%S-") + f"{int(round(t * 1000)) % 1000:03d}"
                    cid, n = base, 1
                    while cid in have or cid in taken:
                        n += 1
                        cid = f"{base}-{n}"
                taken.add(cid)
                meta = {"id": cid, "t": t, "kind": it.get("kind") or "save"}
                if it.get("words") is not None:
                    meta["words"] = it["words"]
                if it.get("name") or it.get("path"):
                    meta["name"] = it.get("name") or os.path.basename(it["path"])
                if it.get("note"):
                    meta["note"] = it["note"]
                meta.update(it.get("info") or {})
                title = it.get("note") or {"save": "Saved", "editing": "While editing"}.get(meta["kind"], "Saved")
                made.append((t, self._commit(tree, [], meta, title), it))
            if not made:
                return []
            with self._locked():
                rec = self.record(doc)
                if rec is None:
                    last = made[-1][2]
                    rec = self._new_record(doc, last.get("name") or (os.path.basename(last["path"]) if last.get("path") else None),
                                           os.path.abspath(last["path"]) if last.get("path") else None, made[-1][0])
                    self._save_record(rec)
                version = version or rec.get("current") or MAIN
                head = self._head(doc, version)
                line = list(reversed(self._chain(head)))   # (oldest first)
                for c in line:   # (one made meanwhile with the same id: it stays, the older one doesn't)
                    taken.discard(self._meta(c)["id"])
                new = [(t, sha) for t, sha, it in made if self._meta(self.repo.object_store[sha])["id"] in taken]
                merged, i = [], 0
                for c in line:
                    ct = self._meta(c)["t"]
                    while i < len(new) and new[i][0] <= ct:
                        merged.append((self.repo.object_store[new[i][1]], False))
                        i += 1
                    merged.append((c, True))
                merged += [(self.repo.object_store[sha], False) for _, sha in new[i:]]
                prev = None
                for c, existing in merged:
                    parents = ([prev] if prev else []) + (list(c.parents[1:]) if existing else [])
                    if list(c.parents) == parents:
                        prev = c.id
                        continue
                    n = Commit()
                    n.tree, n.author, n.committer = c.tree, c.author, c.committer
                    n.author_time, n.commit_time = c.author_time, c.commit_time
                    n.author_timezone, n.commit_timezone = c.author_timezone, c.commit_timezone
                    n.encoding, n.message, n.parents = c.encoding, c.message, parents
                    self.repo.object_store.add_object(n)
                    prev = n.id
                ref = self._vref(doc, version)
                ok = self.repo.refs.add_if_new(ref, prev) if head is None else self.repo.refs.set_if_equals(ref, head, prev)
                if not ok:
                    raise HistoryError("The history changed meanwhile; try again.")
                added = [self._meta(self.repo.object_store[sha])["id"] for _, sha in new]
                for t, sha, it in made:
                    cid = self._meta(self.repo.object_store[sha])["id"]
                    if cid in taken and it.get("named") and it.get("note"):
                        rec["labels"][cid] = it["note"]
                if not rec.get("path") and made[-1][2].get("path"):
                    rec["path"] = os.path.abspath(made[-1][2]["path"])
                    rec["name"] = made[-1][2].get("name") or os.path.basename(rec["path"])
                self._save_record(rec)
                return added
        finally:
            with self._guard:
                self._busy -= 1

    def _entry(self, meta: dict, rec: dict, version: str | None = None) -> dict:
        label = rec.get("labels", {}).get(meta["id"])
        return {"id": meta["id"], "t": meta["t"], "kind": meta.get("kind", "save"),
                "note": label if label is not None else meta.get("note"), "named": label is not None,
                "words": meta.get("words"), "name": meta.get("name"),
                "version": meta.get("version") or version, "restored_from": meta.get("restored_from"),
                "combined": meta.get("combined")}

    def entries(self, doc: str, version: str | None = None) -> list[dict]:
        """A version's checkpoints (the current one's by default), newest first, back through the
        checkpoints it started from: {"id", "t", "kind", "note", "named", "words", "name",
        "version", "restored_from", "combined"}."""
        rec = self.record(doc)
        if rec is None:
            return []
        version = version or rec.get("current") or MAIN
        return [self._entry(self._meta(c), rec, version) for c in self._chain(self._head(doc, version))]

    def latest(self, doc: str, version: str | None = None) -> dict | None:
        got = self.entries(doc, version)
        return got[0] if got else None

    def files(self, doc: str, cid: str) -> dict[str, bytes]:
        """A checkpoint's files: {"assets/x.png": blob id}; read one with `read`."""
        c = self._commit_of(doc, cid)
        out: dict[str, bytes] = {}

        def walk(tree_id: bytes, prefix: str) -> None:
            for e in self.repo.object_store[tree_id].items():
                name = prefix + e.path.decode("utf-8")
                if e.mode & 0o040000:
                    walk(e.sha, name + "/")
                else:
                    out[name] = e.sha
        walk(c.tree, "")
        return out

    def read(self, doc: str, cid: str, name: str) -> bytes:
        """One file of a checkpoint."""
        got = self.files(doc, cid).get(name)
        if got is None:
            raise HistoryError(f"That checkpoint has no {name}.")
        return self.repo.object_store[got].data

    def extract(self, doc: str, cid: str, folder: str, only=None) -> list[str]:
        """A checkpoint's files written into a folder (those named in `only`, else all; ones
        already there with the same content are left). The names written."""
        done = []
        for name, blob in self.files(doc, cid).items():
            if only is not None and name not in only:
                continue
            dest = os.path.join(folder, *name.split("/"))
            data = self.repo.object_store[blob].data
            if os.path.isfile(dest) and os.path.getsize(dest) == len(data):
                with open(dest, "rb") as fh:
                    if fh.read() == data:
                        done.append(name)
                        continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            tmp = f"{dest}.{os.getpid()}.tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, dest)
            done.append(name)
        return done

    def same_content(self, doc: str, files: dict) -> str | None:
        """The newest checkpoint holding exactly these files (any version), or None."""
        tree = self._tree(files, write=False)
        best = None
        for cid, sha in self._cids(doc).items():
            c = self.repo.object_store[sha]
            if c.tree == tree and (best is None or c.commit_time > best[1]):
                best = (cid, c.commit_time)
        return best[0] if best else None

    def name(self, doc: str, cid: str, note: str | None) -> None:
        """Give a checkpoint a name (kept until deleted), or take it away (None or empty)."""
        with self._locked():
            rec = self._need(doc)
            self._commit_of(doc, cid)
            if note and note.strip():
                rec["labels"][cid] = note.strip()
            else:
                rec["labels"].pop(cid, None)
            self._save_record(rec)

    def restore(self, doc: str, cid: str, version: str | None = None, t: float | None = None) -> dict:
        """Bring a checkpoint back as the newest one ("Restored from …"): nothing after it is lost,
        so a restore can itself be undone by restoring the checkpoint before it."""
        with self._locked():
            old = self._commit_of(doc, cid)
            m = self._meta(old)
            rec = self._need(doc)
            dt = _dt.datetime.fromtimestamp(m["t"])
            when = f"{dt.day} {dt.strftime('%b %Y, %H:%M')}"
            label = rec["labels"].get(cid) or m.get("note")
            note = f"Restored from {when}" + (f" (“{label}”)" if label else "")
            files = self.files(doc, cid)
            content = {n: self.repo.object_store[b].data for n, b in files.items()}
            return self.checkpoint(doc, content, kind="restore", note=note, t=t, version=version,
                                   words=m.get("words"), name=m.get("name"), skip_same=False,
                                   info={"restored_from": cid})

    # Thinning, deleting -------------------------------------------------------------------------

    def _keepers(self, doc: str, rec: dict, rules: dict | None = None) -> set[str]:
        """Checkpoints never thinned: named ones, ones a version or copy started from, ones combined
        into another, combines themselves, and (unless the person's thin_imported) the copies
        imported from before History."""
        imported = not settings(rules)["thin_imported"]
        keep = set(rec.get("labels", {}))
        for v in rec.get("versions", {}).values():
            if v.get("from"):
                keep.add(v["from"])
        keep.update(rec.get("started_from_here", []))
        for sha, c in self._all_commits(self._refs(doc).values()).items():
            m = self._meta(c)
            if m.get("combined"):
                keep.add(m["id"])
                keep.update(m["combined"])
            if imported and m.get("imported"):
                keep.add(m["id"])
        return keep

    def _rewrite(self, doc: str, version: str, drop: set[str]) -> int:
        """The version's line of checkpoints without those in `drop` (never its newest)."""
        head = self._head(doc, version)
        chain = self._chain(head)
        if not chain:
            return 0
        drop = drop - {self._meta(chain[0])["id"]}
        ids = [self._meta(c)["id"] for c in chain]
        if not drop & set(ids):
            return 0
        oldest_first = list(reversed(chain))
        first = next(i for i, c in enumerate(oldest_first) if self._meta(c)["id"] in drop)
        base = oldest_first[first - 1].id if first > 0 else None
        gone = 0
        from dulwich.objects import Commit
        for c in oldest_first[first:]:
            if self._meta(c)["id"] in drop:
                gone += 1
                continue
            n = Commit()
            n.tree, n.author, n.committer = c.tree, c.author, c.committer
            n.author_time, n.commit_time = c.author_time, c.commit_time
            n.author_timezone, n.commit_timezone = c.author_timezone, c.commit_timezone
            n.encoding, n.message = c.encoding, c.message
            n.parents = ([base] if base else []) + list(c.parents[1:])
            self.repo.object_store.add_object(n)
            base = n.id
        if not self.repo.refs.set_if_equals(self._vref(doc, version), head, base):
            raise HistoryError("The history changed meanwhile; try again.")
        return gone

    def thin_out(self, doc: str, rules: dict | None = None, now: float | None = None) -> int:
        """Thin every version's checkpoints by the person's rules (`thin`). How many went."""
        now = time.time() if now is None else now
        with self._locked():
            rec = self.record(doc)
            if rec is None:
                return 0
            keep = self._keepers(doc, rec, rules)
            gone = 0
            for version in list(rec["versions"]):
                items = [{"id": m["id"], "t": m["t"], "keep": m["id"] in keep}
                         for m in (self._meta(c) for c in self._chain(self._head(doc, version)))]
                kept_ids = {e["id"] for e in thin(items, now, rules)}
                gone += self._rewrite(doc, version, {e["id"] for e in items} - kept_ids)
            return gone

    def delete(self, doc: str, cids: list[str], version: str | None = None) -> int:
        """Checkpoints removed from a version (named or not; the app asks first). Never its newest:
        that's the document as it is. How many went."""
        with self._locked():
            rec = self._need(doc)
            gone = self._rewrite(doc, version or rec.get("current") or MAIN, set(cids))
            for cid in cids:
                if cid not in self._cids(doc):
                    rec["labels"].pop(cid, None)
            self._save_record(rec)
            return gone

    # Alternate versions -------------------------------------------------------------------------

    def versions(self, doc: str) -> list[dict]:
        """The document's alternate versions: {"id", "name", "current", "created", "from", "latest"}
        (latest: its newest checkpoint's entry), the current one first."""
        rec = self.record(doc)
        if rec is None:
            return []
        out = []
        for vid, v in rec["versions"].items():
            head = self._head(doc, vid)
            latest = self._entry(self._meta(self.repo.object_store[head]), rec, vid) if head else None
            out.append({"id": vid, "name": v["name"], "current": vid == rec["current"], "created": v.get("created"),
                        "from": v.get("from"), "latest": latest})
        out.sort(key=lambda v: (not v["current"], v.get("created") or 0))
        return out

    def _version_id(self, rec: dict, version: str) -> str:
        if version in rec["versions"]:
            return version
        for vid, v in rec["versions"].items():   # (by name too)
            if v["name"] == version:
                return vid
        raise HistoryError("That alternate version isn't there any more.")

    def new_version(self, doc: str, name: str, from_cid: str | None = None, switch: bool = True,
                    now: float | None = None) -> str:
        """An alternate version, starting from a checkpoint (the current version's newest by
        default). Its id; the current version too unless switch is False."""
        name = (name or "").strip()
        if not name:
            raise HistoryError("An alternate version needs a name.")
        with self._locked():
            rec = self._need(doc)
            if any(v["name"].casefold() == name.casefold() for v in rec["versions"].values()):
                raise HistoryError(f"There is already a version called “{name}”.")
            if from_cid is None:
                head = self._head(doc, rec["current"])
                if not head:
                    raise HistoryError("Save the document once before starting an alternate version.")
                start = head
                from_cid = self._meta(self.repo.object_store[head])["id"]
            else:
                start = self._commit_of(doc, from_cid).id
            vid = f"v{rec.get('next_version', 2)}"
            while vid in rec["versions"]:
                vid = f"v{int(vid[1:]) + 1}"
            if not self.repo.refs.add_if_new(self._vref(doc, vid), start):
                raise HistoryError("The history changed meanwhile; try again.")
            rec["next_version"] = int(vid[1:]) + 1
            rec["versions"][vid] = {"name": name, "created": time.time() if now is None else now, "from": from_cid}
            if switch:
                rec["current"] = vid
            self._save_record(rec)
            return vid

    def switch_version(self, doc: str, version: str) -> dict | None:
        """Make another alternate version the current one; its newest checkpoint's entry (the app
        then opens that)."""
        with self._locked():
            rec = self._need(doc)
            vid = self._version_id(rec, version)
            rec["current"] = vid
            self._save_record(rec)
            head = self._head(doc, vid)
            return self._entry(self._meta(self.repo.object_store[head]), rec, vid) if head else None

    def rename_version(self, doc: str, version: str, name: str) -> None:
        name = (name or "").strip()
        if not name:
            raise HistoryError("An alternate version needs a name.")
        with self._locked():
            rec = self._need(doc)
            vid = self._version_id(rec, version)
            if any(v["name"].casefold() == name.casefold() for k, v in rec["versions"].items() if k != vid):
                raise HistoryError(f"There is already a version called “{name}”.")
            rec["versions"][vid]["name"] = name
            self._save_record(rec)

    def delete_version(self, doc: str, version: str, now: float | None = None) -> None:
        """An alternate version removed (the app asks first). Not the current one, nor the last.
        It can be brought back for TRASH_DAYS days (`deleted_versions`, `undelete_version`)."""
        now = time.time() if now is None else now
        with self._locked():
            rec = self._need(doc)
            vid = self._version_id(rec, version)
            if vid == rec["current"]:
                raise HistoryError("Switch to another version before deleting this one.")
            if len(rec["versions"]) < 2:
                raise HistoryError("A document keeps at least one version.")
            ref, head = self._vref(doc, vid), self._head(doc, vid)
            if head:
                trash = f"refs/docs/{doc}/trash/{vid}-{int(now)}".encode()
                self.repo.refs.add_if_new(trash, head)
                self.repo.refs.remove_if_equals(ref, head)
            rec["trash"].append({"version": vid, "deleted": now, "ref": f"{vid}-{int(now)}", **rec["versions"].pop(vid)})
            self._save_record(rec)

    def deleted_versions(self, doc: str) -> list[dict]:
        rec = self.record(doc)
        return [{k: e.get(k) for k in ("ref", "name", "deleted")} for e in (rec or {}).get("trash", [])]

    def undelete_version(self, doc: str, ref: str) -> str:
        """A deleted alternate version brought back (under its old name, or a free one). Its id."""
        with self._locked():
            rec = self._need(doc)
            got = next((e for e in rec["trash"] if e["ref"] == ref), None)
            if got is None:
                raise HistoryError("That version is gone for good.")
            tref = f"refs/docs/{doc}/trash/{ref}".encode()
            head = self.repo.refs[tref]
            vid = f"v{rec.get('next_version', 2)}"
            rec["next_version"] = int(vid[1:]) + 1
            name, n = got["name"], 1
            while any(v["name"] == name for v in rec["versions"].values()):
                n += 1
                name = f"{got['name']} ({n})"
            self.repo.refs.add_if_new(self._vref(doc, vid), head)
            self.repo.refs.remove_if_equals(tref, head)
            rec["versions"][vid] = {"name": name, "created": got.get("created"), "from": got.get("from")}
            rec["trash"] = [e for e in rec["trash"] if e["ref"] != ref]
            self._save_record(rec)
            return vid

    # Copies: Save As, a Finder duplicate, Open as Copy ----------------------------------------

    def fork(self, parent: str, new_doc: str | None = None, at: str | None = None, *, path: str | None = None,
             name: str | None = None, carry: bool = True, now: float | None = None) -> str:
        """A new document from another's checkpoint (its current version's newest by default),
        whose history starts with the original's past up to there, names and all (carry False:
        nothing; its first checkpoint starts it). Its id."""
        new_doc = new_doc or new_document_id()
        now = time.time() if now is None else now
        with self._locked():
            prec = self._need(parent)
            if self.record(new_doc) is not None:
                raise HistoryError("That document already has a history.")
            if at is None:
                head = self._head(parent, prec["current"])
                at = self._meta(self.repo.object_store[head])["id"] if head else None
            start = self._commit_of(parent, at).id if at else None
            rec = self._new_record(new_doc, name or (os.path.basename(path) if path else None),
                                   os.path.abspath(path) if path else None, now)
            rec["parent"] = {"doc": parent, "checkpoint": at}
            if carry and start:
                self.repo.refs.add_if_new(self._vref(new_doc, MAIN), start)
                carried = {self._meta(c)["id"] for c in self._all_commits([start]).values()}
                rec["labels"] = {cid: note for cid, note in prec.get("labels", {}).items() if cid in carried}
                prec.setdefault("started_from_here", [])
                if at not in prec["started_from_here"]:
                    prec["started_from_here"].append(at)
                self._save_record(prec)
            self._save_record(rec)
            return new_doc

    def place(self, doc: str | None, path: str, id_at=None, rules: dict | None = None, choice: str | None = None,
              files: dict | None = None) -> dict:
        """A document about to be saved at `path` (its id `doc`, or None: it has none yet): which
        history its checkpoints go to, by the person's rule for Finder duplicates (settings'
        "duplicates", or `choice` once they've been asked). {"doc": the id the file should carry
        (new when it changed), "status": "new" | "same" | "moved" | "duplicate", "ask": True when
        the app should ask first ("own", "share" or "empty"), "changed": whether the id changed}.
        `files`: the document's checkpoint files, to start a duplicate's history at the checkpoint
        it's a copy of (else the original's newest)."""
        if not doc:
            adopted = self.find_by_path(path)
            rec = self.record(adopted) if adopted else None
            if rec and rec.get("adopt_path") and _kept.same_path(rec["adopt_path"]) == _kept.same_path(path):
                return {"doc": adopted, "status": "same", "ask": False, "changed": True}
            return {"doc": new_document_id(), "status": "new", "ask": False, "changed": True}
        status = self.claim(doc, path, id_at)
        if status != "duplicate":
            return {"doc": doc, "status": status, "ask": False, "changed": False}
        how = choice or settings(rules)["duplicates"]
        if how == "ask":
            return {"doc": doc, "status": status, "ask": True, "changed": False}
        if how == "share":
            return {"doc": doc, "status": status, "ask": False, "changed": False}
        at = self.same_content(doc, files) if files else None
        new = self.fork(doc, at=at, path=path, carry=(how == "own"))
        return {"doc": new, "status": status, "ask": False, "changed": True}

    def forget(self, doc: str) -> None:
        """A document's history removed entirely (its refs and record; `prune` frees the room)."""
        with self._locked():
            for ref in self._refs(doc):
                self.repo.refs.remove_if_equals(ref, None)
            try:
                os.remove(self._record_path(doc))
            except OSError:
                pass
            self._index.pop(doc, None)

    # Combining ----------------------------------------------------------------------------------

    def common_ancestor(self, doc: str, a: str, b: str) -> str | None:
        """The newest checkpoint both a and b came from (by checkpoint id, so thinning doesn't lose
        it), for combining them three ways; None if they share none."""
        ca, cb = self._commit_of(doc, a), self._commit_of(doc, b)
        mine = {self._meta(c)["id"] for c in self._all_commits([ca.id]).values()}
        theirs = sorted(self._all_commits([cb.id]).values(), key=lambda c: (c.commit_time, self._meta(c)["t"]), reverse=True)
        for c in theirs:
            cid = self._meta(c)["id"]
            if cid in mine and cid in self._cids(doc):
                return cid
        return None

    # Room ----------------------------------------------------------------------------------------

    def _reachable(self, heads) -> set[bytes]:
        """Every object these commits need."""
        out: set[bytes] = set()
        for sha, c in self._all_commits(heads).items():
            out.add(sha)
            todo = [c.tree]
            while todo:
                t = todo.pop()
                if t in out:
                    continue
                out.add(t)
                for e in self.repo.object_store[t].items():
                    if e.mode & 0o040000:
                        todo.append(e.sha)
                    else:
                        out.add(e.sha)
        return out

    def _object_sizes(self) -> dict[bytes, int]:
        """Each stored object's room on disk (loose: its file; packed: its share of the pack)."""
        sizes: dict[bytes, int] = {}
        objects = os.path.join(self.repo.path, "objects")
        for d in os.listdir(objects):
            if len(d) == 2:
                for n in os.listdir(os.path.join(objects, d)):
                    try:
                        sizes[(d + n).encode()] = os.path.getsize(os.path.join(objects, d, n))
                    except OSError:
                        pass
        for pack in self.repo.object_store.packs:
            entries = sorted((off, sha) for sha, off, _ in pack.index.iterentries())
            end = os.path.getsize(getattr(pack, "_data_path", None) or pack._basename + ".pack") - 20
            for i, (off, sha) in enumerate(entries):
                nxt = entries[i + 1][0] if i + 1 < len(entries) else end
                sha = sha if len(sha) == 40 else sha.hex().encode()
                sizes[sha] = nxt - off
        return sizes

    def room(self) -> dict:
        """The room history takes: {"bytes": all of it, "documents": {id: {"own", "shared"}}} —
        own: what only this document's checkpoints use (freed if its history went); shared: what
        it uses that other documents use too."""
        sizes = self._object_sizes()
        per = {d["id"]: self._reachable(self._refs(d["id"]).values()) for d in self.documents()}
        count: dict[bytes, int] = {}
        for objs in per.values():
            for o in objs:
                count[o] = count.get(o, 0) + 1
        docs = {}
        for doc, objs in per.items():
            own = sum(sizes.get(o, 0) for o in objs if count[o] == 1)
            docs[doc] = {"own": own, "shared": sum(sizes.get(o, 0) for o in objs if count[o] > 1)}
        return {"bytes": _kept.tree_bytes(self.root), "documents": docs}

    def too_big(self, rules: dict | None = None) -> bool:
        """Whether all history together has passed the size the person set (warn_gb)."""
        r = settings(rules)
        return bool(r["warn_gb"]) and _kept.tree_bytes(self.root) > r["warn_gb"] * 1024 ** 3

    def prune(self, now: float | None = None) -> dict:
        """Upkeep: deleted versions past TRASH_DAYS go; objects nothing uses any more are removed;
        small loose objects go into one pack (figures stay as they are). {"removed", "packed"}."""
        now = time.time() if now is None else now
        with self._locked():
            if self._busy:   # (older checkpoints on their way in: their objects aren't joined up yet)
                return {"removed": 0, "packed": 0, "deferred": True}
            for d in self.documents():
                rec = self.record(d["id"])
                old = [e for e in rec.get("trash", []) if now - e.get("deleted", now) > TRASH_DAYS * DAY]
                for e in old:
                    self.repo.refs.remove_if_equals(f"refs/docs/{d['id']}/trash/{e['ref']}".encode(), None)
                if old:
                    rec["trash"] = [e for e in rec["trash"] if e not in old]
                    self._save_record(rec)
            # (refs with no record: a document forgotten half way)
            known = {d["id"] for d in self.documents()}
            for ref in list(self.repo.refs.as_dict()):
                parts = ref.decode().split("/")
                if len(parts) > 2 and parts[1] == "docs" and parts[2] not in known:
                    self.repo.refs.remove_if_equals(ref, None)
            self._index.clear()
            live = self._reachable(self.repo.refs.as_dict().values())
            store = self.repo.object_store
            removed = 0
            for sha in list(store._iter_loose_objects()):
                if sha not in live:
                    store.delete_loose_object(sha)
                    removed += 1
            packed = self._pack_small(live)
            self._blobs.clear()
            return {"removed": removed, "packed": packed}

    def _pack_small(self, live: set[bytes]) -> int:
        """Small loose objects (checkpoints' text, folders, commits), and the old packs' objects
        still used, written as one pack; figures stay loose (packing them would hold them all in
        memory at once)."""
        store = self.repo.object_store
        objects_dir = os.path.join(self.repo.path, "objects")
        small = []
        for sha in store._iter_loose_objects():
            p = os.path.join(objects_dir, sha[:2].decode(), sha[2:].decode())
            try:
                if os.path.getsize(p) <= SMALL:
                    small.append(sha)
            except OSError:
                pass
        old = list(store.packs)
        dead = sum(1 for pack in old for name, _, _ in pack.index.iterentries()
                   if (name.hex().encode() if len(name) == 20 else name) not in live)
        if len(small) < 64 and len(old) <= 1 and not dead:
            return 0
        objs = [store[sha] for sha in small]
        for pack in old:
            objs.extend(o for o in pack.iterobjects() if o.id in live)
        new = store.add_objects([(o, None) for o in objs]) if objs else None
        for pack in old:
            if new is not None and pack.name() == new.name():
                continue
            base = pack._basename
            pack.close()
            for ext in (".pack", ".idx"):
                try:
                    os.remove(base + ext)
                except OSError:
                    pass
        store._update_pack_cache()
        for sha in small:
            store.delete_loose_object(sha)
        return len(objs)


def safe_version(name: str) -> bool:
    return bool(_VERSION_RE.fullmatch(name or ""))


def remove_store(root: str) -> None:
    """A store's folder removed (tests)."""
    shutil.rmtree(root, ignore_errors=True)
