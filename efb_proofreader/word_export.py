"""Word output: the internal comparison table and the correction sheet for the publisher.

    build_internal(rows, meta, out_path, paper="Letter")                 -> ExportReport
    build_submission(rows, meta, out_path, paper="Letter", full=False)   -> ExportReport

Plain data in, one new .docx out. An existing file is never overwritten; the file is written under a
temporary name in the target folder and renamed at the end. The package is written directly (no
template), so nothing from a template, an earlier author or this computer can be left in it.

Row (dict). Keys marked * are never read by build_submission.
    id          str, required, unique
    kind        "replace" | "delete" | "insert" | "underline" | "equation" | "index" | "query" | "reply", required
    kind_label  str, shown to the reader; default is the Japanese name of `kind`
    chapter     str, optional: "ch05" or a label such as "第5章"; default is meta["chapter_title"] or meta["chapter"]
    sheet       int | None, 1-based PDF page of the proof
    side        "left" | "right" | "single" | None
    printed     str | None, folio printed on the page
    line_no     int | None, line within the body of that page, counted from the top
    landmark    str, unique landmark when there is no line number ("図の説明文")
    english   * str, English original
    current     str, wording on the proof now (kind "insert": empty; "index": the word on the page)
    corrected   str, final wording (kinds "delete" and "underline": empty; "index": heading for the index)
    before, after   str, unchanged text around the place; shown in grey as context
    reason    * str
    priority  * str
    decision    "pending" | "accepted" | "rejected" | "held" | "withdrawn", required; only "accepted" rows are submitted
    reply       str, answer to the publisher; required for kind "query" and "reply"
    where       "pdf+word" (PDF併記) | "word_only" (別紙のみ) | "pdf" (only in the annotated PDF:
                left out of the submission unless full=True); required for submission
    equation    None or dict, see below
    internal  * str | dict, anything else for the translator only (confidence, source, notes)

    equation = {"number": "5.2", "range": "右辺第 1 項", "symbol": "E", "tex": "...", "instruction": "...",
                "image_path": "crop.png" | None}
    number, range, symbol and instruction are text; a part between $ signs is set as a formula
    (a symbol such as \\mathbf{E} or a_{21} also without the $ signs).
    tex is the complete finished formula. If it cannot be converted faithfully, the row shows the image
    (PNG or JPEG) with the instruction and says so.

Meta (dict), all optional.
    workspace   "production" | "test" | "demo"; anything but "production" is marked 「試験出力・返送不可」
    mark        str, optional: other wording for that marker
    book        str, title of the book
    proof       str, for example "再校"
    chapter, chapter_title   see `chapter` above
    pdf_name    str, name of the annotated PDF this sheet belongs to
    author      str, default empty; nobody is named unless this is set
    created     datetime or ISO string, default now
    note        str, one more line under the title (shown to the reader)
    full        bool, same as the argument of build_submission
"""

from __future__ import annotations

import difflib
import io
import os
import re
import struct
import unicodedata
import uuid
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lxml import etree

from . import math_omml
from .math_omml import MathError

W = math_omml.WORD_NS
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
PIC = "http://schemas.openxmlformats.org/drawingml/2006/picture"
_NSMAP = {"w": W, "r": R, "m": math_omml.OMML_NS, "wp": WP, "a": A, "pic": PIC}

TEST_MARK = "試験出力・返送不可"
INTERNAL_MARK = "内部資料・出版社へ送らない"
KIND_LABELS = {"replace": "置換", "delete": "削除", "insert": "挿入", "underline": "下線", "equation": "数式", "index": "索引", "query": "照会", "reply": "回答"}
DECISION_LABELS = {"pending": "未判定", "accepted": "採用", "rejected": "却下", "held": "保留", "withdrawn": "取り下げ"}
WHERE_LABELS = {"pdf+word": "PDF併記", "word_only": "別紙のみ", "pdf": "PDF併記"}
SIDE_LABELS = {"left": "左", "right": "右", "single": "片頁"}
_SIDE_ORDER = {"left": 0, "single": 0, "right": 1}
_PAPER = {"Letter": (12240, 15840), "A4": (11906, 16838)}  # twips

MINCHO, GOTHIC = "Yu Mincho", "Yu Gothic"
LATIN, LATIN_SANS = "Cambria", "Segoe UI"  # the Latin glyphs of the Yu fonts draw a backslash as a yen sign
BODY_HALF_POINTS = 21  # 10.5 pt; nothing in the document is smaller than 10 pt
SMALL_HALF_POINTS = 20
EQUATION_POINTS = 11.0
LONGEST_UNSPLIT_ROW = 18  # lines


class ExportError(ValueError):
    """The request cannot be carried out. `str(error)` is a Japanese sentence for the user."""


@dataclass
class ExportReport:
    path: str
    ids: list[str] = field(default_factory=list)  # rows in the document, in its order
    excluded: list[dict[str, str]] = field(default_factory=list)  # {"id", "reason"}
    equations: dict[str, int] = field(default_factory=lambda: {"omml": 0, "image": 0, "text": 0})
    failures: list[dict[str, str]] = field(default_factory=list)  # formulas that could not be converted {"id", "message"}
    stripped: list[dict[str, Any]] = field(default_factory=list)  # {"id", "field", "codes": ["U+0007", ...]}
    warnings: list[dict[str, str]] = field(default_factory=list)  # {"id", "message"}

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- helpers shared with excel_export

