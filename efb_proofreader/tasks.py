"""Work done inside worker processes: plain data in, plain data out, results also cached as files.

Files in the cache can be deleted at any time. ANALYSIS changes whenever a result could differ, so that an old
result is never mistaken for a current one.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from statistics import median
from typing import Any

import pymupdf

from . import pdfgeo
from .config import write_atomic

ANALYSIS = "a1"
SCAN_SHARE = 0.8  # an image covering this share of the sheet makes it a scan
_docs: "OrderedDict[str, pymupdf.Document]" = OrderedDict()
_objects: "OrderedDict[tuple, Any]" = OrderedDict()
pymupdf.TOOLS.mupdf_display_errors(False)
pymupdf.TOOLS.mupdf_display_warnings(False)


def ping() -> int:
    return os.getpid()


def _doc(path: str) -> pymupdf.Document:
    """Working copies are content-addressed and never change, so an open document can be kept."""
    d = _docs.pop(path, None)
    if d is None:
        d = pymupdf.open(path)
        while len(_docs) >= 4:
            _docs.popitem(last=False)[1].close()
    _docs[path] = d
    return d


def _kept(key: tuple, make) -> Any:
    v = _objects.pop(key, None)
    if v is None:
        v = make()
        while len(_objects) >= 24:
            _objects.popitem(last=False)
    _objects[key] = v
    return v


def _dump(path: str, value: Any) -> None:
    write_atomic(Path(path), json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _load(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---- inputs ---------------------------------------------------------------------------------


def ingest(source: str, folder: str) -> dict:
    """Read an input once, keep a verified working copy under its hash, and describe it. The input is only opened for reading."""
    data = Path(source).read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if not data.startswith(b"%PDF-"):
        raise ValueError("PDFではありません。")
    if b"%%EOF" not in data[-4096:]:
        raise ValueError("PDFの終わりがありません。ダウンロードの途中か、壊れている可能性があります。")
    target = Path(folder) / f"{sha}.pdf"
    if not target.exists() or hashlib.sha256(target.read_bytes()).hexdigest() != sha:
        write_atomic(target, data)
        if hashlib.sha256(target.read_bytes()).hexdigest() != sha:
            raise OSError("作業用コピーの内容が元のファイルと一致しません。")
    return {"sha": sha, "name": Path(source).name, "bytes": len(data), "facts": facts(str(target))}


def facts(path: str) -> dict:
    doc = pymupdf.open(path)
    try:
        if doc.needs_pass:
            raise ValueError("パスワードで保護されたPDFです。保護は解除しません。")
        sheets, scans, annots = [], 0, 0
        for page in doc:
            g = pdfgeo.sheet_geom(page)
            area = g.width * g.height
            covered = max((abs(pymupdf.Rect(i["bbox"])) for i in page.get_image_info()), default=0.0) / area if area else 0.0
            text = bool(page.get_text("text").strip()) if covered >= SCAN_SHARE else True
            scan = covered >= SCAN_SHARE and not text
            scans += scan
            annots += sum(1 for _ in page.annots())
            native = 0.0
            if scan:
                native = max((i["width"] / max(1.0, i["bbox"][2] - i["bbox"][0]) for i in page.get_image_info()), default=0.0)
            sheets.append([round(g.width, 3), round(g.height, 3), g.rotation, round(native, 3)])
        return {"sheets": sheets, "kind": "scan" if scans * 2 > len(sheets) else "vector", "scans": scans, "annotations": annots,
                "encrypted": bool(doc.is_encrypted or doc.metadata.get("encryption")), "permissions": int(doc.permissions), "signed": doc.get_sigflags() > 0,
                "producer": (doc.metadata.get("producer") or "")[:120]}
    finally:
        doc.close()


def matches_source(source: str, sha: str) -> dict:
    """Has the original changed since it was read?"""
    p = Path(source)
    if not p.exists():
        return {"state": "missing"}
    return {"state": "same" if hashlib.sha256(p.read_bytes()).hexdigest() == sha else "changed"}


# ---- pictures -------------------------------------------------------------------------------


def render(path: str, sheet: int, scale: float, out: str, annots: bool = True) -> str:
    """Render one sheet. `out` has no suffix; the returned path does (.png for grey print, .jpg for colour scans)."""
    import cv2
    import numpy as np
    page = _doc(path)[sheet - 1]
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False, annots=annots)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)[:, : pix.width * pix.n].reshape(pix.height, pix.width, pix.n)
    small = a[::4, ::4].astype(np.int16)
    colour = pix.n >= 3 and int((small.max(axis=2) - small.min(axis=2)).max(initial=0)) > 24
    if colour:
        ok, buf = cv2.imencode(".jpg", cv2.cvtColor(a, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 90, cv2.IMWRITE_JPEG_SAMPLING_FACTOR, cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444])
    else:
        ok, buf = cv2.imencode(".png", cv2.cvtColor(a, cv2.COLOR_RGB2GRAY) if pix.n >= 3 else a, [cv2.IMWRITE_PNG_COMPRESSION, 2])
    if not ok:
        raise RuntimeError("画像を作れませんでした。")
    final = out + (".jpg" if colour else ".png")
    write_atomic(Path(final), buf.tobytes())
    return final


def crop(path: str, sheet: int, rect: list[float], scale: float, out: str) -> str:
    page = _doc(path)[sheet - 1]
    g = pdfgeo.sheet_geom(page)
    pts = [pdfgeo.canon_to_display(g, x, y) for x, y in ((rect[0], rect[1]), (rect[2], rect[3]))]
    clip = pymupdf.Rect(min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)) & page.rect
    page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip, alpha=False).save(out)
    return out


# ---- analysis -------------------------------------------------------------------------------


def sheet_text(path: str, sheet: int, out: str) -> dict:
    """Text layer of one sheet, written to `out`; returns the leaves."""
    from . import textlayer
    st = textlayer.extract_sheet(_doc(path)[sheet - 1])
    _dump(out, st.to_json())
    return {"sheet": sheet, "leaves": [{"sheet": sheet, "side": lf.side, "printed": lf.printed, "printed_source": lf.printed_source, "rect": [round(v, 2) for v in lf.rect],
                                        "blank": lf.blank} for lf in st.leaves], "chars": len(st.chars)}


def _sheet_text(path: str):
    from .model import SheetText
    return _kept(("text", path), lambda: SheetText.from_json(_load(path)))


def _chapter_text(paths: tuple[str, ...]):
    from . import textlayer
    return _kept(("chapter", paths), lambda: textlayer.ChapterText([_sheet_text(p) for p in paths]))


def _registration(path: str):
    from .registration import Registration
    return _kept(("reg", path), lambda: Registration.from_json(_load(path)))


def match(marked: str, clean: str, out: str) -> list[dict]:
    from . import registration
    rows = [{"marked_sheet": m.marked_sheet, "clean_sheet": m.clean_sheet, "reason": m.reason, "metrics": {"confidence": m.confidence, "status": m.status, "similar_to": m.similar_to, "alternatives": m.alternatives[:3]}} for m in registration.match_sheets(marked, clean, workers=4)]
    _dump(out, rows)
    return rows


def register(marked: str, marked_sheet: int, clean: str, clean_sheet: int, out: str) -> dict:
    from . import registration
    r = registration.register_sheet(marked, marked_sheet, clean, clean_sheet)
    _dump(out, r.to_json())
    return summary(r)


def summary(r) -> dict:
    return {"ok": r.ok, "code": r.code, "reason": r.reason, "weak": len(r.weak_regions), "warnings": r.warnings, **{k: v for k, v in r.metrics.items() if isinstance(v, (int, float))}}


def marks(marked: str, marked_sheet: int, clean: str | None, clean_sheet: int | None, reg_path: str | None, text_path: str | None, out: str) -> list[dict]:
    """Editor's marks of one sheet as plain rows for `Store.put_marks`."""
    from . import ink
    reg = _registration(reg_path) if reg_path else None
    st = _sheet_text(text_path) if text_path else None
    kw = {"clean_text": st} if st is not None and "clean_text" in ink.detect_marks.__code__.co_varnames[: ink.detect_marks.__code__.co_argcount + ink.detect_marks.__code__.co_kwonlyargcount] else {}
    rows = []
    for m in ink.detect_marks(marked, marked_sheet, clean, clean_sheet, reg if reg is not None and reg.ok else None, **kw):
        rows.append({"origin": "ink", "sheet": marked_sheet, "rect": [round(float(v), 2) for v in m.rect], "colour": m.colour, "kind": getattr(m, "kind", None) or "remark",
                     "detail": {"parts": [[round(float(v), 2) for v in p] for p in m.parts], "tip": [round(float(v), 2) for v in m.tip] if m.tip is not None else None,
                                "near": [[round(float(v), 2) for v in q] for q in (m.near or [])], "near_text": m.near_text or "", "confidence": m.confidence}})
    _dump(out, rows)
    return rows


