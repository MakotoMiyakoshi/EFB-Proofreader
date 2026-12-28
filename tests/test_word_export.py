"""Word output. All sentences, names and pictures are invented for these tests."""
import io
import re
import struct
import zipfile
import zlib
from datetime import datetime

import pytest
from efb_proofreader import math_omml as M
from efb_proofreader import word_export as X
from lxml import etree

NS = {"w": X.W, "m": M.OMML_NS, "wp": X.WP, "a": X.A, "r": X.R}
W = f"{{{X.W}}}"
META = {"workspace": "production", "book": "架空の装置入門", "proof": "再校", "chapter": "ch03", "pdf_name": "見本.pdf", "created": "2030-01-02T03:04:05+09:00"}
SECRETS = {"reason": "SECRETREASON", "english": "SECRETENGLISH", "priority": "SECRETPRIORITY", "internal": {"確信度": "SECRETCONFIDENCE", "作成元": "SECRETSOURCE"},
           "comment": "SECRETUNKNOWNKEY"}


def row(ident, kind="replace", **values):
    base = {"id": ident, "kind": kind, "sheet": 1, "side": "left", "printed": "10", "line_no": 1, "current": "丸い箱", "corrected": "四角い箱", "decision": "accepted",
            "where": "pdf+word", **SECRETS}
    return {**base, **values}


def equation(**values):
    return {"number": "3.4", "range": "右辺", "symbol": "$E$", "tex": r"\mathbf{F}=q\mathbf{E}", "instruction": r"$E$ を太字にしてください。", "image_path": None, **values}


def png(path, comment=b""):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    head = struct.pack(">IIBBBBB", 60, 20, 8, 0, 0, 0, 0)
    body = zlib.compress(b"".join(b"\0" + bytes([200] * 60) for _ in range(20)))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + (chunk(b"tEXt", b"Comment\0" + comment) if comment else b"") + chunk(b"IDAT", body) + chunk(b"IEND", b""))
    return str(path)


def parts(path):
    with zipfile.ZipFile(path) as z:
        assert z.testzip() is None
        return {n: z.read(n) for n in z.namelist()}


def body(path):
    return etree.fromstring(parts(path)["word/document.xml"])


def words(node):
    return "".join(t.text or "" for t in node.iter(W + "t"))


def cells(path):
    return [[words(c) for c in r.findall("w:tc", NS)] for r in body(path).iter(W + "tr")]


def submit(tmp_path, rows, meta=META, name="s.docx", **options):
    path = tmp_path / name
    return X.build_submission(rows, meta, path, **options), path


# ---- what may and may not reach the publisher


def test_nothing_internal_reaches_the_submission(tmp_path):
    crop = png(tmp_path / "SECRETFILENAME.png", b"SECRETMETADATA")
    rows = [row("A1"), row("A2", "delete", corrected=""), row("A3", "insert", current="", before="係の人が", after="水を入れます"),
            row("A4", "equation", current="", corrected="", equation=equation(secret="SECRETEQUATIONKEY")),
            row("A5", "equation", current="", corrected="", equation=equation(tex=r"\nosuchcommand x", image_path=crop)),
            row("A6", "query", reply="このままで正しいです。", corrected=""), row("A7", "reply", current="", corrected="", reply="現状のままにしてください。"),
            row("A8", "index", corrected="箱（はこ）"),
            row("N1", decision="rejected", corrected="SECRETREJECTED"), row("N2", decision="held", corrected="SECRETHELD"),
            row("N3", decision="pending", corrected="SECRETPENDING"), row("N4", where="pdf", corrected="SECRETPDFONLY"), row("N5", "query", reply="", current="SECRETNOREPLY")]
    for paper in ("Letter", "A4"):
        for workspace in ("production", "test"):
            report, path = submit(tmp_path, rows, {**META, "workspace": workspace}, f"{paper}{workspace}.docx", paper=paper)
            assert report.ids == [f"A{n}" for n in range(1, 9)]
            assert {e["id"] for e in report.excluded} == {"N1", "N2", "N3", "N4", "N5"} and all(e["reason"] for e in report.excluded)
            files = parts(path)
            assert "docProps/core.xml" in files and any(n.startswith("word/media/") for n in files)
            for name, data in files.items():
                assert b"SECRET" not in data and "SECRET" not in name, name
                if name.endswith((".xml", ".rels")):
                    root = etree.fromstring(data)
                    flat = "".join(root.itertext()) + "".join(v for n in root.iter() for v in n.attrib.values())  # also when split into runs
                    assert "SECRET" not in flat and str(tmp_path.name) not in flat, name
                    assert "N1" not in words(root) and "nosuchcommand" not in "".join(root.xpath("//@*"))
            assert b"SECRET" not in path.read_bytes()


