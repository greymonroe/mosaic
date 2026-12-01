"""The script that makes a placed plot: kept on the picture's asset, guessed from code that names
its file, and found again when the document moves.

An asset's script is `asset["source"] = {"path": absolute path, "rel": path from the document's
folder (save adds it, as for linked files), "by": "you" | "claude", "set": time}`. "you": chosen
(or confirmed) by the person; "claude": found by Claude while it worked on the plot, not yet
confirmed. Nothing here runs anything: it reads files only.
"""
from __future__ import annotations

import os
import re
import time

# Code that makes plots: R, R Markdown, Quarto, Python, notebooks, Julia, MATLAB, Stata, shell
SCRIPT_EXTS = (".r", ".rmd", ".qmd", ".py", ".ipynb", ".jl", ".m", ".do", ".sh")
SKIP_DIRS = {"node_modules", "renv", "packrat", "venv", ".venv", "env", "__pycache__", "site-packages", "Library",
             "Applications", "build", "dist", "Rproj.user"}
PROJECT_MARKERS = (".git", ".here", "DESCRIPTION", "pyproject.toml", "_quarto.yml")
MAX_FILES = 4000          # files looked at in all
MAX_BYTES = 2_000_000     # a bigger file isn't read
MAX_DEPTH = 4             # folders down from each place searched
TIME_BUDGET = 2.0         # seconds


def resolve_source(asset: dict, doc_dir: str | None = None) -> str | None:
    """Where the asset's script is now: its absolute path, else relative to the document."""
    src = asset.get("source") or {}
    path = src.get("path")
    if path and os.path.isfile(path):
        return path
    rel = src.get("rel")
    if rel and doc_dir:
        cand = os.path.normpath(os.path.join(doc_dir, rel))
        if os.path.isfile(cand):
            return cand
    return None


def make_source(path: str, by: str = "you") -> dict:
    return {"path": os.path.abspath(path), "by": by, "set": time.time()}


def add_relative(asset: dict, doc_dir: str) -> None:
    """The script's place from the document's folder too, for a document that moves (save)."""
    src = asset.get("source")
    if not src or not src.get("path"):
        return
    try:
        src["rel"] = os.path.relpath(src["path"], doc_dir)
    except ValueError:      # different drive on Windows
        src.pop("rel", None)


def plot_files(asset: dict, doc_dir: str | None = None) -> list[str]:
    """The asset's linked files that exist (its primary first)."""
    from .assets import resolve_link
    variants = asset.get("variants", {})
    order = [asset.get("primary")] + [k for k in variants if k != asset.get("primary")]
    out = []
    for k in order:
        p = resolve_link(variants.get(k) or {}, doc_dir)
        if p and p not in out:
            out.append(p)
    return out


def _project_root(start: str, stop: str) -> str | None:
    d = start
    for _ in range(8):
        if any(os.path.exists(os.path.join(d, m)) for m in PROJECT_MARKERS) or any(
                n.endswith(".Rproj") for n in _listdir(d)):
            return d
        up = os.path.dirname(d)
        if up == d or d == stop:
            return None
        d = up
    return None


def _listdir(d: str) -> list[str]:
    try:
        return os.listdir(d)
    except OSError:
        return []


def search_roots(plot_paths: list[str], doc_dir: str | None = None) -> list[str]:
    """Where to look: each plot's project (the nearest folder above it with .git, an .Rproj and
    the like), else its folder and the two above it; and the document's folder. Never the whole
    home folder or a drive."""
    home = os.path.abspath(os.path.expanduser("~"))
    roots: list[str] = []
    for p in plot_paths:
        d = os.path.dirname(os.path.abspath(p))
        proj = _project_root(d, home)
        if proj and proj != home:
            roots.append(proj)
            continue
        for _ in range(3):
            if d == home or os.path.dirname(d) == d:
                break
            roots.append(d)
            d = os.path.dirname(d)
    if doc_dir and os.path.abspath(doc_dir) != home:
        roots.append(os.path.abspath(doc_dir))
    # A folder inside another one searched already is left out
    out: list[str] = []
    for r in sorted(set(roots), key=len):
        if not any(r == o or r.startswith(o.rstrip(os.sep) + os.sep) for o in out):
            out.append(r)
    return out


def _walk(root: str, deadline: float, seen: set):
    root_depth = root.rstrip(os.sep).count(os.sep)
    for d, dirs, files in os.walk(root):
        if time.monotonic() > deadline:
            return
        dirs[:] = [x for x in dirs if not x.startswith(".") and x not in SKIP_DIRS]
        if d.count(os.sep) - root_depth >= MAX_DEPTH:
            dirs[:] = []
        for f in files:
            if os.path.splitext(f)[1].lower() in SCRIPT_EXTS:
                p = os.path.join(d, f)
                if p not in seen:
                    seen.add(p)
                    yield p


def guess_scripts(plot_paths: list[str], doc_dir: str | None = None, limit: int = 5) -> list[dict]:
    """Scripts that look like they make these plots, best first: [{"path", "score", "why"}].
    One that names a plot's whole file name ("fig2b.pdf") scores highest; one that names it
    without the extension, in quotes or before a dot ("fig2b" in paste0("fig2b", ".pdf")), next;
    the newer of two the same."""
    names = {os.path.basename(p) for p in plot_paths}
    stems = {os.path.splitext(n)[0] for n in names}
    stems = sorted(s for s in stems if len(s) >= 3)   # (a stem like "a" would match anything)
    if not names:
        return []
    deadline = time.monotonic() + TIME_BUDGET
    seen: set = set()
    found = []
    stem_res = [re.compile(r"""["'/\\]""" + re.escape(s) + r"""(?:["'._]|$)""", re.M) for s in stems]
    for root in search_roots(plot_paths, doc_dir):
        for p in _walk(root, deadline, seen):
            if len(seen) > MAX_FILES:
                break
            try:
                if os.path.getsize(p) > MAX_BYTES:
                    continue
                with open(p, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            score, why = 0, ""
            for n in sorted(names):
                if n in text:
                    score, why = 3, f"names {n}"
                    break
            if not score:
                for s, rx in zip(stems, stem_res):
                    if rx.search(text):
                        score, why = 2, f"mentions {s}"
                        break
            if score:
                try:
                    mtime = os.path.getmtime(p)
                except OSError:
                    mtime = 0
                found.append({"path": p, "score": score, "why": why, "mtime": mtime})
    found.sort(key=lambda f: (-f["score"], -f["mtime"]))
    return [{k: f[k] for k in ("path", "score", "why")} for f in found[:limit]]
