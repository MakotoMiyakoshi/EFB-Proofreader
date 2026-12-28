"""The record of decisions. This is the only module that writes the database.

Rules enforced here, not left to callers:
  * every change and the event that describes it are committed in one transaction;
  * a caller learns "saved" only from a normal return, i.e. after COMMIT;
  * events are append-only and imported candidates immutable (SQL triggers, not convention);
  * a write names the revision it is based on; a mismatch keeps both versions and reports a conflict;
  * a decision counts for output only while the documents it was based on are still the current ones.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

SCHEMA_VERSION = 3
APPLICATION_ID = 0x45464250  # "EFBP"

KINDS = ("replace", "delete", "insert", "underline", "equation", "query", "index")  # underline: the wording stays, a line is added
STATUSES = ("pending", "accepted", "rejected", "held")
ROUTES = ("both", "pdf", "word")
POSITIONS = ("missing", "ambiguous", "proposed", "verified")
NOTE_STATUSES = ("open", "agreed", "needs_reply", "replied", "reference", "held", "rejected")  # rejected: no remark, out of the list
ACTIONS = {"accept": "accepted", "reject": "rejected", "hold": "held", "reset": "pending", "edit": None, "route": None}

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT, WITHOUT ROWID;

CREATE TABLE documents(
  id INTEGER PRIMARY KEY,
  sha256 TEXT NOT NULL UNIQUE CHECK(length(sha256) = 64),
  name TEXT NOT NULL,
  source_path TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  sheets INTEGER NOT NULL,
  facts TEXT NOT NULL,
  added_at TEXT NOT NULL) STRICT;

CREATE TABLE chapters(
  ch TEXT PRIMARY KEY, title TEXT NOT NULL, ord INTEGER NOT NULL, english_range TEXT, created_at TEXT NOT NULL) STRICT;

CREATE TABLE chapter_sources(
  ch TEXT NOT NULL REFERENCES chapters(ch),
  role TEXT NOT NULL CHECK(role IN ('marked', 'clean', 'english', 'draft')),
  sha256 TEXT NOT NULL REFERENCES documents(sha256),
  set_at TEXT NOT NULL,
  PRIMARY KEY(ch, role)) STRICT;

CREATE TABLE leaves(
  sha256 TEXT NOT NULL REFERENCES documents(sha256), sheet INTEGER NOT NULL CHECK(sheet >= 1),
  side TEXT NOT NULL CHECK(side IN ('left', 'right', 'single')),
  printed TEXT, printed_source TEXT, rect TEXT NOT NULL, blank INTEGER NOT NULL DEFAULT 0, in_scope INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(sha256, sheet, side)) STRICT;

CREATE TABLE sheet_maps(
  marked_sha TEXT NOT NULL REFERENCES documents(sha256), marked_sheet INTEGER NOT NULL,
  clean_sha TEXT NOT NULL REFERENCES documents(sha256), clean_sheet INTEGER,
  state TEXT NOT NULL CHECK(state IN ('auto', 'confirmed', 'manual', 'none')),
  metrics TEXT NOT NULL DEFAULT '{}', reason TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
  PRIMARY KEY(marked_sha, clean_sha, marked_sheet)) STRICT;

CREATE TABLE imports(
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, name TEXT NOT NULL, sha256 TEXT NOT NULL, counts TEXT NOT NULL) STRICT;

CREATE TABLE items(
  uid INTEGER PRIMARY KEY,
  project TEXT NOT NULL, ext_id TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
  ch TEXT NOT NULL REFERENCES chapters(ch),
  kind TEXT NOT NULL CHECK(kind IN ('replace', 'delete', 'insert', 'underline', 'equation', 'query', 'index')),
  origin TEXT NOT NULL CHECK(origin IN ('import', 'user', 'suggestion')),
  source TEXT NOT NULL, priority TEXT NOT NULL CHECK(priority IN ('A', 'B', 'C')),
  document_sha TEXT NOT NULL,
  payload TEXT NOT NULL CHECK(json_valid(payload)), payload_sha TEXT NOT NULL,
  import_id INTEGER REFERENCES imports(id), superseded INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE(project, ext_id, version)) STRICT;
CREATE INDEX items_ch ON items(ch, kind);

CREATE TABLE import_conflicts(
  id INTEGER PRIMARY KEY, import_id INTEGER NOT NULL REFERENCES imports(id), item_uid INTEGER NOT NULL REFERENCES items(uid),
  payload TEXT NOT NULL, payload_sha TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open', 'kept', 'replaced')), ts TEXT NOT NULL,
  UNIQUE(item_uid, payload_sha)) STRICT;

CREATE TABLE decisions(
  item_uid INTEGER PRIMARY KEY REFERENCES items(uid),
  status TEXT NOT NULL CHECK(status IN ('pending', 'accepted', 'rejected', 'held')),
  edited INTEGER NOT NULL DEFAULT 0,
  final TEXT NOT NULL CHECK(json_valid(final)),
  route TEXT NOT NULL DEFAULT 'both' CHECK(route IN ('both', 'pdf', 'word')),
  needs_recheck INTEGER NOT NULL DEFAULT 0,
  based_on TEXT NOT NULL DEFAULT '{}',
  revision INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT) STRICT;

CREATE TABLE anchors(
  item_uid INTEGER NOT NULL REFERENCES items(uid),
  doc TEXT NOT NULL CHECK(doc IN ('clean', 'marked')),
  document_sha TEXT NOT NULL, sheet INTEGER, side TEXT, printed TEXT,
  quads TEXT NOT NULL DEFAULT '[]', rect TEXT, caret TEXT, line_no INTEGER,
  method TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('missing', 'ambiguous', 'proposed', 'verified')),
  score REAL, residual REAL, evidence TEXT NOT NULL DEFAULT '{}',
  revision INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL,
  PRIMARY KEY(item_uid, doc)) STRICT;

CREATE TABLE notes(
  uid INTEGER PRIMARY KEY,
  ch TEXT NOT NULL REFERENCES chapters(ch),
  document_sha TEXT NOT NULL, sheet INTEGER NOT NULL, side TEXT, printed TEXT,
  origin TEXT NOT NULL CHECK(origin IN ('ink', 'annotation', 'user')),
  colour TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'remark',
  rect TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}', fingerprint TEXT NOT NULL,
  gone INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'agreed', 'needs_reply', 'replied', 'reference', 'held', 'rejected')),
  transcription TEXT NOT NULL DEFAULT '', reply TEXT NOT NULL DEFAULT '',
  revision INTEGER NOT NULL DEFAULT 0, updated_at TEXT,
  UNIQUE(document_sha, fingerprint)) STRICT;
CREATE INDEX notes_ch ON notes(ch, sheet);

CREATE TABLE exports(
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, ch TEXT NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL,
  input_sha TEXT, output_sha TEXT, items TEXT NOT NULL, checks TEXT NOT NULL, state TEXT NOT NULL) STRICT;

CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE ui_state(key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT, WITHOUT ROWID;

CREATE TABLE events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, actor TEXT NOT NULL, session TEXT,
  entity TEXT NOT NULL, entity_uid INTEGER, action TEXT NOT NULL,
  before TEXT, after TEXT, undoes INTEGER UNIQUE REFERENCES events(id), note TEXT) STRICT;
CREATE INDEX events_entity ON events(entity, entity_uid);

CREATE TRIGGER events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER items_fixed BEFORE UPDATE OF project, ext_id, version, ch, kind, origin, source, priority, document_sha, payload, payload_sha ON items
  BEGIN SELECT RAISE(ABORT, 'imported candidates are immutable'); END;
CREATE TRIGGER items_no_delete BEFORE DELETE ON items BEGIN SELECT RAISE(ABORT, 'candidates are never deleted'); END;
"""


class StoreError(Exception):
    """An error the user can understand. `code` is stable, `message` is Japanese."""

    def __init__(self, code: str, message: str, detail: Any = None, http: int = 400):
        super().__init__(message)
        self.code, self.message, self.detail, self.http = code, message, detail, http


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def payload_sha(payload: dict) -> str:
    return hashlib.sha256(dumps(payload).encode("utf-8")).hexdigest()


