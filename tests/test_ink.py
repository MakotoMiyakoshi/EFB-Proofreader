"""Handwriting on synthetic scans, and annotations written by PyMuPDF. The text is random characters."""

from __future__ import annotations

import cv2
import numpy as np
import pymupdf
import pytest

from efb_proofreader import ink
from efb_proofreader import registration as R
from test_registration import H, W, Truth, clean_pdf, image_pdf, pen, render, scan_image, text_lines

RED, PENCIL = (225, 40, 50), (150, 150, 155)


@pytest.fixture(scope="module")
def clean(tmp_path_factory):
    return clean_pdf(tmp_path_factory.mktemp("ink") / "clean.pdf", [{"text": text_lines(21)}])


@pytest.fixture(scope="module")
def paper(clean):
    """The untouched scan and its mapping."""
    t = Truth()
    return scan_image(render(clean, 1), t), t


def marks_of(tmp_path, clean, paper, draw, bilevel=False):
    """Draw on a copy of the scan (points given on the clean sheet) and detect."""
    img, t = paper
    img = img.copy()
    draw(lambda pts, colour=RED, width=1.2: pen(img, t(pts), colour, width))
    if bilevel:
        img = np.where(img.min(2, keepdims=True) < 150, 0, 255).astype(np.uint8).repeat(3, 2)
    path = image_pdf(tmp_path / "s.pdf", [img], bilevel=bilevel)
    reg = R.register_sheet(path, 1, clean, 1)
    assert reg.ok
    return ink.detect_marks(path, 1, clean, 1, reg), t


def test_crossed_out_leaf(tmp_path, clean, paper):
    got, t = marks_of(tmp_path, clean, paper, lambda line: line([[40, 300], [120, 170], [205, 45]]))
    assert [(m.kind, m.side, m.colour) for m in got] == [("crossed_out", "left", "red")]


def test_untouched_scan_has_no_marks(tmp_path, clean, paper):
    assert marks_of(tmp_path, clean, paper, lambda line: None)[0] == []


# Points are on the clean sheet: text columns at the left and right, white paper between, above and below them.


def writing(line, x, y, colour=RED, n=3):
    """A few hand-written characters, each of three separate strokes, 10 pt apart."""
    for i in range(n):
        a = x + 10 * i
        line([[a, y], [a + 7, y + 0.5]], colour)
        line([[a + 3.5, y - 3], [a + 3, y + 8]], colour)
        line([[a, y + 8], [a + 7, y + 7]], colour)


def kinds(marks):
    return [(m.kind, m.colour) for m in marks]


def covers(rect, x0, y0, x1, y1, slack=3.0):
    return rect[0] <= x0 + slack and rect[1] <= y0 + slack and rect[2] >= x1 - slack and rect[3] >= y1 - slack


def test_broken_cancel_stroke_is_one_entry_over_its_whole_length(tmp_path, clean, paper):
    def draw(line):
        ends = np.array([[40.0, 300.0], [205.0, 45.0]])
        for a, b in ((0, 0.3), (0.33, 0.55), (0.57, 0.93)):
            line([ends[0] + a * (ends[1] - ends[0]), ends[0] + b * (ends[1] - ends[0])])
        line([ends[0] + 0.93 * (ends[1] - ends[0]), ends[1]], (255, 236, 238))  # the pen was hardly touching

    got, t = marks_of(tmp_path, clean, paper, draw)
    assert [(m.kind, m.side) for m in got] == [("crossed_out", "left")]
    a, b = t([[40, 300], [205, 45]])
    assert covers(got[0].rect, a[0], b[1], b[0], a[1], 8.0)


def test_coloured_stroke_over_print(tmp_path, clean, paper):
    got, t = marks_of(tmp_path, clean, paper, lambda line: line([[60, 122], [80, 124], [100, 121]]))
    assert kinds(got) == [("remark", "red")]
    a = t([[60, 122], [100, 122]])
    assert abs(got[0].rect[0] - a[0, 0]) < 3 and abs(got[0].rect[2] - a[1, 0]) < 3
    assert got[0].near


def test_pencil_note(tmp_path, clean, paper):
    got, _ = marks_of(tmp_path, clean, paper, lambda line: writing(line, 100, 12, PENCIL))
    assert kinds(got) == [("remark", "pencil")]


def test_pencil_without_a_clean_print_is_a_weak_hint(tmp_path, clean, paper):
    img, t = paper
    img = img.copy()
    writing(lambda p, c: pen(img, t(p), c, 1.2), 100, 12, PENCIL)
    got = ink.detect_marks(image_pdf(tmp_path / "s.pdf", [img]), 1)
    assert any(m.colour == "pencil" and m.confidence < 0.5 for m in got)


def test_note_leader_and_caret_are_one_remark(tmp_path, clean, paper):
    def draw(line):
        writing(line, 100, 12)
        line([[128, 24], [135, 60], [120, 100]])
        line([[116, 106], [119, 102], [123, 106]])

    got, _ = marks_of(tmp_path, clean, paper, draw)
    assert kinds(got) == [("remark", "red")]
    assert got[0].tip is not None


def test_remarks_on_neighbouring_lines_stay_apart(tmp_path, clean, paper):
    def draw(line):
        line([[60, 100], [100, 100]])
        line([[60, 118], [100, 118]])

    assert len(marks_of(tmp_path, clean, paper, draw)[0]) == 2


