"""Situations found in an independent review: retries, changed sheet pairs, outdated files."""
import pytest

from efb_proofreader.store import Store, StoreError
from test_store import CLEAN, MARKED, anchor, payload, store  # noqa: F401


def places(status="verified"):
    return [anchor("clean", CLEAN), anchor("marked", MARKED, status)]


def test_a_changed_pair_takes_back_what_rested_on_it(store):  # noqa: F811
    store.set_sheet_pair(MARKED, CLEAN, 1, 1)
    uid = store.create_item(payload("", source="user"), places(), accept=True)
    other = store.create_item(payload("", source="user", sheet=2), [{**anchor("clean", CLEAN), "sheet": 2}, {**anchor("marked", MARKED, "verified"), "sheet": 2}], accept=True)
    hand = store.create_item(payload("", "query", source="user", quote="", target="問い"), places(), accept=True)
    store.set_sheet_pair(MARKED, CLEAN, 1, None)
    i = store.item(uid)
    assert not i["exportable"] and i["decision"]["status"] == "pending" and i["decision"]["needs_recheck"] and store.unlocated("ch01") == [uid]
    assert store.item(other)["exportable"]
    assert store.item(hand)["position"] == "proposed" and not store.item(hand)["exportable"]


def test_the_same_attempt_counts_once(store):  # noqa: F811
    a = store.create_item(payload("", source="user"), places(), accept=True, request="attempt-1")
    assert store.create_item(payload("", source="user"), places(), accept=True, request="attempt-1") == a and len(store.items("ch01")) == 1
    b = store.create_item(payload("", source="user"), places(), accept=True, request="attempt-2")
    store.undo(request="undo-0001")
    store.undo(request="undo-0001")
    assert store.item(b)["decision"]["status"] == "pending" and store.item(a)["decision"]["status"] == "accepted"
    n = store.add_note("ch01", MARKED, 1, "left", "10", [0, 0, 5, 5], request="note-0001")
    assert store.add_note("ch01", MARKED, 1, "left", "10", [0, 0, 5, 5], request="note-0001")["uid"] == n["uid"]


def test_another_way_of_output_is_no_new_judgement(store):  # noqa: F811
    uid = store.create_item(payload("", source="user"), places(), accept=True)
    store.add_document("e" * 64, "new.pdf", "new.pdf", 1, 2, {})
    store.set_source("ch01", "marked", "e" * 64)
    i = store.decide(uid, "route", 1, route="word")
    assert i["decision"]["route"] == "word" and i["blocked"] == ["version"] and not i["exportable"]
    assert store.undo()["item"]["decision"]["route"] == "both"


def test_two_conflicts_on_one_item_can_both_be_taken(store):  # noqa: F811
    store.import_items("a", "1" * 64, [payload("X")])
    store.import_items("b", "2" * 64, [payload("X", target="二")])
    store.import_items("c", "3" * 64, [payload("X", target="三")])
    for c in store.open_conflicts("ch01"):
        store.resolve_conflict(c["id"], True)
    assert [(i["version"], i["target"]) for i in store.items("ch01")] == [(3, "三")]


def test_an_unfinished_restore_never_starts_empty(tmp_path):
    (tmp_path / "efb.before-restore-1.sqlite3").write_bytes(b"x")
    with pytest.raises(StoreError) as e:
        Store(tmp_path / "efb.sqlite3", "test", durable=False)
    assert e.value.code == "restore_unfinished" and not (tmp_path / "efb.sqlite3").exists()
