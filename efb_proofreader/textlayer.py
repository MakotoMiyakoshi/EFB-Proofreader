"""Text layer of a typeset proof: characters, lines, leaves, folios, and the exact place of a quotation.

Everything is derived from geometry. The order in which the PDF happens to store its text is used for
one thing only: characters written one after another on one baseline form a run. Runs are then put
into lines, and lines into leaves, by position.

Roles and line numbers
  body    running text, headings, display equations, footnotes, reference lists. Numbered from 1 at the
          top of the leaf, the way a reader counts on paper: a heading line counts, a display equation
          counts as one line with its number, however many levels it has. Footnotes and references
          continue the count.
  figure  captions, table titles and cells, labels inside figures, ruby, marginal notes, stray small
          text. Searchable, but never numbered: a reader says "caption of figure 3", not "line 12".
  header, folio, slug, mark   not searchable.
Lines are stored leaf by leaf: header, all body lines, figure lines, folio; then what lies outside the
trimmed page. So a range of body characters never contains a caption that happens to stand between.

Quads are cells, not ink: 0.88 em above the baseline and 0.12 em below (0.22 em for letters with
possible descenders), as wide as the advance, minus the blank half where punctuation is set solid.
"""

from __future__ import annotations

import bisect
import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import lru_cache

import pymupdf

from .model import Char, Leaf, Line, SheetText
from .pdfgeo import Quad, Rect, quad_bbox, quads_bbox, sheet_geom, user_to_canon

ASCENT, DESCENT, DESCENT_LATIN = 0.88, 0.12, 0.22
MAX_HITS = 60  # hits listed for the user; the status never depends on it

_OPENING = set("（［｛「『【〔〈《“‘([{")
_RIGHT_HALF = set("（［｛「『【〔〈《“‘")  # full-width characters whose ink fills only one half of the cell
_LEFT_HALF = set("）］｝」』】〕〉》”’，．、。°′″")
_ROMAN = r"[ivxlcdm]+"
_FOLIO = re.compile(rf"(?:\d{{1,4}}|{_ROMAN})", re.I)
_SLUG_PAIR = re.compile(rf"(?:^|\s)(\d{{1,4}}|{_ROMAN})(?:\s*[-‐‑–−－]\s*(\d{{1,4}}|{_ROMAN}))?\s*$", re.I)
_CAPTION = re.compile(r"^(?:図|表|写真|囲み|コラム|fig(?:ure)?\.?|table)\s*[0-9０-９A-ZＡ-Ｚ]", re.I)
_NUMBER = re.compile(r"[（(〔\[][0-9０-９A-Za-z.．\-–‐−]{1,8}[)）〕\]]")
_OPERATORS = set("＝=∑∫∬∭∮∏√＋+−－<>＜＞≦≧≤≥≈≅≃≡∝→∂∇Σ")
_STRETCHY = set("（）［］｛｝〈〉《》")


# ---------------------------------------------------------------- reading frame


class _Frame:
    """Quarter-turn between canonical space and the frame in which the main text runs left to right."""

    def __init__(self, width: float, height: float, turn: int):
        self.w, self.h, self.turn = width, height, turn % 4
        self.size = (height, width) if self.turn % 2 else (width, height)

    def to(self, x: float, y: float) -> tuple[float, float]:
        return [(x, y), (y, self.w - x), (self.w - x, self.h - y), (self.h - y, x)][self.turn]

    def back(self, u: float, v: float) -> tuple[float, float]:
        return [(u, v), (self.w - v, u), (self.w - u, self.h - v), (v, self.h - u)][self.turn]

    def rect_to(self, r) -> Rect:
        a, b = self.to(r[0], r[1]), self.to(r[2], r[3])
        return [min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])]

    def rect_back(self, r) -> Rect:
        a, b = self.back(r[0], r[1]), self.back(r[2], r[3])
        return [min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])]

    def quad_back(self, x0, y0, x1, y1) -> Quad:
        return [*self.back(x0, y0), *self.back(x1, y0), *self.back(x0, y1), *self.back(x1, y1)]


def _turn(direction) -> int | None:
    """Quarter turns of a writing direction, None when it is oblique by more than 3 degrees."""
    angle = math.degrees(math.atan2(direction[1], direction[0]))
    k = round(angle / 90)
    return k % 4 if abs(angle - 90 * k) <= 3 else None


@dataclass(slots=True)
class _Glyph:
    c: str
    x0: float  # reading frame
    x1: float
    base: float
    size: float
    font: str
    bold: bool
    italic: bool
    seq: int  # rank in the content stream
    space: str = ""  # white space found before it on the same baseline
    quad: Quad | None = None  # set only for text that does not run in the main direction
    sup: bool = False
    sub: bool = False
    up: float = 0.0  # cell above and below the baseline, pt
    down: float = 0.0
    tall: bool = False  # bracket or root sign stretched over several levels of a formula
    half: bool = False  # bracket or punctuation mark, cell reduced to the half that holds the ink

    @property
    def top(self) -> float:
        return self.base - self.up

    @property
    def bottom(self) -> float:
        return self.base + self.down


def _heights(c: str, size: float, advance: float, span, usual: set[float]) -> tuple[float, float, bool]:
    """Cell above and below the baseline, and whether the character is stretched upright."""
    if span["ascender"] > 1.8 and not c.isalnum():  # fonts of large brackets
        return span["ascender"] * size, -span["descender"] * size, True
    if c in _STRETCHY and round(size, 1) not in usual and any(abs(advance - u) < 0.02 * u for u in usual) and advance < 0.93 * size:
        real = size * size / advance  # MuPDF reports the geometric mean of the two scales as the size
        return ASCENT * real, DESCENT * real, True
    return ASCENT * size, _descent(c) * size, False


def _descent(c: str) -> float:
    return DESCENT_LATIN if c < "\u2000" else DESCENT


@dataclass(slots=True)
class _Seg:
    """Characters on one baseline without a large gap, plus the sub- and superscripts that belong to them."""

    glyphs: list[_Glyph]
    base: float
    size: float
    family: str
    x0: float
    x1: float
    top: float  # of characters of the main size
    bottom: float
    tall: bool = False
    sats: list["_Seg"] = field(default_factory=list)
    host: _Glyph | None = None  # for a script: the character it belongs to
    kind: str = ""  # main | figure
    block: int = 0  # number of the caption it belongs to

    @property
    def width(self):
        return self.x1 - self.x0

    def text(self) -> str:
        return "".join(g.c for g in self.glyphs)

    def every(self) -> list[_Glyph]:
        return self.glyphs + [g for s in self.sats for g in s.every()]


@dataclass(slots=True)
class _Rule:
    x0: float
    x1: float
    y: float
    kind: str = ""  # underline | bar | table | other


# ---------------------------------------------------------------- reading the page


def _family(font: str) -> str:
    return re.split(r"[-,]", font.split("+")[-1])[0]


def _is_bold(font: str, flags: int) -> bool:
    return bool(flags & pymupdf.TEXT_FONT_BOLD) or bool(re.search(r"bold|heavy|black|MB\d|-[BHU]$", font, re.I))


def _raw_lines(page):
    flags = pymupdf.TEXT_PRESERVE_LIGATURES | pymupdf.TEXT_PRESERVE_WHITESPACE
    for block in page.get_text("rawdict", flags=flags)["blocks"]:
        yield from block.get("lines", ())


def _advance(char, span, direction) -> float:
    x0, y0, x1, y1 = char["bbox"]
    c, s = abs(direction[0]), abs(direction[1])
    if c > 0.999:
        return x1 - x0
    if s > 0.999:
        return y1 - y0
    tall = (span["ascender"] - span["descender"]) * span["size"]
    return max(0.0, ((x1 - x0) - tall * s) / c if c >= s else ((y1 - y0) - tall * c) / s)


def _read_glyphs(page, geom):
    """Visible, non-blank characters once each, in the reading frame: (main direction, others, frame)."""
    raw = []
    turns: Counter = Counter()
    sizes: Counter = Counter()
    for line in _raw_lines(page):
        for span in line["spans"]:
            sizes[round(span["size"], 1)] += len(span["chars"])
            for ch in span["chars"]:
                raw.append((ch, span, line["dir"], line["wmode"]))
            if not line["wmode"]:
                turns[_turn(line["dir"])] += len(span["chars"])
    turns.pop(None, None)
    frame = _Frame(geom.width, geom.height, turns.most_common(1)[0][0] if turns else 0)
    usual = {size for size, n in sizes.items() if n >= 20}
    hidden = _hidden(page)
    main, other, seen = [], [], defaultdict(list)
    space, last, root = "", None, False
    for ch, span, direction, wmode in raw:
        c, (ox, oy) = ch["c"], ch["origin"]
        if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp"):  # tabs, "indent to here" and the like leave no ink
            continue
        size = span["size"]
        if c.isspace():
            space, last = c, (direction, oy if direction[0] > 0.9 else ox)
            continue
        if size <= 0 or not (-size < ox < geom.width + size and -size < oy < geom.height + size):
            continue
        root = c == "√" or root and c == "|" and _advance(ch, span, direction) > 0.8 * size
        if root and c == "|":  # the bar of a root sign, set with vertical strokes turned sideways
            continue
        key = (c, round(ox / 4), round(oy / 4))
        near = (p for dx in (-1, 0, 1) for dy in (-1, 0, 1) for p in seen[(c, key[1] + dx, key[2] + dy)])
        if any(abs(p[0] - ox) < 0.35 and abs(p[1] - oy) < 0.35 for p in near):  # overprinted twice
            continue
        if hidden and (c, round(ox, 1), round(oy, 1)) in hidden:
            continue
        seen[key].append((ox, oy))
        font, flags = span["font"], span["flags"]
        g = _Glyph(c, 0.0, 0.0, 0.0, size, font, _is_bold(font, flags), bool(flags & pymupdf.TEXT_FONT_ITALIC) or "italic" in font.lower(), len(main) + len(other))
        if last and last[0] == direction and abs(last[1] - (oy if direction[0] > 0.9 else ox)) < 0.3 * size:
            g.space = space
        space, last = "", None
        if wmode:  # vertical writing: the box is the cell; "upper" is the side the column starts from
            x0, y0, x1, y1 = ch["bbox"]
            g.quad, g.x0, g.x1, g.base = [x0, y0, x1, y0, x0, y1, x1, y1], y0, y1, (x0 + x1) / 2
            other.append(g)
            continue
        adv = _advance(ch, span, direction)
        if _turn(direction) == frame.turn:
            u, v = frame.to(ox, oy)
            g.x0, g.x1, g.base = u, u + adv, v
            g.up, g.down, g.tall = _heights(c, size, adv, span, usual)
            if adv > 0.8 * size or g.tall:
                if c in _RIGHT_HALF:
                    g.x0, g.half = u + 0.5 * adv, True
                elif c in _LEFT_HALF:
                    g.x1, g.half = u + 0.5 * adv, True
            main.append(g)
        else:
            dx, dy = direction
            up, down = ASCENT * size, _descent(c) * size
            ax, ay = ox + dy * up, oy - dx * up
            bx, by = ox - dy * down, oy + dx * down
            g.quad = [ax, ay, ax + dx * adv, ay + dy * adv, bx, by, bx + dx * adv, by + dy * adv]
            g.x0, g.x1, g.base = ox * dx + oy * dy, ox * dx + oy * dy + adv, -ox * dy + oy * dx
            other.append(g)
    return main, other, frame


