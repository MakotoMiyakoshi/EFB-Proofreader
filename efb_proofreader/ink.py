"""The editor's marks: handwriting on scanned sheets, and annotations in PDFs that carry real ones.

`detect_marks` returns one mark per remark, not per stroke. A remark usually consists of a note in the margin or
between the lines, a leader line, and a small sign at the word that is meant (an underline, a hook, a circle). The
strokes are found by colour (red, and any other coloured pen) and, for pencil, by comparing the scan with the
registered clean print: what is on the paper but not in the print was added by hand. They are then joined in the order
in which a reader would: strokes that touch, leader lines to the note at their end, characters of one note, and
finally signs without a note of their own to the note standing in the same line.

When in doubt the module reports a mark too much rather than one too few, with a low confidence.

Coordinates are canonical points of the marked sheet, except `near`, which refers to the clean sheet.
"""

from __future__ import annotations

import math
import re
from collections import deque
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

import cv2
import numpy as np

from . import pdfgeo
from .model import Char, Leaf, Line, SheetText
from .pdfgeo import Quad, Rect
from .registration import PX, Raster, Registration, _affine, _warp, load_raster, open_pdf, page_chars, print_gray

# distances in pt
TOUCH = 2.2  # strokes of one sign
NOTE_GAP = 5.5  # strokes and characters of one note
NOTE_GAP_MARGIN = 8.0  # the same outside the text columns, where people write larger
LEADER_REACH = 13.0  # from the end of a leader line to its note, often with a brace in between
SIDE_REACH = 16.0  # from the side of a brace or line to a note in the margin
SIGN_LINES = 24.0  # a sign belongs to a note at most a line and a half above or below
SIGN_NEAR = 42.0
LEADER_LENGTH = 26.0
MIN_SIZE = 2.6
TICK_SIZE = 11.0


@dataclass
class Mark:
    rect: Rect
    parts: list[Rect]
    colour: str  # red | pencil | other
    kind: str = "remark"  # remark | tick (small pencil check mark) | crossed_out (whole leaf) | stamp
    tip: tuple[float, float] | None = None  # where the remark points to, marked sheet
    near: list[Quad] | None = None  # printed words that are probably meant, clean sheet
    near_text: str = ""
    confidence: float = 0.0
    side: str | None = None  # left | right | single
    sheet: int | None = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Mark":
        d = dict(d)
        d["tip"] = tuple(d["tip"]) if d.get("tip") else None
        return cls(**d)


# ---------------------------------------------------------------------------------------------- strokes


@dataclass
class _Stroke:
    """A connected piece of handwriting. Lengths in pt, positions in pixels of the marked raster."""

    box: tuple[int, int, int, int]  # x0, y0, x1, y1 px
    pts: np.ndarray  # contour points, px
    area: int
    length: float  # of the drawn line
    red: float  # shares of the pixels
    other: float
    grey: float  # mean grey value of the uncoloured pixels
    ends: np.ndarray | None = None  # 2 x 2 px, the two ends of a leader line
    line: bool = False
    ring: bool = False  # a leader line that starts at a ring drawn in the same stroke; ends[0] is at the ring
    pieces: list[tuple[int, int, int, int]] | None = None  # boxes, when the stroke was put together again
    target_ring: bool = False  # the ring is drawn around the printed word, not around the note

    def tick_like(self, s: float) -> bool:
        return self.red + self.other < 0.3 and max(self.size(s)) <= 7.5 and self.length < 1.7 * math.hypot(*self.size(s))

    def size(self, s: float) -> tuple[float, float]:
        return (self.box[2] - self.box[0]) / s, (self.box[3] - self.box[1]) / s


