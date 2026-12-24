"""Text layer: lines, leaves, folios and the place of a quotation. All paper here is synthetic."""
import random

import pymupdf
import pytest

from efb_proofreader import demo
from efb_proofreader import textlayer as T
from efb_proofreader.model import SheetText

CJK, ROMAN, ITALIC, BOLD = (pymupdf.Font(n) for n in ("cjk", "tiro", "tiit", "tibo"))
LEFT, RIGHT = 90.0, 510.0  # text margins of the two leaves
FILL = "これは行を満たすために置いた架空の文であり，内容には意味がないので読み飛ばしてよい"


class Paper:
    """A sheet on which text is placed glyph by glyph, in the order in which it is to be stored."""

    def __init__(self, width=920, height=676, trim=(40, 40, 880, 636), doc=None):
        self.doc = doc or pymupdf.open()
        self.page = self.doc.new_page(width=width, height=height)
        self.trim = trim
        self.runs = []

    def put(self, text, x, y, size=9.0, font=CJK):
        self.runs.append((text, x, y, size, font))
        return x + font.text_length(text, size)

    def rule(self, x0, y0, x1, y1, width=0.3):
        self.page.draw_line((x0, y0), (x1, y1), width=width)

    def body(self, x, first=120.0, n=5, step=16.0, label=""):
        for i in range(n):
            self.put(f"{label}{i + 1}{FILL[i:i + 30]}", x, first + step * i)

    def done(self):
        tw = pymupdf.TextWriter(self.page.rect)
        for text, x, y, size, font in self.runs:
            tw.append((x, y), text, font=font, fontsize=size)
        tw.write_text(self.page)
        if self.trim:
            self.page.set_trimbox(pymupdf.Rect(self.trim))
        return pymupdf.open(stream=self.doc.tobytes(), filetype="pdf")

    def sheet(self) -> SheetText:
        return T.extract_sheet(self.done()[self.page.number])


def body(s: SheetText, side: str) -> list[str]:
    return ["".join(s.line_text(ln).split()) for ln in s.lines if ln.side == side and ln.role == "body"]


def joined(s: SheetText, role: str) -> list[str]:
    return ["".join(s.line_text(ln).split()) for ln in s.lines if ln.role == role]


@pytest.fixture(scope="module")
def clean(tmp_path_factory):
    path = tmp_path_factory.mktemp("clean") / "clean.pdf"
    truth = demo.make_clean(path)
    doc = pymupdf.open(path)
    sheets = [T.extract_sheet(p) for p in doc]
    yield truth, doc, sheets, T.ChapterText(sheets)
    doc.close()


@pytest.fixture(scope="module")
def doubled(tmp_path_factory):
    path = tmp_path_factory.mktemp("doubled") / "clean.pdf"
    demo.make_clean(path, duplicate=True)
    with pymupdf.open(path) as doc:
        return T.ChapterText([T.extract_sheet(p) for p in doc])


# ---------------------------------------------------------------- lines, roles, geometry


def test_body_lines_are_those_of_the_layout(clean):
    truth, _, sheets, _ = clean
    for s in sheets:
        for side in ("left", "right"):
            want = {ln.no: "".join(ln.text.split()) for ln in truth.lines if (ln.sheet, ln.side, ln.role) == (s.sheet, side, "body")}
            got = {ln.no: "".join(s.line_text(ln).split()) for ln in s.lines if ln.side == side and ln.role == "body"}
            assert list(got) == list(range(1, len(want) + 1))
            for no, text in want.items():
                same = sorted(got[no]) == sorted(text) if "（D.2）" in text and "L=" in text else got[no] == text  # levels of a formula
                assert same, (s.sheet, side, no)


def test_cells_are_where_the_layout_put_them(clean):
    truth, _, sheets, _ = clean
    for s in sheets:
        cells = [(c, x0, x1, y, size) for ln in truth.lines if ln.sheet == s.sheet and ln.role in ("body", "figure") for c, x0, x1, y, size in ln.cells if not c.isspace()]
        mine = {}
        for c in s.chars:
            mine.setdefault(c.c, []).append(c)
        for c, x0, x1, y, size in cells:
            inside = [k for k in mine[c] if x0 - 0.1 <= k.quad[0] and k.quad[2] <= x1 + 0.1 and abs(k.quad[1] + 0.88 * k.size - y) < 0.1 and abs(k.size - size) < 0.1]
            assert len(inside) == 1, (s.sheet, c, x0, y)