def sift(marked: str, marked_sheet: int, clean: str | None, clean_sheet: int | None, reg_path: str | None, text_path: str | None, marks: list[dict]) -> list[dict]:
    """What the marks of one sheet probably are, with a small picture of each."""
    from . import sift as sorter
    reg = _registration(reg_path) if reg_path and Path(reg_path).exists() else None
    return sorter.sort_marks(marked, marked_sheet, marks, clean, clean_sheet, reg, _sheet_text(text_path) if text_path and Path(text_path).exists() else None)


def shapes(path: str, sheet: int, leaves: list[dict], out: str) -> str:
    """Where the letters of a scan without text stand."""
    from . import ink
    _dump(out, ink.printed_shapes(path, sheet, leaves).to_json())
    return out


def middle_page(path: str, sheet: int) -> list[float] | None:
    from . import ink
    span = ink.middle_page(path, sheet)
    return list(span) if span else None


def annotations(path: str) -> list[dict]:
    """Annotations already in the marked file, read-only."""
    from . import ink
    rows = []
    for a in ink.read_annotations(path):
        rows.append({"origin": "annotation", "sheet": a.sheet, "rect": [round(float(v), 2) for v in a.rect], "colour": "", "kind": "remark", "key": f"{a.xref}",
                     "detail": {"type": a.type, "contents": a.contents, "author": a.author, "reply_to": a.reply_to, "parts": [pdfgeo.quad_bbox(q) for q in (a.quads or [])]}})
    return rows


