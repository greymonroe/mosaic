"""History inside an app: what both apps do with the store (history.py) around saving, editing and
the History panel (web/history.js), so prose and mosaic behave the same.

An app makes one `HistoryService` and:

- **before writing a file**, asks `prepare_save(doc, path, files_fn)` which document id the file
  should carry (the id it has; a new one for a document without one, or for a Finder duplicate by
  the person's rule; an imported history's id for a mosaic figure that doesn't carry one yet). When
  the answer has "ask", the app asks the person (own history from the original's / share / start
  empty) and calls again with `choice`;
- **after writing it**, calls `saved(doc, path, files, words=, name=)`: a checkpoint, if History is on
  and checkpoints on save are;
- **while the document has unsaved changes** (when it writes its recovery copy), asks
  `editing_due(doc)` and, when it says so, calls `editing(doc, files)`;
- forwards the panel's calls, `history(action, payload)` in its API, to `handle(action, payload)`.

Thinning (the person's rules) runs after each checkpoint and the store's upkeep at most once a day,
both off the caller's thread. Nothing is written while History is off: not even the store's folder.
The app calls `resume_import()` at its start, so an import the app stopped during goes on.

The person's settings live in the app's own preferences, under "history" (`prefs_get`/`prefs_set`).
Importing the app's earlier kept copies (historyimport.py) starts when History is first switched on
(`start_import`), in the background; the panel shows how it's going ("import" in `handle`).
"""
from __future__ import annotations

import os
import threading
import time

from . import history as _h
from .history import HistoryError, Store
from . import kept as _kept
from .kept import same_path as _same

UPKEEP_EVERY = 24 * 3600     # s between the store's upkeep (prune, pack)


