"""Excel copy of all rows: a readable fallback when the application cannot be used.

    build_xlsx(rows, meta, out_path) -> ExcelReport

Rows and meta are those of `word_export` (see its docstring); every row is written, whatever its
decision, with the same ID. This file is for the translator: it contains the internal columns.

Every cell is a string. `=1+1`, `+81`, `@x`, `-x`, `007`, `1/2` or `#N/A` stay exactly that text:
the cells carry the string type, the text number format and the quote prefix, so that Excel does not
interpret them later either, when somebody edits a cell and presses Enter.

A cell of Excel holds 32,767 characters at most (counted in UTF-16). Longer text is shown shortened with a
visible note, and the complete text stands in numbered parts on the sheet 「長文」.
"""

from __future__ import annotations

import io
import json
import os
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import timezone
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .word_export import (DECISION_LABELS, INTERNAL_MARK, KIND_LABELS, SIDE_LABELS, TEST_MARK, WHERE_LABELS, chapter_label, check_rows,
                          clean_text, clusters, created_at, is_production, page_order, row_chapter, write_new_file)

CELL_LIMIT = 32767
_EXCEL_WHERE = {**WHERE_LABELS, "pdf": "PDFのみ"}

# (key, header, width in characters)
COLUMNS: tuple[tuple[str, str, float], ...] = (
    ("id", "ID", 14), ("kind_label", "種別", 9), ("chapter", "章", 9), ("printed", "印刷頁", 8), ("side", "左右", 7), ("sheet", "PDF面", 8),
    ("line_no", "行", 6), ("landmark", "目印", 18), ("decision", "判断", 9), ("english", "原文（英）", 42), ("current", "現行訳", 42),
    ("corrected", "提案", 42), ("before", "前の文", 22), ("after", "後の文", 22), ("reason", "根拠", 42), ("priority", "重要度", 8),
    ("reply", "回答", 32), ("where", "出力先", 11), ("equation.number", "式番号", 10), ("equation.range", "式の範囲", 18),
    ("equation.symbol", "訂正する記号", 14), ("equation.tex", "完成した式（TeX）", 42), ("equation.instruction", "式の指示", 32),
    ("equation.image_path", "式の画像", 24), ("internal", "その他（内部）", 32), ("codes", "コード（種別・左右・判断・出力先）", 30),
)
_KNOWN_KEYS = {key.split(".")[0] for key, _, _ in COLUMNS} | {"kind"}


@dataclass
class ExcelReport:
    path: str
    ids: list[str] = field(default_factory=list)
    split: list[dict[str, Any]] = field(default_factory=list)  # long text: {"id", "field", "length", "parts"}
    stripped: list[dict[str, Any]] = field(default_factory=list)  # {"id", "field", "codes"}

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def _units(text: str) -> int:
    return len(text) + sum(ord(c) > 0xFFFF for c in text)


def _escape(text: str) -> str:
    """Excel reads `_x0041_` in a file as the character A; the escaped form gives the literal text back."""
    return re.sub(r"_(?=x[0-9A-Fa-f]{4}_)", "_x005F_", text)


def _parts(text: str, size: int) -> list[str]:
    """Cut into pieces of at most `size` UTF-16 units (as stored), never inside a character with its marks."""
    out, current, used = [], [], 0
    for cluster in clusters(text):
        need = _units(cluster) + 6 * cluster.count("_")  # room for a possible escape
        if used + need > size and current:
            out.append("".join(current))
            current, used = [], 0
        current.append(cluster)
        used += need
    return out + ["".join(current)]


def _value(row: dict, key: str, meta: dict) -> Any:
    if key == "kind_label":
        return row.get("kind_label") or KIND_LABELS[row["kind"]]
    if key == "chapter":
        return row_chapter(row, meta)
    if key == "side":
        return SIDE_LABELS.get(row.get("side") or "", "")
    if key == "decision":
        return DECISION_LABELS[row["decision"]]
    if key == "where":
        return _EXCEL_WHERE.get(row.get("where") or "", row.get("where"))
    if key == "codes":
        return " / ".join(str(row.get(k) or "-") for k in ("kind", "side", "decision", "where"))
    if key == "internal":
        # Unknown keys are kept here: a fallback copy must not lose anything without a word.
        extra = {k: v for k, v in row.items() if k not in _KNOWN_KEYS and v not in (None, "", [], {})}
        inner = row.get("internal")
        if not extra:
            return inner if isinstance(inner, str) or inner is None else json.dumps(inner, ensure_ascii=False, default=str)
        return json.dumps({"internal": inner, **extra} if inner else extra, ensure_ascii=False, default=str)
    if key.startswith("equation."):
        return (row.get("equation") or {}).get(key.split(".")[1])
    return row.get(key)


