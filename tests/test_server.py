"""The local server as a browser, a hostile page and a second window see it. No PDF work here."""

import json

from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from efb_proofreader import config, security
from efb_proofreader.server import create_app
from efb_proofreader.service import Service

from test_store import CLEAN, MARKED, anchor, payload

PORT = 8765
W = {"X-EFB": "1"}


class NoWorkers:
    class _P:
        crashes = 0

        def run(self, *a, **k):
            raise AssertionError("no worker expected")
    fast = batch = _P()

    def warm_up(self): ...
    def close(self): ...


@pytest.fixture
def env(tmp_path):
    ws = config.Workspace(tmp_path / "資料 置き場", "test", PORT, "synthetic")
    s = Service(ws, NoWorkers(), durable=False)
    s.store.ensure_chapter("ch01", "第1章", 1)
    for sha in (CLEAN, MARKED):
        s.store.add_document(sha, "x.pdf", "x", 1, 2, {"sheets": [[900, 600, 0, 0]] * 2, "kind": "vector"})
    s.store.set_source("ch01", "clean", CLEAN)
    s.store.set_source("ch01", "marked", MARKED)
    for u in s.store.import_items("a", "f" * 64, [payload("X01"), payload("X02")])["uids"]:
        s.store.put_located(u, [anchor("clean", CLEAN), anchor("marked", MARKED)])
    app = create_app(s)
    c = TestClient(app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
    yield s, app, c
    s.store.close()


def sign_in(s, c):
    r = c.get("/launch", params={"code": security.launch_code(s.ws.secret())})
    assert r.status_code == 303 and "httponly" in r.headers["set-cookie"].lower() and "samesite=strict" in r.headers["set-cookie"].lower()
    return c


def test_nothing_is_readable_without_the_start_icon(env):
    s, _, c = env
    assert c.get("/api/state").status_code == 401 and c.get("/").status_code == 401 and c.get("/static/js/main.js").status_code == 401
    assert c.get("/launch", params={"code": "1.abc"}).status_code == 401
    assert c.get("/launch", params={"code": security.launch_code(s.ws.secret(), 1000)}).status_code == 401
    c.cookies.set("efb_test", "0" * 64)
    assert c.get("/api/state").status_code == 401


def test_other_sites_and_rebinding_are_refused(env):
    s, _, c = env
    sign_in(s, c)
    assert c.get("/api/state").status_code == 200
    assert c.get("/api/state", headers={"Host": "evil.example:8765"}).status_code == 421
    assert c.get("/api/state", headers={"Origin": "http://evil.example"}).status_code == 403
    assert c.get("/api/state", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/api/undo", json={}).status_code == 403
    assert c.post("/api/undo", json={}, headers={**W, "Origin": "null"}).status_code == 403
    assert c.request("DELETE", "/api/items/1", headers=W).status_code == 403


def test_answers_forbid_outside_content(env):
    s, _, c = env
    h = sign_in(s, c).get("/api/state").headers
    assert "default-src 'none'" in h["content-security-policy"] and "http" not in h["content-security-policy"] and h["cache-control"] == "no-store" and h["x-content-type-options"] == "nosniff"


def test_paths_cannot_leave_the_workspace(env):
    s, _, c = env
    sign_in(s, c)
    for p in ("/static/../store.py", "/static/%2e%2e/store.py", "/static/..%5cstore.py", f"/api/doc/{'e' * 64}/sheet/1/image", "/api/doc/..%2f..%2fx/sheet/1/image", f"/api/doc/{CLEAN}/sheet/99/image",
              "/api/exports/1/file"):
        assert c.get(p).status_code in (400, 404), p


def test_changes_by_claude_are_marked_and_stop_where_the_user_has_worked(env):
    s, _, c = env
    sign_in(s, c)
    n = len(s.store.items("ch01"))
    gone = s.store.import_items("w.jsonl", "9" * 64, [{**json.loads(s.store.query("SELECT payload FROM items WHERE uid=1")[0]["payload"]), "id": "W01"}])["uids"][0]
    assert c.post(f"/api/items/{gone}/withdraw", json={"reason": "誤り", "by": "claude"}, headers=W).status_code == 200
    assert len(s.store.items("ch01")) == n and s.store.history("item", gone)[-1]["actor"] == "claude"
    c.post("/api/items/1/decision", json={"action": "hold", "revision": 0}, headers=W)
    c.post("/api/items/1/decision", json={"action": "reset", "revision": 1}, headers=W)
    r = c.post("/api/items/1/withdraw", json={"reason": "誤り", "by": "claude"}, headers=W)
    assert r.status_code == 409 and r.json()["error"]["code"] == "touched" and len(s.store.items("ch01")) == n
    said = {"action": "reject", "revision": 0, "by": "claude"}
    assert c.post("/api/items/2/decision", json=said, headers=W).json()["error"]["code"] == "no_answer"
    assert c.post("/api/items/2/decision", json={**said, "note": "一覧表での本人の回答"}, headers=W).json()["item"]["decision"]["status"] == "rejected"
    e = s.store.history("item", 2)[-1]
    assert (e["actor"], e["note"]) == ("claude", "一覧表での本人の回答")


def test_decide_conflict_and_undo_over_http(env):
    s, _, c = env
    sign_in(s, c)
    a = c.post("/api/items/1/decision", json={"action": "accept", "revision": 0, "seen": {"anchor_revision": 1}}, headers=W)
    assert a.status_code == 200 and a.json()["item"]["exportable"]
    b = c.post("/api/items/1/decision", json={"action": "edit", "revision": 0, "final": {"target": "別案"}}, headers=W)
    d = b.json()["error"]
    assert b.status_code == 409 and d["code"] == "revision_conflict" and d["detail"]["current"]["decision"]["status"] == "accepted" and d["detail"]["attempt"]["final"]["target"] == "別案"
    assert c.post("/api/undo", json={}, headers=W).json()["item"]["decision"]["status"] == "pending"
    assert c.post("/api/undo", json={}, headers=W).status_code == 404


@pytest.mark.parametrize("bad", [b"{", b"[]", b'{"action":"accept"}', b'{"action":"accept","revision":"0"}', b'{"action":"burn","revision":0}', b"\xff\xfe", b'{"action":"accept","revision":1.5}'])
def test_malformed_requests_change_nothing(env, bad):
    s, _, c = env
    sign_in(s, c)
    r = c.post("/api/items/1/decision", content=bad, headers={**W, "Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["error"]["message"] and s.store.item(1)["decision"]["revision"] == 0


def test_markup_in_candidates_is_returned_as_data(env):
    s, _, c = env
    sign_in(s, c)
    evil = payload("X03", target="<img src=x onerror=alert(1)>")
    r = c.post("/api/import/preview?name=..%2F..%2Fa.jsonl", content=json.dumps(evil).encode(), headers=W).json()
    assert r["counts"]["new"] == 1 and r["name"] == "a.jsonl"
    assert c.post("/api/import/commit", json={"token": "nonsense"}, headers=W).status_code == 409


def test_a_save_that_fails_is_reported_as_failed(env):
    import sqlite3
    s, _, c = env
    sign_in(s, c)
    s.store._conn.execute("PRAGMA busy_timeout=50")
    other = sqlite3.connect(s.ws.db, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    r = c.post("/api/items/2/decision", json={"action": "accept", "revision": 0}, headers=W)
    other.execute("ROLLBACK")
    other.close()
    assert r.status_code == 503 and r.json()["error"]["code"] == "db_locked"
    assert c.get("/api/chapters/ch01/items").json()["items"][1]["decision"]["status"] == "pending"


def test_errors_do_not_leak_wording(env, monkeypatch):
    s, _, c = env
    sign_in(s, c)

    def boom():
        raise RuntimeError("SECRET-WORDING")
    monkeypatch.setattr(s, "state", boom)
    # the route holds the original bound method, therefore provoke it one level lower
    monkeypatch.setattr(s.store, "chapters", boom)
    r = c.get("/api/state")
    assert r.status_code == 500 and "SECRET" not in r.text
    assert "SECRET" not in s.log.path.read_text(encoding="utf-8")


def test_state_position_and_settings(env):
    s, _, c = env
    sign_in(s, c)
    c.post("/api/position", json={"ch": "ch01", "item": 2, "junk": 1}, headers=W)
    st = c.get("/api/state").json()
    assert st["position"]["item"] == 2 and "junk" not in st["position"] and st["workspace"]["kind"] == "test" and st["chapters"][0]["counts"]["items"]["pending"] == 2
    assert c.post("/api/settings", json={"evil": 1}, headers=W).status_code == 400
    assert c.get("/api/chapters/nope").status_code == 404


def test_a_test_workspace_never_makes_a_return_version(env):
    s, _, c = env
    sign_in(s, c)
    r = c.post("/api/exports", json={"ch": "ch01", "kinds": ["pdf"], "purpose": "candidate"}, headers=W)
    assert r.status_code == 409 and any(b["code"] == "test" for b in r.json()["error"]["detail"]["blockers"])


def test_many_marks_change_at_once(env):
    s, _, c = env
    sign_in(s, c)
    uids = [s.store.add_note("ch01", MARKED, 1, "left", "1", [10 * i, 10, 10 * i + 5, 20])["uid"] for i in range(3)]
    url, ask = "/api/chapters/ch01/notes/status", {"request": "request-1", "status": "rejected", "notes": [[u, 0] for u in uids[:2]] + [[uids[2], 7]]}
    r = c.post(url, json=ask, headers=W).json()
    assert [n["status"] for n in r["notes"]] == ["rejected"] * 2 and r["left"] == 1  # the third had another revision
    assert c.post(url, json=ask, headers=W).json() == r  # sent again because the answer was lost
    assert [b["reason"] for b in c.get("/api/backups").json()["backups"]].count("sift") == 1
    assert len(c.post("/api/undo", json={"request": "request-2"}, headers=W).json()["notes"]) == 2
    assert c.post(url, json={**ask, "request": "request-3"}, headers=W).status_code == 409  # nothing left as it was
    for bad in ({"status": "agreed", "request": "request-4", "notes": [[uids[0], 2]]}, {**ask, "notes": []}, {**ask, "notes": [[1]]}, {**ask, "notes": [["x", 1]]}):
        assert c.post(url, json=bad, headers=W).status_code == 400


def test_confirming_an_uncertain_place_leaves_the_item_accepted(env):
    s, app, c = env
    sign_in(s, c)
    s.store.put_located(1, [anchor("clean", CLEAN), anchor("marked", MARKED, "ambiguous")])
    it = c.post("/api/items/1/decision", json={"action": "accept", "revision": 0}, headers=W).json()["item"]
    assert it["decision"]["status"] == "accepted" and it["blocked"] == ["position"]
    r = c.post("/api/items/1/anchor", json={"revision": it["decision"]["revision"], "confirm": True}, headers=W)
    assert r.status_code == 200, r.text
    it = r.json()["item"]
    assert it["decision"]["status"] == "accepted" and it["position"] == "verified" and it["exportable"] and not it["blocked"]


def test_a_place_given_by_the_assistant_is_only_a_proposal(env):
    s, app, c = env
    sign_in(s, c)
    s.context = lambda ch: {}
    s.workers = SimpleNamespace(fast=SimpleNamespace(run=lambda *a, **k: {"anchors": [anchor("marked", MARKED, "verified")]}))
    place = {"by": "claude", "revision": 0, "doc": MARKED, "sheet": 1, "side": "left", "rect": [1, 1, 5, 5]}
    it = c.post("/api/items/1/anchor", json=place, headers=W).json()["item"]
    assert it["anchors"]["marked"]["status"] == "proposed" and it["decision"] == {**it["decision"], "status": "pending", "revision": 0}
    assert c.post("/api/items/1/anchor", json={"by": "claude", "revision": 0, "confirm": True}, headers=W).status_code == 409
    c.post("/api/items/1/decision", json={"action": "accept", "revision": 0}, headers=W)
    assert c.post("/api/items/1/anchor", json={**place, "revision": 1}, headers=W).status_code == 409  # the user has judged it


def test_index_terms_are_accepted_apart_from_corrections(env):
    s, app, c = env
    sign_in(s, c)
    u, = s.store.import_items("b", "e" * 64, [payload("X03", kind="index", target=None, term={"head": "見出し", "reading": "みだし"})])["uids"]
    s.store.put_located(u, [anchor("clean", CLEAN), anchor("marked", MARKED)])
    p = c.get("/api/chapters/ch01/bulk").json()
    assert [r["uid"] for r in p["ready"]] == [1, 2] and [r["uid"] for r in p["index"]] == [u] and not p["single"]
    s.backup = lambda *a, **k: None
    assert c.post("/api/chapters/ch01/bulk", json={"items": p["ready"]}, headers=W).json() == {"accepted": 2, "left": 0}
    assert s.store.item(u)["decision"]["status"] == "pending"
    assert c.post("/api/chapters/ch01/bulk", json={"items": p["index"]}, headers=W).json() == {"accepted": 1, "left": 0}


def test_answers_of_another_screen_come_in_once_and_never_over_the_users_own(env):
    s, _, c = env
    sign_in(s, c)
    s.store.import_items("b", "e" * 64, [payload("X03"), payload("X04"), payload("X05"), payload("X06")])
    s.store.decide(3, "reject", 0)
    rows = [{"id": "X01", "status": "accepted", "proposal": "新しい語"}, {"id": "X02", "status": "modified", "final": "直した語", "comment": "語順"}, {"id": "X03", "status": "accepted"},
            {"id": "X04", "status": "rejected"}, {"id": "X05", "status": "accepted", "proposal": "前の案"}, {"id": "X06", "status": "pending"}, {"id": "X99", "status": "accepted"},
            {"id": "X04", "status": "accepted"}, {"id": "X06b", "status": "?"}, 7]
    body = json.dumps({"chapter": "ch01", "answers": rows}).encode()
    p = c.post("/api/import/preview?name=a.json", content=body, headers=W).json()
    n = p["counts"]
    assert p["answers"] and (n["accept"], n["reject"], n["modified"], n["pending"], n["unplaced"], n["left"]) == (2, 1, 1, 1, 0, 6)
    assert s.store.item(1)["decision"]["status"] == "pending"  # looking changes nothing
    s.store.decide(4, "hold", 0)  # the user is quicker than the button
    r = c.post("/api/import/commit", json={"token": p["token"]}, headers=W).json()
    assert r["answers"] == 2
    one, two = s.store.item(1), s.store.item(2)
    assert one["decision"]["status"] == two["decision"]["status"] == "accepted" and two["decision"]["final"]["target"] == "直した語" and one["position"] == "verified"
    assert [s.store.item(u)["decision"]["status"] for u in (3, 4, 5, 6)] == ["rejected", "held", "pending", "pending"]
    assert any("a.json" in (e["note"] or "") and "語順" in e["note"] for e in s.store.history("item", 2))
    again = c.post("/api/import/preview?name=a.json", content=body, headers=W).json()["counts"]
    assert (again["accept"], again["reject"], again["same"]) == (0, 0, 2)
    assert c.post("/api/import/preview?name=a.json", content=json.dumps({"chapter": "ch77", "answers": []}).encode(), headers=W).status_code == 400
