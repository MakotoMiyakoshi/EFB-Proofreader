"""Where things are. The input folders are named only in the workspace's own config.json, never in code."""

from __future__ import annotations

import json
import os
import secrets
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KINDS = {"test": ("試験", 8765), "production": ("本番", 8766), "demo": ("見本", 8767)}
FOLDERS = ("inputs", "cache", "backups", "exports", "logs", "tmp")


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_data_root() -> Path:
    """`<project>_ProofreaderData` beside the project folder, unless EFB_DATA_ROOT says otherwise."""
    env = os.environ.get("EFB_DATA_ROOT")
    root = project_root()
    return Path(env) if env else root.with_name(root.name + "_ProofreaderData")


def write_atomic(path: Path, data: bytes) -> None:
    """The old file stays until the new one is completely on disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".part", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@dataclass
class ChapterFiles:
    ch: str
    title: str
    marked: str | None = None
    clean: str | None = None
    draft: str | None = None


@dataclass
class Workspace:
    root: Path
    kind: str
    port: int
    project: str
    chapters: list[ChapterFiles] = field(default_factory=list)
    english: str | None = None
    paper: str = "Letter"

    @property
    def label(self) -> str:
        return KINDS[self.kind][0]

    @property
    def dir(self) -> Path:
        return self.root / self.kind

    @property
    def db(self) -> Path:
        return self.dir / "efb.sqlite3"

    @property
    def original(self) -> Path:
        """The workspace's own copy of the checked English text, if the user has given one."""
        return self.dir / "inputs" / "original_text.docx"

    def sub(self, name: str) -> Path:
        if name not in FOLDERS:
            raise ValueError(name)
        return self.dir / name

    def prepare(self) -> None:
        for name in FOLDERS:
            self.sub(name).mkdir(parents=True, exist_ok=True)

    def secret(self) -> bytes:
        """Key of the local session. It never leaves this folder except as the browser's cookie."""
        p = self.dir / "session.key"
        if not p.exists():
            write_atomic(p, secrets.token_hex(32).encode())
        return p.read_bytes().strip()


def load(root: str | Path | None, kind: str) -> Workspace:
    root = Path(root) if root else default_data_root()
    if kind not in KINDS:
        raise ValueError(kind)
    raw: dict[str, Any] = {}
    p = root / "config.json"
    if p.exists():
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
    if kind == "demo":
        raw = {}
    ports = raw.get("ports") or {}
    chapters = [ChapterFiles(**{k: c.get(k) for k in ("ch", "title", "marked", "clean", "draft")}) for c in raw.get("chapters", [])]
    return Workspace(root=root, kind=kind, port=int(ports.get(kind, KINDS[kind][1])), project="DEMO" if kind == "demo" else str(raw.get("project", "BOOK")),
                     chapters=chapters, english=raw.get("english"), paper=raw.get("paper", "Letter"))


def save(root: Path, chapters: list[ChapterFiles], english: str | None, project: str, paper: str = "Letter") -> Path:
    p = root / "config.json"
    old = json.loads(p.read_text(encoding="utf-8-sig")) if p.exists() else {}
    old.update(project=project, paper=paper, english=english, chapters=[c.__dict__ for c in chapters])
    write_atomic(p, json.dumps(old, ensure_ascii=False, indent=2).encode("utf-8"))
    return p
