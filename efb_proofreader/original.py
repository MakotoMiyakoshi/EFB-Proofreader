"""The checked English text of the original (a Word file prepared by the user), beside the scan of the book.

The scan's own OCR text is good enough to find a place but not to read. This module reads the Word file,
finds every line of the scan in it, and so knows for each paragraph where it stands on the printed pages.
Nothing is written to either file. The result is plain data (nested lists); the browser rebuilds it from a
list of known elements, so nothing in the Word file can act as markup.

  paragraph  {"i", "role", "body": [node], "notes": [note], "parts": [{"sheet", "rect"}], "at": sheet}
  node       ["t", text, flags, note numbers] with flags from "ibuv" (v: subscript, u: superscript)
             ["m", tree, note numbers]        with tree = [element, children or text, attributes]
             ["f", number, note numbers]      a footnote mark; its text is a note of the kind "foot"
  note       {"kind": "foot" | "update" | "decided" | "reference" | "doubt" | "other", "text"}
"""

from __future__ import annotations

import re
import unicodedata
import zipfile
from bisect import bisect_right
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
MAX_XML = 200_000_000
ROLES = {"EFBBody": "body", "EFBEquation": "equation", "EFBCaption": "caption", "EFBReference": "reference", "EFBTableText": "table", "EFBCode": "code",
         "EFBNote": "body", "EFBNoteHead": "heading", "EFBSub": "heading", "EFBFigure": "figure", "Heading1": "heading", "Heading2": "heading", "Heading3": "heading"}
_PAGE = re.compile(r"\s*\[orig\.\s*p\.?\s*([ivxl\d]+)\]\s*$")
K = 7  # letters in one shingle


class OriginalError(ValueError):
    pass


# ---------------------------------------------------------------- the Word file

def _xml(z: zipfile.ZipFile, name: str):
    from lxml import etree
    if z.getinfo(name).file_size > MAX_XML:
        raise OriginalError("英文の定本ファイルが大きすぎます。")
    return etree.fromstring(z.read(name), etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True, remove_comments=True, remove_pis=True))


def _note(text: str) -> dict:
    head = text[:40]
    kind = "doubt" if head.startswith("要確認") else "reference" if head.startswith("文献") else "decided" if head.startswith("訳者の採否を反映") else "update" if re.match(r"原著者|第\d+刷|原書の誤植", head) else "other"
    return {"kind": kind, "text": text}


def chapter_key(title: str) -> str | None:
    t = unicodedata.normalize("NFKC", title).strip()
    if m := re.match(r"(?:chapter\s+)?(\d{1,2})\b", t, re.I):
        return f"ch{int(m[1]):02d}"
    if m := re.match(r"(?i:appendix\s+)?([A-Z])\b(?!\w)", t):
        return f"app-{m[1]}"
    return None