class HistoryService:
    def __init__(self, root: str, app: str, prefs_get, prefs_set, author=None, log=None, importer=None):
        """root: the store's folder (in the app's settings folder; tests: a scratch one). prefs_get():
        the app's preferences' "history" dict (or None); prefs_set(d): keep it. author(): the name
        checkpoints are made by (or None). log(text): a line in the app's log (no names, no text).
        importer(store, progress): bring in the app's earlier kept copies; returns a report."""
        self.root, self.app = root, app
        self._prefs_get, self._prefs_set = prefs_get, prefs_set
        self._author, self._log, self._importer = author, log, importer
        self._store: Store | None = None
        self._guard = threading.Lock()
        self._last: dict[str, float] = {}       # doc -> when its last checkpoint was made (this run)
        self._upkept = 0.0
        self.importing: dict = {"running": False, "done": False, "report": None, "error": None, "step": ""}

    # Settings, the store ------------------------------------------------------------------------

    def rules(self) -> dict:
        try:
            return _h.settings(self._prefs_get())
        except Exception:   # noqa: BLE001 (unreadable preferences: History stays off)
            return _h.settings(None)

    def enabled(self) -> bool:
        return self.rules()["enabled"]

    def set_rules(self, changes: dict) -> dict:
        """The person changed settings (only the keys given); the whole of them back. Switching
        History on the first time starts the import of earlier copies."""
        before = self.rules()
        after = _h.settings({**before, **(changes or {})})
        self._prefs_set(after)
        if after["enabled"] and not before["enabled"]:
            self.note("switched on")
            self.start_import()
        elif before["enabled"] and not after["enabled"]:
            self.note("switched off (what's kept stays)")
        return after

    @property
    def store(self) -> Store:
        with self._guard:
            if self._store is None:
                author = None
                try:
                    author = self._author() if self._author else None
                except Exception:   # noqa: BLE001
                    author = None
                self._store = Store(self.root, app=self.app, author=author or self.app)
            return self._store

    def exists(self) -> bool:
        return os.path.isdir(os.path.join(self.root, "store.git"))

    def note(self, text: str) -> None:
        if self._log:
            try:
                self._log("history: " + text)
            except Exception:   # noqa: BLE001
                pass

    def close(self) -> None:
        with self._guard:
            if self._store is not None:
                self._store.close()
                self._store = None

    # Saving and editing ---------------------------------------------------------------------------

    def prepare_save(self, doc: str | None, path: str, files_fn=None, id_at=None, choice: str | None = None) -> dict:
        """Which id the file about to be written at `path` should carry: {"doc", "changed", "ask",
        "status"}. With History off, the one it has (None for a document without one: an app need
        not give ids then). files_fn(): the document's checkpoint files (only asked for a Finder
        duplicate, to start its history at the checkpoint it's a copy of)."""
        if not self.enabled():   # (a file saves as it always has: the id it has, or none)
            return {"doc": doc, "changed": False, "ask": False, "status": "off"}
        rec = self.store.record(doc) if doc else None
        if doc and rec is None:
            return {"doc": doc, "changed": False, "ask": False, "status": "new"}
        files = None
        old = (rec or {}).get("path")
        if files_fn is not None and old and _same(old) != _same(path) and os.path.exists(old):
            files = files_fn()   # (perhaps a copy: what it holds says where its history starts)
        got = self.store.place(doc, path, id_at, self.rules(), choice, files)
        if got["status"] == "duplicate":
            self.note(f"a copy of a document saved: {'asking' if got['ask'] else (choice or self.rules()['duplicates'])}")
        return got

    def saved(self, doc: str, path: str | None, files: dict, words: int | None = None, name: str | None = None) -> dict | None:
        """The document was just written: a checkpoint of it, if History and checkpoints on save
        are on. Its entry, or None."""
        r = self.rules()
        if not (r["enabled"] and r["on_save"]):
            return None
        e = self.store.checkpoint(doc, files, kind="save", path=path, name=name, words=words)
        self._made(doc, e)
        return e

    def editing_due(self, doc: str | None, now: float | None = None) -> bool:
        """Whether unsaved editing has gone on long enough for a checkpoint (settings' every_minutes)."""
        if not doc or not self.enabled():
            return False
        now = time.time() if now is None else now
        last = self._last.get(doc)
        if last is None and self.exists():
            latest = self.store.latest(doc)
            last = latest["t"] if latest else None
            if last is not None:
                self._last[doc] = last
        return _h.editing_due(last, now, self.rules())

    def editing(self, doc: str, files: dict, words: int | None = None, name: str | None = None,
                path: str | None = None) -> dict | None:
        """A checkpoint of unsaved work (call when editing_due says so)."""
        if not self.enabled():
            return None
        e = self.store.checkpoint(doc, files, kind="editing", words=words, name=name, path=path)
        self._made(doc, e)
        return e

    def checkpoint(self, doc: str, files: dict, note: str | None, path: str | None = None,
                   words: int | None = None, name: str | None = None, kind: str = "named") -> dict:
        """Save Checkpoint (with a note: kept until deleted). History must be on: the app offers to
        switch it on first (HistoryError otherwise)."""
        if not self.enabled():
            raise HistoryError("History is off. Turn it on in Settings to keep checkpoints.")
        e = self.store.checkpoint(doc, files, kind=kind, note=note or None, named=bool(note), path=path,
                                  words=words, name=name)
        self._made(doc, e)
        return e

    def _made(self, doc: str, e: dict) -> None:
        self._last[doc] = e["t"]
        rules = self.rules()
        threading.Thread(target=self._upkeep, args=(doc, rules), name="history-upkeep", daemon=True).start()

    def _upkeep(self, doc: str, rules: dict) -> None:
        try:
            gone = self.store.thin_out(doc, rules)
            if gone:
                self.note(f"{gone} older checkpoints thinned out")
            if time.time() - self._upkept > UPKEEP_EVERY and not self.importing["running"]:
                self._upkept = time.time()
                got = self.store.prune()
                self.note(f"upkeep: {got['removed']} unused objects removed, {got['packed']} packed")
        except HistoryError as e:
            self.note(f"upkeep put off: {e}")
        except Exception as e:   # noqa: BLE001 (upkeep never stops a save)
            self.note(f"upkeep failed: {type(e).__name__}: {e}")

    # Reading back ------------------------------------------------------------------------------

    def files(self, doc: str, cid: str) -> dict[str, bytes]:
        """A checkpoint's files as bytes, {"document.json": b"…", "assets/x.png": b"…"}."""
        s = self.store
        return {n: s.repo.object_store[b].data for n, b in s.files(doc, cid).items()}

    def extract(self, doc: str, cid: str, folder: str, only=None) -> list[str]:
        return self.store.extract(doc, cid, folder, only)

    # The import ----------------------------------------------------------------------------------

    def start_import(self) -> bool:
        """Bring in the app's earlier kept copies, in the background (once; again only adds what's
        new). False if there's nothing to do it with, or it's running."""
        if self._importer is None or self.importing["running"]:
            return False
        self.importing = {"running": True, "done": False, "report": None, "error": None, "step": "Starting…"}

        def run():
            try:
                rep = self._importer(self.store, lambda step: self.importing.__setitem__("step", step))
                os.makedirs(self.root, exist_ok=True)
                _kept.write_json(os.path.join(self.root, "imported.json"), {"t": time.time(), "report": _plain(rep)}, indent=1)
                self.importing.update(running=False, done=True, report=_plain(rep), step="")
                self.note("earlier copies brought in: " + _summary(rep))
            except Exception as e:   # noqa: BLE001
                self.importing.update(running=False, done=True, error=f"{type(e).__name__}: {e}", step="")
                self.note(f"bringing in earlier copies failed: {type(e).__name__}: {e}")
        threading.Thread(target=run, name="history-import", daemon=True).start()
        return True

    def resume_import(self) -> bool:
        """At the app's start: an import that didn't finish (the app stopped meanwhile) goes on."""
        if not self.enabled() or self._importer is None or os.path.isfile(os.path.join(self.root, "imported.json")):
            return False
        self.note("bringing in earlier copies again: the last time didn't finish")
        return self.start_import()

    # The panel's calls ---------------------------------------------------------------------------

    def handle(self, action: str, p: dict | None = None):
        """What the History panel asks for (web/history.js). Errors a person can be told come back
        as HistoryError's words."""
        p = p or {}
        doc = p.get("doc")
        s = self.store if action not in ("settings", "set_settings", "import") else None
        if action == "settings":
            return {"rules": self.rules(), "defaults": dict(_h.DEFAULTS), "exists": self.exists()}
        if action == "set_settings":
            return self.set_rules(p.get("changes") or {})
        if action == "import":
            return dict(self.importing)
        if action == "list":
            rec = s.record(doc) if doc else None
            return {"enabled": self.enabled(), "known": rec is not None,
                    "entries": s.entries(doc, p.get("version")) if rec else [],
                    "versions": s.versions(doc) if rec else [],
                    "deleted": s.deleted_versions(doc) if rec else [],
                    "current": (rec or {}).get("current"), "importing": dict(self.importing)}
        if action in ("room", "clean_up") and not self.exists():   # (nothing kept: no store made for asking)
            empty = {"bytes": 0, "documents": [], "too_big": False, "warn_gb": self.rules()["warn_gb"]}
            return empty if action == "room" else {"thinned": 0, "freed": 0, "bytes": 0}
        if action == "room":
            room = s.room()
            names = {d["id"]: d for d in s.documents()}
            docs = [{"id": k, "name": names.get(k, {}).get("name"), "path": names.get(k, {}).get("path"), **v}
                    for k, v in room["documents"].items()]
            docs.sort(key=lambda d: d["own"] + d["shared"], reverse=True)
            return {"bytes": room["bytes"], "documents": docs, "too_big": s.too_big(self.rules()),
                    "warn_gb": self.rules()["warn_gb"]}
        if action == "name":
            s.name(doc, p["id"], p.get("note"))
            return True
        if action == "delete":
            return s.delete(doc, list(p.get("ids") or []), p.get("version"))
        if action == "restore":
            e = s.restore(doc, p["id"], p.get("version"))
            self._made(doc, e)
            return e
        if action == "new_version":
            return s.new_version(doc, p.get("name") or "", p.get("from"), switch=p.get("switch", True))
        if action == "switch_version":
            return s.switch_version(doc, p["version"])
        if action == "rename_version":
            s.rename_version(doc, p["version"], p.get("name") or "")
            return True
        if action == "delete_version":
            s.delete_version(doc, p["version"])
            return True
        if action == "undelete_version":
            return s.undelete_version(doc, p["ref"])
        if action == "forget":
            s.forget(doc)
            self._last.pop(doc, None)
            return True
        if action == "clean_up":
            rules = self.rules()
            before = s.room()["bytes"]
            thinned = sum(s.thin_out(d["id"], rules) for d in s.documents())
            got = s.prune()
            self._upkept = time.time()
            after = s.room()["bytes"]
            self.note(f"clean up: {thinned} thinned, {got['removed']} removed")
            return {"thinned": thinned, "freed": max(0, before - after), "bytes": after}
        raise HistoryError(f"History can't do “{action}”.")


def _plain(rep):
    """A report as plain JSON (tuples to lists)."""
    if isinstance(rep, dict):
        return {k: _plain(v) for k, v in rep.items()}
    if isinstance(rep, (list, tuple)):
        return [_plain(v) for v in rep]
    return rep


def _summary(rep) -> str:
    try:
        from .historyimport import summary
        return summary(rep)
    except Exception:   # noqa: BLE001
        return "done"
