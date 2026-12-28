"""English/Japanese alignment, tested on an invented bilingual book (no text from any real proof)."""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field

import pymupdf
import pytest
from docx import Document

from efb_proofreader import bilingual as bl
from efb_proofreader.textlayer import extract_sheet

# ---------------------------------------------------------------- an invented book

NOUNS = [("river", "川"), ("bridge", "橋"), ("mountain", "山"), ("harbour", "港"), ("garden", "庭園"), ("lantern", "提灯"), ("railway", "鉄道"), ("market", "市場"),
         ("library", "図書館"), ("orchard", "果樹園"), ("lighthouse", "灯台"), ("village", "村落"), ("windmill", "風車"), ("quarry", "採石場"), ("ferry", "渡し船"), ("canal", "運河"),
         ("meadow", "草原"), ("workshop", "工房"), ("granary", "穀物倉"), ("reservoir", "貯水池"), ("observatory", "天文台"), ("tunnel", "隧道"), ("vineyard", "葡萄畑"), ("glacier", "氷河")]
VERBS = [("supports", "を支える"), ("crosses", "を横切る"), ("overlooks", "を見下ろす"), ("replaces", "に取って代わる"), ("protects", "を守る"), ("feeds", "に水を送る"),
         ("surrounds", "を取り囲む"), ("resembles", "に似ている"), ("precedes", "に先立つ"), ("outlasts", "より長く残る")]
ADJS = [("ancient", "古代の"), ("narrow", "狭い"), ("painted", "塗装された"), ("silent", "静かな"), ("northern", "北側の"), ("wooden", "木製の"), ("crowded", "混雑した"),
        ("remote", "人里離れた"), ("restored", "修復された"), ("flooded", "水没した"), ("private", "私有の"), ("famous", "有名な")]
ENDS = [("during the winter", "冬のあいだ"), ("after the harvest", "収穫のあとで"), ("before sunrise", "日の出前に"), ("in most seasons", "ほとんどの季節に"),
        ("according to old maps", "古い地図によれば"), ("without any visible damage", "目立った損傷もなく")]
NAMES = ["Abbot", "Brenner", "Castell", "Dorning", "Ellwood", "Farrow", "Gantry", "Hollis"]
OLDER = [("を支える", "を支持する"), ("古代の", "昔の"), ("に似ている", "と類似する"), ("ほとんどの季節に", "大半の季節において"), ("を守る", "を保護する"), ("，", "、"), ("．", "。")]


@dataclass
class Item:
    kind: str  # heading | body | caption | equation | reference | note
    en: str
    ja: str
    no: str = ""
    en_at: list = field(default_factory=list)  # (sheet, y0, y1) per line
    ja_at: list = field(default_factory=list)  # (sheet, side, y) per line


def sentence(rng) -> tuple[str, str]:
    a, b, c, d = rng.choice(ADJS), rng.choice(NOUNS), rng.choice(ADJS), rng.choice(NOUNS)
    v, e = rng.choice(VERBS), rng.choice(ENDS)
    return f"The {a[0]} {b[0]} {v[0]} the {c[0]} {d[0]} {e[0]}.", f"{e[1]}{a[1]}{b[1]}は{c[1]}{d[1]}{v[1]}．"


def chapter(n: int, seed: int, paragraphs: int = 26) -> list[Item]:
    rng = random.Random(seed)
    title = [("Bridges and Harbours", "橋と港"), ("Gardens of the North", "北の庭園"), ("Lanterns at Night", "夜の提灯")][n - 1]
    out = [Item("title", title[0], f"第{n}章　{title[1]}")]
    eq = fig = sec = 0
    for k in range(paragraphs):
        if k % 7 == 0:
            sec += 1
            a, b = rng.choice(ADJS), rng.choice(NOUNS)
            out.append(Item("heading", f"{sec} The {a[0].title()} {b[0].title()}", f"{sec}　{a[1]}{b[1]}", str(sec)))
        en, ja = zip(*(sentence(rng) for _ in range(rng.randint(3, 8))))
        en, ja = list(en), list(ja)
        if rng.random() < 0.5:
            name, year = rng.choice(NAMES), rng.randint(1950, 1999)
            en.append(f"This was first described by {name} ({year}).")
            ja.append(f"これは{name}（{year}）が最初に記した．")
        if eq and rng.random() < 0.6:
            en.append(f"Equation ({n}.{eq}) gives the height.")
            ja.append(f"高さは式（{n}.{eq}）で与えられる．")
        if fig and rng.random() < 0.6:
            en.append(f"An example is shown in fig. {n}-{fig}.")
            ja.append(f"その例を図{n}-{fig}に示す．")
        out.append(Item("body", " ".join(en), "".join(ja)))
        if k % 6 == 3:
            eq += 1
            out.append(Item("equation", f"H = {eq + 1}w + b", f"H＝{eq + 1}w＋b", f"{n}.{eq}"))
        if k % 6 == 5:
            fig += 1
            s, t = sentence(rng), sentence(rng)
            out.append(Item("caption", f"Figure {n}-{fig} {s[0]} {t[0]}", f"図{n}-{fig}　{s[1]}{t[1]}", f"{n}-{fig}"))
    out.append(Item("heading", "References", "引用文献"))
    for name in NAMES:
        t = sentence(rng)[0]
        ref = f"{name} AB, {rng.randint(1950, 1999)}, {t} Journal of Invented Places {rng.randint(1, 90)}: {rng.randint(1, 400)}-{rng.randint(401, 900)}."
        out.append(Item("reference", ref, ref))
    return out