def _hidden(page) -> set:
    """Characters painted over afterwards by an opaque rectangle (old labels under a translated figure)."""
    covers = [(d["seqno"], d["rect"]) for d in _drawings(page)
              if d["type"] in ("f", "fs") and (d.get("fill_opacity") or 0) >= 0.99 and all(i[0] == "re" for i in d["items"])
              and d["rect"].width > 4 and d["rect"].height > 4]
    out = set()
    if not covers:
        return out
    for span in page.get_texttrace():
        mine = [r for n, r in covers if n > span["seqno"]]
        if not mine:
            continue
        for code, _, (x, y), box in span["chars"]:
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            if any(r.x0 <= cx <= r.x1 and r.y0 <= cy <= r.y1 for r in mine):
                out.add((chr(code), round(x, 1), round(y, 1)))
    return out


def _drawings(page) -> list:
    """Page.get_drawings, computed once per page object."""
    cached = getattr(page, "_efb_drawings", None)
    if cached is None:
        cached = page.get_drawings()
        page._efb_drawings = cached
    return cached


def _strokes(page, frame: _Frame):
    """(horizontal rules, vertical rules, boxes of other artwork, images) in the reading frame."""
    hor, ver, boxes = [], [], []
    for d in _drawings(page):
        colours = [d.get("color") if "s" in d["type"] else None, d.get("fill") if "f" in d["type"] else None]
        if all(c is None or min(c) > 0.98 for c in colours):  # white halos and backgrounds of text frames
            continue
        plain = True
        for item in d["items"]:
            if item[0] == "l":
                r = frame.rect_to((*item[1], *item[2]))
            elif item[0] == "re" and d["type"] == "f":
                r = frame.rect_to(tuple(item[1]))
            else:
                plain = False
                continue
            w, h = r[2] - r[0], r[3] - r[1]
            if h <= 1.2 and w > 3:
                hor.append((r[0], r[2], (r[1] + r[3]) / 2))
            elif w <= 1.2 and h > 3:
                ver.append((r[1], r[3], (r[0] + r[2]) / 2))
            else:
                plain = False
        r = frame.rect_to(tuple(d["rect"]))
        if not plain or any(True for i in d["items"] if i[0] == "l" and abs(i[1].x - i[2].x) > 1.2 and abs(i[1].y - i[2].y) > 1.2):
            boxes.append(r)
        elif len(d["items"]) > 1 or r[3] - r[1] > 1.2:
            boxes.append(r)
    images = [frame.rect_to(tuple(i["bbox"])) for i in page.get_image_info()]
    return sorted(set(hor), key=lambda h: h[2]), ver, boxes, images


# ---------------------------------------------------------------- page boxes, leaves


def _trim_box(page, geom, frame, hor, ver) -> tuple[Rect, bool]:
    """Trimmed paper area (one page or a spread) and whether it is known, not merely assumed."""
    w, h = frame.size
    kind, value = page.parent.xref_get_key(page.xref, "TrimBox")
    if kind == "array":
        v = [float(t) for t in value.strip("[] ").split()]
        a, b = user_to_canon(geom, v[0], v[1]), user_to_canon(geom, v[2], v[3])
        r = frame.rect_to((min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])))
        r = [max(0.0, r[0]), max(0.0, r[1]), min(w, r[2]), min(h, r[3])]
        if r[2] - r[0] > w / 2 and r[3] - r[1] > h / 2 and (r[2] - r[0] < w - 8 or r[3] - r[1] < h - 8):
            return r, True
    # crop marks: short lines near the edges, at the same x above and below, at the same y left and right
    xs_top = [x for y0, y1, x in ver if 5 < y1 - y0 < 70 and y1 < 0.15 * h]
    xs_bottom = [x for y0, y1, x in ver if 5 < y1 - y0 < 70 and y0 > 0.85 * h]
    ys_left = [y for x0, x1, y in hor if 5 < x1 - x0 < 70 and x1 < 0.12 * w]
    ys_right = [y for x0, x1, y in hor if 5 < x1 - x0 < 70 and x0 > 0.88 * w]
    xs = [x for x in xs_top if any(abs(x - o) < 0.6 for o in xs_bottom)]
    ys = [y for y in ys_left if any(abs(y - o) < 0.6 for o in ys_right)]
    left, right = [x for x in xs if x < 0.25 * w], [x for x in xs if x > 0.75 * w]
    top, bottom = [y for y in ys if y < 0.25 * h], [y for y in ys if y > 0.75 * h]
    if left and right and top and bottom:  # double marks: the inner one is the trim, the outer the bleed
        return [max(left), max(top), min(right), min(bottom)], True
    return [0.0, 0.0, w, h], False


def _gutter(trim: Rect, segs: list[_Seg], ver) -> float | None:
    """x of the fold, or None for a single page. A text line across the middle means a single page."""
    w, h = trim[2] - trim[0], trim[3] - trim[1]
    if w <= 1.05 * h:
        return None
    mid = (trim[0] + trim[2]) / 2
    marks = [x for y0, y1, x in ver if abs(x - mid) < 0.03 * w and (y1 <= trim[1] + 2 or y0 >= trim[3] - 2)]
    if marks:
        mid = min(marks, key=lambda x: abs(x - mid))
    inside = [s for s in segs if trim[1] < s.base < trim[3] and len(s.glyphs) >= 6]
    crossing = sum(s.x0 < mid - 12 and s.x1 > mid + 12 for s in inside)
    return None if crossing > max(1, 0.1 * len(inside)) else mid


# ---------------------------------------------------------------- runs, segments, lines