def read(path: str | Path) -> dict[str, list[dict]]:
    """Paragraphs of every chapter, in the order of the Word file."""
    try:
        with zipfile.ZipFile(path) as z:
            body = _xml(z, "word/document.xml")[0]
            notes = {}
            if "word/comments.xml" in z.namelist():
                for c in _xml(z, "word/comments.xml"):
                    notes[c.get(W + "id")] = _note("\n".join(t for p in c.iter(W + "p") if (t := "".join(x.text or "" for x in p.iter(W + "t")).strip())))
            if "word/footnotes.xml" in z.namelist():
                for f in _xml(z, "word/footnotes.xml"):
                    if f.get(W + "type") in (None, "normal"):
                        text = "\n".join("".join(x.text or "" for x in p.iter(W + "t", M + "t")) for p in f.iter(W + "p")).strip()
                        notes["f" + f.get(W + "id")] = {"kind": "foot", "text": re.sub(r"^訳注\s*[:：]\s*", "", text)}
    except (zipfile.BadZipFile, KeyError, OSError, SyntaxError) as e:
        raise OriginalError("英文の定本ファイルを読めません。") from e
    out: dict[str, list[dict]] = {}
    key, open_ids = None, []
    for p in body.iter(W + "p"):
        s = p.find(f"{W}pPr/{W}pStyle")
        style = s.get(W + "val") if s is not None else ""
        nodes, used = _inline(p, open_ids)
        text = plain(nodes)
        if style == "Heading1":
            key = chapter_key(_PAGE.sub("", text))
            if key:
                out.setdefault(key, [])
        if key is None or style not in ROLES or not text.strip():
            continue
        page = None
        if style.startswith("Heading") and (m := _PAGE.search(text)):
            page = m[1]
            _cut(nodes, len(text) - m.start())
        order = {n: k for k, n in enumerate(used)}
        for n in nodes:
            n[-1] = [order[x] for x in n[-1] if x in order]
        for n, k in order.items():  # comments mark whole paragraphs; what matters is the new wording inside
            kind = notes[n]["kind"] if n in notes else ""
            new = re.search(r"(?:^|→\s*)新(?:（[^）\n]*）|\([^)\n]*\))?\s*[:：]\s*(.+)$", notes[n]["text"], re.M) if kind in ("update", "decided") else None
            if new or kind == "decided":
                nodes = _mark_only(nodes, k, new[1].strip() if new else "\0")
        out[key].append({"i": len(out[key]), "role": ROLES[style], "level": int(style[-1]) if style.startswith("Heading") else 0, "page": page, "body": nodes,
                         "notes": [notes[n] for n in used if n in notes], "parts": []})
    if not out:
        raise OriginalError("英文の定本ファイルに章の見出しが見つかりません。")
    return out


def _cut(nodes: list, n: int) -> None:
    while n > 0 and nodes:
        if nodes[-1][0] != "t":
            return
        t = nodes[-1][1]
        nodes[-1][1] = t[:-n] if n < len(t) else ""
        n -= len(t)
        if not nodes[-1][1]:
            nodes.pop()


def _mark_only(nodes: list, k: int, wording: str) -> list:
    """Note k stays on this wording alone; when the wording is not there word for word, on nothing."""
    whole = plain(nodes)
    a = whole.find(wording)
    b = a + len(wording)
    out, at = [], 0
    for n in nodes:
        kind, *_ = n
        size, rest = len(plain([n])), [x for x in n[-1] if x != k]
        cuts = sorted({0, size, *(c - at for c in (a, b) if a >= 0 and 0 < c - at < size)}) if kind == "t" else [0, size]
        for lo, hi in zip(cuts, cuts[1:]):
            inside = a >= 0 and at + lo < b and at + hi > a
            out.append([*([kind, n[1][lo:hi], n[2]] if kind == "t" else n[:-1]), rest + [k] if inside else rest])
        at += size
    return out


def _on(rpr, tag: str) -> bool:
    e = rpr.find(W + tag) if rpr is not None else None
    return e is not None and e.get(W + "val") not in ("0", "false", "none")


def _inline(p, open_ids: list[str]) -> tuple[list, list[str]]:
    out: list = []
    used: list[str] = list(open_ids)

    def text(s: str, flags: str) -> None:
        if out and out[-1][0] == "t" and out[-1][2] == flags and out[-1][3] == open_ids:
            out[-1][1] += s
        elif s:
            out.append(["t", s, flags, list(open_ids)])

    def walk(e) -> None:
        for c in e:
            if c.tag == W + "commentRangeStart":
                open_ids.append(c.get(W + "id"))
                used.append(c.get(W + "id"))
            elif c.tag == W + "commentRangeEnd":
                if c.get(W + "id") in open_ids:
                    open_ids.remove(c.get(W + "id"))
            elif c.tag == W + "r":
                rpr = c.find(W + "rPr")
                va = rpr.find(W + "vertAlign") if rpr is not None else None
                v = va.get(W + "val") if va is not None else ""
                flags = ("i" if _on(rpr, "i") else "") + ("b" if _on(rpr, "b") else "") + ("u" if v == "superscript" else "v" if v == "subscript" else "")
                for x in c:
                    if x.tag == W + "t":
                        text(x.text or "", flags)
                    elif x.tag in (W + "tab", W + "br"):
                        text("\t" if x.tag == W + "tab" else "\n", flags)
                    elif x.tag == W + "noBreakHyphen":
                        text("-", flags)
                    elif x.tag == W + "footnoteReference":
                        used.append("f" + x.get(W + "id"))
                        out.append(["f", x.get(W + "id"), ["f" + x.get(W + "id")]])
                    elif x.tag == W + "object":
                        text("［式は原書の画像でご確認ください］", flags)
            elif c.tag == M + "oMath":
                out.append(["m", ["mrow", _maths(c), {}], list(open_ids)])
            elif c.tag in (M + "oMathPara", W + "hyperlink", W + "ins", W + "smartTag", W + "sdt", W + "sdtContent"):
                walk(c)

    walk(p)
    return out, used