def api_text(text_path: str, out: str, reg_path: str | None = None) -> str:
    """The sheet's text in the shape the browser wants; with a registration, mapped onto the scan."""
    import numpy as np
    st = _sheet_text(text_path)
    g = st.geom
    quads = np.array([c.quad for c in st.chars], float).reshape(-1, 4, 2)
    line_rects = [ln.rect for ln in st.lines]
    leaf_rects = [lf.rect for lf in st.leaves]
    width, height, mapped = g.width, g.height, False
    if reg_path:
        reg = _registration(reg_path)
        if not reg.ok:
            _dump(out, {"sheet": reg.marked_sheet, "width": reg.marked_size[0], "height": reg.marked_size[1], "mapped": False, "reason": reg.reason, "leaves": [], "lines": [], "chars": []})
            return out
        quads = reg.map_points(quads.reshape(-1, 2)).reshape(-1, 4, 2) if len(quads) else quads
        line_rects, leaf_rects = [reg.map_rect(r) for r in line_rects], [reg.map_rect(r) for r in leaf_rects]
        (width, height), mapped = reg.marked_size, True
    lo, hi = (quads.min(axis=1), quads.max(axis=1)) if len(quads) else (quads, quads)
    r2 = lambda v: [round(float(x), 2) for x in v]  # noqa: E731
    _dump(out, {"sheet": st.sheet, "width": width, "height": height, "mapped": mapped,
                "leaves": [{"side": lf.side, "printed": lf.printed, "rect": r2(r), "blank": lf.blank} for lf, r in zip(st.leaves, leaf_rects)],
                "lines": [{"side": ln.side, "no": ln.no, "role": ln.role, "rect": r2(r), "from": ln.start, "to": ln.end} for ln, r in zip(st.lines, line_rects)],
                "chars": [[c.c, *r2(a), *r2(b)] for c, a, b in zip(st.chars, lo, hi)]})
    return out


