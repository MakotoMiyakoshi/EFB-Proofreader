"""Backups of the record of decisions: one zip with a consistent database copy, hashes and instructions.

A restore is prepared and checked completely before the current record is touched, and the current record is
saved first. If anything fails, the current record stays in use.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from . import __version__
from .store import APPLICATION_ID, SCHEMA_VERSION, Store, StoreError, now

NAME = re.compile(r"^efb_(test|production|demo)_\d{8}-\d{6}(-\d+)?_(auto|manual|import|bulk|sift|export|restore|upgrade)\.zip$")
KEEP_AUTOMATIC = 40
MAX_DB = 2_000_000_000
GUIDE = """EFB Proofreader のバックアップ

中身
  efb.sqlite3    採否、修正文、履歴、索引、位置、紙面の対応の記録
  manifest.json  作成日時、版、入力PDFの名前とSHA-256、ファイルの検査値

復元のしかた
  1. EFB Proofreaderを起動し、ホームの「復元」を押します。
  2. このzipファイルを選びます。先に内容の検査が行われ、異常があれば今の記録はそのまま残ります。
  3. 入力PDFは、このファイルには入っていません。manifest.jsonに書かれた名前とSHA-256のPDFを、設定された場所に置いてください。

別のパソコンで復元するときは、アプリを一度起動してから、バックアップのフォルダにこのzipファイルを置いてください。
"""


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def create(store: Store, folder: Path, reason: str = "manual", settings: dict | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="backup-", dir=folder))
    try:
        db = tmp / "efb.sqlite3"
        store.snapshot_to(db)
        docs = [dict(r) for r in store.query("SELECT sha256, name, bytes, sheets FROM documents ORDER BY id")]
        counts = {t: store.one(f"SELECT count(*) FROM {t}")[0] for t in ("items", "decisions", "anchors", "notes", "events", "leaves", "sheet_maps", "exports")}
        manifest = {"format": 1, "app": __version__, "schema": SCHEMA_VERSION, "kind": store.kind, "created_at": now(), "reason": reason, "database": {"sha256": _sha(db), "bytes": db.stat().st_size},
                    "last_event": store.one("SELECT coalesce(max(id), 0) FROM events")[0], "counts": counts, "documents": docs, "settings": settings or {}}
        part = tmp / "backup.zip"
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            z.write(db, "efb.sqlite3")
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            z.writestr("README.txt", "\ufeff" + GUIDE.replace("\n", "\r\n"))
        with part.open("rb+") as f:
            os.fsync(f.fileno())
        check(part, store.kind)
        stem = f"efb_{store.kind}_{datetime.now():%Y%m%d-%H%M%S}"
        for n in range(1, 1000):
            target = folder / f"{stem}{f'-{n}' if n > 1 else ''}_{reason}.zip"
            if not target.exists():
                os.rename(part, target)
                return target
        raise StoreError("backup_failed", "バックアップの名前を決められませんでした。")
    except OSError as e:
        raise StoreError("backup_failed", "バックアップを作れませんでした。空き容量とフォルダの権限を確認してください。", {"error": type(e).__name__}, 507) from e
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _read(path: Path) -> dict:
    try:
        with zipfile.ZipFile(path) as z:
            names = {i.filename: i for i in z.infolist()}
            if not {"efb.sqlite3", "manifest.json"} <= set(names) or len(names) > 10:
                raise StoreError("bad_backup", "EFB Proofreaderのバックアップではありません。")
            if names["efb.sqlite3"].file_size > MAX_DB or names["manifest.json"].file_size > 20_000_000:
                raise StoreError("bad_backup", "バックアップの大きさが正しくありません。")
            return json.loads(z.read("manifest.json"))
    except (zipfile.BadZipFile, OSError, ValueError, EOFError) as e:
        raise StoreError("bad_backup", "バックアップを読めません。ファイルが壊れている可能性があります。") from e


def check(path: Path, kind: str, keep: Path | None = None) -> dict:
    """Full test of a backup file. With `keep`, the verified database is left there, ready for use."""
    m = _read(path)
    if m.get("format") != 1 or not isinstance(m.get("database"), dict):
        raise StoreError("bad_backup", "バックアップの形式が正しくありません。")
    if m.get("kind") != kind:
        raise StoreError("wrong_workspace", "試験用と本番用のバックアップは入れ替えて使えません。", None, 409)
    if int(m.get("schema", 0)) > SCHEMA_VERSION:
        raise StoreError("newer_schema", "新しい版のアプリで作られたバックアップです。アプリを更新してから復元してください。", None, 409)
    tmp = Path(tempfile.mkdtemp(prefix="check-", dir=keep.parent if keep else None))
    try:
        db = tmp / "efb.sqlite3"
        try:
            with zipfile.ZipFile(path) as z, z.open("efb.sqlite3") as src, db.open("wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
        except (zipfile.BadZipFile, OSError, EOFError) as e:
            raise StoreError("bad_backup", "バックアップの中の記録を取り出せません。ファイルが壊れている可能性があります。") from e
        if _sha(db) != m["database"].get("sha256"):
            raise StoreError("bad_backup", "バックアップの検査値が一致しません。ファイルが壊れているか、書き換えられています。")
        try:
            c = sqlite3.connect(db)
            try:
                ok = c.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID and [r[0] for r in c.execute("PRAGMA integrity_check(5)")] == ["ok"] and not c.execute(
                    "PRAGMA foreign_key_check").fetchall() and c.execute("SELECT value FROM meta WHERE key='kind'").fetchone()[0] == kind
                counts = {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("items", "decisions", "notes", "events")}
                decided = c.execute("SELECT count(*) FROM decisions WHERE status<>'pending'").fetchone()[0]
            finally:
                c.close()
        except (sqlite3.Error, TypeError) as e:
            raise StoreError("bad_backup", "バックアップの中の記録が壊れています。") from e
        if not ok:
            raise StoreError("bad_backup", "バックアップの中の記録の検査で異常が見つかりました。")
        if keep:
            with db.open("rb+") as f:
                os.fsync(f.fileno())
            os.replace(db, keep)
        return {"name": path.name, "created_at": m["created_at"], "app": m.get("app"), "reason": m.get("reason"), "counts": counts, "decided": decided, "documents": m.get("documents", [])}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def swap_in(db: Path, backup_file: Path, kind: str) -> Path:
    """Put the database of a backup in place of the closed current one. Returns the path of the set-aside old file."""
    fresh = db.with_name(f"{db.name}.restore")
    fresh.unlink(missing_ok=True)
    check(backup_file, kind, keep=fresh)
    aside = db.with_name(f"{db.stem}.before-restore-{datetime.now():%Y%m%d-%H%M%S-%f}.sqlite3")
    journal, journal_aside = db.with_name(db.name + "-journal"), aside.with_name(aside.name + "-journal")
    if db.exists():
        os.rename(db, aside)
    if journal.exists():  # an unfinished transaction of the old file must never be applied to the new one
        os.rename(journal, journal_aside)
    try:
        os.rename(fresh, db)
        Store(db, kind).close()
    except BaseException:
        db.unlink(missing_ok=True)
        journal.unlink(missing_ok=True)
        if aside.exists():
            os.rename(aside, db)
        if journal_aside.exists():
            os.rename(journal_aside, journal)
        raise
    return aside


def listing(folder: Path) -> list[dict]:
    out = []
    for p in sorted(folder.glob("efb_*.zip"), key=lambda p: p.stat().st_mtime, reverse=True):
        m = NAME.match(p.name)
        if m:
            st = p.stat()
            out.append({"name": p.name, "reason": m.group(3), "bytes": st.st_size, "at": datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds")})
    return out


def find(folder: Path, name: str) -> Path:
    if not re.fullmatch(r"[\w.\- ()]{1,120}\.zip", name) or Path(name).name != name or not (folder / name).is_file():
        raise StoreError("no_backup", "そのバックアップは見つかりません。", None, 404)
    return folder / name


def prune(folder: Path) -> None:
    """Only automatic backups are thinned out: the newest ones and the last one of every day stay."""
    days, n = set(), 0
    for b in listing(folder):
        if b["reason"] != "auto":
            continue
        n += 1
        day = b["at"][:10]
        if n > KEEP_AUTOMATIC and day in days:
            (folder / b["name"]).unlink(missing_ok=True)
        days.add(day)
