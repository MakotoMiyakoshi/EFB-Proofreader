"""Which paragraph of the English original belongs to a place on the Japanese proof.

Two routes that share no evidence, both local and deterministic:

  draft   proof Japanese ~ draft Japanese (character n-grams), draft English ~ English PDF (letter n-grams),
          joined through the paragraph pairs of the bilingual working draft.
  tokens  signs that survive translation (equation, figure, table and chapter numbers, years, Latin words,
          numbers) plus paragraph lengths, aligned monotonically between the proof and the English PDF.

Running text must stay in order; captions, tables, notes and references may sit elsewhere in the page flow
and are matched one by one. A place that no route supports well enough is reported as a gap with a reason.
All coordinates are canonical (see pdfgeo).
"""

from __future__ import annotations

import difflib
import math
import re
import unicodedata
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Any, Iterable, Sequence

import numpy as np

from .model import SheetText
from .pdfgeo import Rect, mupdf_to_canon, sheet_geom

MIN_SCORE = 0.60  # segments scoring lower are not returned; see tests and docs for how scores are calibrated

REASONS_JA = {
    "ok": "対応する英語段落です。",
    "near": "すぐ近くの段落の対応を示しています。",
    "outside_chapter": "この章の本文ではないため、英語との対応はありません。",
    "low_score": "英語との対応に確信が持てません（対応不明）。",
    "conflict": "二つの照合方法の結果が食い違っています（対応不明）。",
    "unmatched": "対応する英語段落が見つかりません（対応不明）。",
    "note": "脚注（訳者注など）です。英語の原書に対応する段落が見つかりません。",
    "no_text": "この位置には本文がありません。",
}


# ---------------------------------------------------------------- data

@dataclass
class EnPara:
    """A paragraph of the English PDF. `parts` has one entry per sheet it touches."""

    sheet: int
    rect: Rect
    text: str
    role: str  # body | heading | caption | equation | reference | other
    parts: list[dict[str, Any]] = field(default_factory=list)  # {"sheet", "rect"}
    number: str | None = None  # "5-3" for captions, "5.12" for equations
    lines: list["_EnLine"] = field(default_factory=list, repr=False)


@dataclass
class Segment:
    jp: dict[str, Any]  # sheet, side, line0, line1 (Line.no, inclusive; None for captions and labels), rect
    en: dict[str, Any]  # sheet, rect, parts: [{"sheet", "rect"}] when the paragraph runs over a page break
    score: float  # estimated probability of being right, 0..1
    method: str  # draft | tokens | both | number | text | between
    role: str = "body"
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {"jp": self.jp, "en": self.en, "score": round(self.score, 3), "method": self.method, "role": self.role}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Segment":
        return cls(d["jp"], d["en"], d["score"], d["method"], d.get("role", "body"))


@dataclass
class Gap:
    """A stretch of the proof without a trustworthy English counterpart."""

    jp: dict[str, Any]
    reason: str  # key of REASONS_JA

    def to_json(self) -> dict[str, Any]:
        return {"jp": self.jp, "reason": self.reason}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Gap":
        return cls(d["jp"], d["reason"])


@dataclass
class Alignment:
    segments: list[Segment]
    gaps: list[Gap]
    stats: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {"segments": [s.to_json() for s in self.segments], "gaps": [g.to_json() for g in self.gaps], "stats": self.stats}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Alignment":
        return cls([Segment.from_json(s) for s in d["segments"]], [Gap.from_json(g) for g in d.get("gaps", [])], d.get("stats", {}))


@dataclass
class Lookup:
    segment: Segment | None
    reason: str  # key of REASONS_JA

    @property
    def message(self) -> str:
        return REASONS_JA[self.reason]


# ---------------------------------------------------------------- small helpers

def _nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s)


_JA = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_LATIN = re.compile(r"[A-Za-z]")


def _norm_ja(s: str) -> str:
    return "".join(c for c in _nfkc(s).lower() if c.isalnum() or c == "ー")


def _norm_en(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _nfkc(s).lower())


def _union(rects: Iterable[Sequence[float]]) -> Rect:
    rs = list(rects)
    return [round(min(r[0] for r in rs), 2), round(min(r[1] for r in rs), 2), round(max(r[2] for r in rs), 2), round(max(r[3] for r in rs), 2)]


def _mode(values: Iterable[float], step: float = 1.0) -> float | None:
    c = Counter(round(v / step) for v in values)
    return c.most_common(1)[0][0] * step if c else None


def _is_word(w: str) -> bool:
    w = w.strip(".,;:()[]\"'")
    return len(w) >= 3 and w.isalpha() and bool(re.search(r"[aeiouyAEIOUY]", w))


# ---------------------------------------------------------------- English PDF: lines

@dataclass
class _EnLine:
    sheet: int
    rect: Rect
    text: str
    size: float
    base: float

    @property
    def advance(self) -> float:
        """Mean width of a character: OCR text layers often carry wrong font sizes, but never wrong widths."""
        return (self.rect[2] - self.rect[0]) / max(1, len(self.text))


def _open(path):
    import pymupdf

    return pymupdf.open(stream=Path(path).read_bytes(), filetype="pdf")


def _en_lines(page, sheet: int) -> list[_EnLine]:
    """Text lines of one page, fragments on one baseline joined, top to bottom."""
    g = sheet_geom(page)
    frags = []
    for b in page.get_text("dict", flags=3)["blocks"]:  # ligatures and white space, no images
        for ln in b.get("lines", ()):
            if abs(ln["dir"][0] - 1) > 0.02:
                continue
            for s in ln["spans"]:
                if s["text"].strip():
                    x0, y0 = mupdf_to_canon(g, s["bbox"][0], s["origin"][1])
                    x1, _ = mupdf_to_canon(g, s["bbox"][2], 0)
                    frags.append((y0, x0, x1, s["size"], s["text"]))
    frags.sort()
    rows: list[list] = []
    for f in frags:
        for r in reversed(rows[-3:]):
            if abs(f[0] - r[0]) <= 0.3 * min(f[3], r[2], 12) and all(f[1] >= o[2] - 2 or f[2] <= o[1] + 2 for o in r[1]):
                r[1].append(f)
                break
        else:
            rows.append([f[0], [f], f[3]])
    out = []
    for base, fr, _ in rows:
        fr.sort(key=lambda f: f[1])
        n = sum(len(f[4].strip()) for f in fr)
        size = sorted((f[3], len(f[4].strip())) for f in fr)
        acc, med = 0, size[-1][0]
        for sz, k in size:
            acc += k
            if acc * 2 >= n:
                med = sz
                break
        text = ""
        for f in fr:
            text += f[4] if not text or text.endswith(" ") or f[4].startswith(" ") else " " + f[4]
        rect = [fr[0][1], base - 0.8 * med, max(f[2] for f in fr), base + 0.25 * med]
        out.append(_EnLine(sheet, rect, re.sub(r"\s+", " ", _nfkc(text)).strip(), med, base))
    out.sort(key=lambda e: e.base)
    return out


# ---------------------------------------------------------------- English PDF: chapters

_NUM_ONLY = re.compile(r"^\W*(\d{1,2}|\d \d|[IVXL]+)\W*$")
_APPENDIX = re.compile(r"^\W*appendix\s*([A-Z])\b", re.I)


def _head_text(lines: list[_EnLine], height: float) -> str:
    return " ".join(e.text for e in lines if e.base < 0.056 * height)


def _similar(a: str, b: str) -> bool:
    return bool(a and b) and difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.72


def _outline_starts(toc) -> dict[str, int]:
    """Chapter and appendix titles in the outline, if it has any (many scans carry only page labels)."""
    out: dict[str, int] = {}
    for _, title, sheet in toc:
        t = _nfkc(title).strip()
        m = re.match(r"^(?:chapter\s+)?(\d{1,2})(?:[.:\s]\s*[^\d\s].*)?$", t, re.I)
        if m and (re.search(r"[A-Za-z]{3}", t)):
            out.setdefault(f"ch{int(m.group(1)):02d}", sheet)
        elif (m := re.match(r"^appendix\s+([A-Z])\b", t, re.I)):
            out.setdefault(f"app-{m.group(1).upper()}", sheet)
        elif re.match(r"^index\b", t, re.I):
            out.setdefault("index", sheet)
    nums = [(int(k[2:]), v) for k, v in out.items() if k.startswith("ch")]
    if len(nums) < 2 or sorted(nums) != sorted(nums, key=lambda t: t[1]):
        return {}
    return out


def _leader(c: Counter) -> str | None:
    return c.most_common(1)[0][0] if c else None


