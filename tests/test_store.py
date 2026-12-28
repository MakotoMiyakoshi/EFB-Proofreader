"""The record of decisions: atomic, append-only, conflict-aware. Synthetic data only."""

import json
import sqlite3
import threading

import pytest

from efb_proofreader.store import Store, StoreError

CLEAN, MARKED, CLEAN2 = "c" * 64, "a" * 64, "d" * 64


def payload(i="X01", kind="replace", **kw):
    p = {"schema": 1, "id": i, "project": "synthetic", "chapter": "ch01", "source": "synthetic", "document": CLEAN, "kind": kind, "printed": "10", "sheet": 1, "side": "left",
         "english": "", "english_sheet": None, "locator": "", "quote": "古い語", "before": "", "after": "", "target": "新しい語", "reason": "", "priority": "B", "edge": None, "term": None}
    p.update(kw)
    return p


def anchor(doc, sha, status="proposed", **kw):
    return {"doc": doc, "document_sha": sha, "sheet": 1, "side": "left", "printed": "10", "quads": [[0, 0, 9, 0, 0, 9, 9, 9]], "rect": [0, 0, 9, 9], "method": "text", "status": status, **kw}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "日本語 フォルダ" / "efb.sqlite3", "test", durable=False)
    s.ensure_chapter("ch01", "第1章", 1)
    for sha, name in ((CLEAN, "clean.pdf"), (MARKED, "marked.pdf"), (CLEAN2, "clean2.pdf")):
        s.add_document(sha, name, name, 1, 2, {})
    s.set_source("ch01", "clean", CLEAN)
    s.set_source("ch01", "marked", MARKED)
    yield s
    s.close()


def add(store, *ps, located=True):
    uids = store.import_items("a.jsonl", "f" * 64, list(ps))["uids"]
    if located:
        for u in uids:
            store.put_located(u, [anchor("clean", CLEAN), anchor("marked", MARKED)])
    return uids


def test_accept_needs_no_extra_step_but_exports_only_a_verified_place(store):
    uid, = add(store, payload())
    it = store.item(uid)
    assert it["decision"]["status"] == "pending" and it["position"] == "proposed" and not it["exportable"]
    it = store.decide(uid, "accept", 0)
    assert it["decision"]["status"] == "accepted" and not it["exportable"] and it["blocked"] == ["position"]
    store.decide(uid, "reset", 1)
    it = store.decide(uid, "accept", 2, seen={"anchor_revision": store.item(uid)["anchors"]["marked"]["revision"]})
    assert it["exportable"] and it["position"] == "verified"


def test_route_word_does_not_need_a_place(store):
    uid, = add(store, payload(), located=False)
    assert store.decide(uid, "accept", 0, route="word")["exportable"]


def test_edit_of_accepted_item_reopens_it(store):
    uid, = add(store, payload())
    store.decide(uid, "accept", 0)
    it = store.decide(uid, "edit", 1, final={"target": "別の語"})
    assert (it["decision"]["status"], it["decision"]["needs_recheck"], it["decision"]["edited"]) == ("pending", True, True)
    assert it["target"] == "新しい語"
    it = store.decide(uid, "accept", 2)
    assert it["decision"]["final"]["target"] == "別の語" and not it["decision"]["needs_recheck"]


@pytest.mark.parametrize("kind,final,code", [
    ("replace", {"target": " "}, "empty_target"), ("replace", {"target": "古い語"}, "no_change"), ("delete", {"target": "x"}, "delete_with_text"),
    ("replace", {"nonsense": "x"}, "bad_final"), ("replace", {"target": 5}, "bad_final")])
def test_incomplete_wording_is_refused_and_nothing_changes(store, kind, final, code):
    uid, = add(store, payload(kind=kind, target="" if kind == "delete" else "新しい語"))
    with pytest.raises(StoreError) as e:
        store.decide(uid, "accept", 0, final=final)
    assert e.value.code == code and store.item(uid)["decision"]["revision"] == 0


def test_second_window_gets_a_conflict_and_both_versions_survive(store):
    uid, = add(store, payload())
    store.decide(uid, "edit", 0, final={"target": "画面A"})
    with pytest.raises(StoreError) as e:
        store.decide(uid, "edit", 0, final={"target": "画面B"})
    assert e.value.code == "revision_conflict" and e.value.http == 409
    assert store.item(uid)["decision"]["final"]["target"] == "画面A"
    lost = [h for h in store.history("item", uid) if h["action"] == "conflict"]
    assert lost[0]["after"]["attempt"]["final"] == {"target": "画面B"}


