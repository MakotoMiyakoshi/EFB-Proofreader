"""The verifier has to notice every kind of damage. Each test breaks a good output in one way."""

from __future__ import annotations

import re
import shutil

import pymupdf
import pytest

from efb_proofreader import pdf_verify as V
from efb_proofreader import pdf_export as E

from test_pdf_export import NOW, by_name, good, scan, vector  # noqa: F401


def broken(good_file, tmp_path, change):
    """Copy of a good output, changed by change(doc) and saved as another incremental update."""
    path = tmp_path / "broken.pdf"
    shutil.copyfile(good_file, path)
    doc = pymupdf.open(path)
    change(doc)
    doc.save(str(path), incremental=True, encryption=pymupdf.PDF_ENCRYPT_KEEP)
    doc.close()
    return path


def xref(path, name):
    return by_name(path)[name]["_xref"]


def drop(doc, sheet, number):
    kind, value = doc.xref_get_key(doc.page_xref(sheet), "Annots")
    holder = int(value.split()[0]) if kind == "xref" else None
    text = doc.xref_object(holder, compressed=True) if holder else value
    text = text.replace(f"{number} 0 R", "", 1)
    if holder:
        doc.update_object(holder, text)
    else:
        doc.xref_set_key(doc.page_xref(sheet), "Annots", text)


def append(doc, sheet, number):
    kind, value = doc.xref_get_key(doc.page_xref(sheet), "Annots")
    if kind == "xref":
        holder = int(value.split()[0])
        doc.update_object(holder, doc.xref_object(holder, compressed=True).strip()[:-1] + f" {number} 0 R]")
    else:
        items = value.strip()[1:-1] if kind == "array" else ""
        doc.xref_set_key(doc.page_xref(sheet), "Annots", f"[{items} {number} 0 R]")


def old(path, subtype):
    return next(d["_xref"] for n, d in by_name(path).items() if d["Subtype"] == subtype and not (n or "").startswith("EFBP-"))


def shift_quads(doc, number, dx):
    q = [float(v) for v in doc.xref_get_key(number, "QuadPoints")[1].strip("[]").split()]
    doc.xref_set_key(number, "QuadPoints", "[" + " ".join(str(v + dx * (i % 2 == 0)) for i, v in enumerate(q)) + "]")


def test_good_output_passes_every_check(good):
    src, out, ops, _ = good
    r = V.verify(src, out, ops, style={"author": "試験者"})
    assert r.ok, r.failures()
    assert [c.key for c in r.checks] == list(V.LABELS)
    n = {c.key: c.numbers for c in r.checks}
    assert n["old_annotations"]["kinds"] == {"Highlight": 1, "Text": 1, "StrikeOut": 1, "Caret": 1, "Popup": n["old_annotations"]["kinds"].get("Popup", 0),
                                             "Link": 2, "Widget": 1} or n["old_annotations"]["compared"] >= 7
    assert n["links"]["links"] == 2 and n["forms"]["fields"] == 1 and n["outline"]["entries"] == 2
    assert n["positions"]["worst_pt"] <= 0.5 and n["raster_shown"]["outside"] == 0


# name: (what is done to the output, checks that must fail)
DAMAGE = {
    "old annotation deleted": (lambda d, p: drop(d, 0, old(p, "Highlight")), {"old_annotations"}),
    "old contents changed": (lambda d, p: d.xref_set_key(old(p, "Highlight"), "Contents", "(x)"), {"old_annotations", "objects"}),
    "old author changed": (lambda d, p: d.xref_set_key(old(p, "Text"), "T", "(x)"), {"old_annotations", "objects"}),
    "old quad moved": (lambda d, p: shift_quads(d, old(p, "Highlight"), 10), {"old_annotations", "objects"}),
    "old reply relation removed": (lambda d, p: d.xref_set_key(old(p, "StrikeOut"), "IRT", "null"), {"old_annotations", "objects"}),
    "old appearance replaced": (lambda d, p: d.xref_set_key(old(p, "Highlight"), "AP", "null"), {"old_appearance", "objects"}),
    "new quad moved by one character": (lambda d, p: shift_quads(d, xref(p, "EFBP-A1-strike"), 10), {"positions"}),
    "new annotation dropped": (lambda d, p: drop(d, 1, xref(p, "EFBP-B2-strike")), {"expected"}),
    "new annotation twice": (lambda d, p: append(d, 0, xref(p, "EFBP-A2-strike")), {"expected"}),
    "new annotation on another sheet": (lambda d, p: (drop(d, 0, xref(p, "EFBP-A5-frame")), append(d, 2, xref(p, "EFBP-A5-frame"))), {"expected"}),
    "unknown annotation added": (lambda d, p: d[1].add_text_annot((60, 60), "?"), {"expected"}),
    "new wording changed": (lambda d, p: d.xref_set_key(xref(p, "EFBP-A1-caret"), "Contents", "(x)"), {"contents"}),
    "new annotation not printed": (lambda d, p: d.xref_set_key(xref(p, "EFBP-A1-strike"), "F", "0"), {"contents"}),
    "replacement pair broken": (lambda d, p: d.xref_set_key(xref(p, "EFBP-A1-strike"), "IRT", "null"), {"relations"}),
    "note of another item": (lambda d, p: d.xref_set_key(xref(p, "EFBP-A1-note"), "Contents", "(x)"), {"notes"}),
    "link target changed": (lambda d, p: d.xref_set_key(next(k["xref"] for k in d[0].get_links() if k["kind"] == pymupdf.LINK_URI), "A/URI", "(https://example.invalid/b)"), {"links", "objects"}),
    "outline changed": (lambda d, p: d.set_toc([[1, "他", 1]]), {"outline"}),
    "form value changed": (lambda d, p: d.xref_set_key(next(d[0].widgets()).xref, "V", "(z)"), {"forms", "objects"}),
    "page turned": (lambda d, p: d[1].set_rotation(180), {"pages", "objects"}),
    "page text changed": (lambda d, p: d[1].insert_text((300, 40), "extra"), {"text", "objects"}),
}