def chapter_ranges(english_path) -> dict[str, tuple[int, int]]:
    """Sheet range of every chapter ("ch01"), appendix ("app-A"), "front" and "index".

    The outline is used when it names chapters. Either way the pages decide: a chapter begins on a page
    without the usual running head, where the running heads before and after differ, and its number has to
    agree with the numbers of the figures and equations inside. Anything contradictory is left out.
    """
    doc = _open(english_path)
    n = len(doc)
    if not n:
        return {}
    heads, votes, opens_app, first_word = [], [], [], []
    for i in range(n):
        page = doc[i]
        h = sheet_geom(page).height
        lines = _en_lines(page, i + 1)
        head = _head_text(lines, h)
        heads.append(head)
        top = " ".join(e.text for e in lines[:3])
        m = _APPENDIX.match(head) or _APPENDIX.match(top)
        opens_app.append(m.group(1).upper() if m and (m.re.match(head) or lines[0].size >= 9) else None)
        first_word.append(next((e.text for e in lines), ""))
        text = " ".join(e.text for e in lines)
        votes.append(Counter(re.findall(r"\bfig(?:ure|s|\.)?\s*(\d{1,2})[-–]\d", text, re.I)) + Counter(re.findall(r"\((\d{1,2})\.\d{1,3}\w?\)", text)))
    keys = [re.sub(r"[^a-z]", "", re.sub(r"\b[ivxl]+\b", "", h.lower())) for h in heads]
    # the book title, if it alternates with the chapter titles, says nothing about chapters
    reps: list[list] = []
    label: list[int | None] = []
    for k in keys:
        if len(k) < 4:
            label.append(None)
            continue
        hit = next((j for j, r in enumerate(reps) if _similar(k, r[0])), None)
        if hit is None:
            reps.append([k, 0])
            hit = len(reps) - 1
        reps[hit][1] += 1
        label.append(hit)
    title = None
    for j, r in enumerate(reps):
        idx = [i for i, x in enumerate(label) if x == j]
        if r[1] >= 0.2 * n and idx[-1] - idx[0] > 0.5 * n:
            title = j
    # a running head has to occur twice to count; single ones are table heads or OCR accidents
    lab = [x if x is not None and x != title and (reps[x][1] >= 2 or opens_app[i]) else None for i, x in enumerate(label)]

    def near(i: int, step: int) -> int | None:
        j = i + step
        while 0 <= j < n:
            if lab[j] is not None and not opens_app[j]:
                return lab[j]
            j += step
        return None

    starts: dict[int, str] = {}
    for i in range(n):
        if opens_app[i]:
            starts[i] = f"app-{opens_app[i]}"
    chapters: list[tuple[int, int | None]] = []
    for i in range(n):
        if i in starts or lab[i] is not None or label[i] == title and title is not None:
            continue
        m = _NUM_ONLY.match(heads[i])
        if keys[i] and not m:
            continue
        before, after = near(i, -1), near(i, 1)
        num = int(re.sub(r"\D", "", m.group(1))) if m and re.search(r"\d", m.group(1)) else None
        if after is None:
            continue
        if before == after:
            # two titles may look alike; then the number on the page and the numbering inside have to change
            ahead, behind = sum(votes[i:i + 12], Counter()), sum(votes[max(0, i - 8):i], Counter())
            if num is None or _leader(ahead) != str(num) or _leader(behind) == str(num):
                continue
            chapters.append((i, num))
            continue
        # inside the gap between two heads several pages may lack a head: the first one with a number wins
        if chapters and near(chapters[-1][0], 1) == after and before == near(chapters[-1][0], -1):
            if chapters[-1][1] is None and num is not None:
                chapters[-1] = (i, num)
            continue
        if re.match(r"^\W*index\b", first_word[i], re.I):
            starts[i] = "index"
            continue
        chapters.append((i, num))
    outline = _outline_starts(doc.get_toc())
    if outline:
        named = {s - 1: k for k, s in outline.items() if 1 <= s <= n}
        found = {i for i, _ in chapters} | set(starts)
        starts = {}
        for s, k in named.items():
            snap = [i for i in found if abs(i - s) <= 1]
            starts[min(snap, key=lambda i: abs(i - s)) if snap else s] = k
    else:
        first_app = min((i for i, k in starts.items() if k.startswith("app-")), default=n)
        expected = 1
        cands = [(i, num) for i, num in chapters if i < first_app]
        for pos, (i, num) in enumerate(cands):
            end = cands[pos + 1][0] if pos + 1 < len(cands) else first_app
            tally: Counter = Counter()
            for v in votes[i:end]:
                tally.update(v)
            voted = int(tally.most_common(1)[0][0]) if tally else None
            if voted == expected or voted is None and num == expected:
                starts[i] = f"ch{expected:02d}"
                expected += 1
            elif voted is not None and num == voted and voted > expected:
                starts[i] = f"ch{voted:02d}"
                expected = voted + 1
    out: dict[str, tuple[int, int]] = {}
    order = sorted(starts)
    if order and order[0] > 0:
        out["front"] = (1, order[0])
    for pos, i in enumerate(order):
        end = order[pos + 1] if pos + 1 < len(order) else n
        out[starts[i]] = (i + 1, end)
    return out


# ---------------------------------------------------------------- English PDF: paragraphs

_HEADING_EN = re.compile(r"^\d{1,2}(?:\.\d{1,2})*\.?\s+[A-Z]\S*")
_EQNO = re.compile(r"[(\[]\s*([A-Z]?\d{0,2})[.,]\s?(\d{1,3}\s?[a-z]?)\s*[)\]]")
_LABEL_NO = re.compile(r"([A-Z]|\d{1,2})\s*[-–‒—.·]+\s*(\d{1,3})")
_LOOKALIKE = str.maketrans("Il|!Oo", "111100")


def _unspoil(s: str) -> str:
    """Letters that OCR puts for digits, corrected only inside labels such as "fig. l-3" and "(l.1O)"."""
    s = re.sub(r"(?i)(\bfig(?:ure|s|ures)?\b\.?\s*|\btables?\s*)([\dIl|!O]{1,2})\s*[-–‒—.·]+\s*([\dIl|!O]{1,3})(?![A-Za-z]{2})", lambda m: f"{m[1]}{m[2].translate(_LOOKALIKE)}-{m[3].translate(_LOOKALIKE)}", s)
    return re.sub(r"\(\s*([\dIl|!]{1,2})\s?[.,·]\s?([\dIl|!O]{1,3})([a-z]?)\s*\)", lambda m: f"({m[1].translate(_LOOKALIKE)}.{m[2].translate(_LOOKALIKE)}{m[3]})", s)


_ITEM_EN = re.compile(r"^(?:\([ivxlIVXHl1]{1,4}\)|[•·▪]|\(?\d{1,2}[.)]\s|\([a-h]\)\s)")


def _caption_en(text: str) -> str | None:
    """"f" or "t" when a line opens a figure or table caption, tolerating a few misread letters."""
    m = re.match(r"^(\D{3,12}?)\s*[-.,'!]*\s*(?=[\dIl!A-Z]{1,3}\s?[-–—.·'!]+\s?[\dIlO!'])", text)
    word = re.sub(r"[^a-z]", "", (m.group(1) if m else text[:7]).lower())
    for full, kind in (("figure", "f"), ("fig", "f"), ("table", "t")):
        if word == full or m and len(word) >= 4 and difflib.SequenceMatcher(None, word, full).ratio() >= 0.66:
            return kind
    return None


def _label_number(s: str) -> str | None:
    m = _LABEL_NO.search(re.sub(r"\b[Il|!](?=\s*[-–.·]\s*[\dIl])|(?<=[-–.·])\s*[Il|!O](?=[\dIl\s(]|$)", lambda x: x[0].translate(_LOOKALIKE), _nfkc(s)[:24]))
    return f"{m.group(1)}-{m.group(2)}" if m else None


def _eq_number(s: str) -> str | None:
    found = _EQNO.findall(_unspoil(_nfkc(s)))
    return f"{found[-1][0]}.{found[-1][1].replace(' ', '')}" if found and found[-1][0] else None


def english_paragraphs(english_path, first: int, last: int) -> list[EnPara]:
    """Paragraphs of sheets first..last in reading order; running heads and folios are dropped."""
    doc = _open(english_path)
    pages: list[tuple[int, float, float, list[_EnLine]]] = []
    for s in range(first, last + 1):
        page = doc[s - 1]
        g = sheet_geom(page)
        pages.append((s, g.width, g.height, _en_lines(page, s)))
    wide = [e for _, w, _, ls in pages for e in ls if e.rect[2] - e.rect[0] > 0.6 * w and sum(map(_is_word, e.text.split())) >= 3]
    if not wide:
        return []
    adv = median(e.advance for e in wide)
    em = 2 * adv
    glob_l = _mode((e.rect[0] for e in wide), 2.0) or 0.0
    glob_r = _mode((e.rect[2] for e in wide), 2.0) or 0.0
    leads = [b.base - a.base for _, w, _, ls in pages for a, b in zip(ls, ls[1:]) if min(a.rect[2] - a.rect[0], b.rect[2] - b.rect[0]) > 0.6 * w]
    pitch = _mode((x for x in leads if 1.5 * adv < x < 6 * adv), 0.5) or 2.6 * adv

    paras: list[EnPara] = []
    refs = False
    for s, w, h, lines in pages:
        lines = [e for e in lines if e.base >= 0.056 * h and not (e.base > 0.965 * h and len(e.text) < 8)]
        mine = [e for e in lines if e.rect[2] - e.rect[0] > 0.6 * w and e.advance > 0.9 * adv]
        left = _mode((e.rect[0] for e in mine), 2.0) if len(mine) >= 5 else glob_l
        right = _mode((e.rect[2] for e in mine), 2.0) if len(mine) >= 5 else glob_r
        prev: _EnLine | None = None
        was_small = False
        for q, e in enumerate(lines):
            gap = (e.base - prev.base) / pitch if prev else 9.0
            ahead = (lines[q + 1].base - e.base) / pitch if q + 1 < len(lines) else 9.0
            words = e.text.split()
            nword = sum(map(_is_word, words))
            wordy = nword >= 1 and nword * 3 >= len(words)
            width = e.rect[2] - e.rect[0]
            is_wide = width > 0.8 * (right - left)
            rel = e.advance / adv
            if width > 0.4 * (right - left):  # small print: narrow letters, close lines
                small = rel < 0.97 and min(gap, ahead) < 0.92 or rel < 0.92 and gap > 1.25 and ahead > 1.25 or rel < 1.05 and gap < 0.92 and was_small
            else:
                small = was_small and gap < 0.95 or gap >= 0.95 and rel < 0.8
            if prev is not None and paras and paras[-1].role == "body" and paras[-1].lines[-1] is prev and 0.92 <= gap <= 1.1:
                small = False  # it stands on the grid of the running text
            indent = (e.rect[0] - left) / em
            last_p = paras[-1] if paras else None
            same_page = last_p is not None and prev is not None and last_p.lines[-1] is prev
            cap = _caption_en(e.text)
            if re.match(r"^references\W*$", e.text, re.I) and abs(indent) < 1:
                refs = True
                paras.append(_new(e, "heading"))
            elif cap and nword >= 1 and abs(indent) < 1 and (small or gap > 1.5 and ahead < 0.95) and not (same_page and last_p.role == "caption" and gap < 1.0):
                paras.append(_new(e, "caption", _label_number(re.sub(r"^\D{3,12}?(?=[\s.]*[A-Z\d]{1,2}\s?[-–—.])", "", e.text))))
            elif same_page and last_p.role == "caption" and gap < 1.0 and indent < 1:
                _add(last_p, e)
            elif refs and wordy:
                if last_p is not None and last_p.role == "reference" and (indent > 0.5 or not re.match(r"^\W?[A-Z]", e.text)):
                    _add(last_p, e)
                else:
                    paras.append(_new(e, "reference"))
            elif _HEADING_EN.match(e.text) and not is_wide and max(gap, ahead) > 1.4 and gap > 1.2 and abs(indent) < 1 and nword >= 1:
                paras.append(_new(e, "heading"))
            elif s == first and q < 5 and rel > 1.15 and wordy:
                if same_page and last_p.role == "heading":
                    _add(last_p, e)
                else:
                    paras.append(_new(e, "heading"))
            elif not small and nword >= 2 and wordy and (is_wide or -0.6 < indent < 2.2):
                starts = 0.6 < indent < 2.2 and (_ITEM_EN.match(e.text) is not None or not (same_page and gap < 1.1 and last_p.role == "body" and abs(prev.rect[0] - e.rect[0]) < 0.3 * em))
                run = next((p for p in reversed(paras[-12:]) if p.role in ("body", "heading", "equation")), None)
                goes_on = not starts and run is not None and run.role == "body"
                if goes_on and run.lines[-1].sheet == s:
                    goes_on = run is last_p and gap < 1.6 or run is not last_p and run.lines[-1].rect[2] > right - 3 * em and run.lines[-1].base < e.base
                elif goes_on:
                    goes_on = run.lines[-1].sheet == s - 1 and run.lines[-1].rect[2] > right - 6 * em
                if goes_on:
                    _add(run, e)
                    if run is not last_p:
                        paras.append(paras.pop(paras.index(run)))  # a float interrupted it
                else:
                    paras.append(_new(e, "body"))
            elif not small and nword >= 1 and same_page and last_p.role == "body" and gap < 1.6 and abs(indent) < 0.6:
                _add(last_p, e)
            elif _EQNO.search(e.text) and e.rect[2] > right - 3 * em and nword <= 3 or "=" in e.text and nword <= 2 and indent > 0.6 and e.rect[2] < right + em:
                no = _eq_number(e.text)
                if same_page and last_p.role == "equation" and gap < 1.6 and not (last_p.number and no):
                    _add(last_p, e)
                    last_p.number = last_p.number or no
                else:
                    paras.append(_new(e, "equation", no))
            elif small and nword >= 3 and is_wide:
                if same_page and last_p.role == "other" and gap < 1.5:
                    _add(last_p, e)
                else:
                    paras.append(_new(e, "other"))
            else:
                continue  # lettering inside figures, stray OCR marks
            prev = e
            was_small = small
    for p in paras:
        _finish(p)
    return [p for p in paras if p.text]