def test_highlighter(tmp_path, clean, paper):
    img, t = paper
    img = img.copy()
    band = img.copy()
    pen(band, t([[60, 120], [120, 120]]), (250, 240, 90), 9)
    img = np.minimum(img, band)  # the print stays visible under it
    path = image_pdf(tmp_path / "s.pdf", [img])
    got = ink.detect_marks(path, 1, clean, 1, R.register_sheet(path, 1, clean, 1))
    assert kinds(got) == [("remark", "other")]


def test_pale_stamp(tmp_path, clean, paper):
    def draw(line):
        pale = (150, 165, 225)
        line([[210, 5], [262, 5], [262, 57], [210, 57], [210, 5]], pale)
        for y in (18, 31, 44):
            line([[210, y], [262, y]], pale)

    got, _ = marks_of(tmp_path, clean, paper, draw)
    assert [m.kind for m in got] == ["stamp"]


def test_strong_noise_has_no_marks(tmp_path, clean, paper):
    img, _ = paper
    rng = np.random.default_rng(4)
    noisy = np.clip(img + rng.normal(0, 5, img.shape[:2])[..., None], 0, 255).astype(np.uint8)
    ok, jpg = cv2.imencode(".jpg", noisy[..., ::-1], [cv2.IMWRITE_JPEG_QUALITY, 45])
    noisy = cv2.imdecode(jpg, cv2.IMREAD_COLOR)[..., ::-1].copy()
    path = image_pdf(tmp_path / "s.pdf", [noisy])
    assert ink.detect_marks(path, 1, clean, 1, R.register_sheet(path, 1, clean, 1)) == []


def test_shifted_scan(tmp_path, clean):
    t = Truth(angle=0.8, scale=1.01, shift=(44, 32))
    got, t = marks_of(tmp_path, clean, (scan_image(render(clean, 1), t), t), lambda line: writing(line, 100, 12, PENCIL))
    assert kinds(got) == [("remark", "pencil")]


def test_one_bit_scan_has_low_confidence(tmp_path, clean, paper):
    got, _ = marks_of(tmp_path, clean, paper, lambda line: writing(line, 100, 12, (30, 30, 30)), bilevel=True)
    assert len(got) == 1 and got[0].confidence < 0.5


def test_read_annotations(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=200)
    strike = page.add_strikeout_annot(pymupdf.Rect(20, 30, 80, 42))
    strike.set_info(title="A", content="old")
    caret = page.add_caret_annot((80, 40))
    note = page.add_text_annot((100, 100), "done")
    a, b, c = strike.xref, caret.xref, note.xref
    doc.xref_set_key(b, "IRT", f"{a} 0 R")
    doc.xref_set_key(b, "RT", "/Group")
    doc.xref_set_key(c, "IRT", f"{a} 0 R")
    doc.xref_set_key(c, "State", "(Accepted)")
    doc.xref_set_key(c, "StateModel", "(Review)")
    doc.save(tmp_path / "a.pdf")
    got = {x.type: x for x in ink.read_annotations(tmp_path / "a.pdf")}
    s = got["StrikeOut"]
    assert (s.author, s.contents, s.sheet, len(s.quads), s.reply_to) == ("A", "old", 1, 1, None)
    assert s.colour and np.allclose(s.quads[0][:2], [20, 30], atol=1)
    assert got["Caret"].group == s.xref
    assert (got["Text"].relation, got["Text"].state, got["Text"].state_model, got["Text"].group) == ("reply", "Accepted", "Review", None)


def test_one_page_in_the_middle_is_not_two(tmp_path):
    def scan(name, columns):
        img = np.full((1520, 2150, 3), 255, np.uint8)
        for x in columns:
            for y in range(320, 1200, 34):
                for k in range(26):
                    cv2.rectangle(img, (x + k * 26, y), (x + k * 26 + 17, y + 18), (20, 20, 20), 2)
        cv2.rectangle(img, (1850, 860), (2040, 1180), (20, 20, 20), 2)  # the printer's label
        return image_pdf(tmp_path / name, [img])
    one = scan("one.pdf", [735])
    a, wide = ink.middle_page(one, 1), pymupdf.open(one)[0].rect.width
    assert a and 0.32 < a[0] / wide < 0.36 and 0.63 < a[1] / wide < 0.67
    assert ink.middle_page(scan("two.pdf", [300, 1190]), 1) is None


def test_letters_of_an_image_can_be_pointed_at(tmp_path):
    img = np.full((1520, 2150, 3), 255, np.uint8)
    for n, y in enumerate(range(320, 1200, 40)):
        for k in range(20 if n % 5 else 9):
            cv2.rectangle(img, (300 + k * 30, y), (300 + k * 30 + 20, y + 20), (20, 20, 20), 2)
    path = image_pdf(tmp_path / "shapes.pdf", [img])
    w, h = pymupdf.open(path)[0].rect.br
    st = ink.printed_shapes(path, 1, [{"side": "left", "rect": [0, 0, w / 2, h]}, {"side": "right", "rect": [w / 2, 0, w, h]}])
    assert [ln.end - ln.start for ln in st.lines][:6] == [9, 20, 20, 20, 20, 9] and len(st.lines) == 22
    assert {ln.side for ln in st.lines} == {"left"} and {c.c for c in st.chars} == {ink.BLANK_LETTER}
    assert abs(st.chars[0].quad[0] / w - 300 / 2150) < 0.002