def build_xlsx(rows: Iterable[dict], meta: dict, out_path: str | os.PathLike) -> ExcelReport:
    report = ExcelReport(str(out_path))
    ordered = page_order(check_rows(rows), meta)
    mark = "" if is_production(meta) else meta.get("mark") or TEST_MARK
    line = Side(style="thin", color="C4C9D1")
    head_style = {"font": Font(name="Yu Gothic", size=11, bold=True), "fill": PatternFill("solid", fgColor="E7E9ED"),
                  "alignment": Alignment(vertical="center", wrap_text=True), "border": Border(bottom=line, right=line)}
    body_style = {"font": Font(name="Yu Gothic", size=11), "alignment": Alignment(vertical="top", wrap_text=True),
                  "border": Border(bottom=line, right=line)}

    def put(sheet, r: int, c: int, text: str, style: dict) -> None:
        cell = sheet.cell(row=r, column=c)
        if text:
            cell.value = _escape(text)
            cell.data_type = "s"  # openpyxl makes a formula of "=..." and an error value of "#N/A"
        cell.number_format = "@"
        cell.quotePrefix = True
        for name, value in style.items():
            setattr(cell, name, value)

    def set_up(sheet, columns: list[tuple[str, float]], freeze: str, last_row: int) -> None:
        for c, (title, width) in enumerate(columns, 1):
            put(sheet, 1, c, title, head_style)
            sheet.column_dimensions[get_column_letter(c)].width = width
        sheet.row_dimensions[1].height = 32
        sheet.freeze_panes = freeze
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{max(last_row, 1)}"
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.fitToHeight = 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.print_title_rows = "1:1"
        sheet.oddHeader.left.text = "　".join(x for x in (mark, INTERNAL_MARK) if x)
        sheet.oddFooter.center.text = "&P / &N"

    book = Workbook()
    main = book.active
    main.title = "一覧（試験）" if mark else "一覧"
    set_up(main, [(title, width) for _, title, width in COLUMNS], "B2", len(ordered) + 1)
    long_rows: list[tuple[str, str, str, str]] = []
    for r, row in enumerate(ordered, 2):
        for c, (key, title, _) in enumerate(COLUMNS, 1):
            text, removed = clean_text(_value(row, key, meta))
            if removed:
                report.stripped.append({"id": row["id"], "field": key, "codes": removed})
            if _units(_escape(text)) > CELL_LIMIT:
                pieces = _parts(text, CELL_LIMIT - 10)
                long_rows += [(clean_text(row["id"])[0], title, f"{n}/{len(pieces)}", piece) for n, piece in enumerate(pieces, 1)]
                report.split.append({"id": row["id"], "field": key, "length": len(text), "parts": len(pieces)})
                text = _parts(text, 2000)[0] + "\n【長いため、ここで省略しています。全文はシート「長文」にあります。】"
            put(main, r, c, text, body_style)
        report.ids.append(row["id"])
    if long_rows:
        sheet = book.create_sheet("長文")
        set_up(sheet, [("ID", 14), ("列", 16), ("部分", 8), ("本文", 120)], "A2", len(long_rows) + 1)
        for r, values in enumerate(long_rows, 2):
            for c, text in enumerate(values, 1):
                put(sheet, r, c, text, body_style)

    info = book.create_sheet("情報")
    set_up(info, [("項目", 22), ("内容", 80)], "A2", 1)
    info.auto_filter.ref = None
    facts = [("区分", mark or "本番"), ("取り扱い", INTERNAL_MARK), ("書名", meta.get("book")), ("校正", meta.get("proof")),
             ("章", chapter_label(meta.get("chapter_title") or meta.get("chapter"))), ("対応する PDF", meta.get("pdf_name")),
             ("作成日時", created_at(meta).isoformat(timespec="seconds")), ("作成", meta.get("author")), ("件数", len(ordered)),
             *[(f"件数・{label}", sum(row["decision"] == key for row in ordered)) for key, label in DECISION_LABELS.items()],
             ("注意", "すべてのセルは文字列です。計算式や日付として解釈されません。判断の記録の正本はアプリの中にあります。")]
    for r, (name, value) in enumerate([f for f in facts if f[1] not in (None, "")], 2):
        put(info, r, 1, name, body_style)
        put(info, r, 2, clean_text(value)[0], body_style)

    author = clean_text(meta.get("author"))[0]
    title = " ".join(x for x in (meta.get("proof"), "内部一覧", chapter_label(meta.get("chapter_title") or meta.get("chapter"))) if x)
    properties = book.properties
    properties.creator = author
    properties.lastModifiedBy = author
    properties.title = clean_text(f"【{mark}】{title}" if mark else title)[0]
    properties.language = "ja-JP"
    if mark:
        properties.subject = properties.keywords = properties.category = properties.contentStatus = mark
    properties.created = properties.modified = created_at(meta).astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)
    buffer = io.BytesIO()
    book.save(buffer)
    write_new_file(out_path, buffer.getvalue())
    return report
