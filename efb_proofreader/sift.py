"""Which of the reported pencil marks are probably no remarks?

`ink` reports a mark too much rather than one too few: grey strokes inside dense printed letters, crop marks, dirt, and
the small ticks with which an editor confirms a page number or a citation. This module looks at every mark that is not
red once more and names the group it seems to belong to. It changes nothing: the groups are a proposal, shown with
pictures, and the user decides. Whatever looks like writing goes to "rest", also when it is faint.
"""

from __future__ import annotations

import base64
import math
from dataclasses import dataclass, field
from typing import Any, Sequence

import cv2
import numpy as np

from . import pdfgeo
from .ink import _added, _coloured, _columns, _pale  # the same strokes as in the detection
from .model import SheetText
from .pdfgeo import Rect
from .registration import Raster, Registration, _affine, _warp, load_raster, print_gray

PROPOSED = ("print", "frame", "trace", "check", "piece")  # probably no remark of its own
GROUPS = (*PROPOSED, "small", "rest")

RULE = 16.0  # a straight horizontal or vertical run of this length (pt) is not drawn by hand
FRAME = 60.0  # crop and register marks are not larger
NEAR_PRINT = 1.6
THUMB = (320, 208)  # px
CONTEXT = 0.33  # pt per px of the picture at least, so that the surroundings can be recognised


@dataclass
class _Look:
    """What can be measured of one mark. Lengths in pt."""

    uid: int
    rect: Rect
    kind: str
    red: bool
    w: float
    h: float
    area: float = 0.0
    n: int = 0  # strokes
    ratio: float = 0.0  # length of the drawn line against the diagonal: 1 for a plain stroke, more for writing
    thick: float = 0.0
    grey: float = 0.0
    coloured: float = 0.0
    at_print: float = 0.0  # share of the pixels that touch dark print
    from_print: float = 0.0  # median distance to it
    in_column: float = 0.0
    ruled: float = 0.0  # share of the pixels on straight runs
    slim: float = 0.0  # length against width
    whole: float = 0.0  # share of this mark in the connected ink it belongs to
    ink_size: float = 0.0  # size of that ink
    ink_ruled: float = 0.0
    ink_h: bool = False
    ink_v: bool = False
    arms: float = 0.0  # height of the lower arm of a hook against the higher one
    inks: set[int] = field(default_factory=set)

    @property
    def size(self) -> float:
        return max(self.w, self.h)

    @property
    def scrap(self) -> bool:
        """One short stroke: too little to say anything without the remark it hangs on."""
        return self.ratio <= 1.45 and self.area <= (15 if self.n == 1 else 6)


def sort_marks(marked_path, sheet: int, marks: Sequence[dict[str, Any]], clean_path=None, clean_sheet: int | None = None, registration: Registration | None = None,
               clean_text: SheetText | None = None) -> list[dict[str, Any]]:
    """The group of the marks that are asked for (`ask`) and a small picture of each. `marks` holds all marks of the sheet, because
    a stroke may belong to a remark beside it: uid, rect, parts, colour, kind, ask."""
    raster = load_raster(marked_path, sheet)
    reg = registration if registration is not None and registration.ok and clean_path is not None and clean_sheet else None
    expected, boxes = None, np.empty((0, 4))
    if reg is not None:
        clean = load_raster(clean_path, clean_sheet)
        expected = _warp(print_gray(clean), clean, raster, reg._m(), raster.rgb.shape[:2])
        if clean_text is not None:
            b = np.array([pdfgeo.quad_bbox(c.quad) for c in clean_text.chars if c.c.strip()], np.float64).reshape(-1, 4)
            boxes = np.hstack([reg.map_points(b[:, :2]), reg.map_points(b[:, 2:])]) if len(b) else boxes
    looks = _measure(raster, marks, expected, boxes)
    groups = _groups(looks, raster.bilevel, expected is not None)
    return [{"uid": m["uid"], "group": groups[m["uid"]], "thumb": _thumb(raster, m["rect"])} for m in marks if m.get("ask", True)]


