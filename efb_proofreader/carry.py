"""Takes the user's own items from one workspace to another, once, without touching the first one."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

from .store import Store, StoreError

_ACTION = {"accepted": "accept", "rejected": "reject", "held": "hold"}


def _copy(db: Path, folder: Path) -> Path:
    """A consistent copy; the original is only read."""
    out = folder / "source.sqlite3"
    src = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(out)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return out


def _same(a: dict, b: dict) -> bool:
    place = lambda i: {d: {k: v for k, v in x.items() if k not in ("revision", "evidence")} if x else None for d, x in i["anchors"].items()}  # noqa: E731
    keys = ("id", "chapter", "kind", "origin", "priority", "printed", "sheet", "side", "quote", "before", "after", "edge", "target", "reason", "term", "english")
    return (all(a[k] == b[k] for k in keys) and all(a["decision"][k] == b["decision"][k] for k in ("status", "final", "route", "edited"))
            and place(a) == place(b) and a["exportable"] == b["exportable"])


def carry(source_db: Path, source_kind: str, target: Store) -> dict:
    """Copies every current item the user made, with wording, place and decision. Items already there are left alone."""
    with tempfile.TemporaryDirectory(prefix="efb-carry-") as tmp:
        src = Store(_copy(source_db, Path(tmp)), source_kind)
        try:
            report: dict = {"carried": [], "present": [], "different": [], "notes_not_carried": 0}
            chapters = [c["ch"] for c in src.chapters()]
            wanted = {ch: [i for i in src.items(ch) if i["origin"] == "user"] for ch in chapters}
            for ch, items in wanted.items():
                if items and src.sources(ch) != target.sources(ch):
                    raise StoreError("other_files", f"{ch}の入力ファイルが、移す元と先で違います。移さずに止めました。", None, 409)
            for ch, items in wanted.items():
                report["notes_not_carried"] += sum(n["origin"] == "user" or n["revision"] > 0 for n in src.notes(ch))
                have = {i["id"] for i in target.items(ch)}
                for i in sorted(items, key=lambda x: x["uid"]):
                    if i["id"] in have:
                        report["present"].append(i["id"])
                        continue
                    row = src.one("SELECT payload FROM items WHERE uid=?", (i["uid"],))
                    anchors = [a for a in i["anchors"].values() if a]
                    uid = target.create_item(json.loads(row["payload"]), anchors, actor="carry", request=f"carry:{source_kind}:{i['id']}")
                    d = i["decision"]
                    action = _ACTION.get(d["status"]) or ("edit" if d["edited"] else None)
                    if action:
                        target.decide(uid, action, 0, final=d["final"], route=d["route"], actor="carry", note=f"{source_kind}: {i['id']}")
                    report["carried" if _same(i, target.item(uid)) else "different"].append(i["id"])
            return report
        finally:
            src.close()