def test_neighbouring_lines_do_not_overlap_and_stay_in_their_leaf(clean):
    _, _, sheets, _ = clean
    for s in sheets:
        for leaf in s.leaves:
            lines = [ln for ln in s.lines if ln.side == leaf.side and ln.role == "body"]
            assert all(leaf.rect[0] < ln.rect[0] and ln.rect[2] < leaf.rect[2] for ln in lines)
            assert all(b.rect[1] - a.rect[3] > -0.8 for a, b in zip(lines, lines[1:]))


def test_roles_outside_the_text(clean):
    _, _, sheets, _ = clean
    s = sheets[1]
    assert joined(s, "folio") == ["12", "13"] and joined(s, "header") == ["第D章架空の灯台", "2練習用の紙面"]
    figure = joined(s, "figure")
    assert "とうだいもり" in figure and "さくぐ" in figure  # ruby never enters the line below it
    assert "光の強さ" in figure  # axis title turned by 90 degrees
    assert any(t.startswith("図D-1") for t in figure) and any("北東" in t for t in figure)
    assert all(ln.no is None for ln in s.lines if ln.role != "body")
    assert any("架空の本.indd" in t for t in joined(s, "slug"))


def test_order_in_the_file_does_not_matter():
    a, b = Paper(), Paper()
    for p in (a, b):
        p.body(LEFT, n=20, label="左")
        p.body(RIGHT, n=20, label="右")
        p.put("10", LEFT, 596, 7)
        p.put("11", RIGHT + 300, 596, 7)
    random.Random(4).shuffle(b.runs)
    x, y = a.sheet(), b.sheet()
    assert body(x, "left") == body(y, "left") and body(x, "right") == body(y, "right")
    assert [t[0] for t in body(y, "left")] == ["左"] * 20 and body(y, "right")[7].startswith("右8")
    assert [lf.printed for lf in y.leaves] == ["10", "11"]


def test_one_line_of_several_fonts_and_scripts():
    p = Paper()
    p.body(LEFT, n=2)
    x = p.put("電流は", LEFT, 152)
    x = p.put("I", x, 152, font=ITALIC)
    x = p.put("0", x, 153.4, 5.4)
    x = p.put("と10", x, 152)
    x = p.put("−3", x, 148.8, 5.4, ROMAN)
    x = p.put(" mの間の", x, 152)
    p.put("v", x, 152, font=BOLD)
    p.body(LEFT, first=168, n=2)
    s = p.sheet()
    assert body(s, "left")[2] == "電流はI0と10−3mの間のv" and len(body(s, "left")) == 5
    line = next(ln for ln in s.lines if ln.no == 3)
    chars = s.chars[line.start:line.end]
    assert [c.c for c in chars if c.sub] == ["0"] and [c.c for c in chars if c.sup] == ["−", "3"]
    assert [c.c for c in chars if c.italic] == ["I"] and [c.c for c in chars if c.bold] == ["v"]


def test_display_equation_with_fraction_is_one_line():
    p = Paper()
    p.body(LEFT, n=2)
    x = p.put("L = ", LEFT + 60, 164, font=ITALIC)
    p.put("q + 1", x + 2, 157.5, font=ITALIC)
    p.rule(x, 161.2, x + 26, 161.2)
    p.put("4r", x + 6, 171.5, font=ITALIC)
    p.put("（1.2）", LEFT + 280, 164)
    p.body(LEFT, first=190, n=2)
    s = p.sheet()
    lines = body(s, "left")
    assert len(lines) == 5 and sorted(lines[2]) == sorted("L=q+14r（1.2）") and lines[2].endswith("（1.2）")
    assert T.underlines(p.done()[0], s) == []