# ---------------------------------------------------------------- Office maths -> MathML elements

def _val(e, path: str, default: str = "") -> str:
    x = e.find("/".join(M + s for s in path.split("/")))
    return default if x is None else x.get(M + "val", default)


def _maths(e) -> list:
    return [t for c in e for t in _one(c)] if e is not None else []


def _row(e) -> list:
    k = _maths(e)
    return k[0] if len(k) == 1 else ["mrow", k, {}]


def _op(s: str, **a) -> list:
    return ["mo", s, {k: v for k, v in a.items()}]


def _one(e) -> list:
    if not isinstance(e.tag, str) or not e.tag.startswith(M):
        return []
    tag = e.tag[len(M):]

    def part(name: str) -> list:
        return _row(e.find(M + name))

    if tag == "r":
        plain_style = _val(e, "rPr/sty") in ("p", "b") or e.find(f"{M}rPr/{M}nor") is not None
        bold = _val(e, "rPr/sty") in ("b", "bi")
        return _tokens("".join(t.text or "" for t in e.iter(M + "t")), plain_style, bold)
    if tag == "f":
        return [["mfrac", [part("num"), part("den")], {"linethickness": "0"} if _val(e, "fPr/type") == "noBar" else {}]]
    if tag in ("sSub", "sSup"):
        return [["msub" if tag == "sSub" else "msup", [part("e"), part("sub" if tag == "sSub" else "sup")], {}]]
    if tag == "sSubSup":
        return [["msubsup", [part("e"), part("sub"), part("sup")], {}]]
    if tag == "sPre":
        return [["msubsup", [["mrow", [], {}], part("sub"), part("sup")], {}], part("e")]
    if tag == "rad":
        deg = _maths(e.find(M + "deg"))
        return [["mroot", [part("e"), ["mrow", deg, {}]], {}]] if deg else [["msqrt", [part("e")], {}]]
    if tag == "d":
        beg, end, sep = _val(e, "dPr/begChr", "("), _val(e, "dPr/endChr", ")"), _val(e, "dPr/sepChr", "|")
        kids: list = [_op(beg, fence="true", stretchy="true")] if beg else []
        for n, x in enumerate(e.findall(M + "e")):
            kids += ([_op(sep, separator="true")] if n else []) + [_row(x)]
        return [["mrow", kids + ([_op(end, fence="true", stretchy="true")] if end else []), {}]]
    if tag == "nary":
        op = _op(_val(e, "naryPr/chr", "∫"), largeop="true")
        sub, sup = _maths(e.find(M + "sub")), _maths(e.find(M + "sup"))
        under = _val(e, "naryPr/limLoc") == "undOvr"
        if sub and sup:
            op = ["munderover" if under else "msubsup", [op, ["mrow", sub, {}], ["mrow", sup, {}]], {}]
        elif sub or sup:
            name = ("munder" if under else "msub") if sub else ("mover" if under else "msup")
            op = [name, [op, ["mrow", sub or sup, {}]], {}]
        return [op, part("e")]
    if tag in ("acc", "groupChr", "bar"):
        ch = _val(e, f"{tag}Pr/chr", {"acc": "^", "groupChr": "⏟", "bar": "¯"}[tag])
        ch = {"\u0302": "^", "\u0303": "~", "\u0304": "¯", "\u0305": "¯", "\u0307": "˙", "\u0308": "¨", "\u20d7": "→", "\u030c": "ˇ"}.get(ch, ch)
        low = _val(e, f"{tag}Pr/pos") == "bot" or tag == "groupChr" and not _val(e, "groupChrPr/pos")
        return [["munder" if low else "mover", [part("e"), _op(ch)], {"accentunder" if low else "accent": "true"}]]
    if tag in ("limLow", "limUpp"):
        return [["munder" if tag == "limLow" else "mover", [part("e"), part("lim")], {}]]
    if tag == "func":
        return [part("fName"), _op("\u2061"), part("e")]
    if tag == "m":
        return [["mtable", [["mtr", [["mtd", _maths(x), {}] for x in r.findall(M + "e")], {}] for r in e.findall(M + "mr")], {}]]
    if tag == "eqArr":
        return [["mtable", [["mtr", [["mtd", _maths(x), {}]], {}] for x in e.findall(M + "e")], {"columnalign": "left"}]]
    if tag in ("box", "borderBox", "phant"):
        return [part("e")]
    return _maths(e) if tag in ("e", "oMath", "num", "den", "sub", "sup", "lim", "deg", "fName") else []