def _new(e: _EnLine, role: str, number: str | None = None) -> EnPara:
    return EnPara(e.sheet, list(e.rect), "", role, number=number, lines=[e])


def _add(p: EnPara, e: _EnLine) -> None:
    p.lines.append(e)


def _finish(p: EnPara) -> None:
    text = ""
    for e in p.lines:
        t = e.text
        if re.search(r"[A-Za-z]-$", text) and re.match(r"[a-z]", t):
            text = text[:-1] + t  # hyphenation at the line end
        else:
            text = f"{text} {t}" if text else t
    p.text = text.strip()
    by: dict[int, list[Rect]] = defaultdict(list)
    for e in p.lines:
        by[e.sheet].append(e.rect)
    p.parts = [{"sheet": s, "rect": _union(r)} for s, r in sorted(by.items())]
    p.sheet, p.rect = p.parts[0]["sheet"], p.parts[0]["rect"]


# ---------------------------------------------------------------- Japanese proof: rows and paragraphs

@dataclass
class _Row:
    sheet: int
    side: str
    nos: list[int]
    rect: Rect
    text: str
    size: float
    sizes: Counter = field(default_factory=Counter, repr=False)

    @property
    def mid(self) -> float:
        return (self.rect[1] + self.rect[3]) / 2


@dataclass
class _JaPara:
    role: str  # body | heading | caption | equation | reference | small
    rows: list[_Row]
    number: str | None = None

    @property
    def text(self) -> str:
        return "".join(r.text for r in self.rows)


_CAPTION_JA = re.compile(r"^(図|表|figure|fig\.?|table)\s*([A-Z]|\d{1,2})\s*[-–‒—‐−.．・]\s*(\d{1,3})", re.I)


_CHAPTER_JA = re.compile(r"^第?\s*[\dA-Z]+\s*章|^付録|^序(文|章|$)|^まえがき|^索引")


_NOTE_JA = re.compile(r"^(?:\d{1,2}\s*\)|[*†‡]|注\s*\d)|^.{0,6}訳者?注")


def _ja_rows(sheets: Sequence[SheetText]) -> list[_Row]:
    rows: list[_Row] = []
    for st in sheets:
        for side in ("left", "right", "single"):
            frags = [ln for ln in st.lines if ln.side == side and ln.role in ("body", "figure") and ln.end > ln.start]
            frags.sort(key=lambda ln: (ln.rect[1] + ln.rect[3]) / 2)
            leaf: list[list] = []
            for ln in frags:
                last = leaf[-1] if leaf else None
                if last:
                    top, bot = max(last[0][1], ln.rect[1]), min(last[0][3], ln.rect[3])
                    if bot - top > 0.5 * min(last[0][3] - last[0][1], ln.rect[3] - ln.rect[1]):
                        last[1].append(ln)
                        last[0] = _union([last[0], ln.rect])
                        continue
                leaf.append([list(ln.rect), [ln]])
            for rect, group in leaf:
                group.sort(key=lambda ln: ln.rect[0])
                chars = [c for ln in group for c in st.chars[ln.start:ln.end]]
                sizes = Counter(round(c.size * 2) / 2 for c in chars if c.c.strip())
                if not sizes:
                    continue
                rows.append(_Row(st.sheet, side, sorted(ln.no for ln in group if ln.no is not None), _union([rect]), "".join(c.c for c in chars).strip(), sizes.most_common(1)[0][0], sizes))
    return rows


def _ja_paragraphs(sheets: Sequence[SheetText]) -> tuple[list[_JaPara], list[_Row]]:
    """Paragraphs in reading order, and the rows of other chapters on the first and last spread."""
    rows = _ja_rows(sheets)
    if not rows:
        return [], []
    weight: Counter = Counter()
    for r in rows:
        weight[r.size] += len(r.text)
    body = weight.most_common(1)[0][0]
    for r in rows:  # citations are set smaller: a line that also holds body text is a body line
        if r.size < 0.97 * body and sum(n for z, n in r.sizes.items() if abs(z - body) <= 0.03 * body) >= 0.15 * sum(r.sizes.values()) and not _CAPTION_JA.match(_nfkc(r.text)):
            r.size = body
    # spreads also carry the end of the previous chapter and the first page of the next one
    title = [i for i, r in enumerate(rows) if r.size >= 1.2 * body and _CHAPTER_JA.match(_nfkc(r.text))]
    outside: list[_Row] = []
    later = [i for i in title if rows[i].sheet > rows[0].sheet + 1]
    if later:
        outside, rows = rows[later[0]:], rows[:later[0]]
    if title and title[0] < len(rows) and title[0] > 0:
        outside, rows = rows[:title[0]] + outside, rows[title[0]:]
    full = [r for r in rows if r.size == body and r.rect[2] - r.rect[0] > 25 * body]
    left = {s: _mode((r.rect[0] for r in full if r.side == s), 1.0) for s in ("left", "right", "single")}
    right = {s: _mode((r.rect[2] for r in full if r.side == s), 1.0) for s in ("left", "right", "single")}
    steps = [b.mid - a.mid for a, b in zip(full, full[1:]) if a.sheet == b.sheet and a.side == b.side]
    pitch = _mode(steps, 0.5) or 1.7 * body
    paras: list[_JaPara] = []
    refs = False
    for r in rows:
        lm = left[r.side] if left[r.side] is not None else r.rect[0]
        rm = right[r.side] if right[r.side] is not None else r.rect[2]
        x0 = r.rect[0] + (0.5 * r.size if r.text[:1] in "（「『［〔【(" else 0.0)
        indent = (x0 - lm) / body
        ja, latin = len(_JA.findall(r.text)), len(_LATIN.findall(r.text))
        prev = paras[-1] if paras else None
        prow = prev.rows[-1] if prev else None
        near = prow is not None and prow.sheet == r.sheet and prow.side == r.side and 0 <= r.mid - prow.mid < 1.35 * pitch
        cap = _CAPTION_JA.match(_nfkc(r.text))
        if re.match(r"^(参考|引用)?文献$|^references$", r.text.replace("\u3000", "").strip(), re.I):
            refs = True
            paras.append(_JaPara("heading", [r]))
        elif r.size < 0.92 * body and not (near and prev.role == "body" and not cap and abs(r.mid - prow.mid - pitch) < 0.12 * pitch and indent < 0.5):
            if cap:
                paras.append(_JaPara("caption", [r], f"{'t' if cap.group(1)[0] in '表tT' else 'f'}{cap.group(2)}-{cap.group(3)}"))
            elif latin > 3 * ja and latin >= 8 and (refs or prev is not None and prev.role == "reference" or latin >= 25 and re.search(r"\b(1[89]|20)\d\d\b", _nfkc(r.text))):
                if prev is not None and prev.role == "reference" and indent > 0.7:
                    prev.rows.append(r)
                else:
                    paras.append(_JaPara("reference", [r]))
            elif near and prev.role in ("caption", "small", "reference"):
                prev.rows.append(r)
            else:
                paras.append(_JaPara("small", [r]))
        elif r.size > 1.05 * body and len(r.text) < 60 and not r.text.endswith(("．", "。")):
            if near and prev.role == "heading" and prow.size == r.size and not re.match(r"^\d", _nfkc(r.text)):
                prev.rows.append(r)
            else:
                paras.append(_JaPara("heading", [r]))
        elif ja < 0.3 * max(1, len(r.text)) and indent > 0.5 and r.rect[2] - r.rect[0] < 0.95 * (rm - lm) + body or ja < 4 and indent > 1.8:
            no = _eq_number(r.text)
            if near and prev.role == "equation" and not (prev.number and no):
                prev.rows.append(r)
                prev.number = prev.number or no
            else:
                paras.append(_JaPara("equation", [r], no))
        else:
            run = next((p for p in reversed(paras[-8:]) if p.role in ("body", "heading", "equation")), None)
            goes_on = run is not None and run.role == "body" and not 0.5 < indent < 1.8 and run.rows[-1].size > 0.92 * body
            if goes_on and not near and run.rows[-1].rect[2] < right.get(run.rows[-1].side, rm) - 1.5 * body:
                goes_on = False
            (run.rows.append(r) if goes_on else paras.append(_JaPara("body", [r])))
    return paras, outside