def _measure(raster: Raster, marks: Sequence[dict[str, Any]], expected: np.ndarray | None, boxes: np.ndarray) -> list[_Look]:
    s, gray = raster.px_per_pt, raster.gray()
    h, w = gray.shape
    empty = np.zeros((h, w), np.uint8)
    column = _columns(raster, boxes)[0] if len(boxes) else empty
    red, other, chroma = (empty, empty, empty) if raster.bilevel else _coloured(raster)
    grey = _added(raster, expected, column, red | other, chroma) if expected is not None else empty if raster.bilevel else _pale(raster, red | other, chroma)
    drawn = red | other | grey
    ink = (gray < (128 if raster.bilevel else 205)).astype(np.uint8)
    run = max(3, round(RULE * s))
    across, down = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, run), np.uint8)), cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((run, 1), np.uint8))
    ruled = cv2.dilate(across | down, np.ones((3, 3), np.uint8))
    print_ = (gray < (128 if raster.bilevel else 110)).astype(np.uint8) & (1 - drawn)
    distance = cv2.distanceTransform(1 - print_, cv2.DIST_L2, 3) / s
    _, label, stats, _ = cv2.connectedComponentsWithStats(ink)

    def pixels(r: Rect) -> tuple[int, int, int, int]:
        p = _affine(raster.from_canon, np.array([[r[0], r[1]], [r[2], r[3]]]))
        return max(0, int(p[0, 0])), max(0, int(p[0, 1])), min(w, math.ceil(p[1, 0]) + 1), min(h, math.ceil(p[1, 1]) + 1)

    out = []
    for m in marks:
        k = _Look(m["uid"], m["rect"], m["kind"], m["colour"] == "red", m["rect"][2] - m["rect"][0], m["rect"][3] - m["rect"][1])
        out.append(k)
        x0, y0, x1, y1 = pixels(m["rect"])
        mask = np.zeros((max(0, y1 - y0), max(0, x1 - x0)), np.uint8)
        for p in m["parts"] or [m["rect"]]:
            a0, b0, a1, b1 = pixels(p)
            a0, b0, a1, b1 = max(a0, x0), max(b0, y0), min(a1, x1), min(b1, y1)
            if a1 > a0 and b1 > b0:
                mask[b0 - y0: b1 - y0, a0 - x0: a1 - x0] = drawn[b0:b1, a0:a1]
        on = mask > 0
        area = int(on.sum())
        if not area:
            continue
        cut = lambda a: a[y0:y1, x0:x1][on]  # noqa: E731, B023
        k.area, k.grey, k.coloured = area / s / s, float(np.percentile(cut(gray), 30)), float((cut(red) | cut(other)).mean())
        d = cut(distance)
        k.at_print, k.from_print = float((d < NEAR_PRINT).mean()), float(np.median(d))
        k.in_column, k.ruled = float(cut(column).mean()), float(cut(ruled).mean())
        n, _, st, _ = cv2.connectedComponentsWithStats(cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))))
        k.n = int((st[1:, 4] >= 10).sum())
        contours, _ = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
        length = sum(cv2.arcLength(c, True) for c in contours) / 2 / s
        k.ratio, k.thick = length / max(0.1, math.hypot(k.w, k.h)), k.area / max(0.1, length)
        ys, xs = np.nonzero(on)
        if area > 4:
            e = np.linalg.eigvalsh(np.cov(np.vstack([xs, ys]).astype(np.float64)))
            k.slim = math.sqrt(max(e[1], 1e-6) / max(e[0], 1e-6))
        k.arms = _arms(xs, ys)
        ids, count = np.unique(cut(label), return_counts=True)
        ids, count = ids[ids > 0], count[ids > 0]
        if len(ids):
            k.inks = {int(i) for i, c in zip(ids, count) if c >= max(6, 0.15 * area)}
            big = int(ids[count.argmax()])
            bx, by, bw, bh, _ = (int(v) for v in stats[big])
            win = label[by: by + bh, bx: bx + bw] == big
            k.whole, k.ink_size = area / max(1, int(win.sum())), max(bw, bh) / s
            k.ink_ruled = float(ruled[by: by + bh, bx: bx + bw][win].mean())
            k.ink_h, k.ink_v = bool(across[by: by + bh, bx: bx + bw][win].any()), bool(down[by: by + bh, bx: bx + bw][win].any())
    return out


def _arms(xs: np.ndarray, ys: np.ndarray) -> float:
    low = ys.max()
    foot = xs[ys >= low - 1].mean()
    left, right = ys[xs <= foot - 1], ys[xs >= foot + 1]
    return 0.0 if not len(left) or not len(right) else float(min(low - left.min(), low - right.min()) / max(1, low - ys.min()))


def _gap(a: Rect, b: Rect) -> float:
    return math.hypot(max(a[0] - b[2], b[0] - a[2], 0), max(a[1] - b[3], b[1] - a[3], 0))