class EnglishBook:
    W, H, L, R, TOP, BOTTOM, PITCH = 430, 666, 36, 397, 57, 640, 13

    def __init__(self):
        self.doc = pymupdf.open()
        self.ranges = {}

    def page(self, head: str = ""):
        self.p = self.doc.new_page(width=self.W, height=self.H)
        if head:
            even = len(self.doc) % 2 == 0
            self.p.insert_text((self.L, 30), str(len(self.doc)) if even else head, fontsize=8, fontname="tiro")
            self.p.insert_text((250, 30), "A Book of Places" if even else str(len(self.doc)), fontsize=8, fontname="tiro")
        self.y = self.TOP

    def line(self, x, text, size=10.3, step=None):
        self.p.insert_text((x, self.y), text, fontsize=size, fontname="tiro")
        at = (len(self.doc), self.y - 8, self.y + 2)
        self.y += step or self.PITCH
        return at

    def wrap(self, text, width, size, first=0):
        words, lines, cur = text.split(), [], ""
        for w in words:
            avail = width - (first if not lines else 0)
            if pymupdf.get_text_length(f"{cur} {w}".strip(), "tiro", size) <= avail:
                cur = f"{cur} {w}".strip()
                continue
            if len(w) > 8 and w.isalpha() and pymupdf.get_text_length(f"{cur} {w[:4]}-", "tiro", size) <= avail:
                lines.append(f"{cur} {w[:4]}-")
                cur = w[4:]
            else:
                lines.append(cur)
                cur = w
        return lines + [cur]

    def chapter(self, key, items, opening, head):
        first = len(self.doc) + 1
        self.page()
        self.p.insert_text((72, 30), opening, fontsize=11, fontname="tiro")
        refs = False
        for it in items:
            if it.kind == "title":
                self.y = 73
                it.en_at.append(self.line(72, it.en, 14, 150))
                continue
            if it.kind == "note":
                continue
            refs = refs or it.en == "References"
            size = 8.1 if it.kind == "caption" or refs and it.kind == "reference" else 10.3
            step = 10.8 if size < 9 else self.PITCH
            indent = 12 if it.kind == "body" else 0
            if it.kind == "equation":
                lines = [None]
            else:
                lines = self.wrap(it.en, self.R - self.L, size, indent)
            if it.kind in ("heading", "caption", "equation"):
                need = 40 + len(lines) * step + (90 if it.kind == "caption" else 0)
                if self.y + need > self.BOTTOM:
                    self.page(head)
                else:
                    self.y += 14
                if it.kind == "caption":
                    self.p.draw_rect((self.L + 40, self.y - 8, self.R - 40, self.y + 70))
                    self.p.insert_text((self.L + 60, self.y + 30), "w", fontsize=7)
                    self.y += 86
            for i, text in enumerate(lines):
                if self.y > self.BOTTOM:
                    self.page(head)
                if it.kind == "equation":
                    self.p.insert_text((self.R - 26, self.y), f"({it.no})", fontsize=10.3, fontname="tiro")
                    it.en_at.append(self.line(120, it.en, 10.3))
                else:
                    x = self.L + (indent if i == 0 else 12 if it.kind == "reference" and i else 0)
                    it.en_at.append(self.line(x, text, size, step))
            if it.kind in ("heading", "caption", "equation"):
                self.y += 12
        self.ranges[key] = (first, len(self.doc))