# ---------------------------------------------------------------- bilingual draft

@dataclass
class _Unit:
    ja: str
    en: str
    quality: float  # how sure the draft's own pairing is


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"


def _docx_paragraphs(path) -> list[str]:
    from io import BytesIO

    from docx import Document

    out = []
    for p in Document(BytesIO(Path(path).read_bytes())).element.body.iter(_W + "p"):
        text = []
        for t in p.iter(_W + "t", _M + "t", _W + "tab", _W + "br"):
            if any(a.tag in (_W + "del", _W + "moveFrom") for a in t.iterancestors()):
                continue
            text.append(t.text or "" if t.tag.endswith("}t") else " ")
        out.append(_nfkc("".join(text)).strip())
    return out


def _language(s: str) -> str:
    ja, latin = len(_JA.findall(s)), len(_LATIN.findall(s))
    if ja + latin < 3:
        return "."
    return "J" if ja >= 2 and ja > 0.15 * latin else "E"


def _tokens_plain(s: str) -> set[str]:
    s = _nfkc(s)
    return set(re.findall(r"\d+(?:[.\-–]\d+)*", s)) | {w.lower() for w in re.findall(r"[A-Za-z]{3,}", s)}


def draft_units(path) -> list[_Unit]:
    """Pairs of the working draft, in document order.

    English and Japanese paragraphs alternate, but which one leads, how many stand together and where a
    caption is parked varies. So the pairs come from one alignment over the whole draft: length ratio,
    shared numbers and Latin words, and closeness on the page. A second pass knows which language leads.
    """
    items = [(_language(t), t) for t in _docx_paragraphs(path)]
    items = [x for x in items if x[0] != "."]
    en = [(i, t) for i, (k, t) in enumerate(items) if k == "E"]
    ja = [(i, t) for i, (k, t) in enumerate(items) if k == "J"]
    if not en or not ja:
        return [_Unit(t if k == "J" else "", t if k == "E" else "", 0.0) for k, t in items]
    ratio = sum(len(t) for _, t in ja) / sum(len(t) for _, t in en)
    near = [(len(a[1]), len(b[1])) for a, b in zip(items, items[1:]) if a[0] + b[0] == "EJ"] + [(len(b[1]), len(a[1])) for a, b in zip(items, items[1:]) if a[0] + b[0] == "JE"]
    if len(near) > 10:
        ratio = median(j / e for e, j in near if e > 20) if any(e > 20 for e, _ in near) else ratio
    fixed: list[tuple[int, int]] = []
    label_j: dict[str, list[int]] = defaultdict(list)
    for x, (_, t) in enumerate(ja):
        if (k := _draft_label(t)):
            label_j[k].append(x)
    for x, (pos, t) in enumerate(en):
        k = _draft_label(t)
        close = [y for y in label_j.get(k, ()) if abs(ja[y][0] - pos) <= 8] if k else []
        if len(close) == 1:
            fixed.append((x, close[0]))
    fe, fj = {x for x, _ in fixed}, {y for _, y in fixed}
    pairs = [([x], [y]) for x, y in fixed]
    re_, rj = [x for x in range(len(en)) if x not in fe], [y for y in range(len(ja)) if y not in fj]
    te, tj = [_tokens_plain(en[x][1]) for x in re_], [_tokens_plain(ja[y][1]) for y in rj]
    lead = 0
    beads: list[tuple[list[int], list[int]]] = []
    for _ in range(2):
        beads = _pair_all([en[x] for x in re_], [ja[y] for y in rj], te, tj, ratio, lead)
        order = [ja[rj[b[0]]][0] - en[re_[a[0]]][0] for a, b in beads if a and b]
        lead = 1 if sum(d > 0 for d in order) >= sum(d < 0 for d in order) else -1
    pairs += [([re_[i] for i in a], [rj[j] for j in b]) for a, b in beads]
    out = []
    for a, b in pairs:
        e, j = " ".join(en[x][1] for x in a), "".join(ja[y][1] for y in b)
        first = min([en[x][0] for x in a] + [ja[y][0] for y in b])
        q = _pair_quality(e, j, ratio) * (0.85 if len(a) + len(b) > 2 else 1.0) if a and b else 0.0
        out.append((first, _Unit(j, e, q)))
    out.sort(key=lambda t: t[0])
    return [u for _, u in out]


def _draft_label(t: str) -> str | None:
    if (m := _CAPTION_JA.match(t)):
        return f"{'t' if m.group(1)[0] in '表tT' else 'f'}{m.group(2)}-{m.group(3)}"
    return None


def _pair_all(en, ja, te, tj, ratio: float, lead: int) -> list[tuple[list[int], list[int]]]:
    """Monotone alignment of the two paragraph lists; en and ja hold (position in the draft, text)."""
    inf = float("inf")
    m, n = len(en), len(ja)
    le, lj = [len(t) for _, t in en], [len(t) for _, t in ja]

    def cost(a: range, b: range) -> float:
        dist = ja[b[0]][0] - en[a[0]][0]
        if abs(dist) > 9:
            return inf
        d = math.log((sum(lj[j] for j in b) + 5) / (ratio * sum(le[i] for i in a) + 5))
        x, y = set().union(*(te[i] for i in a)), set().union(*(tj[j] for j in b))
        shared = len(x & y) / min(len(x), len(y)) if x and y else 0.0
        return min(4.0, (d / 0.4) ** 2 / 2) - 2.0 * shared + 0.2 * (abs(dist) - 1) + (0.8 if dist * lead < 0 else 0.0)

    best = [[inf] * (n + 1) for _ in range(m + 1)]
    back: dict[tuple[int, int], tuple[int, int]] = {}
    best[0][0] = 0.0
    for i in range(m + 1):
        for j in range(n + 1):
            v = best[i][j]
            if v == inf:
                continue
            for di, dj, pen in ((1, 1, 0.0), (1, 0, 2.5), (0, 1, 2.5), (1, 2, 1.8), (2, 1, 1.8)):
                a, b = i + di, j + dj
                if a > m or b > n:
                    continue
                c = v + pen + (cost(range(i, a), range(j, b)) if di and dj else 0.0)
                if c < best[a][b]:
                    best[a][b] = c
                    back[a, b] = (i, j)
    out = []
    i, j = m, n
    while (i, j) != (0, 0):
        a, b = back[i, j]
        out.append((list(range(a, i)), list(range(b, j))))
        i, j = a, b
    return out[::-1]


def _pair_quality(e: str, j: str, ratio: float) -> float:
    d = abs(math.log((len(j) + 8) / (ratio * len(e) + 8)))
    return max(0.2, 1.0 - max(0.0, d - 0.35))


# ---------------------------------------------------------------- fuzzy matching by n-grams

class _Index:
    """Weighted n-gram index over a list of texts (columns)."""

    def __init__(self, texts: Sequence[str], n: int):
        self.n = n
        self.len = [max(1, len(t)) for t in texts]
        self.where: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for c, t in enumerate(texts):
            for p in range(len(t) - n + 1):
                self.where[t[p:p + n]].append((c, p))
        self.cols = len(texts)
        self.idf = {g: math.log(1 + self.cols / len({c for c, _ in v})) for g, v in self.where.items()}
        self.unseen = math.log(1 + self.cols)

    def match(self, stream: str, a: int, b: int):
        """Score of stream[a:b] (grams starting there) in every column, 0..1, and the matching positions."""
        n = self.n
        total = 0.0
        score = np.zeros(self.cols)
        pos: dict[int, list[float]] = defaultdict(list)
        for i in range(a, min(b, len(stream) - n + 1)):
            g = stream[i:i + n]
            hits = self.where.get(g)
            if not hits:
                total += self.unseen
                continue
            w = self.idf[g]
            total += w
            seen = set()
            for c, p in hits:
                if c not in seen:
                    seen.add(c)
                    score[c] += w
                if len(hits) <= 40:
                    pos[c].append(p / self.len[c])
        return (score / total if total else score), pos, total


@dataclass
class _Hit:
    unit: int
    support: float  # share of the row's n-grams found in the unit
    frac: float | None  # position inside the unit
    rival: float = 0.0  # best support outside the neighbourhood


def _monotone(emission: np.ndarray, weight: np.ndarray) -> list[int]:
    """Best path through the units that prefers to stay or to go on by one, and dislikes going back."""
    rows, cols = emission.shape
    d = np.arange(cols)[None, :] - np.arange(cols)[:, None]  # to - from
    trans = np.where(d == 0, 0.0, np.where(d > 0, 0.03 + 0.12 * np.log(np.maximum(d, 1)), 0.6 + 0.15 * np.log(np.maximum(-d, 1))))
    trans = np.minimum(trans, 1.4)
    cost = -emission[0] * weight[0] + 0.02 * np.minimum(np.arange(cols), 20)
    back = np.zeros((rows, cols), dtype=np.int32)
    for r in range(1, rows):
        m = cost[:, None] + trans
        back[r] = m.argmin(axis=0)
        cost = m[back[r], np.arange(cols)] - emission[r] * weight[r]
    path = [int(cost.argmin())]
    for r in range(rows - 1, 0, -1):
        path.append(int(back[r][path[-1]]))
    return path[::-1]


