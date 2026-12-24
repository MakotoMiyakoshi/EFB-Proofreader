"""Excel copy. All sentences are invented for these tests."""
import json
import re
import zipfile

import openpyxl
import pytest
from efb_proofreader import excel_export as E
from efb_proofreader import word_export as X
from lxml import etree

META = {"workspace": "production", "book": "架空の装置入門", "proof": "再校", "chapter": "ch03", "created": "2030-01-02T03:04:05+09:00"}
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
HEADERS = [title for _, title, _ in E.COLUMNS]


def row(ident, kind="replace", **values):
    return {"id": ident, "kind": kind, "sheet": 1, "side": "left", "printed": "10", "line_no": 1, "current": "丸い箱", "corrected": "四角い箱", "decision": "accepted",
            "where": "pdf+word", **values}


def build(tmp_path, rows, meta=META, name="x.xlsx"):
    path = tmp_path / name
    return E.build_xlsx(rows, meta, path), path


def stored(path, sheet="xl/worksheets/sheet1.xml"):
    """Cells as {reference: stored text}, read without openpyxl; anything but a string fails."""
    with zipfile.ZipFile(path) as z:
        root = etree.fromstring(z.read(sheet))
        shared = z.read("xl/sharedStrings.xml") if "xl/sharedStrings.xml" in z.namelist() else None
    strings = ["".join(t.text or "" for t in si.iter(S + "t")) for si in etree.fromstring(shared)] if shared else []
    assert not list(root.iter(S + "f"))
    out = {}
    for cell in root.iter(S + "c"):
        if len(cell):
            assert cell.get("t") in ("s", "inlineStr"), cell.get("r")
            out[cell.get("r")] = strings[int(cell.find(S + "v").text)] if cell.get("t") == "s" else "".join(t.text or "" for t in cell.iter(S + "t"))
    return out


