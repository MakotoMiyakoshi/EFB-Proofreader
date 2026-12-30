"""Answers given on another decision screen, brought in as decisions. Reading and planning only; the store applies them.

The file is one JSON object: {"chapter": "ch03", "answers": [{"id": "T03-001", "status": "accepted", "proposal": "…", "final": "…", "comment": "…"}]}.
`status` is accepted, modified (accepted with the wording in `final`), rejected, held or pending. `proposal` is the wording that was on
that screen; when it is given and differs from the stored candidate, the answer was about something else and is left out.
"""
from __future__ import annotations

import json
from typing import Any

ACTION = {"accepted": "accept", "modified": "accept", "rejected": "reject", "held": "hold"}
AFTER = {"accept": "accepted", "reject": "rejected", "hold": "held"}
LIMIT = 20_000


def read(data: bytes) -> dict | None:
    """The answers in a file, or None when it is something else (a list of candidates, for example)."""
    try:
        d = json.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return None
    return d if isinstance(d, dict) and isinstance(d.get("answers"), list) else None


def plan(d: dict, items: list[dict], ready: dict[int, int]) -> dict:
    """What each answer would do. `ready`: uid -> anchor revision of the items whose place needs no closer look."""
    known = {i["id"]: i for i in items}
    apply: list[dict] = []
    left: list[dict] = []
    same = pending = 0
    seen: set[str] = set()
    for a in d["answers"][:LIMIT]:
        def leave(why: str, a: Any = a) -> None:
            left.append({"id": str(a.get("id", ""))[:80] if isinstance(a, dict) else "", "message": why})
        if not isinstance(a, dict) or not isinstance(a.get("id"), str):
            leave("IDがありません。")
            continue
        if any(a.get(k) is not None and not isinstance(a[k], str) for k in ("status", "final", "proposal", "comment")):
            leave("書き方が正しくありません。")
            continue
        if a["id"] in seen:
            leave("同じIDの答えが2つあります。先の答えを使います。")
            continue
        seen.add(a["id"])
        status = a.get("status") or "pending"
        if status == "pending":
            pending += 1
            continue
        i = known.get(a["id"])
        action = ACTION.get(status)
        if action is None:
            leave(f"「{status[:20]}」という答えは読めません。")
            continue
        if i is None:
            leave("この章に、このIDの候補はありません。")
            continue
        if a.get("proposal") is not None and a["proposal"] != (i.get("target") or ""):
            leave("判定したときの訂正案と、いまの候補の訂正案が違います。")
            continue
        final = None
        if status == "modified":
            if not (a.get("final") or "").strip():
                leave("直した文言がありません。")
                continue
            if i["kind"] in ("index", "equation"):
                leave("索引と数式の直しは、紙面の画面で入れてください。")
                continue
            final = {"target": a["final"]}
        now = i["decision"]
        wording = final["target"] if final else (i.get("target") or "")
        if now["status"] == AFTER[action] and (action != "accept" or i["kind"] in ("index", "equation") or now["final"].get("target", "") == wording):
            same += 1
            continue
        if now["status"] != "pending" or now["edited"]:
            leave("ここですでに判定したか、直した候補です。いまの内容を残します。")
            continue
        apply.append({"uid": i["uid"], "id": i["id"], "action": action, "final": final, "revision": now["revision"], "anchor_revision": ready.get(i["uid"]),
                      "comment": (a.get("comment") or "")[:500]})
    n = {k: sum(x["action"] == k for x in apply) for k in ("accept", "reject", "hold")}
    n.update(modified=sum(x["final"] is not None for x in apply), same=same, pending=pending, left=len(left),
             unplaced=sum(x["action"] == "accept" and x["anchor_revision"] is None for x in apply))
    return {"apply": apply, "left": left, "counts": n}
