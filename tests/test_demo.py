"""The synthetic proofs must be what their truth records say; other tests measure against them."""
import cv2
import numpy as np
import pymupdf
import pytest

from efb_proofreader import demo


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    d = tmp_path_factory.mktemp("demo")
    clean = demo.make_clean(d / "clean.pdf")
    scan = demo.make_marked_scan(d / "scan.pdf", d / "clean.pdf", angle_deg=0.8, shift_pt=(6, -4), warp_pt=0.6, lead_sheets=1)
    return d, clean, scan, demo.make_marked_annotated(d / "annotated.pdf", d / "clean.pdf")


def test_clean_is_reproducible_and_complete(made, tmp_path):
    d, clean, *_ = made
    demo.make_clean(tmp_path / "again.pdf")
    assert (tmp_path / "again.pdf").read_bytes() == (d / "clean.pdf").read_bytes()
    with pymupdf.open(d / "clean.pdf") as doc:
        assert len(doc) == 2 and doc[0].trimbox == pymupdf.Rect(demo.TRIM) and doc[0].rect.width == demo.SHEET_W
        assert "実行半径" in doc[0].get_text() and "減光距離" in doc[1].get_text()
    assert clean.folios == [("10", "11"), ("12", "13")]
    assert [ln.text for ln in clean.lines if ln.sheet == 1 and ln.role == "body" and ln.side == "right"] == demo.SHEET1["right"]
    assert {u["text"] for u in clean.underlined} == {"減光距離", "塩霧による見かけの損失"}


def test_word_boxes_hold_the_ink(made):
    d, clean, *_ = made
    with pymupdf.open(d / "clean.pdf") as doc:
        for sheet, side, word in ((1, "left", "実行半径"), (1, "right", "実行半径"), (2, "right", "索具")):
            (box,) = clean.rects(word, sheet, side)
            hit = pymupdf.Rect()  # of single characters, because the reading of a word with ruby stands between them
            for ch in word:
                hit |= next(r for r in doc[sheet - 1].search_for(ch) if (r.x0 > demo.GUTTER) == (side == "right") and pymupdf.Rect(box).contains(r.tl + (r.br - r.tl) / 2))
            assert (hit.x0, hit.x1) == pytest.approx((box[0], box[2]), abs=0.2) and hit.y0 < (box[1] + box[3]) / 2 < hit.y1
    assert clean.rects("実行半径", 1, "left") != clean.rects("実行半径", 1, "right")


def test_duplicate_adds_one_line_to_each_leaf(tmp_path):
    clean = demo.make_clean(tmp_path / "double.pdf", duplicate=True)
    assert sum("実行半径" in ln.text for ln in clean.lines if ln.sheet == 1) == 4


def test_scan_mapping_is_exact_both_ways(made):
    scan = made[2]
    for x, y in ((60, 60), (460, 338), (860, 610)):
        assert scan.to_clean(*scan.to_scan(x, y)) == pytest.approx((x, y), abs=1e-6)
    assert scan.to_scan(460, 338) != pytest.approx((460, 338), abs=1)


def test_scan_shows_print_and_ink_where_it_says(made):
    d, clean, scan, _ = made
    with pymupdf.open(d / "scan.pdf") as doc:
        assert len(doc) == 3 and not any(p.get_text().strip() for p in doc)
        assert (doc[0].rect.width, doc[0].rect.height) == pytest.approx((demo.SCAN_W, demo.SCAN_H), abs=0.01)
        k = demo.SCAN_DPI / 72
        shots = {}
        for p in doc:
            pix = p.get_pixmap(dpi=demo.SCAN_DPI, colorspace=pymupdf.csRGB)
            shots[p.number + 1] = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.stride)[:, :pix.w * 3].reshape(pix.h, pix.w, 3).astype(int)
    red = {n: (a[:, :, 0] - a[:, :, 1:].max(axis=2)) > 60 for n, a in shots.items()}
    assert not red[1].any() and {m.sheet for m in scan.marks} == {2, 3}
    for m in scan.marks:
        near = cv2.dilate(red[m.sheet].astype(np.uint8), np.ones((5, 5), np.uint8))
        on = [near[int(y * k), int(x * k)] for x, y in m.points]
        assert np.mean(on) > 0.95, (m.kind, m.target)
        if m.tip:
            x, y = scan.to_clean(*m.tip)
            r = m.clean_rect
            assert r[0] - 6 < x < r[2] + 6 and r[1] - 3 < y < r[3] + 4
    # a word without ink on it is dark where the mapping puts it, and its surroundings are not
    x0, y0, x1, y1 = clean.rects("校閲照会", 1, "right")[0]
    corners = np.array([scan.to_scan(x, y) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]) * k
    a, b = corners.min(axis=0).astype(int), corners.max(axis=0).astype(int)
    grey = shots[2].max(axis=2)
    assert (grey[a[1]:b[1], a[0]:b[0]] < 110).mean() > 0.1
    assert (grey[b[1] + 6:b[1] + 14, a[0]:b[0]] < 110).mean() < 0.02


def test_scan_without_marks_is_plain(made, tmp_path):
    d = made[0]
    scan = demo.make_marked_scan(tmp_path / "s.pdf", d / "clean.pdf", angle_deg=0, shift_pt=(0, 0), noise=0, red_marks=False)
    assert scan.marks == [] and scan.lead_sheets == 0
    assert scan.to_scan(460, 338) == pytest.approx((demo.SCAN_W / 2, demo.SCAN_H / 2), abs=1e-6)


def test_annotated_copy_has_the_structure_acrobat_writes(made):
    d, clean, _, records = made
    by = {r["key"]: r for r in records}
    assert [r["type"] for r in records] == ["Highlight", "Text", "Caret", "StrikeOut"]
    with pymupdf.open(d / "annotated.pdf") as doc:
        for r in records:
            assert doc.xref_get_key(r["xref"], "NM")[1] == f"demo-{r['key']}"
        assert doc.xref_get_key(by["reply"]["xref"], "IRT")[1] == f"{by['highlight']['xref']} 0 R"
        assert doc.xref_get_key(by["strikeout"]["xref"], "IRT")[1] == f"{by['caret']['xref']} 0 R"
        assert doc.xref_get_key(by["strikeout"]["xref"], "RT")[1] == "/Group"
        annots = {a.xref: (a.info["title"], a.info["content"]) for p in doc for a in p.annots()}
        with pymupdf.open(d / "clean.pdf") as plain:
            assert [p.get_text() for p in doc] == [p.get_text() for p in plain]
    assert annots[by["highlight"]["xref"]] == (demo.AUTHOR, "この表記のままでよいですか。")
    x0, y0, x1, y1 = clean.rects("真夜中", 2, "left")[0]
    r = by["strikeout"]["rect"]
    assert r[0] < x0 + 1 and r[2] > x1 - 1 and r[1] < (y0 + y1) / 2 < r[3]
