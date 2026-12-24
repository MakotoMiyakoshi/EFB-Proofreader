import json
import zipfile

import pytest

from efb_proofreader import backup
from efb_proofreader.store import Store, StoreError

from test_store import CLEAN, MARKED, anchor, payload


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "a" / "efb.sqlite3", "test", durable=False)
    s.ensure_chapter("ch01", "第1章", 1)
    for sha in (CLEAN, MARKED):
        s.add_document(sha, "x.pdf", "x", 1, 2, {})
    s.set_source("ch01", "clean", CLEAN)
    s.set_source("ch01", "marked", MARKED)
    for u in s.import_items("a", "f" * 64, [payload("X01"), payload("X02")])["uids"]:
        s.put_located(u, [anchor("clean", CLEAN), anchor("marked", MARKED)])
    s.decide(1, "accept", 0, final={"target": "別の語"}, seen={"anchor_revision": 1})
    s.decide(2, "reject", 0)
    yield s
    s.close()


def dump(s):
    return {t: [tuple(r) for r in s.query(f"SELECT * FROM {t}")] for t in ("items", "decisions", "anchors", "notes", "events", "leaves", "sheet_maps", "chapter_sources")}


def test_restore_into_an_empty_folder_gives_the_same_record(store, tmp_path):
    z = backup.create(store, tmp_path / "backups")
    want = dump(store)
    other = tmp_path / "別の 場所" / "efb.sqlite3"
    Store(other, "test", durable=False).close()
    aside = backup.swap_in(other, z, "test")
    s = Store(other, "test")
    assert dump(s) == want and s.item(1)["exportable"] and aside.exists()
    s.close()


@pytest.mark.parametrize("damage", ["cut", "garbage", "db", "kind", "names", "newer"])
def test_a_bad_backup_leaves_the_current_record_alone(store, tmp_path, damage):
    good = backup.create(store, tmp_path / "b")
    bad = tmp_path / "b" / "bad.zip"
    raw = good.read_bytes()
    with zipfile.ZipFile(good) as z:
        parts = {n: z.read(n) for n in z.namelist()}
    m = json.loads(parts["manifest.json"])
    if damage == "cut":
        bad.write_bytes(raw[: len(raw) // 2])
    elif damage == "garbage":
        bad.write_bytes(b"x" * 1000)
    else:
        if damage == "db":
            parts["efb.sqlite3"] = parts["efb.sqlite3"][:5000] + bytes(b ^ 0x55 for b in parts["efb.sqlite3"][5000:5200]) + parts["efb.sqlite3"][5200:]
        elif damage == "kind":
            m["kind"] = "production"
        elif damage == "newer":
            m["schema"] = 99
        parts["manifest.json"] = json.dumps(m).encode()
        with zipfile.ZipFile(bad, "w") as z:
            for n, b in parts.items():
                z.writestr("../" + n if damage == "names" else n, b)
    path = tmp_path / "current" / "efb.sqlite3"
    s = Store(path, "test", durable=False)
    s.ensure_chapter("ch09", "今の記録", 9)
    s.close()
    with pytest.raises(StoreError):
        backup.swap_in(path, bad, "test")
    s = Store(path, "test")
    assert [c["ch"] for c in s.chapters()] == ["ch09"]
    s.close()
    assert {p.name for p in path.parent.iterdir()} <= {"efb.sqlite3", "efb.sqlite3-journal"}


def test_names_from_outside_cannot_leave_the_folder(tmp_path):
    for name in ("../x.zip", "C:\\x.zip", "a/b.zip", "nothing.zip", "x.txt"):
        with pytest.raises(StoreError):
            backup.find(tmp_path, name)


def test_backup_while_writing(store, tmp_path):
    import threading
    stop = threading.Event()

    def write():
        n = 1
        while not stop.is_set():
            store.decide(2, "hold" if n % 2 else "reject", n)
            n += 1
    t = threading.Thread(target=write)
    t.start()
    try:
        for _ in range(5):
            backup.check(backup.create(store, tmp_path / "b", "auto"), "test")
    finally:
        stop.set()
        t.join()
    assert len(backup.listing(tmp_path / "b")) == 5