def _groups(looks: list[_Look], bilevel: bool, compared: bool) -> dict[int, str]:
    out: dict[int, str] = {}
    for k in looks:
        out[k.uid] = "rest"
        if k.red or not k.area or k.kind in ("stamp", "crossed_out"):
            continue
        if _is_frame(k, bilevel):
            out[k.uid] = "frame"
        elif not bilevel and k.size <= RULE and k.at_print >= (0.8 if compared else 0.6):
            out[k.uid] = "print"
        elif not bilevel and k.coloured < 0.15 and (k.size <= 13 and k.grey >= 160 and k.thick < 1.4 or k.thick >= 1.4 and k.area <= 60 and k.in_column < 0.1):
            out[k.uid] = "trace"
        elif k.n == 1 and k.size <= 8.5 and k.coloured < 0.15 and k.ratio <= 1.62:
            alone = all(_gap(k.rect, o.rect) >= 5 for o in looks if o is not k and not o.red and o.size < 40 and not (o.n == 1 and o.size <= 8.5 and _gap(k.rect, o.rect) >= 4.5))
            hook = k.arms >= 0.75 and k.h >= 3.5  # both arms equally high: a sign that something is to be put in here
            out[k.uid] = "check" if alone and not hook and k.whole >= 0.8 and k.from_print <= 14 else "small"
        elif k.size <= 13 and k.n <= 2 and k.ratio <= 1.62 and k.coloured < 0.15:
            out[k.uid] = "small"
    kept = [k for k in looks if (k.red or out[k.uid] == "rest") and k.kind not in ("stamp", "crossed_out")]
    for k in looks:  # a stroke that hangs together with a larger remark, which stays in the list
        if out[k.uid] in ("small", "rest", "trace", "check") and k.scrap and not k.red and any(o is not k and _belongs(k, o) for o in kept):
            out[k.uid] = "piece"
    return out


def _is_frame(k: _Look, bilevel: bool) -> bool:
    """Crop marks and register marks: small figures of straight lines outside the text. Also a line left by the scanner."""
    if not bilevel and k.slim >= 70 and (k.coloured >= 0.15 and k.h <= 8 and k.ruled >= 0.7 or k.in_column < 0.1 and k.h <= 3.5 and k.ruled >= 0.95 and k.grey >= 165):
        return True
    return k.in_column < 0.1 and k.ink_size <= FRAME and k.ink_ruled >= 0.5 and (k.ink_h and k.ink_v or (k.ink_h or k.ink_v) and (k.at_print >= 0.65 or k.whole <= 0.5))


def _belongs(k: _Look, o: _Look) -> bool:
    if o.area < 1.5 * k.area:
        return False
    a, b = k.rect, o.rect
    if o.kind == "remark" and b[0] - 1.5 <= a[0] and b[1] - 1.5 <= a[1] and b[2] + 1.5 >= a[2] and b[3] + 1.5 >= a[3]:
        return True
    return bool(k.inks & o.inks) and _gap(a, b) <= 14


def _thumb(raster: Raster, rect: Rect) -> str:
    """The mark with its surroundings, as a small JPEG."""
    tw, th = THUMB
    cx, cy = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
    k = max((rect[2] - rect[0] + 24) / tw, (rect[3] - rect[1] + 18) / th, CONTEXT)
    p = _affine(raster.from_canon, np.array([[cx - k * tw / 2, cy - k * th / 2], [cx + k * tw / 2, cy + k * th / 2]]))
    x0, y0, x1, y1 = (round(float(v)) for v in p.reshape(-1))
    h, w = raster.rgb.shape[:2]
    pad = (max(0, -y0), max(0, y1 - h), max(0, -x0), max(0, x1 - w))
    win = raster.rgb[max(0, y0): min(h, y1), max(0, x0): min(w, x1)]
    win = cv2.copyMakeBorder(win, *pad, cv2.BORDER_CONSTANT, value=(214, 211, 203))
    img = cv2.resize(win, (tw, th), interpolation=cv2.INTER_AREA if win.shape[1] > tw else cv2.INTER_CUBIC)
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2RGB)
    a, b = (int(tw / 2 + (v - cx) / k) for v in (rect[0], rect[2])), (int(th / 2 + (v - cy) / k) for v in (rect[1], rect[3]))
    (ax, bx), (ay, by) = a, b
    cv2.rectangle(img, (ax - 4, ay - 4), (bx + 4, by + 4), (31, 84, 156), 1)
    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(img, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 82])
    return base64.b64encode(buf.tobytes()).decode() if ok else ""