class JapaneseProof:
    """Spreads of two leaves, 35 characters to the line."""

    def __init__(self):
        self.doc = pymupdf.open()
        self.side = "right"
        self.new_leaf()

    def new_leaf(self):
        if self.side == "right":
            self.p = self.doc.new_page(width=912, height=669)
            self.side = "left"
        else:
            self.side = "right"
        self.x0 = 89 if self.side == "left" else 509
        self.y = 104

    def put(self, dx, text, size=9.0, step=16.0):
        if self.y > 572:
            self.new_leaf()
        self.p.insert_text((self.x0 + dx, self.y), text, fontsize=size, fontname="japan")
        at = (len(self.doc), self.side, self.y - size * 0.4)
        self.y += step
        return at

    def add(self, items):
        for it in items:
            if it.kind == "title":
                it.ja_at.append(self.put(0, it.ja, 13, 60))
            elif it.kind == "heading":
                self.y += 14
                it.ja_at.append(self.put(9, it.ja, 10, 30))
            elif it.kind == "equation":
                self.y += 8
                if self.y > 560:
                    self.new_leaf()
                self.p.insert_text((self.x0 + 275, self.y), f"（{it.no}）", fontsize=9, fontname="japan")
                it.ja_at.append(self.put(40, it.ja, 9, 24))
            elif it.kind in ("caption", "note", "reference"):
                self.y += 10
                size, n = 7.5, 42 if it.kind != "reference" else 78
                rows = [it.ja[i:i + n] for i in range(0, len(it.ja), n)]
                if self.y + 80 + 12 * len(rows) > 572:
                    self.new_leaf()
                if it.kind == "caption":
                    self.p.draw_rect((self.x0 + 40, self.y - 6, self.x0 + 270, self.y + 56))
                    self.y += 70
                for i, r in enumerate(rows):
                    it.ja_at.append(self.put(15 if it.kind == "reference" and i else 0, r, size, 11.5))
                self.y += 10
            else:
                text, first = it.ja, True
                while text:
                    n = 34 if first else 35
                    it.ja_at.append(self.put(9 if first else 0, text[:n]))
                    text, first = text[n:], False


def draft_docx(path, items, rng, drop=0.0, lead="en"):
    """The working draft: older wording, alternating paragraphs, captions sometimes parked after the text."""
    doc = Document()
    i = 0
    rows = [it for it in items if it.kind not in ("equation", "note", "reference")]

    def old(t):
        for a, b in OLDER:
            t = t.replace(a, b)
        return t

    while i < len(rows):
        it = rows[i]
        if rng.random() < drop:
            i += 1
            continue
        if i + 1 < len(rows) and rows[i + 1].kind == "caption":  # two English, then two Japanese in another order
            group = [it.en, rows[i + 1].en, old(rows[i + 1].ja), old(it.ja)]
            i += 2
        else:
            group = [it.en, old(it.ja)] if lead == "en" else [old(it.ja), it.en]
            i += 1
        for t in group:
            doc.add_paragraph(t)
        if rng.random() < 0.3:
            doc.add_paragraph("")
    for it in items:
        if it.kind == "reference":
            doc.add_paragraph(it.en)
    doc.save(path)


@pytest.fixture(scope="module")
def book(tmp_path_factory):
    d = tmp_path_factory.mktemp("book")
    chapters = {n: chapter(n, 100 + n) for n in (1, 2, 3)}
    # a translator's note and a paragraph that only the Japanese edition has
    extra = Item("body", "", "この段落は日本語版だけのために新しく書き下ろしたもので，天気予報や自転車の修理，朝食の献立といった，原書にはまったく現れない話題を順に取り上げて説明している．" * 2)
    note = Item("note", "", "1）訳者注：この語は日本では別の意味で使われることがあるため注意されたい．")
    where = [i for i, it in enumerate(chapters[2]) if it.kind == "body"]
    chapters[2].insert(where[8] + 1, extra)
    chapters[2].insert(where[4] + 1, note)
    en = EnglishBook()
    for _ in range(3):
        en.page()
        en.line(36, "Contents and other preliminary matter of the book")
    for n, items in chapters.items():
        en.chapter(f"ch{n:02d}", [it for it in items if it.en or it.kind == "title"], str(n), items[0].en)
    en.chapter("app-A", [Item("title", "Useful Tables", "")] + [Item("body", " ".join(sentence(random.Random(9 + k))[0] for _ in range(6)), "") for k in range(14)], "APPENDIX A", "Useful Tables")
    path = d / "english.pdf"
    en.doc.set_toc([[1, "Cover", 1]] + [[2, f"{i:04d}", i] for i in range(1, len(en.doc) + 1)])
    en.doc.save(path)
    ja = JapaneseProof()
    ja.add(chapters[2])
    sheets = [extract_sheet(p) for p in pymupdf.open(stream=ja.doc.tobytes(), filetype="pdf")]
    draft_docx(d / "draft.docx", chapters[2], random.Random(5))
    draft_docx(d / "holes.docx", chapters[2], random.Random(6), drop=0.25)
    draft_docx(d / "japanese_first.docx", chapters[2], random.Random(7), lead="ja")
    draft_docx(d / "other.docx", chapters[3], random.Random(8))
    return {"dir": d, "en": path, "ranges": en.ranges, "items": chapters[2], "sheets": sheets, "extra": extra, "note": note}