def _row_hits(groups: Sequence[Sequence[str]], texts: Sequence[str], n: int, norm) -> list[list[_Hit]]:
    """Monotone assignment of rows to columns. `groups` are paragraphs given as lists of row texts; n-grams run
    across the rows of one paragraph so that a line break does not hide a match."""
    index = _Index([norm(t) for t in texts], n)
    em, wt, where = [], [], []
    for g in groups:
        parts = [norm(t) for t in g]
        stream = "".join(parts)
        a = 0
        for p in parts:
            s, pos, total = index.match(stream, a, a + len(p))
            em.append(s)
            wt.append(min(1.0, total / (8 * index.unseen)))
            where.append(pos)
            a += len(p)
    if not em or not texts:
        return [[] for _ in groups]
    e = np.array(em)
    path = _monotone(e, np.array(wt))
    out, r = [], 0
    for g in groups:
        hits = []
        for _ in g:
            c = path[r]
            fr = where[r].get(c)
            far = e[r].copy()
            far[max(0, c - 1):c + 2] = 0
            hits.append(_Hit(c, float(e[r][c]), median(fr) if fr else None, float(far.max())))
            r += 1
        out.append(hits)
    return out


def _free_match(texts_a: Sequence[str], texts_b: Sequence[str], n: int, norm) -> list[tuple[int, float, float]]:
    """Order-free: for every text of a the best column of b, its two-sided similarity and the runner-up's."""
    ib = _Index([norm(t) for t in texts_b], n)
    na = [norm(t) for t in texts_a]
    ia = _Index(na, n)
    out = []
    back = np.array([ia.match(norm(t), 0, len(t) + 1)[0] for t in texts_b]) if texts_b and texts_a else None
    for i, t in enumerate(na):
        if back is None or len(set(t[p:p + n] for p in range(len(t) - n + 1))) < 10:  # labels inside figures prove nothing
            out.append((-1, 0.0, 0.0))
            continue
        f = ib.match(t, 0, len(t))[0]
        g = back[:, i]
        sim = np.where(f + g > 0, 2 * f * g / np.maximum(f + g, 1e-9), 0)
        # one text may be split over several columns: a high containment of the shorter one also counts
        sim = np.maximum(sim, 0.8 * np.minimum(1.0, f) * (f > 0.5))
        k = int(sim.argmax())
        rest = np.delete(sim, k)
        out.append((k, float(sim[k]), float(rest.max()) if len(rest) else 0.0))
    return out


# ---------------------------------------------------------------- language-independent tokens

_REF_JA = (
    ("fig", re.compile(r"図\s*([A-Z]|\d{1,2})\s*[-–‒—‐−]\s*(\d{1,3})")),
    ("tab", re.compile(r"表\s*([A-Z]|\d{1,2})\s*[-–‒—‐−]\s*(\d{1,3})")),
    ("ch", re.compile(r"第\s*(\d{1,2})\s*章()")),
    ("app", re.compile(r"付録\s*([A-Z])()")),
    ("sec", re.compile(r"(?:第\s*)?(\d{1,2})\s*節()")),
)
_REF_EN = (
    ("fig", re.compile(r"\bfig(?:ure|s|ures)?\b\.?\s*([A-Z]|\d{1,2})\s*[-–‒—]+\s*(\d{1,3})", re.I)),
    ("tab", re.compile(r"\btables?\s*([A-Z]|\d{1,2})\s*[-–‒—]+\s*(\d{1,3})", re.I)),
    ("ch", re.compile(r"\bchapters?\s*(\d{1,2})()", re.I)),
    ("app", re.compile(r"\bappendix\s*([A-Z])\b()", re.I)),
    ("sec", re.compile(r"\bsections?\s*(\d{1,2})()\b", re.I)),
)
_STRONG = {"fig": 1.6, "tab": 1.6, "eq": 1.8, "ch": 1.0, "app": 1.2, "sec": 1.0, "yr": 1.0, "num": 0.8, "w": 1.0}


def tokens(text: str, lang: str) -> set[tuple[str, str]]:
    """Signs that look the same in both languages."""
    s = _nfkc(text)
    if lang == "en":
        s = _unspoil(s)
    out: set[tuple[str, str]] = set()
    for kind, rx in _REF_JA if lang == "ja" else _REF_EN:
        for m in rx.finditer(s):
            out.add((kind, m.group(1).upper() + (f"-{m.group(2)}" if m.group(2) else "")))
        s = rx.sub(" ", s)
    for m in _EQNO.finditer(s):
        if m.group(1):
            out.add(("eq", f"{m.group(1)}.{m.group(2).replace(' ', '')}"))
    s = _EQNO.sub(" ", s)
    for m in re.finditer(r"(?<![\d.])(1[89]\d\d|20[0-2]\d)(?![\d.]*\d)", s):
        out.add(("yr", m.group(1)))
    for m in re.finditer(r"(?<![\d.\-])(\d+(?:\.\d+)?)(?![\d.]*\d)", s):
        v = m.group(1)
        if not re.fullmatch(r"\d|1[89]\d\d|20[0-2]\d", v):
            out.add(("num", v))
    for w in re.findall(r"[A-Za-z][A-Za-z]{2,}", s):
        out.add(("w", w.lower()))
    return out


