"""Synthetic proofs for the demo workspace and for the tests. Every word in them is invented.

make_clean             two spreads with a text layer (folios 10-11 and 12-13)
make_marked_scan       the same spreads as an office copier would scan them, with red pen strokes
make_marked_annotated  the same spreads with PDF annotations of an earlier reader

Each function returns the truth (where every line, underline and stroke really is), taken from the
layout itself and not from reading the file back, so that tests can measure instead of comparing two
guesses. All coordinates are canonical (see pdfgeo): top-left origin, y down, pt.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import pymupdf

SHEET_W, SHEET_H = 920.0, 676.0
TRIM = (40.0, 40.0, 880.0, 636.0)  # two leaves of 420 x 596 pt
GUTTER = 460.0
LEADING = 16.0
BODY = 9.0
MEASURE = 35 * BODY  # width of a text line
FIRST_BASELINE = TRIM[1] + 78.0
SCAN_W, SCAN_H = 364 / 25.4 * 72, 257 / 25.4 * 72  # B4 landscape
SCAN_DPI = 200
AUTHOR = "架空の校閲者"
DATE = "D:20260102100000+09'00'"

_CLOSING = "，．、。）」』】！？ー々"
_ROMAN = {"i": "tiit", "b": "tibo", "n": "tiro"}

# Markup: {u:..} underlined emphasis, {r:base|ruby}, {^:..} superscript, {_:..} subscript,
# {i:..} italic, {b:..} bold, {n:..} upright roman.
SHEET1 = {
    "left": ["模型の実行半径を調べる。", "記録をを保存する。", "条件を確認する。"],
    "right": ["式（D.1） J = 1", "校閲照会の例。", "用語例として実行半径を挙げる。"],
}
DUPLICATE_LINE = "別の実行半径も並べる。"

LEFT2: list = [
    ("head", "1　灯台の光と霧の濃さ"),
    ("para", "　この紙面は操作の練習のために作った架空の文章で，実在の書物とは関係がない．ある島の北端に古い灯台が立ち，毎晩ひとりの"
             "{r:灯台守|とうだいもり}が光の強さを帳面に書き残していた．帳面は三十冊を超え，どの頁にも同じ形の表が並んでいる．"),
    ("para", "　光の強さを測る道具は，真鍮の筒と曇り硝子だけでできている．筒の長さは12.5 cm，口径はおよそ3 cmで，明るさが半分に落ちる"
             "距離を{u:減光距離}とよぶ．晴れた夜の減光距離は{n:4×10}{^:3} m，霧の夜はその十分の一に満たない．"),
    ("para", "　灯台から距離{i:r}だけ離れた船が受ける光の強さ{i:L}は，光源の強さを{i:q}，霧の濃さを{i:k}とすれば次の式で表される．"),
    ("eq", "D.2"),
    ("para", "ここで右辺の分母は球の表面積であり，指数の部分が霧による損失を受けもつ．{i:k} = 0とおけば霧のない夜に戻る．船の向きを"
             "表すベクトル{b:n}は，この段階ではまだ現れない．添字のついた量{i:L}{_:0}は岸壁での値を示す．"),
    ("para", "　帳面の数字を式（D.2）に当てはめると，霧の濃さは一晩のあいだに三度ほど大きく変わっていたことがわかる．夕方に薄く，"
             "真夜中に濃く，明け方にふたたび薄い．潮の満ち引きと重ねると，濃くなる時刻は満潮のおよそ一時間あとにそろっている．"),
    ("para", "　もっとも，古い記録をそのまま信じるわけにはいかない．筒を持つ手の高さ，硝子の汚れ，見る人の目の慣れなどが数字を動かす．"
             "そこで同じ夜に二人が別々に測った頁だけを拾い，差の大きさを確かめた．差は{n:±}8 %に収まり，傾向を読むには足りる．"),
]
RIGHT2: list = [
    ("para", "差が大きかった夜には共通点がある．風が東から吹き，船の{r:索具|さくぐ}に塩が白く残った夜である．塩の粒は光を散らすので，"
             "見かけの減光距離は短くなる．帳面の余白にも同じ指摘が何度もあるので，この効果をまとめて{u:塩霧による見かけの損失}とよび，次の節で別に扱う．"),
    ("figure", "図D-1　灯台からの距離と光の強さ．実線は晴れた夜，破線は霧の夜を示す．縦軸は岸壁での値{i:L}{_:0}を1とした比である．"),
    ("head", "2　潮位の表の読み方"),
    ("para", "　潮位の表は左から時刻，潮位，風向きの順に並ぶ．時刻は灯台の時計によるもので，町の時計より七分だけ遅れている．換算を忘れると，"
             "満潮の時刻が隣の行の値と入れ替わって見えることがある．"),
    ("table", [("時刻", "潮位（cm）", "風向き"), ("18:00", "112", "東"), ("21:00", "146", "北東"), ("24:00", "98", "北")]),
    ("para", "　表の数字を眺めるだけでも，潮位の高い時刻に東寄りの風が多いことに気づく．これは偶然ではなく，湾の口が東に開いているためである．"
             "風が水を押しこみ，湾の奥で水面が10{^:−1} mほど持ち上がる．{b:n}·{b:v}の符号に注意すれば，向きの議論もこの範囲で足りる．"),
    ("para", "　最後に，練習用の紙面として，同じ語が左右の頁に現れるようにしてある．減光距離は左右どちらの頁にもあるので，"
             "前後の文を確かめること．"),
    ("note", "＊　帳面の番号は架空のもので，続き番号に意味はない．"),
]


@dataclass
class DemoLine:
    sheet: int
    side: str
    no: int | None  # line number a reader would count on paper; None outside the body text
    role: str  # body | header | folio | slug | figure
    text: str
    cells: list[tuple[str, float, float, float, float]]  # char, x0, x1, baseline, size


@dataclass
class CleanDemo:
    path: str
    width: float
    height: float
    lines: list[DemoLine] = field(default_factory=list)
    underlined: list[dict] = field(default_factory=list)  # typeset emphasis: sheet, side, text, lines
    folios: list[tuple[str, str]] = field(default_factory=lambda: [("10", "11"), ("12", "13")])

    def rects(self, text: str, sheet: int = 1, side: str | None = None, nth: int = 0) -> list[list[float]]:
        """Ink boxes of the nth occurrence of `text`, one per line, from the layout itself."""
        cells = [(ln, c) for ln in self.lines if ln.sheet == sheet and side in (None, ln.side) and ln.role in ("body", "figure") for c in ln.cells if not c[0].isspace()]
        joined, wanted = "".join(c[0] for _, c in cells), "".join(text.split())
        at = -1
        for _ in range(nth + 1):
            at = joined.index(wanted, at + 1)
        out: dict[int, list[float]] = {}
        for ln, (_, x0, x1, base, size) in cells[at:at + len(wanted)]:
            box = [x0, base - 0.88 * size, x1, base + 0.12 * size]
            r = out.setdefault(id(ln), box)
            r[:] = [min(r[0], box[0]), min(r[1], box[1]), max(r[2], box[2]), max(r[3], box[3])]
        return list(out.values())


@dataclass
class PenMark:
    sheet: int
    kind: str  # underline | circle | leader | note
    target: str  # word it refers to
    side: str
    points: list[tuple[float, float]]  # stroke, canonical coordinates of the scan
    rect: list[float]
    tip: tuple[float, float] | None  # end that touches the text
    clean_rect: list[float]  # the word, canonical coordinates of the clean sheet


@dataclass
class ScanDemo:
    path: str
    clean_path: str
    angle_deg: float
    shift_pt: tuple[float, float]
    warp_pt: float
    lead_sheets: int  # sheets before the first one that has a clean counterpart
    marks: list[PenMark] = field(default_factory=list)

    def to_clean(self, x: float, y: float) -> tuple[float, float]:
        """Scan -> clean, exact."""
        a = math.radians(self.angle_deg)
        dx, dy = x - SCAN_W / 2 - self.shift_pt[0], y - SCAN_H / 2 - self.shift_pt[1]
        u = math.cos(a) * dx + math.sin(a) * dy + SHEET_W / 2
        v = -math.sin(a) * dx + math.cos(a) * dy + SHEET_H / 2
        return u + self.warp_pt * math.sin(y / 97.0), v + self.warp_pt * math.sin(x / 131.0)

    def to_scan(self, x: float, y: float) -> tuple[float, float]:
        """Clean -> scan, by fixed-point iteration (converges far below 0.001 pt)."""
        a = math.radians(self.angle_deg)
        sx, sy = x, y
        for _ in range(30):
            u, v = x - self.warp_pt * math.sin(sy / 97.0) - SHEET_W / 2, y - self.warp_pt * math.sin(sx / 131.0) - SHEET_H / 2
            sx = math.cos(a) * u - math.sin(a) * v + SCAN_W / 2 + self.shift_pt[0]
            sy = math.sin(a) * u + math.cos(a) * v + SCAN_H / 2 + self.shift_pt[1]
        return sx, sy


@lru_cache(maxsize=None)
def _font(name: str) -> pymupdf.Font:
    return pymupdf.Font(name)


def _font_for(ch: str, style: str) -> pymupdf.Font:
    if style in _ROMAN and _font(_ROMAN[style]).has_glyph(ord(ch)):
        return _font(_ROMAN[style])
    return _font("cjk")


def _parse(markup: str) -> list[tuple[str, str, str]]:
    """Markup -> (char, style, ruby); ruby sits on the first character of its base."""
    out, i = [], 0
    while i < len(markup):
        if markup[i] == "{":
            style, end = markup[i + 1], markup.index("}", i)
            body = markup[i + 3:end]
            if style == "r":
                base, ruby = body.split("|")
                out += [(c, "r", ruby if k == 0 else "") for k, c in enumerate(base)]
            else:
                out += [(c, style, "") for c in body]
            i = end + 1
        else:
            out.append((markup[i], "", ""))
            i += 1
    return out


class _Page:
    """One spread being written; collects the truth while it draws."""

    def __init__(self, demo: CleanDemo, page, sheet: int):
        self.demo, self.page, self.sheet = demo, page, sheet
        self.tw = pymupdf.TextWriter(page.rect)
        self.no = {"left": 0, "right": 0}
        self.y = {"left": FIRST_BASELINE, "right": FIRST_BASELINE}
        self.x = {"left": TRIM[0] + 52.0, "right": GUTTER + 53.0}

    def run(self, chars, x, y, size, side, role, no=None) -> DemoLine:
        line = DemoLine(self.sheet, side, no, role, "".join(c for c, _, _ in chars), [])
        rule_x: list[float] = []
        for i, (c, style, ruby) in enumerate(chars):
            font = _font_for(c, style)
            sz, dy = (size * 0.6, -size * 0.35) if style == "^" else (size * 0.6, size * 0.15) if style == "_" else (size, 0.0)
            w = font.glyph_advance(ord(c)) * sz
            if not c.isspace():
                self.tw.append((x, y + dy), c, font=font, fontsize=sz)
            if ruby:
                n = next((k for k in range(i, len(chars)) if chars[k][1] != "r"), len(chars)) - i
                rs = size / 2
                rx = x + (n * size - len(ruby) * rs) / 2
                for k, rc in enumerate(ruby):
                    self.tw.append((rx + k * rs, y - size * 0.92), rc, font=_font("cjk"), fontsize=rs)
            line.cells.append((c, x, x + w, y + dy, sz))
            if style == "u":
                rule_x += [x, x + w]
            x += w
            if style == "u" and (i + 1 == len(chars) or chars[i + 1][1] != "u"):
                self.rule(min(rule_x), y + 2.2, max(rule_x), 0.3)
                rule_x = []
        self.demo.lines.append(line)
        return line

    def rule(self, x0, y, x1, width):
        self.page.draw_line((x0, y), (x1, y), color=(0, 0, 0), width=width)

    def wrap(self, chars, width, size):
        """Greedy line breaking; closing punctuation may hang past the margin, as in Japanese typesetting."""
        lines, cur, x = [], [], 0.0
        for ch in chars:
            w = _font_for(ch[0], ch[1]).glyph_advance(ord(ch[0])) * size * (0.6 if ch[1] in ("^", "_") else 1.0)
            if cur and x + w > width + 0.01 and ch[0] not in _CLOSING:
                lines.append(cur)
                cur, x = [], 0.0
            cur.append(ch)
            x += w
        return lines + [cur]

    def body_line(self, chars, side, size=BODY, dx=0.0):
        self.no[side] += 1
        line = self.run(chars, self.x[side] + dx, self.y[side], size, side, "body", self.no[side])
        self.y[side] += LEADING
        return line

    def para(self, markup, side):
        """A paragraph; underlined phrases are recorded with the line numbers they occupy."""
        chars, phrase = _parse(markup), None
        for row in self.wrap(chars, MEASURE, BODY):
            self.body_line(row, side)
            for c, style, _ in row:
                if style != "u":
                    phrase = None
                    continue
                if phrase is None:
                    phrase = {"sheet": self.sheet, "side": side, "text": "", "lines": []}
                    self.demo.underlined.append(phrase)
                phrase["text"] += c
                if self.no[side] not in phrase["lines"]:
                    phrase["lines"].append(self.no[side])

    def equation(self, label, side):
        """L = q / (4 pi r^2) e^(-kr), centred, with a fraction bar and the number at the right margin."""
        self.no[side] += 1
        y, x = self.y[side] + 6.0, self.x[side] + 105.0
        cells: list = []

        def put(text, style, px, py, size=BODY):
            for c in text:
                f = _font_for(c, style)
                w = f.glyph_advance(ord(c)) * size
                if not c.isspace():
                    self.tw.append((px, py), c, font=f, fontsize=size)
                    cells.append((c, px, px + w, py, size))
                px += w
            return px

        px = put("L", "i", x, y)
        px = put(" = ", "n", px, y)
        put("q", "i", px + 12, y - 6.5)
        e = put("r", "i", put("4π", "n", px + 3, y + 7.5), y + 7.5)
        e = put("2", "n", e, y + 4.5, 5.4)
        self.rule(px, y - 2.8, e + 2, 0.3)
        e = put("e", "n", e + 4, y)
        e = put("−", "n", e, y - 4, 5.4)
        put("kr", "i", e, y - 4, 5.4)
        put(f"（{label}）", "", self.x[side] + MEASURE - 38, y)
        self.demo.lines.append(DemoLine(self.sheet, side, self.no[side], "body", "".join(c[0] for c in cells), cells))
        self.y[side] = y + 26.0

    def figure(self, caption, side):
        x0, top = self.x[side] + 60, self.y[side] - 4
        p, base = self.page, top + 86
        p.draw_line((x0, top), (x0, base), width=0.5)
        p.draw_line((x0, base), (x0 + 190, base), width=0.5)
        for k in range(5):  # tick marks and labels
            tx = x0 + 45 * k
            p.draw_line((tx, base), (tx, base + 3), width=0.5)
            self.run([(c, "", "") for c in str(k)], tx - 2, base + 11, 7.0, side, "figure")
        self.run([(c, "", "") for c in "距離（km）"], x0 + 75, base + 21, 7.0, side, "figure")
        for k_fog, dashes in ((0.012, None), (0.03, "[3 2] 0")):
            pts = [(x0 + t, base - 80 * math.exp(-k_fog * t)) for t in range(0, 186, 6)]
            p.draw_polyline(pts, width=0.7, dashes=dashes)
        side_label = pymupdf.TextWriter(p.rect)  # axis title turned by 90 degrees
        at = pymupdf.Point(x0 - 10, base - 20)
        side_label.append(at, "光の強さ", font=_font("cjk"), fontsize=7.0)
        side_label.write_text(p, morph=(at, pymupdf.Matrix(90)))
        y = base + 35
        for row in self.wrap(_parse(caption), MEASURE, 7.5):
            self.run(row, self.x[side], y, 7.5, side, "figure")
            y += 11.5
        self.y[side] = y + 14

    def table(self, rows, side):
        x0, y = self.x[side] + 40, self.y[side] + 3
        self.rule(x0, y - 9, x0 + 230, 0.5)
        for i, row in enumerate(rows):
            for k, cell in enumerate(row):
                self.run([(c, "", "") for c in cell], x0 + 8 + 80 * k, y, 7.5, side, "figure")
            if i == 0:
                self.rule(x0, y + 3.5, x0 + 230, 0.3)
            y += 12
        self.rule(x0, y - 8.5, x0 + 230, 0.5)
        self.y[side] = y + 12

    def note(self, text, side):
        y = TRIM[3] - 62.0
        self.rule(self.x[side], y - 11, self.x[side] + 70, 0.3)
        self.no[side] += 1
        self.run(_parse(text), self.x[side], y, 7.0, side, "body", self.no[side])

    def furniture(self, folios, header):
        def plain(s):
            return [(c, "", "") for c in s]

        for side, text in header.items():
            w = sum(_font("cjk").glyph_advance(ord(c)) for c in text) * 7
            x = self.x[side] if side == "left" else self.x[side] + MEASURE - w
            self.run(plain(text), x, TRIM[1] + 44, 7.0, side, "header")
        for side, folio in folios.items():
            if folio:
                x = self.x["left"] if side == "left" else self.x["right"] + MEASURE - 9
                self.run(plain(folio), x, TRIM[3] - 40, 7.0, side, "folio")
        name = "-".join(f for f in folios.values() if f)
        self.run(plain("架空の本.indd   " + name), TRIM[0] + 10, SHEET_H - 8, 6.0, "left", "slug")
        self.run(plain("2026/01/02   10:00"), TRIM[2] - 60, SHEET_H - 8, 6.0, "right", "slug")
        self.crop_marks()

    def crop_marks(self):
        """Double corner marks (trim and 9 pt bleed) and centre marks, all outside the paper that remains."""
        x0, y0, x1, y1 = TRIM
        for x, sx in ((x0, -1), (x1, 1)):
            for y, sy in ((y0, -1), (y1, 1)):
                for d in (0.0, 9.0):
                    self.page.draw_line((x + sx * d, y + sy * 12), (x + sx * d, y + sy * 34), width=0.3)
                    self.page.draw_line((x + sx * 12, y + sy * d), (x + sx * 34, y + sy * d), width=0.3)
        cy = (y0 + y1) / 2
        for y, s in ((y0, -1), (y1, 1)):
            self.page.draw_line((GUTTER, y + s * 12), (GUTTER, y + s * 30), width=0.3)
            self.page.draw_line((GUTTER - 20, y + s * 16), (GUTTER + 20, y + s * 16), width=0.3)
        for x, s in ((x0, -1), (x1, 1)):
            self.page.draw_line((x + s * 12, cy), (x + s * 30, cy), width=0.3)
            self.page.draw_line((x + s * 16, cy - 20), (x + s * 16, cy + 20), width=0.3)

    def blocks(self, blocks, side):
        for kind, content in blocks:
            if kind == "head":
                self.y[side] += 6 if self.no[side] else 0
                self.body_line(_parse(content), side, size=10.0, dx=9.0)
                self.y[side] += 6
            else:
                {"para": self.para, "eq": self.equation, "figure": self.figure, "table": self.table, "note": self.note}[kind](content, side)


def make_clean(path, duplicate: bool = False) -> CleanDemo:
    """Write the clean demo proof. `duplicate` adds a second 実行半径 to each leaf of sheet 1 (test 04)."""
    demo = CleanDemo(str(path), SHEET_W, SHEET_H)
    doc = pymupdf.open()
    for sheet in (1, 2):
        page = doc.new_page(width=SHEET_W, height=SHEET_H)
        pg = _Page(demo, page, sheet)
        if sheet == 1:
            for side in ("left", "right"):
                for text in SHEET1[side] + ([DUPLICATE_LINE] if duplicate else []):
                    pg.para(text, side)
        else:
            # the right leaf is written first, as page-layout programs sometimes do
            pg.blocks(RIGHT2, "right")
            pg.blocks(LEFT2, "left")
        pg.furniture(dict(zip(("left", "right"), demo.folios[sheet - 1])), {"left": "第D章　架空の灯台", "right": f"{sheet}　練習用の紙面"})
        pg.tw.write_text(page)
        page.set_trimbox(pymupdf.Rect(TRIM))
    doc.set_metadata({"title": "架空の校正刷り", "producer": "", "creator": "", "creationDate": DATE, "modDate": DATE})
    doc.subset_fonts()
    Path(path).write_bytes(doc.tobytes(garbage=3, deflate=True, no_new_id=True))
    return demo


# ---------------------------------------------------------------- scan


def _pen_plan() -> list[tuple[int, str, str, str]]:
    """(clean sheet, side, word, kind) of the strokes an editor might make."""
    return [
        (1, "left", "実行半径", "underline"),
        (1, "right", "校閲照会", "circle"),
        (2, "left", "曇り硝子", "circle"),
        (2, "left", "真夜中に濃く", "underline"),
        (2, "right", "風向き", "circle"),
        (2, "right", "湾の奥", "underline"),
    ]


def _layout(near) -> CleanDemo:
    """The layout of the standard demo, for the positions of its words; leaves no file behind."""
    tmp = Path(near).with_suffix(".layout.tmp")
    try:
        return make_clean(tmp)
    finally:
        tmp.unlink(missing_ok=True)


def make_marked_scan(path, clean_path, angle_deg: float = 0.8, shift_pt: tuple[float, float] = (6.0, -4.0),
                     noise: float = 6.0, red_marks: bool = True, warp_pt: float = 0.0, lead_sheets: int = 0, seed: int = 1) -> ScanDemo:
    """200 dpi image-only copy of `clean_path` on B4 paper, turned clockwise by `angle_deg` about its centre.

    `shift_pt` moves the centre, `noise` is the grey-level sigma, `warp_pt` adds a smooth distortion
    like that of a sheet feeder, `lead_sheets` puts pages in front that have no clean counterpart.
    Sheets with red ink become colour JPEG, the others 1-bit PNG. The result knows the exact mapping
    in both directions and the true place of every stroke. `red_marks` needs a file from `make_clean`.
    """
    import cv2
    import numpy as np

    rng = np.random.default_rng(seed)
    out = ScanDemo(str(path), str(clean_path), angle_deg, (float(shift_pt[0]), float(shift_pt[1])), warp_pt, lead_sheets)
    layout = _layout(path) if red_marks else None
    scale, over = SCAN_DPI / 72, 2
    w, h = round(SCAN_W * scale), round(SCAN_H * scale)
    # scan pixel centres -> clean pixel centres of an oversampled rendering
    xs, ys = np.meshgrid((np.arange(w * over) + 0.5) / (scale * over), (np.arange(h * over) + 0.5) / (scale * over))
    a = math.radians(angle_deg)
    dx, dy = xs - SCAN_W / 2 - shift_pt[0], ys - SCAN_H / 2 - shift_pt[1]
    mx = math.cos(a) * dx + math.sin(a) * dy + SHEET_W / 2 + warp_pt * np.sin(ys / 97.0)
    my = -math.sin(a) * dx + math.cos(a) * dy + SHEET_H / 2 + warp_pt * np.sin(xs / 131.0)
    mapx, mapy = (mx * scale * over - 0.5).astype(np.float32), (my * scale * over - 0.5).astype(np.float32)

    src = pymupdf.open(stream=Path(clean_path).read_bytes(), filetype="pdf")
    doc = pymupdf.open()

    def add(grey, strokes):
        page = doc.new_page(width=SCAN_W, height=SCAN_H)
        if noise:
            grey = np.clip(grey.astype(np.float32) + rng.normal(0, noise, grey.shape), 0, 255).astype(np.uint8)
        if strokes:
            img = cv2.cvtColor(grey, cv2.COLOR_GRAY2BGR)
            for pts, width in strokes:
                p = np.round((np.array(pts) * scale - 0.5) * 16).astype(np.int32).reshape(-1, 1, 2)
                cv2.polylines(img, [p], False, (52, 38, 196), max(1, round(width * scale)), cv2.LINE_AA, shift=4)
            data = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes()
        else:
            data = cv2.imencode(".png", np.where(grey < 140, 0, 255).astype(np.uint8), [cv2.IMWRITE_PNG_BILEVEL, 1])[1].tobytes()
        page.insert_image(page.rect, stream=data)

    for k in range(lead_sheets):
        blank = np.full((h, w), 255, np.uint8)
        for r in range(12 + 5 * k):  # grey bars standing in for the lines of an unrelated text
            y0 = round((150 + 16 * r) * scale)
            blank[y0:y0 + 14, round(120 * scale):round((400 - 11 * ((r * 7 + k) % 9)) * scale)] = 90
        add(blank, None)
    for page in src:
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale * over, scale * over), colorspace=pymupdf.csGRAY, annots=False)
        img = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.stride)[:, :pix.w]
        big = cv2.remap(img, mapx, mapy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=255)
        grey = cv2.resize(big, (w, h), interpolation=cv2.INTER_AREA)
        strokes = []
        for s, side, word, kind in _pen_plan() if red_marks else []:
            if s == page.number + 1:
                new = _pen_strokes(out, layout, lead_sheets + s, s, side, word, kind, rng)
                out.marks += new
                strokes += [(m.points, 1.1) for m in new]
        add(grey, strokes)
    doc.set_metadata({"producer": "", "creator": "", "creationDate": DATE, "modDate": DATE})
    Path(path).write_bytes(doc.tobytes(deflate=True, no_new_id=True))
    return out


def _pen_strokes(scan: ScanDemo, layout: CleanDemo, sheet: int, clean_sheet: int, side: str, word: str, kind: str, rng) -> list[PenMark]:
    """A stroke at the word, a leader line to the outer margin and a scribble there."""
    x0, y0, x1, y1 = layout.rects(word, clean_sheet, side)[0]

    def wobble(n, amp):
        return rng.normal(0, amp, n).cumsum() * 0.3

    if kind == "circle":
        cx, cy, rx, ry = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2 + 4, (y1 - y0) / 2 + 3
        j = wobble(41, 0.25)
        turn = [k / 40 * 2.05 * math.pi - 0.4 for k in range(41)]
        pts = [(cx + (rx + j[i]) * math.cos(v), cy + (ry + j[i]) * math.sin(v)) for i, v in enumerate(turn)]
        start = (x0 - 4, cy) if side == "left" else (x1 + 4, cy)
    else:
        j = wobble(20, 0.3)
        pts = [(x0 + (x1 - x0) * i / 19, y1 + 1.8 + j[i]) for i in range(20)]
        start = pts[0] if side == "left" else pts[-1]
    margin = TRIM[0] + 34 if side == "left" else TRIM[2] - 34
    j = wobble(25, 0.4)
    leader = [(start[0] + (margin - start[0]) * i / 24, start[1] - 14 * math.sin(math.pi * i / 48) + j[i] * i / 24) for i in range(25)]
    end, outward = leader[-1], -1 if side == "left" else 1
    scribble = [(end[0] + outward * (3 + 0.55 * i), end[1] + 5 * math.sin(i * 1.3) + 0.12 * i) for i in range(40)]
    marks = []
    for name, stroke, tip in ((kind, pts, None), ("leader", leader, start), ("note", scribble, None)):
        mapped = [tuple(map(float, scan.to_scan(*p))) for p in stroke]
        px, py = [p[0] for p in mapped], [p[1] for p in mapped]
        marks.append(PenMark(sheet, name, word, side, mapped, [min(px), min(py), max(px), max(py)],
                             tuple(map(float, scan.to_scan(*tip))) if tip else None, [x0, y0, x1, y1]))
    return marks


# ---------------------------------------------------------------- annotated copy


def make_marked_annotated(path, clean_path) -> list[dict]:
    """Copy of the clean proof with an earlier reader's comments, structured the way Acrobat writes them.

    A highlight with a comment, a reply to it, and a replacement: a caret carrying the new text with a
    strike-out grouped to it (/IRT, /RT /Group). Returns one record per annotation.
    """
    doc = pymupdf.open(stream=Path(clean_path).read_bytes(), filetype="pdf")
    layout = _layout(path)
    records: list[dict] = []

    def finish(page, annot, key, contents, colour, subject=""):
        annot.set_info(title=AUTHOR, content=contents, creationDate=DATE, modDate=DATE, subject=subject)
        annot.set_colors(stroke=colour)
        annot.set_flags(pymupdf.PDF_ANNOT_IS_PRINT)
        annot.update()
        doc.xref_set_key(annot.xref, "NM", f"(demo-{key})")
        records.append({"key": key, "sheet": page.number + 1, "xref": annot.xref, "type": annot.type[1], "contents": contents,
                        "author": AUTHOR, "rect": [round(v, 3) for v in annot.rect], "reply_to": None, "group": False})
        return records[-1]

    page = doc[0]
    word = pymupdf.Rect(layout.rects("校閲照会", 1, "right")[0])
    hl = finish(page, page.add_highlight_annot(word), "highlight", "この表記のままでよいですか。", (1, 0.82, 0))
    reply = finish(page, page.add_text_annot((TRIM[2] - 40, word.y0 - 4), "表記は確認中です。"), "reply", "表記は確認中です。", (1, 0.82, 0))
    doc.xref_set_key(reply["xref"], "IRT", f"{hl['xref']} 0 R")
    doc.xref_set_key(reply["xref"], "RT", "/R")
    reply["reply_to"] = "highlight"

    page = doc[1]
    word = pymupdf.Rect(layout.rects("真夜中", 2, "left")[0])
    caret = finish(page, page.add_caret_annot(pymupdf.Point(word.x1, word.y1 - 3)), "caret", "夜半", (0.97, 0.39, 0.39), "テキストを置換")
    doc.xref_set_key(caret["xref"], "IT", "/Replace")
    strike = finish(page, page.add_strikeout_annot(word), "strikeout", "", (0.97, 0.39, 0.39), "テキストを置換")
    doc.xref_set_key(strike["xref"], "IRT", f"{caret['xref']} 0 R")
    doc.xref_set_key(strike["xref"], "RT", "/Group")
    doc.xref_set_key(strike["xref"], "IT", "/StrikeOutTextEdit")
    strike.update(reply_to="caret", group=True)
    Path(path).write_bytes(doc.tobytes(garbage=0, deflate=True, no_new_id=True))
    return records
