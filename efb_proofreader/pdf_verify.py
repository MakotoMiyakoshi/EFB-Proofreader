"""Independent check of a written proof against its source and the list of corrections.

Nothing here trusts or imports pdf_export. The file is read back from disk, PDF objects are parsed by
a small parser of its own, positions are recomputed from the annotation dictionaries, and pages are
rendered and compared. Only pdfgeo (coordinates) is shared.

A check that could not be carried out is reported as "not_run" and never counts as passed.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, NamedTuple, Sequence

import cv2
import numpy as np
import pymupdf

from . import pdfgeo, strokes

OURS = "EFBP-"
TOL = 0.5  # pt, allowed distance between a wanted and a written position
MIN_TEXT = 8.0  # pt, smallest text a reader of the printed sheet must cope with

LABELS = {
    "prefix": "元のPDFのバイト列がそのまま残っている",
    "objects": "元のPDF内の全オブジェクトが不変",
    "old_annotations": "既存注釈の内容・作成者・日時・位置・色・返信関係",
    "old_appearance": "既存注釈の外観",
    "pages": "面数・紙面の寸法・回転",
    "links": "リンク",
    "outline": "しおり",
    "forms": "フォーム欄",
    "fonts": "フォント",
    "images": "画像",
    "text": "本文の文字",
    "expected": "書き込んだ注釈の過不足・重複",
    "positions": "書き込んだ注釈の位置",
    "contents": "書き込んだ注釈の文言",
    "relations": "置換の組と欄外表示の結び付き",
    "notes": "欄外表示の文言・文字サイズ・重なり",
    "raster_hidden": "注釈を隠した紙面の画像",
    "raster_shown": "注釈を表示した紙面の画像（変化は書き込み箇所だけ）",
    "visible": "書き込んだ注釈が紙面で見える",
}


@dataclass
class Check:
    key: str
    status: str  # pass | fail | not_run
    detail: str = ""
    numbers: dict[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return LABELS[self.key]


@dataclass
class VerifyReport:
    checks: list[Check] = field(default_factory=list)
    out_sha256: str = ""
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return len(self.checks) == len(LABELS) and all(c.status == "pass" for c in self.checks)

    def status(self, key: str) -> str:
        return next((c.status for c in self.checks if c.key == key), "not_run")

    def failures(self) -> list[str]:
        words = {"fail": "不合格", "not_run": "未実施"}
        return [f"{words[c.status]}：{c.label}。{c.detail}" for c in self.checks if c.status != "pass"]

    def to_json(self) -> dict[str, Any]:
        return {"ok": self.ok, "out_sha256": self.out_sha256, "seconds": self.seconds,
                "checks": [{"key": c.key, "label": c.label, "status": c.status, "detail": c.detail, "numbers": c.numbers} for c in self.checks]}


# --------------------------------------------------------------------------- a small PDF object parser


class Name(str):
    __slots__ = ()


class Ref(NamedTuple):
    num: int


_TOKEN = re.compile(rb"\s*(?:%[^\r\n]*\s*)*(<<|>>|\[|\]|/[^\s<>\[\]()/%{}]*|\(|<[0-9A-Fa-f\s]*>|(\d+)\s+(\d+)\s+R(?![A-Za-z])|[^\s<>\[\]()/%]+)")
_ESC = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f", b"(": b"(", b")": b")", b"\\": b"\\"}


def parse(data: bytes) -> Any:
    value, _ = _value(data, 0)
    return value


def _value(d: bytes, i: int) -> tuple[Any, int]:
    m = _TOKEN.match(d, i)
    if not m:
        raise ValueError("unreadable PDF object")
    t, i = m[1], m.end()
    if m[2] is not None:
        return Ref(int(m[2])), i
    if t == b"<<":
        out: dict[str, Any] = {}
        while True:
            key, i = _value(d, i)
            if key is _END:
                return out, i
            out[str(key)], i = _value(d, i)
    if t == b"[":
        items = []
        while True:
            v, i = _value(d, i)
            if v is _END:
                return items, i
            items.append(v)
    if t in (b">>", b"]"):
        return _END, i
    if t[:1] == b"/":
        return Name(re.sub(rb"#([0-9A-Fa-f]{2})", lambda h: bytes([int(h[1], 16)]), t[1:]).decode("latin-1")), i
    if t == b"(":
        return _literal(d, i)
    if t[:1] == b"<":
        h = re.sub(rb"\s", b"", t[1:-1])
        return bytes.fromhex((h + b"0" * (len(h) % 2)).decode()), i
    if t in (b"true", b"false"):
        return t == b"true", i
    if t == b"null":
        return None, i
    try:
        return float(t), i
    except ValueError:
        return t.decode("latin-1"), i


_END = object()


def _literal(d: bytes, i: int) -> tuple[bytes, int]:
    out, depth = bytearray(), 1
    while True:
        c = d[i:i + 1]
        i += 1
        if c == b"":
            raise ValueError("unterminated string")
        if c == b"\\":
            e = d[i:i + 1]
            m = re.match(rb"[0-7]{1,3}", d[i:i + 3])
            if m:
                out.append(int(m[0], 8) & 255)
                i += len(m[0])
            else:
                i += 1
                if e == b"\r" and d[i:i + 1] == b"\n":
                    i += 1
                elif e not in (b"\r", b"\n"):
                    out += _ESC.get(e, e)
            continue
        depth += (c == b"(") - (c == b")")
        if depth == 0:
            return bytes(out), i
        out += c


def text_of(v: Any) -> str | None:
    """A PDF text string as Python text."""
    if not isinstance(v, bytes):
        return None
    if v[:2] == b"\xfe\xff":
        return v[2:].decode("utf-16-be", "replace")
    if v[:2] == b"\xff\xfe":
        return v[2:].decode("utf-16-le", "replace")
    if v[:3] == b"\xef\xbb\xbf":
        return v[3:].decode("utf-8", "replace")
    return v.decode("latin-1")


class File:
    """Read access to one PDF through object numbers."""

    def __init__(self, data: bytes):
        self.data = data
        self.doc = pymupdf.open(stream=data, filetype="pdf")
        self.cache: dict[int, Any] = {}
        self.size = self.doc.xref_length()

    def obj(self, num: int) -> Any:
        if num not in self.cache:
            try:
                self.cache[num] = parse(self.doc.xref_object(num, compressed=True).encode("utf-8", "surrogateescape"))
            except (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase):
                self.cache[num] = None
        return self.cache[num]

    def get(self, v: Any) -> Any:
        for _ in range(20):
            if not isinstance(v, Ref):
                return v
            v = self.obj(v.num)
        return None

    def stream(self, v: Any, raw: bool = False) -> bytes | None:
        if not isinstance(v, Ref) or not self.doc.xref_is_stream(v.num):
            return None
        return self.doc.xref_stream_raw(v.num) if raw else self.doc.xref_stream(v.num)

    def raw_annots(self, page: int) -> list[Any]:
        return self.get((self.obj(self.doc.page_xref(page)) or {}).get("Annots")) or []

    def annots(self, page: int) -> list[Ref]:
        """References in the page's /Annots, in order."""
        return [a for a in self.raw_annots(page) if isinstance(a, Ref)]

    def expand(self, v: Any, depth: int = 0, seen: tuple[int, ...] = ()) -> Any:
        """Value with references replaced by content, for a comparison that does not depend on object numbers."""
        if isinstance(v, Ref):
            if v.num in seen or depth > 12:
                return "<cycle>"
            body = self.expand(self.obj(v.num), depth + 1, seen + (v.num,))
            s = self.stream(v)
            return (body, hashlib.sha256(s).hexdigest()) if s is not None else body
        if isinstance(v, dict):
            skip = {"Length", "Filter", "DecodeParms", "P", "Parent", "StructParent"}
            return {k: self.expand(x, depth + 1, seen) for k, x in sorted(v.items()) if k not in skip}
        if isinstance(v, list):
            return [self.expand(x, depth + 1, seen) for x in v]
        return v