def test_undo_restores_state_and_can_be_repeated(store):
    a, b = add(store, payload("X01"), payload("X02"))
    store.decide(a, "accept", 0, seen={"anchor_revision": 1})
    store.decide(b, "reject", 0)
    assert store.undo()["uid"] == b and store.item(b)["decision"]["status"] == "pending"
    assert store.undo()["uid"] == a
    it = store.item(a)
    assert it["decision"]["status"] == "pending" and it["position"] == "proposed"
    with pytest.raises(StoreError):
        store.undo()


def test_undo_refuses_when_the_item_changed_since(store):
    uid, = add(store, payload())
    store.decide(uid, "hold", 0)
    first = store.history("item", uid)[-1]["id"]
    store.decide(uid, "accept", 1)
    with pytest.raises(StoreError) as e:
        store.undo(first)
    assert e.value.code == "changed_since"


def test_reimport_is_idempotent_and_changes_become_conflicts(store):
    uid, = add(store, payload())
    store.decide(uid, "reject", 0)
    r = store.import_items("a.jsonl", "f" * 64, [payload()])
    assert (r["added"], r["same"], r["conflicts"]) == (0, 1, 0)
    changed = payload(target="さらに別")
    r = store.import_items("b.jsonl", "e" * 64, [changed])
    assert r["conflicts"] == 1 and store.item(uid)["target"] == "新しい語" and store.item(uid)["decision"]["status"] == "rejected"
    assert store.import_items("b.jsonl", "e" * 64, [changed])["conflicts"] == 0
    new = store.resolve_conflict(store.open_conflicts("ch01")[0]["id"], True)
    items = store.items("ch01")
    assert [i["uid"] for i in items] == [new] and items[0]["decision"]["status"] == "pending"
    assert store.import_items("b.jsonl", "e" * 64, [changed, payload()])["same"] == 2
    assert [e["action"] for e in store.history("item", new)] == ["supersede"]


def test_import_is_all_or_nothing(store):
    bad = payload("X09")
    bad["priority"] = "Z"
    with pytest.raises(StoreError):
        store.import_items("a.jsonl", "f" * 64, [payload("X08"), bad])
    assert store.items("ch01") == []


def test_replacing_the_proof_file_blocks_older_decisions(store):
    uid, = add(store, payload())
    store.decide(uid, "accept", 0, seen={"anchor_revision": 1})
    assert store.item(uid)["exportable"]
    store.set_source("ch01", "clean", CLEAN2)
    it = store.item(uid)
    assert not it["exportable"] and "version" in it["blocked"] and "other_version" in it["flags"] and it["decision"]["needs_recheck"]
    with pytest.raises(StoreError) as e:
        store.decide(uid, "accept", 1)
    assert e.value.code == "other_version"
    store.set_source("ch01", "clean", CLEAN)
    assert store.item(uid)["exportable"]


def test_history_cannot_be_rewritten_even_with_plain_sql(store):
    uid, = add(store, payload())
    store.decide(uid, "accept", 0)
    raw = sqlite3.connect(store.path)
    for sql in ("UPDATE events SET action='x'", "DELETE FROM events", "UPDATE items SET payload='{}'", "DELETE FROM items"):
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(sql)
    raw.close()