def decoded(text):
    return re.sub("_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m[1], 16)), text)  # as Excel reads it


def column(key):
    return openpyxl.utils.get_column_letter([k for k, _, _ in E.COLUMNS].index(key) + 1)


HARD = ["=1+1", "+81", "@x", "-x", "007", "1/2", "2030-01-02", "1E5", "TRUE", "#N/A", "'引用", '=HYPERLINK("http://example.invalid")', " 前後 ", "一行目\n二行目\tタブ", "_x0041_", "a_x000D_b_x005F_",
        "µμ−-–１1", "葛\U000e0100と𠮷", "<b>&amp;</b>"]


@pytest.mark.parametrize("text", HARD, ids=range(len(HARD)))
def test_every_cell_is_text(tmp_path, text):
    _, path = build(tmp_path, [row(text.strip() or "x", current=text, corrected=text, reason=text, printed=text)])
    values = stored(path)
    for key in ("current", "corrected", "reason", "printed"):
        assert decoded(values[column(key) + "2"]) == text
    cell = openpyxl.load_workbook(path).worksheets[0][column("current") + "2"]
    assert cell.data_type == "s" and cell.number_format == "@" and cell.quotePrefix


def test_all_rows_with_the_same_ids_whatever_the_decision(tmp_path):
    rows = [row("A2", sheet=2), row("A1", decision="rejected"), row("A3", sheet=3, decision="pending", where=None), row("A4", "query", sheet=4, reply="このままで正しいです。", where="pdf")]
    report, path = build(tmp_path, rows)
    values = stored(path)
    assert report.ids == ["A1", "A2", "A3", "A4"] == [values[f"A{n}"] for n in range(2, 6)]
    assert [values[column("decision") + str(n)] for n in range(2, 6)] == ["却下", "採用", "未判定", "採用"]
    assert values[column("where") + "5"] == "PDFのみ" and column("where") + "4" not in values
    assert values[column("line_no") + "2"] == "1"


def test_equation_internal_and_unknown_keys_are_kept(tmp_path):
    equation = {"number": "3.4", "range": "右辺", "symbol": "E", "tex": r"\frac{a}{b}", "instruction": "直してください。", "image_path": "crop.png"}
    _, path = build(tmp_path, [row("A1", "equation", equation=equation, internal={"確信度": 0.5}, extra="余分な項目")])
    values = stored(path)
    for key, text in equation.items():
        assert values[column("equation." + key) + "2"] == text
    assert json.loads(values[column("internal") + "2"]) == {"internal": {"確信度": 0.5}, "extra": "余分な項目"}


def test_header_filter_wrap_and_widths(tmp_path):
    _, path = build(tmp_path, [row("A1"), row("A2")])
    sheet = openpyxl.load_workbook(path).worksheets[0]
    assert [c.value for c in sheet[1]] == HEADERS
    assert sheet.freeze_panes == "B2" and sheet.auto_filter.ref == f"A1:{openpyxl.utils.get_column_letter(len(HEADERS))}3"
    assert all(c.alignment.wrap_text and c.alignment.vertical == "top" for c in sheet[2])
    assert sheet.column_dimensions[column("current")].width >= 40 and sheet.print_title_rows == "$1:$1"


@pytest.mark.parametrize("text", ["箱" * 32768, "𠮷" * 20000, "あ_x0041_" * 8000, "x" * 100000], ids=["bmp", "surrogates", "escapes", "ascii"])
def test_long_text_is_split_and_nothing_is_lost(tmp_path, text):
    report, path = build(tmp_path, [row("A1", current=text), row("A2")])
    short = stored(path)[column("current") + "2"]
    assert "長文" in short and len(short) < 13000
    values = stored(path, "xl/worksheets/sheet2.xml")
    lines = [n for n in range(2, 50) if f"A{n}" in values]
    assert "".join(decoded(values[f"D{n}"]) for n in lines) == text
    assert all(len(values[f"D{n}"].encode("utf-16-le")) // 2 <= 32767 for n in lines)
    assert values["A2"] == "A1" and values["B2"] == "現行訳" and values["C2"] == f"1/{len(lines)}"
    assert report.split == [{"id": "A1", "field": "current", "length": len(text), "parts": len(lines)}]


def test_text_of_exactly_the_limit_stays_in_its_cell(tmp_path):
    report, path = build(tmp_path, [row("A1", current="箱" * 32767)])
    assert report.split == [] and stored(path)[column("current") + "2"] == "箱" * 32767
    assert openpyxl.load_workbook(path).sheetnames == ["一覧", "情報"]


def test_illegal_characters_are_reported(tmp_path):
    report, path = build(tmp_path, [row("A1", current="丸\x00い\x1f箱\ud800")])
    assert stored(path)[column("current") + "2"] == "丸い箱"
    assert report.stripped == [{"id": "A1", "field": "current", "codes": ["U+0000", "U+001F", "U+D800"]}]


@pytest.mark.parametrize("workspace, marked", [("production", False), ("test", True), (None, True)])
def test_marks_and_properties(tmp_path, workspace, marked):
    _, path = build(tmp_path, [row("A1")], {**META, "workspace": workspace})
    book = openpyxl.load_workbook(path)
    header = book.worksheets[0].oddHeader.left.text
    assert X.INTERNAL_MARK in header
    for text in (header, book.properties.title, book.properties.subject or ""):
        assert (X.TEST_MARK in text) == marked
    assert ("試験" in book.sheetnames[0]) == marked
    assert not book.properties.creator and not book.properties.lastModifiedBy
    _, path = build(tmp_path, [row("A1")], {**META, "author": "見本 太郎"}, "named.xlsx")
    assert openpyxl.load_workbook(path).properties.creator == "見本 太郎"


def test_empty_list(tmp_path):
    report, path = build(tmp_path, [])
    assert report.ids == [] and openpyxl.load_workbook(path).worksheets[0].max_row == 1


def test_refuses_to_overwrite_and_wrong_rows(tmp_path):
    path = tmp_path / "x.xlsx"
    path.write_bytes(b"old")
    with pytest.raises(X.ExportError):
        E.build_xlsx([row("A1")], META, path)
    assert path.read_bytes() == b"old" and [p.name for p in tmp_path.iterdir()] == ["x.xlsx"]
    with pytest.raises(X.ExportError):
        E.build_xlsx([row("A1"), row("A1")], META, tmp_path / "y.xlsx")


def test_report_is_plain_data(tmp_path):
    report, _ = build(tmp_path, [row("A1")])
    assert json.loads(json.dumps(report.to_json()))["ids"] == ["A1"]
