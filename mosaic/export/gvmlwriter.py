"""Copied objects as PowerPoint's own copied shapes: the DrawingML package Office puts on the
clipboard ("Art::GVML ClipFormat"; on a Mac com.microsoft.Art--GVML-ClipFormat), so a paste in
PowerPoint gives editable shapes, lines, text and pictures.

The objects are the editable PowerPoint export's (pptxwriter.py: the same shapes, and the same
exact pictures for what PowerPoint can't draw), rewrapped the opposite way importers/gvml.py
unwraps a copy made in PowerPoint: PresentationML's p:sp, p:nvSpPr, p:txBody... as DrawingML's
a:sp, a:nvSpPr, a:txSp/a:txBody... in a locked canvas, at their page positions (which PowerPoint
keeps as slide positions). The package's parts are named as PowerPoint names its own:
clipboard/drawings/drawing1.xml with its relationships, clipboard/theme/theme1.xml (python-pptx's
default theme) and clipboard/media/.
"""
from __future__ import annotations

import hashlib
import io
import os
import zipfile

from lxml import etree

from ..assets import SourceResolver
from ..resolve import Resolver
from .pptxwriter import EMU, SVG_NS, PptxWriter

A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
LC_NS = "http://schemas.openxmlformats.org/drawingml/2006/lockedCanvas"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
CONTENT = {"png": "image/png", "svg": "image/svg+xml", "jpeg": "image/jpeg"}

# PresentationML's elements that are DrawingML's of the same name in a copy
_SAME = {"sp", "cxnSp", "pic", "grpSp", "nvSpPr", "nvCxnSpPr", "nvPicPr", "nvGrpSpPr", "cNvPr", "cNvSpPr", "cNvCxnSpPr",
         "cNvPicPr", "cNvGrpSpPr", "spPr", "grpSpPr", "blipFill", "style"}


def _a(name: str) -> str:
    return f"{{{A_NS}}}{name}"


def _gvml(el):
    """One PresentationML shape element as DrawingML's: p: parts renamed a:, p:nvPr dropped (a
    copy's shapes have none), the text body as a:txSp (the body, then a:useSpRect: the text in
    the shape's own box), and a shape's style after its text, as the copy's schema orders them."""
    ns, _, name = el.tag[1:].partition("}")
    if ns != P_NS:
        return el   # (DrawingML's own inside: as it is)
    if name == "txBody":
        tx = etree.Element(_a("txSp"))
        body = etree.SubElement(tx, _a("txBody"), dict(el.attrib))
        body.extend(list(el))
        etree.SubElement(tx, _a("useSpRect"))
        return tx
    out = etree.Element(_a(name), dict(el.attrib))
    style = None
    for child in list(el):
        if child.tag == f"{{{P_NS}}}nvPr":
            continue
        new = _gvml(child)
        if child.tag == f"{{{P_NS}}}style":
            style = new
            continue
        out.append(new)
    if style is not None:
        out.append(style)
    return out


class GvmlWriter(PptxWriter):
    """The PowerPoint export's shapes for a few objects, pictures kept as the copy's media."""

    def __init__(self, doc: dict, cache, doc_dir: str | None = None, fonts=None):   # noqa: D107 (no deck: a package of its own)
        self.doc = doc
        self.src = SourceResolver(doc, cache, doc_dir)
        self.resolver = Resolver(doc, fonts)
        self.pictured: dict[str, int] = {}
        self.warnings: list[str] = []
        self._id = 1
        self.media: list[tuple[str, str, bytes]] = []   # (relationship id, part name, bytes)
        self._by_hash: dict[str, str] = {}

    def _media_rid(self, data: bytes, ext: str) -> str:
        key = hashlib.sha256(data).hexdigest() + ext
        if key not in self._by_hash:
            rid = f"rId{len(self.media) + 1}"
            self.media.append((rid, f"image{len(self.media) + 1}.{ext}", data))
            self._by_hash[key] = rid
        return self._by_hash[key]

    def _image_rid(self, data: bytes) -> str:
        kind = "jpeg" if data[:3] == b"\xff\xd8\xff" else "png"
        return self._media_rid(data, kind)

    def _svg_rid(self, data: bytes) -> str:
        return self._media_rid(data, "svg")

    def shapes(self, page: dict, items: list[dict]) -> list:
        """The objects (visible ones, in order) as DrawingML elements, laid out among the page's."""
        self.resolver.use_page(page.get("items", []))
        out = []
        for it in items:
            if it.get("hidden"):
                continue
            for xml in self.item(it):
                out.append(_gvml(etree.fromstring(xml)))
        return out