def judge(book, al, kinds=("body",)):
    """(lines, linked, wrong): every printed line of the proof is looked up and compared with the truth."""
    lines = linked = wrong = 0
    for it in book["items"]:
        if it.kind not in kinds or not it.en:
            continue
        for sheet, side, y in it.ja_at:
            lines += 1
            hit = bl.lookup(al, sheet, side, y).segment
            if hit is None:
                continue
            linked += 1
            places = hit.en.get("parts") or [hit.en]
            if not any(s == p["sheet"] and p["rect"][1] - 3 <= (y0 + y1) / 2 <= p["rect"][3] + 3 for s, y0, y1 in it.en_at for p in places):
                wrong += 1
    return lines, linked, wrong


# ---------------------------------------------------------------- English side

def test_chapter_ranges_from_the_pages(book):
    r = bl.chapter_ranges(book["en"])
    assert {k: v for k, v in r.items() if k != "front"} == book["ranges"]
    assert r["front"] == (1, book["ranges"]["ch01"][0] - 1)


def test_chapter_ranges_from_a_useful_outline(book, tmp_path):
    doc = pymupdf.open(book["en"])
    starts = {k: v[0] for k, v in book["ranges"].items()}
    # one entry points a page too early; the page itself decides
    doc.set_toc([[1, "Chapter 1 Bridges", starts["ch01"]], [1, "Chapter 2 Gardens", starts["ch02"] - 1], [1, "Chapter 3 Lanterns", starts["ch03"]], [1, "Appendix A Tables", starts["app-A"]]])
    doc.save(tmp_path / "o.pdf")
    r = bl.chapter_ranges(tmp_path / "o.pdf")
    assert {k: v for k, v in r.items() if k != "front"} == book["ranges"]


def test_english_paragraphs(book):
    ps = bl.english_paragraphs(book["en"], *book["ranges"]["ch02"])
    truth = [it for it in book["items"] if it.en]
    body = [p for p in ps if p.role == "body"]
    plain = {bl._norm_en(it.en) for it in truth if it.kind == "body"}
    found = {bl._norm_en(p.text) for p in body}
    assert len(plain & found) >= 0.95 * len(plain)
    assert not any("A Book of Places" in p.text for p in ps)
    assert not any("- " in p.text for p in body)  # hyphenation joined
    over = [it for it in truth if it.kind == "body" and len({a[0] for a in it.en_at}) > 1]
    assert over
    for it in over:
        p = next(p for p in body if bl._norm_en(p.text) == bl._norm_en(it.en))
        assert [x["sheet"] for x in p.parts] == sorted({a[0] for a in it.en_at})
    assert [p.number for p in ps if p.role == "caption"] == [it.no for it in truth if it.kind == "caption"]
    assert [p.number for p in ps if p.role == "equation"] == [it.no for it in truth if it.kind == "equation"]
    assert sum(p.role == "reference" for p in ps) == len(NAMES)


def test_labels_survive_misread_digits():
    assert ("fig", "2-1") in bl.tokens("as shown in fig. 2-l.", "en")
    assert ("fig", "2-11") in bl.tokens("as shown in Figure 2·I1 (left)", "en")
    assert ("eq", "1.10") in bl.tokens("with (l.1O) and", "en")
    assert ("fig", "2-1") in bl.tokens("図2-1に示す", "ja")
    assert ("eq", "2.3") in bl.tokens("式（2.3）より", "ja")
    assert ("yr", "1987") in bl.tokens("Hollis（1987）", "ja") and ("w", "hollis") in bl.tokens("Hollis（1987）", "ja")
    assert bl._caption_en("Figul'C 2-7 The old mill") == "f" and bl._caption_en("Table 3-1 Heights") == "t"
    assert bl._caption_en("The bridge 2-7 is old") is None


