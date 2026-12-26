"""The only place where page coordinates are converted.

Canonical space (stored, transmitted, compared everywhere else): origin at the top-left corner of
the visible CropBox *before* rotation, x to the right, y down, unit pt.

Other spaces, which must not leak out of this module:
  user     PDF default user space (y up, origin wherever MediaBox puts it), used in annotation dictionaries
  display  what a viewer shows after applying /Rotate (origin top-left, y down)
  mupdf    what PyMuPDF 1.28 returns. Measured on rotated and offset pages (tests/test_pdfgeo.py):
           get_text, search_for, get_drawings, Annot.rect and Annot.vertices are canonical already;
           get_links()["from"] and rendered pixmaps are in display space
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

Quad = list[float]  # [x_ul, y_ul, x_ur, y_ur, x_ll, y_ll, x_lr, y_lr]
Rect = list[float]  # [x0, y0, x1, y1]


@dataclass(frozen=True)
class SheetGeom:
    width: float
    height: float
    crop: tuple[float, float, float, float]  # CropBox in PDF user space (x0, y0, x1, y1), y up
    rotation: int  # 0, 90, 180 or 270, clockwise for display

    @property
    def display_size(self) -> tuple[float, float]:
        return (self.height, self.width) if self.rotation in (90, 270) else (self.width, self.height)


def sheet_geom(page) -> SheetGeom:
    """Geometry of a PyMuPDF page, read from the page dictionary rather than from derived rectangles."""
    doc = page.parent
    media = _inherited_box(doc, page.xref, "MediaBox") or [0.0, 0.0, 612.0, 792.0]
    crop = _inherited_box(doc, page.xref, "CropBox") or media
    x0, y0 = max(crop[0], media[0]), max(crop[1], media[1])
    x1, y1 = min(crop[2], media[2]), min(crop[3], media[3])
    if x1 - x0 <= 0 or y1 - y0 <= 0:  # CropBox outside MediaBox: viewers fall back to MediaBox
        x0, y0, x1, y1 = media
    return SheetGeom(x1 - x0, y1 - y0, (x0, y0, x1, y1), page.rotation % 360)


def _inherited_box(doc, xref: int, key: str) -> list[float] | None:
    seen = set()
    while xref and xref not in seen:
        seen.add(xref)
        kind, value = doc.xref_get_key(xref, key)
        if kind == "xref":
            value = doc.xref_object(int(value.split()[0]), compressed=True)
            kind = "array"
        if kind == "array":
            v = [float(t) for t in value.strip("[] \n\r").split()]
            if len(v) == 4:
                return [min(v[0], v[2]), min(v[1], v[3]), max(v[0], v[2]), max(v[1], v[3])]
        kind, value = doc.xref_get_key(xref, "Parent")
        xref = int(value.split()[0]) if kind == "xref" else 0
    return None


def canon_to_user(g: SheetGeom, x: float, y: float) -> tuple[float, float]:
    return g.crop[0] + x, g.crop[3] - y


def user_to_canon(g: SheetGeom, ux: float, uy: float) -> tuple[float, float]:
    return ux - g.crop[0], g.crop[3] - uy


def canon_to_display(g: SheetGeom, x: float, y: float) -> tuple[float, float]:
    if g.rotation == 90:
        return g.height - y, x
    if g.rotation == 180:
        return g.width - x, g.height - y
    if g.rotation == 270:
        return y, g.width - x
    return x, y


def display_to_canon(g: SheetGeom, x: float, y: float) -> tuple[float, float]:
    if g.rotation == 90:
        return y, g.height - x
    if g.rotation == 180:
        return g.width - x, g.height - y
    if g.rotation == 270:
        return g.width - y, x
    return x, y


def mupdf_to_canon(g: SheetGeom, x: float, y: float) -> tuple[float, float]:
    """For get_text, search_for, get_drawings and annotations: PyMuPDF has already undone /Rotate."""
    return float(x), float(y)


def link_to_canon(g: SheetGeom, x: float, y: float) -> tuple[float, float]:
    """For Page.get_links(), which reports display space."""
    return display_to_canon(g, x, y)


def map_quad(fn, quad: Sequence[float]) -> Quad:
    """Apply a point function (x, y) -> (x, y) to the four corners of a quad."""
    out: Quad = []
    for i in range(0, 8, 2):
        px, py = fn(quad[i], quad[i + 1])
        out += [float(px), float(py)]
    return out


def rect_to_quad(r: Sequence[float]) -> Quad:
    x0, y0, x1, y1 = r
    return [x0, y0, x1, y0, x0, y1, x1, y1]


def quad_bbox(q: Sequence[float]) -> Rect:
    xs, ys = q[0::2], q[1::2]
    return [min(xs), min(ys), max(xs), max(ys)]


def quads_bbox(quads: Iterable[Sequence[float]]) -> Rect | None:
    boxes = [quad_bbox(q) for q in quads]
    if not boxes:
        return None
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def user_quadpoints(g: SheetGeom, quads: Iterable[Sequence[float]]) -> list[float]:
    """QuadPoints array for an annotation dictionary, in the order every viewer expects (UL UR LL LR)."""
    out: list[float] = []
    for q in quads:
        for i in range(0, 8, 2):
            ux, uy = canon_to_user(g, q[i], q[i + 1])
            out += [round(ux, 3), round(uy, 3)]
    return out


SLASH = 1.6  # pt by which the stroke through a single character stands out at both ends


def slash(quads: Sequence[Sequence[float]]) -> list[tuple[float, float]] | None:
    """Lower left and upper right end of the stroke that crosses out a single character; None for anything longer.

    A level line through one letter reads as a part of it (an L becomes an H), a slanting one does not.
    """
    if len(quads) != 1:
        return None
    (ulx, uly), (urx, ury), (llx, lly) = (tuple(map(float, quads[0][i: i + 2])) for i in (0, 2, 4))
    if math.hypot(urx - ulx, ury - uly) > 1.15 * math.hypot(llx - ulx, lly - uly):
        return None
    dx, dy = urx - llx, ury - lly
    k = SLASH / math.hypot(dx, dy)
    return [(llx - k * dx, lly - k * dy), (urx + k * dx, ury + k * dy)]


def rounded(values: Iterable[float], digits: int = 3) -> list[float]:
    return [round(float(v), digits) for v in values]
