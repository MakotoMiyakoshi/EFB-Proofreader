"""Writing corrections: invented proofs only. The generator below knows where every character is."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pymupdf
import pytest

from efb_proofreader import pdf_export as E
from efb_proofreader import pdf_verify as V
from efb_proofreader import pdfgeo

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=9)))
SIZE = 10.0
FILLER = "架空の文章を並べて紙面の代わりとする。灯台の光と霧の濃さを毎晩ひとつの帳面に書き残した。"


@dataclass
class Page:
    """A spread with two leaves of invented text; positions are kept in canonical coordinates."""

    lines: list[list[tuple[str, list[float]]]] = field(default_factory=list)

    def word(self, line: int, start: int, length: int) -> list[float]:
        cells = [q for _, q in self.lines[line][start:start + length]]
        a, b = cells[0], cells[-1]
        return [a[0], a[1], b[2], b[3], a[4], a[5], b[6], b[7]]

    def caret(self, line: int, before: int) -> tuple[float, float, float]:
        q = self.lines[line][before][1]
        return q[0], q[1], q[5]


def draw_spread(doc: pymupdf.Document, rotation: int = 0, offset: float = 0.0, lines: int = 26) -> Page:
    dw, dh = 920.0, 676.0
    cw, ch = (dh, dw) if rotation in (90, 270) else (dw, dh)
    page = doc.new_page(width=cw, height=ch)
    if offset:
        doc.xref_set_key(page.xref, "MediaBox", f"[{-offset} 0 {cw - offset} {ch}]")
        doc.xref_set_key(page.xref, "CropBox", f"[{-offset} 0 {cw - offset} {ch}]")
        page = doc.reload_page(page)
    page.set_rotation(rotation)
    g = pdfgeo.sheet_geom(page)
    out = Page()
    page.insert_font(fontname="F9", fontbuffer=pymupdf.Font("japan").buffer)
    for leaf in (0, 1):
        x0 = 100.0 if leaf == 0 else 510.0
        for n in range(lines):
            y = 90.0 + 18.0 * n
            text = (FILLER * 2)[(7 * n + 3 * leaf) % 20:][:30]
            row = []
            for i, c in enumerate(text):
                x = x0 + SIZE * i
                box = [x, y - 8.8, x + SIZE, y - 8.8, x, y + 1.2, x + SIZE, y + 1.2]
                row.append((c, pdfgeo.map_quad(lambda px, py: pdfgeo.display_to_canon(g, px, py), box)))
            out.lines.append(row)
            px, py = pdfgeo.display_to_canon(g, x0, y)
            # insert_text wants unrotated page coordinates and turns the text the way the page is turned
            page.insert_text((px, py), text, fontname="F9", fontsize=SIZE, rotate=rotation)
    return out


def make_vector(path: Path) -> list[Page]:
    """Three spreads: plain, offset MediaBox, rotated. The first carries annotations, a link, a form field."""
    doc = pymupdf.open()
    pages = [draw_spread(doc), draw_spread(doc, offset=419.5), draw_spread(doc, rotation=90)]
    page = doc[0]
    a = page.add_highlight_annot(pymupdf.Quad(*_points(pages[0].word(3, 2, 4))))
    a.set_info(title="架空の校閲者", content="この語でよいか。")
    a.update()
    b = page.add_text_annot((420, 60), "返信の対象になる注釈")
    b.set_info(title="架空の校閲者")
    b.update()
    s = page.add_strikeout_annot(pymupdf.Quad(*_points(pages[0].word(5, 2, 3))))
    s.update()
    c = page.add_caret_annot((160, 180))
    c.set_info(title="架空の校閲者", content="置換文")
    c.update()
    doc.xref_set_key(s.xref, "IRT", f"{c.xref} 0 R")
    doc.xref_set_key(s.xref, "RT", "/Group")
    page.insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(100, 80, 200, 95), "page": 1, "to": pymupdf.Point(0, 0)})
    page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(100, 98, 200, 113), "uri": "https://example.invalid/a"})
    w = pymupdf.Widget()
    w.field_name, w.field_type, w.field_value, w.rect = "memo", pymupdf.PDF_WIDGET_TYPE_TEXT, "abc", pymupdf.Rect(300, 620, 380, 640)
    page.add_widget(w)
    doc.set_toc([[1, "一", 1], [1, "二", 2]])
    doc.save(path, garbage=1, deflate=True)
    doc.close()
    return pages


def make_scan(path: Path) -> list[Page]:
    """Image-only sheets with a little noise and one red pen stroke in the right margin."""
    clean = pymupdf.open()
    pages = [draw_spread(clean), draw_spread(clean)]
    rng = np.random.default_rng(1)
    out = pymupdf.open()
    for i, page in enumerate(clean):
        pix = page.get_pixmap(dpi=150, alpha=False)
        a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3).astype(int)
        a = np.clip(a - rng.integers(0, 12, a.shape), 0, 255).astype(np.uint8)
        k = 150 / 72
        a[int(300 * k): int(303 * k), int(825 * k): int(880 * k)] = (205, 40, 40)
        img = pymupdf.Pixmap(pymupdf.csRGB, pix.width, pix.height, a.tobytes(), False)
        new = out.new_page(width=page.rect.width, height=page.rect.height)
        new.insert_image(new.rect, stream=img.tobytes("jpeg", jpg_quality=85))
    out.save(path)
    return pages


def _points(q):
    return [(q[0], q[1]), (q[2], q[3]), (q[4], q[5]), (q[6], q[7])]


def all_kinds(p: Page, sheet: int, prefix: str) -> list[E.AnnotOp]:
    n = len(p.lines) // 2
    last = p.word(9, 20, 5)
    box = pdfgeo.quad_bbox(p.word(14, 3, 12))
    return [
        E.AnnotOp(prefix + "1", "replace", sheet, [p.word(2, 5, 3)], new_text="実効半径"),
        E.AnnotOp(prefix + "2", "delete", sheet, [p.word(4, 10, 1)]),
        E.AnnotOp(prefix + "3", "insert", sheet, caret=p.caret(6, 8), new_text="試験"),
        E.AnnotOp(prefix + "4", "index", sheet, [last, p.word(10, 0, 2)]),
        E.AnnotOp(prefix + "5", "equation", sheet, rect=box),
        E.AnnotOp(prefix + "6", "query", sheet, [p.word(n + 3, 4, 4)], popup="前の章と表記が違います。どちらにそろえますか。"),
        E.AnnotOp(prefix + "7", "reply", sheet, rect=pdfgeo.quad_bbox(p.word(n + 8, 4, 4)), popup="ご指摘のとおりです。"),
        E.AnnotOp(prefix + "8", "replace", sheet, [p.word(n + 12, 27, 3), p.word(n + 13, 0, 2)], new_text="二行にまたがる語"),
        E.AnnotOp(prefix + "9", "underline", sheet, [p.word(16, 4, 5)]),
    ]


_made: dict = {}  # both test modules import the fixtures; the files are made once per run


def once(name: str, make):
    if name not in _made:
        _made[name] = make()
    return _made[name]


@pytest.fixture(scope="session")
def vector(tmp_path_factory):
    def make():
        path = tmp_path_factory.mktemp("vector") / "架空 初校.pdf"
        return path, make_vector(path)
    return once("vector", make)


@pytest.fixture(scope="session")
def scan(tmp_path_factory):
    def make():
        path = tmp_path_factory.mktemp("scan") / "架空 再校.pdf"
        return path, make_scan(path)
    return once("scan", make)


@pytest.fixture(scope="session")
def good(vector, tmp_path_factory):
    """One complete output with every kind of correction on a plain and an offset sheet."""
    def make():
        src, pages = vector
        ops = all_kinds(pages[0], 1, "A") + all_kinds(pages[1], 2, "B")
        out = tmp_path_factory.mktemp("good") / "返送候補.pdf"
        return src, out, ops, E.build(src, out, ops, {"author": "試験者"}, None, now=NOW)
    return once("good", make)


def by_name(path) -> dict[str, dict]:
    f = V.File(Path(path).read_bytes())
    return {V.text_of(f.obj(r.num).get("NM")): f.obj(r.num) | {"_xref": r.num, "_page": i}
            for i in range(len(f.doc)) for r in f.annots(i) if f.obj(r.num).get("Subtype") != "Popup"}


# ----------------------------------------------------------------------------------------------


def test_every_kind_is_written_and_verified(good):
    src, out, ops, r = good
    assert r.verify.ok, r.verify.failures()
    assert r.incremental and r.prefix_ok
    assert out.read_bytes().startswith(src.read_bytes())
    assert r.per_op == {"replace": 4, "delete": 2, "insert": 2, "underline": 2, "index": 2, "equation": 2, "query": 2, "reply": 2}
    assert sorted(r.needs_sheet) == ["A5", "B5"]
    assert [p for p in out.parent.iterdir()] == [out]
    json.dumps(r.to_json(), ensure_ascii=False)


def test_replacement_is_stored_like_acrobat_does(good):
    a = by_name(good[1])
    caret, strike, note = a["EFBP-A1-caret"], a["EFBP-A1-strike"], a["EFBP-A1-note"]
    assert caret["IT"] == "Replace" and V.text_of(caret["Contents"]) == "実効半径"
    assert strike["IT"] == "StrikeOutTextEdit" and strike["RT"] == "Group" and strike["IRT"].num == caret["_xref"]
    assert "Contents" not in strike
    assert note["Subtype"] == "FreeText" and note["IRT"].num == caret["_xref"] and note["RT"] == "Group"
    assert V.text_of(caret["T"]) == "試験者" and caret["CreationDate"] == b"D:20260102030405+09'00'"
    assert all(x["F"] == 4 for n, x in a.items() if n and n.startswith("EFBP-"))


def test_index_box_has_one_open_frame_per_line(good, vector, tmp_path):
    a = by_name(good[1])
    first, second = a["EFBP-A4-index"], a["EFBP-A4-index-2"]
    assert first["Subtype"] == second["Subtype"] == "Square" and second["IRT"].num == first["_xref"]
    f = V.File(good[1].read_bytes())
    for d in (first, second):  # three strokes: the side at the line break stays open
        data = f.stream(d["AP"]["N"]).decode()
        assert data.count(" l") == 3 and "h" not in data.split()
    src, pages = vector
    out = tmp_path / "u.pdf"
    E.build(src, out, [E.AnnotOp("U", "index", 1, [pages[0].word(9, 20, 5)])], {"index_mark": "underline"}, None, now=NOW)
    assert by_name(out)["EFBP-U-index"]["Subtype"] == "Underline"


def test_nothing_to_write_gives_identical_file(vector, tmp_path):
    r = E.build(vector[0], tmp_path / "same.pdf", [], None, None)
    assert (tmp_path / "same.pdf").read_bytes() == vector[0].read_bytes()
    assert r.verify.ok and r.annotations == 0


def test_same_corrections_give_the_same_annotations(good, tmp_path):
    src, out, ops, _ = good
    again = tmp_path / "again.pdf"
    E.build(src, again, ops, {"author": "試験者"}, None, now=NOW, verify=False)
    a, b = V.File(out.read_bytes()), V.File(again.read_bytes())
    for i in range(len(a.doc)):
        assert [a.expand(r) for r in a.annots(i)] == [b.expand(r) for r in b.annots(i)]


@pytest.mark.parametrize("sheet", [1, 2, 3])
def test_strike_lands_on_the_characters_the_reader_sees(vector, tmp_path, sheet):
    """Checked in the rendered picture, on plain, offset and rotated sheets."""
    src, pages = vector
    p = pages[sheet - 1]
    q = p.word(20, 11, 4)
    out = tmp_path / "s.pdf"
    r = E.build(src, out, [E.AnnotOp("S", "replace", sheet, [q], new_text="語")], None, None, now=NOW)
    assert r.verify.ok
    a, b = (pymupdf.open(f)[sheet - 1].get_pixmap(dpi=144) for f in (src, out))
    a, b = (np.frombuffer(x.samples, np.uint8).reshape(x.height, x.width, 3).astype(int) for x in (a, b))
    blue = (b[:, :, 2] - b[:, :, 0] > 60) & (np.abs(a - b).max(axis=2) > 40)
    # the generator placed character 11 of line 20 at x = 100 + 110, baseline 90 + 18 * 20, as displayed
    x0, x1, y = 210.0, 250.0, 450.0 - 3.8
    row = blue[int((y - 0.3) * 2): int((y + 0.7) * 2)].any(axis=0)
    hit = np.flatnonzero(row[int(150 * 2): int(300 * 2)]) / 2 + 150
    assert abs(hit.min() - x0) < 1.0 and abs(hit.max() - x1) < 1.5
    assert r.notes[0].rect is not None


@pytest.mark.parametrize("sheet", [1, 2, 3])
def test_a_single_character_is_crossed_out_at_a_slant(vector, tmp_path, sheet):
    """A level line would read as a part of the letter: an L turns into an H."""
    src, pages = vector
    q = pages[sheet - 1].word(20, 11, 1)
    r = E.build(src, tmp_path / "s.pdf", [E.AnnotOp("S", "replace", sheet, [q], new_text="語")], None, None, now=NOW)
    assert r.verify.ok, r.verify.failures()
    a, b = (pymupdf.open(f)[sheet - 1].get_pixmap(dpi=288) for f in (src, tmp_path / "s.pdf"))
    a, b = (np.frombuffer(x.samples, np.uint8).reshape(x.height, x.width, 3).astype(int) for x in (a, b))
    blue = (b[:, :, 2] - b[:, :, 0] > 60) & (np.abs(a - b).max(axis=2) > 40)
    # as displayed, character 11 of line 20 stands at x = 210 to 220, baseline 450
    ys, xs = np.nonzero(blue[int(443 * 4): int(449 * 4), int(210.5 * 4): int(219.5 * 4)])
    assert len(xs) > 20 and np.corrcoef(xs, ys)[0, 1] < -0.95


def test_a_framed_place_beside_a_single_page_has_its_note_next_to_it(tmp_path):
    """One page in the middle of a wide sheet: the notes belong beside that page, not at the edge of the paper."""
    doc = pymupdf.open()
    page = doc.new_page(width=1000, height=700)
    for y in range(120, 580, 16):
        page.insert_text((290, y), "a line of print that runs across the middle of the sheet and ends here", fontsize=12.6)
    doc.save(tmp_path / "one.pdf")
    frame = [700.0, 300.0, 750.0, 340.0]
    op = E.AnnotOp("Q", "query", 1, rect=frame, popup="このままで結構です。")
    r = E.build(tmp_path / "one.pdf", tmp_path / "q.pdf", [op], None, None, now=NOW, single={1: [290.0, 50.0, 720.0, 640.0]})
    note = r.notes[0]
    assert r.verify.ok and note.text == "Q このままで結構です。" and by_name(tmp_path / "q.pdf")["EFBP-Q-frame"]["Subtype"] == "Square"
    assert 0 < note.rect[0] - frame[2] < 60 and frame[1] - 20 < note.rect[1] < frame[3]  # beside the frame, not on top of it


def test_stamp_is_on_every_sheet(scan, tmp_path):
    out = tmp_path / "t.pdf"
    r = E.build(scan[0], out, [E.AnnotOp("T", "delete", 1, [scan[1][0].word(3, 4, 2)])], None, "試験出力・返送不可", now=NOW)
    names = by_name(out)
    assert r.verify.ok and {"EFBP-stamp-1", "EFBP-stamp-2"} <= set(names)
    assert V.verify(scan[0], out, [E.AnnotOp("T", "delete", 1, [scan[1][0].word(3, 4, 2)])]).status("expected") == "fail"


def test_dense_sheet_stays_legible_and_in_order(scan, tmp_path):
    p = scan[1][0]
    ops = [E.AnnotOp(f"D{i:02d}", "replace", 1, [p.word(i, 3 + i % 20, 3)], new_text="訂正した語句") for i in range(26)]
    ops += [E.AnnotOp(f"E{i:02d}", "insert", 1, caret=p.caret(26 + i, 9), new_text="挿入する語") for i in range(0, 26, 2)]
    r = E.build(scan[0], tmp_path / "d.pdf", ops, None, None, now=NOW)
    assert r.verify.ok, r.verify.failures()
    assert len(r.notes) == len(ops) and not any(n.short for n in r.notes)
    assert next(c for c in r.verify.checks if c.key == "notes").numbers["smallest_pt"] >= 8
    for prefix in "DE":
        column = [n for n in r.notes if n.id.startswith(prefix) and n.where == "outer"]
        tops = [n.rect[1] for n in sorted(column, key=lambda n: n.id)]
        assert tops == sorted(tops) and len(tops) > 8


def test_wording_without_room_is_referred_to_the_separate_sheet(scan, tmp_path):
    p, long = scan[1][0], "とても長い訂正文を余白に書ききれない場合の試験。" * 6
    ops = [E.AnnotOp(f"L{i:02d}", "replace", 1, [p.word(i, 3, 3)], new_text=long) for i in range(20)]
    r = E.build(scan[0], tmp_path / "l.pdf", ops, None, None, now=NOW)
    short = [n for n in r.notes if n.short]
    assert r.verify.ok and short and sorted(n.id for n in short) == sorted(r.needs_sheet)
    assert all("別紙" in n.text and n.id in n.text for n in short) and len(r.warnings) == len(short)
    assert V.text_of(by_name(tmp_path / "l.pdf")[f"EFBP-{short[0].id}-caret"]["Contents"]) == long  # nothing lost in the pop-up


def test_signs_are_named_and_read_back_exactly(vector, tmp_path):
    p = vector[1][0]
    ops = [E.AnnotOp("M1", "replace", 1, [p.word(1, 1, 1)], new_text="−"), E.AnnotOp("M2", "replace", 1, [p.word(2, 1, 1)], new_text="－"),
           E.AnnotOp("M3", "insert", 1, caret=p.caret(3, 1), new_text=" μV")]
    r = E.build(vector[0], tmp_path / "m.pdf", ops, None, None, now=NOW)
    assert [n.text for n in r.notes] == ["M1 −（マイナス）", "M2 －（全角ハイフン）", "M3 挿入： μV（前に半角アキ）"]
    assert r.verify.ok, r.verify.failures()


def test_reply_is_attached_to_the_existing_comment(good, vector, tmp_path):
    src, pages = vector
    target = next(d for d in by_name(src).values() if d["Subtype"] == "Text")
    nm = V.text_of(target["NM"])
    op = E.AnnotOp("R", "reply", 1, rect=[415, 55, 445, 85], popup="修正をお願いします。", reply_to=nm)
    r = E.build(src, tmp_path / "r.pdf", [op], None, None, now=NOW)
    reply = by_name(tmp_path / "r.pdf")["EFBP-R-reply"]
    assert r.verify.ok and reply["IRT"].num == target["_xref"] and reply["RT"] == "R"
    with pytest.raises(E.ExportError, match="返信先"):
        E.build(src, tmp_path / "r2.pdf", [E.AnnotOp("R", "reply", 1, rect=[415, 55, 445, 85], popup="文", reply_to="なし")], None, None)


def test_damaged_source_is_rewritten_and_reported(vector, tmp_path):
    data = vector[0].read_bytes()
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(re.sub(rb"startxref\s+\d+", b"startxref\n7", data))
    r = E.build(broken, tmp_path / "o.pdf", [E.AnnotOp("X", "delete", 1, [vector[1][0].word(2, 5, 3)])], None, None, now=NOW)
    assert not r.incremental and r.verify.ok, r.verify.failures()
    assert any("全体を書き直し" in w for w in r.warnings)


def test_side_effects_of_rendering_never_reach_the_output(vector, tmp_path, monkeypatch):
    """MuPDF completes the structure tree of some tagged files in memory while it renders them."""
    real = E.measure

    def measure(page, middle=None):
        page.parent.xref_set_key(page.xref, "Touched", "true")
        return real(page, middle)
    monkeypatch.setattr(E, "measure", measure)
    r = E.build(vector[0], tmp_path / "o.pdf", [E.AnnotOp("K", "delete", 1, [vector[1][0].word(2, 5, 3)])], None, None, now=NOW)
    assert r.verify.ok and b"Touched" not in (tmp_path / "o.pdf").read_bytes()


def bad_requests(p: Page) -> list[tuple[str, E.AnnotOp | list[E.AnnotOp]]]:
    q = p.word(2, 5, 3)
    far = [v + 5000 for v in q]
    return [
        ("重複", [E.AnnotOp("A", "delete", 1, [q]), E.AnnotOp("A", "delete", 1, [p.word(7, 1, 1)])]),
        ("紙面の外", E.AnnotOp("A", "delete", 1, [far])),
        ("訂正文が空", E.AnnotOp("A", "replace", 1, [q], new_text="")),
        ("第9面はありません", E.AnnotOp("A", "delete", 9, [q])),
        ("文字位置がありません", E.AnnotOp("A", "replace", 1, [], new_text="語")),
        ("挿入位置がありません", E.AnnotOp("A", "insert", 1, new_text="語")),
        ("書き出せません", E.AnnotOp("A", "rewrite", 1, [q])),
        ("同じ文字を", [E.AnnotOp("A", "delete", 1, [q]), E.AnnotOp("B", "replace", 1, [q], new_text="語")]),
        ("文字として表示できない", E.AnnotOp("A", "replace", 1, [q], new_text="語\x07")),
        ("表示できない文字", E.AnnotOp("A", "replace", 1, [q], new_text="語\U00013000")),
        ("訂正文が含まれていません", E.AnnotOp("A", "replace", 1, [q], new_text="語", callout="別の文")),
        ("IDのない", E.AnnotOp("", "delete", 1, [q])),
        ("範囲がありません", E.AnnotOp("A", "equation", 1)),
        ("文が空", E.AnnotOp("A", "query", 1, [q])),
    ]


@pytest.mark.parametrize("k", range(14))
def test_unsafe_requests_are_refused_in_japanese(vector, tmp_path, k):
    message, ops = bad_requests(vector[1][0])[k]
    with pytest.raises(E.ExportError, match=message):
        E.build(vector[0], tmp_path / "x.pdf", ops if isinstance(ops, list) else [ops], None, None)
    assert list(tmp_path.iterdir()) == []


def test_existing_file_is_never_replaced(vector, tmp_path):
    out = tmp_path / "x.pdf"
    out.write_bytes(b"mine")
    with pytest.raises(E.ExportError, match="既にあります"):
        E.build(vector[0], out, [], None, None)
    assert out.read_bytes() == b"mine" and len(list(tmp_path.iterdir())) == 1


def test_own_output_is_not_accepted_as_a_source(good, tmp_path):
    with pytest.raises(E.ExportError, match="既に含まれています"):
        E.build(good[1], tmp_path / "x.pdf", good[2][:1], None, None)


def _full_disk(*_a, **_k):
    raise OSError(28, "No space left on device")


def _skip_one(real):
    def write(w, op, *rest):
        if op.id != "A2":
            real(w, op, *rest)
    return write


@pytest.mark.parametrize("break_it", ["disk", "verify", "bug"])
def test_nothing_remains_after_a_failure(vector, tmp_path, monkeypatch, break_it):
    ops = all_kinds(vector[1][0], 1, "A")[:3]
    if break_it == "disk":
        monkeypatch.setattr(E.os, "fsync", _full_disk)
    elif break_it == "verify":
        monkeypatch.setattr(E, "_write_item", _skip_one(E._write_item))
    else:
        monkeypatch.setattr(E, "layout", lambda *a: 1 / 0)
    with pytest.raises((E.ExportError, ZeroDivisionError)) as e:
        E.build(vector[0], tmp_path / "x.pdf", ops, None, None)
    if break_it == "verify":
        assert "A2" in str(e.value)
    assert list(tmp_path.iterdir()) == []


def test_killed_export_leaves_no_file_under_the_final_name(vector, tmp_path):
    code = ("import sys, time\nsys.path.insert(0, sys.argv[1])\nfrom efb_proofreader import pdf_export as E, pdf_verify as V\n"
            "def wait(*a, **k):\n    print('written', flush=True)\n    time.sleep(60)\nV.verify = wait\n"
            "E.build(sys.argv[2], sys.argv[3], [], None, None)\n")
    p = subprocess.Popen([sys.executable, "-c", code, str(Path(__file__).resolve().parents[1]), str(vector[0]), str(tmp_path / "x.pdf")], stdout=subprocess.PIPE)
    assert p.stdout.readline().strip() == b"written"
    p.kill()
    p.wait()
    p.stdout.close()
    left = list(tmp_path.iterdir())
    assert len(left) == 1 and left[0].name.startswith(E.TMP_PREFIX)
    old = time.time() - 60
    os.utime(left[0], (old, old))
    E.build(vector[0], tmp_path / "x.pdf", [], None, None, verify=False)
    assert [f.name for f in tmp_path.iterdir()] == ["x.pdf"]


def test_missing_japanese_fonts_fall_back_with_a_warning(vector, tmp_path):
    r = E.build(vector[0], tmp_path / "f.pdf", [E.AnnotOp("F", "delete", 1, [vector[1][0].word(2, 5, 3)])], {"font_dir": str(tmp_path)}, None, now=NOW)
    assert r.verify.ok and any("フォント" in w for w in r.warnings)