# ---------------------------------------------------------------- draft

@pytest.mark.parametrize("name", ["draft.docx", "japanese_first.docx"])
def test_draft_pairs(book, name):
    units = bl.draft_units(book["dir"] / name)
    truth = {bl._norm_en(it.en): it for it in book["items"] if it.kind in ("body", "caption")}
    paired = [u for u in units if u.en and u.ja and bl._norm_en(u.en) in truth]
    assert len(paired) >= 0.95 * len(truth)
    for u in paired:
        it = truth[bl._norm_en(u.en)]
        a, b = set(bl._norm_ja(it.ja)), set(bl._norm_ja(u.ja))
        assert len(a & b) > 0.6 * len(a | b), it.en[:40]


# ---------------------------------------------------------------- alignment

def test_alignment_with_draft(book):
    al = bl.align_chapter_full(book["en"], book["ranges"]["ch02"], book["sheets"], book["dir"] / "draft.docx")
    lines, linked, wrong = judge(book, al)
    assert linked >= 0.97 * lines and wrong <= 0.01 * linked
    lines, linked, wrong = judge(book, al, ("caption", "equation", "heading", "reference"))
    assert linked >= 0.9 * lines and wrong == 0
    assert "warning" not in al.stats
    # both routes were at work and mostly agree
    assert sum(s.method == "both" for s in al.segments) > 0.6 * sum(s.role == "body" for s in al.segments)


def test_alignment_without_draft(book):
    al = bl.align_chapter_full(book["en"], book["ranges"]["ch02"], book["sheets"])
    lines, linked, wrong = judge(book, al)
    assert linked >= 0.6 * lines and wrong <= 0.05 * linked


def test_text_route_alone_agrees_with_the_signs(book):
    """The two routes share no evidence, so either one can check the other."""
    a = bl.align_chapter_full(book["en"], book["ranges"]["ch02"], book["sheets"], book["dir"] / "draft.docx", routes=("draft",))
    assert {s.method for s in a.segments if s.role == "body"} <= {"draft", "between"}
    lines, linked, wrong = judge(book, a)
    assert linked >= 0.95 * lines and wrong <= 0.01 * linked


def test_holes_in_the_draft_do_not_become_wrong_links(book):
    al = bl.align_chapter_full(book["en"], book["ranges"]["ch02"], book["sheets"], book["dir"] / "holes.docx")
    lines, linked, wrong = judge(book, al)
    assert linked >= 0.7 * lines and wrong <= 0.05 * linked


def test_text_without_original_stays_open(book):
    al = bl.align_chapter_full(book["en"], book["ranges"]["ch02"], book["sheets"], book["dir"] / "draft.docx")
    for sheet, side, y in book["note"].ja_at:
        r = bl.lookup(al, sheet, side, y)
        assert r.segment is None and r.reason == "note"
    for sheet, side, y in book["extra"].ja_at:
        r = bl.lookup(al, sheet, side, y)
        assert r.segment is None and r.reason in ("unmatched", "low_score", "conflict")
        assert "対応" in r.message


def test_wrong_chapter_or_wrong_draft(book):
    wrong_en = bl.align_chapter_full(book["en"], book["ranges"]["ch03"], book["sheets"], book["dir"] / "draft.docx")
    assert not wrong_en.segments and wrong_en.stats["warning"] == "english_mismatch"
    assert bl.lookup(wrong_en, *book["items"][3].ja_at[0]).reason in ("low_score", "unmatched")
    wrong_draft = bl.align_chapter_full(book["en"], book["ranges"]["ch02"], book["sheets"], book["dir"] / "other.docx")
    lines, linked, wrong = judge(book, wrong_draft)
    assert wrong <= 0.05 * max(1, linked)


def test_running_text_keeps_its_order(book):
    segs = bl.align_chapter(book["en"], book["ranges"]["ch02"], book["sheets"], book["dir"] / "draft.docx")
    assert all(s.score >= bl.MIN_SCORE for s in segs)
    run = [s for s in segs if s.role == "body"]
    keys = [(s.en["sheet"], s.en["rect"][1]) for s in run]
    assert sum(b < a for a, b in zip(keys, keys[1:])) == 0


