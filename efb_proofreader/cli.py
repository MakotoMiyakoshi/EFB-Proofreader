"""Start, stop and configure the application: `python -m efb_proofreader <command>`."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from . import __version__, config, security


class Lock:
    """One server per workspace. The lock belongs to the process, so a crash releases it."""

    def __init__(self, path: Path):
        self.path = path
        self.fd: int | None = None

    def acquire(self) -> bool:
        import msvcrt
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def say(text: str, error: bool = False) -> None:
    """To the console, or in a small window when started from the icon (pythonw has no console)."""
    out = sys.stderr if error else sys.stdout
    if out is not None:
        print(text, file=out, flush=True)
    elif error:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "EFB Proofreader", 0x10 | 0x10000)


def health(port: int, timeout: float = 1.0) -> dict | None:
    """Ask the local port who is there; proxies are bypassed."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=timeout) as r:
            d = json.loads(r.read(2000))
            return d if d.get("app") == "efb-proofreader" else None
    except (OSError, ValueError):
        return None


def port_free(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def running_port(ws: config.Workspace) -> int | None:
    try:
        info = json.loads((ws.dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    h = health(int(info.get("port", 0)))
    return int(info["port"]) if h and h["workspace"] == ws.kind else None


def open_browser(ws: config.Workspace, port: int) -> str:
    url = f"http://127.0.0.1:{port}/launch?code={security.launch_code(ws.secret())}"
    webbrowser.open(url)
    return url


def serve(args) -> int:
    ws = config.load(args.data, args.workspace)
    ws.prepare()
    lock = Lock(ws.dir / "app.lock")
    if not lock.acquire():
        for _ in range(60):  # the other one may still be starting, or just be ending
            if lock.acquire():
                break
            port = running_port(ws)
            if port:
                say("すでに起動しています。その画面を開きます。")
                if not args.no_browser:
                    open_browser(ws, port)
                return 0
            time.sleep(0.5)
        else:
            say("ほかのEFB Proofreaderが使用中ですが、応答がありません。停止してから、もう一度起動してください。", error=True)
            return 3
    try:
        ws.port = next((p for p in [args.port or ws.port, *range(ws.port + 10, ws.port + 40)] if port_free(p)), 0)
        if not ws.port:
            say("使えるポートがありません。", error=True)
            return 4
        return _run(ws, args)
    finally:
        lock.release()


def _run(ws: config.Workspace, args) -> int:
    import uvicorn

    from .server import create_app
    from .service import Service
    from .store import StoreError

    try:
        service = Service(ws)
    except StoreError as e:
        say(e.message, error=True)
        return 5
    server: uvicorn.Server

    def stop() -> None:
        server.should_exit = True

    app = create_app(service, on_shutdown=stop)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=ws.port, log_config=None, access_log=False, server_header=False, date_header=False, lifespan="off", timeout_graceful_shutdown=5))
    run_file = ws.dir / "run.json"
    config.write_atomic(run_file, json.dumps({"pid": os.getpid(), "port": ws.port, "started": time.time(), "version": __version__}).encode())

    def ready() -> None:
        for _ in range(200):
            if server.started:
                say(f"EFB Proofreader（{ws.label}）を起動しました。 http://127.0.0.1:{ws.port}/")
                if not args.no_browser:
                    open_browser(ws, ws.port)
                return
            time.sleep(0.05)

    threading.Thread(target=ready, daemon=True).start()
    service.log.write("start", version=__version__, port=ws.port)
    try:
        service.start()
        server.run()
    finally:
        service.log.write("stop")
        service.close()
        run_file.unlink(missing_ok=True)
    return 0


def open_running(args) -> int:
    ws = config.load(args.data, args.workspace)
    port = running_port(ws)
    if not port:
        say("起動していません。", error=True)
        return 1
    url = f"http://127.0.0.1:{port}/launch?code={security.launch_code(ws.secret())}"
    if args.print_url:
        print(url)
    else:
        webbrowser.open(url)
    return 0


def stop(args) -> int:
    ws = config.load(args.data, args.workspace)
    port = running_port(ws)
    if not port:
        say("起動していません。")
        return 0
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", data=b"{}", method="POST",
                                 headers={"X-EFB": "1", "Content-Type": "application/json", "Cookie": f"efb_{ws.kind}={security.session_value(ws.secret(), ws.kind)}"})
    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10).read()
    lock = Lock(ws.dir / "app.lock")
    for _ in range(150):  # the lock is released last, after everything has been closed
        if lock.acquire():
            lock.release()
            say("終了しました。")
            return 0
        time.sleep(0.1)
    say("終了を確かめられませんでした。", error=True)
    return 1


