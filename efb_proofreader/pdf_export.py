"""Writes approved corrections into a copy of a proof as standard PDF annotations.

The source file is copied byte for byte and the annotations are appended as an incremental update, so
nothing that was in the proof can get lost. Each correction is stored the way Acrobat stores it (a text
replacement is a Caret plus a StrikeOut, joined by /IRT and /RT /Group) and additionally gets a margin
note that can be read on paper without opening a pop-up.

Layout works in display space (what the reader sees, y down); the conversion to PDF user space goes
through pdfgeo. The independent check of the result lives in pdf_verify.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
import unicodedata
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

import cv2
import numpy as np
import pymupdf

from . import pdfgeo, strokes
from .pdfgeo import Quad, Rect, SheetGeom

UNDERLINE = "下線を引く"
OPS = ("replace", "delete", "insert", "underline", "equation", "index", "query", "reply")
NM_PREFIX = "EFBP-"
TMP_PREFIX = ".efb_export_"
SHEET_WORD = "別紙"

# Yu Gothic, Meiryo, Cambria and Segoe UI Symbol carry fsType 8 (editable embedding allowed).
FONT_CANDIDATES = (
    ("YuGothM.ttc", 0), ("YuGothR.ttc", 0), ("meiryo.ttc", 0),
    ("cambria.ttc", 1), ("cambria.ttc", 0), ("seguisym.ttf", 0),
)


@dataclass
class AnnotOp:
    """One approved correction. Coordinates are canonical (pdfgeo)."""

    id: str
    op: str  # one of OPS
    sheet: int  # 1-based
    quads: list[Quad] = field(default_factory=list)
    caret: tuple[float, float, float] | None = None  # (x, y_top, y_bottom) for insertions
    rect: Rect | None = None
    new_text: str = ""  # exact wording; stored unchanged as /Contents of a replacement or insertion
    popup: str = ""  # comment text of the other kinds; for replace/insert an extra remark, normally empty
    callout: str = ""  # margin note; derived from the fields above when empty
    label: str = ""  # short number shown in the note; the ID when empty
    reply_to: str = ""  # /NM of an existing annotation that this reply answers


@dataclass
class Style:
    author: str = ""  # /T; left out when empty
    index_mark: str = "box"  # box | underline
    index_note: bool = False
    colours: dict[str, tuple[float, float, float]] = field(default_factory=dict)
    text_size: float = 9.5
    label_size: float = 8.0
    line_width: float = 0.5
    mark_width: float = 1.0
    page_margin: float = 12.0  # printers cannot reach the last millimetres of the sheet
    max_note_width: float = 150.0
    font_dir: str | None = None  # defaults to the Windows font folder
    fonts: tuple[tuple[str, int], ...] = FONT_CANDIDATES
    timestamp: datetime | None = None

    DEFAULT_COLOURS = {
        "replace": (0.0, 0.22, 0.80), "delete": (0.0, 0.22, 0.80), "insert": (0.0, 0.22, 0.80), "underline": (0.0, 0.22, 0.80),
        "equation": (0.48, 0.10, 0.62), "index": (0.0, 0.48, 0.20),
        "query": (0.76, 0.33, 0.0), "reply": (0.76, 0.33, 0.0), "stamp": (0.25, 0.25, 0.25),
    }

    @classmethod
    def of(cls, value: "Style | dict[str, Any] | None") -> "Style":
        if isinstance(value, cls):
            return value
        value = dict(value or {})
        unknown = set(value) - {f.name for f in fields(cls)}
        if unknown:
            raise ExportError(["書式設定に不明な項目があります: " + "、".join(sorted(unknown))])
        if isinstance(value.get("timestamp"), str):
            value["timestamp"] = datetime.fromisoformat(value["timestamp"])
        style = cls(**value)
        if style.index_mark not in ("box", "underline"):
            raise ExportError([f"索引の印「{style.index_mark}」は使えません。"])
        if min(style.text_size, style.label_size) < 8:
            raise ExportError(["欄外の文字は8 pt以上にしてください。"])
        return style

    def colour(self, op: str) -> tuple[float, float, float]:
        return tuple(self.colours.get(op) or self.DEFAULT_COLOURS[op])


@dataclass
class PlacedNote:
    id: str
    sheet: int
    text: str
    rect: Rect | None  # canonical; None when the item has no margin note
    size: float
    short: bool  # the wording did not fit, the note only points to the separate sheet
    where: str  # outer | gutter | free
    ink_under_leader: float  # pt of printed matter or handwriting the leader runs across


@dataclass
class BuildReport:
    out_path: str
    source_sha256: str
    out_sha256: str = ""
    source_bytes: int = 0
    out_bytes: int = 0
    incremental: bool = True
    prefix_ok: bool = False
    ops: int = 0
    per_op: dict[str, int] = field(default_factory=dict)
    sheets: list[int] = field(default_factory=list)
    annotations: int = 0
    notes: list[PlacedNote] = field(default_factory=list)
    needs_sheet: list[str] = field(default_factory=list)  # wording must be given on the separate sheet
    fonts: list[str] = field(default_factory=list)
    stamp: str | None = None
    warnings: list[str] = field(default_factory=list)
    seconds: float = 0.0
    verify: Any = None

    def to_json(self) -> dict[str, Any]:
        d = {k: v for k, v in self.__dict__.items() if k not in ("notes", "verify")}
        d["notes"] = [asdict(n) for n in self.notes]
        d["verify"] = self.verify.to_json() if hasattr(self.verify, "to_json") else self.verify
        return d


class ExportError(Exception):
    """Refusal to write, with every reason in Japanese."""

    def __init__(self, problems: Sequence[str], report: Any = None):
        self.problems = list(problems)
        self.report = report
        super().__init__("\n".join(self.problems))


# --------------------------------------------------------------------------- checking the request


def check_ops(ops: Sequence[AnnotOp], geoms: Sequence[SheetGeom]) -> list[str]:
    """Everything that makes a request unsafe to write. An empty list means it can be written."""
    bad: list[str] = []
    seen: dict[str, int] = {}
    struck: dict[int, list[tuple[str, Rect]]] = {}
    for op in ops:
        who = f"項目 {op.id or '（IDなし）'}"
        if not str(op.id).strip():
            bad.append("IDのない項目があります。")
        seen[op.id] = seen.get(op.id, 0) + 1
        if op.op not in OPS:
            bad.append(f"{who}: 種別「{op.op}」は書き出せません。")
            continue
        if not isinstance(op.sheet, int) or not 1 <= op.sheet <= len(geoms):
            bad.append(f"{who}: PDFの第{op.sheet}面はありません（全{len(geoms)}面）。")
            continue
        g = geoms[op.sheet - 1]
        for name in ("new_text", "popup", "callout", "label", "id"):
            if any(unicodedata.category(c) in ("Cc", "Cs", "Co", "Cn") and c != "\n" for c in getattr(op, name) or ""):
                bad.append(f"{who}: 文字として表示できない制御文字などが含まれています。")
                break
        if op.op in ("replace", "insert") and not op.new_text.strip("\n"):
            bad.append(f"{who}: 訂正文が空です。")
        if op.op in ("query", "reply") and not (op.callout or op.popup or op.new_text).strip():
            bad.append(f"{who}: 照会・回答の文が空です。")
        if op.callout and op.op in ("replace", "insert") and SHEET_WORD not in op.callout and op.new_text not in op.callout:
            bad.append(f"{who}: 欄外の表示に訂正文が含まれていません。")
        if op.op in ("replace", "delete", "underline", "index") and not op.quads:
            bad.append(f"{who}: 対象の文字位置がありません。")
        if op.op == "insert" and not op.caret:
            bad.append(f"{who}: 挿入位置がありません。")
        if op.op == "equation" and not (op.rect or op.quads):
            bad.append(f"{who}: 数式の範囲がありません。")
        if op.op in ("query", "reply") and not (op.quads or op.rect or op.caret):
            bad.append(f"{who}: 位置がありません。")
        for q in op.quads or []:
            if len(q) != 8 or not all(np.isfinite(q)):
                bad.append(f"{who}: 位置データが壊れています。")
                break
            b = pdfgeo.quad_bbox(q)
            if b[2] - b[0] < 0.5 or b[3] - b[1] < 0.5:
                bad.append(f"{who}: 対象の範囲に大きさがありません。")
                break
            if not _inside(b, g):
                bad.append(f"{who}: 位置が紙面の外にあります。")
                break
        else:
            if op.op in ("replace", "delete"):
                for q in op.quads:
                    b = pdfgeo.quad_bbox(q)
                    for other, r in struck.get(op.sheet, []):
                        if other != op.id and _overlap(b, r) > 0.25:
                            bad.append(f"{who}: 項目 {other} と同じ文字を訂正しようとしています。")
                            break
                    struck.setdefault(op.sheet, []).append((op.id, b))
        if op.caret is not None:
            c = tuple(op.caret)
            if len(c) != 3 or not all(np.isfinite(c)) or c[2] - c[1] < 0.5:
                bad.append(f"{who}: 挿入位置のデータが壊れています。")
            elif not _inside([c[0], c[1], c[0], c[2]], g):
                bad.append(f"{who}: 挿入位置が紙面の外にあります。")
        if op.rect is not None:
            r = list(op.rect)
            if len(r) != 4 or not all(np.isfinite(r)) or r[2] - r[0] < 0.5 or r[3] - r[1] < 0.5:
                bad.append(f"{who}: 範囲のデータが壊れています。")
            elif not _inside(r, g):
                bad.append(f"{who}: 範囲が紙面の外にあります。")
    bad += [f"ID {i} が{n}件重複しています。" for i, n in seen.items() if n > 1]
    return list(dict.fromkeys(bad))


def _inside(b: Sequence[float], g: SheetGeom, tol: float = 0.5) -> bool:
    return b[0] >= -tol and b[1] >= -tol and b[2] <= g.width + tol and b[3] <= g.height + tol


def _overlap(a: Sequence[float], b: Sequence[float]) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    return w * h / min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))


# --------------------------------------------------------------------------- text and fonts


class Fonts:
    """Picks a font per character and embeds only the glyphs in use."""

    def __init__(self, style: Style):
        folder = Path(style.font_dir or Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts")
        self.fonts: list[pymupdf.Font] = []
        for name, index in style.fonts:
            path = folder / name
            if path.is_file():
                try:
                    self.fonts.append(_open_font(path, index))
                except Exception:  # an unreadable font file is the same as a missing one
                    continue
        self.advances: dict[str, float] = {}
        self.builtin_only = not self.fonts
        self.fonts.append(pymupdf.Font("japan"))
        self.used: dict[int, dict[int, int]] = {}  # font -> {codepoint: character code in the PDF font}

    def pick(self, ch: str) -> tuple[int, int]:
        """(font index, glyph id). Raises KeyError when no font has the character."""
        cp = ord(ch)
        for i, f in enumerate(self.fonts):
            gid = f.has_glyph(cp)
            if gid:
                return i, gid
        raise KeyError(ch)

    def missing(self, text: str) -> str:
        out = []
        for ch in text:
            if ch == "\n":
                continue  # line breaks are layout, not glyphs
            try:
                self.pick(ch)
            except KeyError:
                out.append(ch)
        return "".join(dict.fromkeys(out))

    def advance(self, ch: str) -> float:
        if ch not in self.advances:
            i, _ = self.pick(ch)
            self.advances[ch] = self.fonts[i].glyph_advance(ord(ch))
        return self.advances[ch]

    def width(self, text: str, size: float) -> float:
        return sum(self.advance(c) for c in text) * size

    def runs(self, text: str) -> list[tuple[int, str]]:
        """Consecutive characters of the same font as (font index, hex string of character codes)."""
        out: list[tuple[int, str]] = []
        for ch in text:
            i, _ = self.pick(ch)
            table = self.used.setdefault(i, {})
            code = table.setdefault(ord(ch), len(table) + 1)
            if out and out[-1][0] == i:
                out[-1] = (i, out[-1][1] + f"{code:04X}")
            else:
                out.append((i, f"{code:04X}"))
        return out

    def embed(self, doc: pymupdf.Document) -> tuple[dict[int, int], list[str]]:
        """Write one composite font per used file. Returns {font index: xref} and the font names.

        Every character gets a code of its own. Fonts often share one glyph between look-alikes
        (minus and full-width hyphen); with shared codes the text could not be read back correctly.
        """
        xrefs, names = {}, []
        for i, table in sorted(self.used.items()):
            font = self.fonts[i]
            descriptor, base = self._subset(font, table, doc)
            by_code = sorted((code, cp) for cp, code in table.items())
            gids = b"\0\0" + b"".join(font.has_glyph(cp).to_bytes(2, "big") for _, cp in by_code)
            gid_map = doc.get_new_xref()
            doc.update_object(gid_map, "<<>>")
            doc.update_stream(gid_map, gids, new=1, compress=1)
            pairs = [f"<{code:04X}> <{chr(cp).encode('utf-16-be').hex().upper()}>" for code, cp in by_code]
            chunks = [pairs[k:k + 100] for k in range(0, len(pairs), 100)]
            cmap = ("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
                    "/CIDSystemInfo <</Registry (Adobe) /Ordering (UCS) /Supplement 0>> def\n"
                    "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
                    "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
                    + "".join(f"{len(c)} beginbfchar\n" + "\n".join(c) + "\nendbfchar\n" for c in chunks)
                    + "endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n")
            to_unicode = doc.get_new_xref()
            doc.update_object(to_unicode, "<<>>")
            doc.update_stream(to_unicode, cmap.encode("ascii"), new=1, compress=1)
            widths = " ".join(f"{1000 * font.glyph_advance(cp):.0f}" for _, cp in by_code)
            cid = doc.get_new_xref()
            doc.update_object(cid, f"<</Type/Font/Subtype/CIDFontType2/BaseFont/{base}"
                                   f"/CIDSystemInfo<</Registry(Adobe)/Ordering(Identity)/Supplement 0>>"
                                   f"/FontDescriptor {descriptor} 0 R/DW 1000/W[1[{widths}]]/CIDToGIDMap {gid_map} 0 R>>")
            xrefs[i] = doc.get_new_xref()
            doc.update_object(xrefs[i], f"<</Type/Font/Subtype/Type0/BaseFont/{base}/Encoding/Identity-H"
                                        f"/DescendantFonts[{cid} 0 R]/ToUnicode {to_unicode} 0 R>>")
            names.append(font.name)
        return xrefs, names

    @staticmethod
    def _subset(font: pymupdf.Font, table: dict[int, int], doc: pymupdf.Document) -> tuple[int, str]:
        """Copy the font file, reduced to the glyphs in use, with its descriptor. Glyph numbers stay."""
        tmp = pymupdf.open()
        page = tmp.new_page()
        tw = pymupdf.TextWriter(page.rect)
        tw.append((20, 60), "".join(map(chr, sorted(table))), font=font, fontsize=10)
        tw.write_text(page)
        tmp.subset_fonts()
        small = pymupdf.open(stream=tmp.tobytes(garbage=1), filetype="pdf")
        tmp.close()
        for x in range(1, small.xref_length()):
            if small.xref_get_key(x, "FontFile2")[0] == "xref":
                base = re.sub(r"[^A-Za-z0-9+-]", "", small.xref_get_key(x, "FontName")[1])
                small.xref_set_key(x, "FontName", "/" + base)
                new = _copy_object(small, x, doc, {})
                small.close()
                return new, base
        raise ExportError(["フォントを埋め込めませんでした。"])


def _open_font(path: Path, index: int) -> pymupdf.Font:
    if index == 0:
        return pymupdf.Font(fontfile=str(path))
    raw = pymupdf.mupdf.fz_new_font_from_file(None, str(path), index, 0)
    font = pymupdf.Font("japan")
    font.this = raw
    return font


def _copy_object(src: pymupdf.Document, xref: int, dst: pymupdf.Document, done: dict[int, int]) -> int:
    if xref in done:
        return done[xref]
    new = dst.get_new_xref()
    done[xref] = new
    text = src.xref_object(xref, compressed=True)
    text = re.sub(r"(\d+) 0 R", lambda m: f"{_copy_object(src, int(m[1]), dst, done)} 0 R", text)
    if src.xref_is_stream(xref):
        data = src.xref_stream(xref)
        text = re.sub(r"/(Filter|DecodeParms)\s*(\[[^\]]*\]|<<.*?>>|/\w+)", "", text)
        text = re.sub(r"/Length1? \d+", "", text)
        if "/FontFile2" not in text and src.xref_get_key(xref, "Length1")[0] == "int":
            text = text[:-2] + f"/Length1 {len(data)}>>"
        dst.update_object(new, text)
        dst.update_stream(new, data, new=1, compress=1)
    else:
        dst.update_object(new, text)
    return new


NO_LINE_START = set("、。，．・：；？！）」』】〕〉》］｝…‥ーァィゥェォッャュョヮヵヶぁぃぅぇぉっゃゅょゎ々〻゛゜%％°℃,.:;?!)]}”’〜～")
NO_LINE_END = set("（「『【〔〈《［｛([{“‘￥$")


def _tokens(text: str) -> list[str]:
    """Pieces that must stay on one line: Latin words and numbers whole, Japanese by character with kinsoku."""
    raw = re.findall("（(?:" + "|".join(map(re.escape, SIGN_NAMES.values())) + r")）|[!-~\u00a0-\u024f\u0370-\u03ff]+|\s|.", text)
    out: list[str] = []
    for t in raw:
        if out and (t[0] in NO_LINE_START or out[-1][-1] in NO_LINE_END) and not out[-1].isspace():
            out[-1] += t
        else:
            out.append(t)
    return out


def _wrap(text: str, fonts: Fonts, size: float, width: float) -> list[str]:
    lines: list[str] = []
    for para in text.split("\n"):
        cur, cur_w = "", 0.0
        for tok in _tokens(para):
            w = fonts.width(tok, size)
            if cur and cur_w + w > width + 0.01:
                lines.append(cur)
                cur, cur_w = "", 0.0
            if w > width:  # a single piece wider than the column has to be broken
                for ch in tok:
                    cw = fonts.width(ch, size)
                    if cur and cur_w + cw > width + 0.01:
                        lines.append(cur)
                        cur, cur_w = "", 0.0
                    cur, cur_w = cur + ch, cur_w + cw
            else:
                cur, cur_w = cur + tok, cur_w + w
        lines.append(cur)
    return lines


# Characters that cannot be told apart on paper get their name in the margin note (never in /Contents).
SIGN_NAMES = {
    "-": "半角ハイフン", "‐": "ハイフン", "‑": "ハイフン", "−": "マイナス", "–": "enダッシュ", "—": "emダッシュ",
    "―": "全角ダーシ", "ー": "長音", "－": "全角ハイフン", "・": "中黒", "、": "読点", "。": "句点", "，": "全角コンマ", "．": "全角ピリオド",
    ",": "半角コンマ", ".": "半角ピリオド", " ": "半角アキ", "\u3000": "全角アキ", "〜": "波ダッシュ", "～": "全角チルダ",
    "'": "アポストロフィ", "′": "プライム",
}


def sign_hint(text: str) -> str:
    """Name of the sign when a correction consists of one easily confused character, or starts or ends with a space."""
    if len(text) == 1 and text in SIGN_NAMES:
        return f"（{SIGN_NAMES[text]}）"
    parts = []
    if text[:1] in (" ", "\u3000"):
        parts.append(f"前に{SIGN_NAMES[text[0]]}")
    if len(text) > 1 and text[-1:] in (" ", "\u3000"):
        parts.append(f"後に{SIGN_NAMES[text[-1]]}")
    return f"（{'、'.join(parts)}）" if parts else ""


def note_text(op: AnnotOp, style: Style) -> str:
    """Wording of the margin note without the item number; empty when the kind has no note."""
    if op.op == "index" and not (style.index_note or op.callout):
        return ""
    if op.callout:
        return op.callout
    if op.op == "replace":
        return op.new_text + sign_hint(op.new_text)
    if op.op == "delete":
        return "トル"
    if op.op == "underline":
        return UNDERLINE
    if op.op == "insert":
        return "挿入：" + op.new_text + sign_hint(op.new_text)
    if op.op == "equation":
        return f"{SHEET_WORD} {op.id}"
    if op.op == "index":
        return "索引"
    # A query may ask or answer, so its wording stands alone; a reply always answers an existing comment.
    return ("" if op.op == "query" else "回答：") + (op.new_text or op.popup)


def main_contents(op: AnnotOp) -> str:
    """/Contents of the annotation that represents the item in the comments list."""
    if op.op in ("replace", "insert"):
        return op.new_text  # exactly the wording: layout programs import and apply this string
    if op.popup:
        return op.popup
    return {"delete": "トル", "underline": UNDERLINE, "equation": f"{SHEET_WORD} {op.id}", "index": "索引"}.get(op.op) or op.new_text or op.callout


# --------------------------------------------------------------------------- measuring the sheet

S = 2.0  # px per pt of the analysis rendering


@dataclass
class Sheet:
    """What is already on the sheet, in display space."""

    width: float
    height: float
    ink: np.ndarray  # print, handwriting and existing annotations
    taken: np.ndarray  # notes placed so far
    lines: np.ndarray  # leaders and marks drawn so far
    leaves: list[tuple[float, float, float, float]]  # (leaf x0, leaf x1, type area x0, x1)
    keep_off: np.ndarray | None = None  # ink with a clearance around it


def measure(page: pymupdf.Page, middle: tuple[float, float] | None = None) -> Sheet:
    """middle: left and right edge of the print when a single page stands in the middle of a wide sheet."""
    pix = page.get_pixmap(matrix=pymupdf.Matrix(S, S), alpha=False, annots=True, colorspace=pymupdf.csRGB)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)[:, : pix.width * 3].reshape(pix.height, pix.width, 3)
    ink = _ink(a)
    w, h = pix.width / S, pix.height / S
    wide = w > h * 1.05
    middle = middle if wide else None
    spread = wide and middle is None
    halves = [(0.0, w / 2), (w / 2, w)] if spread else [(0.0, w)]
    leaves = []
    joined = cv2.morphologyEx(ink.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((1, int(16 * S)), np.uint8))
    rows = joined[int(0.1 * pix.height): int(0.9 * pix.height)]
    for x0, x1 in halves:
        cov = rows[:, int(x0 * S): int(x1 * S)].mean(axis=0)
        leaves.append((x0, x1, *(middle or _type_area(cov, x0, x1))))
    zeros = np.zeros_like(ink)
    return Sheet(w, h, ink, zeros.copy(), zeros.copy(), leaves)


def _ink(rgb: np.ndarray) -> np.ndarray:
    """Everything darker or more colourful than the paper around it."""
    v = rgb.min(axis=2)
    small = cv2.resize(v, None, fx=1 / 8, fy=1 / 8, interpolation=cv2.INTER_AREA)
    paper = cv2.medianBlur(cv2.dilate(small, np.ones((5, 5), np.uint8)), 5)
    paper = cv2.resize(paper, (v.shape[1], v.shape[0]), interpolation=cv2.INTER_LINEAR)
    dark = (paper.astype(np.int16) - v.astype(np.int16)) > 26
    n, labels, stats, _ = cv2.connectedComponentsWithStats(dark.astype(np.uint8), connectivity=8)
    keep = stats[:, cv2.CC_STAT_AREA] >= 4  # single specks of scanner dirt
    keep[0] = False
    return keep[labels]


def _type_area(cov: np.ndarray, x0: float, x1: float) -> tuple[float, float]:
    """Horizontal extent of the printed text in a leaf, from the share of rows with print per column."""
    w = x1 - x0
    top = float(np.percentile(cov, 85)) if cov.size else 0.0
    if top < 0.12:  # blank or nearly blank leaf
        return x0 + 0.17 * w, x1 - 0.17 * w
    on = cov > 0.4 * top
    on = cv2.morphologyEx(on.astype(np.uint8)[None, :], cv2.MORPH_CLOSE, np.ones((1, int(30 * S)), np.uint8))[0].astype(bool)
    edges = np.flatnonzero(np.diff(np.concatenate(([0], on.astype(np.int8), [0]))))
    runs = sorted(zip(edges[0::2], edges[1::2]), key=lambda r: r[0] - r[1])
    a, b = runs[0]
    if (b - a) / S < 0.3 * w:
        return x0 + 0.17 * w, x1 - 0.17 * w
    return x0 + a / S, x0 + b / S


# --------------------------------------------------------------------------- layout of the margin notes


@dataclass
class Variant:
    w: float
    h: float
    label: str
    text: str
    lines: list[str]  # the same text, broken to the width of the note
    stacked: bool  # label above the text instead of beside it
    label_w: float
    short: bool
    anchor: float  # height of the first line below the top of the note, where the leader ends


@dataclass
class Note:
    op: AnnotOp
    colour: tuple[float, float, float]
    label: str
    text: str
    quads: list[Quad]  # target in display space
    ends: list[tuple[float, float]] | None = None  # lower and upper end of the slash through a single character
    brief: bool = False  # only the number and 別紙; the wording is given on the separate sheet
    leaf: int = 0
    chosen: Variant | None = None
    x: float = 0.0
    y: float = 0.0
    channel: float = 0.0
    where: str = ""
    leader: list[tuple[float, float]] = field(default_factory=list)
    crossed: float = 0.0

    @property
    def anchor_y(self) -> float:
        b = pdfgeo.quads_bbox(self.quads)
        return (b[1] + b[3]) / 2


PAD = 2.2
LEAD = 1.28


def _variants(note: Note, fonts: Fonts, style: Style, width: float) -> list[Variant]:
    """Different shapes of the same note that fit into a column of the given width."""
    ts, ls = style.text_size, style.label_size
    text, label, short = note.text, note.label, note.brief
    if short:
        text = f"{SHEET_WORD}" if label in (note.op.id, "") else f"{SHEET_WORD} {note.op.id}"
    if note.op.op == "equation" and note.op.id in text:
        label = ""  # the text already names the item
    lw = fonts.width(label, ls)
    width = min(width, style.max_note_width)
    out: list[Variant] = []
    natural = max(fonts.width(t, ts) for t in text.split("\n"))
    seen = set()
    for stacked in ((False, True) if label else (False,)):
        side = 0.0 if stacked or not label else lw + 2 * PAD
        room = width - side - 2 * PAD
        for frac in (1.0, 0.8, 0.62, 0.48):
            tw = min(natural, room * frac)
            if tw < min(natural, 3.2 * ts):
                continue
            lines = _wrap(text, fonts, ts, tw)
            tw = max(fonts.width(t, ts) for t in lines)
            w = side + 2 * PAD + tw
            h = len(lines) * ts * LEAD + 2 * PAD - ts * (LEAD - 1.12)
            if stacked:
                w = max(w, lw + 2 * PAD)
                h += ls * LEAD
            key = (round(w), round(h))
            if w <= width + 0.01 and key not in seen:
                seen.add(key)
                out.append(Variant(w, h, label, text, lines, stacked, lw, short, PAD + 0.56 * (ls if stacked else ts)))
    return out


STEP = 2.0
SKIP_COST = 260.0


def _blocked(sheet: Sheet, clearance: float = 2.0) -> np.ndarray:
    """Summed-area table of everything a note must stay away from."""
    if sheet.keep_off is None:
        k = 2 * int(round(clearance * S)) + 1
        sheet.keep_off = cv2.dilate(sheet.ink.astype(np.uint8), np.ones((k, k), np.uint8))
    return cv2.integral(sheet.keep_off | sheet.taken.astype(np.uint8) | sheet.lines.astype(np.uint8))


def _free(table: np.ndarray, xs: np.ndarray, ys: np.ndarray, w: float, h: float) -> np.ndarray:
    """Boolean [len(ys), len(xs)]: rectangle with its top-left corner there is empty and on the sheet."""
    H, W = table.shape[0] - 1, table.shape[1] - 1
    x0, y0 = np.floor(xs * S).astype(int), np.floor(ys * S).astype(int)
    x1, y1 = np.ceil((xs + w) * S).astype(int), np.ceil((ys + h) * S).astype(int)
    okx, oky = (x0 >= 0) & (x1 <= W), (y0 >= 0) & (y1 <= H)
    x0, x1, y0, y1 = np.clip(x0, 0, W), np.clip(x1, 0, W), np.clip(y0, 0, H), np.clip(y1, 0, H)
    total = table[np.ix_(y1, x1)] - table[np.ix_(y0, x1)] - table[np.ix_(y1, x0)] + table[np.ix_(y0, x0)]
    return (total == 0) & okx[None, :] & oky[:, None]


def _column(notes: list[Note], sheet: Sheet, xa: float, xb: float, inner: str, style: Style, fonts: Fonts, where: str) -> list[Note]:
    """Stack notes in one margin so that they follow the order of their targets.

    Exact minimum of the total displacement by dynamic programming over the vertical position. Notes
    that would have to move too far are left out and returned to the caller.
    """
    if not notes or xb - xa < 24:
        return notes
    table = _blocked(sheet)
    m, gap = style.page_margin, 3.0
    ys = np.arange(m, sheet.height - m, STEP)
    n = len(ys)
    best = np.zeros(n + 1)  # best[e]: cheapest cost of the notes so far, all of them ending above ys[e]
    trace: list[Any] = []
    for note in notes:
        variants = _variants(note, fonts, style, xb - xa)
        here = np.full(n + 1, np.inf)  # cost when this note is the last one and ends exactly at e
        pick = np.zeros((n + 1, 2), int)  # its start row and variant
        pick_x = np.zeros(n + 1)
        for vi, v in enumerate(variants):
            xs = np.arange(xa, xb - v.w + 0.01, STEP)
            down = int(np.ceil((v.h + gap) / STEP))
            rows = n - down + 1  # start rows that leave the bottom margin free
            if not len(xs) or rows <= 0:
                continue
            if inner == "right":  # text block to the right: start at the inner edge and move outwards
                xs = (xb - v.w) - (xs - xa)
            ok = _free(table, xs, ys[:rows], v.w, v.h)
            first = np.argmax(ok, axis=1)
            has = ok[np.arange(rows), first]
            cost = np.abs(ys[:rows] + v.anchor - note.anchor_y) + 0.25 * first * STEP + 0.35 * v.h + (2.0 if v.stacked else 0.0)
            cost = np.where(has, cost + best[:rows], np.inf)
            at = np.arange(rows) + down
            better = cost < here[at]
            e = at[better]
            here[e], pick_x[e] = cost[better], xs[first[better]]
            pick[e, 0], pick[e, 1] = np.flatnonzero(better), vi
        placed = here <= best + SKIP_COST
        raw = np.where(placed, here, best + SKIP_COST)
        low = np.minimum.accumulate(raw)
        fresh = np.concatenate(([True], raw[1:] < low[:-1]))
        source = np.maximum.accumulate(np.where(fresh, np.arange(n + 1), 0))
        trace.append((source, placed, pick, pick_x, variants))
        best = low
    left: list[Note] = []
    e = n
    for note, (source, placed, pick, pick_x, variants) in zip(reversed(notes), reversed(trace)):
        e = source[e]
        if placed[e]:
            k, vi = pick[e]
            note.chosen, note.x, note.y, note.where = variants[vi], float(pick_x[e]), float(ys[k]), where
            note.channel = xb if inner == "right" else xa
            _occupy(sheet, note)
            e = k
        else:
            left.append(note)
    return left[::-1]


def _occupy(sheet: Sheet, note: Note) -> None:
    v = note.chosen
    x0, y0 = int((note.x - 1.5) * S), int((note.y - 1.5) * S)
    x1, y1 = int((note.x + v.w + 1.5) * S) + 1, int((note.y + v.h + 1.5) * S) + 1
    sheet.taken[max(y0, 0): y1, max(x0, 0): x1] = True


def _anywhere(note: Note, sheet: Sheet, style: Style, fonts: Fonts) -> bool:
    """Nearest empty place on the whole sheet, outside the type area if at all possible."""
    table = _blocked(sheet)
    m = style.page_margin
    xs, ys = np.arange(m, sheet.width - m, STEP), np.arange(m, sheet.height - m, STEP)
    b = pdfgeo.quads_bbox(note.quads)
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    best = (np.inf, None, 0.0, 0.0)
    for v in _variants(note, fonts, style, style.max_note_width):
        ok = _free(table, xs, ys, v.w, v.h) & (xs + v.w <= sheet.width - m)[None, :] & (ys + v.h <= sheet.height - m)[:, None]
        if not ok.any():
            continue
        dist = np.hypot(np.abs(xs + v.w / 2 - cx)[None, :], 1.3 * np.abs(ys + v.h / 2 - cy)[:, None])
        for _, _, t0, t1 in sheet.leaves:
            inside = ((xs + v.w > t0) & (xs < t1))[None, :] & ((ys + v.h > 0.12 * sheet.height) & (ys < 0.88 * sheet.height))[:, None]
            dist = dist + np.where(inside, 400.0, 0.0)
        dist = np.where(ok, dist + 0.2 * v.h, np.inf)
        k = int(np.argmin(dist))
        i, j = divmod(k, len(xs))
        if dist[i, j] < best[0]:
            best = (float(dist[i, j]), v, float(xs[j]), float(ys[i]))
    if best[1] is None:
        return False
    _, note.chosen, note.x, note.y = best
    note.where, note.channel = "free", note.x if cx < note.x else note.x + note.chosen.w
    _occupy(sheet, note)
    return True


def _reading_order(notes: list[Note]) -> list[Note]:
    """Top to bottom; targets on the same printed line from left to right."""
    rest = sorted(notes, key=lambda n: (n.leaf, n.anchor_y))
    out: list[Note] = []
    while rest:
        first = rest[0]
        b = pdfgeo.quad_bbox(first.quads[0])
        row = [n for n in rest if n.leaf == first.leaf and abs(n.anchor_y - first.anchor_y) < 0.45 * min(b[3] - b[1], 20)]
        out += sorted(row, key=lambda n: pdfgeo.quads_bbox(n.quads)[0])
        rest = [n for n in rest if n not in row]
    return out


def layout(notes: list[Note], sheet: Sheet, style: Style, fonts: Fonts) -> list[Note]:
    """Place all notes of a sheet and route their leaders. Returns the notes without any place.

    When the margins are full, the wordings that found no room are replaced by 別紙, the longest first: a
    short note next to its line is easier to follow than a full one at the end of a leader across the page.
    """
    for note in notes:
        b = pdfgeo.quads_bbox(note.quads)
        cx = (b[0] + b[2]) / 2
        note.leaf = min(range(len(sheet.leaves)), key=lambda i: 0 if sheet.leaves[i][0] <= cx < sheet.leaves[i][1] else 1)
    order = _reading_order(notes)
    taken = sheet.taken.copy()
    while True:
        sheet.taken = taken.copy()
        for note in order:
            note.chosen = None
        pending = _margins(order, sheet, style, fonts)
        if not pending:
            break
        can = lambda n: not n.brief and n.op.op != "equation" and len(n.text) > 8  # noqa: E731
        homeless = sorted(filter(can, pending), key=lambda n: -len(n.text))
        if homeless:
            for note in homeless[: (len(homeless) + 1) // 2]:
                note.brief = True
            continue
        leaves = {n.leaf for n in pending}
        others = [n for n in order if n.leaf in leaves and can(n)]
        if not others:
            break
        max(others, key=lambda n: (n.chosen.h, len(n.text))).brief = True
    lost = [n for n in pending if not _anywhere(n, sheet, style, fonts)]
    for note in order:
        if note.chosen:
            _route(note, sheet)
    return lost


def _margins(order: list[Note], sheet: Sheet, style: Style, fonts: Fonts) -> list[Note]:
    """Outer margins first, then the space between the leaves (or the opposite margin of a single page)."""
    m, channel = style.page_margin, 14.0  # the channel is where leaders fan out between text and notes
    spread = len(sheet.leaves) == 2
    pending: list[Note] = []
    for li, (_, _, t0, t1) in enumerate(sheet.leaves):
        mine = [n for n in order if n.leaf == li]
        left, right = (m, t0 - channel, "right"), (t1 + channel, sheet.width - m, "left")
        if not spread and min(t0, sheet.width - t1) > 120:  # room on both sides: every note on the side of its target
            near = [n for n in mine if sum(pdfgeo.quads_bbox(n.quads)[0::2]) < t0 + t1]
            rest = _column(near, sheet, *left, style, fonts, "outer")
            other = _column([n for n in mine if n not in near], sheet, *right, style, fonts, "outer")
            pending += _column(rest, sheet, *right, style, fonts, "outer") + _column(other, sheet, *left, style, fonts, "outer")
            continue
        if spread:
            first, second = (left, None) if li == 0 else (right, None)
        else:
            first, second = (right, left) if sheet.width - t1 >= t0 else (left, right)
        rest = _column(mine, sheet, *first, style, fonts, "outer")
        pending += _column(rest, sheet, *second, style, fonts, "outer") if second else rest
    if spread and pending:
        ga, gb = sheet.leaves[0][3], sheet.leaves[1][2]
        a = _column([n for n in pending if n.leaf == 0], sheet, ga + channel, gb - 6, "left", style, fonts, "gutter")
        b = _column([n for n in pending if n.leaf == 1], sheet, ga + 6, gb - channel, "right", style, fonts, "gutter")
        pending = a + b
    return pending


def _sample(mask: np.ndarray, p: np.ndarray, q: np.ndarray) -> np.ndarray:
    """For many segments p[i] -> q[i]: length in pt that each runs over set pixels."""
    p, q = np.atleast_2d(p).astype(float), np.atleast_2d(q).astype(float)
    d = np.hypot(q[:, 0] - p[:, 0], q[:, 1] - p[:, 1])
    t = np.linspace(0.0, 1.0, max(int(d.max() * S), 1) + 1)
    x = np.clip(((p[:, :1] + (q[:, :1] - p[:, :1]) * t) * S).astype(int), 0, mask.shape[1] - 1)
    y = np.clip(((p[:, 1:] + (q[:, 1:] - p[:, 1:]) * t) * S).astype(int), 0, mask.shape[0] - 1)
    return mask[y, x].mean(axis=1) * d


def _route(note: Note, sheet: Sheet) -> None:
    """Leader from the target through the space between the lines to the note."""
    v = note.chosen
    b_all = pdfgeo.quads_bbox(note.quads)
    centre = note.x + v.w / 2
    direction = 1 if centre >= (b_all[0] + b_all[2]) / 2 else -1
    q = max(note.quads, key=lambda k: direction * (k[2] if direction > 0 else k[0]))
    xs = q[2] if direction > 0 else q[0]
    top = q[3] if direction > 0 else q[1]
    bottom = q[7] if direction > 0 else q[5]
    height = bottom - top
    box_x = note.x if direction > 0 else note.x + v.w
    ya = note.y + v.anchor
    leaf = sheet.leaves[note.leaf]
    edge = leaf[3] + 3 if direction > 0 else leaf[2] - 3
    if direction * (edge - xs) < 2 or direction * (box_x - edge) < 2:  # target or note not on the usual side of the edge
        edge = xs + direction * 2
    if direction * (box_x - xs) < 4:  # note above or below the target
        edge = xs
    knee = note.channel if note.where != "free" else box_x
    if direction * (knee - edge) < 0 or direction * (box_x - knee) < 0:
        knee = box_x
    slope0 = (q[3] - q[1]) / (q[2] - q[0]) if q[2] - q[0] > 4 else 0.0
    slope0 = float(np.clip(slope0, -0.05, 0.05))
    is_frame = note.op.op == "equation" or not note.op.quads
    starts = []
    if is_frame:
        starts += [(top + f * height, 0.0) for f in np.linspace(0.05, 0.95, 19)]
    else:
        beyond = strokes.SLASH if note.ends else 0.0
        starts += [(top - d, abs(d - beyond)) for d in np.arange(0.2, 5.01, 0.4)]
        starts += [(bottom + d, abs(d - beyond)) for d in np.arange(0.2, 5.01, 0.4)]
    ink = cv2.dilate(sheet.ink.astype(np.uint8), np.ones((2, 2), np.uint8))
    used = cv2.dilate((sheet.lines | sheet.taken).astype(np.uint8), np.ones((5, 5), np.uint8))
    y0, off = (np.repeat(v, 9) for v in np.array(starts, float).T)
    turn = np.tile(np.linspace(-0.014, 0.014, 9), len(starts))  # scans are never perfectly straight
    one = np.ones_like(y0)
    x0 = np.where(y0 < top, note.ends[1][0], note.ends[0][0]) if note.ends else xs * one  # the slash itself leads out of the line
    p0 = np.stack([x0, y0], axis=1)
    p1 = np.stack([edge * one, y0 + (slope0 + turn) * (edge - x0)], axis=1)
    p2, p3 = np.stack([knee * one, ya * one], axis=1), np.stack([box_x * one, ya * one], axis=1)
    run = _sample(ink, p0, p1)
    tail = _sample(ink, p1, p2) + _sample(ink, p2[:1], p3[:1])
    crossing = _sample(used, p0, p1) + _sample(sheet.lines, p1, p2)
    k = int(np.argmin(6 * run + 3 * tail + 4 * crossing + 0.5 * off + 0.05 * np.abs(p1[:, 1] - ya) + 60 * np.abs(turn)))
    hook = []
    if note.ends:
        hook = [note.ends[1] if y0[k] < top else note.ends[0]]
    elif not is_frame:
        hook = [(xs, bottom if note.op.op == "insert" and y0[k] > bottom else (top + bottom) / 2)]
    path = hook + [tuple(map(float, p[k])) for p in (p0, p1, p2, p3)]
    pts = [path[0]]
    for p in path[1:]:
        if np.hypot(p[0] - pts[-1][0], p[1] - pts[-1][1]) > 0.3:
            pts.append(p)
    note.leader, note.crossed = pts, float(run[k] + tail[k])
    img = sheet.lines.astype(np.uint8)
    for a, c in zip(pts, pts[1:]):
        cv2.line(img, (int(a[0] * S), int(a[1] * S)), (int(c[0] * S), int(c[1] * S)), 1, 1)
    sheet.lines = img.astype(bool)


# --------------------------------------------------------------------------- drawing


class Pen:
    """Collects PDF drawing operators in user space while tracking the area they cover."""

    def __init__(self, to_user: Callable[[float, float], tuple[float, float]]):
        self.to_user = to_user
        self.ops: list[str] = []
        self.pts: list[tuple[float, float]] = []

    def at(self, x: float, y: float, reach: float = 0.0) -> str:
        ux, uy = self.to_user(x, y)
        self.pts += [(ux - reach, uy - reach), (ux + reach, uy + reach)]
        return f"{ux:.3f} {uy:.3f}"

    def stroke(self, colour: Sequence[float], width: float, cap: int = 0) -> None:
        self.width = width
        self.ops.append("{:.3f} {:.3f} {:.3f} RG {:.3f} w {} J 1 j".format(*colour, width, cap))

    def fill(self, colour: Sequence[float]) -> None:
        self.ops.append("{:.3f} {:.3f} {:.3f} rg".format(*colour))

    def line(self, points: Iterable[tuple[float, float]], close: bool = False, paint: str = "S") -> None:
        r = getattr(self, "width", 0) / 2 + 0.3
        for i, (x, y) in enumerate(points):
            self.ops.append(self.at(x, y, r) + (" m" if i == 0 else " l"))
        self.ops.append(("h " if close else "") + paint)

    def text(self, x: float, y: float, size: float, text: str, fonts: Fonts) -> None:
        """Baseline starts at (x, y); upright for the reader whatever the page rotation."""
        ox, oy = self.to_user(x, y)
        ex, ey = self.to_user(x + 1, y)
        ux, uy = self.to_user(x, y - 1)
        self.at(x, y - size, 0)
        self.at(x + fonts.width(text, size), y + 0.25 * size, 0)
        self.ops.append(f"BT {ex - ox:.4f} {ey - oy:.4f} {ux - ox:.4f} {uy - oy:.4f} {ox:.3f} {oy:.3f} Tm")
        for i, hexa in fonts.runs(text):
            self.ops.append(f"/F{i} {size:.2f} Tf <{hexa}> Tj")
        self.ops.append("ET")

    def rect(self) -> list[float]:
        xs, ys = [p[0] for p in self.pts], [p[1] for p in self.pts]
        return [round(min(xs), 3), round(min(ys), 3), round(max(xs), 3), round(max(ys), 3)]


def _pdf_text(s: str) -> str:
    return "<" + (b"\xfe\xff" + s.encode("utf-16-be")).hex().upper() + ">"


def _pdf_date(t: datetime) -> str:
    if t.tzinfo is None:
        t = t.astimezone()
    off = t.strftime("%z")
    return f"(D:{t.strftime('%Y%m%d%H%M%S')}{off[:3]}'{off[3:5]}')"


def _nums(v: Iterable[float]) -> str:
    return "[" + " ".join(f"{x:.3f}".rstrip("0").rstrip(".") for x in v) + "]"


class Writer:
    """Adds annotation objects to an open document."""

    def __init__(self, doc: pymupdf.Document, style: Style, fonts: Fonts, now: datetime):
        self.doc, self.style, self.fonts, self.now = doc, style, fonts, now
        self.forms: list[tuple[int, Pen]] = []  # appearance streams, finished once the fonts are known
        self.count = 0
        self.new: dict[int, list[int]] = {}  # sheet -> xrefs in order

    def annot(self, sheet: int, subtype: str, nm: str, pen: Pen, rect: Sequence[float], body: str,
              contents: str | None = None, flags: int = 4, popup: bool = False) -> int:
        doc, page = self.doc, self.doc[sheet - 1]
        xref, form = doc.get_new_xref(), doc.get_new_xref()
        doc.update_object(form, "<<>>")
        date = _pdf_date(self.now)
        parts = [f"/Type/Annot/Subtype/{subtype}/Rect{_nums(rect)}/P {page.xref} 0 R/F {flags}",
                 f"/NM{_pdf_text(nm)}/CreationDate{date}/M{date}/AP<</N {form} 0 R>>", body]
        if contents is not None:
            parts.append(f"/Contents{_pdf_text(contents)}")
        if self.style.author.strip():
            parts.append(f"/T{_pdf_text(self.style.author.strip())}")
        px = 0
        if popup:
            px = doc.get_new_xref()
            parts.append(f"/Popup {px} 0 R")
            g = pdfgeo.sheet_geom(page)
            x1, y1 = g.crop[2], min(max(rect[3], g.crop[1] + 100), g.crop[3])
            doc.update_object(px, f"<</Type/Annot/Subtype/Popup/Open false/F 28/Parent {xref} 0 R"
                                  f"/Rect{_nums([x1 - 184, y1 - 92, x1, y1])}>>")
        doc.update_object(xref, "<<" + "".join(parts) + ">>")
        self.forms.append((form, pen))
        self.new.setdefault(sheet, []).append(xref)
        if px:
            self.new[sheet].append(px)
        self.count += 1
        return xref

    def finish(self) -> list[str]:
        """Embed fonts, write the appearance streams and hook the annotations into their pages."""
        xrefs, names = self.fonts.embed(self.doc)
        for form, pen in self.forms:
            stream = "q\n" + "\n".join(pen.ops) + "\nQ\n"
            used = sorted({int(n) for n in re.findall(r"/F(\d+) ", stream)})
            res = "/Font<<" + "".join(f"/F{i} {xrefs[i]} 0 R" for i in used) + ">>" if used else ""
            self.doc.update_object(form, f"<</Type/XObject/Subtype/Form/FormType 1/BBox{_nums(pen.rect())}/Resources<</ProcSet[/PDF/Text]{res}>>>>")
            self.doc.update_stream(form, stream.encode("ascii"), new=1, compress=1)
        shared: dict[int, int] = {}
        for page in self.doc:
            kind, value = self.doc.xref_get_key(page.xref, "Annots")
            if kind == "xref":
                x = int(value.split()[0])
                shared[x] = shared.get(x, 0) + 1
        for sheet, items in self.new.items():
            page_xref = self.doc[sheet - 1].xref
            refs = " ".join(f"{x} 0 R" for x in items)
            kind, value = self.doc.xref_get_key(page_xref, "Annots")
            if kind == "xref" and shared[int(value.split()[0])] == 1:
                x = int(value.split()[0])
                old = self.doc.xref_object(x, compressed=True).strip()
                self.doc.update_object(x, old[:-1] + " " + refs + "]")
            else:
                if kind == "xref":
                    value = self.doc.xref_object(int(value.split()[0]), compressed=True).strip()
                    kind = "array"
                old = value.strip()[1:-1] if kind == "array" else ""
                self.doc.xref_set_key(page_xref, "Annots", f"[{old} {refs}]")
        return names


def _display_quad(g: SheetGeom, q: Sequence[float]) -> Quad:
    return pdfgeo.map_quad(lambda x, y: pdfgeo.canon_to_display(g, x, y), q)


def _mix(a: Sequence[float], b: Sequence[float], t: float) -> tuple[float, float]:
    return a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t


def _corners(q: Sequence[float]) -> list[tuple[float, float]]:
    return [(q[0], q[1]), (q[2], q[3]), (q[4], q[5]), (q[6], q[7])]  # UL UR LL LR


def _draw_strike(pen: Pen, quads: Sequence[Quad], colour, width: float) -> None:
    """Line through the characters with a short bar at both ends, which shows exactly how far it goes."""
    pen.stroke(colour, width)
    if ends := strokes.slash(quads):
        pen.line(ends)
        return
    for i, q in enumerate(quads):
        ul, ur, ll, lr = _corners(q)
        pen.line([_mix(ul, ll, 0.5), _mix(ur, lr, 0.5)])
        if i == 0:
            pen.line([_mix(ul, ll, 0.18), _mix(ul, ll, 0.82)])
        if i == len(quads) - 1:
            pen.line([_mix(ur, lr, 0.18), _mix(ur, lr, 0.82)])


def _draw_box(pen: Pen, quads: Sequence[Quad], colour, width: float, grow_x: float = 0.0, grow_y: float = 0.9, only: int | None = None) -> None:
    """Frame per line fragment, open where the term continues on another line."""
    pen.stroke(colour, width)
    for i, q in enumerate(quads):
        if only not in (None, i):
            continue
        ul, ur, ll, lr = _corners(q)
        right, down = _axes(q)
        first, last = i == 0, i == len(quads) - 1
        ul, ll = ul - right * grow_x * first - down * grow_y, ll - right * grow_x * first + down * grow_y
        ur, lr = ur + right * grow_x * last - down * grow_y, lr + right * grow_x * last + down * grow_y
        ul, ur, ll, lr = (tuple(map(float, p)) for p in (ul, ur, ll, lr))
        if first and last:
            pen.line([ul, ur, lr, ll], close=True)
        elif first:
            pen.line([ur, ul, ll, lr])
        elif last:
            pen.line([ul, ur, lr, ll])
        else:
            pen.line([ul, ur])
            pen.line([ll, lr])


def _axes(q: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    """Unit vectors of a quad: along the text and towards the foot of the characters."""
    ul, ur, ll, _ = (np.array(p) for p in _corners(q))
    along, down = ur - ul, ll - ul
    return along / max(np.hypot(*along), 1e-6), down / max(np.hypot(*down), 1e-6)


def _draw_underline(pen: Pen, quads: Sequence[Quad], colour, width: float) -> None:
    pen.stroke(colour, width)
    for q in quads:
        _, _, ll, lr = _corners(q)
        down = _axes(q)[1]
        pen.line([tuple(ll + down), tuple(lr + down)])


def _draw_wave(pen: Pen, quads: Sequence[Quad], colour, width: float) -> None:
    pen.stroke(colour, width)
    for q in quads:
        _, _, ll, lr = _corners(q)
        down = _axes(q)[1]
        n = max(int(np.hypot(lr[0] - ll[0], lr[1] - ll[1]) / 2.0), 2)
        pen.line([tuple(_mix(ll, lr, k / n) + down * (1.6 if k % 2 else 0.2)) for k in range(n + 1)])


def _draw_caret(pen: Pen, top: Sequence[float], bottom: Sequence[float], colour, width: float, full: bool) -> None:
    """Insertion mark between two characters, given by the upper and lower end of the gap.

    full: thin line up between the characters plus the filled wedge below the line.
    """
    top, bottom = np.array(top, float), np.array(bottom, float)
    h = float(np.hypot(*(bottom - top)))
    down = (bottom - top) / h
    side = np.array([down[1], -down[0]])
    pen.stroke(colour, width)
    if full:
        pen.line([tuple(top + down * 0.04 * h), tuple(bottom)])
    w, d = (0.26 * h, 0.30 * h) if full else (0.16 * h, 0.20 * h)
    pen.fill(colour)
    foot = bottom + down * d
    pen.line([tuple(bottom - down * 0.3), tuple(foot + side * w), tuple(foot - side * w)], close=True, paint="B" if full else "S")


def _draw_note(pen: Pen, note: Note, style: Style, fonts: Fonts) -> None:
    v, x, y = note.chosen, note.x, note.y
    ts, ls = style.text_size, style.label_size
    pen.stroke(note.colour, style.line_width)
    pen.line([(x, y), (x + v.w, y), (x + v.w, y + v.h), (x, y + v.h)], close=True)
    pen.fill(note.colour)
    tx, ty = x + PAD, y + PAD
    if v.label and not v.stacked:
        lx = x + v.label_w + 2 * PAD
        pen.line([(lx, y), (lx, y + v.h)])
        pen.text(tx, ty + 0.5 * ts * 1.12 + 0.36 * ls, ls, v.label, fonts)
        tx = lx + PAD
    elif v.label:
        pen.text(tx, ty + 0.88 * ls, ls, v.label, fonts)
        ty += ls * LEAD
        pen.stroke(note.colour, 0.3)
        pen.line([(x, ty - 0.6), (x + v.w, ty - 0.6)])
        pen.stroke(note.colour, style.line_width)
    for i, line in enumerate(v.lines):
        if line:
            pen.text(tx, ty + 0.92 * ts + i * ts * LEAD, ts, line, fonts)
    if note.leader:
        pen.line(note.leader)


# --------------------------------------------------------------------------- one item


def _write_item(w: Writer, op: AnnotOp, note: Note | None, g: SheetGeom, existing: dict[str, int]) -> None:
    """Draw and store one correction. existing maps /NM to the object number of annotations in the source."""
    style, colour = w.style, w.style.colour(op.op)
    canon = lambda x, y: pdfgeo.canon_to_user(g, x, y)  # noqa: E731
    disp = lambda x, y: pdfgeo.canon_to_user(g, *pdfgeo.display_to_canon(g, x, y))  # noqa: E731
    rgb = "/C" + _nums(colour)
    nm = lambda part: f"{NM_PREFIX}{op.id}-{part}"  # noqa: E731
    contents = main_contents(op)
    sheet = op.sheet

    def quadpoints(quads) -> str:
        return "/QuadPoints" + _nums(pdfgeo.user_quadpoints(g, quads))

    def caret_annot(top: Sequence[float], bottom: Sequence[float], full: bool, body: str) -> int:
        pen = Pen(canon)
        _draw_caret(pen, top, bottom, colour, 0.8 if full else 0.6, full)
        r = pen.rect()
        return w.annot(sheet, "Caret", nm("caret"), pen, r, rgb + "/Sy/None/Subj(Inserted Text)" + body, contents, popup=True)

    parent = 0
    if op.op == "replace":
        # Acrobat's order: strike-out first, then the caret it belongs to.
        q = op.quads[-1]
        caret = w.doc.get_new_xref()
        pen = Pen(canon)
        _draw_strike(pen, op.quads, colour, style.mark_width)
        w.annot(sheet, "StrikeOut", nm("strike"), pen, pen.rect(),
                rgb + quadpoints(op.quads) + f"/IT/StrikeOutTextEdit/Subj(Cross-Out)/IRT {caret} 0 R/RT/Group", None)
        real = caret_annot(q[2:4], q[6:8], False, "/IT/Replace")
        _alias(w, caret, real, sheet)
        parent = caret
    elif op.op == "insert":
        x, top, bottom = op.caret
        parent = caret_annot((x, top), (x, bottom), True, "")
    elif op.op == "delete":
        pen = Pen(canon)
        _draw_strike(pen, op.quads, colour, style.mark_width)
        parent = w.annot(sheet, "StrikeOut", nm("strike"), pen, pen.rect(), rgb + quadpoints(op.quads) + "/Subj(Cross-Out)", contents, popup=True)
    elif op.op == "underline":
        pen = Pen(canon)
        _draw_underline(pen, op.quads, colour, style.mark_width)
        parent = w.annot(sheet, "Underline", nm("underline"), pen, pen.rect(), rgb + quadpoints(op.quads) + "/Subj(Underline)", contents, popup=True)
    elif op.op == "index":
        pen = Pen(canon)
        if style.index_mark == "underline":
            _draw_underline(pen, op.quads, colour, style.mark_width)
            parent = w.annot(sheet, "Underline", nm("index"), pen, pen.rect(), rgb + quadpoints(op.quads) + "/Subj(Underline)", contents, popup=True)
        else:
            for i in range(len(op.quads)):
                pen = Pen(canon)
                _draw_box(pen, op.quads, colour, 0.7, only=i)
                body = rgb + "/BS<</W 0.7>>/Subj(Rectangle)"
                if i == 0:
                    parent = w.annot(sheet, "Square", nm("index"), pen, pen.rect(), body, contents, popup=True)
                else:
                    w.annot(sheet, "Square", nm(f"index-{i + 1}"), pen, pen.rect(), body + f"/IRT {parent} 0 R/RT/Group", contents)
    elif op.op == "equation" or (op.op in ("query", "reply") and not op.quads and op.rect):
        pen = Pen(canon)
        q = pdfgeo.rect_to_quad(op.rect or pdfgeo.quads_bbox(op.quads))
        _draw_box(pen, [q], colour, 1.0, 1.0, 1.0)
        parent = w.annot(sheet, "Square", nm("frame"), pen, pen.rect(), rgb + "/BS<</W 1>>/Subj(Rectangle)", contents, popup=True)
    elif op.quads:
        pen = Pen(canon)
        _draw_wave(pen, op.quads, colour, 0.8)
        parent = w.annot(sheet, "Squiggly", nm("wave"), pen, pen.rect(), rgb + quadpoints(op.quads) + "/Subj(Squiggly)", contents, popup=True)
    if op.reply_to:
        # Listed under the answered comment. Like Acrobat's own replies it has no icon on the page (/F 30);
        # the margin note carries the text on paper.
        target = existing[op.reply_to]
        pen = Pen(canon)
        x0, _, _, y1 = (float(v) for v in w.doc.xref_get_key(target, "Rect")[1].strip("[]").split())
        x, y = pdfgeo.user_to_canon(g, x0, y1)
        pen.stroke(colour, 1.0)
        pen.line([(x + 1, y + 1), (x + 17, y + 1), (x + 17, y + 13), (x + 1, y + 13)], close=True)
        w.annot(sheet, "Text", nm("reply"), pen, pen.rect(), rgb + f"/Name/Comment/Subj(Sticky Note)/IRT {target} 0 R/RT/R", contents, flags=30, popup=True)
    if note is None or note.chosen is None:
        return
    pen = Pen(disp)
    _draw_note(pen, note, style, w.fonts)
    rect = pen.rect()
    v = note.chosen
    corners = [disp(note.x, note.y), disp(note.x + v.w, note.y + v.h)]
    bx0, bx1 = sorted(c[0] for c in corners)
    by0, by1 = sorted(c[1] for c in corners)
    body = "/IT/FreeTextCallout" if note.leader else "/IT/FreeText"
    if note.leader:
        pts = note.leader
        ends = [pts[0], pts[-2] if len(pts) > 2 else pts[0], pts[-1]]
        body += "/CL" + _nums(c for p in ends for c in disp(*p)) + "/LE/None"
    body += "/RD" + _nums([bx0 - rect[0], by0 - rect[1], rect[2] - bx1, rect[3] - by1])
    body += "/DA({:.3f} {:.3f} {:.3f} rg /Helv {:.1f} Tf)".format(*colour, style.text_size)
    body += f"/BS<</W {style.line_width}>>/Q 0/Subj(Callout)"
    if g.rotation:
        body += f"/Rotate {g.rotation}"
    if parent:
        body += f"/IRT {parent} 0 R/RT/Group"
    w.annot(sheet, "FreeText", nm("note"), pen, rect, body, _shown(v), popup=not parent)


def _shown(v: Variant) -> str:
    return " ".join(x for x in (v.label, v.text) if x)


def _alias(w: Writer, wanted: int, real: int, sheet: int) -> None:
    """Give an annotation the object number that was promised to its partner."""
    doc = w.doc
    text = doc.xref_object(real, compressed=True)
    doc.update_object(wanted, text)
    doc.update_object(real, "null")
    items = w.new[sheet]
    i = items.index(real)
    items[i] = wanted
    popup = items[i + 1]
    doc.xref_set_key(popup, "Parent", f"{wanted} 0 R")


# --------------------------------------------------------------------------- the whole file


def build(src_copy, out_path, ops: Sequence[AnnotOp], style=None, test_stamp: str | None = None, *,
          now: datetime | None = None, verify: bool = True, single: dict[int, Rect] | None = None) -> BuildReport:
    """Write ops into a new file. Raises ExportError and leaves nothing behind when anything is wrong.

    single: where the print stands on sheets that hold one page instead of two, by sheet number.
    """
    t0 = time.time()
    src, out = Path(src_copy), Path(out_path)
    style = Style.of(style)
    now = now or style.timestamp or datetime.now().astimezone().replace(microsecond=0)
    if out.exists():
        raise ExportError([f"同じ名前のファイルが既にあります: {out.name}"])
    if not out.parent.is_dir():
        raise ExportError(["書き出し先のフォルダーがありません。"])
    data = src.read_bytes()
    report = BuildReport(str(out), hashlib.sha256(data).hexdigest(), source_bytes=len(data), ops=len(ops), stamp=test_stamp)
    clean_leftovers(out.parent)
    tmp = out.parent / f"{TMP_PREFIX}{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "xb") as f:
            f.write(data)
        if ops or test_stamp:
            _annotate(tmp, ops, style, test_stamp, now, report, single or {})
        with open(tmp, "rb+") as f:
            os.fsync(f.fileno())
        written = tmp.read_bytes()
        report.out_bytes, report.out_sha256 = len(written), hashlib.sha256(written).hexdigest()
        report.prefix_ok = written[: len(data)] == data
        if report.incremental and not report.prefix_ok:
            raise ExportError(["元のPDFの内容を保ったまま追記できませんでした。"])
        if verify:
            from . import pdf_verify

            report.verify = pdf_verify.verify(src, tmp, ops, style=style, test_stamp=test_stamp)
            if not report.verify.ok:
                raise ExportError(["書き出したPDFの検査で不合格の項目があります。"] + report.verify.failures(), report.verify)
        _rename_new(tmp, out)
    except ExportError:
        raise
    except OSError as e:
        raise ExportError([f"ファイルを書き出せませんでした（{e.strerror or type(e).__name__}）。空き容量とフォルダーの権限を確認してください。"]) from e
    finally:
        _remove(tmp)
    report.seconds = round(time.time() - t0, 2)
    return report


def clean_leftovers(folder: Path, older_than: float = 30.0) -> None:
    """Temporary files of an export that was killed. Windows refuses to delete one that is still in use."""
    for p in folder.glob(TMP_PREFIX + "*.tmp"):
        try:
            if time.time() - p.stat().st_mtime > older_than:
                p.unlink()
        except OSError:
            continue


def _remove(p: Path) -> None:
    for _ in range(20):
        try:
            p.unlink(missing_ok=True)
            return
        except OSError:
            time.sleep(0.1)


def _rename_new(tmp: Path, out: Path) -> None:
    """Rename without ever replacing a file; wait briefly for sync clients that hold the new file."""
    for attempt in range(30):
        if out.exists():
            raise ExportError([f"同じ名前のファイルが既にあります: {out.name}"])
        try:
            if os.name == "nt":
                os.rename(tmp, out)  # fails on Windows if the target exists
            else:
                os.link(tmp, out)
                tmp.unlink()
            return
        except FileExistsError:
            raise ExportError([f"同じ名前のファイルが既にあります: {out.name}"]) from None
        except PermissionError:
            if attempt == 29:
                raise
            time.sleep(0.1)


def _annotate(path: Path, ops: Sequence[AnnotOp], style: Style, test_stamp: str | None, now: datetime, report: BuildReport, single: dict[int, Rect]) -> None:
    doc = pymupdf.open(path, filetype="pdf")
    # Rendering can alter a document in memory (MuPDF adds missing parent links to the structure tree of
    # tagged files), and an incremental save would write that. Only this second handle is ever rendered.
    view = pymupdf.open(stream=path.read_bytes(), filetype="pdf")
    try:
        if doc.needs_pass:
            raise ExportError(["このPDFはパスワードで保護されています。"])
        if doc.is_encrypted or doc.permissions & pymupdf.PDF_PERM_ANNOTATE == 0:
            raise ExportError(["このPDFは注釈の追加が許可されていません。"])
        if doc.get_sigflags() > 0:
            report.warnings.append("電子署名のあるPDFです。追記により署名の表示が変わることがあります。")
        geoms = [pdfgeo.sheet_geom(p) for p in doc]
        problems = check_ops(ops, geoms)
        existing: dict[str, int] = {}
        for page in doc:
            for x, _, _ in page.annot_xrefs():
                kind, value = doc.xref_get_key(x, "NM")
                if kind == "string":
                    existing[value] = x
        if any(k.startswith(NM_PREFIX) for k in existing):
            problems.append("元のPDFに、このツールが書き込んだ注釈が既に含まれています。書き込み前のPDFを指定してください。")
        fonts = Fonts(style)
        if fonts.builtin_only:
            report.warnings.append("日本語フォントが見つからないため、内蔵フォントで表示します。漢字の字形が一部異なります。")
        for op in ops:
            lost = fonts.missing(note_text(op, style) + (op.label or op.id))
            if lost:
                problems.append(f"項目 {op.id}: 表示できない文字があります（" + "、".join(f"U+{ord(c):04X}" for c in lost) + "）。")
            if op.reply_to and op.reply_to not in existing:
                problems.append(f"項目 {op.id}: 返信先の注釈が元のPDFに見つかりません。")
        if problems:
            raise ExportError(problems)
        w = Writer(doc, style, fonts, now)
        by_sheet: dict[int, list[AnnotOp]] = {}
        for op in ops:
            by_sheet.setdefault(op.sheet, []).append(op)
        for sheet in range(1, len(geoms) + 1):
            mine = by_sheet.get(sheet, [])
            if mine or test_stamp:
                g, middle = geoms[sheet - 1], None
                if sheet in single:
                    b = pdfgeo.quad_bbox(_display_quad(g, pdfgeo.rect_to_quad(single[sheet])))
                    middle = (b[0], b[2])
                _write_sheet(w, sheet, mine, g, measure(view[sheet - 1], middle), test_stamp, report, existing)
        report.fonts = w.finish()
        report.annotations = w.count
        report.sheets = sorted(by_sheet)
        for op in ops:
            report.per_op[op.op] = report.per_op.get(op.op, 0) + 1
        if doc.can_save_incrementally():
            doc.save(str(path), incremental=True, encryption=pymupdf.PDF_ENCRYPT_KEEP)
        else:
            report.incremental = False
            report.warnings.append("元のPDFは追記保存ができない構造のため、全体を書き直しました。")
            full = doc.tobytes(garbage=0, deflate=False)
            doc.close()
            path.write_bytes(full)
    finally:
        view.close()
        if not doc.is_closed:
            doc.close()


def _write_sheet(w: Writer, sheet: int, ops: list[AnnotOp], g: SheetGeom, area: Sheet, test_stamp: str | None, report: BuildReport, existing: dict[str, int]) -> None:
    style = w.style
    if test_stamp:
        _write_stamp(w, sheet, g, area, test_stamp)
    notes: dict[str, Note] = {}
    for op in ops:
        for q in op.quads:  # keep notes and leaders off the marks themselves
            _shade(area.lines, _display_quad(g, q), 0.0)
        text = note_text(op, style)
        if not text:
            continue
        if op.op == "insert":
            x, top, bottom = op.caret
            target = [[x, top, x, top, x, bottom, x, bottom]]
        elif op.op == "equation" or not op.quads:
            r = op.rect or (pdfgeo.quads_bbox(op.quads) if op.quads else [op.caret[0] - 1, op.caret[1], op.caret[0] + 1, op.caret[2]])
            target = [pdfgeo.rect_to_quad(r)]
            _shade(area.taken, _display_quad(g, target[0]), 3.0)  # a frame may stand in an empty margin: no note on top of it
        else:
            target = op.quads
        ends = strokes.slash(op.quads) if op.op in ("replace", "delete") else None
        notes[op.id] = Note(op, style.colour(op.op), (op.label or op.id).strip(), text, [_display_quad(g, q) for q in target],
                            sorted((pdfgeo.canon_to_display(g, *p) for p in ends), key=lambda p: -p[1]) if ends else None)
    area.lines[:] = False
    lost = layout(list(notes.values()), area, style, w.fonts)
    for n in lost:
        raise ExportError([f"項目 {n.op.id}: 第{sheet}面に欄外の書き込みを置く空きがありません。Word別紙に振り替えてください。"])
    for op in ops:
        note = notes.get(op.id)
        _write_item(w, op, note, g, existing)
        if note is not None:
            v = note.chosen
            r = [note.x, note.y, note.x + v.w, note.y + v.h]
            c = pdfgeo.quad_bbox(pdfgeo.map_quad(lambda x, y: pdfgeo.display_to_canon(g, x, y), pdfgeo.rect_to_quad(r)))
            report.notes.append(PlacedNote(op.id, sheet, _shown(v), pdfgeo.rounded(c), style.text_size, v.short, note.where, round(note.crossed, 2)))
            if v.short or op.op == "equation":
                report.needs_sheet.append(op.id)
            if v.short:
                report.warnings.append(f"項目 {op.id}: 欄外に収まらないため「{SHEET_WORD}」と表示しました。別紙に訂正文を載せてください。")


def _shade(mask: np.ndarray, q: Quad, grow: float) -> None:
    b = pdfgeo.quad_bbox(q)
    mask[max(int((b[1] - grow) * S), 0): int((b[3] + grow) * S) + 1, max(int((b[0] - grow) * S), 0): int((b[2] + grow) * S) + 1] = True


def _write_stamp(w: Writer, sheet: int, g: SheetGeom, area: Sheet, text: str) -> None:
    """Visible on every sheet of a trial output, in an empty place near the top centre."""
    size, colour = 13.0, w.style.colour("stamp")
    tw = w.fonts.width(text, size)
    bw, bh = tw + 12, size + 8
    table = _blocked(area)
    xs, ys = np.arange(w.style.page_margin, max(area.width - bw - w.style.page_margin, 13), 3.0), np.arange(w.style.page_margin, area.height - bh - 12, 3.0)
    ok = _free(table, xs, ys, bw, bh)
    dist = np.abs(xs + bw / 2 - area.width / 2)[None, :] * 0.3 + ys[:, None]
    if ok.any():
        i, j = divmod(int(np.argmin(np.where(ok, dist, np.inf))), len(xs))
        x, y = float(xs[j]), float(ys[i])
    else:
        x, y = (area.width - bw) / 2, w.style.page_margin
    pen = Pen(lambda px, py: pdfgeo.canon_to_user(g, *pdfgeo.display_to_canon(g, px, py)))
    pen.stroke(colour, 1.2)
    pen.line([(x, y), (x + bw, y), (x + bw, y + bh), (x, y + bh)], close=True)
    pen.fill(colour)
    pen.text(x + 6, y + 4 + 0.88 * size, size, text, w.fonts)
    # 4 print, 64 read-only, 128 locked: nobody removes it by accident
    w.annot(sheet, "Stamp", f"{NM_PREFIX}stamp-{sheet}", pen, pen.rect(), "/C" + _nums(colour) + "/Subj(Stamp)/Name/Draft", text, flags=4 | 64 | 128)
    area.taken[int((y - 3) * S): int((y + bh + 3) * S), int((x - 3) * S): int((x + bw + 3) * S)] = True
