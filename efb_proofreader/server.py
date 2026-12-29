"""HTTP layer: reads requests, calls the service, writes answers. No decisions are made here."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import backup, diagnostics, security
from .outputs import Outputs
from .security import MAX_BODY, Guard
from .service import Service, error_place
from .store import StoreError

STATIC = Path(__file__).resolve().parent / "static"
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".ico": "image/x-icon", ".png": "image/png"}


def _page_files() -> dict[str, tuple[bytes, str]]:
    from .math_omml import PREVIEW_CSS
    return {"math.css": (PREVIEW_CSS.encode("utf-8"), TYPES[".css"]), **{p.relative_to(STATIC).as_posix(): (p.read_bytes(), TYPES[p.suffix]) for p in STATIC.rglob("*") if p.is_file() and p.suffix in TYPES}}


class Body(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)


class Decision(Body):
    action: Literal["accept", "reject", "hold", "reset", "edit", "route"]
    revision: int
    final: dict[str, Any] | None = None
    route: Literal["both", "pdf", "word"] | None = None
    seen: dict[str, Any] | None = None
    by: Literal["user", "claude"] = "user"
    note: str = Field(default="", max_length=400)


class Range(Body):
    from_: int = Field(alias="from", ge=0)
    to: int = Field(ge=1)


class Place(Body):
    doc: str
    sheet: int = Field(ge=1)
    side: Literal["left", "right", "single"]
    range: Range | None = None
    rect: list[float] | None = Field(default=None, min_length=4, max_length=4)


class NewItem(Place):
    ch: str
    kind: Literal["replace", "delete", "insert", "equation", "query", "index"]
    edge: Literal["before", "after"] | None = None
    quote: str | None = None
    target: str | None = None
    tex: str | None = None
    reason: str | None = None
    term: dict[str, Any] | None = None
    english: str | None = None
    english_sheet: int | None = None
    priority: Literal["A", "B", "C"] | None = None
    accept: bool = False
    request: str | None = Field(default=None, min_length=8, max_length=64)


class Anchor(Body):
    revision: int
    by: Literal["user", "claude"] = "user"
    confirm: bool = False
    doc: str | None = None
    sheet: int | None = None
    side: Literal["left", "right", "single"] | None = None
    range: Range | None = None
    rect: list[float] | None = Field(default=None, min_length=4, max_length=4)


class NoteChange(Body):
    revision: int
    status: str | None = None
    transcription: str | None = Field(default=None, max_length=8000)
    reply: str | None = Field(default=None, max_length=8000)


class NoteStatus(Body):
    request: str = Field(min_length=8, max_length=64)
    status: str
    notes: list[Annotated[list[int], Field(min_length=2, max_length=2)]] = Field(min_length=1, max_length=5000)  # uid, revision


class NewNote(Body):
    ch: str
    sheet: int = Field(ge=1)
    side: Literal["left", "right", "single"] | None = None
    rect: list[float] = Field(min_length=4, max_length=4)
    request: str | None = Field(default=None, min_length=8, max_length=64)


class SheetMap(Body):
    ch: str
    marked_sheet: int = Field(ge=1)
    clean_sheet: int | None = Field(default=None, ge=1)


class LeafChange(Body):
    doc: str
    sheet: int = Field(ge=1)
    side: Literal["left", "right", "single"]
    printed: str | None = Field(default=None, max_length=20)
    in_scope: bool | None = None


def fail(e: StoreError) -> JSONResponse:
    return JSONResponse({"error": {"code": e.code, "message": e.message, "detail": e.detail if isinstance(e.detail, (dict, list)) else {}}}, status_code=e.http)


async def body(request: Request, model: type[Body] | None = None) -> Any:
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise StoreError("too_large", "送られた内容が大きすぎます。", None, 413)
    try:
        data = json.loads(raw or b"{}")
    except ValueError as e:
        raise StoreError("bad_json", "送られた内容を読めません。") from e
    if not isinstance(data, dict):
        raise StoreError("bad_json", "送られた内容の形が正しくありません。")
    if model is None:
        return data
    try:
        return model.model_validate(data).model_dump(by_alias=True)
    except ValidationError as e:
        raise StoreError("bad_request", "送られた内容の形が正しくありません。", {"fields": [".".join(map(str, x["loc"])) for x in e.errors(include_input=False, include_url=False)]}) from e


def create_app(service: Service, on_shutdown=None) -> Starlette:
    s = service
    secret = s.ws.secret()
    out = Outputs(s)

    def api(fn):
        """Run the blocking work off the event loop and turn every error into the agreed shape."""
        async def endpoint(request: Request) -> Response:
            try:
                out = await fn(request)
                return out if isinstance(out, Response) else JSONResponse(out)
            except StoreError as e:
                if e.code == "revision_conflict":
                    e.detail["current"] = await run_in_threadpool(s.store.item if e.detail["entity"] == "item" else s.store.note, e.detail["uid"])
                return fail(e)
            except HTTPException:
                raise
            except Exception as e:  # noqa: BLE001
                s.log.write("request_failed", path=request.scope["route"].path if request.scope.get("route") else "", where=error_place(e))
                return JSONResponse({"error": {"code": "internal", "message": "処理中に問題が起きました。変更は保存されていない可能性があります。", "detail": {}}}, status_code=500)
        return endpoint

    call = run_in_threadpool

    # Kept from the start of the program, so that page and server always belong to the same version. EFB_DEV=1 reads them anew.
    kept = None if os.environ.get("EFB_DEV") == "1" else _page_files()

    async def page_file(request: Request) -> Response:
        found = (_page_files() if kept is None else kept).get(request.path_params.get("path", "index.html"))
        if not found:
            raise HTTPException(404)
        return Response(found[0], headers={"Content-Type": found[1]})

    async def launch(request: Request) -> Response:
        if not security.launch_ok(secret, request.query_params.get("code", "")):
            return HTMLResponse(security.NO_SESSION, status_code=401)
        r = RedirectResponse("/", status_code=303)
        r.set_cookie(f"efb_{s.ws.kind}", security.session_value(secret, s.ws.kind), max_age=400 * 86400, httponly=True, samesite="strict", path="/")
        return r

    async def healthz(request: Request) -> Response:
        return JSONResponse({"app": "efb-proofreader", "workspace": s.ws.kind, "pid": os.getpid()})

    async def state(r):
        return await call(s.state)

    async def chapter(r):
        return await call(s.chapter, r.path_params["ch"])

    async def items(r):
        return {"items": await call(s.store.items, r.path_params["ch"])}

    async def notes(r):
        return {"notes": await call(s.store.notes, r.path_params["ch"])}

    async def segments(r):
        return await call(s.segments, r.path_params["ch"])

    async def original(r):
        return await call(s.original, r.path_params["ch"])

    async def conflicts(r):
        return {"conflicts": await call(s.store.open_conflicts, r.path_params["ch"])}

    async def image(r):
        try:
            scale = float(r.query_params.get("s", "2"))
        except ValueError:
            raise StoreError("bad_scale", "倍率が正しくありません。") from None
        if not 0.05 <= scale <= 12:
            raise StoreError("bad_scale", "倍率が正しくありません。")
        p = await call(s.image, r.path_params["sha"], r.path_params["n"], scale)
        return FileResponse(p, media_type="image/png" if p.suffix == ".png" else "image/jpeg", headers={"Cache-Control": "private, max-age=86400, immutable"})

    async def text(r):
        t = await call(s.text, r.path_params["sha"], r.path_params["n"])
        return t if isinstance(t, dict) else FileResponse(t, media_type="application/json")

    async def decide(r):
        b = await body(r, Decision)
        return {"item": await call(lambda: s.store.decide(r.path_params["uid"], b["action"], b["revision"], b["final"], b["route"], b["seen"], _by(b), _session(r), b["note"]))}

    async def new_item(r):
        b = await body(r, NewItem)
        return {"item": await call(s.new_item, {**b, "session": _session(r)})}

    async def anchor(r):
        b = await body(r, Anchor)
        if not b["confirm"] and (b["sheet"] is None or b["side"] is None):
            raise StoreError("bad_place", "場所が指定されていません。")
        return {"item": await call(s.move_anchor, r.path_params["uid"], {**b, "session": _session(r)}, _by(b))}

    async def withdraw(r):
        b = await body(r)
        await call(s.store.withdraw, r.path_params["uid"], str(b.get("reason", "")), _by(b))
        return {"ok": True}

    async def history(r):
        return {"events": await call(s.store.history, "item", r.path_params["uid"])}

    async def new_note(r):
        b = await body(r, NewNote)

        def work():
            sha = s.store.sources(b["ch"]).get("marked")
            if not sha:
                raise StoreError("no_document", "この章には校閲入りPDFがありません。", None, 409)
            row = s._with_leaf(sha, [{"sheet": b["sheet"], "rect": b["rect"]}])[0]
            return s.store.add_note(b["ch"], sha, b["sheet"], b["side"] or row["side"], row["printed"], b["rect"], request=b["request"])
        return {"note": await call(work)}

    async def set_note(r):
        b = await body(r, NoteChange)
        return {"note": await call(lambda: s.store.set_note(r.path_params["uid"], b["revision"], b["status"], b["transcription"], b["reply"], session=_session(r)))}

    async def sift(r):
        b = await body(r)
        return {"job": (await call(s.sift, r.path_params["ch"], str(b.get("status", "open")))).as_dict()}

    async def set_notes(r):
        b = await body(r, NoteStatus)
        return await call(lambda: s.set_notes(r.path_params["ch"], b["status"], b["notes"], b["request"], session=_session(r)))

    async def bulk(r):
        return await call(s.bulk, r.path_params["ch"])

    async def bulk_accept(r):
        b = await body(r)
        rows = b.get("items")
        if not isinstance(rows, list) or not all(isinstance(x, dict) for x in rows):
            raise StoreError("bad_request", "指定が正しくありません。")
        return await call(lambda: s.bulk_accept(r.path_params["ch"], rows, session=_session(r)))

    async def undo(r):
        b = await body(r)
        eid = b.get("event_id")
        if eid is not None and not isinstance(eid, int):
            raise StoreError("bad_request", "送られた内容の形が正しくありません。")
        req = b.get("request")
        if req is not None and not (isinstance(req, str) and 8 <= len(req) <= 64):
            raise StoreError("bad_request", "送られた内容の形が正しくありません。")
        return await call(lambda: s.store.undo(eid, session=_session(r), request=req))

    async def position(r):
        b = await body(r)
        keep = {k: b[k] for k in ("ch", "mode", "item", "note", "filters", "view") if k in b}
        if len(json.dumps(keep)) > 20_000:
            raise StoreError("too_large", "画面の状態が大きすぎます。")
        await call(s.store.set_ui_state, keep)
        return {"ok": True}

    async def settings(r):
        b = await body(r)
        allowed = {"author", "index_target", "paper", "style", "extra_folders"}
        if set(b) - allowed:
            raise StoreError("bad_setting", "その設定はありません。")
        for k, v in b.items():
            await call(s.store.set_setting, k, v)
        return {"settings": await call(s.store.settings)}

    async def math(r):
        b = await body(r)
        tex = b.get("tex")
        if not isinstance(tex, str) or len(tex) > 8000:
            raise StoreError("bad_tex", "数式を読めません。")
        try:
            return {"mathml": await call(s.workers.fast.run, "mathml", tex)}
        except ValueError as e:
            raise StoreError("bad_tex", str(e)) from e

    async def import_preview(r):
        data = await r.body()
        return await call(s.import_preview, Path(r.query_params.get("name", "candidates.jsonl")).name[:200], data)

    async def import_commit(r):
        b = await body(r)
        return await call(s.import_commit, str(b.get("token", "")), bool(b.get("allow_partial")), _by(b))

    async def resolve_conflict(r):
        b = await body(r)
        return await call(s.resolve_conflict, r.path_params["cid"], bool(b.get("use_incoming")), _by(b), str(b.get("asked", "")))

    async def job(r):
        return {"job": s.job(r.path_params["jid"])}

    async def analyse(r):
        b = await body(r)
        return {"job": (await call(s.analyse, r.path_params["ch"], bool(b.get("force")))).as_dict()}

    async def switch_source(r):
        b = await body(r)
        return {"job": (await call(s.switch_source, r.path_params["ch"], str(b.get("role", "")) if b.get("role") in ("marked", "clean") else "clean")).as_dict()}

    async def sheet_map(r):
        b = await body(r, SheetMap)
        return {"job": (await call(s.pair_sheets, b["ch"], b["marked_sheet"], b["clean_sheet"])).as_dict()}

    async def leaf(r):
        b = await body(r, LeafChange)
        await call(s.store.set_leaf, b["doc"], b["sheet"], b["side"], b["printed"], b["in_scope"])
        return {"ok": True}

    async def output(r):
        return await call(out.survey, r.path_params["ch"])

    async def export(r):
        b = await body(r)
        kinds = b.get("kinds")
        if not isinstance(kinds, list) or not isinstance(b.get("ch"), str):
            raise StoreError("bad_request", "出力の指定が正しくありません。")
        return {"job": (await call(out.start, b["ch"], [str(k) for k in kinds], str(b.get("purpose", "trial")))).as_dict()}

    async def exports(r):
        return {"exports": await call(out.listing, r.query_params.get("ch"))}

    async def export_file(r):
        p, _ = await call(out.file, r.path_params["xid"])
        return FileResponse(p, filename=p.name, content_disposition_type="attachment")

    async def export_thumb(r):
        return FileResponse(await call(out.thumb, r.path_params["xid"], r.path_params["n"]), media_type="image/png")

    async def reveal(r):
        await call(out.reveal, r.path_params["xid"])
        return {"ok": True}

    async def backups(r):
        return {"backups": await call(backup.listing, s.ws.sub("backups")), "folder": str(s.ws.sub("backups"))}

    async def make_backup(r):
        p = await call(s.backup, "manual")
        return {"name": p.name, "folder": str(p.parent)}

    async def restore_check(r):
        b = await body(r)
        return await call(lambda: backup.check(backup.find(s.ws.sub("backups"), str(b.get("name", ""))), s.ws.kind))

    async def restore(r):
        b = await body(r)
        return await call(s.restore, str(b.get("name", "")))

    async def diagnose(r):
        return await call(diagnostics.report, s)

    async def shutdown(r):
        if on_shutdown:
            on_shutdown()
        return {"ok": True}

    routes = [
        Route("/", page_file), Route("/launch", launch), Route("/healthz", healthz),
        Route("/api/state", api(state)), Route("/api/chapters/{ch}", api(chapter)), Route("/api/chapters/{ch}/items", api(items)), Route("/api/chapters/{ch}/notes", api(notes)),
        Route("/api/chapters/{ch}/segments", api(segments)), Route("/api/chapters/{ch}/original", api(original)), Route("/api/chapters/{ch}/conflicts", api(conflicts)),
        Route("/api/chapters/{ch}/analyse", api(analyse), methods=["POST"]), Route("/api/chapters/{ch}/sources", api(switch_source), methods=["POST"]),
        Route("/api/doc/{sha}/sheet/{n:int}/image", api(image)), Route("/api/doc/{sha}/sheet/{n:int}/text", api(text)),
        Route("/api/items", api(new_item), methods=["POST"]), Route("/api/items/{uid:int}/decision", api(decide), methods=["POST"]),
        Route("/api/items/{uid:int}/anchor", api(anchor), methods=["POST"]), Route("/api/items/{uid:int}/history", api(history)),
        Route("/api/items/{uid:int}/withdraw", api(withdraw), methods=["POST"]),
        Route("/api/notes", api(new_note), methods=["POST"]), Route("/api/notes/{uid:int}", api(set_note), methods=["POST"]),
        Route("/api/undo", api(undo), methods=["POST"]), Route("/api/position", api(position), methods=["POST"]), Route("/api/settings", api(settings), methods=["POST"]),
        Route("/api/math", api(math), methods=["POST"]),
        Route("/api/import/preview", api(import_preview), methods=["POST"]), Route("/api/import/commit", api(import_commit), methods=["POST"]),
        Route("/api/conflicts/{cid:int}", api(resolve_conflict), methods=["POST"]), Route("/api/jobs/{jid}", api(job)),
        Route("/api/chapters/{ch}/sift", api(sift), methods=["POST"]), Route("/api/chapters/{ch}/notes/status", api(set_notes), methods=["POST"]),
        Route("/api/chapters/{ch}/bulk", api(bulk), methods=["GET"]), Route("/api/chapters/{ch}/bulk", api(bulk_accept), methods=["POST"]),
        Route("/api/chapters/{ch}/output", api(output)), Route("/api/exports", api(exports), methods=["GET"]), Route("/api/exports", api(export), methods=["POST"]),
        Route("/api/exports/{xid:int}/file", api(export_file)), Route("/api/exports/{xid:int}/thumb/{n:int}", api(export_thumb)),
        Route("/api/exports/{xid:int}/reveal", api(reveal), methods=["POST"]),
        Route("/api/backups", api(backups)), Route("/api/backup", api(make_backup), methods=["POST"]), Route("/api/restore/check", api(restore_check), methods=["POST"]),
        Route("/api/restore", api(restore), methods=["POST"]), Route("/api/diagnostics", api(diagnose)),
        Route("/api/sheet-map", api(sheet_map), methods=["POST"]), Route("/api/leaf", api(leaf), methods=["POST"]), Route("/api/shutdown", api(shutdown), methods=["POST"]),
        Route("/static/{path:path}", page_file),
    ]

    async def not_found(request: Request, exc: HTTPException) -> Response:
        return JSONResponse({"error": {"code": f"http_{exc.status_code}", "message": "見つかりません。" if exc.status_code == 404 else "この操作は受け付けられません。", "detail": {}}},
                            status_code=exc.status_code)

    app = Starlette(routes=routes, exception_handlers={HTTPException: not_found})
    app.add_middleware(Guard, secret=secret, kind=s.ws.kind, port=s.ws.port)
    return app


def _by(b: dict) -> str:
    """Who acts: the user, unless the caller states that it works for them."""
    return "claude" if b.get("by") == "claude" else "user"


def _session(request: Request) -> str | None:
    v = request.headers.get("x-efb-window")
    return v[:40] if v else None
