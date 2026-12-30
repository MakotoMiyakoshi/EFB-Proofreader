"""What the application does, independent of HTTP: inputs, analysis jobs, positions, pictures.

The web process keeps the record of decisions; everything that touches a PDF is sent to worker processes.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
import traceback
from collections import OrderedDict
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from statistics import median
from typing import Any, Callable

from . import __version__, answers, backup, importer, pdfgeo
from .config import Workspace, write_atomic
from .store import SCHEMA_VERSION, Store, StoreError, now, payload_sha
from .workers import Workers

APPENDIX = "appendix"  # chapter key of the proof that holds all appendices of the book
SCALES = (0.25, 0.5, 1.0, 1.5, 2.0, 2.78, 3.5, 4.5, 6.0)
IMAGE_BUDGET = 3_000_000_000
_HERE = Path(__file__).resolve().parent
_PARTS = {"text": ("textlayer", "model", "pdfgeo"), "reg": ("registration", "pdfgeo"), "marks": ("ink", "registration", "textlayer", "pdfgeo"), "seg": ("bilingual", "textlayer", "model"), "orig": ("original", "bilingual", "pdfgeo")}


@lru_cache
def version(kind: str) -> str:
    """Changes with the code that makes a cached result, so that results of older code are never reused."""
    h = hashlib.sha256()
    for m in _PARTS[kind]:
        p = _HERE / f"{m}.py"
        h.update(p.read_bytes() if p.exists() else b"")
    return h.hexdigest()[:10]


class Job:
    def __init__(self, kind: str, ch: str | None, message: str = ""):
        self.id, self.kind, self.ch, self.message = secrets.token_hex(6), kind, ch, message
        self.state, self.done, self.total, self.error, self.result = "running", 0, 0, None, None
        self.started = time.time()
        self.stop = threading.Event()
        self.tag: Any = None

    def step(self, message: str, total: int = 0) -> None:
        self.message, self.done, self.total = message, 0, total

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("id", "kind", "ch", "message", "state", "done", "total", "error", "result")}


class Log:
    """Technical log without any text from the proofs: codes, counts and types only."""

    def __init__(self, folder: Path):
        self.path, self._lock = folder / f"{datetime.now():%Y-%m}.log", threading.Lock()

    def write(self, event: str, **facts: Any) -> None:
        line = json.dumps({"ts": now(), "event": event, **facts}, ensure_ascii=False, default=str)
        with self._lock:
            try:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass


def error_place(e: BaseException) -> str:
    """Type and code position of an error, without its message (which may quote the proof)."""
    remote = re.findall(r'File "([^"]+)", line (\d+)', getattr(e.__cause__, "tb", None) or "")  # raised in a worker process
    places = remote or [(f.filename, f.lineno) for f in traceback.extract_tb(e.__traceback__)]
    return f"{type(e).__name__} @ " + " < ".join(f"{Path(name).name}:{line}" for name, line in reversed(places[-4:]))


class Service:
    def __init__(self, ws: Workspace, workers: Workers | None = None, durable: bool = True):
        self.ws = ws
        ws.prepare()
        self.log = Log(ws.sub("logs"))
        self.store = Store(ws.db, ws.kind, durable=durable)
        self.workers = workers or Workers()
        self.jobs: "OrderedDict[str, Job]" = OrderedDict()
        self._jobs_lock = threading.Lock()
        self._chapter_locks: dict[str, threading.Lock] = {}
        self.checked: set[str] = set()  # chapters whose files and pairing were checked since the start
        self._original: tuple[Any, str] = (None, "")  # (time and size, fingerprint) of the checked English text
        self._previews: "OrderedDict[str, dict]" = OrderedDict()
        self._image_locks: dict[str, threading.Lock] = {}
        self._locate_locks: dict[str, threading.Lock] = {}
        self._warnings: dict[str, list[dict]] = {}
        self._closing = threading.Event()
        self._backed_up = 0

    # ---- paths ------------------------------------------------------------------------------

    def copy_of(self, sha: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", sha) or self.store.document(sha) is None:
            raise StoreError("no_document", "この資料は登録されていません。", None, 404)
        return str(self.ws.sub("inputs") / f"{sha}.pdf")

    def _cache(self, kind: str, *parts: str) -> Path:
        p = self.ws.sub("cache") / f"{kind}-{version(kind)}"
        return p.joinpath(*parts)

    def text_path(self, sha: str, sheet: int) -> Path:
        return self._cache("text", sha[:24], f"{sheet}.json")

    def shape_path(self, sha: str, sheet: int) -> Path:
        return self._cache("marks", "shapes", sha[:24], f"{sheet}.json")

    def reg_path(self, marked: str, clean: str, ms: int, cs: int) -> Path:
        return self._cache("reg", f"{marked[:16]}_{clean[:16]}", f"{ms}_{cs}.json")

    def seg_path(self, clean: str, english: str) -> Path:
        return self._cache("seg", f"{clean[:16]}_{english[:16]}.json")

    def original_path(self, ch: str, english: str, rng: list[int]) -> Path | None:
        """Where the checked English text of a chapter is kept, or None when the user has given no such text."""
        src = self.ws.original
        if not src.exists():
            return None
        st = src.stat()
        if self._original[0] != (st.st_mtime_ns, st.st_size):
            self._original = (st.st_mtime_ns, st.st_size), hashlib.sha256(src.read_bytes()).hexdigest()
        return self._cache("orig", f"{self._original[1][:16]}_{english[:16]}", f"{ch}_{rng[0]}-{rng[1]}.json")

    # ---- jobs -------------------------------------------------------------------------------

    def start_job(self, kind: str, ch: str | None, work: Callable[[Job], Any], exclusive: bool = True, tag: Any = None) -> Job:
        with self._jobs_lock:
            if exclusive:
                for j in self.jobs.values():
                    if j.state == "running" and j.kind == kind and j.ch == ch:
                        if j.tag != tag:
                            raise StoreError("busy", "この章の別の出力を作っているところです。終わってから、もう一度押してください。", None, 409)
                        return j
            job = Job(kind, ch)
            job.tag = tag
            self.jobs[job.id] = job
            for old in [k for k, j in self.jobs.items() if j.state != "running"][:-20]:
                del self.jobs[old]

        def run() -> None:
            try:
                job.result = work(job)
                job.state = "done"
            except StoreError as e:
                job.state, job.error = "failed", {"code": e.code, "message": e.message}
                self.log.write("job_failed", kind=kind, ch=ch, code=e.code)
            except Exception as e:  # noqa: BLE001
                job.state = "failed"
                job.error = {"code": "internal", "message": str(e) if isinstance(e, ValueError) else "処理の途中で問題が起きました。もう一度試しても直らない場合は、診断を開いてください。"}
                self.log.write("job_failed", kind=kind, ch=ch, where=error_place(e))

        threading.Thread(target=run, name=f"job-{kind}-{ch}", daemon=True).start()
        return job

    def job(self, jid: str) -> dict:
        j = self.jobs.get(jid)
        if j is None:
            raise StoreError("no_job", "この処理は見つかりません。", None, 404)
        return j.as_dict()

    # ---- inputs and analysis ----------------------------------------------------------------

    def start(self) -> None:
        self.workers.warm_up()
        for n, c in enumerate(self.ws.chapters, 1):
            self.store.ensure_chapter(c.ch, c.title, n)
        self.start_job("inputs", None, self._read_inputs)
        threading.Thread(target=self._keep_backups, name="backups", daemon=True).start()

    def _warn(self, ch: str, code: str, message: str) -> None:
        rows = [w for w in self._warnings.setdefault(ch, []) if w["code"] != code]
        self._warnings[ch] = rows + [{"code": code, "message": message}]

    def _unwarn(self, ch: str, *codes: str) -> None:
        self._warnings[ch] = [w for w in self._warnings.get(ch, []) if w["code"] not in codes]

    def _read_inputs(self, job: Job) -> None:
        files: list[tuple[str, str, str]] = [(c.ch, role, getattr(c, role)) for c in self.ws.chapters for role in ("marked", "clean") if getattr(c, role)]
        if self.ws.english:
            files += [("", "english", self.ws.english)]
        job.step("入力ファイルを確かめています", len(files))
        folder = str(self.ws.sub("inputs"))
        by_source: dict[str, list[tuple[str, str]]] = {}
        for ch, role, src in files:
            by_source.setdefault(src, []).append((ch, role))
        have = {(c["ch"], role): sha for c in self.store.chapters() for role, sha in self.store.sources(c["ch"]).items()}

        def done(args, res, err) -> None:
            job.done += 1
            for ch, role in by_source[args[0]]:
                targets = [ch] if ch else [c.ch for c in self.ws.chapters]
                for t in targets:
                    if err is not None:
                        missing = isinstance(err, FileNotFoundError)
                        self._warn(t, f"{role}_missing" if missing else f"{role}_unreadable",
                                   f"{_ROLE[role]}のファイルが見つかりません。" if missing else f"{_ROLE[role]}を読めません。{err if isinstance(err, ValueError) else ''}")
                        continue
                    self.store.add_document(res["sha"], res["name"], args[0], res["bytes"], len(res["facts"]["sheets"]), res["facts"])
                    old = have.get((t, role))
                    if old and old != res["sha"]:
                        self._warn(t, f"{role}_changed", f"{_ROLE[role]}のファイルが、読み込んだときから変わっています。新しい版に切り替えると、これまでの判断は再確認が必要になります。")
                    elif not old:
                        self.store.set_source(t, role, res["sha"], actor="app")

        self.workers.batch.map("ingest", [(src, folder) for src in by_source], done, self._closing)
        for c in self.store.chapters():
            if self.store.sources(c["ch"]).get("clean") or self.store.sources(c["ch"]).get("marked"):
                self.analyse(c["ch"])

    def switch_source(self, ch: str, role: str) -> Job:
        """The user accepts the changed file as the new version."""
        c = next((c for c in self.ws.chapters if c.ch == ch), None)
        src = getattr(c, role, None) if c else None
        if not src:
            raise StoreError("no_source", "この章の入力ファイルが設定されていません。", None, 404)
        res = self.workers.batch.run("ingest", src, str(self.ws.sub("inputs")))
        self.store.add_document(res["sha"], res["name"], src, res["bytes"], len(res["facts"]["sheets"]), res["facts"])
        self.store.set_source(ch, role, res["sha"])
        self._unwarn(ch, f"{role}_changed")
        return self.analyse(ch)

    def analyse(self, ch: str, force: bool = False) -> Job:
        return self.start_job("analyse", ch, lambda job: self._analyse(job, ch, force))

    def _analyse(self, job: Job, ch: str, force: bool) -> dict:
        lock = self._chapter_locks.setdefault(ch, threading.Lock())
        with lock:
            self.checked.discard(ch)
            src = self.store.sources(ch)
            clean, marked, english = src.get("clean"), src.get("marked"), src.get("english")
            failed = 0
            if clean:
                failed += self._texts(job, clean, force)
            if marked and self._kind(marked) == "vector":
                failed += self._texts(job, marked, force)
            if clean and marked:
                failed += self._pairs(job, ch, marked, clean, force)
            if marked:
                unread = self._marks(job, ch, marked, clean, force)
                if unread:
                    self._warn(ch, "marks", f"{unread}面で朱書きを自動で拾えませんでした。その面の朱書きは、紙面を見て拾ってください。")
            if clean and marked:
                self._check_pairing(ch, marked, clean)
            self._locate(job, ch)
            if clean and english:
                try:
                    self._segments(job, ch, clean, english, force)
                except Exception as e:  # noqa: BLE001 - the proof can be worked on without it
                    self._warn(ch, "segments", "英語原著との対応づけができませんでした。英語は手で頁を送って使えます。")
                    self.log.write("segments_failed", ch=ch, where=error_place(e))
                try:
                    self._read_original(job, ch, english, force)
                    self._unwarn(ch, "original")
                except Exception as e:  # noqa: BLE001 - the scan of the book is still there
                    self._warn(ch, "original", "照合済みの英文を読み込めませんでした。原書の画像はそのまま使えます。")
                    self.log.write("original_failed", ch=ch, where=error_place(e))
            if failed:
                self._warn(ch, "partial", f"{failed}面で文字の位置を読み取れませんでした。その面は矩形で指定してください。")
            job.step("")
            self.checked.add(ch)
            return {"failed": failed}

    def _kind(self, sha: str) -> str:
        d = self.store.document(sha)
        return d["facts"].get("kind", "vector") if d else "vector"

    def _run(self, job: Job, message: str, task: str, calls: list[tuple], done: Callable[[tuple, Any], None]) -> int:
        """Run one analysis step over many sheets; returns how many failed."""
        failed = 0
        job.step(message, len(calls))

        def each(args, res, err) -> None:
            nonlocal failed
            job.done += 1
            if err is not None:
                failed += 1
                self.log.write("task_failed", task=task, ch=job.ch, where=error_place(err))
            else:
                done(args, res)

        if calls:
            self.workers.batch.map(task, calls, each, self._closing)
        if self._closing.is_set():
            raise StoreError("closing", "終了処理中です。")
        return failed

    def _texts(self, job: Job, sha: str, force: bool) -> int:
        n = self.store.document(sha)["sheets"]
        have = {lf["sheet"] for lf in self.store.leaves(sha)}
        todo = [i for i in range(1, n + 1) if force or i not in have or not self.text_path(sha, i).exists()]
        rows: list[dict] = []
        failed = self._run(job, "文字の位置を読み取っています", "sheet_text", [(self.copy_of(sha), i, str(self.text_path(sha, i))) for i in todo], lambda a, r: rows.extend(r["leaves"]))
        if rows:
            self.store.put_leaves(sha, rows)
        return failed

    def _pairs(self, job: Job, ch: str, marked: str, clean: str, force: bool) -> int:
        maps = self.store.sheet_maps(marked, clean)
        n = self.store.document(marked)["sheets"]
        if force or len(maps) < n:
            job.step("校閲入りと清刷りの対応を調べています")
            out = self._cache("reg", f"{marked[:16]}_{clean[:16]}", "match.json")
            self.store.put_sheet_maps(marked, clean, self.workers.batch.run("match", self.copy_of(marked), self.copy_of(clean), str(out), timeout=600))
            maps = self.store.sheet_maps(marked, clean)
        todo = []
        for ms, m in maps.items():
            if m["clean_sheet"] and (force or not self.reg_path(marked, clean, ms, m["clean_sheet"]).exists() or "ok" not in m["metrics"]):
                todo.append((self.copy_of(marked), ms, self.copy_of(clean), m["clean_sheet"], str(self.reg_path(marked, clean, ms, m["clean_sheet"]))))
        failed = self._run(job, "校閲入りと清刷りを重ね合わせています", "register", todo,
                           lambda a, r: self.store.set_sheet_metrics(marked, clean, a[1], {**maps[a[1]]["metrics"], **r}))
        self._marked_leaves(marked, clean)
        return failed

    def _marked_leaves(self, marked: str, clean: str) -> None:
        """Pages of the scan come from the clean sheet laid over it; a scan without partner is one page or two, as its print shows."""
        from .registration import Registration
        by_sheet: dict[int, list[dict]] = {}
        for lf in self.store.leaves(clean):
            by_sheet.setdefault(lf["sheet"], []).append(lf)
        rows = []
        sizes = self.store.document(marked)["facts"]["sheets"]
        maps = self.store.sheet_maps(marked, clean)
        alone: list[tuple[int, float, float]] = []
        for ms, (w, h, *_rest) in enumerate(sizes, 1):
            cs = (maps.get(ms) or {}).get("clean_sheet")
            p = self.reg_path(marked, clean, ms, cs) if cs else None
            reg = Registration.from_json(json.loads(p.read_text(encoding="utf-8"))) if p and p.exists() else None
            if reg is not None and reg.ok:
                rows += [{**lf, "sheet": ms, "rect": [round(v, 2) for v in reg.map_rect(lf["rect"])], "printed_source": "clean"} for lf in by_sheet.get(cs, [])]
            elif not cs and w > h and self._kind(marked) == "scan":
                alone.append((ms, w, h))
            else:
                known = {lf["side"]: lf for lf in by_sheet.get(cs, [])} if cs else {}
                sides = [("left", [0, 0, w / 2, h]), ("right", [w / 2, 0, w, h])] if w > h else [("single", [0, 0, w, h])]
                rows += [{"sheet": ms, "side": s, "rect": r, "printed": (known.get(s) or {}).get("printed"), "printed_source": "clean" if s in known else None, "blank": False} for s, r in sides]
        spans: dict[int, list[float] | None] = {}
        if alone:
            path = self.copy_of(marked)
            self.workers.batch.map("middle_page", [(path, ms) for ms, _, _ in alone], lambda a, r, err: spans.__setitem__(a[1], None if err else r), self._closing)
        usual = [lf["rect"] for lf in rows if lf["side"] != "single" and not lf["blank"]]
        for ms, w, h in alone:
            span = spans.get(ms)
            if span:
                mid = (span[0] + span[1]) / 2
                half = max(median(r[2] - r[0] for r in usual) / 2 if usual else 0, (span[1] - span[0]) / 2 + 20)
                y0, y1 = (median(r[1] for r in usual), median(r[3] for r in usual)) if usual else (0, h)
                sides = [("single", [round(max(0, mid - half), 2), round(y0, 2), round(min(w, mid + half), 2), round(y1, 2)])]
            else:
                sides = [("left", [0, 0, w / 2, h]), ("right", [w / 2, 0, w, h])]
            rows += [{"sheet": ms, "side": s, "rect": r, "printed": None, "printed_source": None, "blank": False} for s, r in sides]
        self.store.put_leaves(marked, rows)

    def _marks(self, job: Job, ch: str, marked: str, clean: str | None, force: bool) -> int:
        n = self.store.document(marked)["sheets"]
        scan = self._kind(marked) == "scan"
        if not scan:
            rows = self.workers.batch.run("annotations", self.copy_of(marked), timeout=300)
            self.store.put_marks(ch, marked, self._with_leaf(marked, rows))
            return 0
        maps = self.store.sheet_maps(marked, clean) if clean else {}
        folder = self._cache("marks", f"{marked[:16]}_{(clean or 'none')[:16]}")
        marker = folder / "stored2"  # the number changes when marks have to be read again
        calls = []
        for ms in range(1, n + 1):
            cs = (maps.get(ms) or {}).get("clean_sheet")
            reg = self.reg_path(marked, clean, ms, cs) if clean and cs else None
            out = folder / f"{ms}_{cs or 0}.json"
            if force or not out.exists() or not marker.exists():
                calls.append((self.copy_of(marked), ms, self.copy_of(clean) if clean and cs else None, cs, str(reg) if reg and reg.exists() else None,
                              str(self.text_path(clean, cs)) if clean and cs and self.text_path(clean, cs).exists() else None, str(out)))
        rows: list[dict] = []
        read: set[int] = set()  # a sheet that could not be read keeps the marks it had

        def got(a, r) -> None:
            read.add(a[1])
            rows.extend(r)

        failed = self._run(job, "朱書きを探しています", "marks", calls, got)
        if calls:
            self.store.put_marks(ch, marked, self._with_leaf(marked, rows), read)
            if not failed:
                write_atomic(marker, b"1")
        return failed

    def _with_leaf(self, sha: str, rows: list[dict]) -> list[dict]:
        by: dict[int, list[dict]] = {}
        for lf in self.store.leaves(sha):
            by.setdefault(lf["sheet"], []).append(lf)
        for r in rows:
            cx = (r["rect"][0] + r["rect"][2]) / 2
            leaves = by.get(r["sheet"], [])
            hit = min(leaves, key=lambda lf: max(lf["rect"][0] - cx, cx - lf["rect"][2], 0), default=None)
            r["side"], r["printed"] = (hit["side"], hit["printed"]) if hit else (None, None)
        return rows

    def _check_pairing(self, ch: str, marked: str, clean: str) -> None:
        maps = self.store.sheet_maps(marked, clean)
        used = {m["clean_sheet"] for m in maps.values() if m["clean_sheet"] and m["metrics"].get("ok")}
        total = self.store.document(clean)["sheets"]
        self._unwarn(ch, "wrong_pair", "clean_is_scan", "sheets_unmatched", "marked_extra")
        if self._kind(clean) == "scan":
            self._warn(ch, "clean_is_scan", "清刷りとして指定されたファイルがスキャン画像です。校閲入りと清刷りの指定が逆になっていないか確かめてください。")
        if total and len(used) < total * 0.5:
            self._warn(ch, "wrong_pair", f"清刷り{total}面のうち、校閲入りと重なったのは{len(used)}面だけです。別の章か別の版の可能性があります。")
        elif len(used) < total:
            self._warn(ch, "sheets_unmatched", f"清刷り{total}面のうち{total - len(used)}面は、校閲入りとの対応が決まっていません。")
        extra = [ms for ms, m in maps.items() if not m["clean_sheet"]]
        if extra:
            self._warn(ch, "marked_extra", f"校閲入りの{_ranges(extra)}面目には、対応する清刷りがありません。")

    def _segments(self, job: Job, ch: str, clean: str, english: str, force: bool) -> None:
        out = self.seg_path(clean, english)
        c = next(c for c in self.store.chapters() if c["ch"] == ch)
        rng, parts = c["english_range"], []
        if not rng or ch == APPENDIX:
            p = self._cache("seg", f"ranges_{english[:16]}.json")
            if not p.exists():
                write_atomic(p, json.dumps(self.workers.batch.run("english_ranges", self.copy_of(english), timeout=300)).encode())
            ranges = json.loads(p.read_text())
            parts = [r for k, r in ranges.items() if k.startswith("app-")] if ch == APPENDIX else []
            rng = rng or ([min(r[0] for r in parts), max(r[1] for r in parts)] if parts else ranges.get(ch))
            if not rng:
                self._warn(ch, "no_english", "英語原著の該当範囲が分かりません。")
                return
            self.store.set_english_range(ch, *rng)
        if out.exists() and not force:
            return
        job.step("英語原著との対応を調べています")
        cfg = next((c for c in self.ws.chapters if c.ch == ch), None)
        n = self.store.document(clean)["sheets"]
        texts = [str(self.text_path(clean, i)) for i in range(1, n + 1) if self.text_path(clean, i).exists()]
        draft = cfg.draft if cfg and cfg.draft and Path(cfg.draft).exists() else None
        self.workers.batch.run("segments", self.copy_of(english), rng[0], rng[1], texts, draft, str(out), parts, timeout=600)

    def _read_original(self, job: Job, ch: str, english: str, force: bool) -> None:
        rng = next(c for c in self.store.chapters() if c["ch"] == ch)["english_range"]
        out = self.original_path(ch, english, rng) if rng else None
        if out is None or out.exists() and not force:
            return
        job.step("照合済みの英文を原書の頁に合わせています")
        self.workers.batch.run("original", str(self.ws.original), ch, self.copy_of(english), rng[0], rng[1], str(out), timeout=300)

    # ---- positions --------------------------------------------------------------------------

    def context(self, ch: str) -> dict:
        """Everything a worker needs to find a place in this chapter."""
        src = self.store.sources(ch)
        clean, marked = src.get("clean"), src.get("marked")
        if not clean:
            raise StoreError("no_clean", "この章には清刷りがありません。", None, 409)
        n = self.store.document(clean)["sheets"]
        by_sheet = {i: str(self.text_path(clean, i)) for i in range(1, n + 1) if self.text_path(clean, i).exists()}
        maps = self.store.sheet_maps(marked, clean) if marked else {}
        pairs = {m["clean_sheet"]: ms for ms, m in maps.items() if m["clean_sheet"]}
        shapes = {i: str(self.shape_path(marked, i)) for i in range(1, self.store.document(marked)["sheets"] + 1) if i not in set(pairs.values()) and self.shape_path(marked, i).exists()} if marked else {}
        return {"shapes": shapes, "clean_sha": clean, "marked_sha": marked or "", "clean": self.copy_of(clean), "marked": self.copy_of(marked) if marked else "", "texts": list(by_sheet.values()),
                "text_by_sheet": by_sheet, "pairs": pairs, "reg": {ms: str(self.reg_path(marked, clean, ms, cs)) for cs, ms in pairs.items()},
                "leaves": {f"{doc}:{lf['sheet']}:{lf['side']}": {"printed": lf["printed"]} for doc, sha in (("clean", clean), ("marked", marked)) if sha for lf in self.store.leaves(sha)}}

    def _locate(self, job: Job, ch: str) -> None:
        if not self.store.sources(ch).get("clean"):
            return
        with self._locate_locks.setdefault(ch, threading.Lock()):  # one after the other: the next job finds the work of this one done
            uids = self.store.unlocated(ch)
            if not uids:
                return
            ctx = self.context(ch)
            calls = []
            for u in uids:
                it = self.store.item(u)
                p = {k: it[k] for k in ("quote", "before", "after", "sheet", "side", "printed", "edge")}
                p["uid"] = u
                calls.append((p, ctx))
            self._run(job, "候補の位置を確かめています", "locate", calls, lambda a, r: self.store.put_located(a[0]["uid"], r))

    def new_item(self, body: dict) -> dict:
        ch, kind = body["ch"], body["kind"]
        src = self.store.sources(ch)
        doc = next((r for r in ("clean", "marked") if src.get(r) and src[r] == body["doc"]), None)
        if doc is None:
            raise StoreError("no_document", "表示中の資料がこの章のものではありません。画面を読み込み直してください。", None, 409)
        edge = body.get("edge") if kind == "insert" else None
        rng = [body["range"]["from"], body["range"]["to"]] if body.get("range") else None
        try:
            place = self.workers.fast.run("place_from_selection", doc, body["sheet"], body["side"], rng, body.get("rect"), edge, self.context(ch))
        except ValueError as e:
            raise StoreError("bad_place", str(e)) from e
        quote = place["quote"] or (body.get("quote") or "").strip()
        if not quote and rng is not None and kind != "query":
            raise StoreError("no_wording", "この面は画像だけなので、紙面の文を「現行の文」に入力してください。")
        if not quote and kind == "equation":
            quote = "（印の箇所）"
        a = place["anchors"][0]
        clean = next((x for x in place["anchors"] if x["doc"] == "clean"), a)
        raw = {"schema": 1, "id": "new", "project": self.ws.project, "chapter": ch, "source": "user", "document": src.get("clean") or "", "kind": kind, "printed": a["printed"],
               "sheet": clean["sheet"], "side": a["side"], "english": body.get("english") or "", "english_sheet": body.get("english_sheet"), "locator": "", "quote": quote,
               "before": place["before"], "after": place["after"], "target": body.get("target") or "", "reason": body.get("reason") or "", "priority": body.get("priority") or "B",
               "edge": edge, "term": body.get("term") if kind == "index" else None, "ext": {"tex": body["tex"]} if body.get("tex") else None}
        payload = self._checked(raw)
        payload["id"] = ""
        uid = self.store.create_item(payload, place["anchors"], accept=bool(body.get("accept")), session=body.get("session"), request=body.get("request"))
        return self.store.item(uid)

    @staticmethod
    def _checked(raw: dict) -> dict:
        from pydantic import ValidationError
        try:
            return importer.to_payload(raw)
        except ValidationError as e:
            raise StoreError("bad_item", " ".join(importer._messages(e))) from e

    def bulk(self, ch: str) -> dict:
        """Pending items that can be accepted together (corrections and index terms apart), and those that have to be looked at one by one, with the reason."""
        marks: dict[int, list] = {}
        for n in self.store.notes(ch):
            if n["kind"] not in ("stamp", "crossed_out") and n["status"] != "rejected":
                marks.setdefault(n["sheet"], []).extend(n.get("parts") or [n["rect"]])
        ready, index, single = [], [], []
        for i in self.store.items(ch):
            if i["decision"]["status"] != "pending":
                continue
            m = i["anchors"].get("marked") or {}
            boxes = [pdfgeo.quad_bbox(q) for q in m.get("quads") or []]
            if i["decision"]["needs_recheck"]:
                why = "見直しが必要です"
            elif i["position"] not in ("proposed", "verified"):
                why = "位置を紙面で確かめてください"
            elif any(min(b[2], r[2]) - max(b[0], r[0]) > 1 and min(b[3], r[3]) - max(b[1], r[1]) > 1 for b in boxes for r in marks.get(m["sheet"], [])):
                why = "校閲者の書き込みと重なっています"
            else:
                (index if i["kind"] == "index" else ready).append({"uid": i["uid"], "revision": i["decision"]["revision"], "anchor_revision": m["revision"]})
                continue
            single.append({"id": i["id"], "printed": i["printed"], "why": why})
        return {"ready": ready, "index": index, "single": single}

    def bulk_accept(self, ch: str, wanted: list[dict], session: str | None = None) -> dict:
        """Accept what the user has confirmed; anything that changed since then is left alone."""
        now = self.bulk(ch)
        allowed = {(r["uid"], r["revision"], r["anchor_revision"]) for r in now["ready"] + now["index"]}
        chosen = [r for r in wanted if (r.get("uid"), r.get("revision"), r.get("anchor_revision")) in allowed]
        if not chosen:
            raise StoreError("nothing", "まとめて採用できる候補がありません。画面を読み込み直してください。", None, 409)
        self.backup("bulk")
        done = 0
        for r in chosen:
            try:
                self.store.decide(r["uid"], "accept", r["revision"], seen={"anchor_revision": r["anchor_revision"], "by": "bulk"}, session=session)
                done += 1
            except StoreError as e:
                self.log.write("bulk_skipped", uid=r["uid"], code=e.code)
        return {"accepted": done, "left": len(wanted) - done}

    def sift(self, ch: str, status: str = "open") -> Job:
        """Look once more at the pencil marks of a chapter: which are probably no remarks? Red ones always count as remarks. Changes nothing.
        With `status` "rejected": the pictures of the rejected marks, of whatever colour, so that they can be put back."""
        if status not in ("open", "rejected"):
            raise StoreError("bad_status", "その状態には変更できません。", status)
        src = self.store.sources(ch)
        marked, clean = src.get("marked"), src.get("clean")
        if not marked:
            raise StoreError("no_document", "この章には校閲入りPDFがありません。", None, 409)
        sheets: dict[int, list[dict]] = {}
        for n in self.store.notes(ch):
            ask = n["status"] == status and n["kind"] not in ("stamp", "crossed_out") and (status == "rejected" or (n["origin"] == "ink" and n["colour"] != "red" and not n["transcription"] and not n["reply"]))
            sheets.setdefault(n["sheet"], []).append({**{k: n[k] for k in ("uid", "rect", "colour", "kind", "revision", "printed", "side")}, "parts": n.get("parts") or [], "ask": ask})
        maps = self.store.sheet_maps(marked, clean) if clean else {}
        calls = []
        for sheet, rows in sorted(sheets.items()):
            if any(r["ask"] for r in rows):
                cs = (maps.get(sheet) or {}).get("clean_sheet")
                calls.append((self.copy_of(marked), sheet, self.copy_of(clean) if cs else None, cs, str(self.reg_path(marked, clean, sheet, cs)) if cs else None, str(self.text_path(clean, cs)) if cs else None, rows))

        def work(job: Job) -> dict:
            out: list[dict] = []

            def keep(args, res) -> None:
                facts = {r["uid"]: r for r in args[-1]}
                out.extend({**r, "sheet": args[1], **{k: facts[r["uid"]][k] for k in ("revision", "printed", "side", "colour")}} for r in res)
            failed = self._run(job, "鉛筆の印を見直しています", "sift", calls, keep)
            order = {n["uid"]: k for k, n in enumerate(self.store.notes(ch))}
            return {"marks": sorted(out, key=lambda r: order.get(r["uid"], len(order))), "failed": failed}
        return self.start_job("sift", ch, work, tag=status)

    def set_notes(self, ch: str, status: str, wanted: list[tuple[int, int]], request: str, session: str | None = None) -> dict:
        """Reject many marks, or put them back, in one step that can be undone. Only marks of this chapter that have not changed since."""
        have = {(n["uid"], n["revision"]) for n in self.store.notes(ch)}
        rows = [tuple(r) for r in wanted if tuple(r) in have]
        if rows and status == "rejected":
            self.backup("sift")
        done = set(self.store.set_notes(rows, status, request, session=session))
        if not done:
            raise StoreError("nothing", "変更できる朱書きがありません。画面を読み込み直してください。", None, 409)
        return {"notes": [n for n in self.store.notes(ch) if n["uid"] in done], "left": len(wanted) - len(done)}

    def move_anchor(self, uid: int, body: dict, actor: str = "user") -> dict:
        it = self.store.item(uid)
        src = self.store.sources(it["chapter"])
        if body.get("confirm"):
            if actor != "user":
                raise StoreError("user_only", "位置の確認は本人だけができます。", None, 409)
            m = it["anchors"].get("marked")
            if not m or not m["quads"] or m["document_sha"] != src.get("marked"):
                raise StoreError("no_place", "確認できる位置がありません。紙面で場所を指定してください。", None, 409)
            anchors = [{**m, "status": "verified", "evidence": {**m["evidence"], "verified_by": "user"}}]
        else:
            doc = next((r for r in ("clean", "marked") if src.get(r) and src[r] == body.get("doc")), None)
            if doc is None:
                raise StoreError("no_document", "表示中の資料がこの章のものではありません。画面を読み込み直してください。", None, 409)
            rng = [body["range"]["from"], body["range"]["to"]] if body.get("range") else None
            try:
                anchors = self.workers.fast.run("place_from_selection", doc, body["sheet"], body["side"], rng, body.get("rect"), it["edge"], self.context(it["chapter"]))["anchors"]
            except ValueError as e:
                raise StoreError("bad_place", str(e)) from e
        if actor != "user":  # a proposal for the user to confirm; it never counts as the user's own choice
            if it["decision"]["status"] != "pending" or it["decision"]["revision"] != body["revision"]:
                raise StoreError("touched", "本人が扱った項目の位置は変更できません。", None, 409)
            self.store.put_located(uid, [{**a, "status": "proposed"} for a in anchors], actor)
            return self.store.item(uid)
        return self.store.set_anchor(uid, anchors, body["revision"], session=body.get("session"), confirmed=bool(body.get("confirm")))

    # ---- candidates -------------------------------------------------------------------------

    def _plan_answers(self, d: dict) -> dict:
        ch = d.get("chapter")
        if ch not in {c["ch"] for c in self.store.chapters()}:
            raise StoreError("no_chapter", "答えのファイルにある章が、登録されていません。", str(ch)[:20])
        now = self.bulk(ch)
        return {"ch": ch, **answers.plan(d, self.store.items(ch), {r["uid"]: r["anchor_revision"] for r in now["ready"] + now["index"]})}

    def _commit_answers(self, p: dict, actor: str) -> dict:
        """Take over the answers as they were shown; whatever has changed since then stays as it is."""
        plan = self._plan_answers(p["answers"])
        if not plan["apply"]:
            raise StoreError("nothing", "取り込める答えがありません。", None, 409)
        self.backup("answers")
        shown, done, left = p["shown"], 0, 0
        for a in plan["apply"]:
            if (a["uid"], a["revision"]) not in shown:
                left += 1
                continue
            seen = {"anchor_revision": a["anchor_revision"], "by": "answers"} if a["anchor_revision"] is not None and a["action"] == "accept" else None
            try:
                self.store.decide(a["uid"], a["action"], a["revision"], a["final"], None, seen, actor, None, f"採否画面の答え：{p['name']}" + (f"　{a['comment']}" if a["comment"] else ""))
                done += 1
            except StoreError as e:
                left += 1
                self.log.write("answer_skipped", uid=a["uid"], code=e.code)
        return {"answers": done, "left": left, "job": None}

    def import_preview(self, name: str, data: bytes) -> dict:
        given = answers.read(data)
        if given is not None:
            plan = self._plan_answers(given)
            token = secrets.token_urlsafe(18)
            self._previews[token] = {"name": name, "answers": given, "shown": {(a["uid"], a["revision"]) for a in plan["apply"]}}
            while len(self._previews) > 5:
                self._previews.popitem(last=False)
            return {"token": token, "name": name, "answers": True, "chapter": plan["ch"], "counts": plan["counts"], "left": plan["left"]}
        chapters = {c["ch"]: self.store.sources(c["ch"]) for c in self.store.chapters()}
        known = {}
        for r in self.store.query("SELECT project, ext_id, payload_sha FROM items ORDER BY version"):
            known[(r["project"], r["ext_id"])] = r["payload_sha"]
        res = importer.preview(data, chapters, known, {self.ws.project} | ({"DEMO"} if self.ws.kind != "production" else set()), self.ws.kind != "production", payload_sha)
        token = secrets.token_urlsafe(18)
        self._previews[token] = {"name": name, "sha": res["sha256"], "payloads": res.pop("payloads"), "errors": len(res["errors"])}
        while len(self._previews) > 5:
            self._previews.popitem(last=False)
        return {"token": token, "name": name, **res}

    def import_commit(self, token: str, allow_partial: bool, actor: str = "user") -> dict:
        p = self._previews.get(token)
        if p is None:
            raise StoreError("no_preview", "確認画面の有効期限が切れました。ファイルを選び直してください。", None, 409)
        if "answers" in p:
            res = self._commit_answers(p, actor)
            del self._previews[token]
            return res
        if p["errors"] and not allow_partial:
            raise StoreError("has_errors", f"{p['errors']}行に誤りがあります。正しい行だけを取り込むか、ファイルを直してください。", None, 409)
        if not p["payloads"]:
            raise StoreError("nothing", "取り込める候補がありません。")
        self.backup("import")
        res = self.store.import_items(p["name"], p["sha"], p["payloads"], actor=actor)
        del self._previews[token]
        job = None
        for ch in sorted({x["chapter"] for x in p["payloads"]}):
            job = self.start_job("locate", ch, lambda j, ch=ch: self._locate(j, ch), exclusive=False)
        return {**{k: res[k] for k in ("added", "same", "conflicts")}, "job": job.as_dict() if job else None}

    def resolve_conflict(self, cid: int, use_incoming: bool, actor: str = "user", asked: str = "") -> dict:
        """Keep the stored candidate or take the new wording, whose place is then looked for."""
        uid = self.store.resolve_conflict(cid, use_incoming, actor, asked)
        if uid is None:
            return {"item": None}
        item = self.store.item(uid)
        job = self.start_job("locate", item["chapter"], lambda j: self._locate(j, item["chapter"]), exclusive=False)
        return {"item": item, "job": job.as_dict()}

    # ---- pictures and text ------------------------------------------------------------------

    def image(self, sha: str, sheet: int, scale: float) -> Path:
        path = self.copy_of(sha)
        facts = self.store.document(sha)["facts"]
        if not 1 <= sheet <= len(facts["sheets"]):
            raise StoreError("no_sheet", "その面はありません。", None, 404)
        native = facts["sheets"][sheet - 1][3] if len(facts["sheets"][sheet - 1]) > 3 else 0
        s = next((x for x in SCALES if x >= scale - 1e-6), SCALES[-1])
        if native:
            s = min(s, round(native, 3))
        base = self.ws.sub("cache") / "img" / sha[:24] / f"{sheet}_{round(s * 100)}"
        with self._jobs_lock:
            lock = self._image_locks.setdefault(str(base), threading.Lock())
        with lock:
            for suffix in (".png", ".jpg"):
                p = base.with_name(base.name + suffix)
                if p.exists():
                    return p
            return Path(self.workers.fast.run("render", path, sheet, s, str(base)))

    def text(self, sha: str, sheet: int) -> Path | dict:
        """Text of a sheet for the browser; on a scan, the clean text carried over by the registration."""
        self.copy_of(sha)
        sizes = self.store.document(sha)["facts"]["sheets"]
        if not 1 <= sheet <= len(sizes):
            raise StoreError("no_sheet", "その面はありません。", None, 404)
        own = self.text_path(sha, sheet)
        if own.exists():
            out = own.with_name(f"{sheet}.api.json")
            return out if out.exists() else Path(self.workers.fast.run("api_text", str(own), str(out)))
        for c in self.store.chapters():
            src = self.store.sources(c["ch"])
            if src.get("marked") == sha and src.get("clean"):
                clean = src["clean"]
                m = self.store.sheet_maps(sha, clean).get(sheet)
                if m and m["clean_sheet"]:
                    reg, txt = self.reg_path(sha, clean, sheet, m["clean_sheet"]), self.text_path(clean, m["clean_sheet"])
                    if reg.exists() and txt.exists():
                        out = reg.with_name(f"{reg.stem}.text-{version('text')}.json")
                        return out if out.exists() else Path(self.workers.fast.run("api_text", str(txt), str(out), str(reg)))
                if not (m and m["clean_sheet"]) and self._kind(sha) == "scan":
                    p = self.shape_path(sha, sheet)
                    if not p.exists():
                        self.workers.fast.run("shapes", self.copy_of(sha), sheet, [lf for lf in self.store.leaves(sha) if lf["sheet"] == sheet], str(p))
                    out = p.with_name(f"{sheet}.api-{version('text')}.json")
                    return out if out.exists() else Path(self.workers.fast.run("api_text", str(p), str(out)))
        return {"sheet": sheet, "width": sizes[sheet - 1][0], "height": sizes[sheet - 1][1], "mapped": False, "reason": "この面には使える文字情報がありません。矩形で指定できます。",
                "leaves": [{k: lf[k] for k in ("side", "printed", "rect", "blank")} for lf in self.store.leaves(sha) if lf["sheet"] == sheet], "lines": [], "chars": []}

    def trim_images(self) -> None:
        """Keep the picture cache within its budget, oldest first."""
        files = []
        for p in (self.ws.sub("cache") / "img").rglob("*"):
            if p.is_file():
                st = p.stat()
                files.append((st.st_mtime, st.st_size, p))
        total = sum(f[1] for f in files)
        for _, size, p in sorted(files):
            if total <= IMAGE_BUDGET:
                break
            try:
                p.unlink()
                total -= size
            except OSError:
                pass

    # ---- overview ---------------------------------------------------------------------------

    def _source(self, sha: str | None) -> dict | None:
        d = self.store.document(sha) if sha else None
        return None if d is None else {"sha": sha, "name": d["name"], "sheets": d["sheets"], "kind": d["facts"].get("kind", "vector")}

    def state(self) -> dict:
        chapters, english = [], None
        for c in self.store.chapters():
            src = self.store.sources(c["ch"])
            clean, marked = src.get("clean"), src.get("marked")
            english = english or self._source(src.get("english"))
            maps = self.store.sheet_maps(marked, clean) if marked and clean else {}
            paired = [m for m in maps.values() if m["clean_sheet"]]
            counts = self.store.counts(c["ch"])
            last = counts.pop("last_saved")
            running = any(j.state == "running" and j.kind == "analyse" and j.ch == c["ch"] for j in self.jobs.values())
            chapters.append({
                "ch": c["ch"], "title": c["title"], "sources": {"marked": self._source(marked), "clean": self._source(clean)},
                "ready": {"text": bool(clean and self.store.leaves(clean)), "registration": {"done": sum(bool(m["metrics"].get("ok")) for m in paired), "total": len(paired),
                                                                                                 "weak": sum((m["metrics"].get("weak_share") or 0) > 0.15 or m["metrics"].get("status") == "doubtful" for m in paired)},
                          "ink": bool(self.store.notes(c["ch"])), "segments": bool(clean and src.get("english") and self.seg_path(clean, src["english"]).exists()), "running": running},
                "counts": counts, "last_saved": last, "warnings": self._warnings.get(c["ch"], [])})
        ui = self.store.ui_state()
        return {"app": {"version": __version__, "schema": SCHEMA_VERSION}, "workspace": {"kind": self.ws.kind, "label": self.ws.label, "project": self.ws.project}, "chapters": chapters, "english": english,
                "settings": self.store.settings(), "position": {"ch": None, "mode": "home", "item": None, "note": None, "filters": {}, "view": {}, **ui},
                "jobs": [{**j.as_dict(), "result": None} for j in self.jobs.values() if j.state == "running" or time.time() - j.started < 600]}

    def chapter(self, ch: str) -> dict:
        c = next((c for c in self.store.chapters() if c["ch"] == ch), None)
        if c is None:
            raise StoreError("no_chapter", "その章は登録されていません。", None, 404)
        src = self.store.sources(ch)
        clean, marked, english = src.get("clean"), src.get("marked"), src.get("english")
        maps = self.store.sheet_maps(marked, clean) if marked and clean else {}
        back = {m["clean_sheet"]: ms for ms, m in maps.items() if m["clean_sheet"]}

        def sheets(sha: str, extra: Callable[[int], dict]) -> list[dict]:
            leaves: dict[int, list[dict]] = {}
            for lf in self.store.leaves(sha):
                leaves.setdefault(lf["sheet"], []).append({k: lf[k] for k in ("side", "printed", "rect", "blank", "in_scope", "printed_source")})
            return [{"sheet": i, "width": s[0], "height": s[1], **extra(i), "leaves": leaves.get(i, [])} for i, s in enumerate(self.store.document(sha)["facts"]["sheets"], 1)]

        def pair(i: int) -> dict:
            m = maps.get(i) or {}
            return {"clean_sheet": m.get("clean_sheet"), "map": m.get("state", "none"), "reason": m.get("reason", ""), "registered": bool((m.get("metrics") or {}).get("ok")),
                    "residual": (m.get("metrics") or {}).get("p95")}

        out: dict[str, Any] = {"ch": ch, "title": c["title"], "marked": None, "clean": None, "english": None, "warnings": self._warnings.get(ch, [])}
        if marked:
            out["marked"] = {"sha": marked, "kind": self._kind(marked), "sheets": sheets(marked, pair)}
        if clean:
            out["clean"] = {"sha": clean, "kind": self._kind(clean), "sheets": sheets(clean, lambda i: {"marked_sheet": back.get(i)})}
        if english:
            f = self.store.document(english)["facts"]["sheets"]
            r = c["english_range"] or [1, len(f)]
            out["english"] = {"sha": english, "range": r, "known": bool(c["english_range"]), "total": len(f), "sheets": {str(i): {"width": s[0], "height": s[1]} for i, s in enumerate(f, 1)}}
        return out

    def segments(self, ch: str) -> dict:
        src = self.store.sources(ch)
        p = self.seg_path(src.get("clean", "x"), src.get("english", "x"))
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"segments": [], "gaps": []}

    def original(self, ch: str) -> dict:
        english = self.store.sources(ch).get("english")
        rng = next((c["english_range"] for c in self.store.chapters() if c["ch"] == ch), None)
        p = self.original_path(ch, english, rng) if english and rng else None
        return json.loads(p.read_text(encoding="utf-8")) if p and p.exists() else {"blocks": []}

    def pair_sheets(self, ch: str, marked_sheet: int, clean_sheet: int | None) -> Job:
        src = self.store.sources(ch)
        self.store.set_sheet_pair(src["marked"], src["clean"], marked_sheet, clean_sheet)
        return self.analyse(ch)

    # ---- backups ----------------------------------------------------------------------------

    def state_warnings(self, ch: str) -> list[dict]:
        return list(self._warnings.get(ch, []))

    def backup(self, reason: str) -> Path:
        p = backup.create(self.store, self.ws.sub("backups"), reason, {"chapters": [{"ch": c.ch, "title": c.title} for c in self.ws.chapters], "project": self.ws.project})
        self._backed_up = self.store.one("SELECT coalesce(max(id), 0) FROM events")[0]
        backup.prune(self.ws.sub("backups"))
        return p

    def _keep_backups(self) -> None:
        """An automatic backup at the start and then every half hour in which something was decided."""
        while True:
            try:
                last = self.store.one("SELECT coalesce(max(id), 0) FROM events")[0]
                if last and last != self._backed_up and not any(j.state == "running" and j.kind in ("inputs", "analyse") for j in self.jobs.values()):
                    self.backup("auto")
            except StoreError as e:
                self.log.write("backup_failed", code=e.code)
            if self._closing.wait(1800 if self._backed_up else 60):
                return

    def restore(self, name: str) -> dict:
        """Swap in a checked backup. The current record is saved before; on any problem it stays in use."""
        if any(j.state == "running" for j in self.jobs.values()):
            raise StoreError("busy", "ほかの処理が動いています。終わってから復元してください。", None, 409)
        path = backup.find(self.ws.sub("backups"), name)
        info = backup.check(path, self.ws.kind)
        with self.store._lock:
            self.backup("restore")
            old = self.store
            old.close()
            try:
                aside = backup.swap_in(self.ws.db, path, self.ws.kind)
            finally:
                self.store = Store(self.ws.db, self.ws.kind)
        self._previews.clear()
        self._warnings.clear()
        self.checked.clear()
        self.log.write("restored", items=info["counts"]["items"], events=info["counts"]["events"])
        self.start_job("inputs", None, self._read_inputs)
        return {**info, "set_aside": aside.name}

    def close(self) -> None:
        self._closing.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and any(j.state == "running" for j in self.jobs.values()):
            time.sleep(0.05)
        self.workers.close()
        self.store.close()


_ROLE = {"marked": "校閲入りPDF", "clean": "清刷りPDF", "english": "英語原著", "draft": "対訳原稿"}


def _ranges(numbers: list[int]) -> str:
    out, start, prev = [], None, None
    for n in sorted(numbers) + [None]:
        if start is None:
            start = prev = n
        elif n is not None and n == prev + 1:
            prev = n
        else:
            out.append(str(start) if start == prev else f"{start}〜{prev}")
            start = prev = n
    return "、".join(out)


__all__ = ["Service", "Job"]