def _translate(e: sqlite3.Error) -> StoreError:
    text = str(e).lower()
    if "locked" in text or "busy" in text:
        return StoreError("db_locked", "記録ファイルがほかのプログラムに使われていて、保存できませんでした。少し待って、もう一度試してください。", str(e), 503)
    if "full" in text:
        return StoreError("disk_full", "ディスクの空きが足りず、保存できませんでした。直前までの記録は残っています。", str(e), 507)
    if "readonly" in text or "read-only" in text:
        return StoreError("db_readonly", "記録ファイルに書き込めません。フォルダの権限を確認してください。", str(e), 503)
    if "malformed" in text or "not a database" in text or "corrupt" in text:
        return StoreError("db_corrupt", "記録ファイルが壊れている可能性があります。書き込みを止めました。バックアップから復元してください。", str(e), 500)
    if "disk i/o" in text:
        return StoreError("io_error", "ディスクの読み書きに失敗し、保存できませんでした。", str(e), 503)
    return StoreError("db_error", "記録の処理に失敗しました。変更は保存されていません。", str(e), 500)


class Store:
    def __init__(self, path: str | Path, kind: str = "test", busy_ms: int = 4000, durable: bool = True):
        """`durable=False` skips the flush to disk and exists only to keep the test suite fast."""
        self.path = Path(path)
        self._lock = threading.RLock()
        fresh = not self.path.exists()
        if fresh and any(self.path.parent.glob(f"{self.path.stem}.before-restore-*.sqlite3")):
            raise StoreError("restore_unfinished", "復元が途中で終わっています。判断の記録は同じフォルダーの before-restore の付いたファイルに残っています。空の記録では始めません。", self.path.name, 409)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=busy_ms / 1000)
            self._conn.row_factory = sqlite3.Row
            for p in ("foreign_keys=ON", "journal_mode=TRUNCATE", f"synchronous={'EXTRA' if durable else 'OFF'}", "trusted_schema=OFF", f"busy_timeout={busy_ms}"):
                self._conn.execute(f"PRAGMA {p}")
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if fresh or (version == 0 and not self._conn.execute("SELECT count(*) FROM sqlite_schema").fetchone()[0]):
                self._create(kind)
            else:
                self._check(version, kind)
        except sqlite3.Error as e:
            self.close()
            raise _translate(e) from e
        except StoreError:
            self.close()
            raise
        self.kind = self._meta("kind")

    # ---- life cycle -------------------------------------------------------------------------

    def _create(self, kind: str) -> None:
        if kind not in ("test", "production", "demo"):
            raise ValueError(kind)
        c = self._conn
        c.execute("BEGIN IMMEDIATE")
        try:
            for stmt in _split_sql(SCHEMA):
                c.execute(stmt)
            c.executemany("INSERT INTO meta VALUES(?, ?)", [("kind", kind), ("created_at", now()), ("schema", str(SCHEMA_VERSION))])
            c.execute(f"PRAGMA application_id={APPLICATION_ID}")
            c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            c.execute("COMMIT")
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise

    def _check(self, version: int, kind: str) -> None:
        if self._conn.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
            raise StoreError("not_ours", "このファイルはEFB Proofreaderの記録ではありません。", str(self.path), 409)
        if version > SCHEMA_VERSION:
            raise StoreError("newer_schema", "この記録は新しい版のアプリで作られています。アプリを更新してから開いてください。", version, 409)
        result = [r[0] for r in self._conn.execute("PRAGMA quick_check(5)")]
        if result != ["ok"]:
            raise StoreError("db_corrupt", "記録ファイルの検査で異常が見つかりました。バックアップから復元してください。", result, 500)
        have = self._meta("kind")
        if have != kind:
            raise StoreError("wrong_workspace", f"試験用と本番用の記録が入れ替わっています(記録は {have}、指定は {kind})。", None, 409)
        if version < SCHEMA_VERSION:
            self._upgrade(version)

    def _upgrade(self, version: int) -> None:
        """Version 2 knows rejected editor marks, version 3 underlining. The file as it was is kept beside the new one."""
        self.snapshot_to(self.path.with_name(f"{self.path.stem}.schema{version}-{datetime.now():%Y%m%d-%H%M%S-%f}.sqlite3"))
        c = self._conn
        c.execute("PRAGMA foreign_keys=OFF")  # has no effect inside a transaction
        try:
            c.execute("BEGIN IMMEDIATE")
            for table, since in (("notes", 2), ("items", 3)):
                if version < since:
                    self._rebuild(c, table)
            if c.execute("PRAGMA foreign_key_check").fetchall():
                raise StoreError("upgrade_failed", "記録を新しい形式に移せませんでした。記録は元のままです。", None, 500)
            c.execute("UPDATE meta SET value=? WHERE key='schema'", (str(SCHEMA_VERSION),))
            c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            c.execute("COMMIT")
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.execute("PRAGMA foreign_keys=ON")

    @staticmethod
    def _rebuild(c: sqlite3.Connection, table: str) -> None:
        """Give a table the definition of SCHEMA, with every row as it is, its indexes and its triggers."""
        make = _split_sql(SCHEMA)
        create = next(s for s in make if s.lstrip().startswith(f"CREATE TABLE {table}("))
        rows = [tuple(r) for r in c.execute(f"SELECT * FROM {table} ORDER BY uid")]
        names = ", ".join(r["name"] for r in c.execute(f"PRAGMA table_info({table})"))
        c.execute(create.replace(f"CREATE TABLE {table}(", f"CREATE TABLE {table}_new(", 1))
        c.execute(f"INSERT INTO {table}_new({names}) SELECT {names} FROM {table}")
        c.execute(f"DROP TABLE {table}")
        c.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
        for s in make:
            if re.match(rf"\s*CREATE (INDEX|TRIGGER)\b[^;]*? ON {table}\b", s):
                c.execute(s)
        if [tuple(r) for r in c.execute(f"SELECT * FROM {table} ORDER BY uid")] != rows:
            raise StoreError("upgrade_failed", "記録を新しい形式に移せませんでした。記録は元のままです。", None, 500)

    def close(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            with self._lock:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def _meta(self, key: str) -> str | None:
        r = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """One write transaction. Leaving the block normally means the data are committed."""
        with self._lock:
            c = self._conn
            if c.in_transaction:
                raise RuntimeError("nested transaction")
            try:
                c.execute("BEGIN IMMEDIATE")
                yield c
                c.execute("COMMIT")
            except BaseException as e:
                if c.in_transaction:
                    try:
                        c.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                if isinstance(e, sqlite3.Error):
                    raise _translate(e) from e
                raise

    def query(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            try:
                return self._conn.execute(sql, tuple(args)).fetchall()
            except sqlite3.Error as e:
                raise _translate(e) from e

    def one(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def snapshot_to(self, target: Path) -> None:
        """Consistent copy through SQLite's own backup interface, safe while the app is running."""
        with self._lock:
            out = sqlite3.connect(target)
            try:
                self._conn.backup(out)
            except sqlite3.Error as e:
                raise _translate(e) from e
            finally:
                out.close()

    @staticmethod
    def _event(c: sqlite3.Connection, entity: str, uid: int | None, action: str, before: Any, after: Any, actor: str, session: str | None = None,
               undoes: int | None = None, note: str | None = None) -> int:
        cur = c.execute(
            "INSERT INTO events(ts, actor, session, entity, entity_uid, action, before, after, undoes, note) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (now(), actor, session, entity, uid, action, None if before is None else dumps(before), None if after is None else dumps(after), undoes, note))
        return int(cur.lastrowid)

    @staticmethod
    def _done(c: sqlite3.Connection, request: str | None) -> sqlite3.Row | None:
        """The event of an attempt that was already carried out."""
        return c.execute("SELECT * FROM events WHERE note=? ORDER BY id LIMIT 1", (request,)).fetchone() if request else None

    # ---- documents and chapters -------------------------------------------------------------

    def add_document(self, sha: str, name: str, source_path: str, size: int, sheets: int, facts: dict, actor: str = "app") -> None:
        with self.tx() as c:
            if c.execute("SELECT 1 FROM documents WHERE sha256=?", (sha,)).fetchone():
                return
            c.execute("INSERT INTO documents(sha256, name, source_path, bytes, sheets, facts, added_at) VALUES(?,?,?,?,?,?,?)",
                      (sha, name, source_path, size, sheets, dumps(facts), now()))
            self._event(c, "document", None, "add", None, {"sha": sha, "name": name, "bytes": size, "sheets": sheets}, actor)

    def document(self, sha: str) -> dict | None:
        r = self.one("SELECT * FROM documents WHERE sha256=?", (sha,))
        return None if r is None else {**dict(r), "facts": json.loads(r["facts"])}

    def ensure_chapter(self, ch: str, title: str, order: int, actor: str = "app") -> None:
        with self.tx() as c:
            if not c.execute("SELECT 1 FROM chapters WHERE ch=?", (ch,)).fetchone():
                c.execute("INSERT INTO chapters(ch, title, ord, created_at) VALUES(?,?,?,?)", (ch, title, order, now()))
                self._event(c, "chapter", None, "add", None, {"ch": ch}, actor)

    def set_source(self, ch: str, role: str, sha: str, actor: str = "user") -> None:
        """Choose which version of a file is in use. Older decisions stay, but no longer count for output."""
        with self.tx() as c:
            old = c.execute("SELECT sha256 FROM chapter_sources WHERE ch=? AND role=?", (ch, role)).fetchone()
            if old and old[0] == sha:
                return
            c.execute("INSERT INTO chapter_sources VALUES(?,?,?,?) ON CONFLICT(ch, role) DO UPDATE SET sha256=excluded.sha256, set_at=excluded.set_at",
                      (ch, role, sha, now()))
            self._event(c, "source", None, "set", {"ch": ch, "role": role, "sha": old[0]} if old else None, {"ch": ch, "role": role, "sha": sha}, actor)

    def set_english_range(self, ch: str, first: int, last: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE chapters SET english_range=? WHERE ch=?", (dumps([first, last]), ch))

    def sources(self, ch: str) -> dict[str, str]:
        return {r["role"]: r["sha256"] for r in self.query("SELECT role, sha256 FROM chapter_sources WHERE ch=?", (ch,))}

    def chapters(self) -> list[dict]:
        return [{**dict(r), "english_range": json.loads(r["english_range"]) if r["english_range"] else None}
                for r in self.query("SELECT * FROM chapters ORDER BY ord, ch")]

    # ---- leaves and sheet pairs -------------------------------------------------------------

    def put_leaves(self, sha: str, rows: Iterable[dict]) -> None:
        """Automatic result; values the user corrected by hand are kept."""
        rows = list(rows)
        sides: dict[int, set[str]] = {}
        for r in rows:
            sides.setdefault(r["sheet"], set()).add(r["side"])
        with self.tx() as c:
            for r in c.execute("SELECT sheet, side FROM leaves WHERE sha256=? AND printed_source IS NOT 'manual'", (sha,)).fetchall():
                if r["sheet"] in sides and r["side"] not in sides[r["sheet"]]:
                    c.execute("DELETE FROM leaves WHERE sha256=? AND sheet=? AND side=?", (sha, r["sheet"], r["side"]))
            for r in rows:
                c.execute(
                    "INSERT INTO leaves(sha256, sheet, side, printed, printed_source, rect, blank, in_scope) VALUES(?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(sha256, sheet, side) DO UPDATE SET rect=excluded.rect, blank=excluded.blank, printed=excluded.printed, printed_source=excluded.printed_source, "
                    "in_scope=excluded.in_scope WHERE leaves.printed_source IS NOT 'manual'",
                    (sha, r["sheet"], r["side"], r.get("printed"), r.get("printed_source"), dumps(r["rect"]), int(r.get("blank", False)), int(r.get("in_scope", True))))

    def set_leaf(self, sha: str, sheet: int, side: str, printed: str | None = None, in_scope: bool | None = None, actor: str = "user") -> None:
        with self.tx() as c:
            r = c.execute("SELECT * FROM leaves WHERE sha256=? AND sheet=? AND side=?", (sha, sheet, side)).fetchone()
            if r is None:
                raise StoreError("no_leaf", "その頁は登録されていません。", None, 404)
            c.execute("UPDATE leaves SET printed=?, printed_source='manual', in_scope=? WHERE sha256=? AND sheet=? AND side=?",
                      (r["printed"] if printed is None else printed.strip() or None, r["in_scope"] if in_scope is None else int(in_scope), sha, sheet, side))
            self._event(c, "leaf", None, "set", {k: r[k] for k in ("printed", "in_scope")}, {"sha": sha, "sheet": sheet, "side": side, "printed": printed, "in_scope": in_scope}, actor)

    def leaves(self, sha: str) -> list[dict]:
        return [{"sheet": r["sheet"], "side": r["side"], "printed": r["printed"], "printed_source": r["printed_source"], "rect": json.loads(r["rect"]),
                 "blank": bool(r["blank"]), "in_scope": bool(r["in_scope"])}
                for r in self.query("SELECT * FROM leaves WHERE sha256=? ORDER BY sheet, CASE side WHEN 'left' THEN 0 WHEN 'single' THEN 1 ELSE 2 END", (sha,))]

    def put_sheet_maps(self, marked: str, clean: str, rows: Iterable[dict]) -> None:
        with self.tx() as c:
            for r in rows:
                c.execute(
                    "INSERT INTO sheet_maps(marked_sha, marked_sheet, clean_sha, clean_sheet, state, metrics, reason, updated_at) VALUES(?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(marked_sha, clean_sha, marked_sheet) DO UPDATE SET clean_sheet=excluded.clean_sheet, state=excluded.state, metrics=excluded.metrics, "
                    "reason=excluded.reason, updated_at=excluded.updated_at WHERE sheet_maps.state IN ('auto', 'none')",
                    (marked, r["marked_sheet"], clean, r.get("clean_sheet"), "auto" if r.get("clean_sheet") else "none", dumps(r.get("metrics", {})), r.get("reason", ""), now()))

    def set_sheet_metrics(self, marked: str, clean: str, sheet: int, metrics: dict) -> None:
        with self.tx() as c:
            c.execute("UPDATE sheet_maps SET metrics=?, updated_at=? WHERE marked_sha=? AND clean_sha=? AND marked_sheet=?", (dumps(metrics), now(), marked, clean, sheet))

    def set_sheet_pair(self, marked: str, clean: str, marked_sheet: int, clean_sheet: int | None, actor: str = "user") -> None:
        with self.tx() as c:
            r = c.execute("SELECT clean_sheet, state FROM sheet_maps WHERE marked_sha=? AND clean_sha=? AND marked_sheet=?", (marked, clean, marked_sheet)).fetchone()
            state = "confirmed" if r and r["clean_sheet"] == clean_sheet else "manual"
            c.execute("INSERT INTO sheet_maps(marked_sha, marked_sheet, clean_sha, clean_sheet, state, updated_at) VALUES(?,?,?,?,?,?) "
                      "ON CONFLICT(marked_sha, clean_sha, marked_sheet) DO UPDATE SET clean_sheet=excluded.clean_sheet, state=excluded.state, updated_at=excluded.updated_at",
                      (marked, marked_sheet, clean, clean_sheet, state, now()))
            if not r or r["clean_sheet"] != clean_sheet:  # the measurements belong to the former pair
                c.execute("UPDATE sheet_maps SET metrics='{}', reason='' WHERE marked_sha=? AND clean_sha=? AND marked_sheet=?", (marked, clean, marked_sheet))
                self._drop_places(c, marked, clean, marked_sheet, {r["clean_sheet"] if r else None, clean_sheet} - {None}, actor)
            self._event(c, "sheet_map", None, "set", dict(r) if r else None, {"marked_sheet": marked_sheet, "clean_sheet": clean_sheet, "state": state}, actor)

    def _drop_places(self, c: sqlite3.Connection, marked: str, clean: str, marked_sheet: int, clean_sheets: set[int], actor: str) -> None:
        """Places on the marked proof that rest on a pair of sheets which has just been changed are no longer valid."""
        rows = c.execute("SELECT item_uid, doc, sheet FROM anchors WHERE (doc='marked' AND document_sha=?) OR (doc='clean' AND document_sha=?)", (marked, clean)).fetchall()
        for uid in sorted({r["item_uid"] for r in rows if (r["sheet"] == marked_sheet if r["doc"] == "marked" else r["sheet"] in clean_sheets)}):
            before = self._snapshot(c, uid)
            if not before["anchors"].get("marked"):
                continue
            if json.loads(c.execute("SELECT payload FROM items WHERE uid=?", (uid,)).fetchone()[0]).get("quote"):
                c.execute("DELETE FROM anchors WHERE item_uid=? AND doc='marked'", (uid,))  # is looked for again
            else:  # framed by hand, cannot be found again by its wording
                c.execute("UPDATE anchors SET status='proposed' WHERE item_uid=? AND doc='marked' AND status='verified'", (uid,))
            if before["decision"]["status"] == "accepted":
                c.execute("UPDATE decisions SET status='pending', needs_recheck=1, revision=revision+1, updated_at=? WHERE item_uid=?", (now(), uid))
            self._event(c, "item", uid, "pair_changed", before, self._snapshot(c, uid), actor="app")

    def sheet_maps(self, marked: str, clean: str) -> dict[int, dict]:
        return {r["marked_sheet"]: {"clean_sheet": r["clean_sheet"], "state": r["state"], "metrics": json.loads(r["metrics"]), "reason": r["reason"]}
                for r in self.query("SELECT * FROM sheet_maps WHERE marked_sha=? AND clean_sha=? ORDER BY marked_sheet", (marked, clean))}

    # ---- items ------------------------------------------------------------------------------

    @staticmethod
    def _insert_item(c: sqlite3.Connection, payload: dict, origin: str, import_id: int | None, version: int = 1) -> int:
        cur = c.execute(
            "INSERT INTO items(project, ext_id, version, ch, kind, origin, source, priority, document_sha, payload, payload_sha, import_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (payload["project"], payload["id"], version, payload["chapter"], payload["kind"], origin, payload["source"], payload["priority"], payload["document"],
             dumps(payload), payload_sha(payload), import_id, now()))
        uid = int(cur.lastrowid)
        c.execute("INSERT INTO decisions(item_uid, status, final) VALUES(?, 'pending', ?)", (uid, dumps(default_final(payload))))
        return uid

    def import_items(self, name: str, file_sha: str, payloads: list[dict], origin: str = "import", actor: str = "user") -> dict:
        """All or nothing. Same ID and same content: skipped. Same ID, other content: parked as a conflict, nothing overwritten."""
        added, same, conflicts = [], 0, []
        with self.tx() as c:
            iid = int(c.execute("INSERT INTO imports(ts, name, sha256, counts) VALUES(?,?,?,'{}')", (now(), name, file_sha)).lastrowid)
            for p in payloads:
                r = c.execute("SELECT uid, payload_sha FROM items WHERE project=? AND ext_id=? ORDER BY version DESC LIMIT 1", (p["project"], p["id"])).fetchone()
                if r is None:
                    added.append(self._insert_item(c, p, origin, iid))
                elif r["payload_sha"] == payload_sha(p):
                    same += 1
                else:
                    known = c.execute("SELECT 1 FROM items WHERE project=? AND ext_id=? AND payload_sha=?", (p["project"], p["id"], payload_sha(p))).fetchone()
                    if known:
                        same += 1
                        continue
                    cur = c.execute("INSERT INTO import_conflicts(import_id, item_uid, payload, payload_sha, ts) VALUES(?,?,?,?,?) ON CONFLICT(item_uid, payload_sha) DO NOTHING",
                                    (iid, r["uid"], dumps(p), payload_sha(p), now()))
                    if cur.rowcount:
                        conflicts.append(r["uid"])
                    else:
                        same += 1
            counts = {"added": len(added), "same": same, "conflicts": len(conflicts)}
            c.execute("UPDATE imports SET counts=? WHERE id=?", (dumps(counts), iid))
            self._event(c, "import", iid, "commit", None, {"name": name, "sha": file_sha, **counts}, actor)
        return {"import_id": iid, "uids": added, "conflict_items": conflicts, **counts}

    def open_conflicts(self, ch: str) -> list[dict]:
        return [{"id": r["id"], "item_uid": r["item_uid"], "ext_id": r["ext_id"], "existing": json.loads(r["old"]), "incoming": json.loads(r["payload"])}
                for r in self.query("SELECT k.*, i.ext_id, i.payload AS old FROM import_conflicts k JOIN items i ON i.uid=k.item_uid WHERE k.state='open' AND i.ch=? ORDER BY k.id", (ch,))]

    def resolve_conflict(self, conflict_id: int, use_incoming: bool, actor: str = "user", asked: str = "") -> int | None:
        """Keep the old candidate, or add the new wording as a further version that starts undecided. The old one stays in the record.
        `asked`: where the user asked for this change of a candidate they have already worked on."""
        with self.tx() as c:
            r = c.execute("SELECT * FROM import_conflicts WHERE id=? AND state='open'", (conflict_id,)).fetchone()
            if r is None:
                raise StoreError("no_conflict", "この競合はすでに処理されています。", None, 404)
            uid = None
            if not asked.strip():
                self._untouched(c, r["item_uid"], actor)
            if use_incoming:
                old = c.execute("SELECT * FROM items WHERE uid=?", (r["item_uid"],)).fetchone()
                uid = self._insert_item(c, json.loads(r["payload"]), old["origin"], r["import_id"],
                                        c.execute("SELECT max(version) FROM items WHERE project=? AND ext_id=?", (old["project"], old["ext_id"])).fetchone()[0] + 1)
                c.execute("UPDATE items SET superseded=1 WHERE project=? AND ext_id=? AND uid<>?", (old["project"], old["ext_id"], uid))
            c.execute("UPDATE import_conflicts SET state=? WHERE id=?", ("replaced" if use_incoming else "kept", conflict_id))
            self._event(c, "item", r["item_uid"], "resolve_import", None, {"conflict": conflict_id, "new_uid": uid}, actor, note=asked.strip() or None)
            if uid is not None:
                self._event(c, "item", uid, "supersede", self._snapshot(c, r["item_uid"]), self._snapshot(c, uid), actor, note=asked.strip() or None)
            return uid

    @staticmethod
    def _untouched(c: sqlite3.Connection, uid: int, actor: str) -> None:
        """Whoever is not the user changes a candidate only as long as the user has done nothing with it."""
        if actor != "user" and c.execute("SELECT 1 FROM events WHERE entity='item' AND entity_uid=? AND actor='user' LIMIT 1", (uid,)).fetchone():
            raise StoreError("touched", "この候補には、すでに本人の操作があります。", uid, 409)

    def withdraw(self, uid: int, note: str, actor: str = "user") -> None:
        """Take an undecided candidate out of the work. It leaves the lists and the outputs and stays in the record; this is no judgement of the user."""
        with self.tx() as c:
            before = self._snapshot(c, uid)
            if before["decision"]["status"] != "pending":
                raise StoreError("decided", "採否の決まった候補は取り下げられません。", uid, 409)
            self._untouched(c, uid, actor)
            if not c.execute("UPDATE items SET superseded=1 WHERE uid=? AND superseded=0", (uid,)).rowcount:
                raise StoreError("no_item", "その候補は一覧にありません。", uid, 404)
            self._event(c, "item", uid, "withdraw", before, None, actor, note=note)

    def create_item(self, payload: dict, anchors: list[dict], origin: str = "user", accept: bool = False, actor: str = "user", session: str | None = None,
                    request: str | None = None) -> int:
        """A candidate made by the user (or a suggestion). The ID is assigned here so that it is unique.
        `request` names the attempt: sent again after a lost answer, it leads to the same item."""
        with self.tx() as c:
            done = self._done(c, request)
            if done:
                uid = done["entity_uid"]
                accept = accept and self._snapshot(c, uid)["decision"]["revision"] == 0
        if done:
            if accept:
                self.decide(uid, "accept", 0, actor=actor, session=session)
            return uid
        with self.tx() as c:
            p = dict(payload)
            if not p.get("id"):
                prefix = f"{p['chapter']}-{'S' if origin == 'suggestion' else 'M'}"
                last = c.execute("SELECT max(CAST(substr(ext_id, ?) AS INTEGER)) FROM items WHERE project=? AND ext_id LIKE ? || '%'",
                                 (len(prefix) + 1, p["project"], prefix)).fetchone()[0]
                p["id"] = f"{prefix}{(last or 0) + 1:03d}"
            uid = self._insert_item(c, p, origin, None)
            for a in anchors:
                self._write_anchor(c, uid, a)
            self._event(c, "item", uid, "create", None, self._snapshot(c, uid), actor, session, note=request)
        if accept:
            self.decide(uid, "accept", 0, actor=actor, session=session)
        return uid

    @staticmethod
    def _write_anchor(c: sqlite3.Connection, uid: int, a: dict) -> None:
        c.execute(
            "INSERT INTO anchors(item_uid, doc, document_sha, sheet, side, printed, quads, rect, caret, line_no, method, status, score, residual, evidence, revision, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?) ON CONFLICT(item_uid, doc) DO UPDATE SET document_sha=excluded.document_sha, sheet=excluded.sheet, side=excluded.side, "
            "printed=excluded.printed, quads=excluded.quads, rect=excluded.rect, caret=excluded.caret, line_no=excluded.line_no, method=excluded.method, status=excluded.status, "
            "score=excluded.score, residual=excluded.residual, evidence=excluded.evidence, revision=anchors.revision+1, updated_at=excluded.updated_at",
            (uid, a["doc"], a["document_sha"], a.get("sheet"), a.get("side"), a.get("printed"), dumps(a.get("quads") or []), dumps(a["rect"]) if a.get("rect") else None,
             dumps(a["caret"]) if a.get("caret") else None, a.get("line_no"), a["method"], a["status"], a.get("score"), a.get("residual"), dumps(a.get("evidence") or {}), now()))

    @staticmethod
    def _anchor_dict(r: sqlite3.Row) -> dict:
        return {"doc": r["doc"], "document_sha": r["document_sha"], "sheet": r["sheet"], "side": r["side"], "printed": r["printed"], "quads": json.loads(r["quads"]),
                "rect": json.loads(r["rect"]) if r["rect"] else None, "caret": json.loads(r["caret"]) if r["caret"] else None, "line_no": r["line_no"], "method": r["method"],
                "status": r["status"], "score": r["score"], "residual": r["residual"], "evidence": json.loads(r["evidence"]), "revision": r["revision"]}

    def _snapshot(self, c: sqlite3.Connection, uid: int) -> dict:
        d = c.execute("SELECT * FROM decisions WHERE item_uid=?", (uid,)).fetchone()
        if d is None:
            raise StoreError("no_item", "その候補は見つかりません。", uid, 404)
        dec = dict(d)
        dec["final"], dec["based_on"] = json.loads(d["final"]), json.loads(d["based_on"])
        return {"decision": dec, "anchors": {r["doc"]: self._anchor_dict(r) for r in c.execute("SELECT * FROM anchors WHERE item_uid=?", (uid,))}}

    def put_located(self, uid: int, anchors: list[dict], actor: str = "app") -> None:
        """Automatic position proposal. Never replaces a position the user has confirmed on the current file."""
        with self.tx() as c:
            before = self._snapshot(c, uid)
            changed = False
            for a in anchors:
                old = before["anchors"].get(a["doc"])
                if old and old["document_sha"] == a["document_sha"] and old["status"] == "verified":
                    continue
                self._write_anchor(c, uid, a)
                changed = True
            if changed:
                self._event(c, "item", uid, "locate", before["anchors"], self._snapshot(c, uid)["anchors"], actor)

    def set_anchor(self, uid: int, anchors: list[dict], revision: int, actor: str = "user", session: str | None = None, confirmed: bool = False) -> dict:
        """Position chosen by the user. Moving it re-opens an accepted item; confirming the place that was shown (`confirmed`) does not."""
        with self.tx() as c:
            before = self._snapshot(c, uid)
            conflict = self._stale_revision(c, "item", uid, before["decision"]["revision"], revision, {"anchors": anchors}, actor, session)
            if not conflict:
                for a in anchors:
                    self._write_anchor(c, uid, a)
                reopen = before["decision"]["status"] == "accepted" and not confirmed
                c.execute("UPDATE decisions SET revision=revision+1, status=?, needs_recheck=?, updated_at=? WHERE item_uid=?",
                          ("pending" if reopen else before["decision"]["status"], int(reopen or before["decision"]["needs_recheck"]), now(), uid))
                after = self._snapshot(c, uid)
                self._event(c, "item", uid, "anchor", before, after, actor, session)
        if conflict:
            raise conflict
        return self.item(uid)

    def _stale_revision(self, c: sqlite3.Connection, entity: str, uid: int, have: int, based_on: int, attempt: dict, actor: str, session: str | None) -> StoreError | None:
        """Keep the losing version in the record (committed with this transaction) and describe the conflict."""
        if have == based_on:
            return None
        eid = self._event(c, entity, uid, "conflict", {"revision": have}, {"based_on": based_on, "attempt": attempt}, actor, session)
        return StoreError("revision_conflict", "別の画面でこの項目が変更されています。両方の内容を残したので、どちらを使うか選んでください。",
                          {"uid": uid, "entity": entity, "current_revision": have, "attempt": attempt, "event": eid}, 409)

    def decide(self, uid: int, action: str, revision: int, final: dict | None = None, route: str | None = None, seen: dict | None = None,
               actor: str = "user", session: str | None = None, note: str = "") -> dict:
        """Accept, reject, hold, reset or edit one item. `seen` states which marked-proof position was on screen.
        Whoever is not the user only copies an answer the user has given elsewhere; `note` says where, and is kept in the record."""
        if action not in ACTIONS:
            raise StoreError("bad_action", "その操作には対応していません。", action)
        if route is not None and route not in ROUTES:
            raise StoreError("bad_route", "出力先の指定が正しくありません。", route)
        if actor != "user" and not note.strip():
            raise StoreError("no_answer", "本人がどこで答えたかを書かずに、採否は記録できません。")
        with self.tx() as c:
            self._untouched(c, uid, actor)
            before = self._snapshot(c, uid)
            d = before["decision"]
            conflict = self._stale_revision(c, "item", uid, d["revision"], revision, {"action": action, "final": final, "route": route}, actor, session)
            if not conflict:
                row = c.execute("SELECT * FROM items WHERE uid=?", (uid,)).fetchone()
                payload = json.loads(row["payload"])
                src = {r["role"]: r["sha256"] for r in c.execute("SELECT role, sha256 FROM chapter_sources WHERE ch=?", (row["ch"],))}
                new_final = clean_final(payload, final) if final is not None else d["final"]
                edited = new_final != default_final(payload)
                status = ACTIONS[action] or d["status"]
                recheck = d["needs_recheck"] if action == "route" else 0
                if action == "edit":
                    if new_final == d["final"] and (route is None or route == d["route"]):
                        status, recheck = d["status"], d["needs_recheck"]
                    elif d["status"] == "accepted":
                        status, recheck = "pending", 1
                    else:
                        status, recheck = d["status"], d["needs_recheck"]
                if status == "accepted" and action != "route":  # a changed way of output is no new judgement
                    check_final(payload, new_final)
                    if payload["document"] != "DEMO" and payload["document"] != src.get("clean"):
                        raise StoreError("other_version", "この候補は別の版の清刷りに対するものです。現在の版で位置と文言を確かめるまで採用できません。", {"candidate": payload["document"][:12]}, 409)
                    m = before["anchors"].get("marked")
                    if m and seen and seen.get("anchor_revision") == m["revision"] and m["document_sha"] == src.get("marked") and m["status"] == "proposed":
                        c.execute("UPDATE anchors SET status='verified', evidence=json_set(evidence, '$.verified_by', ?, '$.verified_at', ?) WHERE item_uid=? AND doc='marked'", (str(seen.get("by") or "accept"), now(), uid))
                c.execute("UPDATE decisions SET status=?, edited=?, final=?, route=?, needs_recheck=?, based_on=?, revision=revision+1, updated_at=? WHERE item_uid=?",
                          (status, int(edited), dumps(new_final), route or d["route"], recheck,
                           dumps({k: src[k] for k in ("clean", "marked") if k in src} if status == "accepted" and action != "route" else d["based_on"]), now(), uid))
                self._event(c, "item", uid, action, before, self._snapshot(c, uid), actor, session, note=note.strip() or None)
        if conflict:
            raise conflict
        return self.item(uid)

    def undo(self, event_id: int | None = None, actor: str = "user", session: str | None = None, request: str | None = None) -> dict:
        """Undo one decision (the latest by default) by writing a new event. Refuses if the item has changed since.
        The same `request` sent twice undoes only once."""
        with self.tx() as c:
            done = self._done(c, request)
        if done:
            e, uid = done["entity"], done["entity_uid"]
            many = [r[0] for r in self.query("SELECT entity_uid FROM events WHERE note=? AND entity='note' AND undoes IS NOT NULL ORDER BY id", (request,))]
            if len(many) > 1:
                return {"entity": "notes", "undone": "repeat", "notes": [self.note(u) for u in many]}
            return {"entity": e, "uid": uid, "undone": "repeat", "event": done["undoes"], e: self.item(uid) if e == "item" else self.note(uid)}
        with self.tx() as c:
            undoable = "('accept','reject','hold','reset','edit','route','anchor','note')"
            r = c.execute(
                f"SELECT * FROM events e WHERE entity IN ('item','note') AND action IN {undoable} AND actor='user' AND NOT EXISTS(SELECT 1 FROM events u WHERE u.undoes=e.id) "
                + ("AND id=?" if event_id else "ORDER BY id DESC LIMIT 1"), (event_id,) if event_id else ()).fetchone()
            if r is None:
                raise StoreError("nothing_to_undo", "取り消せる操作はありません。", None, 404)
            before, after, uid = json.loads(r["before"]), json.loads(r["after"]), r["entity_uid"]
            if r["entity"] == "note" and (r["note"] or "").startswith("batch:"):
                return self._undo_batch(c, r["note"], actor, session, request)
            if r["entity"] == "note":
                cur = self._note_state(c, uid)
                if cur["revision"] != after["revision"]:
                    raise StoreError("changed_since", "その後の変更があるため、この操作だけを取り消せません。", None, 409)
                c.execute("UPDATE notes SET status=?, transcription=?, reply=?, revision=revision+1, updated_at=? WHERE uid=?",
                          (before["status"], before["transcription"], before["reply"], now(), uid))
                self._event(c, "note", uid, "undo", cur, self._note_state(c, uid), actor, session, undoes=r["id"], note=request)
            else:
                cur = self._snapshot(c, uid)
                if cur["decision"]["revision"] != after["decision"]["revision"]:
                    raise StoreError("changed_since", "その後の変更があるため、この操作だけを取り消せません。", None, 409)
                b = before["decision"]
                c.execute("UPDATE decisions SET status=?, edited=?, final=?, route=?, needs_recheck=?, based_on=?, revision=revision+1, updated_at=? WHERE item_uid=?",
                          (b["status"], b["edited"], dumps(b["final"]), b["route"], b["needs_recheck"], dumps(b["based_on"]), now(), uid))
                for doc in ("clean", "marked"):
                    old, new = before["anchors"].get(doc), cur["anchors"].get(doc)
                    if old and (new is None or {**old, "revision": 0} != {**new, "revision": 0}):
                        self._write_anchor(c, uid, old)
                    elif new and old is None:
                        c.execute("DELETE FROM anchors WHERE item_uid=? AND doc=?", (uid, doc))
                self._event(c, "item", uid, "undo", cur, self._snapshot(c, uid), actor, session, undoes=r["id"], note=request)
            entity, undone = r["entity"], r["action"]
        return {"entity": entity, "uid": uid, "undone": undone, "event": r["id"], entity: self.item(uid) if entity == "item" else self.note(uid)}

    def _undo_batch(self, c: sqlite3.Connection, batch: str, actor: str, session: str | None, request: str | None) -> dict:
        """Take back what `set_notes` did, for all marks that have not been changed since."""
        uids = []
        for r in c.execute("SELECT * FROM events e WHERE note=? AND undoes IS NULL AND NOT EXISTS(SELECT 1 FROM events u WHERE u.undoes=e.id) ORDER BY id", (batch,)).fetchall():
            before, after, cur = json.loads(r["before"]), json.loads(r["after"]), self._note_state(c, r["entity_uid"])
            if cur["revision"] != after["revision"]:
                continue
            c.execute("UPDATE notes SET status=?, revision=revision+1, updated_at=? WHERE uid=?", (before["status"], now(), r["entity_uid"]))
            self._event(c, "note", r["entity_uid"], "undo", cur, self._note_state(c, r["entity_uid"]), actor, session, undoes=r["id"], note=request)
            uids.append(r["entity_uid"])
        if not uids:
            raise StoreError("changed_since", "その後の変更があるため、この操作だけを取り消せません。", None, 409)
        return {"entity": "notes", "undone": "note", "notes": [self.note(u) for u in uids]}

    # ---- reading items ----------------------------------------------------------------------

    def _item_dict(self, r: sqlite3.Row, anchors: dict[str, dict], src: dict[str, str]) -> dict:
        p = json.loads(r["payload"])
        based = json.loads(r["based_on"])
        other_version = p["document"] != "DEMO" and p["document"] != src.get("clean")
        m = anchors.get("marked")
        position = "missing" if m is None else ("stale" if m["document_sha"] != src.get("marked") else m["status"])
        accepted = r["status"] == "accepted"
        outdated = accepted and any(based.get(k) != src.get(k) for k in ("clean", "marked"))
        reasons = []
        if accepted:
            if other_version or outdated:
                reasons.append("version")
            if r["route"] != "word" and position != "verified":
                reasons.append("position")
        flags = (["other_version"] if other_version else []) + (["outdated"] if outdated else [])
        return {
            "uid": r["uid"], "id": r["ext_id"], "version": r["version"], "project": r["project"], "chapter": r["ch"], "kind": r["kind"], "origin": r["origin"],
            "source": r["source"], "priority": r["priority"],
            **{k: p.get(k) for k in ("printed", "sheet", "side", "english", "english_sheet", "locator", "quote", "before", "after", "edge", "target", "reason", "term")},
            "decision": {"status": r["status"], "edited": bool(r["edited"]), "final": json.loads(r["final"]), "route": r["route"], "revision": r["revision"],
                         "updated_at": r["updated_at"], "needs_recheck": bool(r["needs_recheck"]) or outdated},
            "position": position, "anchors": {"clean": anchors.get("clean"), "marked": m},
            "exportable": accepted and not reasons, "blocked": reasons, "flags": flags}

    _ITEM_SQL = ("SELECT i.*, d.status, d.edited, d.final, d.route, d.needs_recheck, d.based_on, d.revision, d.updated_at "
                 "FROM items i JOIN decisions d ON d.item_uid=i.uid ")

    def items(self, ch: str) -> list[dict]:
        out = self._items(ch, "i.superseded=0")
        _flag_duplicates(out)
        return out

    def withdrawn(self, ch: str) -> list[dict]:
        """Candidates taken out of the work without a successor, each with when, by whom and why."""
        out = self._items(ch, "i.superseded=1 AND NOT EXISTS(SELECT 1 FROM items n WHERE n.project=i.project AND n.ext_id=i.ext_id AND n.version>i.version)")
        for i in out:
            e = self.query("SELECT ts, actor, note FROM events WHERE entity='item' AND entity_uid=? AND action='withdraw' ORDER BY id DESC LIMIT 1", (i["uid"],))
            i["withdrawn"] = dict(e[0]) if e else {"ts": "", "actor": "", "note": ""}
        return out

    def _items(self, ch: str, which: str) -> list[dict]:
        with self._lock:
            src = self.sources(ch)
            anchors: dict[int, dict[str, dict]] = {}
            for a in self.query("SELECT a.* FROM anchors a JOIN items i ON i.uid=a.item_uid WHERE i.ch=?", (ch,)):
                anchors.setdefault(a["item_uid"], {})[a["doc"]] = self._anchor_dict(a)
            out = [self._item_dict(r, anchors.get(r["uid"], {}), src) for r in self.query(self._ITEM_SQL + f"WHERE i.ch=? AND {which}", (ch,))]
        out.sort(key=_reading_order)
        return out

    def item(self, uid: int) -> dict:
        with self._lock:
            r = self.one(self._ITEM_SQL + "WHERE i.uid=?", (uid,))
            if r is None:
                raise StoreError("no_item", "その候補は見つかりません。", uid, 404)
            anchors = {a["doc"]: self._anchor_dict(a) for a in self.query("SELECT * FROM anchors WHERE item_uid=?", (uid,))}
            return self._item_dict(r, anchors, self.sources(r["ch"]))

    def unlocated(self, ch: str) -> list[int]:
        """Items without a position on the files now in use (new imports, or work cut short by a crash)."""
        src = self.sources(ch)
        return [r["uid"] for r in self.query(
            "SELECT i.uid FROM items i WHERE i.ch=? AND i.superseded=0 AND (NOT EXISTS(SELECT 1 FROM anchors a WHERE a.item_uid=i.uid AND a.doc='clean' AND a.document_sha=?) "
            "OR NOT EXISTS(SELECT 1 FROM anchors a WHERE a.item_uid=i.uid AND a.doc='marked' AND a.document_sha=?)) ORDER BY i.uid",
            (ch, src.get("clean", ""), src.get("marked", "")))]

    def history(self, entity: str, uid: int) -> list[dict]:
        return [{"id": r["id"], "ts": r["ts"], "actor": r["actor"], "action": r["action"], "undoes": r["undoes"], "note": r["note"],
                 "before": json.loads(r["before"]) if r["before"] else None, "after": json.loads(r["after"]) if r["after"] else None}
                for r in self.query("SELECT * FROM events WHERE entity=? AND entity_uid=? ORDER BY id", (entity, uid))]

    # ---- editor marks -----------------------------------------------------------------------

    def put_marks(self, ch: str, sha: str, marks: list[dict], sheets: set[int] | None = None, actor: str = "app") -> dict:
        """Result of (re-)detection, for all sheets or only those named. Marks the user has worked on are never removed or moved."""
        added = kept = hidden = 0
        with self.tx() as c:
            old = [dict(r) for r in c.execute("SELECT * FROM notes WHERE document_sha=? AND origin<>'user'", (sha,))]
            for o in old:
                o["rect"] = json.loads(o["rect"])
            free = {o["uid"]: o for o in old if sheets is None or o["sheet"] in sheets}
            for m in marks:
                best = max((o for o in free.values() if o["sheet"] == m["sheet"]), key=lambda o: _iou(o["rect"], m["rect"]), default=None)
                if best is not None and _iou(best["rect"], m["rect"]) >= 0.5:
                    free.pop(best["uid"])
                    kept += 1
                    if best["revision"] == 0:
                        c.execute("UPDATE notes SET rect=?, detail=?, colour=?, kind=?, side=?, printed=?, gone=0 WHERE uid=?",
                                  (dumps(m["rect"]), dumps(m.get("detail", {})), m.get("colour", ""), m.get("kind", "remark"), m.get("side"), m.get("printed"), best["uid"]))
                    continue
                fp = hashlib.sha256(dumps([m["origin"], m["sheet"], [round(v, 1) for v in m["rect"]], m.get("key")]).encode()).hexdigest()[:32]
                cur = c.execute("INSERT INTO notes(ch, document_sha, sheet, side, printed, origin, colour, kind, rect, detail, fingerprint, status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                                "ON CONFLICT(document_sha, fingerprint) DO UPDATE SET gone=0",
                                (ch, sha, m["sheet"], m.get("side"), m.get("printed"), m["origin"], m.get("colour", ""), m.get("kind", "remark"), dumps(m["rect"]),
                                 dumps(m.get("detail", {})), fp, m.get("status", "open")))
                added += cur.rowcount
            for o in free.values():
                if o["revision"] == 0 and not o["gone"]:
                    c.execute("UPDATE notes SET gone=1 WHERE uid=?", (o["uid"],))
                    hidden += 1
            counts = {"added": added, "kept": kept, "hidden": hidden}
            self._event(c, "marks", None, "detect", None, {"ch": ch, "sha": sha, **counts}, actor)
        return counts

    @staticmethod
    def _note_state(c: sqlite3.Connection, uid: int) -> dict:
        r = c.execute("SELECT status, transcription, reply, revision FROM notes WHERE uid=?", (uid,)).fetchone()
        if r is None:
            raise StoreError("no_note", "その書き込みは見つかりません。", uid, 404)
        return dict(r)

    def add_note(self, ch: str, sha: str, sheet: int, side: str | None, printed: str | None, rect: list[float], actor: str = "user", request: str | None = None) -> dict:
        """A mark the detection missed, outlined by the user."""
        with self.tx() as c:
            done = self._done(c, request)
        if done:
            return self.note(done["entity_uid"])
        with self.tx() as c:
            fp = hashlib.sha256(dumps(["user", sheet, rect, now()]).encode()).hexdigest()[:32]
            uid = int(c.execute("INSERT INTO notes(ch, document_sha, sheet, side, printed, origin, colour, rect, fingerprint) VALUES(?,?,?,?,?,'user','',?,?)",
                                (ch, sha, sheet, side, printed, dumps(rect), fp)).lastrowid)
            self._event(c, "note", uid, "create", None, {"sheet": sheet, "rect": rect}, actor, note=request)
        return self.note(uid)

    def set_note(self, uid: int, revision: int, status: str | None = None, transcription: str | None = None, reply: str | None = None,
                 actor: str = "user", session: str | None = None) -> dict:
        if status is not None and status not in NOTE_STATUSES:
            raise StoreError("bad_status", "その状態には変更できません。", status)
        with self.tx() as c:
            before = self._note_state(c, uid)
            conflict = self._stale_revision(c, "note", uid, before["revision"], revision, {"status": status, "transcription": transcription, "reply": reply}, actor, session)
            if not conflict:
                new = {"status": status or before["status"], "transcription": before["transcription"] if transcription is None else transcription,
                       "reply": before["reply"] if reply is None else reply}
                if new["status"] == "replied" and not new["reply"].strip():
                    raise StoreError("empty_reply", "回答の文面が空です。", None)
                c.execute("UPDATE notes SET status=?, transcription=?, reply=?, revision=revision+1, updated_at=? WHERE uid=?",
                          (new["status"], new["transcription"], new["reply"], now(), uid))
                self._event(c, "note", uid, "note", before, self._note_state(c, uid), actor, session)
        if conflict:
            raise conflict
        return self.note(uid)

    def set_notes(self, rows: list[tuple[int, int]], status: str, request: str, actor: str = "user", session: str | None = None) -> list[int]:
        """The same status for many marks, given as (uid, revision), in one step that `undo` takes back as a whole. Marks changed since are left alone."""
        if status not in ("open", "rejected"):
            raise StoreError("bad_status", "その状態には変更できません。", status)
        batch = f"batch:{request}"
        with self.tx() as c:
            if self._done(c, batch):  # the answer to the first attempt was lost
                return [r[0] for r in c.execute("SELECT entity_uid FROM events WHERE note=? AND undoes IS NULL ORDER BY id", (batch,))]
            done = []
            for uid, revision in rows:
                before = self._note_state(c, uid)
                if before["revision"] != revision or before["status"] == status:
                    continue
                c.execute("UPDATE notes SET status=?, revision=revision+1, updated_at=? WHERE uid=?", (status, now(), uid))
                self._event(c, "note", uid, "note", before, self._note_state(c, uid), actor, session, note=batch)
                done.append(uid)
        return done

    @staticmethod
    def _note_dict(r: sqlite3.Row) -> dict:
        d = json.loads(r["detail"])
        return {"uid": r["uid"], "chapter": r["ch"], "origin": r["origin"], "colour": r["colour"], "kind": r["kind"], "doc": r["document_sha"], "sheet": r["sheet"],
                "side": r["side"], "printed": r["printed"], "rect": json.loads(r["rect"]), "status": r["status"], "transcription": r["transcription"], "reply": r["reply"],
                "revision": r["revision"], "updated_at": r["updated_at"],
                **{k: d.get(k) for k in ("parts", "tip", "near", "near_text", "contents", "author", "reply_to", "confidence", "type")}}

    def note(self, uid: int) -> dict:
        r = self.one("SELECT * FROM notes WHERE uid=?", (uid,))
        if r is None:
            raise StoreError("no_note", "その書き込みは見つかりません。", uid, 404)
        return self._note_dict(r)

    def notes(self, ch: str) -> list[dict]:
        src = self.sources(ch)
        rows = self.query("SELECT * FROM notes WHERE ch=? AND document_sha=? AND gone=0", (ch, src.get("marked", "")))
        out = [self._note_dict(r) for r in rows]
        out.sort(key=lambda n: (n["sheet"], {"left": 0, "single": 0, "right": 1}.get(n["side"], 2), n["rect"][1], n["rect"][0]))
        return out

    # ---- counts -----------------------------------------------------------------------------

    def counts(self, ch: str) -> dict:
        items = self.items(ch)
        work = [i for i in items if i["kind"] != "index"]
        index = [i for i in items if i["kind"] == "index"]
        by = lambda rows, key, names: {n: sum(1 for r in rows if key(r) == n) for n in names}  # noqa: E731
        notes = [n for n in self.notes(ch) if n["kind"] not in ("stamp", "crossed_out")]
        dropped = sum(n["status"] == "rejected" for n in notes)
        src = self.sources(ch)
        leaves = self.leaves(src.get("clean") or src.get("marked") or "")
        pages = {lf["printed"] or f"#{lf['sheet']}{lf['side']}" for lf in leaves if lf["in_scope"] and not lf["blank"]}
        chosen = [i for i in index if i["decision"]["status"] == "accepted"]
        entries = {(index_head(i), page_of(i)) for i in chosen}
        updated = [i["decision"]["updated_at"] for i in items if i["decision"]["updated_at"]] + [n["updated_at"] for n in notes if n["updated_at"]]
        return {
            "items": {"total": len(work), **by(work, lambda i: i["decision"]["status"], STATUSES)},
            "notes": {"total": len(notes) - dropped, **by(notes, lambda n: n["status"], NOTE_STATUSES)},
            "position": by(items, lambda i: i["position"], (*POSITIONS, "stale")),
            "index": {"accepted": len(entries), "marks": len(chosen), "pending": sum(i["decision"]["status"] == "pending" for i in index), "pages": len(pages),
                      "per_page": round(len(entries) / len(pages), 2) if pages else 0.0},
            "exportable": sum(i["exportable"] for i in items), "blocked": sum(bool(i["blocked"]) for i in items),
            "conflicts": len(self.open_conflicts(ch)), "last_saved": max(updated, default=None)}

    # ---- settings, view state, exports ------------------------------------------------------

    def settings(self) -> dict:
        return {r["key"]: json.loads(r["value"]) for r in self.query("SELECT * FROM settings")}

    def set_setting(self, key: str, value: Any, actor: str = "user") -> None:
        with self.tx() as c:
            old = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, dumps(value)))
            self._event(c, "setting", None, "set", {key: json.loads(old[0])} if old else None, {key: value}, actor)

    def ui_state(self) -> dict:
        return {r["key"]: json.loads(r["value"]) for r in self.query("SELECT * FROM ui_state")}

    def set_ui_state(self, values: dict) -> None:
        with self.tx() as c:
            c.executemany("INSERT INTO ui_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", [(k, dumps(v)) for k, v in values.items()])

    def record_export(self, ch: str, kind: str, path: str, input_sha: str | None, output_sha: str | None, items: list, checks: list | dict, state: str) -> int:
        with self.tx() as c:
            xid = int(c.execute("INSERT INTO exports(ts, ch, kind, path, input_sha, output_sha, items, checks, state) VALUES(?,?,?,?,?,?,?,?,?)",
                                (now(), ch, kind, path, input_sha, output_sha, dumps(items), dumps(checks), state)).lastrowid)
            self._event(c, "export", xid, state, None, {"ch": ch, "kind": kind, "output_sha": output_sha, "items": len(items)}, "app")
            return xid

    def exports(self, ch: str | None = None) -> list[dict]:
        rows = self.query("SELECT * FROM exports " + ("WHERE ch=? " if ch else "") + "ORDER BY id DESC", (ch,) if ch else ())
        return [{**dict(r), "items": json.loads(r["items"]), "checks": json.loads(r["checks"])} for r in rows]


# ---- pure helpers ---------------------------------------------------------------------------


def _split_sql(script: str) -> list[str]:
    out, buf = [], ""
    for line in script.splitlines():
        buf += line + "\n"
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf)
            buf = ""
    if buf.strip():
        raise ValueError("unterminated SQL")
    return out


def default_final(payload: dict) -> dict:
    """The wording that would be adopted without any edit."""
    if payload["kind"] == "index":
        return {"term": payload.get("term") or {}}
    out = {"target": payload.get("target", "")}
    if payload["kind"] == "equation":
        out["tex"] = (payload.get("ext") or {}).get("tex", "")
    return out


def clean_final(payload: dict, final: dict) -> dict:
    """Merge the user's edit over the default; unknown keys and wrong types are refused."""
    base = default_final(payload)
    for k, v in final.items():
        if k == "term" and payload["kind"] == "index" and isinstance(v, dict):
            term = {**base["term"]}
            for tk, tv in v.items():
                if tk not in ("head", "reading", "en", "aliases", "parent", "see", "note"):
                    raise StoreError("bad_final", "索引語に不明な項目があります。", tk)
                if not (isinstance(tv, str) or (tk == "aliases" and isinstance(tv, list) and all(isinstance(a, str) for a in tv))):
                    raise StoreError("bad_final", "索引語の形式が正しくありません。", tk)
                term[tk] = tv
            base["term"] = term
        elif k in ("target", "tex") and k in base and isinstance(v, str):
            base[k] = v
        else:
            raise StoreError("bad_final", "訂正文の形式が正しくありません。", k)
    return base


def check_final(payload: dict, final: dict) -> None:
    """An adopted correction must be complete."""
    kind = payload["kind"]
    if kind == "index":
        if not final["term"].get("head", "").strip():
            raise StoreError("empty_head", "索引の見出し語が空です。")
        return
    target = final["target"]
    if kind in ("replace", "insert", "equation") and not target.strip():
        raise StoreError("empty_target", "訂正文が空です。文言を入れてから採用してください。")
    if kind == "replace" and target == payload.get("quote"):
        raise StoreError("no_change", "訂正文が現行訳と同じです。")
    if kind == "underline" and target:
        raise StoreError("underline_with_text", "下線の候補に訂正文が入っています。文も直す場合は、置換の候補を作ってください。")
    if kind == "delete" and target:
        raise StoreError("delete_with_text", "削除の候補に訂正文が入っています。置換にする場合は、新しい候補を作ってください。")


def index_head(item: dict) -> str:
    return (item["decision"]["final"].get("term") or {}).get("head", "").strip()


def page_of(item: dict) -> str:
    a = item["anchors"].get("marked") or item["anchors"].get("clean") or {}
    return a.get("printed") or item.get("printed") or f"#{a.get('sheet') or item.get('sheet')}{a.get('side') or item.get('side')}"


def _iou(a: list[float], b: list[float]) -> float:
    w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)


