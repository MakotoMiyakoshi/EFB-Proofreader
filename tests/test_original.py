"""The checked English text: read from a Word file, placed on the pages of a scan, never as markup."""
import zipfile

import pymupdf
import pytest

from efb_proofreader import cli, config, original

W, M = original.W[1:-1], original.M[1:-1]
FIRST = "Alpha rhythms were measured with nine electrodes placed over a wooden sphere in this invented report."
SECOND = "The second paragraph speaks about garden snails and their quiet walk across seventeen stones."


def p(style, inner):
    return f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr>{inner}</w:p>'


def r(text, props=""):
    return f'<w:r><w:rPr>{props}</w:rPr><w:t xml:space="preserve">{text}</w:t></w:r>'


def word(path, body, comments=""):
    ns = f'xmlns:w="{W}" xmlns:m="{M}"'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", f"<w:document {ns}><w:body>{body}</w:body></w:document>")
        z.writestr("word/footnotes.xml", f'<w:footnotes {ns}><w:footnote w:type="separator" w:id="-1"/><w:footnote w:id="1"><w:p>{r(" 訳注: a remark")}</w:p></w:footnote></w:footnotes>')
        z.writestr("word/comments.xml", f"<w:comments {ns}>{comments}</w:comments>")
    return path


def comment(n, *lines):
    return f'<w:comment w:id="{n}">' + "".join(f"<w:p>{r(x)}</w:p>" for x in lines) + "</w:comment>"


@pytest.fixture
def book(tmp_path):
    frac = "<m:oMath><m:f><m:num><m:r><m:t>a</m:t></m:r></m:num><m:den><m:r><m:t>12</m:t></m:r></m:den></m:f></m:oMath>"
    body = (p("Heading1", r("1 Invented Things [orig. p. 1]"))
            + p("EFBBody", '<w:commentRangeStart w:id="0"/><w:commentRangeStart w:id="1"/>' + r(FIRST) + '<w:commentRangeEnd w:id="0"/><w:commentRangeEnd w:id="1"/>')
            + p("EFBEquation", frac) + p("EFBBody", r(SECOND) + r("&lt;b&gt;x&lt;/b&gt;", "<w:i/>") + '<w:r><w:footnoteReference w:id="1"/></w:r>')
            + p("Heading1", r("Appendix B Other Things [orig. p. 9]")) + p("EFBBody", r("Nothing here.")))
    path = word(tmp_path / "text.docx", body, comment(0, "原著者の訂正を反映", "旧: ten electrodes", "新: nine electrodes", "出典: nobody") + comment(1, "訳者の採否を反映(2000-01-01)", "旧: metal sphere → 新: wooden sphere", "理由: none"))
    doc = pymupdf.open()
    for text in (FIRST, SECOND):
        page = doc.new_page(width=430, height=665)
        page.insert_textbox((50, 100, 380, 300), text, fontsize=11)
    doc.save(tmp_path / "scan.pdf")
    return path, tmp_path / "scan.pdf"


def test_reading_keeps_text_notes_and_formulas(book):
    d = original.read(book[0])
    assert list(d) == ["ch01", "app-B"]
    head, first, eq, second = d["ch01"]
    assert original.plain(head["body"]) == "1 Invented Things" and head["page"] == "1"
    assert [n["kind"] for n in first["notes"]] == ["update", "decided"]
    assert [n[1] for n in first["body"] if 0 in n[-1]] == ["nine electrodes"] and [n[1] for n in first["body"] if 1 in n[-1]] == ["wooden sphere"] and original.plain(first["body"]) == FIRST
    assert eq["body"][0][1][1][0][0] == "mfrac"
    assert second["body"][-2][:3] == ["t", "<b>x</b>", "i"] and second["body"][-1] == ["f", "1", [0]]
    assert second["notes"] == [{"kind": "foot", "text": "a remark"}] and original.plain(second["body"]) == SECOND + "<b>x</b>"


def test_every_paragraph_finds_its_page(book):
    _, first, eq, second = original.chapter(book[0], "ch01", book[1], 1, 2)
    assert [x["sheet"] for x in first["parts"]] == [1] and [x["sheet"] for x in second["parts"]] == [2]
    assert 95 < first["parts"][0]["rect"][1] < 115 and eq["parts"] == [] and eq["at"] == 1


def test_an_unusable_file_is_refused_and_nothing_is_replaced(book, tmp_path):
    root = tmp_path / "data"
    ws = config.load(root, "test")
    assert cli.main(["--data", str(root), "--workspace", "test", "original", str(book[0])]) == 0
    before = ws.original.read_bytes()
    bad = tmp_path / "bad.docx"
    bad.write_bytes(b"no word file")
    assert cli.main(["--data", str(root), "--workspace", "test", "original", str(bad)]) == 2
    assert ws.original.read_bytes() == before and not config.load(root, "production").original.exists()