def _coloured(raster: Raster) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Masks of red ink and of other coloured ink, and the spread between the colour channels."""
    r, g, b = cv2.split(raster.rgb)
    hi, lo = cv2.max(cv2.max(r, g), b), cv2.min(cv2.min(r, g), b)
    chroma = cv2.subtract(hi, lo)
    redness = cv2.subtract(r, cv2.max(g, b))
    out = []
    s = raster.px_per_pt
    # a pale stroke or stamp has no strong pixels; it counts by its size (print edges are coloured too, but tiny)
    for strong, weak, size, area in ((redness > 45, redness > 22, 3.0, 20), ((chroma > 60) & (redness < 15), (chroma > 32) & (redness < 15), 5.0, 150)):
        n, lab, st, _ = cv2.connectedComponentsWithStats(weak.astype(np.uint8), connectivity=8)
        core = np.bincount(lab[strong], minlength=n)
        keep = (core >= 6) | ((np.maximum(st[:, 2], st[:, 3]) >= size * s) & (st[:, 4] >= area))
        keep[0] = False
        out.append(keep[lab].astype(np.uint8))
    return out[0], out[1], chroma


def _added(raster: Raster, expected: np.ndarray, column: np.ndarray, coloured: np.ndarray, chroma: np.ndarray) -> np.ndarray:
    """Uncoloured strokes on the scan that are not in the print.

    Around the text columns the print is known to a fraction of a point. In the margins (crop marks, file name and
    time of the print-out) paper stretch is larger and the wording may differ, so more is left out there.
    """
    gray = raster.gray()
    s = raster.px_per_pt
    k = lambda pt: np.ones((2 * round(pt * s / 2) + 1,) * 2, np.uint8)  # noqa: E731
    print_ = (expected < 245).astype(np.uint8)
    known = np.where(column > 0, cv2.dilate(print_, k(1.7)), cv2.dilate(print_, k(7.5)))
    dark = (gray < (128 if raster.bilevel else 226)) & (known == 0) & (chroma < 45)
    if not raster.bilevel:
        dark &= cv2.dilate(coloured, np.ones((5, 5), np.uint8)) == 0
    dark = dark.astype(np.uint8)
    n, lab, st, _ = cv2.connectedComponentsWithStats(dark)
    core = np.bincount(lab[gray < 200], minlength=n)
    keep = (st[:, 4] >= 9) & (core >= 4) & (np.maximum(st[:, 2], st[:, 3]) >= 4)
    keep[0] = False
    return keep[lab].astype(np.uint8)


def _pale(raster: Raster, coloured: np.ndarray, chroma: np.ndarray) -> np.ndarray:
    """Pencil on a sheet without a clean print: grey strokes that never get as dark as print. Only a hint."""
    gray = raster.gray()
    s = raster.px_per_pt
    near = np.ones((2 * round(0.8 * s) + 1,) * 2, np.uint8)
    pale = ((gray < 215) & (chroma < 45) & (cv2.dilate((gray < 90).astype(np.uint8), near) == 0) & (cv2.dilate(coloured, near) == 0)).astype(np.uint8)
    n, lab, st, _ = cv2.connectedComponentsWithStats(pale, connectivity=8)
    w, h = st[:, 2] / s, st[:, 3] / s
    keep = (np.maximum(w, h) >= 4) & (np.minimum(w, h) >= 1.5) & (st[:, 4] < 0.5 * st[:, 2] * st[:, 3])
    keep[0] = False
    return keep[lab].astype(np.uint8)


def _strokes(raster: Raster, red: np.ndarray, other: np.ndarray, grey: np.ndarray) -> list[_Stroke]:
    s = raster.px_per_pt
    gray = raster.gray()
    union = red | other | grey
    joined = cv2.morphologyEx(union, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    n, lab, st, _ = cv2.connectedComponentsWithStats(joined)
    h, w = union.shape
    out = []
    for i in range(1, n):
        x, y, bw, bh, _ = st[i]
        win = lab[y: y + bh, x: x + bw] == i
        ink = win & (union[y: y + bh, x: x + bw] > 0)
        area = int(ink.sum())
        r = int((ink & (red[y: y + bh, x: x + bw] > 0)).sum())
        o = int((ink & (other[y: y + bh, x: x + bw] > 0)).sum())
        size = max(bw, bh) / s
        if size < (1.8 if r + o > area / 2 else 1.5) or area < 10:
            continue
        if min(x, y, w - x - bw, h - y - bh) <= 3 and r + o == 0:  # shadow of the paper edge
            continue
        contours, _ = cv2.findContours(win.astype(np.uint8), cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
        length = sum(cv2.arcLength(c, True) for c in contours) / 2 / s
        pts = np.vstack([c.reshape(-1, 2) for c in contours])
        pts = pts[:: max(1, len(pts) // 400)] + [x, y]
        g = gray[y: y + bh, x: x + bw][ink & (red[y: y + bh, x: x + bw] == 0)]
        sk = _Stroke((x, y, x + bw, y + bh), pts.astype(np.float32), area, length, r / area, o / area, float(np.percentile(g, 30)) if len(g) else 255.0)
        if math.hypot(bw, bh) / s >= LEADER_LENGTH:
            _as_leader(sk, win, s)
        out.append(sk)
    return out


def _as_leader(sk: _Stroke, win: np.ndarray, s: float) -> None:
    """Recognise a leader line, also one drawn twice (pencil and pen) or one that starts at a ring around the note."""
    k = 2 * round(0.9 * s) + 1
    solid = cv2.copyMakeBorder(win.astype(np.uint8), k, k, k, k, cv2.BORDER_CONSTANT)
    solid = cv2.morphologyEx(solid, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))[k:-k, k:-k]
    contours, tree = cv2.findContours(solid, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    outer = sum(cv2.arcLength(c, True) for c, t in zip(contours, tree[0]) if t[3] < 0) / 2 / s
    holes = [c for c, t in zip(contours, tree[0]) if t[3] >= 0 and cv2.contourArea(c) > 55 * s * s]
    h, w = win.shape
    diag = math.hypot(w, h) / s
    width = float(solid.sum()) / (s * s) / max(1.0, outer)
    if not holes and width > min(4.5, max(2.8, 0.07 * diag)):  # characters that touch, or a highlighter, not a pen line
        return
    if not holes:
        if outer < 1.75 * diag:
            sk.line = True
            sk.ends = _line_ends(win) + [sk.box[0], sk.box[1]]
        return
    hole = max(holes, key=cv2.contourArea)
    x, y, bw, bh = cv2.boundingRect(hole)
    if min(bw, bh) < 8 * s or cv2.contourArea(hole) < 0.5 * bw * bh:  # the gap between two strokes along each other
        if outer < 1.75 * diag:
            sk.line = True
            sk.ends = _line_ends(solid > 0) + [sk.box[0], sk.box[1]]
        return
    rest = max(x, y, w - x - bw, h - y - bh) / s
    if rest < 14 or outer > 2.6 * diag:
        return
    c = hole.reshape(-1, 2)
    ys, xs = np.nonzero(win)
    d = np.abs(xs - (x + bw / 2)) + np.abs(ys - (y + bh / 2))
    start = np.argmin(np.abs(xs - c[0, 0]) + np.abs(ys - c[0, 1]))
    tip = np.argmax(d)
    sk.line = sk.ring = True
    sk.ends = np.array([[xs[start], ys[start]], [xs[tip], ys[tip]]], np.float64) + [sk.box[0], sk.box[1]]


def _line_ends(win: np.ndarray) -> np.ndarray:
    """The two points of a line-like shape that are farthest apart when walking along the ink."""
    f = 2
    small = cv2.resize(win.astype(np.uint8), None, fx=1 / f, fy=1 / f, interpolation=cv2.INTER_AREA) if min(win.shape) > 3 else win[::f, ::f].astype(np.uint8)
    small = cv2.dilate(win.astype(np.uint8), np.ones((2, 2), np.uint8))[::f, ::f] if small.size else small
    h, w = small.shape
    grid = np.zeros((h + 2, w + 2), bool)
    grid[1:-1, 1:-1] = small > 0
    cells = np.argwhere(grid)
    if len(cells) < 2:
        ys, xs = np.nonzero(win)
        return np.array([[xs.min(), ys.min()], [xs.max(), ys.max()]], np.float64)

    def farthest(start):
        seen = grid.copy()
        seen[start] = False
        q = deque([start])
        last = start
        while q:
            last = y, x = q.popleft()
            for a, b in ((y, x + 1), (y, x - 1), (y + 1, x), (y - 1, x), (y + 1, x + 1), (y - 1, x - 1), (y + 1, x - 1), (y - 1, x + 1)):
                if seen[a, b]:
                    seen[a, b] = False
                    q.append((a, b))
        return last

    a = farthest(tuple(cells[0]))
    b = farthest(a)
    return np.array([[(a[1] - 1) * f, (a[0] - 1) * f], [(b[1] - 1) * f, (b[0] - 1) * f]], np.float64)


# ---------------------------------------------------------------------------------------------- joining strokes to remarks


def _axis(sk: _Stroke) -> np.ndarray:
    """The two ends of a simple stroke, px."""
    if sk.ends is not None:
        return sk.ends
    c = sk.pts - sk.pts.mean(0)
    u = np.linalg.svd(c.T @ c)[0][:, 0]
    t = c @ u
    return np.array([sk.pts[int(np.argmin(t))], sk.pts[int(np.argmax(t))]], np.float64)


def _heading(sk: _Stroke, end: np.ndarray, s: float) -> np.ndarray:
    """Unit direction in which the stroke leaves at this end, from its last 15 pt."""
    d = np.hypot(*(sk.pts - end).T)
    k = (d > 3 * s) & (d < 15 * s)
    v = end - (sk.pts[k].mean(0) if k.any() else sk.pts.mean(0))
    return v / max(1e-6, float(np.hypot(*v)))


def _mend(strokes: list[_Stroke], s: float) -> list[_Stroke]:
    """Put pieces of one drawn line together again: print under the pen interrupts the colour."""
    strokes = list(strokes)
    while True:
        plain = [i for i, k in enumerate(strokes) if not k.ring and (k.line or (max(k.size(s)) >= 5 and k.length < 1.35 * math.hypot(*k.size(s)) and k.area / (s * s) < 3.5 * k.length))]
        ends = {i: _axis(strokes[i]) for i in plain}
        best = None
        for n, i in enumerate(plain):
            for j in plain[n + 1:]:
                a, b = strokes[i], strokes[j]
                if not (a.line or b.line) or (a.red + a.other > 0.3) != (b.red + b.other > 0.3):
                    continue
                room = min(40.0, max(4.0, 0.2 * (a.length + b.length))) * s
                if max(_box_gap(a.box, b.box)) > room:
                    continue
                for e in (0, 1):
                    for f in (0, 1):
                        v = ends[j][f] - ends[i][e]
                        gap = float(np.hypot(*v))
                        if gap > room or (best is not None and gap >= best[0]):
                            continue
                        ha, hb = _heading(a, ends[i][e], s), _heading(b, ends[j][f], s)
                        if float(ha @ -hb) < 0.96:  # 16 degrees
                            continue
                        side = abs(ha[0] * v[1] - ha[1] * v[0])
                        if side <= max(2.0 * s, 0.2 * gap) and float(ha @ v) > -4.0 * s:
                            best = (gap, i, j, e, f)
        if best is None:
            return strokes
        _, i, j, e, f = best
        a, b = strokes[i], strokes[j]
        area = a.area + b.area
        c = _Stroke(_union_box([a.box, b.box]), np.vstack([a.pts, b.pts]), area, a.length + b.length, (a.red * a.area + b.red * b.area) / area, (a.other * a.area + b.other * b.area) / area,
                    min(a.grey, b.grey), np.array([ends[i][1 - e], ends[j][1 - f]], np.float64), pieces=(a.pieces or [a.box]) + (b.pieces or [b.box]))
        c.line = math.hypot(*c.size(s)) >= LEADER_LENGTH
        strokes = [k for n, k in enumerate(strokes) if n not in (i, j)] + [c]


class _Groups:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def root(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def join(self, i: int, j: int) -> None:
        a, b = self.root(i), self.root(j)
        if a != b:
            self.parent[max(a, b)] = min(a, b)

    def members(self) -> dict[int, list[int]]:
        out: dict[int, list[int]] = {}
        for i in range(len(self.parent)):
            out.setdefault(self.root(i), []).append(i)
        return out


def _box_gap(a, b) -> tuple[float, float]:
    return max(0.0, max(a[0], b[0]) - min(a[2], b[2])), max(0.0, max(a[1], b[1]) - min(a[3], b[3]))


def _distance(a: np.ndarray, b: np.ndarray) -> float:
    d = a[:, None, :] - b[None, :, :]
    return float(np.sqrt((d * d).sum(-1).min()))


def _union_box(boxes) -> tuple[int, int, int, int]:
    b = np.array(boxes)
    return int(b[:, 0].min()), int(b[:, 1].min()), int(b[:, 2].max()), int(b[:, 3].max())


def _join_strokes(strokes: list[_Stroke], s: float, column: np.ndarray, leaves: list[Rect]) -> list[list[int]]:
    """Groups of stroke indexes, one group per remark."""
    n = len(strokes)
    g = _Groups(n)
    lines = [i for i in range(n) if strokes[i].line]
    gaps: dict[tuple[int, int], float] = {}
    for i in range(n):
        for j in range(i + 1, n):
            if max(_box_gap(strokes[i].box, strokes[j].box)) <= NOTE_GAP_MARGIN * s:
                d = _distance(strokes[i].pts, strokes[j].pts) / s
                if d <= NOTE_GAP_MARGIN:
                    gaps[i, j] = d

    def outside(box) -> bool:
        return not column[min(column.shape[0] - 1, (box[1] + box[3]) // 2), min(column.shape[1] - 1, (box[0] + box[2]) // 2)]

    def box_of(ks) -> tuple[int, int, int, int]:
        return _union_box([strokes[k].box for k in ks])

    # 1. strokes of one sign
    for (i, j), d in gaps.items():
        if d <= TOUCH and not strokes[i].line and not strokes[j].line:
            g.join(i, j)

    # Is a stroke part of some writing? Judged on everything that stands together, before leader lines divide it.
    def note_gap(i: int, j: int) -> float:
        a, b = strokes[i], strokes[j]
        if a.tick_like(s) and b.tick_like(s) and _box_gap(a.box, b.box)[1] > 2.0 * s:  # check marks at successive lines
            return 0.0
        return NOTE_GAP_MARGIN if outside(strokes[i].box) and outside(strokes[j].box) else NOTE_GAP

    whole = _Groups(n)
    for (i, j), d in gaps.items():
        if d <= note_gap(i, j) and not strokes[i].line and not strokes[j].line:
            whole.join(i, j)
    written = {r: _writing([strokes[k] for k in ks], s) for r, ks in whole.members().items()}

    # 2. leader lines: to the note at one end, and to a sign at the other
    signs = {r: ks for r, ks in g.members().items() if not strokes[ks[0]].line}
    leaders: dict[int, set[int]] = {}
    for i in lines:
        sk = strokes[i]
        x, y = (int(v) for v in sk.ends[0])
        in_text = sk.ring and not outside((x, y, x, y))
        near = (0.0, -1, 0) if sk.ring else None  # a ring is the note itself, unless a note stands at the other end
        at_end: dict[int, tuple[float, float]] = {}
        for r, ks in signs.items():
            b = box_of(ks)
            if max(_box_gap(b, sk.box)) > SIDE_REACH * s:
                continue
            pts = np.vstack([strokes[k].pts for k in ks])
            d = tuple(_distance(pts, sk.ends[e: e + 1].astype(np.float32)) / s for e in (0, 1))
            at_end[r] = d
            note, out = written[whole.root(ks[0])], outside(b)
            cost = min(d) if min(d) <= LEADER_REACH else None
            if note and out:  # a brace, or a line that starts beside the note
                side = _distance(pts, sk.pts) / s
                if side <= SIDE_REACH:
                    cost = min(side + 2.0, cost if cost is not None else math.inf)
            beside = note and out and _distance(pts, sk.pts) / s <= NOTE_GAP
            if cost is None or (sk.ring and not (in_text and note and (beside or d[1] <= LEADER_REACH and d[1] < d[0]))):
                continue
            cost += (0.0 if note else 20.0) - 4.0 * out  # a sign is the start of the line only if no note is
            if near is None or cost < near[0] or near[1] < 0:
                near = (cost, r, int(d[1] < d[0]))
        for r, d in at_end.items():
            if near is None:
                if min(d) <= NOTE_GAP:
                    g.join(i, signs[r][0])
            elif r != near[1]:
                b = box_of(signs[r])
                note = written[whole.root(signs[r][0])]
                if d[1 - near[2]] <= (3.5 if note else NOTE_GAP) and not outside(b):
                    g.join(i, signs[r][0])
        if near is not None and near[1] >= 0:
            sk.target_ring = sk.ring
            g.join(i, signs[near[1]][0])
    for i in lines:
        leaders.setdefault(g.root(i), set()).add(i)

    # 3. characters of one note, nearest first; two notes that each have a leader stay apart
    for (i, j), d in sorted(gaps.items(), key=lambda x: x[1]):
        a, b = g.root(i), g.root(j)
        if a == b or strokes[i].line or strokes[j].line:
            continue
        if d > note_gap(i, j):
            continue
        la, lb = leaders.get(a, set()), leaders.get(b, set())
        if la and lb and d > 1.0 and (strokes[i].red + strokes[i].other > 0.3) == (strokes[j].red + strokes[j].other > 0.3):
            continue  # (a pencil draft and its copy in red are one remark)
        g.join(i, j)
        leaders[g.root(i)] = la | lb

    # 4. a line without a note belongs to whatever it touches, or to the leader that ends beside it
    def meets(i: int, j: int) -> bool:
        return any(a.line and _distance(b.pts, a.ends[e: e + 1].astype(np.float32)) <= NOTE_GAP * s
                   for a, b in ((strokes[i], strokes[j]), (strokes[j], strokes[i])) for e in (0, 1))

    for (i, j), d in sorted(gaps.items(), key=lambda x: x[1]):
        if g.root(i) == g.root(j) or not (strokes[i].line or strokes[j].line) or not (d <= TOUCH or (strokes[i].line and strokes[j].line and d <= NOTE_GAP and meets(i, j))):
            continue
        members = g.members()
        for a, b in ((i, j), (j, i)):
            if strokes[a].line and not strokes[a].ring and not any(written[whole.root(k)] for k in members[g.root(a)] if not strokes[k].line):
                g.join(a, b)
                break

    # 5. a ring around something belongs to it
    members = g.members()
    for i, sk in enumerate(strokes):
        w, h = sk.size(s)
        if min(w, h) < 9 or (sk.line and not sk.ring):
            continue
        x0, y0, x1, y1 = sk.box
        for ks in members.values():
            if g.root(ks[0]) == g.root(i):
                continue
            b = box_of(ks)
            cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
            if x0 < cx < x1 and y0 < cy < y1 and (b[2] - b[0]) * (b[3] - b[1]) < 1.2 * (x1 - x0) * (y1 - y0):
                g.join(i, ks[0])

    # 6. underlines and hooks without a note: to a note without a leader in the same line, or close by
    members = g.members()
    colour = {r: max(strokes[k].red + strokes[k].other for k in ks) > 0.3 for r, ks in members.items()}
    has_line = {r: any(strokes[k].line for k in ks) for r, ks in members.items()}
    notes = {r: box_of(ks) for r, ks in members.items() if colour[r] and _writing([strokes[k] for k in ks], s)}
    for r, ks in members.items():
        if r in notes or has_line[r] or not colour[r]:
            continue
        b = box_of(ks)
        w, h = (b[2] - b[0]) / s, (b[3] - b[1]) / s
        if h > 9 or w > 90:
            continue
        best = None
        for q, nb in notes.items():
            gx, gy = (v / s for v in _box_gap(b, nb))
            close = math.hypot(gx, gy) <= (SIGN_NEAR if not has_line[q] else NOTE_GAP_MARGIN)
            if close or (not has_line[q] and gy <= SIGN_LINES and gx <= 330 and _nearest(b, leaves) == _nearest(nb, leaves)):
                cost = gx + 3.0 * gy
                if best is None or cost < best[0]:
                    best = (cost, q)
        if best is not None:
            g.join(ks[0], members[best[1]][0])
    return list(g.members().values())


def _writing(ks: list[_Stroke], s: float) -> bool:
    """Is this a note (characters, a ring) and not just a plain sign?"""
    if any(_is_note(k, s) or k.ring for k in ks):
        return True
    ks = [k for k in ks if not k.line]
    if len(ks) < 2:
        return False
    b = _union_box([k.box for k in ks])
    w, h = (b[2] - b[0]) / s, (b[3] - b[1]) / s
    return min(w, h) >= 5.0 and sum(k.length for k in ks) > (1.0 if len(ks) > 2 else 1.2) * math.hypot(w, h)


def _is_note(sk: _Stroke, s: float) -> bool:
    """Writing or a drawn ring, as opposed to a single plain stroke."""
    w, h = sk.size(s)
    return min(w, h) >= 5.5 and sk.length > 1.9 * math.hypot(w, h) and not sk.line


def _nearest(box, leaves: list[Rect]) -> int:
    """Text column that a box belongs to; a note in the gutter goes with the nearer one."""
    return min(range(len(leaves)), key=lambda i: _box_gap(box, leaves[i])[0], default=0)


# ---------------------------------------------------------------------------------------------- whole-sheet features


def _columns(raster: Raster, text_boxes: np.ndarray) -> tuple[np.ndarray, list[Rect]]:
    """Mask of the text columns on the marked raster (1 inside) and their boxes in pixels, from the printed characters."""
    s = raster.px_per_pt
    h, w = raster.rgb.shape[:2]
    out = np.zeros((h, w), np.uint8)
    leaves: list[Rect] = []
    if not len(text_boxes):
        return out, leaves
    px = np.hstack([_affine(raster.from_canon, text_boxes[:, :2]), _affine(raster.from_canon, text_boxes[:, 2:])])
    px = np.hstack([np.minimum(px[:, :2], px[:, 2:]), np.maximum(px[:, :2], px[:, 2:])])
    body = px[(px[:, 1] > 0.09 * h) & (px[:, 3] < 0.91 * h)]
    centre = (body[:, 0] + body[:, 2]) / 2
    for part in (body[centre < w / 2], body[centre >= w / 2]):
        if len(part):
            x0, y0 = part[:, :2].min(0) - 3 * s
            x1, y1 = part[:, 2:].max(0) + 3 * s
            out[max(0, int(y0)): int(y1), max(0, int(x0)): int(x1)] = 1
            leaves.append([float(x0), float(y0), float(x1), float(y1)])
    return out, leaves


def _crossed_out(strokes: list[_Stroke], s: float, width_px: int, height_px: int) -> list[list[int]]:
    """Long slanting lines through a leaf, one group of strokes for each leaf."""
    sides: dict[bool, list[int]] = {}
    for i, sk in enumerate(strokes):
        w, h = sk.size(s)
        if sk.line and not sk.ring and h > 0.35 * height_px / s and w > 60 and 0.15 < w / h < 3 and sk.length < 1.5 * math.hypot(w, h):
            if np.percentile(_off_line(sk.pts, sk.ends), 90) < 0.08 * math.hypot(w, h) * s:  # nearly straight
                sides.setdefault((sk.box[0] + sk.box[2]) / 2 >= width_px / 2, []).append(i)
    out = []
    for long in sides.values():
        group = set(long)
        for i in long:  # crumbs of the same line: on it, or just beyond its ends
            a, b = strokes[i].ends
            for k, o in enumerate(strokes):
                along = (o.pts - a) @ (b - a) / float((b - a) @ (b - a))
                if k not in group and not _is_note(o, s) and np.percentile(_off_line(o.pts, strokes[i].ends), 95) < 5 * s and -0.08 < along.min() and along.max() < 1.08:
                    group.add(k)
        out.append(sorted(group))
    return out


def _follow(raster: Raster, sk: _Stroke, reach: float = 9.0) -> list[tuple[int, int, int, int]]:
    """Boxes of the faint continuation of a long coloured stroke beyond its two ends, where the pen was lifted."""
    s = raster.px_per_pt
    h, w = raster.rgb.shape[:2]
    out = []
    if sk.red + sk.other < 0.3:
        return out
    channel = sk.red >= sk.other
    for e in (0, 1):
        at, u = sk.ends[e].astype(np.float64), _heading(sk, sk.ends[e], s)
        for _ in range(60):
            r = reach * s
            x0, y0, x1, y1 = (int(v) for v in (max(0, at[0] - r), max(0, at[1] - r), min(w, at[0] + r + 1), min(h, at[1] + r + 1)))
            win = raster.rgb[y0:y1, x0:x1].astype(np.int16)
            if win.size == 0:
                break
            faint = (win[..., 0] - win[..., 1:].max(2) if channel else win.max(2) - win.min(2)) > (8 if channel else 20)
            faint = cv2.morphologyEx(faint.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
            n, lab, st, _c = cv2.connectedComponentsWithStats(faint)
            ys, xs = np.nonzero(np.isin(lab, [k for k in range(1, n) if st[k, 4] >= 12]))
            v = np.column_stack([xs + x0, ys + y0]) - at
            ahead = v @ u
            k = (ahead > 1.0 * s) & (np.abs(u[0] * v[:, 1] - u[1] * v[:, 0]) < 0.35 * ahead + 0.5 * s) & (np.hypot(*v.T) <= r)
            if k.sum() < 12:
                break
            far = v[k][np.argsort(ahead[k])[-max(6, int(k.sum()) // 5):]].mean(0)
            if np.hypot(*far) < 1.5 * s:
                break
            p = v[k] + at
            out.append((int(p[:, 0].min()), int(p[:, 1].min()), int(p[:, 0].max()) + 1, int(p[:, 1].max()) + 1))
            at = at + far
            u = 0.5 * u + 0.5 * far / np.hypot(*far)
            u /= np.hypot(*u)
    return out


def _off_line(pts: np.ndarray, ends: np.ndarray) -> np.ndarray:
    """Distance of points from the straight line through the two ends."""
    d, q = ends[1] - ends[0], pts - ends[0]
    return np.abs(d[0] * q[:, 1] - d[1] * q[:, 0]) / max(1e-6, float(np.hypot(*d)))


def _stamps(strokes: list[_Stroke], union: np.ndarray, s: float) -> list[list[int]]:
    """Printed-looking blocks with a ruled frame."""
    out = []
    for i, sk in enumerate(strokes):
        w, h = sk.size(s)
        if min(w, h) < 40:
            continue
        x0, y0, x1, y1 = sk.box
        win = union[y0:y1, x0:x1]
        rows = cv2.morphologyEx(win, cv2.MORPH_OPEN, np.ones((1, max(3, int(0.6 * (x1 - x0)))), np.uint8)).any(1)
        cols = cv2.morphologyEx(win, cv2.MORPH_OPEN, np.ones((max(3, int(0.6 * (y1 - y0))), 1), np.uint8)).any(0)
        if rows.sum() >= 2 and cols.sum() >= 2:
            pad = 16 * s
            same = sk.red + sk.other > 0.5
            out.append([k for k, o in enumerate(strokes) if (o.red + o.other > 0.5) == same and max(_box_gap(o.box, sk.box)) <= (0 if same else pad) and not (o.line and k != i)])
    return out


# ---------------------------------------------------------------------------------------------- what a remark points at


class _Print:
    """Printed characters of the clean sheet, for naming the words next to a mark."""

    def __init__(self, chars: list[tuple[str, Rect]]):
        self.c = [c for c, _ in chars]
        self.b = np.array([b for _, b in chars], np.float64).reshape(-1, 4)
        self.mid = (self.b[:, :2] + self.b[:, 2:]) / 2 if len(chars) else np.zeros((0, 2))

    def word(self, i: int) -> list[int]:
        """The run of characters of the same class around character i, on its line."""
        b = self.b
        h = b[i, 3] - b[i, 1]
        row = np.nonzero(np.abs(self.mid[:, 1] - self.mid[i, 1]) < 0.45 * h)[0]
        row = row[np.argsort(b[row, 0])]
        k = int(np.nonzero(row == i)[0][0])
        cls = _char_class(self.c[i])
        a = z = k
        while a > 0 and k - a < 4 and b[row[a], 0] - b[row[a - 1], 2] < 0.35 * h and _char_class(self.c[row[a - 1]]) == cls:
            a -= 1
        while z < len(row) - 1 and z - k < 4 and b[row[z + 1], 0] - b[row[z], 2] < 0.35 * h and _char_class(self.c[row[z + 1]]) == cls:
            z += 1
        return [int(v) for v in row[a: z + 1]]

    def at_point(self, x: float, y: float, reach: float = 11.0) -> list[int]:
        if not len(self.b):
            return []
        dx = np.maximum(np.maximum(self.b[:, 0] - x, x - self.b[:, 2]), 0)
        dy = np.maximum(np.maximum(self.b[:, 1] - y, y - self.b[:, 3]), 0)
        d = np.hypot(dx, dy) + 0.05 * np.hypot(self.mid[:, 0] - x, self.mid[:, 1] - y)
        i = int(np.argmin(d))
        return self.word(i) if d[i] <= reach else []

    def at_end(self, pts: np.ndarray, tip: tuple[float, float], reach: float = 11.0) -> list[int]:
        """The word that the last bit of a leader line runs into, else the nearest one. pts: that bit of the line."""
        if not len(self.b):
            return []
        b = self.b
        hits = ((pts[:, None, 0] > b[None, :, 0]) & (pts[:, None, 0] < b[None, :, 2]) & (pts[:, None, 1] > b[None, :, 1] + 1) & (pts[:, None, 1] < b[None, :, 3] - 1)).sum(0)
        if hits.max() >= 2:
            near = -np.hypot(self.mid[:, 0] - tip[0], self.mid[:, 1] - tip[1])
            return self.word(int(np.lexsort((near, hits))[-1]))
        return self.at_point(*tip, reach)

    def under_sign(self, r: Rect) -> list[int]:
        """Characters above an underline or hook, or inside a ring."""
        if not len(self.b):
            return []
        x0, y0, x1, y1 = r
        over = np.minimum(self.b[:, 2], x1) - np.maximum(self.b[:, 0], x0) > 0.35 * np.minimum(self.b[:, 2] - self.b[:, 0], x1 - x0)
        if y1 - y0 > 7:
            hit = over & (self.mid[:, 1] > y0) & (self.mid[:, 1] < y1)
        else:
            gap = (y0 + y1) / 2 - self.b[:, 3]
            hit = over & (gap > -6) & (gap < 5)
        return [int(v) for v in np.nonzero(hit)[0]]

    def quads(self, idx: Sequence[int]) -> tuple[list[Quad], str]:
        """One quad per line for the given characters, with their text."""
        left = sorted(set(idx), key=lambda i: (self.mid[i, 1], self.b[i, 0]))
        lines: list[list[int]] = []
        for i in left:
            for ln in lines:
                if abs(self.mid[ln[0], 1] - self.mid[i, 1]) < 0.6 * (self.b[i, 3] - self.b[i, 1]) and any(
                        max(self.b[k, 0] - self.b[i, 2], self.b[i, 0] - self.b[k, 2]) < 1.5 * (self.b[i, 3] - self.b[i, 1]) for k in ln):
                    ln.append(i)
                    break
            else:
                lines.append([i])
        quads, texts = [], []
        for ln in lines:
            ln.sort(key=lambda i: self.b[i, 0])
            b = self.b[ln]
            quads.append(pdfgeo.rect_to_quad(pdfgeo.rounded([b[:, 0].min(), b[:, 1].min(), b[:, 2].max(), b[:, 3].max()], 2)))
            texts.append("".join(self.c[i] for i in ln))
        return quads, " / ".join(texts)


def _char_class(c: str) -> int:
    o = ord(c)
    if 0x3041 <= o <= 0x309F:
        return 1
    if 0x30A1 <= o <= 0x30FF:
        return 2
    if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or c in "々〆":
        return 3
    if c.isalnum():
        return 4
    return 5


# ---------------------------------------------------------------------------------------------- the public function


def detect_marks(marked_path, sheet: int, clean_path=None, clean_sheet: int | None = None, registration: Registration | None = None,
                 clean_text: SheetText | None = None) -> list[Mark]:
    """The editor's remarks on one scanned sheet, in reading order.

    Without a registered clean sheet only coloured ink can be told from print; pencil is then not looked for.
    """
    raster = load_raster(marked_path, sheet)
    if raster.kind != "scan":
        return []
    reg = registration if registration is not None and registration.ok and clean_path is not None and clean_sheet else None
    chars: list[tuple[str, Rect]] = []
    expected = None
    if reg is not None:
        clean = load_raster(clean_path, clean_sheet)
        expected = _warp(print_gray(clean), clean, raster, reg._m(), raster.rgb.shape[:2])
        chars = [(c.c, pdfgeo.quad_bbox(c.quad)) for c in clean_text.chars if c.c.strip()] if clean_text is not None else page_chars(clean_path, clean_sheet)
    return _detect(raster, sheet, reg, expected, chars)


def _letters(raster: Raster) -> np.ndarray:
    """Mask of dark, uncoloured pieces of the size of printed letters (no rules, crop marks or pen)."""
    s = raster.px_per_pt
    dark = (raster.gray() < 120).astype(np.uint8)
    if not raster.bilevel:
        red, other, _ = _coloured(raster)
        dark &= (red | other) == 0
    _, lab, st, _ = cv2.connectedComponentsWithStats(dark, connectivity=8)
    size = np.maximum(st[:, 2], st[:, 3]) / s
    glyph = (size >= 0.55) & (size <= 30)
    glyph[0] = False
    return glyph[lab]


BLANK_LETTER = "\u3013"  # stands for a printed letter whose identity is not known


def printed_shapes(path, sheet: int, leaves: Sequence[dict]) -> SheetText:
    """Lines and letter places of a scan that has no text: enough to point at a passage, not to read it."""
    raster = load_raster(path, sheet)
    doc = open_pdf(path)
    try:
        out = SheetText(sheet, pdfgeo.sheet_geom(doc[sheet - 1]))
    finally:
        doc.close()
    s = raster.px_per_pt
    ink = _letters(raster)
    h, w = ink.shape
    for lf in leaves:
        out.leaves.append(Leaf(lf["side"], lf["rect"], lf.get("printed"), lf.get("printed_source")))
        c = _affine(raster.from_canon, np.array([lf["rect"][:2], lf["rect"][2:]], np.float64))
        x0, x1 = (int(v) for v in np.clip(np.sort(c[:, 0]), 0, w))
        y0, y1 = int(0.13 * h), int(0.88 * h)
        part = ink[y0:y1, x0:x1]
        cols = np.nonzero(part.sum(0) >= 0.02 * part.shape[0])[0]
        if not len(cols):
            continue
        runs = np.split(cols, np.nonzero(np.diff(cols) > 24 * s)[0] + 1)  # the widest block of print is the text
        block = max(runs, key=lambda r: r[-1] - r[0])
        left, right = max(0, int(block[0] - 3 * s)), int(block[-1] + 3 * s)
        part = part[:, left:right]
        filled = np.nonzero(part.sum(1) >= 0.6 * s)[0]
        if not len(filled):
            continue
        rows = [(int(r[0]), int(r[-1]) + 1) for r in np.split(filled, np.nonzero(np.diff(filled) > 1.2 * s)[0] + 1)]
        rows = [r for r in rows if r[1] - r[0] >= 4 * s]
        if not rows:
            continue
        for a, b in rows:
            ink_cols = np.nonzero(part[a:b].any(0))[0]
            cells: list[list[int]] = []
            for r in np.split(ink_cols, np.nonzero(np.diff(ink_cols) > 1)[0] + 1):
                lo, hi = int(r[0]), int(r[-1]) + 1
                if cells and lo - cells[-1][1] < 0.9 * s and hi - cells[-1][0] <= 1.05 * (b - a):
                    cells[-1][1] = hi
                else:
                    cells.append([lo, hi])
            start = len(out.chars)
            for lo, hi in cells:
                box = _to_rect(raster, (x0 + left + lo, y0 + a, x0 + left + hi, y0 + b))
                out.chars.append(Char(BLANK_LETTER, pdfgeo.rect_to_quad(box), len(out.lines)))
            out.lines.append(Line(lf["side"], start, len(out.chars), _to_rect(raster, (x0 + left + cells[0][0], y0 + a, x0 + left + cells[-1][1], y0 + b)), "body"))  # no line number: a running head cannot be told from the first line
    return out


def middle_page(path, sheet: int) -> tuple[float, float] | None:
    """Left and right edge (pt) of the print when one page stands in the middle of a wide scan; None for two pages.

    Two pages leave the fold free of print; a single page has text running across it.
    """
    raster = load_raster(path, sheet)
    if raster.width <= raster.height:
        return None
    s = raster.px_per_pt
    h, w = raster.rgb.shape[:2]
    top = int(0.14 * h)
    body = _letters(raster)[top: int(0.86 * h)]
    step = max(1, round(4 * s))
    rows = [body[y: y + step] for y in range(0, body.shape[0], step)]
    reach = round(10 * s)
    written = [r for r in rows if r.any()]
    across = sum(bool(r[:, w // 2 - reach: w // 2 + reach].any()) for r in rows)
    if len(written) < 10 or across < 0.35 * len(written):
        return None
    cols = np.nonzero(body.sum(0) >= 0.02 * body.shape[0])[0]
    x0 = x1 = w // 2
    for x in cols[cols >= w // 2]:
        if x - x1 > 24 * s:
            break
        x1 = int(x)
    for x in cols[cols < w // 2][::-1]:
        if x0 - x > 24 * s:
            break
        x0 = int(x)
    a = _affine(raster.to_canon, np.array([[x0, top], [x1, top]], np.float64))
    return round(float(a[0, 0]), 2), round(float(a[1, 0]), 2)


def _detect(raster: Raster, sheet: int, reg: Registration | None, expected: np.ndarray | None, chars: list[tuple[str, Rect]]) -> list[Mark]:
    s = raster.px_per_pt
    h, w = raster.rgb.shape[:2]
    boxes = np.array([b for _, b in chars], np.float64).reshape(-1, 4)
    if reg is not None and len(boxes):
        a, b = reg.map_points(boxes[:, :2]), reg.map_points(boxes[:, 2:])
        column, leaves = _columns(raster, np.hstack([a, b]))
    else:
        column, leaves = np.zeros((h, w), np.uint8), []
    empty = np.zeros((h, w), np.uint8)
    if raster.bilevel:
        red, other, chroma = empty, empty, empty
    else:
        red, other, chroma = _coloured(raster)
    grey = _added(raster, expected, column, red | other, chroma) if expected is not None else empty if raster.bilevel else _pale(raster, red | other, chroma)
    inner = None
    if reg is not None:
        cw, ch = reg.clean_size
        poly = _affine(raster.from_canon, reg.map_points([[0, 0], [cw, 0], [cw, ch], [0, ch]])).round().astype(np.int32)
        inner = cv2.fillConvexPoly(np.zeros((h, w), np.uint8), poly, 1)
    strokes = _mend(_strokes(raster, red, other, grey), s)
    words = _Print(chars)
    marks: list[Mark] = []

    taken: set[int] = set()
    for group in _crossed_out(strokes, s, w, h):
        taken.update(group)
        for k in group:
            more = _follow(raster, strokes[k]) if strokes[k].line else []
            if more:
                strokes[k].pieces = (strokes[k].pieces or [strokes[k].box]) + [_union_box(more[i: i + 8]) for i in range(0, len(more), 8)]
                strokes[k].box = _union_box([strokes[k].box] + more)
                for q, o in enumerate(strokes):  # crumbs that lie on the continuation
                    c = ((o.box[0] + o.box[2]) / 2, (o.box[1] + o.box[3]) / 2)
                    if q not in taken and o.red + o.other > 0.3 and max(o.size(s)) < 14 and any(b[0] <= c[0] <= b[2] and b[1] <= c[1] <= b[3] for b in more):
                        taken.add(q)
        m = _mark([strokes[k] for k in group], raster)
        m.kind, m.confidence = "crossed_out", 0.9
        long = max((strokes[k] for k in group), key=lambda k: k.length)
        m.side = "left" if (long.box[0] + long.box[2]) / 2 < w / 2 else "right"
        marks.append(m)
    for group in _stamps(strokes, red | other | grey, s):
        group = [k for k in group if k not in taken]
        if group:
            taken.update(group)
            m = _mark([strokes[k] for k in group], raster)
            m.kind, m.confidence = "stamp", 0.8
            marks.append(m)

    rest = [sk for i, sk in enumerate(strokes) if i not in taken]
    for group in _join_strokes(rest, s, column, leaves):
        ks = [rest[i] for i in group]
        m = _mark(ks, raster)
        if not _worth_reporting(m, ks, raster, inner):
            continue
        _aim(m, ks, raster, reg, words, column)
        marks.append(m)
    for m in marks:
        m.sheet = sheet
        m.side = m.side or ("left" if (m.rect[0] + m.rect[2]) / 2 < raster.width / 2 else "right")
    order = {"left": 0, "right": 1, "single": 0}
    return sorted(marks, key=lambda m: (order[m.side], m.tip[1] if m.tip else m.rect[1], m.rect[0]))


def _to_rect(raster: Raster, box) -> Rect:
    p = _affine(raster.to_canon, np.array([[box[0] - 0.5, box[1] - 0.5], [box[2] - 0.5, box[3] - 0.5]]))
    return pdfgeo.rounded([p[0, 0], p[0, 1], p[1, 0], p[1, 1]], 2)


def _mark(ks: list[_Stroke], raster: Raster) -> Mark:
    area = sum(k.area for k in ks)
    red, other = sum(k.area * k.red for k in ks) / area, sum(k.area * k.other for k in ks) / area
    grey = min(k.grey for k in ks)
    colour = "red" if red >= max(other, 0.15) else "other" if other >= 0.15 else "pencil" if grey > 70 and not raster.bilevel else "other"
    parts = sorted((_to_rect(raster, b) for k in ks for b in (k.pieces or [k.box])), key=lambda r: (r[1], r[0]))
    return Mark(_to_rect(raster, _union_box([k.box for k in ks])), parts, colour)


def _worth_reporting(m: Mark, ks: list[_Stroke], raster: Raster, inner: np.ndarray | None) -> bool:
    s = raster.px_per_pt
    w, h = m.rect[2] - m.rect[0], m.rect[3] - m.rect[1]
    size = max(w, h)
    length = sum(k.length for k in ks)
    if m.colour == "red":
        m.confidence = 0.95 if size >= 6 else 0.6 if size >= MIN_SIZE else 0.0
        return size >= MIN_SIZE
    if m.colour == "other" and any(k.other > 0.3 for k in ks):
        m.confidence = 0.8 if size >= 6 else 0.4
        return size >= 4
    if size < MIN_SIZE + 1 or length < 4:
        return False
    b = _union_box([k.box for k in ks])
    if inner is not None and not inner[(b[1] + b[3]) // 2, (b[0] + b[2]) // 2] and not _writing(ks, s) and max(max(k.size(s)) for k in ks) < 9:
        return False  # holes, staples and dirt at the rim of the paper, outside the area of the clean sheet
    if (size <= TICK_SIZE and not any(k.line for k in ks)) or (len(ks) == 1 and size <= 18 and not _writing(ks, s)):
        m.kind = "tick"
        m.confidence = 0.3
    else:
        m.confidence = 0.75
    if raster.bilevel or inner is None:  # 1-bit scan, or no clean print to compare with
        m.confidence = round(m.confidence * 0.5, 2)
    return True


def _aim(m: Mark, ks: list[_Stroke], raster: Raster, reg: Registration | None, words: _Print, column: np.ndarray) -> None:
    """Fill in where the remark points to and which printed words are probably meant."""
    s = raster.px_per_pt
    notes = [k for k in ks if _is_note(k, s)]
    lines = [k for k in ks if k.line]
    signs = [k for k in ks if not k.line and not _is_note(k, s)]
    to_pt = lambda p: tuple(float(v) for v in _affine(raster.to_canon, np.array([p]))[0])  # noqa: E731
    tips: list[tuple[float, float]] = []
    ends: list[np.ndarray] = []

    def point_at(ln: _Stroke, end: np.ndarray) -> None:
        tips.append(to_pt(end))
        ends.append(ln.pts[np.hypot(*(ln.pts - end).T) < 9 * s])

    for ln in lines:
        if ln.ring:
            point_at(ln, ln.ends[0 if ln.target_ring else 1])
            continue
        inside = [bool(column[min(column.shape[0] - 1, int(e[1])), min(column.shape[1] - 1, int(e[0]))]) for e in ln.ends]
        if inside[0] != inside[1]:
            point_at(ln, ln.ends[1] if inside[1] else ln.ends[0])
            continue
        others = [k for k in ks if k is not ln]
        body = [k for k in others if not k.line] or others
        if body:
            d = [min(_distance(k.pts, ln.ends[e: e + 1].astype(np.float32)) for k in (notes or body)) for e in (0, 1)]
            far = ln.ends[0] if d[0] > d[1] else ln.ends[1]
        else:
            far = ln.ends[0] if inside[0] and not inside[1] else ln.ends[1]
        point_at(ln, far)
    idx: list[int] = []
    if reg is not None:
        for t, e in zip(tips, ends):
            idx += words.at_end(reg.inverse_points(_affine(raster.to_canon, e)), reg.inverse_point(*t))
        if not tips:
            for k in signs or notes or ks:
                r = reg.inverse_rect(_to_rect(raster, k.box))
                hit = words.under_sign(r)
                if not signs and _is_note(k, s):  # a note between the lines usually stands below its word
                    hit = words.under_sign([r[0], r[1] - 1, r[2], r[1] + 1]) or hit
                idx += hit
        if not idx:
            x0, y0, x1, y1 = m.rect
            idx = words.at_point(*reg.inverse_point((x0 + x1) / 2, (y0 + y1) / 2), reach=60)
            m.confidence = round(m.confidence * 0.95, 2)
    if tips:
        m.tip = (round(tips[0][0], 2), round(tips[0][1], 2))
    elif signs and notes:
        k = min(signs, key=lambda q: q.box[1])
        m.tip = tuple(round(v, 2) for v in to_pt(((k.box[0] + k.box[2]) / 2, k.box[1])))
    if idx:
        m.near, m.near_text = words.quads(idx)


# ---------------------------------------------------------------------------------------------- existing annotations


@dataclass
class ExistingAnnot:
    """An annotation as it stands in the PDF. Rect and quads are canonical, dates are the raw PDF strings."""

    sheet: int
    xref: int
    type: str  # Highlight, StrikeOut, Caret, Text, FreeText, ...
    contents: str
    author: str
    created: str
    modified: str
    rect: Rect
    quads: list[Quad] = field(default_factory=list)
    reply_to: int | None = None  # xref of the annotation this one answers or belongs to (/IRT)
    relation: str = ""  # reply | group (/RT), empty without reply_to
    state: str = ""  # Accepted, Rejected, Completed, Marked, ... of a status reply
    state_model: str = ""  # Review | Marked
    popup: int | None = None
    colour: list[float] | None = None
    name: str = ""  # /NM
    subject: str = ""
    hidden: bool = False

    @property
    def group(self) -> int | None:
        return self.reply_to if self.relation == "group" else None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def read_annotations(path) -> list[ExistingAnnot]:
    """All markup annotations of a PDF in page order. Pop-up windows, links and form fields are not listed."""
    doc = open_pdf(path)
    out: list[ExistingAnnot] = []
    try:
        for number, page in enumerate(doc, 1):
            geom = pdfgeo.sheet_geom(page)
            for xref in _annot_xrefs(doc, page.xref):
                a = _annotation(doc, xref, number, geom)
                if a is not None:
                    out.append(a)
    finally:
        doc.close()
    return out


def _annot_xrefs(doc, page_xref: int) -> list[int]:
    kind, value = doc.xref_get_key(page_xref, "Annots")
    if kind == "xref":
        value = doc.xref_object(int(value.split()[0]), compressed=True)
        kind = "array"
    return [int(v) for v in re.findall(r"(\d+)\s+\d+\s+R", value)] if kind == "array" else []


def _numbers(doc, xref: int, key: str) -> list[float]:
    kind, value = doc.xref_get_key(xref, key)
    if kind == "xref":
        value = doc.xref_object(int(value.split()[0]), compressed=True)
    elif kind != "array":
        return []
    return [float(v) for v in re.findall(r"[-+]?\d*\.?\d+", value)]


def _text(doc, xref: int, key: str) -> str:
    kind, value = doc.xref_get_key(xref, key)
    if kind == "xref":
        target = int(value.split()[0])
        body = doc.xref_object(target, compressed=True)
        return body[1:-1] if body.startswith("(") else ""
    return value if kind == "string" else ""


def _name(doc, xref: int, key: str) -> str:
    kind, value = doc.xref_get_key(xref, key)
    return value.lstrip("/") if kind == "name" else ""


def _reference(doc, xref: int, key: str) -> int | None:
    kind, value = doc.xref_get_key(xref, key)
    return int(value.split()[0]) if kind == "xref" else None


def _annotation(doc, xref: int, sheet: int, geom) -> ExistingAnnot | None:
    subtype = _name(doc, xref, "Subtype")
    if subtype in ("", "Popup", "Link", "Widget"):
        return None
    r = _numbers(doc, xref, "Rect")
    if len(r) != 4:
        return None
    a, b = pdfgeo.user_to_canon(geom, r[0], r[1]), pdfgeo.user_to_canon(geom, r[2], r[3])
    rect = pdfgeo.rounded([min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])])
    q = _numbers(doc, xref, "QuadPoints")
    quads = []
    for i in range(0, len(q) - 7, 8):
        pts = [pdfgeo.user_to_canon(geom, q[i + k], q[i + k + 1]) for k in (0, 2, 4, 6)]
        quads.append(_upright(pts))
    reply_to = _reference(doc, xref, "IRT")
    relation = ("group" if _name(doc, xref, "RT") == "Group" else "reply") if reply_to is not None else ""
    flags = doc.xref_get_key(xref, "F")
    colour = _numbers(doc, xref, "C")
    return ExistingAnnot(sheet=sheet, xref=xref, type=subtype, contents=_text(doc, xref, "Contents"), author=_text(doc, xref, "T"),
                         created=_text(doc, xref, "CreationDate"), modified=_text(doc, xref, "M"), rect=rect, quads=quads, reply_to=reply_to, relation=relation,
                         state=_text(doc, xref, "State"), state_model=_text(doc, xref, "StateModel"), popup=_reference(doc, xref, "Popup"),
                         colour=colour or None, name=_text(doc, xref, "NM"), subject=_text(doc, xref, "Subj"),
                         hidden=bool(int(flags[1]) & 0x22) if flags[0] == "int" else False)


def _upright(pts) -> Quad:
    """Corners in the order of `Quad`, whichever of the two orders in circulation the writer used."""
    p = sorted(pts, key=lambda v: v[1])
    top, bottom = sorted(p[:2]), sorted(p[2:])
    return pdfgeo.rounded([*top[0], *top[1], *bottom[0], *bottom[1]])