def _reading_order(i: dict) -> tuple:
    a = i["anchors"].get("marked") or i["anchors"].get("clean") or {}
    r = a.get("rect") or [0, 1e9, 1e9, 1e9]
    side = {"left": 0, "single": 0, "right": 1}
    return (a.get("sheet") or i.get("sheet") or 1e6, side.get(a.get("side") or i.get("side"), 2), r[1], r[0], i["uid"])


def _flag_duplicates(items: list[dict]) -> None:
    """Different IDs aiming at the same place: a warning for the user, never an automatic merge."""
    groups: dict[tuple, list[dict]] = {}
    for i in items:
        a = i["anchors"].get("clean") or i["anchors"].get("marked")
        if a and a.get("rect") and a["status"] in ("proposed", "verified"):
            groups.setdefault((a["document_sha"], a["sheet"], a["side"]), []).append(i)
    for rows in groups.values():
        for n, i in enumerate(rows):
            for j in rows[n + 1:]:
                if (i["kind"] == "index") != (j["kind"] == "index"):
                    continue
                ri = (i["anchors"].get("clean") or i["anchors"]["marked"])["rect"]
                rj = (j["anchors"].get("clean") or j["anchors"]["marked"])["rect"]
                if _iou(ri, rj) > 0.6:
                    i["flags"].append(f"duplicate:{j['id']}")
                    j["flags"].append(f"duplicate:{i['id']}")