# --------------------------------------------------------------------------- the checks


class _Fail(Exception):
    pass


class _Run:
    def __init__(self, src: bytes, out: bytes, ops: Sequence[Any], style: Any, stamp: str | None, dpi: float):
        self.a, self.b = File(src), File(out)
        self.ops, self.stamp, self.dpi = list(ops), stamp, dpi
        self.author = (style.get("author", "") if isinstance(style, dict) else getattr(style, "author", "")) if style else ""
        self.pages = len(self.a.doc)
        self.geoms = [pdfgeo.sheet_geom(p) for p in self.a.doc]
        # new annotations per sheet index: every /Annots entry of the output that the source does not have there
        self.new: list[list[Ref]] = []
        for i in range(min(self.pages, len(self.b.doc))):
            old = Counter(self.a.annots(i))
            fresh = []
            for r in self.b.annots(i):
                if old[r] > 0:
                    old[r] -= 1
                else:
                    fresh.append(r)
            self.new.append(fresh)
        self.by_name: dict[str, list[tuple[int, Ref, dict]]] = {}
        for i, refs in enumerate(self.new):
            for r in refs:
                d = self.b.obj(r.num) or {}
                if d.get("Subtype") != "Popup":
                    self.by_name.setdefault(text_of(d.get("NM")) or "", []).append((i, r, d))

    # ---- source untouched

    def prefix(self):
        a, b = self.a.data, self.b.data
        n = {"source_bytes": len(a), "out_bytes": len(b)}
        if b[: len(a)] == a:
            return "", n
        if self.a.doc.can_save_incrementally():
            raise _Fail("出力の先頭が元のPDFと一致しません。")
        return "追記できない構造のため全体保存です。全オブジェクトを個別に比較しました。", n

    def objects(self):
        pages = {self.a.doc.page_xref(i) for i in range(self.pages)}
        arrays = set()
        for x in pages:
            v = (self.a.obj(x) or {}).get("Annots")
            if isinstance(v, Ref):
                arrays.add(v.num)
        changed, compared, streams = [], 0, 0
        for x in range(1, self.a.size):
            p, q = self.a.obj(x), self.b.obj(x) if x < self.b.size else None
            compared += 1
            if x in arrays and isinstance(p, list) and isinstance(q, list) and q[: len(p)] == p:
                continue
            if x in pages and isinstance(p, dict) and isinstance(q, dict):
                p, q = {k: v for k, v in p.items() if k != "Annots"}, {k: v for k, v in q.items() if k != "Annots"}
            r = Ref(x)
            if self.a.doc.xref_is_stream(x):
                streams += 1
                if self.a.stream(r, raw=True) != self.b.stream(r, raw=True) and self.a.stream(r) != self.b.stream(r):
                    changed.append(x)
                    continue
                if isinstance(p, dict) and isinstance(q, dict) and self.a.stream(r, raw=True) != self.b.stream(r, raw=True):
                    p, q = ({k: v for k, v in d.items() if k not in ("Length", "Filter", "DecodeParms")} for d in (p, q))
            if p != q:
                changed.append(x)
        for key in ("Root", "Info"):
            if self.a.doc.xref_get_key(-1, key) != self.b.doc.xref_get_key(-1, key):
                changed.append(-1)
        n = {"compared": compared, "streams": streams, "changed": len(changed)}
        if changed:
            raise _Fail(f"{len(changed)}個のオブジェクトが変わっています。", n)
        return "", n

    def _signature(self, f: File, r: Ref) -> dict[str, Any]:
        d = f.obj(r.num) or {}
        parent = f.get(d.get("IRT")) if "IRT" in d else None
        keep = {k: f.expand(v) for k, v in d.items() if k not in ("AP", "P", "Parent", "Popup", "IRT", "A", "Dest", "StructParent")}
        keep["IRT"] = (text_of(parent.get("NM")), parent.get("Subtype"), str(f.expand(parent.get("Rect")))) if isinstance(parent, dict) else None
        pop = f.get(d.get("Popup"))
        keep["Popup"] = {k: f.expand(v) for k, v in pop.items() if k not in ("P", "Parent")} if isinstance(pop, dict) else None
        return keep

    def old_annotations(self):
        kinds: Counter = Counter()
        lost, changed, replies = [], [], 0
        for i in range(self.pages):
            now = self.b.annots(i) if i < len(self.b.doc) else []
            old = self.a.annots(i)
            before, after = self.a.raw_annots(i), self.b.raw_annots(i) if i < len(self.b.doc) else []
            if after[: len(before)] != before:  # old entries first, complete and in their order
                lost.append(i + 1)
            for r in old:
                s = self._signature(self.a, r)
                kinds[str(s.get("Subtype"))] += 1
                replies += s["IRT"] is not None
                if r in now:
                    t = self._signature(self.b, r)
                    diff = sorted(k for k in set(s) | set(t) if s.get(k) != t.get(k))
                    if diff:
                        changed.append(f"第{i + 1}面（{'、'.join(diff)}）")
        n = {"compared": sum(kinds.values()), "kinds": dict(kinds), "replies": replies}
        if lost or changed:
            words = []
            if lost:
                words.append("既存注釈が欠けているか順序が違う面: " + "、".join(map(str, lost)) + "。")
            if changed:
                words.append(f"内容が変わった既存注釈: {len(changed)}件、" + "、".join(changed[:5]) + "。")
            raise _Fail("".join(words), n)
        return "", n

    def old_appearance(self):
        n, bad = 0, []
        for i in range(self.pages):
            now = set(self.b.annots(i)) if i < len(self.b.doc) else set()
            for r in self.a.annots(i):
                p, q = self.a.obj(r.num) or {}, self.b.obj(r.num) or {}
                n += 1
                if r not in now or self.a.expand(p.get("AP")) != self.b.expand(q.get("AP")) or p.get("AS") != q.get("AS"):
                    bad.append(i + 1)
        if bad:
            raise _Fail(f"外観が変わった、または失われた既存注釈: {len(bad)}件（第{bad[0]}面ほか）。", {"compared": n})
        return "", {"compared": n}

    def pages_(self):
        if len(self.b.doc) != self.pages:
            raise _Fail(f"面数が{self.pages}から{len(self.b.doc)}に変わっています。")
        for i in range(self.pages):
            if pdfgeo.sheet_geom(self.b.doc[i]) != self.geoms[i] or self.a.doc[i].mediabox != self.b.doc[i].mediabox:
                raise _Fail(f"第{i + 1}面の寸法または回転が変わっています。")
            for k in ("TrimBox", "BleedBox", "ArtBox", "UserUnit"):
                if self.a.doc.xref_get_key(self.a.doc.page_xref(i), k) != self.b.doc.xref_get_key(self.b.doc.page_xref(i), k):
                    raise _Fail(f"第{i + 1}面の{k}が変わっています。")
        return "", {"pages": self.pages}

    def _per_page(self, what: Callable[[Any], Any], word: str):
        n = 0
        for i in range(self.pages):
            p, q = what(self.a.doc[i]), what(self.b.doc[i])
            if p != q:
                raise _Fail(f"第{i + 1}面の{word}が変わっています。")
            n += len(p)
        return n

    def links(self):
        keys = ("kind", "from", "page", "to", "uri", "file", "nameddest", "zoom")
        return "", {"links": self._per_page(lambda p: [tuple(str(k.get(x)) for x in keys) for k in p.get_links()], "リンク")}

    def outline(self):
        p, q = self.a.doc.get_toc(simple=False), self.b.doc.get_toc(simple=False)
        if str(p) != str(q):
            raise _Fail("しおりが変わっています。")
        return "", {"entries": len(p)}

    def forms(self):
        def fields(p):
            return [(w.field_name, w.field_type, str(w.field_value), tuple(w.rect)) for w in p.widgets()]
        return "", {"fields": self._per_page(fields, "フォーム欄")}

    def fonts(self):
        return "", {"fonts": self._per_page(lambda p: p.get_fonts(full=True), "フォント")}

    def images(self):
        digest: dict[tuple[int, int], str] = {}

        def pictures(f: File):
            def of(p):
                out = []
                for im in p.get_images(full=True):
                    key = (id(f), im[0])
                    if key not in digest:
                        digest[key] = hashlib.sha256(f.doc.xref_stream_raw(im[0]) or b"").hexdigest()
                    out.append((im, digest[key]))
                return out
            return of
        n = 0
        for i in range(self.pages):
            p, q = pictures(self.a)(self.a.doc[i]), pictures(self.b)(self.b.doc[i])
            if p != q:
                raise _Fail(f"第{i + 1}面の画像が変わっています。")
            n += len(p)
        return "", {"images": n}

    def text(self):
        n = 0
        bare = []
        for f in (self.a, self.b):  # text extraction would include annotations, so read a copy without them
            d = pymupdf.open(stream=f.data, filetype="pdf")
            for i in range(len(d)):
                d.xref_set_key(d.page_xref(i), "Annots", "null")
            bare.append(d)
        for i in range(self.pages):
            p, q = (_page_chars(d[i]) for d in bare)
            if p != q:
                raise _Fail(f"第{i + 1}面の本文の文字または文字位置が変わっています。")
            n += len(p)
        return "", {"characters": n}

    # ---- the new annotations

    def _wanted(self) -> dict[str, tuple[int, str, Any]]:
        """Name of every annotation the corrections call for: (sheet index, subtype, op)."""
        w: dict[str, tuple[int, str, Any]] = {}
        for op in self.ops:
            i, base = op.sheet - 1, OURS + op.id
            if op.op == "replace":
                w[base + "-strike"], w[base + "-caret"] = (i, "StrikeOut", op), (i, "Caret", op)
            elif op.op == "delete":
                w[base + "-strike"] = (i, "StrikeOut", op)
            elif op.op == "underline":
                w[base + "-underline"] = (i, "Underline", op)
            elif op.op == "insert":
                w[base + "-caret"] = (i, "Caret", op)
            elif op.op == "index":
                box = [f"{base}-index" + (f"-{k + 1}" if k else "") for k in range(len(op.quads))]
                if self._kind(box[0]) == "Underline":
                    w[box[0]] = (i, "Underline", op)
                else:
                    w.update({b: (i, "Square", op) for b in box})
            elif op.op == "equation" or not op.quads:
                w[base + "-frame"] = (i, "Square", op)
            else:
                w[base + "-wave"] = (i, "Squiggly", op)
            if op.op != "index" or op.callout or base + "-note" in self.by_name:
                w[base + "-note"] = (i, "FreeText", op)
            if op.reply_to:
                w[base + "-reply"] = (i, "Text", op)
        if self.stamp:
            for i in range(self.pages):
                w[f"{OURS}stamp-{i + 1}"] = (i, "Stamp", None)
        return w

    def _kind(self, name: str) -> str | None:
        hit = self.by_name.get(name)
        return str(hit[0][2].get("Subtype")) if hit else None

    def expected(self):
        want = self._wanted()
        problems = []
        ids = Counter(op.id for op in self.ops)
        problems += [f"IDの重複: {i}" for i, n in ids.items() if n > 1]
        for name, (sheet, kind, _) in want.items():
            hits = self.by_name.get(name, [])
            if len(hits) != 1:
                problems.append(f"{_item(name)} の注釈が{len(hits)}件（正しくは1件）")
            elif hits[0][0] != sheet:
                problems.append(f"{_item(name)} が別の面にあります")
            elif hits[0][2].get("Subtype") != kind:
                problems.append(f"{_item(name)} の注釈の種類が違います")
        extra = [n for n in self.by_name if n not in want]
        if extra:
            problems.append(f"予定にない注釈が{sum(len(self.by_name[n]) for n in extra)}件")
        parents = {r.num for hits in self.by_name.values() for _, r, _ in hits}
        popups = 0
        for i, refs in enumerate(self.new):
            for r in refs:
                d = self.b.obj(r.num) or {}
                if d.get("Subtype") == "Popup":
                    popups += 1
                    p = d.get("Parent")
                    if not isinstance(p, Ref) or p.num not in parents or (self.b.obj(p.num) or {}).get("Popup") != r:
                        problems.append(f"第{i + 1}面に持ち主のないポップアップがあります")
        n = {"ops": len(self.ops), "wanted": len(want), "found": sum(map(len, self.by_name.values())), "popups": popups}
        if problems:
            raise _Fail("、".join(problems[:6]) + "。", n)
        return "", n

    def _one(self, name: str) -> tuple[int, Ref, dict]:
        hits = self.by_name.get(name, [])
        if len(hits) != 1:
            raise _Fail(f"{_item(name)} の注釈を特定できません。")
        return hits[0]

    def _canon_rect(self, i: int, r: Sequence[float]) -> list[float]:
        g = self.geoms[i]
        x0, y0 = pdfgeo.user_to_canon(g, r[0], r[1])
        x1, y1 = pdfgeo.user_to_canon(g, r[2], r[3])
        return [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]

    def positions(self):
        """Back from user space to canonical coordinates; compared with what was asked for."""
        worst, checked = 0.0, 0

        def near(got: Sequence[float], want: Sequence[float], who: str, tol: float = TOL):
            nonlocal worst, checked
            checked += 1
            d = max(abs(g - w) for g, w in zip(got, want)) if len(got) == len(want) and got else 1e9
            worst = max(worst, d)
            if d > tol:
                raise _Fail(f"{who} の位置が{'大きく' if d > 1e8 else f'{d:.1f} pt '}ずれています。", {"worst_pt": round(d, 3)})

        for name, (i, kind, op) in self._wanted().items():
            i, ref, d = self._one(name)
            g = self.geoms[i]
            rect = self._canon_rect(i, d["Rect"])
            if rect[0] < -1 or rect[1] < -1 or rect[2] > g.width + 1 or rect[3] > g.height + 1:
                raise _Fail(f"{_item(name)} が紙面の外にはみ出しています。")
            if d.get("P") is not None and d["P"] != Ref(self.b.doc.page_xref(i)):
                raise _Fail(f"{_item(name)} の所属する面が違います。")
            path = self._path(ref, i)
            who = _item(name)
            if kind in ("StrikeOut", "Underline", "Squiggly"):
                q = d.get("QuadPoints") or []
                got = [c for k in range(0, len(q), 2) for c in pdfgeo.user_to_canon(g, q[k], q[k + 1])]
                near(got, [c for quad in op.quads for c in quad], who)
                if kind == "StrikeOut" and (ends := strokes.slash(op.quads)):  # one character, crossed out at a slant
                    near([c for seg in path for p in seg for c in p], [c for p in ends for c in p], who)
                    continue
                for quad in op.quads:  # what is drawn must start and end with the characters, measured along the text
                    a, b = np.array(quad[0:2]), np.array(quad[2:4])
                    size = float(np.hypot(*(b - a)))
                    along, down = (b - a) / size, np.array(quad[4:6]) - a
                    depth = float(np.hypot(*down))
                    spots = [np.array(p) - a for seg in path for p in seg]
                    mine = [float(v @ along) for v in spots if -1 <= float(v @ down) / depth <= depth + 3]
                    near([min(mine), max(mine)] if mine else [], [0.0, size], who)
                if kind == "StrikeOut":  # the line itself, not only the dictionary, must lie on the characters
                    for seg in path:
                        for x, y in seg:
                            if not any(b[0] - TOL <= x <= b[2] + TOL and b[1] - TOL <= y <= b[3] + TOL for b in map(pdfgeo.quad_bbox, op.quads)):
                                raise _Fail(f"{who} の取消線が対象の文字から外れています。")
            elif kind == "Caret" and op.op == "insert":
                x, top, bottom = op.caret
                tip = min((p for seg in path for p in seg), key=lambda p: p[1])
                near([tip[0]], [x], who)
                if not (top - TOL <= tip[1] <= bottom + TOL):
                    raise _Fail(f"{who} の挿入記号が行から外れています。")
            elif kind == "Caret":
                foot = op.quads[-1][6:8]
                near(min((p for seg in path for p in seg), key=lambda p: (p[0] - foot[0]) ** 2 + (p[1] - foot[1]) ** 2), foot, who)
            elif kind == "Square":
                want = op.rect or pdfgeo.quads_bbox(op.quads)
                if op.op == "index":
                    k = int(name.rsplit("-", 1)[1]) - 1 if not name.endswith("-index") else 0
                    want = pdfgeo.quad_bbox(op.quads[k])
                near([(rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2], [(want[0] + want[2]) / 2, (want[1] + want[3]) / 2], who)
                if max(want[0] - rect[0], want[1] - rect[1], rect[2] - want[2], rect[3] - want[3]) > 3:
                    raise _Fail(f"{who} の枠が大きすぎます。")
                if rect[0] > want[0] + TOL or rect[1] > want[1] + TOL or rect[2] < want[2] - TOL or rect[3] < want[3] - TOL:
                    raise _Fail(f"{who} の枠が対象を囲んでいません。")
            elif kind == "FreeText":
                first = path[-1][0] if d.get("IT") == "FreeTextCallout" else None
                target = op.quads or [pdfgeo.rect_to_quad(op.rect)] if op.quads or op.rect else [pdfgeo.rect_to_quad([op.caret[0], op.caret[1], op.caret[0], op.caret[2]])]
                if first is not None:
                    d0 = min(max(b[0] - first[0], first[0] - b[2], b[1] - first[1], first[1] - b[3], 0) for b in map(pdfgeo.quad_bbox, target))
                    checked += 1
                    if d0 > 6:
                        raise _Fail(f"{who} の引出線が対象から始まっていません。", {"distance_pt": round(d0, 2)})
        return "", {"checked": checked, "worst_pt": round(worst, 3)}

    def contents(self):
        n = 0
        for name, (i, kind, op) in self._wanted().items():
            _, _, d = self._one(name)
            got = text_of(d.get("Contents"))
            who = _item(name)
            n += 1
            if (text_of(d.get("T")) or "") != self.author.strip():
                raise _Fail(f"{who} の作成者名が設定と違います。")
            flags = int(d.get("F", 0))
            if kind == "Text":  # a reply is listed under its comment and has no icon of its own
                flags &= ~2
            if not flags & 4 or flags & (1 | 2 | 32):
                raise _Fail(f"{who} は印刷されない設定です。")
            if not isinstance(self.b.get((self.b.get(d.get("AP")) or {}).get("N")), dict):
                raise _Fail(f"{who} に外観がありません。")
            if kind == "Caret" and got != op.new_text:
                raise _Fail(f"{who} の文言が訂正文と一致しません。")
            if kind == "Stamp" and got != self.stamp:
                raise _Fail("試験出力の表示が違います。")
            if kind == "StrikeOut" and op.op == "replace" and got:
                raise _Fail(f"{who} の取消線に余分な文言があります。")
            if kind in ("Square", "Squiggly", "Text", "Underline") or (kind == "StrikeOut" and op.op == "delete"):
                if op.popup and op.popup != got and not (kind == "Square" and re.search(r"-index-\d+$", name)):
                    raise _Fail(f"{who} のコメント文が指定と一致しません。")
        return "", {"checked": n}

    def relations(self):
        n = 0
        for op in self.ops:
            base = OURS + op.id
            if op.op == "replace":
                _, cref, caret = self._one(base + "-caret")
                _, _, strike = self._one(base + "-strike")
                if strike.get("IRT") != cref or strike.get("RT") != "Group" or strike.get("IT") != "StrikeOutTextEdit" or caret.get("IT") != "Replace":
                    raise _Fail(f"項目 {op.id} の取消線と訂正文が一組になっていません。")
                n += 1
            if base + "-note" in self.by_name:
                _, _, note = self._one(base + "-note")
                main = {r for name in ("-caret", "-strike", "-frame", "-wave", "-index", "-underline") for _, r, _ in self.by_name.get(base + name, [])}
                if note.get("RT") != "Group" or note.get("IRT") not in main:
                    raise _Fail(f"項目 {op.id} の欄外表示が訂正箇所と結び付いていません。")
                n += 1
            if op.reply_to:
                _, _, reply = self._one(base + "-reply")
                target = self.b.get(reply.get("IRT"))
                if not isinstance(target, dict) or text_of(target.get("NM")) != op.reply_to:
                    raise _Fail(f"項目 {op.id} の返信先が違います。")
                n += 1
        return "", {"relations": n}

    def notes(self):
        """Text actually drawn (read back from the appearance), its size, and what lies under it."""
        n, smallest, boxes = 0, 99.0, {}
        flat = lambda s: re.sub(r"\s", "", s or "")  # noqa: E731
        for op in self.ops:
            name = f"{OURS}{op.id}-note"
            if name not in self.by_name:
                continue
            i, ref, d = self._one(name)
            page = self.b.doc[i]
            annot = next(a for a in page.annots() if a.xref == ref.num)
            shown, sizes = "", []
            for block in annot.get_text("dict")["blocks"]:
                for line in block.get("lines", []):
                    for span in line["spans"]:
                        shown += span["text"]
                        sizes.append(span["size"])
            smallest = min([smallest, *sizes])
            if not sizes or min(sizes) < MIN_TEXT - 0.05:
                raise _Fail(f"項目 {op.id} の欄外の文字が小さすぎるか、ありません。")
            if flat(shown) != flat(text_of(d.get("Contents"))):
                raise _Fail(f"項目 {op.id} の欄外に描かれた文字が注釈の文言と一致しません。")
            must = {"replace": op.new_text, "insert": op.new_text, "delete": "トル", "underline": "下線を引く", "equation": op.id}.get(op.op, op.new_text or op.popup)
            if op.callout:
                must = op.callout
            if op.op != "index" and flat(must) not in flat(shown) and not ("別紙" in shown and op.id in shown):
                raise _Fail(f"項目 {op.id} の欄外の文字に必要な文言がありません。")
            rd = d.get("RD") or [0, 0, 0, 0]
            r = d["Rect"]
            box = self._canon_rect(i, [r[0] + rd[0], r[1] + rd[1], r[2] - rd[2], r[3] - rd[3]])
            for other, b in boxes.get(i, []):
                if min(box[2], b[2]) - max(box[0], b[0]) > 0 and min(box[3], b[3]) - max(box[1], b[1]) > 0:
                    raise _Fail(f"項目 {op.id} と {other} の欄外表示が重なっています。")
            boxes.setdefault(i, []).append((op.id, box))
            n += 1
        covered = 0
        for i, items in boxes.items():
            g = self.geoms[i]
            img = _render(self.a.doc[i], 144, True).min(axis=2)
            for who, box in items:
                x0, y0, x1, y1 = pdfgeo.quad_bbox(pdfgeo.map_quad(lambda x, y: pdfgeo.canon_to_display(g, x, y), pdfgeo.rect_to_quad(box)))
                part = img[max(int(y0 * 2), 0): int(y1 * 2), max(int(x0 * 2), 0): int(x1 * 2)]
                dark = float((part < np.median(part) - 40).mean()) if part.size else 1.0
                if dark > 0.004:
                    covered += 1
                    raise _Fail(f"項目 {who} の欄外表示が紙面の印刷や書き込みに重なっています。", {"dark_share": round(dark, 4)})
        return "", {"notes": n, "smallest_pt": round(smallest, 2) if n else None, "covering_print": covered}

    # ---- rendered pages

    def raster_hidden(self):
        for i in range(self.pages):
            if not np.array_equal(_render(self.a.doc[i], self.dpi, False), _render(self.b.doc[i], self.dpi, False)):
                raise _Fail(f"第{i + 1}面の紙面そのものが変わっています。")
        return "", {"pages": self.pages, "dpi": self.dpi}

    def raster_shown(self):
        outside, inside = 0, 0
        for i in range(self.pages):
            p, q = _render(self.a.doc[i], self.dpi, True), _render(self.b.doc[i], self.dpi, True)
            if p.shape != q.shape:
                raise _Fail(f"第{i + 1}面の大きさが変わっています。")
            diff = np.abs(p.astype(np.int16) - q.astype(np.int16)).max(axis=2) > 0
            if not diff.any():
                continue
            area = np.zeros(diff.shape, np.uint8)
            for r in self.new[i] if i < len(self.new) else []:
                if (self.b.obj(r.num) or {}).get("Subtype") != "Popup":
                    self._paint(area, i, r)
            wrong = diff & (area == 0)
            outside += int(wrong.sum())
            inside += int(diff.sum())
            if wrong.any():
                y, x = np.argwhere(wrong)[0]
                k = 72 / self.dpi
                raise _Fail(f"第{i + 1}面で書き込み以外の場所が変わっています。", {"pixels": int(wrong.sum()), "at_pt": [round(float(x) * k, 1), round(float(y) * k, 1)]})
        return "", {"pages": self.pages, "changed_pixels": inside, "outside": outside, "dpi": self.dpi}

    def visible(self):
        n = 0
        for i, refs in enumerate(self.new):
            marks = [r for r in refs if (self.b.obj(r.num) or {}).get("Subtype") not in ("Popup", "Text")]
            if not marks:
                continue
            p, q = _render(self.a.doc[i], self.dpi, True), _render(self.b.doc[i], self.dpi, True)
            if p.shape != q.shape:
                raise _Fail(f"第{i + 1}面の大きさが変わっています。")
            diff = np.abs(p.astype(np.int16) - q.astype(np.int16)).max(axis=2) > 24
            for r in marks:
                area = np.zeros(diff.shape, np.uint8)
                self._paint(area, i, r)
                n += 1
                if int((diff & (area > 0)).sum()) < 6:
                    raise _Fail(f"{_item(text_of(self.b.obj(r.num).get('NM')) or '')} が紙面に表示されません。")
        return "", {"visible": n}

    # ---- geometry of appearances

    def _path(self, ref: Ref, i: int) -> list[list[tuple[float, float]]]:
        """Polylines drawn by the normal appearance, in canonical coordinates."""
        d = self.b.obj(ref.num)
        n = (self.b.get(d.get("AP")) or {}).get("N")
        form = self.b.get(n) or {}
        data = self.b.stream(n) or b""
        bbox, rect = form.get("BBox"), d.get("Rect")
        if not bbox or max(abs(a - b) for a, b in zip(bbox, rect)) > 0.05 or form.get("Matrix") not in (None, [1, 0, 0, 1, 0, 0]):
            raise _Fail("外観の座標が注釈の範囲と一致しません。")
        g = self.geoms[i]
        out: list[list[tuple[float, float]]] = []
        for x, y, op, close in re.findall(rb"(?:(-?[\d.]+) (-?[\d.]+) ([ml])\b)|(?<=\s)(h)\b", data):
            if close:
                out[-1].append(out[-1][0])
                continue
            p = pdfgeo.user_to_canon(g, float(x), float(y))
            if op == b"m":
                out.append([p])
            elif out:
                out[-1].append(p)
        return out or [[pdfgeo.user_to_canon(g, rect[0], rect[1])]]

    def _paint(self, area: np.ndarray, i: int, ref: Ref) -> None:
        """Mark where this annotation may change the picture: its strokes, plus the inside of closed shapes."""
        g, k = self.geoms[i], self.dpi / 72
        grow = int(np.ceil(1.6 * k)) * 2 + 1
        own = np.zeros_like(area)
        for seg in self._path(ref, i):
            pts = np.array([pdfgeo.canon_to_display(g, *p) for p in seg]) * k
            pts = np.round(pts).astype(np.int32)
            cv2.polylines(own, [pts], False, 1, grow)
        d = self.b.obj(ref.num)
        if d.get("Subtype") in ("FreeText", "Stamp"):
            rd = d.get("RD") or [0, 0, 0, 0]
            r = d["Rect"]
            box = self._canon_rect(i, [r[0] + rd[0], r[1] + rd[1], r[2] - rd[2], r[3] - rd[3]])
            x0, y0, x1, y1 = pdfgeo.quad_bbox(pdfgeo.map_quad(lambda x, y: pdfgeo.canon_to_display(g, x, y), pdfgeo.rect_to_quad(box)))
            cv2.rectangle(own, (int(x0 * k), int(y0 * k)), (int(np.ceil(x1 * k)), int(np.ceil(y1 * k))), 1, -1)
        area |= own


def _item(name: str) -> str:
    m = re.fullmatch(re.escape(OURS) + r"(.*)-(strike|caret|note|index(?:-\d+)?|frame|wave|reply)", name)
    return f"項目 {m[1]}" if m else "試験出力の表示" if name.startswith(OURS + "stamp") else "名前のない注釈"


def _page_chars(page: pymupdf.Page) -> list[tuple[str, float, float]]:
    """Characters of the page itself with their origins; annotations are not part of it."""
    out = []
    for b in page.get_text("rawdict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)["blocks"]:
        for line in b.get("lines", []):
            for s in line["spans"]:
                out += [(c["c"], round(c["origin"][0], 2), round(c["origin"][1], 2)) for c in s["chars"]]
    return out


def _render(page: pymupdf.Page, dpi: float, annots: bool) -> np.ndarray:
    pix = page.get_pixmap(dpi=int(dpi), alpha=False, annots=annots, colorspace=pymupdf.csRGB)
    return np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)[:, : pix.width * 3].reshape(pix.height, pix.width, 3)


def verify(src, out, ops: Sequence[Any], *, style: Any = None, test_stamp: str | None = None, dpi: float = 100, raster: bool = True) -> VerifyReport:
    """Compare the written file with its source. Reads both files, changes nothing."""
    t0 = time.time()
    a, b = Path(src).read_bytes(), Path(out).read_bytes()
    report = VerifyReport(out_sha256=hashlib.sha256(b).hexdigest())
    try:
        run = _Run(a, b, ops, style, test_stamp, dpi)
    except Exception as e:
        report.checks = [Check(k, "fail" if k == "prefix" else "not_run", "PDFを読み直せませんでした。" if k == "prefix" else "") for k in LABELS]
        report.checks[0].numbers["error"] = type(e).__name__
        return report
    for key in LABELS:
        if key in ("raster_hidden", "raster_shown", "visible") and not raster:
            report.checks.append(Check(key, "not_run", "画像の比較を省略しました。"))
            continue
        try:
            detail, numbers = getattr(run, key + "_" if key == "pages" else key)()
            report.checks.append(Check(key, "pass", detail, numbers))
        except _Fail as e:
            report.checks.append(Check(key, "fail", e.args[0], e.args[1] if len(e.args) > 1 else {}))
        except Exception as e:  # a check that breaks has not been carried out
            report.checks.append(Check(key, "not_run", f"検査を実行できませんでした（{type(e).__name__}）。", {"error": str(e)[:200]}))
    run.a.doc.close()
    run.b.doc.close()
    for c in report.checks:
        c.numbers = {k: v.item() if isinstance(v, np.generic) else v for k, v in c.numbers.items()}
    report.seconds = round(time.time() - t0, 2)
    return report