def _tokens(s: str, upright: bool, bold: bool) -> list:
    out: list = []
    for m in re.finditer(r"\d+(?:[.,]\d+)*|[A-Za-z]{2,}|\s+|.", s):
        t = m[0]
        if t.isspace():
            out.append(["mspace", "", {"width": "0.28em"}])
        elif t[0].isdigit():
            out.append(["mn", t, {"mathvariant": "bold"} if bold else {}])
        elif t.isalpha() and len(t) > 1 and not upright:
            out += [["mi", c, {"mathvariant": "bold-italic"} if bold else {}] for c in t]
        elif t.isalpha():
            out.append(["mi", t, {"mathvariant": ("bold" if upright else "bold-italic") if bold else "normal"} if bold or upright else {}])
        else:
            out.append(_op(t, **({"stretchy": "false"} if t in "()[]{}|" else {})))
    return out


def plain(nodes: list) -> str:
    def flat(t) -> str:
        return t[1] if isinstance(t[1], str) else "".join(map(flat, t[1]))
    return "".join(n[1] if n[0] == "t" else flat(n[1]) for n in nodes if n[0] != "f")


# ---------------------------------------------------------------- where it stands in the scan

def _letters(s: str) -> tuple[str, list[int]]:
    """Lower-case letters and digits, and for each its position in s."""
    out, pos = [], []
    for i, c in enumerate(s):
        for d in unicodedata.normalize("NFKC", c).lower():
            if d.isascii() and d.isalnum():
                out.append(d)
                pos.append(i)
    return "".join(out), pos