def test_marginal_note_and_ruby_stay_out_of_the_line():
    p = Paper()
    p.body(LEFT, n=4)
    p.put("欄外注", 52, 136, 6)
    p.put("これは", LEFT + 45, 127.7, 4.5)
    s = p.sheet()
    assert [t[:3] for t in body(s, "left")] == [f"{i + 1}{FILL[i:i + 2]}" for i in range(4)]
    assert sorted(joined(s, "figure")) == sorted(["欄外注", "これは"])
    assert T.ChapterText([s]).locate("欄外注").hit.line_no is None


def test_ligatures_are_found_by_their_letters():
    p = Paper()
    p.body(LEFT, n=2)
    p.put("the \ufb01eld and e\ufb03ciency of it all", LEFT, 152, font=CJK if CJK.has_glyph(0xFB01) and CJK.has_glyph(0xFB03) else ROMAN)
    c = T.ChapterText([p.sheet()])
    for word in ("field", "efficiency"):
        assert c.locate(word).status == "unique", word


def test_vertical_text_does_not_disturb_the_lines():
    p = Paper()
    p.body(LEFT, n=6)
    p.body(RIGHT, n=6)
    for i, c in enumerate("縦の注記"):
        p.put(c, 850, 130 + 9 * i, 7)
    s = p.sheet()
    assert len(body(s, "left")) == 6 and len(body(s, "right")) == 6
    assert not any("縦" in t or "記" in t for t in body(s, "right"))


# ---------------------------------------------------------------- page boxes, leaves, folios


@pytest.mark.parametrize("turn", [0, 90, 180, 270])
def test_page_rotation_changes_nothing(clean, turn):
    truth, _, sheets, _ = clean
    doc = pymupdf.open(truth.path)
    page = doc[0]
    page.set_rotation(turn)
    s = T.extract_sheet(page)
    assert body(s, "left") == body(sheets[0], "left") and [lf.printed for lf in s.leaves] == ["10", "11"]
    want = T.ChapterText(sheets[:1]).locate("校閲照会").hit.quads[0]
    assert T.ChapterText([s]).locate("校閲照会").hit.quads[0] == pytest.approx(want, abs=0.01)


def test_content_set_sideways_on_the_sheet(clean):
    truth, _, sheets, _ = clean
    src = pymupdf.open(truth.path)
    doc = pymupdf.open()
    page = doc.new_page(width=676, height=920)
    page.show_pdf_page(page.rect, src, 1, rotate=90)
    s = T.extract_sheet(page)
    by_side = {lf.side: lf for lf in s.leaves}
    assert set(by_side) == {"left", "right"} and [by_side[k].printed for k in ("left", "right")] == ["12", "13"]
    assert body(s, "left") == body(sheets[1], "left") and body(s, "right") == body(sheets[1], "right")
    q = T.ChapterText([s]).locate("真鍮の筒").hit.quads[0]
    assert abs(q[0] - q[2]) < 0.01 and abs(q[1] - q[3]) == pytest.approx(36, abs=0.2)  # runs along the height


def test_boxes_that_do_not_start_at_zero(clean):
    truth, _, sheets, _ = clean
    doc = pymupdf.open(truth.path)
    page = doc[0]
    page.set_cropbox(pymupdf.Rect(30, 20, 900, 660))
    s = T.extract_sheet(page)
    assert body(s, "right") == body(sheets[0], "right")
    a, b = (T.ChapterText([x]).locate("校閲照会").hit.quads[0] for x in (s, sheets[0]))
    assert [b[i] - a[i] for i in range(8)] == pytest.approx([30, 20] * 4, abs=0.01)


def test_crop_marks_are_enough(clean):
    truth, _, sheets, _ = clean
    doc = pymupdf.open(truth.path)
    for p in doc:
        doc.xref_set_key(p.xref, "TrimBox", "null")
    s = T.extract_sheet(doc[1])
    assert [lf.printed for lf in s.leaves] == ["12", "13"] and body(s, "right") == body(sheets[1], "right")
    assert s.leaves[0].rect == pytest.approx((40, 40, 460, 636), abs=1)