def _merge_quads(chars) -> list[list[float]]:
    """One quad per text line out of consecutive character quads."""
    out, line = [], None
    for c in chars:
        if not c.c.strip():
            continue
        if c.line != line:
            out.append(list(c.quad))
            line = c.line
        else:
            q = out[-1]
            q[2:4], q[6:8] = c.quad[2:4], c.quad[6:8]
            q[1], q[5] = min(q[1], c.quad[1]), max(q[5], c.quad[5])
            q[3], q[7] = min(q[3], c.quad[3]), max(q[7], c.quad[7])
    return out


def _even(quads: list[list[float]]) -> list[list[float]]:
    """Same top and bottom at both ends of each piece (a superscript inside must not make it slanted)."""
    out = []
    for q in quads:
        top, bottom = min(q[1], q[3]), max(q[5], q[7])
        out.append([q[0], top, q[2], top, q[4], bottom, q[6], bottom])
    return out


def from_range(text_path: str, start: int, end: int) -> dict:
    """Wording, context and exact glyph boxes of a selection given as character indexes."""
    st = _sheet_text(text_path)
    if not (0 <= start < end <= len(st.chars)):
        raise ValueError("選択範囲が正しくありません。")
    chars = st.chars[start:end]
    sides = {st.lines[c.line].side for c in chars}
    if len(sides) != 1:
        raise ValueError("左右の頁にまたがる範囲は選べません。")
    side = sides.pop()
    body = [i for i, c in enumerate(st.chars) if st.lines[c.line].side == side and st.lines[c.line].role == st.lines[chars[0].line].role]
    pos = {i: n for n, i in enumerate(body)}
    a, b = pos[start], pos[end - 1]
    leaf = st.leaf(side)
    quads = _even(_merge_quads(chars))
    return {"quote": "".join(c.c for c in chars), "before": "".join(st.chars[i].c for i in body[max(0, a - 16):a]), "after": "".join(st.chars[i].c for i in body[b + 1:b + 17]),
            "quads": quads, "rect": pdfgeo.quads_bbox(quads), "side": side, "printed": leaf.printed if leaf else None, "line_no": st.lines[chars[0].line].no, "sheet": st.sheet}


def caret_of(quads: list[list[float]], edge: str) -> list[float]:
    """Insertion point (x, top, bottom) before the first or after the last glyph."""
    q = quads[0] if edge == "before" else quads[-1]
    return [q[0], q[1], q[5]] if edge == "before" else [q[2], q[3], q[7]]


def _map_place(reg, quads, caret) -> tuple[list, list | None]:
    q = [[round(v, 2) for v in reg.map_quad(x)] for x in quads]
    c = None
    if caret:
        (x0, y0), (x1, y1) = reg.map_point(caret[0], caret[1]), reg.map_point(caret[0], caret[2])
        c = [round((x0 + x1) / 2, 2), round(y0, 2), round(y1, 2)]
    return q, c