def test_failed_commit_leaves_the_old_state(store):
    uid, = add(store, payload())
    other = sqlite3.connect(store.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    store._conn.execute("PRAGMA busy_timeout=50")
    with pytest.raises(StoreError) as e:
        store.decide(uid, "accept", 0)
    other.execute("ROLLBACK")
    other.close()
    assert e.value.code == "db_locked" and store.item(uid)["decision"]["status"] == "pending"
    assert store.decide(uid, "accept", 0)["decision"]["status"] == "accepted"


def test_parallel_writers_lose_nothing(store):
    uids = add(store, *[payload(f"P{n:02d}") for n in range(24)])
    errors = []

    def work(part):
        for u in part:
            try:
                store.decide(u, "accept", 0)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

    ts = [threading.Thread(target=work, args=(uids[k::4],)) for k in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors and store.counts("ch01")["items"]["accepted"] == 24


def test_reopen_keeps_everything_and_refuses_the_wrong_workspace(store):
    uid, = add(store, payload())
    store.decide(uid, "hold", 0)
    path = store.path
    store.close()
    again = Store(path, "test")
    assert again.item(uid)["decision"]["status"] == "held"
    again.close()
    with pytest.raises(StoreError) as e:
        Store(path, "production")
    assert e.value.code == "wrong_workspace"


def test_foreign_and_damaged_files_are_refused(tmp_path):
    p = tmp_path / "x.sqlite3"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE t(a)")
    c.commit()
    c.close()
    with pytest.raises(StoreError):
        Store(p)
    q = tmp_path / "y.sqlite3"
    q.write_bytes(b"not a database" * 100)
    with pytest.raises(StoreError) as e:
        Store(q)
    assert e.value.code == "db_corrupt" and q.read_bytes().startswith(b"not a database")


def test_marks_keep_the_users_work_when_detected_again(store):
    m = lambda r, **k: {"origin": "ink", "sheet": 1, "side": "left", "rect": r, "colour": "red", **k}  # noqa: E731
    store.put_marks("ch01", MARKED, [m([0, 0, 10, 10]), m([50, 50, 60, 60])])
    a, b = store.notes("ch01")
    store.set_note(a["uid"], 0, status="needs_reply", transcription="読み")
    assert store.put_marks("ch01", MARKED, [m([1, 1, 11, 11]), m([200, 200, 210, 210])]) == {"added": 1, "kept": 1, "hidden": 1}
    assert store.put_marks("ch01", MARKED, [{**m([5, 5, 9, 9]), "sheet": 2}], {2}) == {"added": 1, "kept": 0, "hidden": 0}  # sheet 1 was not looked at
    notes = store.notes("ch01")
    assert notes[0]["uid"] == a["uid"] and notes[0]["transcription"] == "読み" and notes[0]["rect"] == [0, 0, 10, 10] and b["uid"] not in [n["uid"] for n in notes]
    with pytest.raises(StoreError):
        store.set_note(a["uid"], 1, status="replied")
    store.set_note(a["uid"], 1, status="replied", reply="承知しました")
    assert store.undo()["note"]["status"] == "needs_reply"


def test_another_partner_drops_the_measurements_of_the_former_one(store):
    store.set_sheet_pair(MARKED, CLEAN, 1, 1)
    with store.tx() as c:
        c.execute("UPDATE sheet_maps SET metrics='{\"ok\": true}'")
    store.set_sheet_pair(MARKED, CLEAN, 1, 1)
    assert store.sheet_maps(MARKED, CLEAN)[1]["metrics"]["ok"]
    store.set_sheet_pair(MARKED, CLEAN, 1, 2)
    assert store.sheet_maps(MARKED, CLEAN)[1]["metrics"] == {}


def test_created_ids_are_unique_and_counts_add_up(store):
    ids = [store.item(store.create_item(payload("", source="user"), [anchor("clean", CLEAN), anchor("marked", MARKED, "verified")], accept=True))["id"] for _ in range(3)]
    assert ids == ["ch01-M001", "ch01-M002", "ch01-M003"]
    for head in ("電場", "電場", "電位"):
        store.create_item(payload("", "index", source="user", target="", term={"head": head, "reading": "", "en": ""}),
                          [anchor("clean", CLEAN), anchor("marked", MARKED, "verified")], accept=True)
    c = store.counts("ch01")
    assert c["items"]["accepted"] == 3 and c["index"]["marks"] == 3 and c["index"]["accepted"] == 2 and c["exportable"] == 6
    assert any(f.startswith("duplicate:") for f in store.items("ch01")[0]["flags"])


def test_moving_a_place_reopens_and_undo_puts_it_back(store):
    uid, = add(store, payload())
    store.decide(uid, "accept", 0, seen={"anchor_revision": 1})
    it = store.set_anchor(uid, [anchor("marked", MARKED, "verified", method="manual", rect=[5, 5, 20, 20])], 1)
    assert it["decision"]["status"] == "pending" and it["anchors"]["marked"]["rect"] == [5, 5, 20, 20]
    store.put_located(uid, [anchor("marked", MARKED)])
    assert store.item(uid)["anchors"]["marked"]["rect"] == [5, 5, 20, 20]
    it = store.undo()["item"]
    assert it["decision"]["status"] == "accepted" and it["anchors"]["marked"]["rect"] == [0, 0, 9, 9] and it["exportable"]


def test_confirming_a_place_keeps_the_acceptance(store):
    uid, = add(store, payload())
    store.set_anchor(uid, [anchor("marked", MARKED, "ambiguous")], 0)
    store.decide(uid, "accept", 1, seen={"anchor_revision": 2})
    before = store.item(uid)
    assert before["decision"]["status"] == "accepted" and before["blocked"] == ["position"]
    it = store.set_anchor(uid, [{**before["anchors"]["marked"], "status": "verified"}], before["decision"]["revision"], confirmed=True)
    assert it["decision"]["status"] == "accepted" and not it["decision"]["needs_recheck"] and it["exportable"]
    it = store.undo()["item"]
    assert it["decision"]["status"] == "accepted" and it["blocked"] == ["position"]


def test_snapshot_is_a_complete_database(store, tmp_path):
    uid, = add(store, payload())
    store.decide(uid, "accept", 0)
    store.snapshot_to(tmp_path / "copy.sqlite3")
    c = Store(tmp_path / "copy.sqlite3", "test")
    assert c.item(uid)["decision"]["status"] == "accepted"
    assert json.dumps(c.history("item", uid)) == json.dumps(store.history("item", uid))
    c.close()


def _old_record(path):
    """Turn a record into one of version 1, whose tables know neither rejected marks nor underlining."""
    import sqlite3
    c = sqlite3.connect(path, isolation_level=None)
    c.execute("PRAGMA foreign_keys=OFF")
    for t in ("notes", "items"):
        sql, rest = c.execute("SELECT sql FROM sqlite_schema WHERE name=?", (t,)).fetchone()[0], [r[0] for r in c.execute("SELECT sql FROM sqlite_schema WHERE tbl_name=? AND type<>'table' AND sql IS NOT NULL", (t,))]
        c.execute(sql.replace(f'"{t}"', t).replace(f"TABLE {t}", f"TABLE {t}_old", 1).replace(", 'rejected'))", "))").replace("'underline', ", ""))
        c.execute(f"INSERT INTO {t}_old SELECT * FROM {t}")
        c.execute(f"DROP TABLE {t}")
        c.execute(f"ALTER TABLE {t}_old RENAME TO {t}")
        for s in rest:
            c.execute(s)
    c.execute("UPDATE meta SET value='1' WHERE key='schema'")
    c.execute("PRAGMA user_version=1")
    c.close()


def _store_with_notes(path, n=4):
    s = Store(path, "test", durable=False)
    s.ensure_chapter("ch01", "第1章", 1)
    s.add_document(MARKED, "m.pdf", "m.pdf", 1, 3, {})
    s.set_source("ch01", "marked", MARKED)
    return s, [s.add_note("ch01", MARKED, 1, "left", "1", [10 * i, 10, 10 * i + 5, 20])["uid"] for i in range(n)]


def test_record_of_version_1_is_upgraded_and_keeps_everything(tmp_path):
    p = tmp_path / "efb.sqlite3"
    s, uids = _store_with_notes(p)
    s.set_note(uids[1], 0, "agreed", "書き起こし", "返信")
    s.add_document(CLEAN, "c.pdf", "c.pdf", 1, 3, {})
    s.set_source("ch01", "clean", CLEAN)
    uid = s.import_items("a", "f" * 64, [payload("X01")])["uids"][0]
    s.decide(uid, "hold", 0)
    before, items, events = s.notes("ch01"), s.items("ch01"), s.one("SELECT count(*) FROM events")[0]
    parts = sorted(r[0] for r in s.query("SELECT name FROM sqlite_schema WHERE sql IS NOT NULL"))
    s.close()
    _old_record(p)
    c = sqlite3.connect(p)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE notes SET status='rejected'")
    c.close()
    s = Store(p, "test", durable=False)
    assert s.items("ch01") == items and sorted(r[0] for r in s.query("SELECT name FROM sqlite_schema WHERE sql IS NOT NULL")) == parts
    with pytest.raises(StoreError):
        s.query("DELETE FROM items")  # the guards are back
    s.import_items("b", "e" * 64, [payload("X02", "underline", target="")])
    assert s.notes("ch01") == before and s.one("SELECT count(*) FROM events")[0] > events
    assert s.one("PRAGMA user_version")[0] == 3 and len(list(tmp_path.glob("efb.schema1-*.sqlite3"))) == 1
    assert s.set_note(uids[0], 0, "rejected", None, None)["status"] == "rejected"
    s.close()
    Store(p, "test", durable=False).close()
    assert len(list(tmp_path.glob("efb.schema1-*.sqlite3"))) == 1  # only once


def test_many_marks_are_rejected_and_come_back_in_one_step(tmp_path):
    s, uids = _store_with_notes(tmp_path / "efb.sqlite3")
    s.set_note(uids[3], 0, "agreed", None, None)
    assert s.set_notes([(u, 0) for u in uids], "rejected", "request-1") == uids[:3]  # the last one has changed since
    assert s.set_notes([(u, 0) for u in uids], "rejected", "request-1") == uids[:3]  # the same request again does nothing more
    n = s.counts("ch01")["notes"]
    assert (n["total"], n["open"], n["agreed"], n["rejected"]) == (1, 0, 1, 3)
    s.set_note(uids[0], 1, "open", None, None)
    s.undo()  # that one step
    r = s.undo(request="request-2")
    assert [x["uid"] for x in r["notes"]] == uids[1:3] and all(x["status"] == "open" for x in r["notes"])
    assert s.note(uids[0])["status"] == "rejected"  # touched since: left alone
    assert [x["uid"] for x in s.undo(request="request-2")["notes"]] == uids[1:3]  # the answer was lost: nothing is undone twice
    assert s.note(uids[3])["status"] == "agreed"
    s.close()


def test_withdrawn_candidate_leaves_the_work_and_stays_in_the_record(store):
    a, b = add(store, payload("X01"), payload("X02"))
    store.withdraw(a, "すでに直っていた", actor="claude")
    assert [i["id"] for i in store.items("ch01")] == ["X02"]
    [w] = store.withdrawn("ch01")
    assert w["id"] == "X01" and w["decision"]["status"] == "pending" and (w["withdrawn"]["actor"], w["withdrawn"]["note"]) == ("claude", "すでに直っていた")
    assert store.import_items("c.jsonl", "d" * 64, [payload("X01")])["same"] == 1 and len(store.items("ch01")) == 1  # the same content does not bring it back
    with pytest.raises(StoreError):
        store.withdraw(a, "", actor="claude")
    with pytest.raises(StoreError):
        store.undo()  # nothing the user has done


def test_an_answer_given_elsewhere_is_copied_with_its_source(store):
    [a] = add(store, payload("X01"))
    with pytest.raises(StoreError) as e:
        store.decide(a, "accept", 0, actor="claude", note=" ")
    assert e.value.code == "no_answer" and store.item(a)["decision"]["status"] == "pending"
    it = store.decide(a, "accept", 0, seen={"anchor_revision": 1, "by": "transcribed"}, actor="claude", note="一覧表での本人の回答")
    assert it["exportable"] and it["anchors"]["marked"]["evidence"]["verified_by"] == "transcribed"
    last = store.history("item", a)[-1]
    assert (last["action"], last["actor"], last["note"], last["after"]["decision"]["status"]) == ("accept", "claude", "一覧表での本人の回答", "accepted")
    with pytest.raises(StoreError):
        store.undo()  # it is no step of the user, who can still decide otherwise
    store.decide(a, "reset", it["decision"]["revision"])
    with pytest.raises(StoreError) as e:
        store.decide(a, "accept", it["decision"]["revision"] + 1, actor="claude", note="一覧表での本人の回答")
    assert e.value.code == "touched" and store.item(a)["decision"]["status"] == "pending"


def test_an_accepted_candidate_is_reworded_only_when_the_user_asked(store):
    [a] = add(store, payload("X01"))
    store.decide(a, "accept", 0)
    store.import_items("b.jsonl", "e" * 64, [payload("X01", target="別の語")])
    [k] = store.open_conflicts("ch01")
    with pytest.raises(StoreError):
        store.resolve_conflict(k["id"], True, actor="claude", asked=" ")
    new = store.resolve_conflict(k["id"], True, actor="claude", asked="本人の依頼（1月1日）")
    [i] = store.items("ch01")
    assert (i["uid"], i["target"], i["decision"]["status"]) == (new, "別の語", "pending")
    [e] = store.history("item", new)
    assert (e["action"], e["actor"], e["note"]) == ("supersede", "claude", "本人の依頼（1月1日）")
    assert e["before"]["decision"]["status"] == "accepted" and e["before"]["decision"]["final"]["target"] == "新しい語"
    assert store.item(a)["decision"]["status"] == "accepted"  # the old version is kept as it was


def test_only_the_user_changes_what_the_user_has_worked_on(store):
    [a] = add(store, payload("X01"))
    store.decide(a, "accept", 0)
    with pytest.raises(StoreError):
        store.withdraw(a, "", actor="user")
    store.decide(a, "reset", 1)
    store.import_items("b.jsonl", "e" * 64, [payload("X01", target="別の語")])
    [k] = store.open_conflicts("ch01")
    for act in (lambda: store.withdraw(a, "", actor="claude"), lambda: store.resolve_conflict(k["id"], True, actor="claude")):
        with pytest.raises(StoreError) as e:
            act()
        assert e.value.code == "touched"
    assert [i["target"] for i in store.items("ch01")] == ["新しい語"] and store.resolve_conflict(k["id"], True)
