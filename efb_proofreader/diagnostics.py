"""Facts for finding a problem. No wording from the proofs, no user name, no token."""

from __future__ import annotations

import platform
import shutil
import sys
from importlib import metadata
from pathlib import Path

from . import __version__, backup
from .store import StoreError


def report(service) -> dict:
    s = service
    rows = []

    def row(name: str, ok: bool | None, value: str) -> None:
        rows.append({"name": name, "ok": ok, "value": value})

    row("アプリ", True, __version__)
    row("Windows", None, platform.platform())
    row("Python", sys.version_info[:2] == (3, 13), sys.version.split()[0])
    for p in ("PyMuPDF", "opencv-python-headless", "starlette", "uvicorn", "python-docx", "openpyxl"):
        try:
            row(p, True, metadata.version(p))
        except metadata.PackageNotFoundError:
            row(p, False, "見つかりません")
    free = shutil.disk_usage(s.ws.dir).free
    row("ディスクの空き", free > 2_000_000_000, f"{free / 1e9:.1f} GB")
    row("作業領域", True, f"{s.ws.label}（{_masked(s.ws.dir)}）")
    try:
        check = [r[0] for r in s.store.query("PRAGMA quick_check(3)")]
        row("記録ファイルの検査", check == ["ok"], "正常" if check == ["ok"] else "異常があります")
        row("保存の方式", True, f"{s.store.query('PRAGMA journal_mode')[0][0]} / synchronous={s.store.query('PRAGMA synchronous')[0][0]}")
        row("操作の記録", True, f"{s.store.one('SELECT count(*) FROM events')[0]}件")
    except StoreError as e:
        row("記録ファイルの検査", False, e.message)
    last = backup.listing(s.ws.sub("backups"))
    row("最後のバックアップ", bool(last), last[0]["at"] if last else "まだありません")
    crashes = s.workers.fast.crashes + s.workers.batch.crashes
    row("処理用プロセスの異常終了", crashes == 0, f"{crashes}回")
    for c in s.store.chapters():
        for w in s.state_warnings(c["ch"]):
            row(c["title"], False, w["message"])
    onedrive = any(part.lower().startswith(("onedrive", "dropbox")) for part in s.ws.dir.parts)
    row("記録の置き場所", not onedrive, "同期フォルダの中にあります。移してください。" if onedrive else "同期の対象外です")
    return {"rows": rows, "log": _masked(s.log.path)}


def _masked(p: Path) -> str:
    home = str(Path.home())
    text = str(p)
    return "%USERPROFILE%" + text[len(home):] if text.lower().startswith(home.lower()) else text