def test_internal_table_shows_everything(tmp_path):
    path = tmp_path / "i.docx"
    report = X.build_internal([row("A1"), row("A2", decision="rejected"), row("A3", decision="pending", where=None)], META, path)
    text = words(body(path))
    assert report.ids == ["A1", "A2", "A3"] and report.excluded == []
    for expected in ("SECRETREASON", "SECRETENGLISH", "SECRETCONFIDENCE", "SECRETSOURCE", "採用", "却下", "未判定", "10 頁（左）"):
        assert expected in text
    assert X.INTERNAL_MARK in words(etree.fromstring(parts(path)["word/header1.xml"]))
    assert cells(path)[0] == ["ID・位置", "原文（英）", "現行訳", "提案", "根拠", "判断"]


def test_author_is_empty_unless_given(tmp_path):
    _, path = submit(tmp_path, [row("A1")])
    core = etree.fromstring(parts(path)["docProps/core.xml"])
    names = {etree.QName(n).localname: n.text or "" for n in core}
    assert names.get("creator", "") == "" and names.get("lastModifiedBy", "") == "" and names["language"] == "ja-JP"
    assert "作成：" not in words(body(path))
    assert "docProps/app.xml" not in parts(path)
    _, path = submit(tmp_path, [row("A1")], {**META, "author": "見本 太郎"}, "named.docx")
    assert "見本 太郎" in parts(path)["docProps/core.xml"].decode() and "作成：見本 太郎" in words(body(path))


@pytest.mark.parametrize("workspace, marked", [("production", False), ("test", True), ("demo", True), (None, True), ("Production ", True)])
def test_everything_but_production_is_marked(tmp_path, workspace, marked):
    _, path = submit(tmp_path, [row("A1")], {**META, "workspace": workspace})
    files = parts(path)
    assert (X.TEST_MARK in words(etree.fromstring(files["word/header1.xml"]))) == marked
    assert (X.TEST_MARK in files["docProps/core.xml"].decode()) == marked


def test_full_version_includes_the_items_of_the_pdf(tmp_path):
    rows = [row("A1", where="pdf"), row("A2", where="word_only")]
    assert submit(tmp_path, rows)[0].ids == ["A2"]
    assert submit(tmp_path, rows, name="f.docx", full=True)[0].ids == ["A1", "A2"]
    report, path = submit(tmp_path, rows, {**META, "full": True}, "g.docx")
    assert report.ids == ["A1", "A2"] and "この一覧だけで" in words(body(path))
    assert [r[-1] for r in cells(path)] == ["適用", "PDF併記", "別紙のみ"]


@pytest.mark.parametrize("changes, excluded", [
    ({"corrected": ""}, True), ({"corrected": "丸い箱"}, True), ({"line_no": None}, True), ({"line_no": None, "landmark": "図の直後"}, False),
    ({"sheet": None, "printed": None}, True), ({"side": ""}, False), ({"side": None, "printed": None}, False)])
def test_incomplete_rows_stay_out_with_a_reason(tmp_path, changes, excluded):
    report, _ = submit(tmp_path, [row("A1", **changes)])
    assert bool(report.excluded) == excluded and bool(report.ids) != excluded


# ---- wording