@pytest.mark.parametrize("name", DAMAGE)
def test_damage_is_found(good, tmp_path, name):
    src, out, ops, _ = good
    change, keys = DAMAGE[name]
    path = broken(out, tmp_path, lambda d: change(d, out))
    r = V.verify(src, path, ops, style={"author": "試験者"}, raster=False)
    failed = {c.key for c in r.checks if c.status == "fail"}
    assert keys <= failed, (failed, r.failures())
    assert not r.ok


def test_strike_drawn_beside_its_word_is_found(good, tmp_path):
    """The dictionary is right, only the picture on paper is wrong."""
    src, out, ops, _ = good
    number = xref(out, "EFBP-A1-strike")

    def change(doc):
        form = int(doc.xref_get_key(number, "AP/N")[1].split()[0])
        rect = [float(v) for v in doc.xref_get_key(number, "Rect")[1].strip("[]").split()]
        data = doc.xref_stream(form).decode()
        moved = re.sub(r"(-?[\d.]+) (-?[\d.]+) ([ml])\b", lambda m: f"{float(m[1]) + 10:.3f} {m[2]} {m[3]}", data)
        doc.update_stream(form, moved.encode())
        for x, key in ((form, "BBox"), (number, "Rect")):
            doc.xref_set_key(x, key, f"[{rect[0]} {rect[1]} {rect[2] + 10} {rect[3]}]")
    r = V.verify(src, broken(out, tmp_path, change), ops, style={"author": "試験者"}, raster=False)
    assert r.status("positions") == "fail"


def test_repainted_page_image_is_found(scan, tmp_path):  # noqa: F811
    src, pages = scan
    ops = [E.AnnotOp("P", "delete", 1, [pages[0].word(3, 4, 2)])]
    out = tmp_path / "o.pdf"
    E.build(src, out, ops, None, None, now=NOW, verify=False)
    assert V.verify(src, out, ops).ok

    def repaint(doc):
        number = doc[1].get_images()[0][0]
        pix = pymupdf.Pixmap(doc, number)
        pix.set_rect(pymupdf.IRect(300, 300, 320, 310), (0, 0, 0))
        doc.update_stream(number, pix.tobytes("jpeg"), compress=0)
    r = V.verify(src, broken(out, tmp_path, repaint), ops)
    failed = {c.key for c in r.checks if c.status == "fail"}
    assert {"images", "objects", "raster_hidden", "raster_shown"} <= failed


def test_paint_outside_the_marks_is_found(good, tmp_path):
    """An annotation that also draws somewhere else must not hide behind its rectangle."""
    src, out, ops, _ = good
    number = xref(out, "EFBP-A2-strike")

    def change(doc):
        form = int(doc.xref_get_key(number, "AP/N")[1].split()[0])
        rect = [float(v) for v in doc.xref_get_key(number, "Rect")[1].strip("[]").split()]
        doc.update_stream(form, doc.xref_stream(form) + f"0 g {rect[0]} {rect[1] + 40} 20 6 re f\n".encode())
        for x, key in ((form, "BBox"), (number, "Rect")):
            doc.xref_set_key(x, key, f"[{rect[0]} {rect[1]} {rect[2] + 40} {rect[3] + 60}]")
    r = V.verify(src, broken(out, tmp_path, change), ops, style={"author": "試験者"})
    assert r.status("raster_shown") == "fail"


def test_source_bytes_must_come_first(good, tmp_path):
    src, out, ops, _ = good
    doc = pymupdf.open(out)
    doc.save(tmp_path / "full.pdf", garbage=0)
    r = V.verify(src, tmp_path / "full.pdf", ops, style={"author": "試験者"}, raster=False)
    assert r.status("prefix") == "fail"


def test_unreadable_output_is_a_failure_not_an_exception(good, tmp_path):
    (tmp_path / "x.pdf").write_bytes(b"not a pdf")
    r = V.verify(good[0], tmp_path / "x.pdf", good[2])
    assert not r.ok and r.status("prefix") == "fail" and r.status("text") == "not_run"


def test_skipped_checks_do_not_count_as_passed(good):
    r = V.verify(good[0], good[1], good[2], style={"author": "試験者"}, raster=False)
    assert r.status("raster_hidden") == "not_run" and not r.ok


@pytest.mark.parametrize("text,value", [
    (rb"<</A(a\(b\)\\\101)/B[1 -2.5 3 0 R null true]/C#20D<FEFF3042>>>", {"A": b"a(b)\\A", "B": [1, -2.5, V.Ref(3), None, True], "C D": b"\xfe\xff\x30\x42"}),
    (rb"[/Name(line\
end)<</X/Y>>]", ["Name", b"lineend", {"X": "Y"}]),
])
def test_object_parser(text, value):
    assert V.parse(text) == value
