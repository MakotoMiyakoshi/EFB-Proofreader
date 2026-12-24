"""The user's own items go from the test record to the production record; the test record stays as it is."""
import hashlib

import pytest

from efb_proofreader.carry import carry
from efb_proofreader.store import Store, StoreError
from test_store import CLEAN, MARKED, anchor, payload, store  # noqa: F401


def production(tmp_path, marked=MARKED):
    s = Store(tmp_path / "production" / "efb.sqlite3", "production", durable=False)
    s.ensure_chapter("ch01", "第1章", 1)
    for sha in (CLEAN, marked):
        s.add_document(sha, sha[:4], sha[:4], 1, 2, {})
    s.set_source("ch01", "clean", CLEAN)
    s.set_source("ch01", "marked", marked)
    return s


def test_own_items_are_carried_once_with_their_decisions(store, tmp_path):  # noqa: F811
    here = [anchor("marked", MARKED, "verified")]
    a = store.create_item(payload(""), here, accept=True)
    b = store.create_item(payload(""), here, accept=True)
    store.decide(b, "reject", 1)
    c = store.create_item(payload(""), here)
    store.decide(c, "accept", 0, final={"target": "直した語"}, route="word")
    store.create_item(payload(""), here)
    store.import_items("practice", "1" * 64, [payload("TRY-1")])
    before = hashlib.sha256(store.path.read_bytes()).hexdigest()
    p = production(tmp_path)
    r = carry(store.path, "test", p)
    assert len(r["carried"]) == 4 and not r["different"] and not r["present"]
    got = {i["id"]: i for i in p.items("ch01")}
    assert set(got) == {store.item(a)["id"], store.item(b)["id"], store.item(c)["id"], "ch01-M004"}
    assert [got[k]["decision"]["status"] for k in sorted(got)] == ["accepted", "rejected", "accepted", "pending"]
    assert got["ch01-M003"]["decision"]["final"]["target"] == "直した語" and got["ch01-M003"]["decision"]["route"] == "word" and got["ch01-M001"]["exportable"]
    again = carry(store.path, "test", p)
    assert not again["carried"] and len(again["present"]) == 4 and len(p.items("ch01")) == 4
    assert p.item(p.create_item(payload(""), here))["id"] == "ch01-M005"
    with pytest.raises(StoreError):
        p.undo()  # carried decisions are not steps of this session
    assert hashlib.sha256(store.path.read_bytes()).hexdigest() == before
    p.close()


def test_nothing_is_carried_onto_other_files(store, tmp_path):  # noqa: F811
    store.create_item(payload(""), [anchor("marked", MARKED, "verified")], accept=True)
    p = production(tmp_path, "e" * 64)
    with pytest.raises(StoreError):
        carry(store.path, "test", p)
    assert not p.items("ch01")
    p.close()