def test_columns_and_changed_part(tmp_path):
    _, path = submit(tmp_path, [row("A1", current="棚に丸い箱を置く", corrected="棚に四角い箱を置く", before="係の人が", after="ことにする", side="right", line_no=7)])
    head, line = cells(path)
    assert head == ["ID・種別", "位置", "現行", "訂正後", "適用"]
    assert "A1" in line[0] and "置換" in line[0] and "10 頁（右）" in line[1] and "7 行目" in line[1]
    assert "係の人が棚に丸い箱を置くことにする" in line[2] and "係の人が棚に四角い箱を置くことにする" in line[3]
    styles = {}
    for run in body(path).iter(W + "r"):
        name = run.find("w:rPr/w:rStyle", NS)
        if name is not None:
            styles.setdefault(name.get(W + "val"), []).append(words(run))
    changed = [text for texts in styles.values() for text in texts]
    assert "丸" in changed and "四角" in changed


HARD = ["=1+1", "10 µV と 10 μV", "-5 と −5 と –5", "１０ｃｍと10 cm", "10⁻³ m²", "葛\U000e0100城と𠮷野", "e\u0301 が\u3099", "<w:t>箱</w:t> & \"紙\"", "{ PAGE } «MERGEFIELD x»", "&amp; &#65; _x0041_ \\u0041",
        " 前後に空白 ", "全角　空白\u00a0改行なし", "“箱”と‘紙’……――", "一行目\n二行目\tタブ", "👩\u200d🔬", "あ" * 6000, "A" * 300 + " " + "b" * 300]


@pytest.mark.parametrize("text", HARD, ids=range(len(HARD)))
def test_text_survives(tmp_path, text):
    path = tmp_path / "t.docx"
    X.build_submission([row("A1", current="もとの文", corrected=text), row("A2", current=text, corrected="あとの文"), row("A3", "query", reply=text)], META, path)
    root = body(path)
    for t in root.iter(W + "t"):
        if t.text != (t.text or "").strip():
            assert t.get("{http://www.w3.org/XML/1998/namespace}space") == "preserve"
    assert not list(root.iter(W + "fldSimple", W + "instrText"))
    found = []
    for cell in root.iter(W + "tc"):
        first = cell.find("w:p", NS)
        found.append("".join({W + "br": "\n", W + "tab": "\t"}.get(n.tag, n.text or "") for n in first.iter(W + "t", W + "br", W + "tab")))
    assert found.count(text) == 3


def test_illegal_characters_are_removed_and_reported(tmp_path):
    report, path = submit(tmp_path, [row("A1", corrected="四角\x00い\x0b箱\ud800です\ufffe")])
    assert "四角い箱です" in cells(path)[1][3]
    assert report.stripped == [{"id": "A1", "field": "corrected", "codes": ["U+0000", "U+000B", "U+D800", "U+FFFE"]}]


def test_lookalike_characters_are_explained(tmp_path):
    _, path = submit(tmp_path, [row("A1", current="10 µV、-5 度", corrected="10 μV、−5 度"), row("A2", current="長い箱", corrected="重い箱")])
    lines = cells(path)
    for code in ("U+00B5", "U+03BC", "U+002D", "U+2212"):
        assert code in lines[1][3]
    assert "U+" not in lines[2][3]


# ---- equations


def test_equation_is_editable_and_complete(tmp_path):
    tex = r"\Phi=\frac{1}{4\pi}\int_V\frac{\rho}{r}\,dV\tag{3.4}"
    report, path = submit(tmp_path, [row("A1", "equation", current="", corrected="", equation=equation(tex=tex))])
    assert report.equations == {"omml": 1, "image": 0, "text": 0} and not report.failures
    root = body(path)
    formula = root.find(".//m:oMathPara/m:oMath", NS)
    assert M.omml_sequence(formula) == M.omml_sequence(M.tex_to_omml(tex))
    text = words(root)
    for expected in ("式番号：", "(3.4)", "範囲：", "右辺", "訂正する記号：", "指示：", "を太字にしてください。"):
        assert expected in text
    first = list(root.iter(W + "tr"))[1]
    assert first.find(".//w:keepNext", NS) is not None  # the formula stays with its row