def _frame_of(el) -> tuple[float, float, float, float] | None:
    """A shape's box on the slide (EMU) from its own xfrm."""
    props = el.find(_a("grpSpPr")) if el.tag == _a("grpSp") else el.find(_a("spPr"))
    xfrm = props.find(_a("xfrm")) if props is not None else None
    if xfrm is None:
        return None
    off, ext = xfrm.find(_a("off")), xfrm.find(_a("ext"))
    if off is None or ext is None:
        return None
    x, y = int(off.get("x", 0)), int(off.get("y", 0))
    return x, y, x + int(ext.get("cx", 0)), y + int(ext.get("cy", 0))


def _theme() -> bytes:
    import pptx
    with open(os.path.join(os.path.dirname(pptx.__file__), "templates", "theme.xml"), "rb") as fh:
        return fh.read()


def package(shapes: list, media: list[tuple[str, str, bytes]]) -> bytes:
    """The copied-shapes package: the shapes in a locked canvas whose own box is theirs together."""
    boxes = [b for b in (_frame_of(s) for s in shapes) if b]
    x0 = min((b[0] for b in boxes), default=0)
    y0 = min((b[1] for b in boxes), default=0)
    w = max((b[2] for b in boxes), default=0) - x0
    h = max((b[3] for b in boxes), default=0) - y0
    graphic = etree.Element(_a("graphic"), nsmap={"a": A_NS})
    data = etree.SubElement(graphic, _a("graphicData"), uri=LC_NS)
    canvas = etree.SubElement(data, f"{{{LC_NS}}}lockedCanvas", nsmap={"lc": LC_NS})
    nv = etree.SubElement(canvas, _a("nvGrpSpPr"))
    etree.SubElement(nv, _a("cNvPr"), id="0", name="")
    etree.SubElement(nv, _a("cNvGrpSpPr"))
    xfrm = etree.SubElement(etree.SubElement(canvas, _a("grpSpPr")), _a("xfrm"))
    etree.SubElement(xfrm, _a("off"), x="0", y="0")
    etree.SubElement(xfrm, _a("ext"), cx=str(w), cy=str(h))
    etree.SubElement(xfrm, _a("chOff"), x=str(x0), y=str(y0))
    etree.SubElement(xfrm, _a("chExt"), cx=str(w), cy=str(h))
    canvas.extend(shapes)
    drawing = etree.tostring(graphic, xml_declaration=True, encoding="UTF-8", standalone=True)

    def rels(entries: list[tuple[str, str, str]]) -> bytes:
        root = etree.Element(f"{{{PKG_REL_NS}}}Relationships", nsmap={None: PKG_REL_NS})
        for rid, kind, target in entries:
            etree.SubElement(root, f"{{{PKG_REL_NS}}}Relationship", Id=rid, Type=REL + kind, Target=target)
        return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    types = etree.Element(f"{{{CT_NS}}}Types", nsmap={None: CT_NS})
    exts = sorted({name.rsplit(".", 1)[1] for _, name, _ in media})
    for ext, ctype in [("rels", "application/vnd.openxmlformats-package.relationships+xml"), ("xml", "application/xml")] + \
            [(x, CONTENT[x]) for x in exts]:
        etree.SubElement(types, f"{{{CT_NS}}}Default", Extension=ext, ContentType=ctype)
    etree.SubElement(types, f"{{{CT_NS}}}Override", PartName="/clipboard/drawings/drawing1.xml",
                     ContentType="application/vnd.openxmlformats-officedocument.drawing+xml")
    etree.SubElement(types, f"{{{CT_NS}}}Override", PartName="/clipboard/theme/theme1.xml",
                     ContentType="application/vnd.openxmlformats-officedocument.theme+xml")
    theme_rid = f"rId{len(media) + 1}"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", etree.tostring(types, xml_declaration=True, encoding="UTF-8", standalone=True))
        z.writestr("_rels/.rels", rels([("rId1", "drawing", "clipboard/drawings/drawing1.xml")]))
        z.writestr("clipboard/drawings/drawing1.xml", drawing)
        z.writestr("clipboard/drawings/_rels/drawing1.xml.rels",
                   rels([(rid, "image", f"../media/{name}") for rid, name, _ in media] + [(theme_rid, "theme", "../theme/theme1.xml")]))
        z.writestr("clipboard/theme/theme1.xml", _theme())
        for _, name, data in media:
            z.writestr(f"clipboard/media/{name}", data)
    return buf.getvalue()


def write_gvml(doc: dict, page: dict, items: list[dict], cache, doc_dir: str | None = None, fonts=None) -> tuple[bytes, list[str]]:
    """Objects of a page as PowerPoint's copied shapes: (the package, notes on what went in as
    pictures)."""
    w = GvmlWriter(doc, cache, doc_dir, fonts)
    shapes = w.shapes(page, items)
    notes = [f"PowerPoint: {n} object{'s' if n != 1 else ''} with {why} went in as exact pictures" for why, n in w.pictured.items()]
    return package(shapes, w.media), w.warnings + notes + w.src.notes


__all__ = ["write_gvml", "package", "GvmlWriter", "EMU", "SVG_NS"]