def _segments(glyphs: list[_Glyph]) -> list[_Seg]:
    """Runs of one size on one baseline, then chains of runs that share a baseline and nearly touch.

    Foreign letters may be shifted by up to a tenth of an em; that is tolerated where they really touch.
    """
    runs: list[list[_Glyph]] = []
    for g in glyphs:
        p = runs[-1][-1] if runs else None
        if p and abs(p.base - g.base) < 0.05 and abs(p.size - g.size) < 0.05 and -0.7 * g.size < g.x0 - p.x1 < 0.55 * g.size and g.x0 > p.x0:
            runs[-1].append(g)
        else:
            runs.append([g])
    out = []
    for run in runs:
        out.append(_make_seg(run))
    out.sort(key=lambda s: s.x0)
    parent = list(range(len(out)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    order = sorted(range(len(out)), key=lambda i: out[i].base)
    for n, i in enumerate(order):
        a = out[i]
        for j in order[n + 1:]:
            b = out[j]
            shift, small, large = b.base - a.base, min(a.size, b.size), max(a.size, b.size)
            if shift > 0.15 * large + 0.1:
                break
            if a.tall or b.tall:
                continue
            gap = max(a.x0, b.x0) - min(a.x1, b.x1)
            if shift <= 0.06 * small + 0.1 and gap <= 1.15 * large or shift <= 0.15 * small and gap <= 0.35 * large and small > 0.8 * large:
                parent[find(j)] = find(i)
    chains: dict[int, list[_Seg]] = defaultdict(list)
    for i, s in enumerate(out):
        chains[find(i)].append(s)
    return [_join(c) for c in chains.values()]


def _make_seg(glyphs: list[_Glyph]) -> _Seg:
    weight: Counter = Counter()
    for g in glyphs:
        weight[(round(g.size, 1), _family(g.font))] += max(g.x1 - g.x0, 0.1)
    (size, family), _ = weight.most_common(1)[0]
    base, _ = Counter(g.base for g in glyphs if round(g.size, 1) == size).most_common(1)[0]
    tall = any(g.tall for g in glyphs)
    top = min(g.top for g in glyphs) if tall else base - ASCENT * size
    bottom = max(g.bottom for g in glyphs) if tall else base + DESCENT * size
    return _Seg(glyphs, base, size, family, min(g.x0 for g in glyphs), max(g.x1 for g in glyphs), top, bottom, tall)


def _join(segs: list[_Seg]) -> _Seg:
    return segs[0] if len(segs) == 1 else _make_seg([g for s in segs for g in s.glyphs])


class _Rows:
    """Segments sorted by baseline, for quick neighbourhood queries."""

    def __init__(self, segs):
        self.segs = sorted(segs, key=lambda s: s.base)
        self.bases = [s.base for s in self.segs]

    def between(self, y0, y1):
        return self.segs[bisect.bisect_left(self.bases, y0):bisect.bisect_right(self.bases, y1)]


def _attach_scripts(segs: list[_Seg]) -> list[_Seg]:
    """Give sub- and superscripts to the characters they touch; what stays alone is returned as is."""
    index = _Rows(segs)
    taken: set[int] = set()
    for s in sorted(segs, key=lambda s: s.x0):
        best = None
        for p in index.between(s.base - 1.3 * s.size, s.base + 5 * s.size):
            em = min(p.size, max(g.x1 - g.x0 for g in p.glyphs)) if p.tall else p.size
            if p is s or s.size > 0.8 * em or id(p) in taken or s.tall:
                continue
            shift = s.base - p.base
            if abs(shift) < 0.03 * p.size:
                continue
            for g in p.every():
                if not g.base - 0.86 * g.up <= s.base <= g.base + max(0.45 * p.size, g.down):
                    continue
                gap = max(s.x0 - g.x1, g.x0 - s.x1, 0.0)
                if gap > 0.4 * p.size:
                    continue
                # closest first, but a character written just before it is its owner even if a comma slid underneath
                rank = (g.seq != s.glyphs[0].seq - 1, g.x0 > s.x0, g.c in _OPENING, gap)
                if best is None or rank < best[0]:
                    best = (rank, p, shift, g)
        if best:
            _, p, shift, s.host = best
            if shift < -0.6 * p.size and not p.tall and _is_ruby(s):
                continue
            for g in s.glyphs:
                g.sup, g.sub = shift < -0.2 * p.size, shift > 0.08 * p.size
            p.sats.append(s)
            taken.add(id(s))
    return [s for s in segs if id(s) not in taken]


def _is_ruby(s: _Seg) -> bool:
    return all("\u3040" <= g.c <= "\u30ff" for g in s.glyphs)


@dataclass
class _Style:
    """What the pages of a document have in common, taken from a sample of them."""

    body: float  # size of the running text
    families: set[str]  # fonts used in it
    heads: list[tuple[float, float]]  # (baseline, size) of small type that recurs at the top of the page


def _style(page) -> _Style:
    doc = page.parent
    cached = getattr(doc, "_efb_style", None)
    if cached:
        return cached
    sizes: Counter = Counter()
    fams: Counter = Counter()
    tops: Counter = Counter()
    n = doc.page_count
    for i in sorted({page.number, *(round(k * (n - 1) / 11) for k in range(12))}):
        height = doc[i].cropbox.height
        seen = set()
        for line in _raw_lines(doc[i]):
            for span in line["spans"]:
                k = sum(not c["c"].isspace() for c in span["chars"])
                if not k:
                    continue
                size = round(span["size"] * 2) / 2
                sizes[size] += k
                fams[(size, _family(span["font"]))] += k
                y = span["chars"][0]["origin"][1]
                if y < 0.18 * height:
                    seen.add((round(y, 1), round(span["size"], 1)))
        tops.update(seen)
    if not sizes:
        return _Style(10.0, set(), [])
    size, count = sizes.most_common(1)[0]
    out = _Style(size, {f for (s, f), k in fams.items() if s == size and k >= 0.05 * count},
                 [key for key, k in tops.items() if k >= 3 and key[1] < 0.93 * size])
    doc._efb_style = out
    return out


def _regions(boxes, images, area: Rect) -> list[Rect]:
    """Rectangles covered by figures: drawings that lie close together are one figure."""
    x0, y0, x1, y1 = area
    full = (x1 - x0) * (y1 - y0)
    rects = []
    for r in [*boxes, *images]:
        q = [max(r[0], x0), max(r[1], y0), min(r[2], x1), min(r[3], y1)]
        if q[2] - q[0] <= 0 and q[3] - q[1] <= 0 or q[2] < q[0] or q[3] < q[1]:
            continue
        if (q[2] - q[0]) * (q[3] - q[1]) > 0.7 * full:  # page background or frame
            continue
        rects.append(q)
    if not rects:
        return []
    import cv2
    import numpy as np

    step, near = 2.0, 5.0
    mask = np.zeros((int((y1 - y0) / step) + 2, int((x1 - x0) / step) + 2), np.uint8)
    for r in rects:
        a, b = (max(0, int((r[0] - near - x0) / step)), max(0, int((r[1] - near - y0) / step)))
        c, d = (int((r[2] + near - x0) / step) + 1, int((r[3] + near - y0) / step) + 1)
        mask[b:d, a:c] = 1
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    out = []
    for i in range(1, count):
        bx, by, bw, bh = (float(v) * step for v in stats[i][:4])
        r = [bx + x0 + near, by + y0 + near, bx + x0 + bw - near, by + y0 + bh - near]
        if r[2] - r[0] > 14 and r[3] - r[1] > 14:
            out.append([r[0] - 3, r[1] - 3, r[2] + 3, r[3] + 3])
    return out


def _classify_rules(hor, segs: list[_Seg]) -> list[_Rule]:
    """Tell underlines, fraction bars and table rules apart by what stands directly above and below."""
    index = _Rows(segs)
    rules = []
    for x0, x1, y in hor:
        rule = _Rule(x0, x1, y)
        above, below = [], []
        for s in index.between(y - 30, y + 40):
            for g in s.every():
                cx = (g.x0 + g.x1) / 2
                if x0 - 0.5 <= cx <= x1 + 0.5:
                    if g.base <= y + 0.1:
                        above.append(((y - g.base) / g.size, g))
                    else:
                        below.append(((g.top - y) / g.size, g))
        close_below = [g for d, g in below if d < 0.3]
        line_above = [g for d, g in above if -0.02 <= d <= 0.33 and not (g.sup or g.sub)]
        cover = sum(g.x1 - g.x0 for g in line_above)
        if close_below and [g for d, g in above if d < 0.75] and x1 - x0 < 250:
            rule.kind = "bar"
        elif line_above and cover >= 0.7 * (x1 - x0) and x0 >= min(g.x0 - g.half * 0.5 * g.size for g in line_above) - 1.5 \
                and x1 <= max(g.x1 + g.half * 0.5 * g.size for g in line_above) + 1.5 and not close_below:
            rule.kind = "underline"
        else:
            rule.kind = "table" if x1 - x0 > 80 else "other"
        rules.append(rule)
    return rules


def _mark_figures(segs, rules, regions, body, families, measure):
    """Decide for every segment of a leaf whether it is running text or belongs to a figure or table."""

    def running(s):
        return s.family in families and s.size >= 0.93 * body

    def inside(s, r):
        return r[0] <= (s.x0 + s.x1) / 2 <= r[2] and r[1] <= s.base - 0.35 * s.size <= r[3]

    def formula(r):  # drawn brackets, root signs and the like stand among characters of the text size
        near = [s for s in segs if s.x1 > r[0] - 6 and s.x0 < r[2] + 6 and s.bottom > r[1] and s.top < r[3]]
        return r[3] - r[1] < 8 * body and any(running(s) for s in near) and not any(0.6 * body <= s.size < 0.93 * body for s in near)

    regions = [r for r in regions if not formula(r)]
    tables = []
    long_rules = [r for r in rules if r.kind == "table"]
    for i, a in enumerate(long_rules):
        for b in long_rules[i + 1:]:
            if abs(a.x0 - b.x0) < 4 and abs(a.x1 - b.x1) < 4 and 6 < b.y - a.y:
                between = [s for s in segs if a.y < s.base < b.y and s.x1 > a.x0 and s.x0 < a.x1]
                if between and not any(running(s) and s.width > 0.6 * (a.x1 - a.x0) for s in between):
                    tables.append([a.x0 - 3, a.y, a.x1 + 3, b.y])
                break
    for s in segs:
        in_figure = any(inside(s, r) for r in regions)
        if any(inside(s, r) for r in tables) and not (running(s) and s.width > 0.6 * measure):
            s.kind = "figure"
        elif s.size >= 0.93 * body:
            s.kind = "figure" if in_figure and not (running(s) and s.width > 10 * body) else "main"
        elif in_figure or s.size < 0.6 * body:
            s.kind = "figure"
    # captions: a small line that starts like one, and the lines set below it in the same type
    order = sorted((s for s in segs if s.size < 0.93 * body), key=lambda s: (s.base, s.x0))
    count = 0
    for s in order:
        if s.block or not _CAPTION.match(s.text()):
            continue
        block, cur = [s], s
        while True:
            nxt = next((t for t in order if 0.9 * s.size < t.base - cur.base < 2.0 * s.size and abs(t.size - s.size) < 0.3
                        and t.x0 < cur.x1 and t.x1 > s.x0 - 1 and abs(t.x0 - s.x0) < 6 * s.size and not _CAPTION.match(t.text())), None)
            if nxt is None:
                break
            block.append(nxt)
            cur = nxt
        count += 1
        x0, x1 = min(t.x0 for t in block), max(t.x1 for t in block)
        for t in segs:  # with the parts of a formula inside it
            if any(t is b for b in block) or not t.block and block[0].top <= t.base <= block[-1].bottom and x0 - 1 <= t.x0 and t.x1 <= x1 + 1:
                t.kind, t.block = "figure", count
    # small type in the text font: footnotes, references, quotations. Wide lines first, then their short last lines
    small = [s for s in order if not s.kind]
    for s in small:
        if s.family in families and s.width >= 0.4 * measure:
            s.kind = "main"
    for _ in range(3):
        for s in small:
            if not s.kind and s.family in families and any(t.kind == "main" and abs(t.size - s.size) < 0.3 and 0.5 * s.size < abs(t.base - s.base) < 2.2 * s.size and t.x0 - 4 * s.size <= s.x0 <= t.x1 for t in small):
                s.kind = "main"
    mains = _Rows([s for s in segs if s.kind == "main"])

    def continues(s):  # smaller type inside running text: beside it on the same line, or alone on the last line
        beside = mains.between(s.base - 0.5, s.base + 0.5)
        around = [t for t in mains.between(s.base - 2 * body, s.base + 2 * body) if abs(t.base - s.base) > body]
        return any(min(abs(s.x0 - t.x1), abs(t.x0 - s.x1)) < 1.2 * body for t in beside) or \
            any(abs(s.x0 - t.x0) < 1.5 * body and sum(u.width for u in around if abs(u.base - t.base) < 1) > 0.3 * measure for t in around)

    for s in small:
        if not s.kind:
            s.kind = "main" if s.family in families and s.size > 0.7 * body and continues(s) else "figure"


def _merge_rows(mains: list[_Seg], rest: list[_Seg], rules: list[_Rule], body: float) -> tuple[list[list[_Seg]], list[_Seg]]:
    """Segments of running text -> lines. Levels of a formula (fractions, limits, tall brackets) become one line.

    Fractions at the end of one line and at the start of the next can interlock, so whatever holds words
    keeps its own level: two groups with words on different baselines are never merged, except across a
    fraction bar.
    """
    mains = sorted(mains, key=lambda s: s.base)
    parent = list(range(len(mains)))

    def words(s):
        return sum("\u3040" <= g.c <= "\u9fff" for g in s.glyphs) >= 2 or sum(g.c.isascii() and g.c.isalpha() for g in s.glyphs) >= 14

    anchor = [i if words(s) else None for i, s in enumerate(mains)]

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def merge(i, j, force=False):
        i, j = find(i), find(j)
        if i == j or anchor[i] is not None and anchor[j] is not None and not force:
            return
        parent[j] = i
        if anchor[i] is None or anchor[j] is not None and mains[anchor[j]].width > mains[anchor[i]].width:
            anchor[i] = anchor[j]

    def collide(a, b):  # one stands above the other: two lines, unless a fraction bar says otherwise
        return any(min(g.x1, k.x1) - max(g.x0, k.x0) > 0.3 * min(g.size, k.size) for g in a.glyphs for k in b.glyphs)

    pairs = [(i, j) for i, a in enumerate(mains) for j in range(i + 1, len(mains)) if mains[j].base - a.base < 8 * body for b in [mains[j]]
             if b.top < a.bottom]
    for i, j in pairs:
        if abs(mains[i].base - mains[j].base) <= max(0.4, 0.05 * min(mains[i].size, mains[j].size)):
            merge(i, j, force=True)
    for bar in rules:
        if bar.kind != "bar":
            continue
        near = [i for i, s in enumerate(mains) if not s.tall and s.x1 > bar.x0 - 1.5 * body and s.x0 < bar.x1 + 1.5 * body]
        level = [i for i in near if -0.1 < (mains[i].base - bar.y) / mains[i].size < 0.75 and not mains[i].top > bar.y - 0.3 * mains[i].size]
        parts = [i for i in near if mains[i].x1 > bar.x0 and mains[i].x0 < bar.x1 and i not in level
                 and (0 <= bar.y - mains[i].base < 0.75 * mains[i].size or -0.1 * body <= mains[i].top - bar.y < 0.3 * mains[i].size)]
        for i in parts[1:] + level:
            merge(parts[0] if parts else level[0], i, force=True)
    for i, j in sorted(pairs, key=lambda p: max(mains[p[0]].x0, mains[p[1]].x0) - min(mains[p[0]].x1, mains[p[1]].x1)):
        a, b = mains[i], mains[j]
        if min(a.bottom, b.bottom) - max(a.top, b.top) > 0.1 * min(a.size, b.size) and not collide(a, b):
            merge(i, j)
    groups: dict[int, list[_Seg]] = defaultdict(list)
    for i, s in enumerate(mains):
        groups[find(i)].append(s)
    lines = sorted(groups.values(), key=lambda g: _level(g))
    right = max((s.x1 for s in mains), default=0.0)
    for above, ln in reversed(list(zip(lines, lines[1:]))):  # the number of a wide formula, pushed to the next line
        if len(ln) == 1 and _NUMBER.fullmatch(ln[0].text()) and ln[0].x1 > right - 3 * body and not any(words(s) for s in above) \
                and any(g.c in _OPERATORS for s in above for g in s.glyphs) and ln[0].top - max(s.bottom for s in above) < 1.2 * body:
            above += ln
            lines.remove(ln)
    left = []
    for s in rest:  # limits of sums and integrals, exponents of exponents
        best = None
        if s.size < 0.8 * body and not _is_ruby(s):
            for ln in lines:
                if not any(g.c in _OPERATORS for t in ln for g in t.glyphs):
                    continue
                away = min(math.hypot(max(t.top - s.bottom, s.top - t.bottom, 0.0), max(t.x0 - s.x1, s.x0 - t.x1, 0.0)) for t in ln)
                if away < 1.1 * body and (best is None or away < best[0]):
                    best = (away, ln)
        if best:
            best[1].append(s)
        else:
            left.append(s)
    return lines, left


def _level(segs: list[_Seg]) -> float:
    """Baseline that stands for a line: that of its widest segment."""
    return max(segs, key=lambda s: s.width).base


def _ordered(segs: list[_Seg], bars: list[_Rule]) -> list[_Glyph]:
    """Reading order inside one line: left to right; a fraction is read numerator first, then denominator."""
    top, bottom, left, right = min(s.top for s in segs), max(s.bottom for s in segs), min(s.x0 for s in segs), max(s.x1 for s in segs)
    bars = [b for b in bars if top <= b.y <= bottom and left - 2 <= b.x0 and b.x1 <= right + 2]
    pieces: list[list[_Glyph]] = []
    for s in segs:
        scripts: dict[int, list[_Glyph]] = defaultdict(list)
        _collect_scripts(s, scripts)
        cur: list[_Glyph] = []
        edge = 0.0
        for g in s.glyphs:
            if cur and g.x0 - edge > 0.12 * g.size:
                pieces.append(cur)
                cur = []
            own = _with_scripts(g, scripts)
            edge = max(k.x1 for k in own)
            cur += own
        pieces.append(cur)

    def arrange(items, bars):
        out = []
        while bars:
            bar = max(bars, key=lambda b: b.x1 - b.x0)
            bars = [b for b in bars if b is not bar]
            mine = [p for p in items if bar.x0 - 1.5 <= (p[0].x0 + max(g.x1 for g in p)) / 2 <= bar.x1 + 1.5]
            upper = [p for p in mine if p[0].base <= bar.y + 0.05 * p[0].size]
            lower = [p for p in mine if p[0].top >= bar.y - 0.45 * p[0].size and p not in upper]
            if not upper or not lower:
                continue
            taken = {id(p) for p in upper + lower}
            items = [p for p in items if id(p) not in taken]
            inner = [b for b in bars if b.x0 >= bar.x0 - 1 and b.x1 <= bar.x1 + 1]
            bars = [b for b in bars if b not in inner]
            whole = arrange(upper, [b for b in inner if b.y < bar.y]) + arrange(lower, [b for b in inner if b.y > bar.y])
            out.append((bar.x0, bar.y, whole))
        out += [(p[0].x0, p[0].base, p) for p in items]
        return [g for _, _, p in sorted(out, key=lambda t: (round(t[0], 1), t[1])) for g in p]

    return arrange(pieces, bars)


def _collect_scripts(s: _Seg, into: dict[int, list[_Glyph]]) -> None:
    for t in sorted(s.sats, key=lambda t: (t.x0, t.base)):
        into[id(t.host)] += t.glyphs
        _collect_scripts(t, into)


def _with_scripts(g: _Glyph, scripts: dict[int, list[_Glyph]]) -> list[_Glyph]:
    """A character with its sub- and superscripts, and theirs; the few that stand on its left come first."""
    before, after = [], []
    for t in scripts.get(id(g), ()):
        (before if t.x1 <= g.x0 + 0.3 * g.size and t.x0 < g.x0 else after).extend(_with_scripts(t, scripts))
    return [*before, g, *after]


def _trim_cells(glyphs: list[_Glyph]) -> None:
    """Where two cells of one row overlap, cut the blank side bearings of full-width symbols set solid."""
    by_row = sorted((g for g in glyphs if g.x1 - g.x0 > 0.3), key=lambda g: g.x0)  # not the empty cells inside ligatures
    for a, b in zip(by_row, by_row[1:]):
        if abs(a.base - b.base) > 0.1 * a.size or a.x1 <= b.x0 + 0.01:
            continue
        wide_a, wide_b = _is_wide_symbol(a), _is_wide_symbol(b)
        cut = a.x1 if wide_b and not wide_a else b.x0 if wide_a and not wide_b else (a.x1 + b.x0) / 2
        a.x1 = b.x0 = min(max(cut, a.x0 + 0.1), b.x1 - 0.1)


def _is_wide_symbol(g: _Glyph) -> bool:
    """Greek letters and operators on a full-width body, whose cell is much wider than their ink."""
    return g.x1 - g.x0 > 0.9 * g.size and ("\u0370" <= g.c <= "\u03ff" or "\u2190" <= g.c <= "\u22ff" or g.c in "＝＋－±×÷＜＞／｜・：；")


# ---------------------------------------------------------------- one sheet


def extract_sheet(page) -> SheetText:
    """Characters, lines and leaves of one PDF page (see the module docstring for roles and numbering).

    Leaf.printed comes from the slug line and is compared with the folio at the page foot. If the two
    disagree, `printed` stays None; folio_report() tells what was found.
    """
    geom = sheet_geom(page)
    main, other, frame = _read_glyphs(page, geom)
    hor, ver, boxes, images = _strokes(page, frame)
    trim, known = _trim_box(page, geom, frame, hor, ver)
    segs = _segments(main)
    gutter = _gutter(trim, segs, ver)
    if gutter is not None:  # a segment never spans the fold
        segs = [part for s in segs for part in _cut(s, gutter)]
    segs = _attach_scripts(segs)
    style = _style(page)
    body, families = style.body, style.families
    sheet = SheetText(page.number + 1, geom)
    if gutter is None:
        areas = [("single", trim)]
    else:
        areas = [("left", [trim[0], trim[1], gutter, trim[3]]), ("right", [gutter, trim[1], trim[2], trim[3]])]

    def within(cx, cy, r):
        return r[0] <= cx < r[2] and r[1] <= cy <= r[3]

    outside = [s for s in segs if not within((s.x0 + s.x1) / 2, s.base - 0.35 * s.size, trim)]
    if not known:  # no trim information: a slug line can still be recognised by its file name
        outside = [s for s in segs if re.search(r"\.ind[db]\b", s.text()) and s.base > 0.85 * frame.size[1]]
        outside += [s for s in segs if s not in outside and any(abs(s.base - o.base) < 0.5 for o in outside)]
    gone = {id(s) for s in outside}
    lines = _Builder(sheet, frame)
    foot: dict[str, _Seg] = {}
    for side, area in areas:
        mine = [s for s in segs if id(s) not in gone and within((s.x0 + s.x1) / 2, s.base - 0.35 * s.size, area)]
        leaf_h = area[3] - area[1]
        regions = _regions(boxes, images, area)
        folio = _find_folio(mine, area, body, side)
        if folio:
            foot[side] = folio
            mine.remove(folio)
        header = _find_header(mine, area, style, regions)
        mine = [s for s in mine if s not in header]
        rules = _classify_rules([(max(a, area[0]), min(b, area[2]), y) for a, b, y in hor
                                 if area[1] < y < area[3] and min(b, area[2]) - max(a, area[0]) > 3], mine)
        wide = sorted((s.width for s in mine if s.family in families), reverse=True)
        measure = wide[len(wide) // 4] if len(wide) > 7 else 0.75 * (area[2] - area[0])
        _mark_figures(mine, rules, regions, body, families, measure)
        loose = [s for s in mine if s.kind != "main" and not s.block]
        rows, loose = _merge_rows([s for s in mine if s.kind == "main"], loose, rules, body)
        captions = []
        for block in sorted({s.block for s in mine if s.block}):
            parts = [s for s in mine if s.block == block]
            size = max(parts, key=lambda s: s.width).size
            full = [s for s in parts if s.size >= 0.8 * size]
            lined, rest = _merge_rows(full, [s for s in parts if s.size < 0.8 * size], rules, size)
            captions += lined
            loose += rest
        bars = [r for r in rules if r.kind == "bar"]
        for s in header:
            lines.add(side, "header", _ordered([s], []))
        for number, row in enumerate(rows, 1):
            lines.add(side, "body", _ordered(row, bars), number)
        for row in captions:
            lines.add(side, "figure", _ordered(row, bars))
        for s in sorted(loose, key=lambda s: (round(s.base, 1), s.x0)):
            lines.add(side, "figure", _ordered([s], []))
        for run in _other_lines(other):
            box = frame.rect_to(quads_bbox([g.quad for g in run]))
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            if within(cx, cy, area):
                lines.add(side, "figure", run)
        if folio:
            lines.add(side, "folio", folio.glyphs)
        blank = not rows and not captions and not loose and not regions
        sheet.leaves.append(Leaf(side, frame.rect_back(area), blank=blank))
    for s in sorted(outside, key=lambda s: (s.base, s.x0)):
        cx = (s.x0 + s.x1) / 2
        side = "single" if gutter is None else "left" if cx < gutter else "right"
        role = "slug" if not trim[1] <= s.base <= trim[3] or not known else "mark"
        lines.add(side, role, _ordered([s], []))
    for check in folio_report(sheet):
        leaf = sheet.leaf(check.side)
        leaf.printed, leaf.printed_source = check.printed, check.source
    return sheet


def _cut(s: _Seg, x: float) -> list[_Seg]:
    left = [g for g in s.glyphs if (g.x0 + g.x1) / 2 < x]
    right = [g for g in s.glyphs if (g.x0 + g.x1) / 2 >= x]
    return [_make_seg(p) for p in (left, right) if p]


def _find_folio(segs, area, body, side) -> _Seg | None:
    """The page number printed on the leaf: a number standing alone at the foot (or head) of the page."""
    h, w = area[3] - area[1], area[2] - area[0]
    found = []
    for s in segs:
        text = s.text().strip("-–—―─・ ")
        if s.sats or not _FOLIO.fullmatch(text) or s.size > 1.3 * body:
            continue
        depth = (s.base - area[1]) / h
        if not (depth > 0.86 or depth < 0.10):
            continue
        rest = [t for t in segs if t is not s and abs(t.base - s.base) < 2.0 * s.size]
        beyond = [t for t in segs if (t.base > s.base + 1 if depth > 0.5 else t.base < s.base - 1)]
        if rest and depth > 0.5 or beyond:
            continue
        centre = ((s.x0 + s.x1) / 2 - area[0]) / w
        outer = side == "single" and not 0.3 < centre < 0.4 or side == "left" and centre < 0.55 or side == "right" and centre > 0.45
        if outer:
            found.append((depth < 0.5, s))
    found.sort(key=lambda t: t[0])
    return found[0][1] if found else None


def _find_header(segs, area, style: _Style, regions) -> list[_Seg]:
    """Running head: small type at the very top, clear of the text and of any figure."""
    h = area[3] - area[1]
    top = [s for s in segs if (s.base - area[1]) / h < 0.10 and s.size <= 0.92 * style.body]
    if not top:
        return []
    first = min(top, key=lambda s: s.base)
    row = sorted((s for s in top if abs(s.base - first.base) < 0.5 * first.size), key=lambda s: s.x0)
    if any(abs(s.base - y) < 0.3 and abs(s.size - size) < 0.2 for s in row for y, size in style.heads):
        return row  # stands where other pages have theirs
    below = [s.top for s in segs if s not in row and s.base > first.base + 0.5 * first.size]
    if below and min(below) - first.bottom < 0.8 * first.size:
        return []
    if any(r[1] < first.bottom and r[3] > first.top and any(r[0] < s.x1 and r[2] > s.x0 for s in row) for r in regions):
        return []
    return row


def _other_lines(glyphs: list[_Glyph]) -> list[list[_Glyph]]:
    """Lines of vertical, turned or oblique text."""
    out: list[list[_Glyph]] = []
    for g in glyphs:
        for run in reversed(out):
            p = run[-1]
            if p.font == g.font and abs(p.size - g.size) < 0.1 and abs(p.base - g.base) < 0.3 * g.size and -0.5 * g.size < g.x0 - p.x1 < 0.8 * g.size:
                run.append(g)
                break
        else:
            out.append([g])
    return out


class _Builder:
    """Appends finished lines to a SheetText and turns cells back into canonical quads."""

    def __init__(self, sheet: SheetText, frame: _Frame):
        self.sheet, self.frame = sheet, frame

    def add(self, side: str, role: str, glyphs: list[_Glyph], no: int | None = None) -> None:
        if not glyphs:
            return
        chars, start, index = self.sheet.chars, len(self.sheet.chars), len(self.sheet.lines)
        if glyphs[0].quad is None:
            _trim_cells(glyphs)
        prev = None
        for g in glyphs:
            quad = g.quad or self.frame.quad_back(g.x0, g.top, g.x1, g.bottom)
            if prev is not None and (g.space or g.quad is None and g.x0 - prev.x1 > (0.8 + 0.5 * (g.half + prev.half)) * max(g.size, prev.size)):
                if g.quad is None and g.x0 >= prev.x1 and abs(g.base - prev.base) < 0.3 * prev.size:
                    gap = self.frame.quad_back(prev.x1, prev.top, g.x0, prev.bottom)
                else:
                    gap = [quad[0], quad[1], quad[0], quad[1], quad[4], quad[5], quad[4], quad[5]]
                chars.append(Char(g.space or " ", [float(v) for v in gap], index, prev.font, prev.size))
            chars.append(Char(g.c, [float(v) for v in quad], index, g.font.split("+")[-1], g.size, g.bold, g.italic, g.sup, g.sub))
            prev = g
        rect = quads_bbox(c.quad for c in chars[start:] if not c.c.isspace())
        self.sheet.lines.append(Line(side, start, len(chars), rect, role, no))


# ---------------------------------------------------------------- folios


@dataclass
class FolioCheck:
    """What is known about the page number of one leaf."""

    side: str
    slug: str | None  # from the slug line outside the trimmed page
    foot: str | None  # printed on the page itself
    printed: str | None  # the value to use; None when unknown or contradictory
    source: str | None  # slug | folio | None
    agree: bool | None  # None when only one of the two exists
    note: str = ""  # Japanese, for the user


def _slug_numbers(sheet: SheetText) -> list[tuple[str, str | None]]:
    out = []
    for ln in sheet.lines:
        if ln.role == "slug":
            text = sheet.line_text(ln).strip()
            if re.search(r"\d[/:]\d", text):  # date and time
                continue
            m = _SLUG_PAIR.search(text)
            if m and (m.group(2) or re.search(r"\.ind[db]\b", text)):
                out.append((m.group(1).lower(), m.group(2).lower() if m.group(2) else None))
    return list(dict.fromkeys(out))


def folio_report(sheet: SheetText) -> list[FolioCheck]:
    """Compare the folios in the slug line with those printed on the leaves; nothing is corrected silently."""
    foot = {}
    for ln in sheet.lines:
        if ln.role == "folio":
            foot[ln.side] = sheet.line_text(ln).strip("-–—―─・ ").lower()
    sides = [lf.side for lf in sheet.leaves]
    slugs = _slug_numbers(sheet)
    slug: dict[str, str] = {}
    trouble = ""
    if len(slugs) > 1:
        trouble = "欄外の表示に頁番号が複数組あり，どれが正しいか判断できません。"
    elif slugs:
        a, b = slugs[0]
        if len(sides) == 1:
            slug = {} if b and b != a else {"single": a}
            trouble = "1頁の面ですが，欄外の表示には2頁分の番号があります。" if not slug else ""
        elif b:
            slug = {"left": a, "right": b}
            if a.isdigit() and b.isdigit() and int(b) != int(a) + 1:
                trouble = f"欄外の頁番号「{a}-{b}」が連続していません。"
        else:
            holders = [s for s, v in foot.items() if v == a] or [lf.side for lf in sheet.leaves if not lf.blank]
            if len(holders) == 1:
                slug = {holders[0]: a}
            elif a.isdigit():
                slug = {"right" if int(a) % 2 else "left": a}
    out = []
    for side in sides:
        s, f = slug.get(side), foot.get(side)
        if s and f and s != f:
            out.append(FolioCheck(side, s, f, None, None, False, f"欄外の表示は{s}頁，紙面のノンブルは{f}頁で，一致しません。確認してください。"))
        elif trouble and s:
            out.append(FolioCheck(side, s, f, f, "folio" if f else None, None, trouble))
        elif s:
            out.append(FolioCheck(side, s, f, s, "slug", True if f else None))
        else:
            out.append(FolioCheck(side, None, f, f, "folio" if f else None, None, trouble or ("" if f else "頁番号が見つかりません。")))
    return out


# ---------------------------------------------------------------- folding of look-alike characters


_OLD_NEW = {}
for _pair in ("髙高 﨑崎 澤沢 邊辺 邉辺 濱浜 國国 學学 體体 數数 變変 實実 圓円 廣広 觀観 關関 點点 獨独 續続 臺台 傳伝 會会 氣気 單単 圖図 聲声 屬属 "
              "總総 轉転 當当 發発 繪絵 經経 區区 壓圧 應応 樣様 頰頬 剝剥 塡填 蟬蝉 瘦痩 顚顛 禱祷 噓嘘 搔掻 繫繋 摑掴 攪撹 蠟蝋 鷗鴎 軀躯 醬醤 麴麹 靱靭 "
              "亞亜 惡悪 圍囲 醫医 爲為 營営 榮栄 驛駅 鹽塩 奧奥 假仮 價価 畫画 擴拡 覺覚 據拠 擧挙 狹狭 勳勲 徑径 莖茎 輕軽 縣県 險険 驗験 嚴厳 號号 濟済 劑剤 雜雑 參参 "
              "慘惨 絲糸 齒歯 兒児 濕湿 釋釈 壽寿 收収 從従 澁渋 獸獣 縱縦 處処 敍叙 稱称 燒焼 證証 剩剰 淨浄 狀状 條条 疊畳 穰穣 眞真 盡尽 圖図 樞枢 聲声 靜静 齊斉 攝摂 "
              "專専 戰戦 淺浅 錢銭 潛潜 雙双 壯壮 搜捜 爭争 裝装 臟臓 藏蔵 對対 帶帯 滯滞 擇択 擔担 膽胆 團団 彈弾 斷断 遲遅 晝昼 蟲虫 廳庁 聽聴 鐵鉄 燈灯 黨党 鬪闘 "
              "德徳 腦脳 惱悩 廢廃 拜拝 賣売 麥麦 拂払 佛仏 竝並 寶宝 豐豊 襃褒 萬万 滿満 默黙 藥薬 譯訳 豫予 餘余 與与 謠謡 來来 亂乱 覽覧 龍竜 兩両 獵猟 綠緑 壘塁 勵励 禮礼 "
              "靈霊 齡齢 戀恋 爐炉 勞労 樓楼 灣湾 ⻑長 ⻄西 ⻘青 ⻝食 ⻩黄 ⻭歯 ⻤鬼").split():
    _OLD_NEW[_pair[0]] = _pair[1]
_HYPHENS = "-‐‑‒–—―−─━－﹣﹘⁃"
_FOLD = {**_OLD_NEW, **{c: "-" for c in _HYPHENS}, **{c: "・" for c in "·•⋅∙‧･"}, "、": ",", "。": ".", "〜": "~", "～": "~", "∼": "~", "˜": "~",
         "“": '"', "”": '"', "″": '"', "‘": "'", "’": "'", "′": "'", "｀": "`", "ß": "β", "∆": "Δ", "∑": "Σ", "∏": "Π", "ϕ": "φ", "ϵ": "ε", "ϑ": "θ", "∥": "‖"}
_SUPERSCRIPT = set("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ")
_SUBSCRIPT = set("₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")


@lru_cache(maxsize=8192)
def _fold(c: str) -> str:
    """Folded form of one character; may be longer (ligatures) and is always decomposed."""
    if "\ufe00" <= c <= "\ufe0f" or "\U000e0100" <= c <= "\U000e01ef":  # variation selectors
        return ""
    c = _FOLD.get(c, c)
    out = "".join(_FOLD.get(k, k) for k in unicodedata.normalize("NFKC", c) if not k.isspace())
    return unicodedata.normalize("NFD", out)


def _difference(paper: str, quote: str) -> str:
    """Japanese name of the kind of difference between what is printed and what the candidate quotes."""
    both = paper + quote
    if any(c in _SUPERSCRIPT or c in _SUBSCRIPT for c in both):
        return "上付き・下付き文字の書き方"
    if any("\ufb00" <= c <= "\ufb06" for c in both):
        return "合字"
    if "µ" in both:
        return "µ（単位記号）とμ（ギリシャ文字）"
    if any(c in _OLD_NEW or "\uf900" <= c <= "\ufaff" or "\u2e80" <= c <= "\u2fdf" or "\ufe00" <= c <= "\ufe0f" or c >= "\U000e0100" for c in both):
        return "旧字体・異体字"
    if any(c in _HYPHENS for c in paper) and any(c in _HYPHENS for c in quote):
        return "負号・ハイフン・ダッシュ"
    if any(c in "、。，．" for c in both):
        return "句読点の種類"
    if any(c in "“”″‘’′\"'" for c in both):
        return "引用符・プライム記号"
    if unicodedata.normalize("NFKC", paper) == unicodedata.normalize("NFKC", quote):
        return "全角・半角"
    return "似た記号"


# ---------------------------------------------------------------- searching


@dataclass
class HitPart:
    """The piece of a hit on one line (or one level of a formula)."""

    sheet: int
    side: str
    printed: str | None
    line_no: int | None
    role: str  # body | figure
    text: str
    quad: Quad


@dataclass
class Hit:
    """One place in the document.

    `parts` is complete: one entry per line, each naming its own sheet and side, because running text may
    continue from one leaf or sheet to the next. `sheet`, `side`, `printed`, `quads`, `rect`, `line_no`
    describe the leaf on which the match starts and leave out what lies on a later leaf; check
    `continues` before using them alone. `caret` (x, y_top, y_bottom) is set when an edge was asked for,
    and belongs to `caret_part`; it is None for vertical or turned text.
    """

    sheet: int
    side: str
    printed: str | None
    quads: list[Quad]
    rect: Rect
    caret: tuple[float, float, float] | None
    line_no: int | None
    context_before: str
    context_after: str
    exact: bool
    notes: list[str]
    parts: list[HitPart]
    text: str = ""  # as printed, without white space
    role: str = "body"
    caret_part: int | None = None  # index into parts

    @property
    def continues(self) -> bool:
        return any((p.sheet, p.side) != (self.sheet, self.side) for p in self.parts)


@dataclass
class Located:
    """Result of a search.

    unique     exactly one place satisfies the quotation and every filter that was given
    ambiguous  the user has to choose: several places do, or none does and `hits` shows the nearest ones
               with notes telling which statement of the candidate the paper contradicts
    none       the quotation is not in the document
    """

    status: str
    hits: list[Hit]
    notes: list[str] = field(default_factory=list)
    total: int = 0  # number of places before the list was cut to MAX_HITS

    @property
    def hit(self) -> Hit | None:
        return self.hits[0] if self.status == "unique" else None


@dataclass
class _Flow:
    """Text that really continues: (sheet index, char index) for every non-blank character."""

    where: list[tuple[int, int]]
    text: str = ""
    folded: str = ""
    fold_start: list[int] = field(default_factory=list)  # position in `folded` of each character, plus the end


def _clean(text: str) -> str:
    text = "".join(c for c in text or "" if not c.isspace() and unicodedata.category(c) not in ("Cc", "Cf"))
    return re.sub(r"√\|{2,}", "√", text)


class ChapterText:
    """Searchable text of a document. Every match leads back to the original glyphs."""

    def __init__(self, sheets: list[SheetText]):
        self.sheets = list(sheets)
        self._leaf = {(i, lf.side): lf for i, s in enumerate(self.sheets) for lf in s.leaves}
        self._flows = [f for f in self._build_flows() if f.where]
        for f in self._flows:
            f.text = "".join(self.sheets[i].chars[k].c for i, k in f.where)
            parts, at = [], 0
            for c in f.text:
                f.fold_start.append(at)
                folded = _fold(c)
                parts.append(folded)
                at += len(folded)
            f.fold_start.append(at)
            f.folded = "".join(parts)

    # -- flows

    def _build_flows(self) -> list[_Flow]:
        """Body text of all leaves in order; footnotes, captions and labels apart from it."""
        sizes: Counter = Counter()
        for s in self.sheets:
            for ln in s.lines:
                if ln.role == "body":
                    sizes[round(self._size(s, ln), 1)] += ln.end - ln.start
        body = sizes.most_common(1)[0][0] if sizes else 0
        leaves = [(i, lf.side) for i, s in enumerate(self.sheets) for lf in s.leaves]
        rows = {key: [ln for ln in self.sheets[key[0]].lines if ln.side == key[1] and ln.role == "body"] for key in leaves}
        main, apart = _Flow([]), []
        filled = [key for key in leaves if rows[key]]
        for n, key in enumerate(filled):
            sheet, mine = self.sheets[key[0]], rows[key]
            cut = len(mine)
            while cut and self._largest(sheet, mine[cut - 1]) < 0.93 * body:
                cut -= 1
            if 0 < cut < len(mine) and self._largest(sheet, mine[cut]) > 0.86 * body:
                # a parenthesis in slightly smaller type may fill the last lines; a footnote stands apart
                levels = [self._level(sheet, ln) for ln in mine]
                steps = sorted(b - a for a, b in zip(levels, levels[1:]))
                if levels[cut] - levels[cut - 1] < 1.25 * steps[len(steps) // 2]:
                    cut = len(mine)
            follows_small = False
            if n + 1 < len(filled):
                nxt = filled[n + 1]
                follows_small = self._largest(self.sheets[nxt[0]], rows[nxt][0]) < 0.93 * body
            if cut == 0 or follows_small:  # a reference list that runs on, not a footnote
                cut = len(mine)
            main.where += self._places(key[0], mine[:cut])
            if cut < len(mine):
                apart.append(_Flow(self._places(key[0], mine[cut:])))
        for i, s in enumerate(self.sheets):
            lines = [ln for ln in s.lines if ln.role == "figure"]
            used: set[int] = set()
            for ln in lines:
                if id(ln) in used:
                    continue
                block, cur, size = [ln], ln, self._size(s, ln)
                used.add(id(ln))
                if _CAPTION.match(s.line_text(ln)):
                    while True:
                        nxt = next((t for t in lines if id(t) not in used and self._follows(s, ln, cur, t, size)), None)
                        if nxt is None:
                            break
                        used.add(id(nxt))
                        block.append(nxt)
                        cur = nxt
                apart.append(_Flow(self._places(i, block)))
        return [main, *apart]

    def _follows(self, s: SheetText, first: Line, cur: Line, t: Line, size: float) -> bool:
        step = self._level(s, t) - self._level(s, cur)
        return (t.side == cur.side and 0.8 * size < step < 2.0 * size and abs(self._size(s, t) - size) < 0.3
                and abs(t.rect[0] - first.rect[0]) < 6 * size and t.rect[0] < cur.rect[2] and not _CAPTION.match(s.line_text(t)))

    @staticmethod
    def _level(sheet: SheetText, line: Line) -> float:
        """Baseline of a line: the one most of its characters stand on."""
        return Counter(round(_baseline(c), 1) for c in sheet.chars[line.start:line.end] if not c.c.isspace()).most_common(1)[0][0]

    @staticmethod
    def _largest(sheet: SheetText, line: Line) -> float:
        """Largest size used for at least two characters of the line."""
        sizes = sorted((c.size for c in sheet.chars[line.start:line.end] if not c.c.isspace()), reverse=True)
        return sizes[min(1, len(sizes) - 1)] if sizes else 0.0

    @staticmethod
    def _size(sheet: SheetText, line: Line) -> float:
        count = Counter(round(c.size, 1) for c in sheet.chars[line.start:line.end] if not c.c.isspace())
        return count.most_common(1)[0][0] if count else 0.0

    def _places(self, i: int, lines: list[Line]) -> list[tuple[int, int]]:
        chars = self.sheets[i].chars
        return [(i, k) for ln in lines for k in range(ln.start, ln.end) if not chars[k].c.isspace()]

    # -- matching

    def _exact(self, quote: str):
        for f in self._flows:
            at = f.text.find(quote)
            while at >= 0:
                yield f, at, at + len(quote)
                at = f.text.find(quote, at + 1)

    def _folded(self, quote: str):
        """Matches after folding; they must start and end at the border of an original character."""
        folded = "".join(_fold(c) for c in quote)
        if not folded:
            return
        for f in self._flows:
            at = f.folded.find(folded)
            while at >= 0:
                a = bisect.bisect_left(f.fold_start, at)
                b = bisect.bisect_left(f.fold_start, at + len(folded))
                if b < len(f.fold_start) and f.fold_start[a] == at and f.fold_start[b] == at + len(folded):
                    while a + 1 < b and f.fold_start[a + 1] == at:  # characters that fold to nothing
                        a += 1
                    if self._scripts_agree(f, a, b, quote):
                        yield f, a, b
                at = f.folded.find(folded, at + 1)

    def _char(self, f: _Flow, k: int) -> Char:
        i, c = f.where[k]
        return self.sheets[i].chars[c]

    def _pairs(self, f: _Flow, a: int, b: int, quote: str):
        """(printed characters, quoted characters) in the smallest groups that fold to the same thing."""
        k, q = a, 0
        while k < b or q < len(quote):
            k0, q0, left, right = k, q, "", ""
            while True:
                if len(left) <= len(right) and k < b:
                    left += _fold(self._char(f, k).c)
                    k += 1
                elif q < len(quote):
                    right += _fold(quote[q])
                    q += 1
                else:
                    k = b
                if left == right or k >= b and q >= len(quote):
                    break
            yield k0, k, quote[q0:q]

    def _scripts_agree(self, f, a, b, quote) -> bool:
        """A superscript in the quotation must be one on paper too: 10³ is not 103."""
        for k0, k1, part in self._pairs(f, a, b, quote):
            chars = [self._char(f, k) for k in range(k0, k1)]
            if any(c in _SUPERSCRIPT for c in part) and not all(c.sup or c.c in _SUPERSCRIPT for c in chars):
                return False
            if any(c in _SUBSCRIPT for c in part) and not all(c.sub or c.c in _SUBSCRIPT for c in chars):
                return False
        return True

    def _notes(self, f, a, b, quote) -> list[str]:
        """What had to be overlooked for this match, in words for the user."""
        kinds: dict[str, list[str]] = {}
        for k0, k1, part in self._pairs(f, a, b, quote):
            chars = [self._char(f, k) for k in range(k0, k1)]
            paper = "".join(c.c for c in chars)
            if paper != part:
                kinds.setdefault(_difference(paper, part), []).append(f"紙面「{paper}」／候補「{part}」")
            elif any(c.sup for c in chars):
                kinds.setdefault("上付き文字", []).append(f"紙面では「{paper}」が上付き")
            elif any(c.sub for c in chars):
                kinds.setdefault("下付き文字", []).append(f"紙面では「{paper}」が下付き")
        first, last = self._char(f, a), self._char(f, b) if b < len(f.where) else None
        if _advance_of(first) < 0.02 or last is not None and _advance_of(last) < 0.02:
            kinds["合字"] = ["引用の端が，紙面で1文字にまとめて印刷された文字の途中にあります"]
        return [f"表記の違い（{kind}）：" + "、".join(list(dict.fromkeys(found))[:4]) for kind, found in kinds.items()]

    def _context(self, f: _Flow, a: int, b: int, before: str, after: str) -> tuple[bool | None, bool | None, bool]:
        """(before fits, after fits, folding was needed); None when that side was not given."""
        fits: list[bool | None] = []
        folded = False
        for given, plain, soft in (
            (before, lambda t: f.text.endswith(t, 0, a), lambda t: f.folded.endswith(t, 0, f.fold_start[a])),
            (after, lambda t: f.text.startswith(t, b), lambda t: f.folded.startswith(t, f.fold_start[b])),
        ):
            if not given:
                fits.append(None)
            elif plain(given):
                fits.append(True)
            else:
                ok = bool(t := "".join(_fold(c) for c in given)) and soft(t)
                fits.append(ok)
                folded |= ok
        return fits[0], fits[1], folded

    def locate(self, quote: str, before: str = "", after: str = "", sheet: int | None = None, side: str | None = None,
               printed: str | None = None, edge: str | None = None) -> Located:
        """Find a quotation. Only status "unique" may be used without asking the user (see Located).

        Line breaks and white space are ignored, nothing else. If no place satisfies the quotation and all
        filters to the letter, look-alike characters are folded; such hits have exact=False and a note.
        Plain digits that are printed as a super- or subscript count as such a difference.
        `edge` "before"/"after" asks for a caret at the start or the end of the quotation.
        """
        q, before, after = _clean(quote), _clean(before), _clean(after)
        if not q:
            return Located("none", [], ["引用が空です。"])
        want = {"sheet": sheet, "side": side, "printed": str(printed).strip().lower() if printed not in (None, "") else None}
        found = [self._check(f, a, b, q, before, after, want) for f, a, b in self._exact(q)]
        good = [m for m in found if not m[1]]
        if not good:
            known = {(id(m[0][0]), m[0][1], m[0][2]) for m in found}
            soft = [self._check(f, a, b, q, before, after, want) for f, a, b in self._folded(q) if (id(f), a, b) not in known]
            good = [m for m in soft if not m[1]]
            if good and found:  # the letters occur elsewhere, so the likeness here proves little
                listed = good + sorted(found, key=lambda m: len(m[1]))
                return self._answer("ambiguous", listed, q, edge, ["引用と同じ文字列は指定と異なる場所にだけあり，指定の場所には表記の似た箇所があります。"])
            found += soft
        if good:
            return self._answer("unique" if len(good) == 1 else "ambiguous", good, q, edge,
                                [] if len(good) == 1 else [f"条件に合う箇所が{len(good)}か所あります。"])
        if not found:
            return Located("none", [], ["引用と一致する箇所がありません。"])
        least = min(len(m[1]) for m in found)
        nearest = [m for m in found if len(m[1]) == least]
        return self._answer("ambiguous", nearest, q, edge, ["引用と一致する文字列はありますが，指定された条件と合いません。"])

    def _check(self, f, a, b, quote, before, after, want):
        """One match with the statements of the candidate that it contradicts."""
        against: list[str] = []
        notes: list[str] = []
        first, last, folded = self._context(f, a, b, before, after)
        if first is False:
            against.append("直前の文字が候補の「前の文脈」と一致しません。")
        if last is False:
            against.append("直後の文字が候補の「後の文脈」と一致しません。")
        if folded:
            notes.append("前後の文脈は，全角・半角などの違いを無視して照合しました。")
        leaves = dict.fromkeys((i, self._side(i, c)) for i, c in f.where[a:b])
        against += min((self._wrong_leaf(key, want) for key in leaves), key=len)  # one leaf must satisfy all filters
        return (f, a, b), against, notes, folded, quote

    def _wrong_leaf(self, key: tuple[int, str], want: dict) -> list[str]:
        """Statements about sheet, side and page that do not hold for this leaf."""
        out = []
        sheet, side, page = self.sheets[key[0]].sheet, key[1], self._leaf[key].printed
        if want["sheet"] is not None and sheet != want["sheet"]:
            out.append(f"候補はPDFの{want['sheet']}面としていますが，この箇所は{sheet}面です。")
        if want["side"] and side != want["side"]:
            out.append(f"候補は{_SIDE_JA.get(want['side'], want['side'])}としていますが，この箇所は{_SIDE_JA[side]}です。")
        if want["printed"] and (page or "").lower() != want["printed"]:
            out.append(f"候補は{want['printed']}頁としていますが，" + (f"この箇所は{page}頁です。" if page else "この面の印刷頁が確定していません。"))
        return out

    def _side(self, i: int, c: int) -> str:
        s = self.sheets[i]
        return s.lines[s.chars[c].line].side

    def _answer(self, status, matches, quote, edge, notes) -> Located:
        hits = [self._hit(m, edge) for m in matches[:MAX_HITS]]
        if len(matches) > MAX_HITS:
            notes = [*notes, f"一覧には先頭の{MAX_HITS}か所だけを示します。"]
        return Located(status, hits, notes, len(matches))

    def _hit(self, match, edge) -> Hit:
        (f, a, b), against, notes, folded, quote = match
        differences = self._notes(f, a, b, quote)
        parts, chars_of = [], []
        for i, group in _line_pieces(self.sheets, f.where[a:b]):
            s = self.sheets[i]
            chars = [s.chars[k] for k in group]
            line = s.lines[chars[0].line]
            parts.append(HitPart(s.sheet, line.side, self._leaf[(i, line.side)].printed, line.no, line.role,
                                 "".join(c.c for c in chars), _union_quad(chars)))
            chars_of.append(chars)
        head = parts[0]
        here = [p for p in parts if (p.sheet, p.side) == (head.sheet, head.side)]
        caret, caret_part, extra = None, None, []
        if edge in ("before", "after"):
            caret_part = 0 if edge == "before" else len(parts) - 1
            quad = parts[caret_part].quad
            if abs(quad[1] - quad[3]) < 0.01 and quad[2] > quad[0] and quad[5] > quad[1] and not _is_vertical(self.sheets, f, a):
                caret = (quad[0] if edge == "before" else quad[2], quad[1], quad[5])
            else:
                extra = ["縦書きまたは回転した文字のため，挿入位置は手で指定してください。"]
        if len(here) < len(parts):
            extra.append("この箇所は次の頁へ続いています。")
        return Hit(head.sheet, head.side, head.printed, [p.quad for p in here], quads_bbox([p.quad for p in here]), caret, head.line_no,
                   f.text[max(0, a - 12):a], f.text[b:b + 12], not differences and not folded, [*against, *differences, *notes, *extra], parts,
                   f.text[a:b], head.role, caret_part)


_SIDE_JA = {"left": "左頁", "right": "右頁", "single": "単独の頁"}


def _advance_of(c: Char) -> float:
    """Width of the cell; zero for the second letter of a ligature that the PDF stores as one glyph."""
    return math.dist(c.quad[0:2], c.quad[2:4])


def _is_vertical(sheets, f: _Flow, a: int) -> bool:
    """Vertical writing keeps upright cells, so it shows only in the line: taller than wide."""
    i, c = f.where[a]
    s = sheets[i]
    line = s.lines[s.chars[c].line]
    solid = [ch for ch in s.chars[line.start:line.end] if not ch.c.isspace()]
    return len(solid) > 1 and abs(solid[1].quad[0] - solid[0].quad[0]) < 0.1 and solid[1].quad[1] > solid[0].quad[1]


def _line_pieces(sheets: list[SheetText], places: list[tuple[int, int]]):
    """Split matched characters where the line changes, and inside a formula where the level changes."""
    out: list[tuple[int, list[int]]] = []
    base = 0.0
    for i, k in places:
        c = sheets[i].chars[k]
        fits = False
        if out and out[-1][0] == i:
            p = sheets[i].chars[out[-1][1][-1]]
            small = c.sup or c.sub or p.sup or p.sub or c.size < 0.8 * p.size or p.size < 0.8 * c.size
            gap = math.dist(p.quad[2:4], c.quad[0:2]) if small is False else 0.0
            level = _baseline(c)
            fits = p.line == c.line and (small or abs(level - base) < 0.15 * c.size) and gap < 2.5 * max(c.size, p.size)
        if fits:
            out[-1][1].append(k)
        else:
            out.append((i, [k]))
        if not (c.sup or c.sub):
            base = _baseline(c)
    return out


def _baseline(c: Char) -> float:
    """Distance of the baseline along the page, read back from the cell (only differences matter)."""
    q = c.quad
    if abs(q[1] - q[3]) < 0.01 and abs(q[0] - q[4]) < 0.01:
        return q[1] + ASCENT * c.size if q[5] > q[1] else q[1] - ASCENT * c.size
    n = math.dist((q[0], q[1]), (q[4], q[5])) or 1.0
    ux, uy = (q[4] - q[0]) / n, (q[5] - q[1]) / n
    return q[0] * ux + q[1] * uy + ASCENT * c.size


def _union_quad(chars: list[Char]) -> Quad:
    """Smallest cell around characters of one line, in the direction in which they are written."""
    q = max(chars, key=_advance_of).quad
    n = math.dist((q[0], q[1]), (q[2], q[3]))
    dx, dy = ((q[2] - q[0]) / n, (q[3] - q[1]) / n) if n > 1e-6 else (1.0, 0.0)
    # signed coordinates along the writing direction and across it, measured from a corner of that character
    along, across = [], []
    for c in chars:
        for j in range(0, 8, 2):
            x, y = c.quad[j] - q[0], c.quad[j + 1] - q[1]
            along.append(x * dx + y * dy)
            across.append(-x * dy + y * dx)
    a0, a1, b0, b1 = min(along), max(along), min(across), max(across)
    if (q[4] - q[0]) * -dy + (q[5] - q[1]) * dx < 0:  # mirrored text
        b0, b1 = b1, b0

    def point(a, b):
        return [q[0] + a * dx - b * dy, q[1] + a * dy + b * dx]

    return [*point(a0, b0), *point(a1, b0), *point(a0, b1), *point(a1, b1)]


# ---------------------------------------------------------------- underlines


@dataclass
class Underline:
    """A phrase the typesetter underlined (emphasis in the text, not an index mark)."""

    text: str
    quads: list[Quad]  # one per line
    side: str
    line_no: int | None  # line on which it starts
    role: str = "body"
    continues: bool = False  # runs to the very end of its leaf; the next leaf may hold the rest


def underlines(page, sheet_text: SheetText) -> list[Underline]:
    """Typeset thin underlines below the text, as phrases; pieces that wrap to the next line are joined.

    Fraction bars, table rules, footnote rules and strokes of figures are left out. The underlines are
    emphasis chosen by author or translator; use them as suggestions, nothing more.
    """
    main = Counter(_turn((c.quad[2] - c.quad[0], c.quad[3] - c.quad[1])) for c in sheet_text.chars if c.quad[2:4] != c.quad[0:2])
    main.pop(None, None)
    frame = _Frame(sheet_text.geom.width, sheet_text.geom.height, main.most_common(1)[0][0] if main else 0)
    hor, _, _, _ = _strokes(page, frame)
    cells = []  # per searchable line: (chars index, x0, x1, base, size) in the reading frame
    for ln in sheet_text.lines:
        if ln.role in ("body", "figure"):
            row = []
            for k in range(ln.start, ln.end):
                c = sheet_text.chars[k]
                x0, y0 = frame.to(c.quad[0], c.quad[1])
                x1, y1 = frame.to(c.quad[2], c.quad[3])
                if abs(y0 - y1) < 0.05 and not c.c.isspace():
                    row.append((k, x0, x1, y0 + ASCENT * c.size, c.size))
            if row:
                cells.append((ln, row))
    strokes: list[list[float]] = []  # a rule is often drawn in pieces, one for each change of font
    for x0, x1, y in sorted(hor, key=lambda h: (round(h[2], 1), h[0])):
        if strokes and abs(strokes[-1][2] - y) < 0.15 and x0 - strokes[-1][1] < 0.3:
            strokes[-1][1] = max(strokes[-1][1], x1)
        else:
            strokes.append([x0, x1, y])
    pieces = []
    for x0, x1, y in strokes:
        if x1 - x0 < 3:
            continue
        best = None
        for ln, row in cells:
            under = [t for t in row if x0 - 0.5 <= (t[1] + t[2]) / 2 <= x1 + 0.5]
            flat = [t for t in under if 0.03 <= (y - t[3]) / t[4] <= 0.28]
            if not flat or sum(t[2] - t[1] for t in under) < 0.7 * (x1 - x0):
                continue
            # the rule also runs under the empty half of a full-width bracket or comma
            first, last = min(under, key=lambda t: t[1]), max(under, key=lambda t: t[2])
            free_0 = 0.4 + 0.5 * (sheet_text.chars[first[0]].c in _RIGHT_HALF)
            free_1 = 0.6 + 0.5 * (sheet_text.chars[last[0]].c in _LEFT_HALF)
            if abs(first[1] - x0) < free_0 * flat[0][4] and abs(last[2] - x1) < free_1 * flat[-1][4]:
                best = (ln, under)
        if best is None:
            continue
        ln, under = best
        size = max(t[4] for t in under)
        # a character hanging directly below the rule is a denominator, so the rule is a fraction bar
        blocked = any(t[3] - y > 0.5 * t[4] and (t[3] - ASCENT * t[4]) - y < 0.25 * size and x0 - 0.5 <= (t[1] + t[2]) / 2 <= x1 + 0.5
                      for _, row in cells for t in row)
        if not blocked:
            pieces.append((sheet_text.lines.index(ln), [t[0] for t in under]))
    pieces.sort(key=lambda p: (p[0], p[1][0]))
    phrases: list[list[tuple[int, list[int]]]] = []
    solid = [k for k, c in enumerate(sheet_text.chars) if not c.c.isspace()]
    rank = {k: r for r, k in enumerate(solid)}
    for i, ks in pieces:
        if phrases:
            j, last = phrases[-1][-1]
            a, b = sheet_text.lines[j], sheet_text.lines[i]
            if rank[ks[0]] <= rank[last[-1]]:  # the same rule drawn twice
                continue
            if rank[ks[0]] == rank[last[-1]] + 1 and a.side == b.side and a.role == b.role and (i == j or a.role == "body" or abs(a.rect[0] - b.rect[0]) < 20):
                phrases[-1].append((i, ks))
                continue
        phrases.append([(i, ks)])
    ends = {ln.side: ln.end for ln in sheet_text.lines if ln.role == "body"}  # last body line of each leaf
    out = []
    for phrase in phrases:
        merged: dict[int, list[int]] = defaultdict(list)
        for i, ks in phrase:
            merged[i] += ks
        first = sheet_text.lines[phrase[0][0]]
        chars = [sheet_text.chars[k] for _, ks in phrase for k in ks]
        out.append(Underline("".join(c.c for c in chars), [_union_quad([sheet_text.chars[k] for k in ks]) for ks in merged.values()],
                             first.side, first.no, first.role, first.role == "body" and phrase[-1][1][-1] + 1 == ends.get(first.side)))
    return out


# ---------------------------------------------------------------- selection by pointer


@dataclass
class Selection:
    text: str
    quads: list[Quad]  # one per line
    side: str
    line_no: int | None
    chars: list[int]  # indices into SheetText.chars


def selection(sheet_text: SheetText, side: str, p0: tuple[float, float], p1: tuple[float, float]) -> Selection | None:
    """Characters between two pointer positions, in reading order and inside one leaf.

    A position belongs to the nearest line and to the nearest gap between characters there. If both
    positions are on body text, captions and labels in between are left out.
    """
    lines = [ln for ln in sheet_text.lines if ln.side == side and ln.role in ("body", "figure")]
    if not lines:
        return None

    def gap(p) -> tuple[int, Line]:
        best = None
        for ln in lines:
            for k in range(ln.start, ln.end):
                q = sheet_text.chars[k].quad
                r = quad_bbox(q)
                away = math.hypot(max(r[0] - p[0], 0, p[0] - r[2]), 3 * max(r[1] - p[1], 0, p[1] - r[3]))
                if best is None or away < best[0]:
                    mid = ((q[0] + q[2]) / 2, (q[1] + q[3]) / 2)
                    ahead = (p[0] - mid[0]) * (q[2] - q[0]) + (p[1] - mid[1]) * (q[3] - q[1]) > 0
                    best = (away, k + ahead, ln)
        return best[1], best[2]

    (a, la), (b, lb) = sorted((gap(p0), gap(p1)), key=lambda t: t[0])
    roles = {"body"} if la.role == lb.role == "body" else {la.role, lb.role}
    ks = [k for ln in lines if ln.role in roles for k in range(max(a, ln.start), min(b, ln.end))]
    solid = [k for k in ks if not sheet_text.chars[k].c.isspace()]
    if not solid:
        return None
    index = 0
    groups = _line_pieces([sheet_text], [(index, k) for k in solid])
    first = sheet_text.lines[sheet_text.chars[solid[0]].line]
    ks = [k for k in ks if solid[0] <= k <= solid[-1]]
    return Selection("".join(sheet_text.chars[k].c for k in ks), [_union_quad([sheet_text.chars[k] for k in g]) for _, g in groups], side, first.no, ks)