def test_equation_with_only_a_place_and_an_instruction(tmp_path):
    same = "分母を c に直してください。"
    rows = [row("A1", "equation", current="", corrected=same, line_no=None, landmark="式 (5.2) の右辺", equation=equation(number="式 (5.2) の右辺", range="", symbol="", instruction=same)),
            row("A2", "equation", current="a=b", corrected=same, line_no=None, landmark="5.3", equation=equation(number="5.3", range="", symbol="", tex="", instruction=same)),
            row("A3", "equation", current="a=b", corrected="a=c", sheet=2, equation=equation(number="", range="", symbol="", instruction=""))]
    report, path = submit(tmp_path, rows)
    assert report.ids == ["A1", "A2", "A3"]
    lines = [r for r in cells(path) if len(r) == 5][1:]
    assert lines[0][2:4] == ["式番号：式 (5.2) の右辺", "指示：" + same]  # no invented insertion, no sentence printed twice
    assert lines[1][2:4] == ["式番号：(5.3)a=b", "指示：" + same]
    assert lines[2][2:4] == ["a=b", "a=c"]


def test_equation_falls_back_to_the_picture_and_says_so(tmp_path):
    crop = png(tmp_path / "crop.png")
    rows = [row("A1", "equation", current="", corrected="", equation=equation(tex=r"\nosuchcommand x", image_path=crop)),
            row("A2", "equation", current="", corrected="", equation=equation(tex=r"\nosuchcommand x", image_path=str(tmp_path / "gone.png")))]
    report, path = submit(tmp_path, rows)
    assert report.equations == {"omml": 0, "image": 1, "text": 1}
    assert [f["id"] for f in report.failures] == ["A1", "A2"] and "\\nosuchcommand" in report.failures[0]["message"]
    assert {w["id"] for w in report.warnings} == {"A2"}
    text = words(body(path))
    assert "編集できる数式にできないため" in text and "画像もありません" in text and r"\nosuchcommand x" in text
    assert len(body(path).findall(".//a:blip", NS)) == 1
    X.build_internal(rows, META, tmp_path / "i.docx")
    assert "対応していません" in words(body(tmp_path / "i.docx"))


# ---- the package


def test_tables_repeat_the_header_and_do_not_split_rows(tmp_path):
    rows = [row(f"L{n:02d}", line_no=n, corrected=f"{n} 番の箱") for n in range(40)] + [row("LONG", line_no=99, corrected="長い文です。" * 400)]
    _, path = submit(tmp_path, rows)
    table = body(path).find(".//w:tbl", NS)
    lines = table.findall("w:tr", NS)
    assert [r.find("w:trPr/w:tblHeader", NS) is not None for r in lines] == [True] + [False] * 41
    split = [words(r.find("w:tc", NS)) for r in lines if r.find("w:trPr/w:cantSplit", NS) is None]
    assert len(split) == 1 and split[0].startswith("LONG")  # taller than a page; Word would drop the header otherwise
    heading = table.getprevious()
    assert heading.find("w:pPr/w:pStyle", NS).get(W + "val") == "Heading2"