def test_single_page_with_roman_folio():
    p = Paper(500, 700, None)
    p.body(80, n=8)
    p.put("xiv", 240, 660, 7, ROMAN)
    s = p.sheet()
    (leaf,) = s.leaves
    assert (leaf.side, leaf.printed, leaf.printed_source, leaf.blank) == ("single", "xiv", "folio", False)
    assert T.ChapterText([s]).locate(FILL[2:8], printed="XIV", before="").status in ("unique", "ambiguous")
    assert body(s, "single")[0].startswith("1これは")


def test_missing_folio_is_reported_not_invented():
    p = Paper()
    p.body(LEFT, n=6)
    p.body(RIGHT, n=6)
    p.put("10", LEFT, 596, 7)
    s = p.sheet()
    left, right = s.leaves
    assert (left.printed, left.printed_source, right.printed, right.printed_source) == ("10", "folio", None, None)
    assert "見つかりません" in T.folio_report(s)[1].note
    r = T.ChapterText([s]).locate(FILL[4:9], side="right", printed="11")
    assert r.status == "ambiguous" and "確定していません" in "".join(r.hits[0].notes)


def slug_sheet(slug, left, right, n_left=6):
    p = Paper()
    p.body(LEFT, n=n_left)
    p.body(RIGHT, n=6)
    if left:
        p.put(left, LEFT, 596, 7)
    if right:
        p.put(right, RIGHT + 300, 596, 7)
    p.put(slug, 60, 668, 6)
    return p.sheet()


def test_folio_against_slug():
    s = slug_sheet("架空.indd   20-21", "20", "31")
    assert [lf.printed for lf in s.leaves] == ["20", None]
    left, right = T.folio_report(s)
    assert left.agree and right.agree is False and "21" in right.note and "31" in right.note
    s = slug_sheet("架空.indd   20-21", None, "21", n_left=0)
    assert [(lf.printed, lf.blank) for lf in s.leaves] == [("20", True), ("21", False)]
    s = slug_sheet("架空.indd   xx-xxi", "xx", "xxi")
    assert [(lf.printed, lf.printed_source) for lf in s.leaves] == [("xx", "slug"), ("xxi", "slug")]


def test_empty_page():
    s = Paper().sheet()
    assert s.chars == [] and all(lf.blank and lf.printed is None for lf in s.leaves)
    assert T.ChapterText([s]).locate("何か").status == "none"
    assert T.selection(s, "left", (100, 100), (200, 200)) is None


# ---------------------------------------------------------------- locating


def test_d01_and_d06_same_word_on_both_leaves(clean):
    truth, _, _, c = clean
    left = c.locate("実行半径", before="模型の", after="を調べる。")
    right = c.locate("実行半径", before="用語例として", after="を挙げる。")
    assert (left.status, left.hit.side, left.hit.printed, left.hit.line_no) == ("unique", "left", "10", 1)
    assert (right.status, right.hit.side, right.hit.printed, right.hit.line_no) == ("unique", "right", "11", 3)
    for r, side in ((left, "left"), (right, "right")):
        assert r.hit.rect == pytest.approx(truth.rects("実行半径", 1, side)[0], abs=0.15) and r.hit.exact and not r.hit.notes
    assert c.locate("実行半径", side="right").hit.side == "right" and c.locate("実行半径", printed="11").hit.side == "right"
    both = c.locate("実行半径")
    assert both.status == "ambiguous" and both.total == 2 and both.hit is None


def test_one_more_occurrence_makes_it_ambiguous(doubled):
    r = doubled.locate("実行半径", printed="11")
    assert r.status == "ambiguous" and [h.line_no for h in r.hits] == [3, 4] and {h.side for h in r.hits} == {"right"}
    assert doubled.locate("実行半径").total == 4
    assert doubled.locate("実行半径", before="用語例として").status == "unique"
    assert doubled.locate("実行半径", before="別の").total == 2


def test_absent_or_empty_quotation(clean):
    _, _, _, c = clean
    for q in ("実行半径長", "", "  "):
        r = c.locate(q)
        assert r.status == "none" and not r.hits and r.notes