def test_picture_belongs_to_its_caption(book):
    al = bl.align_chapter_full(book["en"], book["ranges"]["ch02"], book["sheets"], book["dir"] / "draft.docx")
    cap = next(it for it in book["items"] if it.kind == "caption")
    sheet, side, y = cap.ja_at[0]
    r = bl.lookup(al, sheet, side, y - 40)  # inside the drawing
    assert r.reason == "ok" and r.segment.role == "caption"


# ---------------------------------------------------------------- small parts

def test_lookup_reasons():
    seg = bl.Segment({"sheet": 1, "side": "left", "line0": 1, "line1": 3, "rect": [10, 100, 200, 150]}, {"sheet": 7, "rect": [0, 0, 9, 9]}, 0.9, "both")
    gap = bl.Gap({"sheet": 1, "side": "left", "line0": 5, "line1": 6, "rect": [10, 200, 200, 230]}, "conflict")
    al = bl.Alignment([seg], [gap])
    assert bl.lookup(al, 1, "left", 120).segment is seg
    assert bl.lookup(al, 1, "left", 156).reason == "near"
    assert bl.lookup([seg], 1, "left", 215).reason == "no_text"
    assert (bl.lookup(al, 1, "left", 215).segment, bl.lookup(al, 1, "left", 215).reason) == (None, "conflict")
    assert bl.lookup(al, 1, "right", 120).segment is None
    assert bl.lookup(al, 2, "left", 120).segment is None
    assert all(m.endswith("。") for m in bl.REASONS_JA.values())


def test_json_round_trip(book):
    al = bl.align_chapter_full(book["en"], book["ranges"]["ch02"], book["sheets"], book["dir"] / "draft.docx")
    back = bl.Alignment.from_json(json.loads(json.dumps(al.to_json())))
    assert [s.to_json() for s in back.segments] == [s.to_json() for s in al.segments]
    s = al.to_json()["segments"][0]
    assert set(s) == {"jp", "en", "score", "method", "role"} and {"sheet", "side", "line0", "line1", "rect"} <= set(s["jp"]) and {"sheet", "rect"} <= set(s["en"])


def test_empty_input(book):
    assert bl.align_chapter(book["en"], book["ranges"]["ch02"], []) == []
    assert bl.english_paragraphs(book["en"], 1, 1) == [] or bl.english_paragraphs(book["en"], 1, 1)[0].role in ("body", "other", "heading")


def test_monotone_and_rising():
    assert bl._rising([0.1, 0.5, 0.3, 0.9], [1, 1, 1, 1]) == pytest.approx([0.1, 0.4, 0.4, 0.9])
    import numpy as np

    e = np.zeros((6, 6))
    for r, c in enumerate([0, 1, 5, 2, 3, 4]):  # one row is lured far away by a chance similarity
        e[r, c] = 0.8 if c != 5 else 0.3
    e[2, 1] = 0.2
    assert bl._monotone(e, np.ones(6))[2] in (1, 2)


def test_the_appendices_are_told_apart_by_their_headings():
    from efb_proofreader.model import Char, Line, SheetGeom, SheetText
    from efb_proofreader.tasks import _appendices

    def sheet(n, *lines):  # (side, text, size, role)
        st = SheetText(n, SheetGeom(0, (0, 0, 900, 600), 900, 600))
        for side, text, size, role in lines:
            no = 1 + sum(ln.side == side and ln.role == role for ln in st.lines) if role == "body" else None
            st.lines.append(Line(side, len(st.chars), len(st.chars) + len(text), (0, 0, 1, 1), role, no))
            st.chars += [Char(c, ((0, 0),) * 4, len(st.lines) - 1, size=size) for c in text]
        return st

    text = "本文の行が続きます。付録Bも見よ。"
    parts = _appendices([
        sheet(1, ("left", "前の章の終わり" * 3, 9, "body"), ("right", "付録A　はじめの付録", 10, "body"), ("right", text, 9, "body")),
        sheet(2, ("left", "付録A　柱", 7, "header"), ("left", text, 9, "body"), ("right", "付録Bの続きではない行", 9, "body"), ("right", text, 9, "body")),
        sheet(3, ("left", text, 9, "body"), ("right", "付 録 C　つぎの付録", 10, "body"), ("right", text, 9, "body")),
    ])
    assert [[(st.sheet, sorted({ln.side for ln in st.lines})) for st in p] for p in parts] == [[(1, ["left", "right"]), (2, ["left", "right"]), (3, ["left"])], [(3, ["right"])]]
    assert _appendices([sheet(1, ("left", text, 9, "body"))])[0][0].sheet == 1 and _appendices([]) == [[]]