def _shared_matrix(ja: list[set], en: list[set]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Weight of the tokens each pair shares, and the total token weight per paragraph on either side."""
    dfj, dfe = Counter(t for s in ja for t in s), Counter(t for s in en for t in s)
    common = {t for t in dfj if t in dfe}
    w = {t: _STRONG[t[0]] * math.log(1 + max(len(ja), len(en)) / (dfj[t] * dfe[t]) ** 0.5) for t in common}
    m = np.zeros((len(ja), len(en)))
    where = defaultdict(list)
    for j, s in enumerate(en):
        for t in s:
            if t in common:
                where[t].append(j)
    for i, s in enumerate(ja):
        for t in s:
            for j in where.get(t, ()):
                m[i, j] += w[t]
    return m, np.array([sum(w.get(t, 0) for t in s) for s in ja]), np.array([sum(w.get(t, 0) for t in s) for s in en])


_BEADS = ((1, 1, 0.0), (1, 0, 4.0), (0, 1, 4.0), (1, 2, 1.8), (2, 1, 1.8), (1, 3, 3.2), (3, 1, 3.2), (2, 2, 3.0))


def _token_alignment(ja: list[str], en: list[str]) -> list[dict[int, float]]:
    """Monotone paragraph alignment without looking at a single translated word.

    For every Japanese paragraph: {english paragraph: strength}. The strength is the cost of the best
    alignment that avoids this link minus the cost of the best one that uses it, i.e. how much would be lost
    by deciding otherwise. This is what makes an unsupported stretch between two anchors look unsure.
    """
    m, n = len(ja), len(en)
    if not m or not n:
        return [{} for _ in ja]
    sh, tj, te = _shared_matrix([tokens(t, "ja") for t in ja], [tokens(t, "en") for t in en])
    lj, le = np.array([len(_norm_ja(t)) for t in ja], float), np.array([len(_norm_en(t)) for t in en], float)
    ratio = lj.sum() / max(1.0, le.sum())
    cj, ce, ctj, cte = (np.concatenate([[0.0], np.cumsum(v)]) for v in (lj, le, tj, te))
    cs = np.zeros((m + 1, n + 1))
    cs[1:, 1:] = sh.cumsum(0).cumsum(1)
    inf = 1e9
    link: dict[tuple[int, int], np.ndarray] = {}
    for di, dj, pen in _BEADS:
        if not di or not dj:
            continue
        a = cj[di:] - cj[:-di]
        b = ce[dj:] - ce[:-dj]
        shared = cs[di:, dj:] - cs[:-di, dj:] - cs[di:, :-dj] + cs[:-di, :-dj]
        length = np.minimum(6.0, (np.log((a[:, None] + 8) / (ratio * b[None, :] + 8)) / 0.30) ** 2 / 2)
        lost = np.minimum(3.0, 0.25 * np.maximum(0, (ctj[di:] - ctj[:-di])[:, None] - shared)) + np.minimum(3.0, 0.25 * np.maximum(0, (cte[dj:] - cte[:-dj])[None, :] - shared))
        link[di, dj] = pen + length + lost - 1.2 * shared
    skip_j = 2.0 + np.minimum(3.0, lj / 80)
    skip_e = 2.0 + np.minimum(3.0, le * ratio / 80)

    fwd = np.full((m + 1, n + 1), inf)
    fwd[0, 0] = 0.0
    for i in range(m + 1):
        for j in range(n + 1):
            v = fwd[i, j]
            if v >= inf:
                continue
            for di, dj, _ in _BEADS:
                a, b = i + di, j + dj
                if a > m or b > n:
                    continue
                c = v + (link[di, dj][i, j] if di and dj else skip_j[i] if di else skip_e[j])
                if c < fwd[a, b]:
                    fwd[a, b] = c
    bwd = np.full((m + 1, n + 1), inf)
    bwd[m, n] = 0.0
    for i in range(m, -1, -1):
        for j in range(n, -1, -1):
            v = bwd[i, j]
            if v >= inf:
                continue
            for di, dj, _ in _BEADS:
                a, b = i - di, j - dj
                if a < 0 or b < 0:
                    continue
                c = v + (link[di, dj][a, b] if di and dj else skip_j[a] if di else skip_e[b])
                if c < bwd[a, b]:
                    bwd[a, b] = c
    # cheapest complete alignment through each link
    through = np.full((m, n), inf)
    for (di, dj), cost in link.items():
        tot = fwd[: m - di + 1, : n - dj + 1] + cost + bwd[di:, dj:]
        for x in range(di):
            for y in range(dj):
                view = through[x : x + tot.shape[0], y : y + tot.shape[1]]
                np.minimum(view, tot, out=view)
    best = fwd[m, n]
    out = []
    for i in range(m):
        row = through[i]
        on = np.flatnonzero(row <= best + 1e-6)
        res: dict[int, float] = {}
        for j in on:
            rest = np.delete(row, on)
            alone = fwd[i, :] + skip_j[i] + bwd[i + 1, :]  # leaving the paragraph unlinked
            res[int(j)] = float(min(rest.min() if len(rest) else inf, alone.min()) - best)
        out.append(res)
    return out


# ---------------------------------------------------------------- routes

@dataclass
class _Target:
    """Proposed English place for one row of the proof."""

    para: int
    sheet: int
    support: float
    method: str
    evidence: dict[str, float] = field(default_factory=dict)


def _draft_route(jas: list[_JaPara], ens: list[EnPara], units: list[_Unit]) -> dict[tuple[int, int], _Target]:
    """{(japanese paragraph, row): target} through the working draft."""
    out: dict[tuple[int, int], _Target] = {}
    if not units:
        return out
    ja_text, en_text = [u.ja for u in units], [u.en for u in units]
    # English side: which lines of the PDF belong to which unit
    lines_of: dict[int, list[tuple[float, int, int, float]]] = defaultdict(list)  # unit -> (frac, para, line, support)
    run = [i for i, p in enumerate(ens) if p.role in ("body", "heading", "equation")]
    for i, hits in zip(run, _row_hits([[e.text for e in ens[i].lines] for i in run], en_text, 6, _norm_en)):
        for k, h in enumerate(hits):
            if h.support >= 0.25 and h.frac is not None and h.support > 1.3 * h.rival:
                lines_of[h.unit].append((h.frac, i, k, h.support))
    loose = [i for i, p in enumerate(ens) if p.role in ("caption", "other")]
    for i, (k, sim, second) in zip(loose, _free_match([ens[i].text for i in loose], en_text, 6, _norm_en)):
        if k >= 0 and sim >= 0.3 and sim > 1.4 * second:
            for q in range(len(ens[i].lines)):
                lines_of[k].append(((q + 0.5) / len(ens[i].lines), i, q, sim))
    for k, ls in lines_of.items():
        # a paragraph that contributes almost nothing to a unit got there by accident
        share: Counter = Counter()
        for _, i, _, s in ls:
            share[i] += s
        total = sum(share.values())
        kept = sorted((x for x in ls if share[x[1]] >= 0.08 * total or share[x[1]] / len(ens[x[1]].lines) > 0.5), key=lambda x: (x[1], x[2]))
        lines_of[k] = [(f, *x[1:]) for f, x in zip(_rising([x[0] for x in kept], [x[3] for x in kept]), kept)]

    def put(a: int, r: int, unit: int, frac: float, support: float) -> None:
        ls = lines_of.get(unit)
        if not ls:
            return
        f, i, k, s = min(ls, key=lambda x: abs(x[0] - frac))
        own = [x[3] for x in ls if x[1] == i]
        out[a, r] = _Target(i, ens[i].lines[k].sheet, support, "draft", {"ja": support, "en": sum(own) / len(own), "pair": units[unit].quality, "unit": unit})

    run = [i for i, p in enumerate(jas) if p.role in ("body", "heading", "equation")]
    for a, hits in zip(run, _row_hits([[r.text for r in jas[i].rows] for i in run], ja_text, 3, _norm_ja)):
        for unit in {h.unit for h in hits}:
            own = [h for h in hits if h.unit == unit and h.frac is not None]
            for h, f in zip(own, _rising([h.frac for h in own], [h.support for h in own])):
                h.frac = f
        good = [(r, h) for r, h in enumerate(hits) if h.support >= 0.15 and h.frac is not None and h.support > 1.2 * h.rival]
        if not good:
            continue
        for r, h in enumerate(hits):
            if (r, h) in good:
                put(a, r, h.unit, h.frac, h.support)
            else:  # a poorly matched line between good ones of the same paragraph
                q, near = min(good, key=lambda t: abs(t[0] - r))
                per_row = 1.0 / max(1, sum(1 for x in hits if x.unit == near.unit))
                put(a, r, near.unit, min(1.0, max(0.0, near.frac + (r - q) * per_row)), 0.7 * near.support)
    loose = [i for i, p in enumerate(jas) if p.role in ("caption", "small")]
    for a, (k, sim, second) in zip(loose, _free_match([jas[i].text for i in loose], ja_text, 3, _norm_ja)):
        if k >= 0 and sim >= 0.25 and sim > 1.4 * second:
            for r in range(len(jas[a].rows)):
                put(a, r, k, (r + 0.5) / len(jas[a].rows), sim)
    return out


def _token_route(jas: list[_JaPara], ens: list[EnPara]) -> dict[int, tuple[list[int], float]]:
    """{japanese paragraph: (english paragraphs, strength)} from language-independent signs. A strength of 9
    or more on a heading, caption or equation means that its own number was found on the other side."""
    out: dict[int, tuple[list[int], float]] = {}
    ja_run = [i for i, p in enumerate(jas) if p.role in ("body", "heading")]
    en_run = [i for i, p in enumerate(ens) if p.role in ("body", "heading")]
    for a, links in zip(ja_run, _token_alignment([jas[i].text for i in ja_run], [ens[i].text for i in en_run])):
        if links:
            out[a] = ([en_run[j] for j in sorted(links)], max(links.values()))
    # so do numbered section headings, the chapter title and the heading of the reference list
    def section(t: str) -> str | None:
        m = re.match(r"^(\d{1,2})[\s.]*(?=\D)", _nfkc(t))
        return m.group(1) if m else None

    en_head = [i for i in en_run if ens[i].role == "heading"]
    ja_head = [a for a in ja_run if jas[a].role == "heading"]
    numbers = Counter(section(ens[i].text) for i in en_head)
    for a in ja_head:
        k = section(jas[a].text)
        same = [i for i in en_head if k and numbers[k] == 1 and section(ens[i].text) == k]
        if same:
            out[a] = (same, 9.0)
        elif re.match(r"^(参考|引用)?文献", jas[a].text):
            same = [i for i in en_head if re.match(r"^references", ens[i].text, re.I)]
            if same:
                out[a] = (same[-1:], 9.0)
        elif a == 0 and _CHAPTER_JA.match(_nfkc(jas[a].text)) and en_head[:1] == [0]:
            out[a] = ([0], 9.0)
    # captions carry their own number; where OCR spoilt it, their order decides
    for kind in "ft":
        cj = [a for a, p in enumerate(jas) if p.role == "caption" and p.number and p.number[0] == kind]
        cj.sort(key=lambda a: _label_key(jas[a].number[1:]))
        ce = [i for i, p in enumerate(ens) if p.role == "caption" and (p.text[:1] in "Tt") == (kind == "t")]
        for a, i, sure in _pair_captions([jas[a].number[1:] for a in cj], [ens[i].number for i in ce]):
            out[cj[a]] = ([ce[i]], 9.0 if sure else 8.0)
    en_eq: dict[str, list[int]] = defaultdict(list)
    for i, p in enumerate(ens):
        if p.role == "equation" and p.number:
            en_eq[p.number].append(i)
    for a, p in enumerate(jas):
        if p.role == "equation" and p.number and len(en_eq.get(p.number, ())) == 1:
            out[a] = (en_eq[p.number], 9.0)
    return out


def _label_key(label: str) -> tuple[str, int]:
    head, _, tail = label.partition("-")
    return head.zfill(2), int(re.sub(r"\D", "", tail) or 0)


def _pair_captions(ja: list[str], en: list[str | None]) -> list[tuple[int, int, bool]]:
    """Both lists run through the chapter in numerical order; en may hold None or a misread number."""
    inf = float("inf")
    m, n = len(ja), len(en)
    best = [[inf] * (n + 1) for _ in range(m + 1)]
    back = {}
    best[0][0] = 0.0
    for i in range(m + 1):
        for j in range(n + 1):
            v = best[i][j]
            if v == inf:
                continue
            steps = [(1, 0, 1.5), (0, 1, 1.5)]
            if i < m and j < n:
                steps.append((1, 1, 0.0 if ja[i] == en[j] else 1.0 if en[j] is None else 2.0))
            for di, dj, c in steps:
                if i + di <= m and j + dj <= n and v + c < best[i + di][j + dj]:
                    best[i + di][j + dj] = v + c
                    back[i + di, j + dj] = (i, j)
    out = []
    i, j = m, n
    while (i, j) != (0, 0):
        a, b = back[i, j]
        if i - a and j - b:
            out.append((a, b, ja[a] == en[b]))
        i, j = a, b
    out.reverse()
    # an unread number is believed only between two that were read
    good = {k for k, x in enumerate(out) if x[2]}
    return [x for k, x in enumerate(out) if x[2] or (k == 0 or k - 1 in good) and (k == len(out) - 1 or k + 1 in good) and (k - 1 in good or k + 1 in good)]


def _agreement(jas: list[_JaPara], ens: list[EnPara], toks: dict[int, tuple[list[int], float]], half: int = 4) -> dict[int, float]:
    """Around every linked paragraph: which share of the signs known to both chapters sits where the token route
    says. About 0.9 where the alignment holds, about 0.1 where it only follows paragraph lengths."""
    order = [a for a in sorted(toks) if jas[a].role in ("body", "heading")]
    te = [tokens(p.text, "en") for p in ens]
    df = Counter(t for s in te for t in s)
    got, all_ = [], []
    for a in order:
        known = {t for t in tokens(jas[a].text, "ja") if t in df}
        there = set().union(*(te[i] for i in toks[a][0]))
        got.append(sum(_STRONG[t[0]] / df[t] ** 0.5 for t in known & there))
        all_.append(sum(_STRONG[t[0]] / df[t] ** 0.5 for t in known))
    out = {}
    for i, a in enumerate(order):
        lo, hi = max(0, i - half), i + half + 1
        out[a] = (sum(got[lo:hi]) + 0.1) / (sum(all_[lo:hi]) + 0.4)
    return out


def _reference_route(jas: list[_JaPara], ens: list[EnPara]) -> dict[int, tuple[int, float, float]]:
    """Reference lists stay in the original language: compare them directly."""
    a = [i for i, p in enumerate(jas) if p.role == "reference"]
    b = [i for i, p in enumerate(ens) if p.role == "reference"]
    if not a or not b:
        return {}
    res = _free_match([jas[i].text for i in a], [ens[i].text for i in b], 5, _norm_en)
    return {i: (b[k], sim, second) for i, (k, sim, second) in zip(a, res) if k >= 0}


# ---------------------------------------------------------------- joining the routes

def _logistic(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def align_chapter_full(english_path, en_range: tuple[int, int], clean_sheets: Sequence[SheetText], bilingual_docx=None, min_score: float = MIN_SCORE, routes: Sequence[str] = ("draft", "tokens")) -> Alignment:
    """Segments, and the places left open with the reason why."""
    ens = english_paragraphs(english_path, en_range[0], en_range[1])
    jas, outside = _ja_paragraphs(clean_sheets)
    gaps = [Gap(_jp(rows), "outside_chapter") for rows in _by_leaf(outside)]
    if not ens or not jas:
        return Alignment([], gaps + [Gap(_jp(rows), "unmatched") for p in jas for rows in _by_leaf(p.rows)])
    units = draft_units(bilingual_docx) if bilingual_docx and "draft" in routes else []
    draft = _draft_route(jas, ens, units)
    warning = None
    running = [(a, r) for a, p in enumerate(jas) if p.role == "body" for r in range(len(p.rows))]
    if units and len(running) >= 30 and sum(k in draft for k in running) < 0.3 * len(running):
        draft, warning = {}, "draft_mismatch"  # a draft of another chapter or version
    toks = _token_route(jas, ens) if "tokens" in routes else {}
    around = _agreement(jas, ens, toks)
    refs = _reference_route(jas, ens)

    share = _shares(jas, toks)
    claims: dict[int, set[int]] = defaultdict(set)  # english paragraph -> japanese paragraphs the draft puts there
    for (a, _), t in draft.items():
        if t.evidence["ja"] >= 0.5 and t.evidence["en"] >= 0.6:
            claims[t.para].add(a)
    segs: list[Segment] = []
    fallback: dict[int, list[_Target | None]] = {}
    placed: dict[int, tuple[int, int]] = {}  # japanese paragraph -> first and last english paragraph
    for a, p in enumerate(jas):
        targets: list[_Target | None] = [draft.get((a, r)) for r in range(len(p.rows))]
        tok = toks.get(a)
        if p.role == "equation":  # the draft only knows the paragraph around it
            fallback[a] = targets
            targets = [None] * len(p.rows)
        if p.role == "reference" and a in refs:
            i, sim, second = refs[a]
            score = _logistic(12 * (sim - 0.35) + 4 * min(0.5, sim - second) - 0.5)
            targets = [_Target(i, _part_at(ens[i], r, len(p.rows)), sim, "text", {"score": score}) for r in range(len(p.rows))]
        elif tok and (not any(targets) and not (p.role == "body" and all(claims[j] - {a} for j in tok[0])) or p.role == "heading" and tok[1] >= 9.0):
            # (a paragraph the draft does not know may have no original; it must not share somebody else's)
            k = tok[0]
            lo, hi = share.get(a, (0.0, 1.0))
            for r in range(len(p.rows)):
                i, s = _proportional([ens[j] for j in k], lo + (hi - lo) * (r + 0.5) / len(p.rows))
                targets[r] = _Target(k[i], s, 0.0, "number" if p.role in ("caption", "equation") or p.role == "heading" and tok[1] >= 9.0 else "tokens", {"strength": tok[1], "wide": len(k), "of": tuple(k), "around": around.get(a, 0.0)})
        _smooth(targets)
        for rows, t in _runs(p.rows, targets):
            if t is None:
                gaps.append(Gap(_jp(rows), "unmatched"))
                continue
            if tok and t.method == "draft" and around.get(a, 1.0) < 0.5:
                pass  # the signs do not hold here, so they neither confirm nor contradict
            elif tok and t.method == "draft" and t.para not in tok[0]:
                if any(x is not None and x.para in tok[0] for x in targets):
                    t.evidence["conflict"] = 0  # the rest of the paragraph agrees
                else:  # 2: nobody else claims the place the signs point to
                    t.evidence["conflict"] = 1 if any(claims[j] - {a} for j in tok[0]) else 2
            elif tok:
                t.evidence["conflict"] = -1  # agreement
            score, method, reason = _score(t, tok)
            if score < min_score:
                gaps.append(Gap(_jp(rows), reason))
                continue
            lo, hi = placed.get(a, (t.para, t.para))
            placed[a] = (min(lo, t.para), max(hi, t.para))
            en = _en_several([ens[j] for j in t.evidence["of"]], t.sheet) if t.evidence.get("wide", 1) > 1 else _en(ens[t.para], t.sheet)
            segs.append(Segment(_jp(rows), en, score, method, p.role, {**t.evidence, "ja_para": a, "en_para": t.para}))
    segs, gaps = _fill_between(jas, ens, segs, gaps, placed, fallback)
    segs, gaps = _drop_outliers(segs, gaps)
    held = sum(1 for a, r in running for s in segs if s.evidence["ja_para"] == a and s.jp["sheet"] == jas[a].rows[r].sheet and s.jp["side"] == jas[a].rows[r].side and s.jp["rect"][1] <= jas[a].rows[r].mid <= s.jp["rect"][3])
    if len(running) >= 30 and held < 0.25 * len(running):
        # so little fits that the few hits are accidents: wrong chapter, wrong range, or a different edition
        gaps += [Gap(s.jp, "low_score") for s in segs]
        segs, warning = [], "english_mismatch"
    gaps = _widen_captions(segs, gaps, jas, ens, clean_sheets)
    notes = [(r.sheet, r.side, r.mid) for p in jas if p.role == "small" and _NOTE_JA.match(_nfkc(p.text)) for r in p.rows]
    for g in gaps:
        if any(n[:2] == (g.jp["sheet"], g.jp["side"]) and g.jp["rect"][1] <= n[2] <= g.jp["rect"][3] for n in notes):
            g.reason = "note"
    order = {"left": 0, "single": 0, "right": 1}
    segs.sort(key=lambda s: (s.jp["sheet"], order[s.jp["side"]], s.jp["rect"][1]))
    gaps.sort(key=lambda s: (s.jp["sheet"], order[s.jp["side"]], s.jp["rect"][1]))
    stats = {"ja_paragraphs": len(jas), "en_paragraphs": len(ens), "draft_units": len(units), "body_lines": len(running), "body_lines_linked": held if segs else 0}
    return Alignment(segs, gaps, {**stats, "warning": warning} if warning else stats)


def align_chapter(english_path, en_range: tuple[int, int], clean_sheets: Sequence[SheetText], bilingual_docx=None) -> list[Segment]:
    """Trustworthy links only. Use align_chapter_full to also get the reasons for the gaps."""
    return align_chapter_full(english_path, en_range, clean_sheets, bilingual_docx).segments


def _score(t: _Target, tok) -> tuple[float, str, str]:
    """Probability that the link is right. The weights were fitted on alignments disturbed on purpose
    (characters replaced, draft paragraphs removed or swapped) and compared with the undisturbed result."""
    e = t.evidence
    if t.method == "text":
        return e["score"], "text", "low_score"
    if t.method == "number":
        return 0.95 if e["strength"] >= 9.0 else 0.8, "number", "low_score"
    if t.method == "tokens":
        s = _logistic(-5.0 + 11.0 * min(0.75, e["around"]) + 0.5 * min(2.0, max(0.0, e["strength"])))
        return (s if e["wide"] < 3 else 0.8 * s), "tokens", "low_score"
    x = -8.6 + 9.8 * min(0.5, e["ja"]) + 8.0 * min(0.8, e["en"])
    conflict = e.get("conflict", 0)
    # A real draft has far fewer swapped pairs than the disturbed ones, so a contradiction about a place that
    # the draft gives to somebody else (1) weighs less than the fit says; the token route is usually off by one there.
    x += {-1: 2.6, 0: 0.0, 1: -1.8, 2: -4.6}[conflict]
    return _logistic(x), "both" if conflict == -1 else "draft", "conflict" if conflict == 2 else "low_score"


def _shares(jas, toks) -> dict[int, tuple[float, float]]:
    """When several Japanese paragraphs stand for the same English text each covers only its part of it."""
    out: dict[int, tuple[float, float]] = {}
    order = sorted(toks)
    i = 0
    while i < len(order):
        j = i
        while j < len(order) and toks[order[j]][0] == toks[order[i]][0]:
            j += 1
        if j - i > 1:
            sizes = [len(jas[a].text) for a in order[i:j]]
            total, at = sum(sizes) or 1, 0
            for a, n in zip(order[i:j], sizes):
                out[a] = (at / total, (at + n) / total)
                at += n
        i = j
    return out


def _en_several(ps: Sequence[EnPara], sheet: int) -> dict[str, Any]:
    parts: dict[int, list[Rect]] = defaultdict(list)
    for p in ps:
        for x in p.parts:
            parts[x["sheet"]].append(x["rect"])
    joined = [{"sheet": s, "rect": _union(r)} for s, r in sorted(parts.items())]
    out = dict(next((x for x in joined if x["sheet"] == sheet), joined[0]))
    if len(joined) > 1:
        out["parts"] = joined
    return out


def _rising(values: list[float], weights: list[float]) -> list[float]:
    """Closest non-decreasing sequence (pool adjacent violators)."""
    blocks: list[list[float]] = []
    for v, w in zip(values, weights):
        blocks.append([v, max(w, 1e-6), 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            b = blocks.pop()
            a = blocks[-1]
            a[0] = (a[0] * a[1] + b[0] * b[1]) / (a[1] + b[1])
            a[1] += b[1]
            a[2] += b[2]
    return [b[0] for b in blocks for _ in range(int(b[2]))]


def _smooth(targets: list[_Target | None]) -> None:
    """One or two lines that leave their paragraph for a neighbour and come back are a slip, not a jump."""
    key = [(t.para, t.sheet) if t else None for t in targets]
    i = 0
    while i < len(targets):
        j = i
        while j < len(targets) and key[j] == key[i]:
            j += 1
        if 0 < i and j < len(targets) and j - i <= 2 and key[i - 1] is not None and key[i - 1] == key[j] and i >= j - i:
            for r in range(i, j):
                a = targets[i - 1]
                targets[r] = _Target(a.para, a.sheet, a.support, a.method, dict(a.evidence))
                key[r] = key[i - 1]
        i = j


def _part_at(p: EnPara, r: int, n: int) -> int:
    return p.lines[min(len(p.lines) - 1, int((r + 0.5) / n * len(p.lines)))].sheet


def _proportional(ps: Sequence[EnPara], f: float) -> tuple[int, int]:
    """Paragraph and sheet at the fraction f of several consecutive paragraphs."""
    flat = [(i, e.sheet) for i, p in enumerate(ps) for e in p.lines]
    return flat[min(len(flat) - 1, int(f * len(flat)))]


def _runs(rows: list[_Row], targets: Sequence[_Target | None]):
    """Stretches of rows on one leaf with one English place; evidence is averaged."""
    out: list[tuple[list[_Row], list[_Target | None]]] = []
    for r, t in zip(rows, targets):
        if out:
            q, u = out[-1][0][-1], out[-1][1][-1]
            same = (t is None) == (u is None) and (t is None or (t.para, t.sheet) == (u.para, u.sheet))
            if same and (q.sheet, q.side) == (r.sheet, r.side):
                out[-1][0].append(r)
                out[-1][1].append(t)
                continue
        out.append(([r], [t]))
    for rs, ts in out:
        t = ts[0]
        if t is None:
            yield rs, None
            continue
        ev = {k: (sum(x.evidence[k] for x in ts) / len(ts) if isinstance(v, float) else v) for k, v in t.evidence.items()}
        yield rs, _Target(t.para, t.sheet, sum(x.support for x in ts) / len(ts), t.method, ev)


def _by_leaf(rows: list[_Row]) -> list[list[_Row]]:
    out: list[list[_Row]] = []
    for r in rows:
        if out and (out[-1][-1].sheet, out[-1][-1].side) == (r.sheet, r.side):
            out[-1].append(r)
        else:
            out.append([r])
    return out


def _jp(rows: list[_Row]) -> dict[str, Any]:
    nos = [n for r in rows for n in r.nos]
    return {"sheet": rows[0].sheet, "side": rows[0].side, "line0": min(nos, default=None), "line1": max(nos, default=None), "rect": _union(r.rect for r in rows)}


def _en(p: EnPara, sheet: int) -> dict[str, Any]:
    part = next((x for x in p.parts if x["sheet"] == sheet), p.parts[0])
    out = {"sheet": part["sheet"], "rect": part["rect"]}
    if len(p.parts) > 1:
        out["parts"] = p.parts
    return out


def _fill_between(jas, ens, segs, gaps, placed, fallback):
    """An equation, a heading or a short stretch whose neighbours are linked to places close together in English."""
    flow = ("body", "heading", "equation")
    run = [i for i, p in enumerate(jas) if p.role in flow]
    done: set[tuple] = set()
    for at, a in enumerate(run):
        p = jas[a]
        if a in placed:
            continue
        before = next((i for i in reversed(run[max(0, at - 5):at]) if i in placed), None)
        after = next((i for i in run[at + 1:at + 6] if i in placed), None)
        found = None
        if before is not None and after is not None:
            lo, hi = placed[before][1], placed[after][0]
            inner = [i for i in range(lo + 1, hi) if ens[i].role in flow]
            same = [i for i in inner if ens[i].role == p.role]
            waiting = [i for i in run[run.index(before) + 1:run.index(after)] if i not in placed and jas[i].role == p.role]
            if lo <= hi and len(inner) <= 6:
                if len(same) == len(waiting):  # as many places as paragraphs without one: pair them in order
                    found = (same[waiting.index(a)], 0.85 if len(same) == 1 else 0.75)
                elif len(inner) == 1 or p.role == "equation" and not same and hi - lo <= 2:
                    found = (inner[0] if inner else lo, 0.75)
        if found is None and a in fallback and any(fallback[a]):
            t = next(t for t in fallback[a] if t)
            if (before is None or placed[before][0] <= t.para) and (after is None or t.para <= placed[after][1]):
                found = (t.para, 0.7)
        if found is None:
            continue
        for rows in _by_leaf(p.rows):
            jp = _jp(rows)
            key = (jp["sheet"], jp["side"], *jp["rect"])
            if any((g.jp["sheet"], g.jp["side"], *g.jp["rect"]) == key and g.reason != "conflict" for g in gaps):
                done.add(key)
                e = ens[found[0]]
                segs.append(Segment(jp, _en(e, e.sheet), found[1], "between", p.role, {"ja_para": a, "en_para": found[0]}))
    return segs, [g for g in gaps if (g.jp["sheet"], g.jp["side"], *g.jp["rect"]) not in done]


def _drop_outliers(segs: list[Segment], gaps: list[Gap]) -> tuple[list[Segment], list[Gap]]:
    """Running text keeps its order. A link that breaks the order of its better supported neighbours goes,
    and so does a section number or a token link that no neighbour confirms."""
    alone = []
    flow = sorted((s for s in segs if s.role in ("body", "heading", "equation")), key=lambda s: s.evidence["ja_para"])
    for i, s in enumerate(flow):
        if s.method in ("number", "tokens") and s.role != "equation":
            e, a = s.evidence["en_para"], s.evidence["ja_para"]
            if not any(q is not s and 0 < abs(q.evidence["ja_para"] - a) <= 4 and abs(q.evidence["en_para"] - e) <= 6 and (q.evidence["ja_para"] - a) * (q.evidence["en_para"] - e) >= 0 for q in flow[max(0, i - 6):i + 7]):
                alone.append(id(s))
    gaps = gaps + [Gap(s.jp, "low_score") for s in segs if id(s) in alone]
    segs = [s for s in segs if id(s) not in alone]
    run = [s for s in segs if s.role in ("body", "heading") and "en_para" in s.evidence]
    run.sort(key=lambda s: s.evidence["ja_para"])
    if len(run) < 3:
        return segs, gaps
    # heaviest non-decreasing chain
    best = [s.score for s in run]
    prev = [-1] * len(run)
    for i, s in enumerate(run):
        for j in range(i):
            if run[j].evidence["en_para"] <= s.evidence["en_para"] and best[j] + s.score > best[i]:
                best[i], prev[i] = best[j] + s.score, j
    i = max(range(len(run)), key=best.__getitem__)
    chain = set()
    while i >= 0:
        chain.add(id(run[i]))
        i = prev[i]
    bad = [s for s in run if id(s) not in chain]
    gone = {id(s) for s in bad}
    return [s for s in segs if id(s) not in gone], gaps + [Gap(s.jp, "conflict") for s in bad]


def _widen_captions(segs, gaps, jas, ens, sheets) -> list[Gap]:
    """A caption also answers for its picture or table: stretch both rectangles over the space next to it.

    Lettering inside figures cannot be matched by itself; what the stretched rectangle covers is no gap.
    """
    solid: dict[tuple[int, str], list[Rect]] = defaultdict(list)
    for p in jas:
        for r in p.rows:
            if p.role not in ("small", "reference") or p.role == "reference" and len(p.rows) > 0 and _in_reference_list(p, jas):
                solid[r.sheet, r.side].append(r.rect)
    for st in sheets:
        for ln in st.lines:
            if ln.role in ("header", "folio"):
                solid[st.sheet, ln.side].append(ln.rect)
    covered: list[tuple[int, str, Rect]] = []
    for s in segs:
        if s.role != "caption":
            continue
        key = (s.jp["sheet"], s.jp["side"])
        x0, y0, x1, y1 = s.jp["rect"]
        table = jas[s.evidence["ja_para"]].text[:1] in "表Tt"
        labels = [r.rect for p in jas if p.role in ("small", "reference") for r in p.rows if (r.sheet, r.side) == key]
        if table:
            stop = min((r[1] for r in solid[key] if r[1] >= y1 - 1), default=1e9)
            inside = [r for r in labels if y1 - 1 <= r[1] and r[3] <= stop + 1]
            if inside:
                s.jp["rect"] = _union([s.jp["rect"], *inside])
        else:
            leaf = next((st.leaf(key[1]) for st in sheets if st.sheet == key[0]), None)
            stop = max((r[3] for r in solid[key] if r[3] <= y0 + 1), default=leaf.rect[1] if leaf else y0)
            inside = [r for r in labels if stop - 1 <= r[1] and r[3] <= y0 + 1]
            if y0 - stop > 30:
                s.jp["rect"] = _union([[x0, stop + 1, x1, y1], *inside])
        covered.append((*key, s.jp["rect"]))
        # the same on the English page
        en = ens[s.evidence["en_para"]]
        if not table and s.en["sheet"] == en.sheet:
            ex0, ey0, ex1, ey1 = en.parts[0]["rect"]
            above = [part["rect"][3] for p in ens if p is not en and p.role != "other" for part in p.parts if part["sheet"] == en.sheet and part["rect"][3] <= ey0 + 2]
            stop = max(above, default=0.056 * 660)
            if ey0 - stop > 30:
                s.en = {**s.en, "rect": [ex0, round(stop + 1, 2), ex1, ey1]}

    def hidden(g: Gap) -> bool:
        r = g.jp["rect"]
        mid = (r[1] + r[3]) / 2
        return any(c[0] == g.jp["sheet"] and c[1] == g.jp["side"] and c[2][1] <= mid <= c[2][3] for c in covered)

    return [g for g in gaps if g.reason == "outside_chapter" or not hidden(g)]


def _in_reference_list(p, jas) -> bool:
    i = next(k for k, q in enumerate(jas) if q is p)
    return any(q.role == "heading" and re.match(r"^(参考|引用)?文献|^references", q.text, re.I) for q in jas[:i])


# ---------------------------------------------------------------- lookup

def lookup(segments: Sequence[Segment] | Alignment, sheet: int, side: str, y: float, gaps: Sequence[Gap] = (), reach: float = 10.0) -> Lookup:
    """English place for the height y (canonical pt) on one leaf of the clean proof, or None with the reason."""
    if isinstance(segments, Alignment):
        segments, gaps = segments.segments, segments.gaps
    here = [s for s in segments if s.jp["sheet"] == sheet and s.jp["side"] == side]

    def dist(rect) -> float:
        return max(rect[1] - y, y - rect[3], 0.0)

    inside = [s for s in here if dist(s.jp["rect"]) == 0]
    if inside:
        return Lookup(min(inside, key=lambda s: (s.jp["rect"][3] - s.jp["rect"][1], -s.score)), "ok")
    open_here = [g for g in gaps if g.jp["sheet"] == sheet and g.jp["side"] == side]
    blocked = [g for g in open_here if dist(g.jp["rect"]) == 0]
    if blocked:
        return Lookup(None, blocked[0].reason)
    close = min(here, key=lambda s: dist(s.jp["rect"]), default=None)
    if close is not None and dist(close.jp["rect"]) <= reach:
        return Lookup(close, "near")
    return Lookup(None, "no_text")