def place(blocks: list[dict], pages: list[tuple[int, list[Any]]]) -> None:
    """Fill `parts` (where the paragraph stands in the scan) and `at` (its sheet, inferred where nothing was found)."""
    texts = [plain(b["body"]) for b in blocks]
    full = "\n".join(texts)
    begin = [0]
    for t in texts:
        begin.append(begin[-1] + len(t) + 1)
    hay, pos = _letters(full)
    lines = [(s, e, _letters(e.text)[0]) for s, ls in pages for e in ls]
    index: dict[str, list[int]] = defaultdict(list)
    for i in range(len(hay) - K + 1):
        index[hay[i:i + K]].append(i)
    found: list[tuple[int, int] | None] = []
    for _, _, q in lines:
        found.append(_find(q, hay, index))
    # a short line (the end of a paragraph, an equation number) takes what lies between its neighbours
    for i, (_, _, q) in enumerate(lines):
        if found[i] is None and q and 0 < i < len(lines) - 1 and found[i - 1] and found[i + 1]:
            a, b = found[i - 1][1], found[i + 1][0]
            if 0 < b - a <= max(6, 1.6 * len(q)) and SequenceMatcher(None, q, hay[a:b], autojunk=False).ratio() >= 0.5:
                found[i] = (a, b)
    for i in range(1, len(found)):  # one or two letters lost at the seam belong to the next line
        if found[i] and found[i - 1] and 0 < abs(found[i][0] - found[i - 1][1]) <= 3:
            found[i] = (found[i - 1][1], max(found[i][1], found[i - 1][1] + 1))
    rects: dict[int, dict[int, list]] = defaultdict(dict)
    count: Counter = Counter()
    for (sheet, e, _), hit in zip(lines, found):
        if hit is None:
            continue
        a, b = pos[hit[0]], pos[min(hit[1], len(pos)) - 1] + 1
        first, last = bisect_right(begin, a) - 1, bisect_right(begin, b - 1) - 1
        for k in range(first, last + 1):
            lo, hi = max(a, begin[k]), min(b, begin[k + 1])
            if first != last and hi - lo < 0.3 * (b - a):
                continue
            count[k, sheet] += 1
            r = rects[k].get(sheet)
            rects[k][sheet] = [min(r[0], e.rect[0]), min(r[1], e.rect[1]), max(r[2], e.rect[2]), max(r[3], e.rect[3])] if r else list(e.rect)
    for k, by in rects.items():
        runs: list[list[int]] = []  # a stray hit on a far page (a phrase that occurs twice) does not count
        for s in sorted(by):
            if runs and s == runs[-1][-1] + 1 and blocks[k]["role"] in ("body", "reference"):
                runs[-1].append(s)
            else:
                runs.append([s])
        keep = max(runs, key=lambda r: sum(count[k, s] for s in r))
        by = {s: by[s] for s in keep}
        blocks[k]["parts"] = [{"sheet": s, "rect": [round(v, 1) for v in r]} for s, r in sorted(by.items())]
    at = None
    for b in blocks:  # what was not found (equations, mostly) stands where the text around it stands
        if b["parts"]:
            b["at"] = b["parts"][0]["sheet"]
            at = b["parts"][-1]["sheet"]
        else:
            b["at"] = at
    at = None
    for b in reversed(blocks):
        at = b["at"] = b["at"] if b["at"] is not None else at


def _find(q: str, hay: str, index: dict[str, list[int]]) -> tuple[int, int] | None:
    n = len(q)
    if n < 10:
        return None
    votes: Counter = Counter()
    for i in range(n - K + 1):
        hits = index.get(q[i:i + K], ())
        if len(hits) <= 40:
            for h in hits:
                votes[(h - i) // 4] += 1
    if not votes:
        return None
    best = None
    for d, _ in votes.most_common(3):
        lo = max(0, d * 4 - 6)
        win = hay[lo:lo + n + 16]
        sm = SequenceMatcher(None, q, win, autojunk=False)
        bl = [m for m in sm.get_matching_blocks() if m.size >= 3]
        if not bl:
            continue
        share = sum(m.size for m in bl) / n
        a, b = lo + bl[0].b - bl[0].a, lo + bl[-1].b + bl[-1].size + (n - bl[-1].a - bl[-1].size)
        if best is None or share > best[0]:
            best = (share, max(0, a), min(len(hay), b))
    return (best[1], best[2]) if best and best[0] >= 0.62 and best[2] > best[1] else None


def chapter(path: str | Path, key: str, english: str | Path, first: int, last: int) -> list[dict]:
    from . import bilingual
    from .pdfgeo import sheet_geom
    blocks = read(path).get(key) or []
    if not blocks:
        return []
    doc = bilingual._open(english)
    pages = []
    for s in range(first, last + 1):
        h = sheet_geom(doc[s - 1]).height
        pages.append((s, [e for e in bilingual._en_lines(doc[s - 1], s) if e.base >= 0.056 * h]))
    place(blocks, pages)
    return blocks