def project(place: dict, ctx: dict) -> dict:
    """Carry a place found on the clean sheet over to the marked sheet and check there that the print agrees.

    ctx: marked, marked_sha, clean, pairs {clean_sheet: marked_sheet}, reg {marked_sheet: path}. The result is only a proposal.
    """
    from . import registration
    base = {"doc": "marked", "document_sha": ctx["marked_sha"], "side": place["side"], "printed": place["printed"], "line_no": place.get("line_no"), "method": "registered",
            "sheet": None, "quads": [], "rect": None, "caret": None, "status": "missing"}
    ms = ctx["pairs"].get(place["sheet"])
    if not ms:
        return {**base, "evidence": {"reason": "清刷りのこの見開きに対応する、校閲入りの面が見つかっていません。"}}
    base["sheet"] = ms
    path = ctx["reg"].get(ms)
    reg = _registration(path) if path and Path(path).exists() else None
    if reg is None or not reg.ok:
        return {**base, "evidence": {"reason": (reg.reason if reg else "") or "この面は位置合わせができていません。紙面で場所を指定してください。"}}
    quads, caret = _map_place(reg, place["quads"], place.get("caret"))
    chk = registration.check_location(ctx["marked"], ms, ctx["clean"], place["sheet"], reg, place["quads"])
    weak = [w.reason for w in reg.weak_at(place["rect"])]
    verdict = chk.verdict
    out = {**base, "quads": quads, "rect": [round(v, 2) for v in pdfgeo.quads_bbox(quads)], "caret": caret, "status": "proposed" if verdict == "match" else "ambiguous",
           "score": round(float(chk.score), 3), "residual": round(float((chk.dx ** 2 + chk.dy ** 2) ** 0.5), 2),
           "evidence": {"verdict": verdict, "dx": round(float(chk.dx), 2), "dy": round(float(chk.dy), 2), "sheet_p95": reg.metrics.get("p95")}}
    if verdict != "match":
        out["evidence"]["reason"] = "清刷りと校閲入りで、この場所の印刷が一致しません。" if verdict == "different" else "この場所の印刷の一致を自動では確かめられません。"
    if weak:
        out["evidence"]["weak"] = weak
    return out


def locate(payload: dict, ctx: dict) -> list[dict]:
    """Find an item on the clean sheet by its wording, then on the marked sheet. Never guesses between several hits."""
    clean = {"doc": "clean", "document_sha": ctx["clean_sha"], "sheet": payload.get("sheet"), "side": payload.get("side"), "printed": payload.get("printed"), "quads": [], "rect": None,
             "caret": None, "method": "text", "status": "missing", "evidence": {}}
    lost = {"doc": "marked", "document_sha": ctx["marked_sha"], "sheet": None, "side": payload.get("side"), "printed": payload.get("printed"), "quads": [], "rect": None, "caret": None,
            "method": "registered", "status": "missing", "evidence": {"reason": "清刷りで場所が決まっていません。"}}
    if not payload.get("quote"):
        clean["evidence"]["reason"] = "対象の表記がない候補です。必要なら紙面で場所を指定してください。"
        return [clean, lost]
    loc = _chapter_text(tuple(ctx["texts"])).locate(payload["quote"], before=payload.get("before") or "", after=payload.get("after") or "", sheet=payload.get("sheet"),
                                                    side=payload.get("side"), printed=payload.get("printed"), edge=payload.get("edge"))
    clean["evidence"]["hits"] = len(loc.hits)
    places = [[h.sheet, h.side, h.printed, h.line_no] for h in loc.hits[:20]]
    if loc.status == "ambiguous":
        said = [str(n) for n in loc.notes] + [str(n) for h in loc.hits[:1] for n in h.notes if len(loc.hits) == 1]
        clean["status"] = "ambiguous"
        clean["evidence"].update(reason=" ".join(said) or f"同じ表記が{loc.total or len(loc.hits)}か所にあり、一つに決められません。", places=places)
        return [clean, {**lost, "status": "ambiguous", "evidence": {"reason": clean["evidence"]["reason"], "places": places}}]
    if loc.status != "unique":
        clean["evidence"]["reason"] = "清刷りに同じ表記が見つかりません。"
        return [clean, lost]
    h = loc.hits[0]
    notes = [str(n) for n in (h.notes or [])]
    r2 = lambda v: [round(float(x), 2) for x in v]  # noqa: E731
    clean.update(sheet=h.sheet, side=h.side, printed=h.printed, quads=[r2(q) for q in h.quads], rect=r2(h.rect), caret=r2(h.caret) if h.caret else None, line_no=h.line_no,
                 status="proposed", score=1.0 if h.exact else 0.5)
    clean["evidence"].update(exact=bool(h.exact), notes=notes)
    if h.continues:
        clean["status"] = "ambiguous"
        clean["evidence"]["reason"] = "頁をまたぐ箇所です。頁ごとに候補を分けてください。"
        return [clean, {**lost, "status": "ambiguous", "evidence": {"reason": clean["evidence"]["reason"]}}]
    marked = project(clean, ctx)
    if not h.exact or notes:
        marked["evidence"]["notes"] = notes
        if marked["status"] == "proposed" and not h.exact:
            marked["status"] = "ambiguous"
            marked["evidence"]["reason"] = "表記が完全には一致しません。紙面で確かめてください。"
    return [clean, marked]