def test_contradicted_statements_are_never_a_confident_hit(clean):
    _, _, _, c = clean
    r = c.locate("校閲照会", printed="10")
    assert r.status == "ambiguous" and r.hit is None and r.hits[0].printed == "11" and "10頁" in "".join(r.hits[0].notes)
    r = c.locate("校閲照会", before="前文にない")
    assert r.status == "ambiguous" and "前の文脈" in "".join(r.hits[0].notes)
    r = c.locate("校閲照会", sheet=2, side="left")
    assert r.status == "ambiguous" and len(r.hits[0].notes) == 2


def test_insertion_point(clean):
    truth, _, _, c = clean
    x0, y0, x1, y1 = truth.rects("条件", 1, "left")[0]
    assert c.locate("条件", edge="before").hit.caret == pytest.approx((x0, y0, y1), abs=0.15)
    assert c.locate("条件", edge="after").hit.caret == pytest.approx((x1, y0, y1), abs=0.15)
    assert c.locate("条件").hit.caret is None


def test_match_over_a_line_break_gives_one_quad_per_line(clean):
    truth, _, _, c = clean
    h = c.locate("塩霧による 見かけの\n損失").hit
    want = truth.rects("塩霧による見かけの損失", 2, "right")
    assert len(h.quads) == len(want) == 2 and h.exact and h.text == "塩霧による見かけの損失"
    for q, r in zip(h.quads, want):
        assert (q[0], q[1], q[6], q[5]) == pytest.approx(r, abs=0.15)
    assert [p.line_no for p in h.parts] == [h.line_no, h.line_no + 1]
    assert c.locate("塩霧による見かけの損失", edge="after").hit.caret[0] == pytest.approx(want[1][2], abs=0.15)


def test_match_over_leaf_and_sheet_breaks(clean):
    _, _, _, c = clean
    h = c.locate("足りる．差が大きかった").hit
    assert h.continues and [(p.sheet, p.side, p.printed, p.text) for p in h.parts] == [(2, "left", "12", "足りる．"), (2, "right", "13", "差が大きかった")]
    assert h.side == "left" and len(h.quads) == 1  # what lies on the next leaf is only in parts
    h = c.locate("を挙げる。1　灯台の光").hit
    assert [(p.sheet, p.side) for p in h.parts] == [(1, "right"), (2, "left")] and "次の頁" in "".join(h.notes)
    assert c.locate("足りる．差が大きかった", printed="13").status == "unique"
    # neither a caption nor a footnote is part of the text that runs on
    assert c.locate("確かめること．＊帳面の番号").status == "none" and c.locate("1とした比である．2潮位の表").status == "none"
    assert c.locate("続き番号に意味はない").hit.role == "body" and c.locate("破線は霧の夜を示す").hit.line_no is None


def test_many_random_quotations_never_land_elsewhere(clean):
    truth, _, sheets, c = clean
    rnd = random.Random(11)
    flow = [(ln, cell) for ln in truth.lines if ln.sheet == 2 and ln.role == "body" and ln.side == "left" and "（D.2）L" not in ln.text and "L=" not in "".join(ln.text.split()) for cell in ln.cells if not cell[0].isspace()]
    seen = {"unique": 0, "ambiguous": 0}
    for _ in range(300):
        a, n = rnd.randrange(len(flow) - 20), rnd.randint(4, 20)
        part = flow[a:a + n]
        if part[-1][0].no - part[0][0].no > 1:  # the equation lies between
            continue
        r = c.locate("".join(cell[0] for _, cell in part))
        assert r.status in seen, r.notes
        seen[r.status] += 1
        first, last = part[0], part[-1]
        assert any(h.parts[0].line_no == first[0].no and abs(h.parts[0].quad[0] - first[1][1]) < 5 and abs(h.parts[-1].quad[2] - last[1][2]) < 5 for h in r.hits)
    assert seen["unique"] > 200


@pytest.mark.parametrize("paper, quote, kind", [
    ("値は（A）である", "値は(A)で", "全角"),
    ("幅は5 µmである", "幅は5 μm", ""),
    ("差は−3である", "差は-3で", ""),
    ("髙い塔に登る", "高い塔", ""),
    ("ＡＢＣ順に並べる", "ABC順", "全角"),
])
def test_look_alikes_match_only_with_a_note(paper, quote, kind):
    p = Paper()
    p.body(LEFT, n=3)
    p.put(paper, LEFT, 168)
    c = T.ChapterText([p.sheet()])
    r = c.locate(quote)
    assert r.status == "unique" and not r.hit.exact and r.hit.notes and kind in "".join(r.hit.notes)
    assert c.locate("".join(paper.split())[:6]).hit.exact


