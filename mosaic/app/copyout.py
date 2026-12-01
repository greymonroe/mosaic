"""Copy, for every app: one clipboard write with mosaic's own copy (what any mosaic window pastes)
and, for the other apps, the copied objects as PowerPoint's copied shapes (editable in
PowerPoint) and as one picture cropped to them (PDF on a Mac, SVG, a 600 dpi PNG), plus their
text when only text boxes are copied. Copied pages give a picture of the first page instead
of shapes. Never mosaic's own copy as text: another app pasting that got a string of JSON.

The shapes and pictures can take seconds to draw (a whole figure: about 5 s), so they're
promised rather than written (clipboard.py write(): an app asking for one gets it drawn then)
and drawn ahead in the background a moment after the copy, so a paste a few seconds later
finds them ready. A new copy stops the last one's drawing ahead.
"""
from __future__ import annotations

import json
import sys
import threading
import time

from ..export.selection import Selection, pick, text_of
from . import clipboard

AHEAD_AFTER = 0.3   # seconds after a copy before drawing ahead (a quick copy-and-paste in mosaic draws nothing)

_last: Selection | None = None


def copy(cb, packet: dict, doc: dict, page_index: int, item_ids: list[str] | None, doc_dir: str | None = None) -> int | None:
    """Put a copy on the clipboard: the objects `item_ids` of the page (None: the page itself,
    copied pages). `packet` is the editor's own copy. The clipboard's change count after it, or
    None where mosaic can't write the clipboard itself (Linux; or it failed), when the editor
    puts its own copy there as text instead."""
    if cb is None or not hasattr(cb, "write"):
        return None
    sel = Selection(doc, page_index, item_ids, doc_dir=doc_dir)
    now: dict = {"mosaic": json.dumps(packet, separators=(",", ":"), ensure_ascii=False)}
    if item_ids is not None:
        text = text_of(pick(doc["pages"][page_index].get("items", []), set(item_ids)))
        if text:
            now["text"] = text
    kinds = sel.kinds()
    later = {k: (lambda k=k: sel.get(k)) for k in kinds}
    try:
        n = cb.write(now, later)
    except Exception as exc:   # noqa: BLE001 (the clipboard busy or refused: the editor's own text copy then)
        print(f"Copy: the clipboard couldn't be written: {exc!r}", file=sys.stderr, flush=True)
        return None
    _ahead(sel, kinds, draw=not isinstance(cb, clipboard.FakeClipboard))
    return n


def _ahead(sel: Selection, kinds: list[str], draw: bool = True) -> None:
    """Draw the last copy's kinds in the background (not for the test clipboard: tests ask)."""
    global _last
    if _last is not None:
        _last.stopped = True
    _last = sel
    if not draw or not kinds:
        return

    def run():
        time.sleep(AHEAD_AFTER)
        for kind in kinds:
            if sel.stopped:
                return
            try:
                sel.get(kind)
            except Exception as exc:   # noqa: BLE001 (an app asking gets nothing of this kind; said once here)
                print(f"Copy: the {clipboard.LABELS.get(kind, kind)} couldn't be drawn: {exc!r}", file=sys.stderr, flush=True)

    threading.Thread(target=run, name="copy-ahead", daemon=True).start()


def last() -> Selection | None:
    """The last copy's drawings (tests)."""
    return _last
