"""Handwriting on synthetic scans, and annotations written by PyMuPDF. The text is random characters."""

from __future__ import annotations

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