def place_from_selection(doc: str, sheet: int, side: str, rng: list[int] | None, rect: list[float] | None, edge: str | None, ctx: dict) -> dict:
    """Anchors for a place the user has pointed at, on the clean or on the marked sheet. The user's own choice counts as verified."""
    back = {v: k for k, v in ctx["pairs"].items()}
    cs = sheet if doc == "clean" else back.get(sheet)
    reg_path = ctx["reg"].get(sheet if doc == "marked" else ctx["pairs"].get(sheet))
    reg = _registration(reg_path) if reg_path and Path(reg_path).exists() else None
    reg = reg if reg is not None and reg.ok else None
    leaves = ctx.get("leaves") or {}
    if rng is not None:
        shape = (ctx.get("shapes") or {}).get(sheet) if doc == "marked" else None
        if cs is None and shape:  # places are known, the wording is typed by the user
            sel = from_range(shape, rng[0], rng[1])
            return {"anchors": [{"doc": "marked", "document_sha": ctx["marked_sha"], "method": "manual", "status": "verified", "score": 1.0, "caret": caret_of(sel["quads"], edge) if edge else None,
                                 "evidence": {"by": "selection", "on": "image"}, **{k: sel[k] for k in ("sheet", "side", "printed", "line_no", "quads", "rect")}}],
                    "quote": "", "before": "", "after": "", "side": sel["side"], "printed": sel["printed"]}
        if cs is None:
            raise ValueError("この面には文字情報がありません。矩形で指定してください。")
        sel = from_range(ctx["text_by_sheet"][cs], rng[0], rng[1])
        caret = caret_of(sel["quads"], edge) if edge else None
        clean = {"doc": "clean", "document_sha": ctx["clean_sha"], "method": "manual", "status": "verified", "score": 1.0, "caret": caret, "evidence": {"by": "selection"},
                 **{k: sel[k] for k in ("sheet", "side", "printed", "line_no", "quads", "rect")}}
        if doc == "marked":
            if reg is None:
                raise ValueError("この面は位置合わせができていません。矩形で指定してください。")
            quads, mcaret = _map_place(reg, sel["quads"], caret)
            marked = {**clean, "doc": "marked", "document_sha": ctx["marked_sha"], "sheet": sheet, "quads": quads, "rect": [round(v, 2) for v in pdfgeo.quads_bbox(quads)], "caret": mcaret,
                      "evidence": {"by": "selection", "on": "marked"}}
        else:
            marked = project(clean, ctx)
        return {"anchors": [clean, marked], **{k: sel[k] for k in ("quote", "before", "after", "side", "printed")}}
    if rect is None:
        raise ValueError("場所が指定されていません。")
    rect = [min(rect[0], rect[2]), min(rect[1], rect[3]), max(rect[0], rect[2]), max(rect[1], rect[3])]
    printed = (leaves.get(f"{doc}:{sheet}:{side}") or {}).get("printed")
    own = {"doc": doc, "document_sha": ctx[f"{doc}_sha"], "sheet": sheet, "side": side, "printed": printed, "quads": [pdfgeo.rect_to_quad(rect)], "rect": rect,
           "caret": [rect[0] if edge == "before" else rect[2], rect[1], rect[3]] if edge else None, "method": "manual", "status": "verified", "evidence": {"by": "rectangle"}}
    anchors = [own]
    if doc == "clean" and ctx.get("marked_sha"):
        anchors.append(project(own, ctx))
    elif doc == "marked" and reg is not None and cs:
        q = reg.inverse_quad(pdfgeo.rect_to_quad(rect))
        anchors.append({**own, "doc": "clean", "document_sha": ctx["clean_sha"], "sheet": cs, "quads": [q], "rect": pdfgeo.quad_bbox(q), "caret": None, "status": "proposed", "method": "registered"})
    return {"anchors": anchors, "quote": "", "before": "", "after": "", "side": side, "printed": printed}