def carry_items(args) -> int:
    """Take the user's own items from another workspace into this one, which must not be running."""
    from .carry import carry
    from .store import Store, StoreError
    ws, src = config.load(args.data, args.workspace), config.load(args.data, args.source)
    if ws.kind == src.kind or not ws.db.exists() or not src.db.exists():
        say("移す元か先の作業領域がありません。先に一度、移す先を起動してください。", error=True)
        return 2
    lock = Lock(ws.dir / "app.lock")
    if not lock.acquire():
        say("移す先が起動しています。終了してから、もう一度実行してください。", error=True)
        return 3
    try:
        store = Store(ws.db, ws.kind)
        try:
            r = carry(src.db, src.kind, store)
        finally:
            store.close()
    except StoreError as e:
        say(e.message, error=True)
        return 5
    finally:
        lock.release()
    say(f"移した項目 {len(r['carried'])}件、すでにある項目 {len(r['present'])}件、内容が一致しない項目 {len(r['different'])}件、移していない朱書きの記入 {r['notes_not_carried']}件")
    return 1 if r["different"] else 0


def original_text(args) -> int:
    """Give the workspace its own copy of the checked English text (a Word file), after a trial reading."""
    from .original import OriginalError, read
    ws = config.load(args.data, args.workspace)
    try:
        chapters = read(args.file)
    except OriginalError as e:
        say(str(e), error=True)
        return 2
    config.write_atomic(ws.original, Path(args.file).read_bytes())
    say(f"英文の定本を{ws.label}の作業領域に入れました（{len(chapters)}章・付録）。次に起動したときから表示されます。")
    return 0


def configure(args) -> int:
    """Take over the list of input files written by the inventory stage."""
    d = json.loads(Path(args.inputs).read_text(encoding="utf-8-sig"))
    root = Path(args.data) if args.data else config.default_data_root()
    chapters = [config.ChapterFiles(**{k: c.get(k) for k in ("ch", "title", "marked", "clean", "draft")}) for c in d["chapters"]]
    p = config.save(root, chapters, d.get("english"), args.project)
    say(f"入力の設定を書き込みました（{len(chapters)}章）: {p}")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="efb_proofreader")
    p.add_argument("--data", help="data folder (default: beside the project folder)")
    p.add_argument("--workspace", choices=list(config.KINDS), default="test")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int)
    s.add_argument("--no-browser", action="store_true")
    s.set_defaults(fn=serve)
    s = sub.add_parser("open")
    s.add_argument("--print-url", action="store_true")
    s.set_defaults(fn=open_running)
    sub.add_parser("stop").set_defaults(fn=stop)
    s = sub.add_parser("carry")
    s.add_argument("--from", dest="source", choices=list(config.KINDS), default="test")
    s.set_defaults(fn=carry_items)
    s = sub.add_parser("original")
    s.add_argument("file")
    s.set_defaults(fn=original_text)
    s = sub.add_parser("configure")
    s.add_argument("--inputs", required=True, help="app_inputs.json of the inventory stage")
    s.add_argument("--project", default="BOOK", help="identifier used in candidate files")
    s.set_defaults(fn=configure)
    args = p.parse_args(argv)
    return args.fn(args)
