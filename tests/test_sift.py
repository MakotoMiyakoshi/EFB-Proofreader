"""Telling dirt, crop marks and stray strokes from remarks, on synthetic scans; and rejecting marks through the server."""

from efb_proofreader import ink, sift
from efb_proofreader import registration as R
from test_ink import PENCIL, RED, clean, paper, writing  # noqa: F401 - fixtures
from test_registration import image_pdf, pen


def sorted_marks(tmp_path, clean, paper, draw):  # noqa: F811
    img, t = paper
    img = img.copy()
    draw(lambda pts, colour=PENCIL, width=1.0: pen(img, t(pts), colour, width))
    path = image_pdf(tmp_path / "s.pdf", [img])
    reg = R.register_sheet(path, 1, clean, 1)
    assert reg.ok
    found = ink.detect_marks(path, 1, clean, 1, reg)
    marks = [{"uid": i, "rect": list(m.rect), "parts": [list(p) for p in m.parts], "colour": m.colour, "kind": m.kind} for i, m in enumerate(found)]
    return marks, {r["uid"]: r for r in sift.sort_marks(path, 1, marks, clean, 1, reg)}


def test_writing_stays_and_a_lone_tick_is_proposed(tmp_path, clean, paper):  # noqa: F811
    def draw(line):
        writing(line, 215, 60, PENCIL)
        writing(line, 215, 200, RED)
        line([[232, 330], [234, 333], [238, 326]], (120, 120, 125))
    marks, got = sorted_marks(tmp_path, clean, paper, draw)
    assert len(marks) >= 3 and set(got) == {m["uid"] for m in marks}
    for m in marks:
        g = got[m["uid"]]["group"]
        assert g in sift.GROUPS and got[m["uid"]]["thumb"]
        size = max(m["rect"][2] - m["rect"][0], m["rect"][3] - m["rect"][1])
        if m["colour"] == "red" or size > 12:
            assert g == "rest", (m, g)
        else:
            assert g in sift.PROPOSED + ("small",), (m, g)


def test_only_the_marks_asked_for_are_returned(tmp_path, clean, paper):  # noqa: F811
    img, t = paper
    path = image_pdf(tmp_path / "s.pdf", [img])
    marks = [{"uid": 1, "rect": [215, 60, 240, 70], "parts": [], "colour": "pencil", "kind": "remark", "ask": True}, {"uid": 2, "rect": [215, 90, 240, 99], "parts": [], "colour": "red", "kind": "remark", "ask": False}]
    got = sift.sort_marks(path, 1, marks)
    assert [r["uid"] for r in got] == [1] and got[0]["group"] == "rest"  # nothing drawn there: no reason to propose it