def english_ranges(path: str) -> dict:
    from . import bilingual
    return {k: list(v) for k, v in bilingual.chapter_ranges(path).items()}


_APPENDIX_HEAD = re.compile(r"\s*付\s*録\s*[A-ZＡ-Ｚ]")


def _appendices(sheets: list) -> list[list]:
    """The pages of each appendix. Each begins on a page of its own, whose first line is a heading larger than the text."""
    usual = median([c.size for st in sheets for ln in st.lines if ln.role == "body" for c in st.chars[ln.start:ln.end]] or [0])
    parts: list[list] = [[]]
    begun = False
    for st in sheets:
        for side in ("left", "single", "right"):
            lines = [ln for ln in st.lines if ln.side == side]
            if any(ln.role == "body" and ln.no == 1 and _APPENDIX_HEAD.match(st.line_text(ln)) and median(c.size for c in st.chars[ln.start:ln.end]) > 1.05 * usual for ln in lines):
                if begun:
                    parts.append([])
                begun = True
            if lines and parts[-1] and parts[-1][-1].sheet == st.sheet:
                parts[-1][-1].lines.extend(lines)
            elif lines:
                parts[-1].append(replace(st, lines=lines))
    return parts


def segments(english: str, first: int, last: int, text_paths: list[str], draft: str | None, out: str, appendices: list | None = None) -> dict:
    from . import bilingual
    sheets = [_sheet_text(p) for p in text_paths]
    if appendices:  # the two editions need not use the same letters: equation numbers and equal text show what belongs together
        fit = lambda al: (sum(s.method in ("number", "text") for s in al.segments), al.stats.get("body_lines_linked", 0))  # noqa: E731
        found = [max((bilingual.align_chapter_full(english, (a, b), part) for a, b in appendices), key=fit) for part in _appendices(sheets)]
        al = bilingual.Alignment([s for f in found for s in f.segments], [g for f in found for g in f.gaps], {"parts": [f.stats for f in found]})
    else:
        al = bilingual.align_chapter_full(english, (first, last), sheets, draft)
    _dump(out, al.to_json())
    return {"segments": len(al.segments), "gaps": len(al.gaps)}


def original(path: str, ch: str, english: str, first: int, last: int, out: str) -> dict:
    from . import original as text
    blocks = text.chapter(path, ch, english, first, last)
    _dump(out, {"blocks": blocks})
    return {"blocks": len(blocks), "placed": sum(bool(b["parts"]) for b in blocks)}


def mathml(tex: str) -> str:
    from . import math_omml
    return math_omml.tex_to_mathml(tex)


# ---- output ---------------------------------------------------------------------------------


def sha256(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def build_pdf(src: str, out: str, ops: list[dict], style: dict, stamp: str | None, single: dict | None = None) -> dict:
    from . import pdf_export
    try:
        return pdf_export.build(src, out, [pdf_export.AnnotOp(**o) for o in ops], style, stamp, single=single).to_json()
    except pdf_export.ExportError as e:
        return {"problems": e.problems}


def verify_pdf(src: str, out: str, ops: list[dict], style: dict, stamp: str | None) -> dict:
    from . import pdf_export, pdf_verify
    return pdf_verify.verify(src, out, [pdf_export.AnnotOp(**o) for o in ops], style=style, test_stamp=stamp).to_json()


def build_word(which: str, rows: list[dict], meta: dict, out: str, paper: str) -> dict:
    from . import excel_export, word_export
    fn = {"internal": word_export.build_internal, "submission": word_export.build_submission}.get(which)
    report = fn(rows, meta, out, paper) if fn else excel_export.build_xlsx(rows, meta, out)
    return report if isinstance(report, dict) else (report.to_json() if hasattr(report, "to_json") else {})


