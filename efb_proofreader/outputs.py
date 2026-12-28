"""Turns decisions into files: annotated PDF, correction sheets for Word, a spreadsheet copy.

Every file is rebuilt from the untouched proof and the record of decisions, written to a temporary place,
read back and checked, and only then given its final, new name. Older results are never overwritten.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import unicodedata
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from .service import APPENDIX, Job, Service, error_place
from .store import StoreError, now

KINDS = {"pdf": ("注釈入りPDF", ".pdf"), "submission": ("訂正一覧_提出用", ".docx"), "internal": ("照合表_内部用", ".docx"), "excel": ("全件控え_内部用", ".xlsx")}
PURPOSES = ("preview", "trial", "candidate")
REASONS = {"version": "別の版に対する判断です。現在の版で確かめてください。", "position": "紙面での位置が確認されていません。位置を確認するか、「別紙のみ」にしてください。"}
MIN_FREE = 500_000_000
_NUMBERED = re.compile(r"[（(][A-Z]?[\d.]+[a-z]?[）)]\*?$")  # the number of a formula ends its line
_NO_PLACE = re.compile(r"[A-Za-z]+\d*-\d+-[0-9a-f]{6,}|用語|訳注|下線|出版社の照会")


def _short(item_id: str) -> str:
    head, _, tail = item_id.partition("-")
    return tail if tail and (head.startswith("ch") or head == APPENDIX) else item_id


def _names(items: list[dict]) -> dict[str, str]:
    """The one name every output uses for an item: without the chapter where that stays unique."""
    n = Counter(_short(i["id"]) for i in items)
    return {i["id"]: _short(i["id"]) if n[_short(i["id"])] == 1 else i["id"] for i in items}


def _locator(item: dict) -> str:
    """What the list of candidates says about the place, if it helps a reader: no key of the source file, no kind of correction."""
    text = item["locator"] or ""
    return "" if _NO_PLACE.fullmatch(text) else text


def _landmark(a: dict) -> str:
    """Where to look when a place was framed by hand and has no text of its own."""
    if not a.get("rect"):
        return ""
    return f"紙面の上端から約{a['rect'][1] * 25.4 / 72:.0f} mm、左端から約{a['rect'][0] * 25.4 / 72:.0f} mm"


def _formula_area(text: dict, side: str, rect: list[float]) -> list[float] | None:
    """The whole printed formula around a place, which is often no more than the formula's number. None if the place lies in a line of prose.
    Neighbouring rows belong to it as long as they are neither prose nor a formula with a number of its own."""
    lines = []
    for ln in text.get("lines", []):
        s = "".join(c[0] for c in text["chars"][ln["from"]:ln["to"]]).strip()
        if s and ln["side"] == side and ln["role"] not in ("header", "folio"):
            lines.append((ln["rect"], sum("\u3041" <= c <= "\u30fa" or "\u4e00" <= c <= "\u9fff" for c in s) > len(s) / 5, bool(_NUMBERED.search(s))))
    lines.sort(key=lambda x: x[0][1])
    x, y = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
    own = [k for k, (r, _, _) in enumerate(lines) if r[0] <= x <= r[2] and r[1] <= y <= r[3]]
    if not own or lines[own[0]][1]:
        return None
    first = last = own[0]
    while first > 0 and not any(lines[first - 1][1:]) and lines[first][0][1] - lines[first - 1][0][3] < 16:
        first -= 1
    while last + 1 < len(lines) and not any(lines[last + 1][1:]) and lines[last + 1][0][1] - lines[last][0][3] < 16:
        last += 1
    r = [ln[0] for ln in lines[first:last + 1]]
    return [min(v[0] for v in r) - 6, min(v[1] for v in r) - 5, max(v[2] for v in r) + 6, max(v[3] for v in r) + 5]


def _framed(a: dict) -> bool:
    """The place is an area framed by hand, not a run of characters."""
    return (a.get("evidence") or {}).get("by") == "rectangle"


def _plain(text: str) -> str:
    return "".join(c for c in text if c == "\n" or unicodedata.category(c) not in ("Cc", "Cs", "Co", "Cn"))


class Outputs:
    def __init__(self, service: Service):
        self.s = service
        self._hashes: dict[tuple, str] = {}

    # ---- what would go out ------------------------------------------------------------------

    def survey(self, ch: str) -> dict:
        s = self.s.store
        items = s.items(ch)
        notes = [n for n in s.notes(ch) if n["kind"] not in ("stamp", "crossed_out")]
        accepted = [i for i in items if i["decision"]["status"] == "accepted"]
        excluded = [{"uid": i["uid"], "id": i["id"], "reasons": i["blocked"], "text": " ".join(REASONS[b] for b in i["blocked"])} for i in accepted if i["blocked"]]
        warnings = self.s.state_warnings(ch)
        running = ch not in self.s.checked
        blockers = [w for w in warnings if w["code"] in ("clean_is_scan", "wrong_pair", "marked_changed", "clean_changed", "marked_missing", "clean_missing", "marked_unreadable", "clean_unreadable")]
        src = s.sources(ch)
        for role, label in (("marked", "校閲入りPDF"), ("clean", "清刷りPDF")):
            if not src.get(role):
                blockers.append({"code": f"no_{role}", "message": f"{label}がまだありません。"})
        if running:
            blockers.append({"code": "not_checked", "message": "入力ファイルの確認がまだ終わっていません。"})
        if excluded:
            blockers.append({"code": "unresolved", "message": f"採用済みのうち{len(excluded)}件が出力できない状態です。"})
        if s.open_conflicts(ch):
            blockers.append({"code": "conflicts", "message": "取り込みで内容が食い違った候補が残っています。"})
        if self.s.ws.kind != "production":
            blockers.append({"code": "test", "message": "試験用の作業領域です。返送用の版は作れません。"})
        count = lambda st: sum(1 for i in items if i["decision"]["status"] == st)  # noqa: E731
        return {"included": [i["uid"] for i in accepted if i["exportable"]], "excluded": excluded,
                "replies": [n["uid"] for n in notes if n["status"] == "replied"],
                "open": {"pending": count("pending"), "held": count("held"), "notes": sum(n["status"] in ("open", "needs_reply", "held") for n in notes)}, "blockers": blockers}

    # ---- the request for each writer --------------------------------------------------------

    @staticmethod
    def _op(i: dict, name: str, source: str) -> dict:
        a, f, kind = i["anchors"]["marked"], i["decision"]["final"], i["kind"]
        if a["document_sha"] != source:
            raise StoreError("version", "位置が別の版のPDFに対するものです。出力を中止しました。", {"item": i["id"]}, 409)
        op: dict[str, Any] = {"id": name, "label": name, "op": kind, "sheet": a["sheet"], "quads": a["quads"], "rect": a["rect"]}
        if kind in ("replace", "insert"):
            op["new_text"] = _plain(f["target"])
        if kind == "insert":
            op["caret"] = a["caret"]
        if kind == "equation":
            op["popup"] = f"別紙 {name}：{_plain(f['target'])}"
        if kind == "query":
            op["popup"] = _plain(f["target"])
            if _framed(a):
                op["quads"] = []
        if kind == "index":
            t = f["term"]
            op["popup"] = "索引：" + t.get("head", "") + (f"（{t['reading']}）" if t.get("reading") else "") + (f" {t['en']}" if t.get("en") else "")
        return op

    def _reply_op(self, n: dict) -> dict:
        return {"id": f"R{n['uid']:03d}", "label": f"R{n['uid']:03d}", "op": "reply", "sheet": n["sheet"], "quads": [], "rect": n["rect"], "popup": _plain(n["reply"])}

    def _rows(self, items: list[dict], notes: list[dict], crops: dict[int, str], names: dict[str, str]) -> list[dict]:
        rows, pages = [], {}
        if sha := self.s.store.sources((items or notes)[0]["chapter"]).get("marked") if items or notes else None:
            pages = {(lf["sheet"], lf["side"]): lf["printed"] for lf in self.s.store.leaves(sha)}  # may have been entered after the item was made
        for i in items:
            a = (i["anchors"].get("marked") or {}) if i["position"] == "verified" else {}  # an uncertain place is not stated
            f, kind, route = i["decision"]["final"], i["kind"], i["decision"]["route"]
            term = f.get("term") or {}
            text = f.get("target", "")
            rows.append({
                "id": names[i["id"]], "kind": kind, "chapter": i["chapter"], "sheet": a.get("sheet"), "side": a.get("side") or i["side"], "printed": pages.get((a.get("sheet"), a.get("side"))) or a.get("printed") or i["printed"],
                "line_no": a.get("line_no"), "landmark": _locator(i) or ("" if a.get("line_no") or i["before"] or i["after"] else _landmark(a)), "english": i["english"], "current": "" if kind == "insert" else i["quote"] or ("（PDFに枠で示した箇所）" if kind == "query" and a and _framed(a) and i["decision"]["route"] != "word" else ""),
                "corrected": term.get("head", "") if kind == "index" else ("" if kind in ("query", "delete", "underline") else text),
                "before": (i["before"] + i["quote"] if i["edge"] == "after" else i["before"]) if kind == "insert" else i["before"],
                "after": (i["quote"] + i["after"] if i["edge"] == "before" else i["after"]) if kind == "insert" else i["after"],
                "reason": i["reason"], "priority": i["priority"], "decision": "withdrawn" if i.get("withdrawn") else i["decision"]["status"], "reply": text if kind == "query" else "",
                "where": "pdf" if route == "pdf" or (kind == "index" and route == "both") else "word_only" if route == "word" else "pdf+word",
                "equation": {"number": _locator(i), "range": "", "symbol": "", "tex": f.get("tex", ""), "instruction": text, "image_path": crops.get(i["uid"])} if kind == "equation" else None,
                "internal": {"全体での番号": i["id"], "位置": i["position"], "由来": i["source"], **({"取り下げ": " ".join(str(v) for v in i["withdrawn"].values())} if i.get("withdrawn") else {}), **({"候補の所在": i["locator"]} if i["locator"] and not _locator(i) else {}), **({"読み": term.get("reading", ""), "英語": term.get("en", "")} if kind == "index" else {})}})
        for n in notes:
            rows.append({"id": f"R{n['uid']:03d}", "kind": "reply", "chapter": n["chapter"], "sheet": n["sheet"], "side": n["side"], "printed": pages.get((n["sheet"], n["side"])) or n["printed"], "line_no": None,
                         "landmark": n["near_text"] or "", "english": "", "current": n["transcription"], "corrected": "", "before": "", "after": "", "reason": "", "priority": "",
                         "decision": "accepted" if n["status"] == "replied" else "pending", "reply": n["reply"], "where": "pdf+word", "equation": None, "internal": {}})
        return rows

    # ---- the job ----------------------------------------------------------------------------

    def start(self, ch: str, kinds: list[str], purpose: str) -> Job:
        kinds = [k for k in KINDS if k in kinds]
        if not kinds or purpose not in PURPOSES:
            raise StoreError("bad_request", "出力の指定が正しくありません。")
        if purpose == "candidate":
            b = self.survey(ch)["blockers"]
            if b:
                raise StoreError("blocked", "返送候補はまだ作れません。" + " ".join(x["message"] for x in b), {"blockers": b}, 409)
        return self.s.start_job("export", ch, lambda job: self._run(job, ch, kinds, purpose), tag=(tuple(kinds), purpose))

    def _run(self, job: Job, ch: str, kinds: list[str], purpose: str) -> dict:
        ws, store, w = self.s.ws, self.s.store, self.s.workers.batch
        folder = ws.sub("exports") / ch
        folder.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(folder).free < MIN_FREE:
            raise StoreError("disk_full", "ディスクの空きが足りないため、出力を始めませんでした。", None, 507)
        self.s.backup("export")
        if purpose == "candidate":  # the originals themselves, not only our copies
            files = next(c for c in ws.chapters if c.ch == ch)
            now_src = store.sources(ch)
            for role in ("marked", "clean"):
                if w.run("sha256", getattr(files, role)) != now_src.get(role):
                    raise StoreError("input_changed", "入力ファイルが、読み込んだときから変わっています。プログラムを起動し直して確かめてください。", {"role": role}, 409)
        with store._lock:  # one consistent reading; later changes belong to the next export
            items, gone, survey, src, notes_now = store.items(ch), store.withdrawn(ch), self.survey(ch), store.sources(ch), store.notes(ch)
        if purpose == "candidate" and survey["blockers"]:
            raise StoreError("blocked", "返送候補はまだ作れません。" + " ".join(x["message"] for x in survey["blockers"]), {"blockers": survey["blockers"]}, 409)
        chosen = [i for i in items if i["exportable"]]
        names = _names(items + gone)
        replies = [n for n in notes_now if n["status"] == "replied"]
        real = ws.kind == "production" and purpose == "candidate"
        stamp = None if real else "試験出力・返送不可" if ws.kind != "production" else "確認用・返送不可"
        style = {"author": str(store.settings().get("author", "")), **(store.settings().get("style") or {})}
        tmp = Path(tempfile.mkdtemp(prefix="export-", dir=ws.sub("tmp")))
        stem = f"{ch}_{{}}_{'返送候補' if real else '試験' if ws.kind != 'production' else '確認用'}_{datetime.now():%Y%m%d-%H%M%S}"
        out: dict[str, Any] = {"files": [], "excluded": survey["excluded"]}
        pdf_name = ""
        try:
            for k in kinds:
                label, suffix = KINDS[k]
                name = stem.format(label) + suffix
                part = tmp / name
                job.step(f"{label.split('_')[0]}を作っています")
                try:
                    if k == "pdf":
                        ops = [self._op(i, names[i["id"]], src["marked"]) for i in chosen if i["decision"]["route"] != "word"] + [self._reply_op(n) for n in replies]
                        checks = self._pdf(job, src["marked"], part, ops, style, stamp)
                        members = [{"uid": i["uid"], "id": i["id"], "revision": i["decision"]["revision"], "kind": i["kind"], "sheet": i["anchors"]["marked"]["sheet"], "rect": i["anchors"]["marked"]["rect"]}
                                   for i in chosen if i["decision"]["route"] != "word"] + [{"note": n["uid"], "id": f"R{n['uid']:03d}", "revision": n["revision"], "kind": "reply", "sheet": n["sheet"], "rect": n["rect"]} for n in replies]
                        pdf_name = name
                    else:
                        rows_items = [i for i in chosen] if k == "submission" else items + gone if k == "excel" else items
                        crops = self._crops(src.get("marked"), rows_items, tmp)
                        rows = self._rows(rows_items, replies if k == "submission" else notes_now if k == "excel" else replies, crops, names)
                        meta = {"workspace": ws.kind if real or ws.kind != "production" else "test", "chapter": ch, "chapter_title": next(c["title"] for c in store.chapters() if c["ch"] == ch),
                                "proof": "再校", "pdf_name": pdf_name, "author": style["author"], "created": now(), "mark": stamp or "", "book": str(store.settings().get("book", ""))}
                        checks = w.run("build_word", k, rows, meta, str(part), str(store.settings().get("paper", ws.paper)), timeout=300)
                        members = [{"id": r["id"], "kind": r["kind"]} for r in rows]
                    digest = w.run("sha256", str(part))
                    final = folder / name
                    os.rename(part, final)
                    xid = store.record_export(ch, k, str(final), src.get("marked"), digest, members, checks, "ok")
                    out["files"].append({"id": xid, "kind": k, "name": name, "state": "ok"})
                except StoreError as e:
                    store.record_export(ch, k, name, src.get("marked"), None, [], {"error": e.message, "detail": e.detail}, "failed")
                    raise
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        job.step("")
        return out

    def _pdf(self, job: Job, sha: str, part: Path, ops: list[dict], style: dict, stamp: str | None) -> dict:
        w = self.s.workers.batch
        src = self.s.copy_of(sha)
        single = {lf["sheet"]: lf["rect"] for lf in self.s.store.leaves(sha) if lf["side"] == "single"}
        built = w.run("build_pdf", src, str(part), ops, style, stamp, single, timeout=600)
        if built.get("problems"):
            raise StoreError("export_refused", "PDFを作れませんでした。" + " ".join(built["problems"][:5]), {"problems": built["problems"]}, 409)
        if built["source_sha256"] != sha:
            raise StoreError("input_changed", "作業用コピーが元の版と一致しません。出力を中止しました。", None, 409)
        job.step("できたPDFを読み直して検査しています")
        res = w.run("verify_pdf", src, str(part), ops, style, stamp, timeout=900)
        if not res["ok"]:
            bad = [c for c in res["checks"] if c["status"] != "pass"]
            self.s.log.write("verify_failed", ch=job.ch, checks=[(c["key"], c["status"]) for c in bad])
            raise StoreError("verify_failed", "できたPDFの検査に合格しなかったため、保存しませんでした。" + " ".join(f"{c['label']}：{c['detail']}" for c in bad[:3]), {"checks": res["checks"]}, 409)
        return {**res, "notes": built["notes"], "needs_sheet": built["needs_sheet"], "warnings": built["warnings"], "per_op": built["per_op"]}

    def _crops(self, sha: str | None, items: list[dict], tmp: Path) -> dict[int, str]:
        """Enlarged pictures of equations, used when a formula cannot be written as text."""
        out = {}
        for i in items:
            a = i["anchors"].get("marked") or {}
            if i["kind"] == "equation" and sha and a.get("rect") and a["document_sha"] == sha:
                r = a["rect"]
                try:
                    text = self.s.text(sha, a["sheet"])
                    text = text if isinstance(text, dict) else json.loads(text.read_text(encoding="utf-8"))
                    area = _formula_area(text, a["side"], r) or [r[0] - 20, r[1] - 12, r[2] + 20, r[3] + 12]
                    out[i["uid"]] = self.s.workers.batch.run("crop", self.s.copy_of(sha), a["sheet"], area, 3.0, str(tmp / f"eq{i['uid']}.png"))
                except Exception as e:  # noqa: BLE001
                    self.s.log.write("crop_failed", where=error_place(e))
        return out

    # ---- finished files ---------------------------------------------------------------------

    def listing(self, ch: str | None) -> list[dict]:
        return [{**{k: x[k] for k in ("id", "ts", "ch", "kind", "state", "checks", "items", "output_sha")}, "label": KINDS[x["kind"]][0].split("_")[0], "name": Path(x["path"]).name,
                 "exists": x["state"] == "ok" and Path(x["path"]).exists(), "changed": x["state"] == "ok" and Path(x["path"]).exists() and not self._unchanged(Path(x["path"]), x["output_sha"]), "thumbs": len(x["items"]) if x["kind"] == "pdf" else 0} for x in self.s.store.exports(ch)]

    def _unchanged(self, p: Path, sha: str | None) -> bool:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
        if key not in self._hashes:
            self._hashes[key] = hashlib.sha256(p.read_bytes()).hexdigest()
        return self._hashes[key] == sha

    def file(self, xid: int) -> tuple[Path, dict]:
        x = next((x for x in self.s.store.exports() if x["id"] == xid), None)
        p = Path(x["path"]) if x and x["state"] == "ok" else None
        if p is not None and p.is_file() and not self._unchanged(p, x["output_sha"]):
            raise StoreError("file_changed", "このファイルは、検査のあとで変更されています。そのままでは渡せません。フォルダーで確かめるか、出力し直してください。", None, 409)
        root = self.s.ws.sub("exports").resolve()
        if p is None or not p.is_file() or root not in p.resolve().parents:
            raise StoreError("no_file", "出力したファイルが見つかりません。", None, 404)
        return p, x

    def thumb(self, xid: int, n: int) -> Path:
        p, x = self.file(xid)
        if x["kind"] != "pdf" or not 0 <= n < len(x["items"]):
            raise StoreError("no_thumb", "その箇所はありません。", None, 404)
        out = self.s.ws.sub("cache") / "thumbs" / f"{x['output_sha'][:24]}_{n}.png"
        if not out.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
            it = x["items"][n]
            r = it["rect"]
            self.s.workers.fast.run("crop", str(p), it["sheet"], [r[0] - 170, r[1] - 60, r[2] + 170, r[3] + 60], 2.0, str(out))
        return out

    def reveal(self, xid: int) -> None:
        import subprocess
        x = next((x for x in self.s.store.exports() if x["id"] == xid and x["state"] == "ok"), None)
        p = Path(x["path"]) if x else None
        if p is None or not p.is_file():
            raise StoreError("no_file", "出力したファイルが見つかりません。", None, 404)
        subprocess.Popen(["explorer.exe", f"/select,{p}"])  # noqa: S603,S607