def test_page_fonts_language_and_word_version(tmp_path):
    _, letter = submit(tmp_path, [row("A1")])
    _, a4 = submit(tmp_path, [row("A1")], name="a4.docx", paper="A4")
    X.build_internal([row("A1")], META, tmp_path / "i.docx")
    size = lambda p: tuple(body(p).find(".//w:sectPr/w:pgSz", NS).get(W + k) for k in ("w", "h"))  # noqa: E731
    assert size(letter) == ("12240", "15840") and size(a4) == ("11906", "16838") and size(tmp_path / "i.docx") == ("15840", "12240")
    files = parts(letter)
    settings = etree.fromstring(files["word/settings.xml"])
    assert [s.get(W + "val") for s in settings.iter(W + "compatSetting") if s.get(W + "name") == "compatibilityMode"] == ["15"]
    styles = etree.fromstring(files["word/styles.xml"])
    assert {f.get(W + "eastAsia") for f in styles.iter(W + "rFonts")} == {"Yu Mincho", "Yu Gothic"}
    assert {f.get(W + "eastAsia") for f in styles.iter(W + "lang")} == {"ja-JP"}
    for name in files:
        if name.endswith(".xml"):
            assert all(int(n.get(W + "val")) >= 20 for n in etree.fromstring(files[name]).iter(W + "sz", W + "szCs")), name  # half points
    footer = etree.fromstring(files["word/footer1.xml"])
    code = "".join(footer.xpath("//w:instrText/text() | //w:fldSimple/@w:instr", namespaces=NS))
    assert re.search(r"\bPAGE\b", code) and re.search(r"\bNUMPAGES\b", code)


def test_python_docx_can_read_it(tmp_path):
    docx = pytest.importorskip("docx")
    _, path = submit(tmp_path, [row("A1"), row("A2", "equation", current="", corrected="", equation=equation())])
    document = docx.Document(io.BytesIO(path.read_bytes()))
    assert len(document.tables) == 1 and "四角い箱" in document.tables[0].cell(1, 3).text


def test_page_order_and_chapters(tmp_path):
    rows = [row("B1", chapter="ch04"), row("A3", sheet=2), row("A2", side="right"), row("A1", line_no=9), row("A0", line_no=2), row("AZ", sheet=1, line_no=None, landmark="図の直後")]
    report, path = submit(tmp_path, [{**r, "chapter": r.get("chapter", "ch03")} for r in rows])
    assert report.ids == ["B1", "A0", "A1", "AZ", "A2", "A3"]
    assert "第3章" in words(body(path)) and "第4章" in words(body(path))


def test_empty_list(tmp_path):
    report, path = submit(tmp_path, [])
    assert report.ids == [] and "提出する訂正と回答はありません。" in words(body(path))


def test_never_overwrites_and_leaves_no_temporary_file(tmp_path):
    path = tmp_path / "s.docx"
    path.write_bytes(b"old")
    with pytest.raises(X.ExportError):
        X.build_submission([row("A1")], META, path)
    assert path.read_bytes() == b"old" and [p.name for p in tmp_path.iterdir()] == ["s.docx"]
    with pytest.raises(X.ExportError):
        X.build_submission([row("A1")], META, tmp_path / "missing" / "s.docx")


@pytest.mark.parametrize("rows", [[row("A1"), row("A1")], [row("")], [row("A1", kind="other")], [row("A1", decision="ok")], [row("A1", where="mail")], [row("A1", side="up")]])
def test_wrong_input_is_refused(tmp_path, rows):
    with pytest.raises(X.ExportError):
        submit(tmp_path, rows)
    assert list(tmp_path.iterdir()) == []


def test_rows_and_meta_are_not_changed_and_report_is_plain(tmp_path):
    import copy
    import json
    rows = [row("A1"), row("A2", "equation", current="", corrected="", equation=equation())]
    before, meta = copy.deepcopy(rows), {**META, "created": datetime(2030, 1, 2)}
    report, path = submit(tmp_path, rows, meta)
    assert rows == before and "2030-01-02" in words(body(path))
    assert json.loads(json.dumps(report.to_json()))["ids"] == ["A1", "A2"]


def test_underlining_is_an_instruction_and_not_a_change(tmp_path):
    r, out = submit(tmp_path, [row("U1", "underline", current="強調する語", corrected="")])
    assert r.ids == ["U1"] and not r.excluded
    text = words(body(out))
    assert text.count("強調する語") >= 2 and "〔下線を引く〕" in text and "〔削除〕" not in text


def test_the_appendix_has_its_own_name():
    from efb_proofreader.outputs import _short
    assert X.chapter_label("appendix") == "付録" and X.chapter_label("ch11") == "第11章"
    assert _short("appendix-M001") == "M001" and _short("ch07-M001") == "M001" and _short("T07-001") == "T07-001"