def test_exponents_are_not_plain_digits(clean):
    _, _, _, c = clean
    r = c.locate("4×10³ m")
    assert r.status == "unique" and not r.hit.exact
    r = c.locate("4×103")
    assert r.status == "unique" and not r.hit.exact and "上付き" in "".join(r.hit.notes)
    p = Paper()
    p.body(LEFT, n=3)
    p.put("全部で103個ある", LEFT, 168)
    assert T.ChapterText([p.sheet()]).locate("10³個").status == "none"


def test_the_letters_elsewhere_do_not_hide_a_similar_place():
    p = Paper()
    p.body(LEFT, n=2)
    p.put("左では(A)と書く", LEFT, 152)
    p.put("右では（A）と書く", RIGHT, 152)
    p.body(RIGHT, n=2)
    r = T.ChapterText([p.sheet()]).locate("(A)と書く", side="right")
    assert r.status == "ambiguous" and r.total == 2 and r.notes


def test_long_lists_are_cut_but_counted():
    p = Paper()
    for i in range(25):
        p.put("同じ語と同じ語と同じ語", LEFT, 120 + 16 * i)
    r = T.ChapterText([p.sheet()]).locate("同じ語")
    assert r.status == "ambiguous" and r.total == 75 and len(r.hits) == T.MAX_HITS and "60" in "".join(r.notes)


# ---------------------------------------------------------------- underlines, selection, storage


def test_underlined_phrases(clean):
    truth, doc, sheets, _ = clean
    found = [(s.sheet, u.side, u.text, len(u.quads), u.line_no) for s in sheets for u in T.underlines(doc[s.sheet - 1], s)]
    assert sorted(found) == sorted((u["sheet"], u["side"], u["text"], len(u["lines"]), u["lines"][0]) for u in truth.underlined)


def test_underline_drawn_in_pieces_and_under_brackets():
    p = Paper()
    p.body(LEFT, n=2)
    p.put("ここは大切（とても）な所", LEFT, 152)
    for a, b in ((3, 5), (5, 10), (10, 11)):
        p.rule(LEFT + 9 * a, 154.2, LEFT + 9 * b, 154.2)
    p.body(LEFT, first=168, n=2)
    doc = p.done()
    (u,) = T.underlines(doc[0], T.extract_sheet(doc[0]))
    assert (u.text, u.line_no, u.role, u.continues) == ("大切（とても）な", 3, "body", False)


def test_selection_by_pointer(clean):
    truth, _, sheets, c = clean
    s = sheets[1]
    a, b = c.locate("曇り硝子").hit.quads[0], c.locate("口径はおよそ").hit.quads[0]
    got = T.selection(s, "left", (b[2] - 1, b[3] + 3), (a[0] + 1, a[1] + 5))  # drawn backwards
    text = "".join(got.text.split())
    assert text.startswith("曇り硝子だけでできている") and text.endswith("口径はおよそ") and got.side == "left"
    assert len(got.quads) == 2 and "".join(s.chars[k].c for k in got.chars) == got.text
    (one,) = c.locate("右辺の分母").hit.quads
    assert T.selection(s, "left", (one[0] + 1, one[1] + 4), (one[2] - 1, one[1] + 4)).text == "右辺の分母"
    assert T.selection(s, "left", (one[0] + 1, one[1] + 4), (one[0] + 1, one[1] + 4)) is None


def test_stored_sheets_give_the_same_answers(clean):
    _, _, sheets, c = clean
    again = T.ChapterText([SheetText.from_json(s.to_json()) for s in sheets])
    for q in ("実行半径", "塩霧による見かけの損失", "4×103", "図D-1", "無い語"):
        a, b = c.locate(q), again.locate(q)
        assert (a.status, a.total, a.notes) == (b.status, b.total, b.notes)
        assert [h.rect for h in a.hits] == [pytest.approx(h.rect, abs=0.02) for h in b.hits]