_ILLEGAL = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def clean_text(value: Any) -> tuple[str, list[str]]:
    """Text without characters that XML forbids, and the code points that were removed."""
    text = "" if value is None else value if isinstance(value, str) else str(value)
    # A surrogate pair kept as two code units (it happens with text from JavaScript) is one real character.
    text = re.sub("[\ud800-\udbff][\udc00-\udfff]", lambda m: m.group(0).encode("utf-16", "surrogatepass").decode("utf-16"), text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u2028", "\n").replace("\u2029", "\n")
    removed = [f"U+{ord(c):04X}" for c in _ILLEGAL.findall(text)]
    return _ILLEGAL.sub("", text), removed


def clusters(text: str) -> list[str]:
    """Characters together with their variation selectors and combining marks."""
    out: list[str] = []
    for char in text:
        joins = unicodedata.category(char) in ("Mn", "Me", "Mc") or char in "\u200d\uff9e\uff9f"
        if out and (joins or out[-1].endswith("\u200d")) and out[-1] not in ("\n", "\t"):
            out[-1] += char
        else:
            out.append(char)
    return out


def write_new_file(out_path: str | os.PathLike, data: bytes) -> str:
    """Write under a temporary name in the same folder, then rename. Never replaces an existing file."""
    path = Path(out_path)
    if not path.parent.is_dir():
        raise ExportError(f"保存先のフォルダーがありません：{path.parent}")
    exists = f"同じ名前のファイルがすでにあります。上書きはしません：{path.name}"
    if path.exists():
        raise ExportError(exists)
    temporary = path.parent / f"~{uuid.uuid4().hex}.tmp"
    try:
        with open(temporary, "xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            if os.name == "nt":
                os.rename(temporary, path)  # fails on Windows when the target exists
            else:
                os.link(temporary, path)
        except FileExistsError as error:
            raise ExportError(exists) from error
    except OSError as error:
        raise ExportError(f"ファイルを書き込めませんでした（{error.strerror or error}）：{path.name}") from error
    finally:
        temporary.unlink(missing_ok=True)
    return str(path)


def is_production(meta: dict) -> bool:
    return meta.get("workspace") == "production"


def created_at(meta: dict) -> datetime:
    value = meta.get("created")
    if isinstance(value, str) and value:
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value if isinstance(value, datetime) else datetime.now().astimezone()


def chapter_label(value: Any) -> str:
    text = "" if value is None else str(value)
    if match := re.fullmatch(r"ch0*(\d+)", text):
        return f"第{match.group(1)}章"
    if match := re.fullmatch(r"app-?([A-Za-z])", text):
        return f"付録{match.group(1).upper()}"
    return {"front": "前付", "appendix": "付録"}.get(text, text)


def row_chapter(row: dict, meta: dict) -> str:
    return chapter_label(row.get("chapter") or meta.get("chapter_title") or meta.get("chapter") or "")


def check_rows(rows: Iterable[dict]) -> list[dict]:
    """Reject input that points to a programming error; a wrong document is worse than none."""
    rows = list(rows)
    seen: set[str] = set()
    for number, row in enumerate(rows, 1):
        ident = row.get("id")
        if not isinstance(ident, str) or not ident.strip():
            raise ExportError(f"{number} 行目に ID がありません。")
        if ident in seen:
            raise ExportError(f"ID「{ident}」が重複しています。")
        seen.add(ident)
        for key, allowed in (("kind", KIND_LABELS), ("decision", DECISION_LABELS)):
            if row.get(key) not in allowed:
                raise ExportError(f"ID「{ident}」の {key} の値が正しくありません：{row.get(key)!r}")
        if row.get("side") not in (None, "", *SIDE_LABELS):
            raise ExportError(f"ID「{ident}」の side の値が正しくありません：{row.get('side')!r}")
    return rows


def page_order(rows: list[dict], meta: dict) -> list[dict]:
    """Chapters in order of appearance, then PDF page, side, line; rows without a position come last."""
    chapters: dict[str, int] = {}
    for row in rows:
        chapters.setdefault(row_chapter(row, meta), len(chapters))
    big = 10**9

    def key(row: dict) -> tuple:
        line = row.get("line_no")
        return (chapters[row_chapter(row, meta)], row.get("sheet") or big, _SIDE_ORDER.get(row.get("side") or "", 2), big if line is None else line)

    return sorted(rows, key=key)


# --------------------------------------------------------------------------- differences

_LOOKALIKE = str.maketrans({
    "−": "-", "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "―": "-", "ー": "-", "─": "-", "⁻": "-", "一": "-", "－": "-",
    "µ": "μ", "·": "・", "⋅": "・", "•": "・", "∙": "・", "’": "'", "‘": "'", "′": "'", "“": '"', "”": '"', "″": '"', "〜": "~",
    "～": "~", "∼": "~", "×": "x", "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N",
    "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X", "α": "a", "ν": "v", "ο": "o", "ρ": "p", "υ": "u", "ω": "w", "κ": "k",
    "ϵ": "ε", "∈": "ε", "ϕ": "φ", "∅": "φ", "ø": "φ", "Ø": "φ", "∆": "Δ", "△": "Δ", "∑": "Σ", "∏": "Π", "l": "1", "I": "1", "|": "1",
    "O": "0", "o": "0", "へ": "ヘ", "べ": "ベ", "ぺ": "ペ", "り": "リ", "二": "ニ", "口": "ロ", "力": "カ", "工": "エ", "夕": "タ", "卜": "ト",
    "八": "ハ", "◯": "0", "○": "0", "〇": "0", "º": "°", "˚": "°", "∘": "°", "‥": "…", "⋯": "…",
})
_SPACE_NAMES = {" ": "半角空白", "\u3000": "全角空白", "\u00a0": "改行しない空白", "\t": "タブ", "\n": "改行"}


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKC", text.translate(_LOOKALIKE)).translate(_LOOKALIKE)
    return "".join(c for c in text if not c.isspace() and unicodedata.category(c) != "Cf" and not re.match("[\ufe00-\ufe0f\U000e0100-\U000e01ef]", c))


def _tokens(text: str) -> list[str]:
    """Latin words and numbers stay whole, everything else is compared character by character."""
    out: list[str] = []
    for part in re.findall(r"[A-Za-z]+(?![\u0300-\u036f])|\d+(?:[.,]\d+)*|[^A-Za-z\d]+|.", text, re.S):
        out.extend([part] if part[0].isascii() and part[0].isalnum() else clusters(part))
    merged: list[str] = []
    for token in out:  # a mark that was separated from its letter by the pattern goes back to it
        if merged and unicodedata.category(token[0]) in ("Mn", "Me", "Mc"):
            merged[-1] += token
        else:
            merged.append(token)
    return merged


def difference(old: str, new: str) -> tuple[list[tuple[bool, str]], list[tuple[bool, str]], list[tuple[str, str]]]:
    """Segments (changed, text) of the old and of the new wording, and the changed pairs."""
    a, b = _tokens(old), _tokens(new)
    head = 0
    while head < min(len(a), len(b)) and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    mid_a, mid_b = a[head : len(a) - tail], b[head : len(b) - tail]
    if len(mid_a) * len(mid_b) > 4_000_000:
        blocks = [("replace", 0, len(mid_a), 0, len(mid_b))]
    else:
        blocks = difflib.SequenceMatcher(None, mid_a, mid_b, autojunk=False).get_opcodes()
    # A single equal character between two changes only makes the marking hard to read.
    joined: list[list[Any]] = []
    for n, (op, i0, i1, j0, j1) in enumerate(blocks):
        lonely = op == "equal" and i1 - i0 == 1 and len(mid_a[i0]) <= 2 and 0 < n < len(blocks) - 1
        changed = op != "equal" or lonely
        if joined and joined[-1][0] == changed:
            joined[-1][1] += "".join(mid_a[i0:i1])
            joined[-1][2] += "".join(mid_b[j0:j1])
        else:
            joined.append([changed, "".join(mid_a[i0:i1]), "".join(mid_b[j0:j1])])
    start, end = "".join(a[:head]), "".join(a[len(a) - tail :])
    left = [(False, start)] + [(c, x) for c, x, _ in joined] + [(False, end)]
    right = [(False, start)] + [(c, y) for c, _, y in joined] + [(False, end)]
    return [s for s in left if s[1]], [s for s in right if s[1]], [(x, y) for c, x, y in joined if c]


def _describe(text: str) -> str:
    parts = []
    for cluster in clusters(text)[:4]:
        name = _SPACE_NAMES.get(cluster)
        codes = " ".join(f"U+{ord(c):04X}" for c in cluster)
        shown = name or ("見えない文字" if unicodedata.category(cluster[0]) in ("Cf", "Zs", "Mn") else f"「{cluster}」")
        parts.append(f"{shown}{codes}")
    return "、".join(parts) + ("ほか" if len(clusters(text)) > 4 else "") if parts else "なし"


def _width_change(old: str, new: str) -> str:
    """Direction of a change between full-width and half-width characters, or an empty string."""
    plain = [unicodedata.normalize("NFKC", t).replace(" ", "") for t in (old, new)]
    wide = [len(re.findall("[\u3000\uff01-\uff5e]", t)) for t in (old, new)]
    if plain[0] != plain[1] or wide[0] == wide[1] or min(len(old), len(new)) < 3:
        return ""
    return "全角 → 半角" if wide[0] > wide[1] else "半角 → 全角"


def lookalike_notes(pairs: list[tuple[str, str]]) -> list[str]:
    """Lines with code points for changes that the eye may miss (µ/μ, hyphen/minus, spaces)."""
    notes = []
    for old, new in pairs:
        if (old or new) and _fold(old) == _fold(new):
            notes.append(_width_change(old, new) or f"{_describe(old)} → {_describe(new)}")
    if not notes:
        return []
    return ["文字の区別："] + notes[:3] + ([f"ほか {len(notes) - 3} か所"] if len(notes) > 3 else [])


# --------------------------------------------------------------------------- WordprocessingML


def _qname(name: str) -> str:
    prefix, local = name.split(":")
    return f"{{{_NSMAP[prefix]}}}{local}"


def _w(name: str, /, *children, **attrs) -> etree._Element:
    """Element with attributes in the namespace of its own prefix."""
    prefix = name.split(":")[0]
    node = etree.Element(_qname(name), nsmap=_NSMAP)
    for key, value in attrs.items():
        node.set(_qname(f"{prefix}:{key}"), str(value))
    node.extend(c for c in children if c is not None)
    return node


def _plain(name: str, /, *children, **attrs) -> etree._Element:
    """Element with attributes without a namespace (drawing parts)."""
    node = etree.Element(_qname(name), nsmap=_NSMAP)
    for key, value in attrs.items():
        node.set(key, str(value))
    node.extend(children)
    return node


_EAST = re.compile("[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef\U00020000-\U0003ffff]")
_AMBIGUOUS = re.compile("[\u2010-\u2027\u2030-\u205e\u2160-\u217f\u2460-\u24ff\u2500-\u27bf]")


def _font_runs(text: str) -> Iterator[tuple[str, bool]]:
    """Split so that quotes, dashes and dots use the Japanese font unless they stand next to Latin text only."""
    hint = [False] * len(text)
    for n, char in enumerate(text):
        if _AMBIGUOUS.match(char):
            near = text[max(0, n - 2) : n] + text[n + 1 : n + 3]
            hint[n] = bool(_EAST.search(near)) or not re.search("[A-Za-z0-9\u00c0-\u03ff]", near) or "\u2460" <= char <= "\u27bf"
    start = 0
    for n in range(1, len(text) + 1):
        if n == len(text) or hint[n] != hint[start]:
            if text[start:n]:
                yield text[start:n], hint[start]
            start = n


def _runs(text: str, style: str | None = None) -> list[etree._Element]:
    """Runs for plain text; tab and line feed become Word elements, everything else stays literal text."""
    out = []
    for part in re.split(r"([\n\t])", text):
        if part in ("\n", "\t"):
            out.append(_w("w:r", _w("w:br" if part == "\n" else "w:tab")))
            continue
        for piece, east in _font_runs(part):
            props = _w("w:rPr")
            if style:
                props.append(_w("w:rStyle", val=style))
            if east:
                props.append(_w("w:rFonts", hint="eastAsia"))
            node = _w("w:t")
            node.text = piece
            node.set(math_omml.XML_SPACE, "preserve")
            out.append(_w("w:r", props if len(props) else None, node))
    return out


def _p(style: str, *content, keep_next: bool = False) -> etree._Element:
    props = _w("w:pPr", _w("w:pStyle", val=style))
    if keep_next:
        props.append(_w("w:keepNext"))
    return _w("w:p", props, *content)


def _cell(width: int, paragraphs: list, span: int = 1, header: bool = False) -> etree._Element:
    props = _w("w:tcPr", _w("w:tcW", w=width, type="dxa"))
    if span > 1:
        props.append(_w("w:gridSpan", val=span))
    if header:
        props.append(_w("w:shd", val="clear", color="auto", fill="E7E9ED"))
        props.append(_w("w:vAlign", val="center"))
    return _w("w:tc", props, *(paragraphs or [_p("TableText")]))


def _row(cells: list, header: bool = False) -> etree._Element:
    """A row stays on one page, unless it would fill most of a page: Word then drops the repeated header."""
    props = _w("w:trPr")
    if header or max(_estimated_lines(cell) for cell in cells) <= LONGEST_UNSPLIT_ROW:
        props.append(_w("w:cantSplit"))
    if header:
        props.append(_w("w:tblHeader"))
    return _w("w:tr", props, *cells)


def _estimated_lines(cell) -> int:
    em = int(cell.find(f"{_qname('w:tcPr')}/{_qname('w:tcW')}").get(_qname("w:w"))) - 170
    total = 0
    for paragraph in cell.findall(_qname("w:p")):
        units, lines = 0.0, 1
        for node in paragraph.iter(_qname("w:t"), _qname("w:br")):
            if node.tag == _qname("w:br"):
                lines, units = lines + 1 + int(units * 210 / em), 0.0
            else:
                units += sum(1.0 if unicodedata.east_asian_width(c) in "FWA" else 0.55 for c in node.text or "")
        total += lines + int(units * 210 / em)
    return total


def _table(widths: list[int], titles: list[str], rows: list, caption: str) -> etree._Element:
    props = _w("w:tblPr", _w("w:tblStyle", val="TableGrid"), _w("w:tblW", w=sum(widths), type="dxa"), _w("w:tblLayout", type="fixed"),
               _w("w:tblLook", val="0420", firstRow="1", lastRow="0", firstColumn="0", lastColumn="0", noHBand="0", noVBand="1"),
               _w("w:tblCaption", val=caption))
    grid = _w("w:tblGrid", *[_w("w:gridCol", w=w) for w in widths])
    head = _row([_cell(w, [_p("TableHead", *_runs(t), keep_next=True)], header=True) for w, t in zip(widths, titles)], header=True)
    return _w("w:tbl", props, grid, head, *rows)


def _keep_with_next(row) -> None:
    for props in row.iter(_qname("w:pPr")):
        if props.find(_qname("w:keepNext")) is None:
            props.insert(1, _w("w:keepNext"))


def _scale(parts: list[int], total: int) -> list[int]:
    widths = [round(p * total / sum(parts)) for p in parts]
    widths[-1] += total - sum(widths)
    return widths


# --------------------------------------------------------------------------- pictures


def _png(data: bytes) -> tuple[bytes, int, int, float | None]:
    """PNG without text, time and private chunks: they can hold names and paths."""
    out, pos, size, dpi = [data[:8]], 8, None, None
    while pos + 12 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos : pos + 8])
        body = data[pos + 8 : pos + 8 + length]
        if kind == b"IHDR":
            size = struct.unpack(">II", body[:8])
        if kind == b"pHYs" and length == 9 and body[8] == 1:
            dpi = struct.unpack(">I", body[:4])[0] * 0.0254
        if kind in (b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND", b"pHYs", b"gAMA", b"sRGB", b"iCCP"):
            out.append(data[pos : pos + 12 + length])
        pos += 12 + length
        if kind == b"IEND":
            break
    if size is None or out[-1][4:8] != b"IEND":
        raise ValueError("PNG")
    return b"".join(out), size[0], size[1], dpi


def _jpeg(data: bytes) -> tuple[bytes, int, int, float | None]:
    """JPEG without comments, Exif and other application segments (JFIF, ICC and Adobe colour data stay)."""
    out, pos, size, dpi = [data[:2]], 2, None, None
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            raise ValueError("JPEG")
        marker = data[pos + 1]
        if marker == 0xDA:
            out.append(data[pos:])
            break
        length = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        segment = data[pos : pos + 2 + length]
        if marker in (0xC0, 0xC1, 0xC2):
            height, width = struct.unpack(">HH", segment[5:9])
            size = (width, height)
        if marker == 0xE0 and segment[4:9] == b"JFIF\0" and segment[11] == 1:
            dpi = float(struct.unpack(">H", segment[12:14])[0])
        if marker not in range(0xE0, 0xF0) and marker != 0xFE or marker in (0xE0, 0xE2, 0xEE):
            out.append(segment)
        pos += 2 + length
    if size is None:
        raise ValueError("JPEG")
    return b"".join(out), size[0], size[1], dpi


def _load_image(path: str) -> tuple[bytes, str, int, int, float | None]:
    data = Path(path).read_bytes()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        body, width, height, dpi = _png(data)
        return body, "png", width, height, dpi
    if data[:2] == b"\xff\xd8":
        body, width, height, dpi = _jpeg(data)
        return body, "jpeg", width, height, dpi
    raise ValueError("format")


# --------------------------------------------------------------------------- document parts

_CONTENT_WIDTH_MARGIN = {"portrait": 1008, "landscape": 864}  # twips, left and right margin


class _Document:
    def __init__(self, meta: dict, paper: str, landscape: bool, title: str, mark: str):
        if paper not in _PAPER:
            raise ExportError(f"用紙は Letter か A4 を指定してください：{paper!r}")
        width, height = _PAPER[paper]
        self.landscape = landscape
        self.page = (height, width) if landscape else (width, height)
        self.margin = _CONTENT_WIDTH_MARGIN["landscape" if landscape else "portrait"]
        self.width = self.page[0] - 2 * self.margin
        self.title, self.mark = title, mark
        self.meta = meta
        self.body: list = []
        self.images: list[tuple[str, bytes]] = []

    # -- content
    def add(self, *nodes) -> None:
        self.body.extend(nodes)

    def picture(self, path: str, max_width: int, name: str) -> etree._Element:
        """Paragraph content with an image that fits the width; the original file name is not kept."""
        data, kind, width, height, dpi = _load_image(path)
        if not width or not height:
            raise ValueError("size")
        self.images.append((kind, data))
        number = len(self.images)
        points = 72 / (dpi if dpi and 50 <= dpi <= 1200 else 200)
        scale = min(1.0, max_width / 20 / (width * points), 360 / (height * points))
        cx, cy = (round(v * points * scale * 12700) for v in (width, height))
        blip = _plain("a:blip")
        blip.set(f"{{{R}}}embed", f"rIdImage{number}")
        picture = _plain(
            "pic:pic",
            _plain("pic:nvPicPr", _plain("pic:cNvPr", id=number, name=f"image{number}"), _plain("pic:cNvPicPr")),
            _plain("pic:blipFill", blip, _plain("a:stretch", _plain("a:fillRect"))),
            _plain("pic:spPr", _plain("a:xfrm", _plain("a:off", x=0, y=0), _plain("a:ext", cx=cx, cy=cy)),
                   _plain("a:prstGeom", _plain("a:avLst"), prst="rect")),
        )
        inline = _plain(
            "wp:inline", _plain("wp:extent", cx=cx, cy=cy), _plain("wp:docPr", id=number, name=f"image{number}", descr=name),
            _plain("a:graphic", _plain("a:graphicData", picture, uri=PIC)), distT=0, distB=0, distL=0, distR=0,
        )
        return _w("w:r", _w("w:drawing", inline))

    # -- parts
    def save(self) -> bytes:
        parts = {
            "[Content_Types].xml": self._content_types(),
            "_rels/.rels": self._relations([
                ("rId1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument", "word/document.xml"),
                ("rId2", "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties", "docProps/core.xml"),
            ]),
            "docProps/core.xml": self._core(),
            "word/document.xml": self._document(),
            "word/styles.xml": _styles(),
            "word/settings.xml": _settings(),
            "word/header1.xml": self._header(),
            "word/footer1.xml": self._footer(),
            "word/_rels/document.xml.rels": self._relations(
                [("rIdStyles", f"{R}/styles", "styles.xml"), ("rIdSettings", f"{R}/settings", "settings.xml"),
                 ("rIdHeader", f"{R}/header", "header1.xml"), ("rIdFooter", f"{R}/footer", "footer1.xml")]
                + [(f"rIdImage{n}", f"{R}/image", f"media/image{n}.{kind}") for n, (kind, _) in enumerate(self.images, 1)]
            ),
        }
        stamp = created_at(self.meta)
        moment = (max(1980, stamp.year), stamp.month, stamp.day, stamp.hour, stamp.minute, stamp.second)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as package:
            for name, content in parts.items():
                data = etree.tostring(content, xml_declaration=True, encoding="UTF-8", standalone=True)
                package.writestr(zipfile.ZipInfo(name, moment), data, zipfile.ZIP_DEFLATED)
            for n, (kind, data) in enumerate(self.images, 1):
                package.writestr(zipfile.ZipInfo(f"word/media/image{n}.{kind}", moment), data, zipfile.ZIP_STORED)
        return buffer.getvalue()

    def _content_types(self) -> etree._Element:
        ns = "http://schemas.openxmlformats.org/package/2006/content-types"
        root = etree.Element(f"{{{ns}}}Types", nsmap={None: ns})
        for extension, kind in (("rels", "application/vnd.openxmlformats-package.relationships+xml"), ("xml", "application/xml"),
                                ("png", "image/png"), ("jpeg", "image/jpeg")):
            etree.SubElement(root, f"{{{ns}}}Default", Extension=extension, ContentType=kind)
        base = "application/vnd.openxmlformats-officedocument.wordprocessingml."
        for part, kind in (("word/document.xml", base + "document.main+xml"), ("word/styles.xml", base + "styles+xml"),
                           ("word/settings.xml", base + "settings+xml"), ("word/header1.xml", base + "header+xml"),
                           ("word/footer1.xml", base + "footer+xml"),
                           ("docProps/core.xml", "application/vnd.openxmlformats-package.core-properties+xml")):
            etree.SubElement(root, f"{{{ns}}}Override", PartName="/" + part, ContentType=kind)
        return root

    @staticmethod
    def _relations(items: list[tuple[str, str, str]]) -> etree._Element:
        ns = "http://schemas.openxmlformats.org/package/2006/relationships"
        root = etree.Element(f"{{{ns}}}Relationships", nsmap={None: ns})
        for ident, kind, target in items:
            etree.SubElement(root, f"{{{ns}}}Relationship", Id=ident, Type=kind, Target=target)
        return root

    def _core(self) -> etree._Element:
        cp = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
        dc, terms, xsi = "http://purl.org/dc/elements/1.1/", "http://purl.org/dc/terms/", "http://www.w3.org/2001/XMLSchema-instance"
        root = etree.Element(f"{{{cp}}}coreProperties", nsmap={"cp": cp, "dc": dc, "dcterms": terms, "xsi": xsi})
        author = clean_text(self.meta.get("author"))[0]
        title = f"【{self.mark}】{self.title}" if self.mark else self.title
        values = [(dc, "title", title), (dc, "creator", author), (dc, "language", "ja-JP"), (cp, "lastModifiedBy", author)]
        if self.mark:
            values += [(dc, "subject", self.mark), (cp, "keywords", self.mark), (cp, "category", self.mark), (cp, "contentStatus", self.mark)]
        for ns, name, value in values:
            etree.SubElement(root, f"{{{ns}}}{name}").text = value
        moment = created_at(self.meta).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for name in ("created", "modified"):
            node = etree.SubElement(root, f"{{{terms}}}{name}")
            node.set(f"{{{xsi}}}type", "dcterms:W3CDTF")
            node.text = moment
        return root

    def _header(self) -> etree._Element:
        content = _runs(self.title)
        if self.mark:
            content = _runs(self.mark, "Mark") + _runs("　") + content
        return _w("w:hdr", _p("Header", *content))

    @staticmethod
    def _footer() -> etree._Element:
        def number(code: str) -> etree._Element:
            return _w("w:fldSimple", *_runs("1"), instr=f" {code} ")

        return _w("w:ftr", _p("Footer", number("PAGE"), *_runs(" / "), number("NUMPAGES")))

    def _document(self) -> etree._Element:
        header, footer = _w("w:headerReference", type="default"), _w("w:footerReference", type="default")
        header.set(f"{{{R}}}id", "rIdHeader")
        footer.set(f"{{{R}}}id", "rIdFooter")
        size = _w("w:pgSz", w=self.page[0], h=self.page[1])
        if self.landscape:
            size.set(_qname("w:orient"), "landscape")
        margins = _w("w:pgMar", top=1134, right=self.margin, bottom=1021, left=self.margin, header=567, footer=510, gutter=0)
        section = _w("w:sectPr", header, footer, size, margins, _w("w:cols", space=425))
        return _w("w:document", _w("w:body", *self.body, section))


def _settings() -> etree._Element:
    def m(name: str, value: str) -> etree._Element:
        return _w("m:" + name, val=value)

    # The East Asian legacy switches are left out on purpose: they show a backslash as a yen sign,
    # widen ordinary spaces and shift subscripts in formulas.
    compat = _w("w:compat")
    for name, value in (("compatibilityMode", "15"), ("overrideTableStyleFontSizeAndJustification", "1"),
                        ("enableOpenTypeFeatures", "1"), ("doNotFlipMirrorIndents", "1"), ("differentiateMultirowTableHeaders", "1")):
        compat.append(_w("w:compatSetting", name=name, uri="http://schemas.microsoft.com/office/word", val=value))
    math = _w("m:mathPr", m("mathFont", "Cambria Math"), m("brkBin", "before"), m("brkBinSub", "--"), m("smallFrac", "0"), _w("m:dispDef"),
              m("lMargin", "0"), m("rMargin", "0"), m("defJc", "left"), m("wrapIndent", "720"), m("intLim", "subSup"), m("naryLim", "undOvr"))
    return _w("w:settings", _w("w:zoom", percent="100"), _w("w:hideSpellingErrors"), _w("w:hideGrammaticalErrors"),
              _w("w:defaultTabStop", val="840"), _w("w:characterSpacingControl", val="doNotCompress"), compat, math,
              _w("w:themeFontLang", val="en-US", eastAsia="ja-JP"), _w("w:decimalSymbol", val="."), _w("w:listSeparator", val=","))


def _styles() -> etree._Element:
    def fonts(east: str, latin: str) -> etree._Element:
        return _w("w:rFonts", ascii=latin, hAnsi=latin, eastAsia=east, cs=latin)

    def size(half_points: int) -> list:
        return [_w("w:sz", val=half_points), _w("w:szCs", val=half_points)]

    def style(ident: str, name: str, *props, kind: str = "paragraph", based: str | None = "Normal", default: bool = False) -> etree._Element:
        node = _w("w:style", type=kind, styleId=ident)
        if default:
            node.set(_qname("w:default"), "1")
        node.append(_w("w:name", val=name))
        if based:
            node.append(_w("w:basedOn", val=based))
        node.append(_w("w:qFormat"))
        node.extend(props)
        return node

    def spacing(before: int = 0, after: int = 0, line: int | None = None, rule: str = "exact") -> etree._Element:
        node = _w("w:spacing", before=before, after=after)
        if line:
            node.set(_qname("w:line"), str(line))
            node.set(_qname("w:lineRule"), rule)
        return node

    def exact_text(before: int = 0, after: int = 0) -> etree._Element:
        # Automatic extra gaps between Japanese and Latin text would look like spaces in the wording.
        return _w("w:pPr", _w("w:autoSpaceDE", val="0"), _w("w:autoSpaceDN", val="0"), spacing(before, after, 330))

    defaults = _w(
        "w:docDefaults",
        _w("w:rPrDefault", _w("w:rPr", fonts(MINCHO, LATIN), *size(BODY_HALF_POINTS), _w("w:lang", val="en-US", eastAsia="ja-JP", bidi="ar-SA"))),
        _w("w:pPrDefault", _w("w:pPr", spacing())),
    )
    border = {"val": "single", "sz": 4, "space": 0, "color": "7A808A"}
    borders = _w("w:tblBorders", *[_w("w:" + s, **border) for s in ("top", "left", "bottom", "right", "insideH", "insideV")])
    cells = _w("w:tblCellMar", _w("w:top", w=50, type="dxa"), _w("w:left", w=85, type="dxa"), _w("w:bottom", w=50, type="dxa"), _w("w:right", w=85, type="dxa"))

    def shade(fill: str) -> etree._Element:
        return _w("w:shd", val="clear", color="auto", fill=fill)

    return _w(
        "w:styles", defaults,
        style("Normal", "Normal", _w("w:pPr", spacing(0, 0, 330)), based=None, default=True),
        style("DefaultParagraphFont", "Default Paragraph Font", kind="character", based=None, default=True),
        style("TableNormal", "Normal Table", _w("w:tblPr", _w("w:tblInd", w=0, type="dxa"), etree.fromstring(etree.tostring(cells))), kind="table", based=None, default=True),
        style("TableGrid", "Table Grid", _w("w:tblPr", borders, cells), kind="table", based="TableNormal"),
        style("Title", "Title", _w("w:pPr", _w("w:keepNext"), spacing(0, 120, 480)), _w("w:rPr", fonts(GOTHIC, LATIN_SANS), _w("w:b"), *size(32))),
        style("Heading1", "heading 1", _w("w:pPr", _w("w:keepNext"), spacing(280, 100, 380), _w("w:outlineLvl", val=0)), _w("w:rPr", fonts(GOTHIC, LATIN_SANS), _w("w:b"), *size(26))),
        style("Heading2", "heading 2", _w("w:pPr", _w("w:keepNext"), spacing(200, 80, 360), _w("w:outlineLvl", val=1)), _w("w:rPr", fonts(GOTHIC, LATIN_SANS), _w("w:b"), *size(22))),
        style("Header", "header", _w("w:pPr", _w("w:pBdr", _w("w:bottom", val="single", sz=4, space=3, color="7A808A")), spacing(0, 0, 330)), _w("w:rPr", fonts(GOTHIC, LATIN_SANS), *size(SMALL_HALF_POINTS))),
        style("Footer", "footer", _w("w:pPr", spacing(0, 0, 330), _w("w:jc", val="center")), _w("w:rPr", fonts(GOTHIC, LATIN_SANS), *size(SMALL_HALF_POINTS))),
        style("TableText", "Table Text", exact_text()),
        style("TableHead", "Table Head", _w("w:pPr", _w("w:keepNext"), spacing(20, 20, 330)), _w("w:rPr", fonts(GOTHIC, LATIN_SANS), _w("w:b"), *size(SMALL_HALF_POINTS))),
        style("TableNote", "Table Note", exact_text(30), _w("w:rPr", fonts(GOTHIC, LATIN_SANS), *size(SMALL_HALF_POINTS))),
        # no exact line height here: a formula or a picture must not be clipped
        style("Formula", "Formula", _w("w:pPr", _w("w:autoSpaceDE", val="0"), _w("w:autoSpaceDN", val="0"), spacing(40, 60, 240, "auto")), _w("w:rPr", *size(round(EQUATION_POINTS * 2)))),
        style("Closing", "Closing Line", _w("w:pPr", spacing(160, 0, 330), _w("w:jc", val="right"))),
        # The changed part must be visible in black and white too, so shape comes first and shading second.
        style("Added", "Changed New", _w("w:rPr", _w("w:u", val="double"), shade("D9E8FB")), kind="character", based="DefaultParagraphFont"),
        style("Underlined", "Underlined", _w("w:rPr", _w("w:u", val="single")), kind="character", based="DefaultParagraphFont"),
        style("Removed", "Changed Old", _w("w:rPr", _w("w:strike"), shade("FBE3E0")), kind="character", based="DefaultParagraphFont"),
        style("Context", "Context", _w("w:rPr", _w("w:color", val="5F6570")), kind="character", based="DefaultParagraphFont"),
        style("Direction", "Direction", _w("w:rPr", fonts(GOTHIC, LATIN_SANS), _w("w:b"), *size(SMALL_HALF_POINTS)), kind="character", based="DefaultParagraphFont"),
        style("Mark", "Mark", _w("w:rPr", _w("w:b"), _w("w:color", val="B00020"), _w("w:bdr", val="single", sz=6, space=0, color="B00020")), kind="character", based="DefaultParagraphFont"),
    )


# --------------------------------------------------------------------------- what the publisher may see

_PUBLIC_KEYS = ("id", "kind", "kind_label", "chapter", "sheet", "side", "printed", "line_no", "landmark", "current", "corrected",
                "before", "after", "reply", "where", "equation")
_PUBLIC_EQUATION_KEYS = ("number", "range", "symbol", "tex", "instruction", "image_path")


def public_view(row: dict) -> dict:
    """The only data of a row that build_submission ever sees (a list of allowed keys, not of forbidden ones)."""
    view = {key: row.get(key) for key in _PUBLIC_KEYS}
    if row.get("equation"):
        view["equation"] = {key: row["equation"].get(key) for key in _PUBLIC_EQUATION_KEYS}
    return view


# --------------------------------------------------------------------------- row rendering


class _Renderer:
    def __init__(self, document: _Document, report: ExportReport, public: bool):
        self.document, self.report, self.public = document, report, public

    def text(self, row: dict, key: str, value: Any = None) -> str:
        source = row.get(key) if value is None else value
        cleaned, removed = clean_text(source)
        if removed:
            entry = {"id": row["id"], "field": key, "codes": removed}
            if entry not in self.report.stripped:
                self.report.stripped.append(entry)
        return cleaned

    def warn(self, row: dict, message: str) -> None:
        self.report.warnings.append({"id": row["id"], "message": message})

    def identity(self, row: dict) -> list:
        label = self.text(row, "kind_label") or KIND_LABELS[row["kind"]]
        return [_p("TableText", *_runs(self.text(row, "id"))), _p("TableNote", *_runs(label))]

    def position(self, row: dict) -> list:
        printed = self.text(row, "printed")
        side = SIDE_LABELS.get(row.get("side") or "")
        lines = [(f"{printed} 頁" if printed else "頁番号なし") + (f"（{side}）" if side else "")]
        if row.get("sheet"):
            lines.append(f"PDF {row['sheet']} 面")
        if row.get("line_no") is not None:
            lines.append(f"{row['line_no']} 行目")
        landmark = self.text(row, "landmark")
        if landmark and landmark != (row.get("equation") or {}).get("number"):  # the number is shown beside it
            lines.append(f"目印：{landmark}")
        return [_p("TableText", *_runs(line)) for line in lines]

    def context(self, row: dict, content: list) -> list:
        """Unchanged surroundings in grey; an ellipsis outside the wording shows that it is an excerpt."""
        before, after = self.text(row, "before"), self.text(row, "after")
        left = _runs("…" + before, "Context") if before else []
        right = _runs(after + "…", "Context") if after else []
        return left + content + right

    def wording(self, row: dict) -> tuple[list, list]:
        """Cells for the current and the corrected wording with the changed part marked."""
        kind = row["kind"]
        current, corrected = self.text(row, "current"), self.text(row, "corrected")
        if kind in ("query", "reply"):
            return ([_p("TableText", *self.context(row, _runs(current)))] if current or row.get("before") or row.get("after") else [],
                    [_p("TableText", *_runs(corrected))] if corrected else [])
        if kind == "underline":
            return ([_p("TableText", *self.context(row, _runs(current)))],
                    [_p("TableText", *self.context(row, _runs(current, "Underlined") + _runs("〔下線を引く〕", "Direction")))])
        if kind == "index":
            return [_p("TableText", *self.context(row, _runs(current)))], [_p("TableText", *_runs(corrected))]
        if kind == "equation":
            if corrected == self.text(row, "equation.instruction", (row.get("equation") or {}).get("instruction") or ""):
                corrected = ""  # the same sentence is printed as the instruction
            if not (current and corrected):  # nothing to insert or delete: the finished formula follows below
                return ([_p("TableText", *self.context(row, _runs(current)))] if current else [], [_p("TableText", *_runs(corrected))] if corrected else [])
        if not (current or corrected):
            around = self.context(row, [])
            return ([_p("TableText", *around)] if around else []), []
        if not current:
            old = [(True, "")]
            new, pairs = [(True, corrected)], []
        elif not corrected:
            old = [(True, current)]
            new, pairs = [(True, "")], []
        else:
            old, new, pairs = difference(current, corrected)
        old_runs, new_runs = [], []
        for changed, part in old:
            old_runs += _runs(part, "Removed" if changed else None) if part else _runs("〔ここに挿入〕", "Direction")
        for changed, part in new:
            new_runs += _runs(part, "Added" if changed else None) if part else _runs("〔削除〕", "Direction")
        left = [_p("TableText", *self.context(row, old_runs))]
        right = [_p("TableText", *self.context(row, new_runs))]
        right += [_p("TableNote", *_runs(note)) for note in lookalike_notes(pairs)]
        return left, right

    # -- formulas
    def mixed(self, row: dict, key: str, text: str, style: str | None = None) -> tuple[list, bool]:
        """Text with formulas between $ signs; a formula that fails stays readable as text."""
        out: list = []
        has_math = False
        parts = re.split(r"(?<!\\)\$", text)
        if len(parts) % 2 == 0:
            return _runs(text, style), False
        for n, part in enumerate(parts):
            if n % 2 == 0:
                out += _runs(part.replace("\\$", "$"), style)
                continue
            try:
                if not math_omml.check_roundtrip(part).ok:
                    raise MathError("変換の前後で記号が一致しません。")
                out.append(math_omml.tex_to_omml(part))
                has_math = True
            except MathError as error:
                self.warn(row, f"{key} の中の数式を変換できないため、文字のまま載せました。{error}")
                out += _runs(part, style)
        return out, has_math

    def labelled(self, row: dict, equation: dict, key: str, label: str) -> list:
        text = self.text(row, f"equation.{key}", equation.get(key) or "")
        if not text:
            return []
        if key == "symbol" and "$" not in text and re.search(r"[\\_^{]", text):
            text = f"${text}$"
        if key == "number" and re.fullmatch(r"[0-9A-Za-z.\-‐–−]+", text):
            text = f"({text})"
        content, has_math = self.mixed(row, f"equation.{key}", text)
        return [_p("Formula" if has_math else "TableText", *_runs(label, "Direction"), *content)]

    def equation(self, row: dict, current: list, corrected: list) -> list:
        """Fill the two wording cells and return the paragraphs of the full-width row below."""
        equation = row["equation"]
        left = self.labelled(row, equation, "number", "式番号：") + self.labelled(row, equation, "range", "範囲：")
        left += self.labelled(row, equation, "symbol", "訂正する記号：")
        current[:0] = left
        corrected[:0] = self.labelled(row, equation, "instruction", "指示：")
        if not equation.get("instruction") and not corrected:
            self.warn(row, "数式の変更内容を説明する文がありません。")
        tex = self.text(row, "equation.tex", equation.get("tex") or "")
        if tex.strip():
            try:
                result = math_omml.check_roundtrip(tex)
                if not result.ok:
                    raise MathError(result.message)
                mathml = math_omml.tex_to_mathml(tex)
                width, breakable = math_omml.estimated_width(mathml)
                fits = width * EQUATION_POINTS * 20 < self.document.width - 400
                if not fits and not breakable:
                    self.warn(row, "式の幅が用紙の幅を超えるおそれがあります。出力を目で確かめてください。")
                formula = math_omml.mathml_to_omml(mathml, number_right=fits)
                paragraph = _w("m:oMathPara", _w("m:oMathParaPr", _w("m:jc", val="left")), formula)
                self.report.equations["omml"] += 1
                return [_p("TableNote", *_runs("完成した式（Word の数式として編集できます）")), _p("Formula", paragraph)]
            except MathError as error:
                self.report.failures.append({"id": row["id"], "message": str(error)})
                reason = str(error)
        else:
            reason = "完成した式の TeX がありません。"
        out = []
        path = equation.get("image_path")
        if path:
            try:
                run = self.document.picture(str(path), self.document.width - 300, "訂正する数式の部分")
                out = [_p("TableNote", *_runs("この式は編集できる数式にできないため、紙面の画像と上の指示で示します（画像は訂正前の紙面です）。")), _p("Formula", run)]
                self.report.equations["image"] += 1
            except (OSError, ValueError, struct.error):
                self.warn(row, "数式の画像を読み込めませんでした。")
        if not out:
            out = [_p("TableNote", *_runs("この式は編集できる数式にできず、画像もありません。上の指示で訂正してください。"))]
            self.report.equations["text"] += 1
            self.warn(row, "数式の完成見本も画像も載せられませんでした。")
        if tex.strip():
            out.append(_p("TableText", *_runs("完成した式の TeX 表記：", "Direction"), *_runs(tex)))
        if not self.public:
            out.append(_p("TableNote", *_runs(f"変換できない理由：{reason}")))
        return out


# --------------------------------------------------------------------------- the two documents


def _title(meta: dict, name: str) -> str:
    chapter = chapter_label(meta.get("chapter_title") or meta.get("chapter"))
    return clean_text(" ".join(x for x in (meta.get("proof"), name, chapter) if x))[0]


def _front(document: _Document, meta: dict, lines: list[str]) -> None:
    document.add(_p("Title", *_runs(document.title)))
    facts = [f"書名：{meta['book']}" if meta.get("book") else "", f"対応する PDF：{meta['pdf_name']}" if meta.get("pdf_name") else "",
             f"作成日：{created_at(meta):%Y-%m-%d}", f"作成：{meta['author']}" if meta.get("author") else "", meta.get("note") or ""]
    for line in [x for x in facts if x] + lines:
        document.add(_p("Normal", *_runs(clean_text(line)[0])))


def _groups(rows: list[dict], meta: dict) -> list[tuple[str, list[dict]]]:
    out: dict[str, list[dict]] = {}
    for row in rows:
        out.setdefault(row_chapter(row, meta), []).append(row)
    return list(out.items())


def build_submission(rows: Iterable[dict], meta: dict, out_path: str | os.PathLike, paper: str = "Letter", full: bool = False) -> ExportReport:
    """Correction sheet for the publisher. Only accepted rows; internal keys are cut off before rendering."""
    full = bool(full or meta.get("full"))
    report = ExportReport(str(out_path))
    chosen: list[dict] = []
    for row in page_order(check_rows(rows), meta):
        reason = _not_submittable(row, full)
        if reason:
            report.excluded.append({"id": row["id"], "reason": reason})
        else:
            chosen.append(public_view(row))
    mark = "" if is_production(meta) else meta.get("mark") or TEST_MARK
    document = _Document(meta, paper, False, _title(meta, "訂正一覧"), mark)
    render = _Renderer(document, report, public=True)
    answers = [r for r in chosen if r["kind"] in ("query", "reply")]
    index = [r for r in chosen if r["kind"] == "index"]
    corrections = [r for r in chosen if r["kind"] not in ("query", "reply", "index")]

    def count(items: list[dict]) -> str:
        both = sum(r["where"] != "word_only" for r in items)
        return f"{len(items)} 件（PDF併記 {both}、別紙のみ {len(items) - both}）"

    lines = ["件数：" + "、".join(f"{name} {count(items)}" for name, items in (("訂正", corrections), ("照会・回答", answers), ("索引", index)) if items)] if chosen else []
    if full:
        lines.append("この一覧だけで全件を訂正できます。注釈入り PDF と併用するときは、「PDF併記」の訂正を二重に適用しないでください。")
    elif chosen:
        lines.append("「PDF併記」は注釈入り PDF にも同じ内容があります（二重に適用しないでください）。「別紙のみ」はこの一覧にだけあります。")
    if corrections:
        lines.append("取消線は削る部分、二重下線は新しい部分、灰色の文字は前後の文です。線と網かけは変更箇所の目印で、組版の指定ではありません。")
    if any(r["kind"] == "underline" for r in corrections):
        lines.append("ただし、種別が「下線」で〔下線を引く〕とある項目は、文はそのままで、その語句に実際に下線を引く指定です。")
    if any(r.get("line_no") is not None for r in chosen):
        lines.append("行は、各頁の本文の上から数えた行です（柱とノンブルは数えません）。")
    _front(document, meta, lines)

    widths = _scale([118, 160, 318, 318, 106], document.width)
    sections = (("訂正", corrections, "現行", "訂正後"), ("照会・回答", answers, "対象の箇所", "照会・回答の文"), ("索引に採る語", index, "紙面の語", "索引の見出し"))
    chapters = _groups(chosen, meta)
    for chapter, _ in chapters:
        if chapter:
            document.add(_p("Heading1", *_runs(chapter)))
        for name, items, old_title, new_title in sections:
            items = [r for r in items if row_chapter(r, meta) == chapter]
            if not items:
                continue
            table_rows = []
            for row in items:
                left, right = render.wording(row)
                extra = render.equation(row, left, right) if row.get("equation") else []
                if row["kind"] in ("query", "reply"):
                    right.insert(0, _p("TableText", *_runs(render.text(row, "reply"))))
                elif reply := render.text(row, "reply"):
                    right.append(_p("TableText", *_runs("回答：", "Direction"), *_runs(reply)))
                cells = [render.identity(row), render.position(row), left, right, [_p("TableText", *_runs(WHERE_LABELS[row["where"]]))]]
                line = _row([_cell(w, c) for w, c in zip(widths, cells)])
                table_rows.append(line)
                if extra:
                    _keep_with_next(line)
                    table_rows.append(_row([_cell(document.width, extra, span=len(widths))]))
                report.ids.append(row["id"])
            document.add(_p("Heading2", *_runs(f"{name}（{len(items)} 件）")))
            document.add(_table(widths, ["ID・種別", "位置", old_title, new_title, "適用"], table_rows, name))
    if not chosen:
        document.add(_p("Normal", *_runs("提出する訂正と回答はありません。")))
    document.add(_p("Closing", *_runs("以上")))
    write_new_file(out_path, document.save())
    return report


def _not_submittable(row: dict, full: bool) -> str:
    """Japanese reason why a row stays out of the submission, or an empty string."""
    if row["decision"] != "accepted":
        return f"判断が「{DECISION_LABELS[row['decision']]}」です。"
    where = row.get("where")
    if where not in WHERE_LABELS:
        raise ExportError(f"ID「{row['id']}」の where の値が正しくありません：{where!r}")
    if where == "pdf" and not full:
        return "注釈入り PDF だけに載せる項目です。"
    kind = row["kind"]
    if kind in ("query", "reply"):
        if not str(row.get("reply") or "").strip():
            return "回答の文がありません。"
        return ""
    if not row.get("printed") and not row.get("sheet"):
        return "頁が決まっていません。"
    equation = row.get("equation") or {}
    located = row.get("line_no") is not None or row.get("landmark") or row.get("before") or row.get("after") or equation.get("number")
    if not located:
        return "行番号も目印もなく、位置を示せません。"
    if kind == "equation":
        return "" if equation.get("tex") or equation.get("instruction") else "完成した式も指示文もありません。"
    if kind == "delete":
        return "" if row.get("current") else "削除する語句がありません。"
    if kind == "underline":
        return "" if row.get("current") else "下線を引く語句がありません。"
    if not row.get("corrected"):
        return "訂正後の文が空です。"
    if kind in ("replace", "index") and not row.get("current"):
        return "現行の語句がありません。"
    if kind == "replace" and row["current"] == row["corrected"]:
        return "現行と訂正後が同じです。"
    return ""


def _internal_lines(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [f"{key}：{item}" for key, item in value.items() if item not in (None, "", [], {})]
    return [str(value)] if value not in (None, "") else []


def build_internal(rows: Iterable[dict], meta: dict, out_path: str | os.PathLike, paper: str = "Letter") -> ExportReport:
    """Comparison table for the translator: every row, whatever its decision, in page order."""
    report = ExportReport(str(out_path))
    ordered = page_order(check_rows(rows), meta)
    mark = INTERNAL_MARK if is_production(meta) else f"{meta.get('mark') or TEST_MARK}　{INTERNAL_MARK}"
    document = _Document(meta, paper, True, _title(meta, "内部照合表"), mark)
    render = _Renderer(document, report, public=False)
    counts = [f"{label} {n}" for key, label in DECISION_LABELS.items() if (n := sum(r["decision"] == key for r in ordered))]
    _front(document, meta, [f"件数：{len(ordered)} 件" + (f"（{'、'.join(counts)}）" if counts else ""),
                            "取消線は削る部分、二重下線は新しい部分、灰色の文字は前後の文です。"])
    widths = _scale([150, 280, 290, 290, 270, 132], document.width)
    for chapter, items in _groups(ordered, meta):
        table_rows = []
        for row in items:
            left, right = render.wording(row)
            extra = render.equation(row, left, right) if row.get("equation") else []
            if reply := render.text(row, "reply"):
                right.append(_p("TableText", *_runs("回答：", "Direction"), *_runs(reply)))
            reasons = [_p("TableText", *_runs(text))] if (text := render.text(row, "reason")) else []
            for line in _internal_lines(row.get("internal")):
                reasons.append(_p("TableNote", *_runs(render.text(row, "internal", line))))
            verdict = [_p("TableText", *_runs(DECISION_LABELS[row["decision"]]))]
            if priority := render.text(row, "priority"):
                verdict.append(_p("TableNote", *_runs(f"重要度 {priority}")))
            if row.get("where") in WHERE_LABELS:
                verdict.append(_p("TableNote", *_runs(WHERE_LABELS[row["where"]])))
            english = [_p("TableText", *_runs(text))] if (text := render.text(row, "english")) else []
            line = _row([_cell(w, c) for w, c in zip(widths, [render.identity(row) + render.position(row), english, left, right, reasons, verdict])])
            table_rows.append(line)
            if extra:
                _keep_with_next(line)
                table_rows.append(_row([_cell(document.width, extra, span=len(widths))]))
            report.ids.append(row["id"])
        document.add(_p("Heading1", *_runs((chapter or "照合表") + f"（{len(items)} 件）")))
        document.add(_table(widths, ["ID・位置", "原文（英）", "現行訳", "提案", "根拠", "判断"], table_rows, "照合表"))
    if not ordered:
        document.add(_p("Normal", *_runs("項目はありません。")))
    document.add(_p("Closing", *_runs("以上")))
    write_new_file(out_path, document.save())
    return report
