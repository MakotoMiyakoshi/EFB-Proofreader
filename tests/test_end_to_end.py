"""From two proof files to a checked return file, with real worker processes. Uses the invented demo spread."""

import hashlib
import html
import json
import time
import zipfile

import pymupdf
import pytest

from efb_proofreader import config, demo
from efb_proofreader.store import StoreError
from efb_proofreader.outputs import Outputs, _formula_area
from efb_proofreader.service import Service
from efb_proofreader.workers import Workers

BASE = {"schema": 1, "project": "DEMO", "chapter": "ch01", "source": "synthetic", "document": "DEMO", "printed": "10", "sheet": 1, "side": "left", "english": "", "english_sheet": None,
        "locator": "", "before": "", "after": "", "target": "", "reason": "内部の理由", "priority": "B"}


def wait(job, seconds=120):
    end = time.time() + seconds
    while job.state == "running" and time.time() < end:
        time.sleep(0.05)
    assert job.state == "done", (job.state, job.message, job.error)
    return job.result


def settle(s, seconds=180):
    end = time.time() + seconds
    while time.time() < end:
        time.sleep(0.1)
        jobs = list(s.jobs.values())
        if jobs and all(j.state != "running" for j in jobs) and any(j.kind == "analyse" for j in jobs):
            break
    assert all(j.state == "done" for j in s.jobs.values()), [(j.kind, j.state, j.error) for j in s.jobs.values()]


@pytest.fixture(scope="module")
def ready(tmp_path_factory):
    root = tmp_path_factory.mktemp("通し 試験")
    src = root / "入力"
    src.mkdir()
    clean = demo.make_clean(src / "clean.pdf")
    demo.make_marked_scan(src / "marked.pdf", src / "clean.pdf")
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in src.iterdir()}
    ws = config.Workspace(root / "data", "test", 8765, "DEMO", [config.ChapterFiles("ch01", "第1章", str(src / "marked.pdf"), str(src / "clean.pdf"))])
    s = Service(ws, Workers(interactive=2, batch=3), durable=False)
    s.start()
    settle(s)
    yield s, clean, src, before
    s.close()
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in src.iterdir()} == before


def test_analysis_connects_scan_and_print(ready):
    s, *_ = ready
    ch = s.chapter("ch01")
    assert [x["clean_sheet"] for x in ch["marked"]["sheets"]] == [1, 2] and all(x["registered"] for x in ch["marked"]["sheets"])
    assert [lf["printed"] for lf in ch["marked"]["sheets"][0]["leaves"]] == ["10", "11"]
    assert len(s.store.notes("ch01")) >= 1 and not s.state_warnings("ch01")


def test_import_decide_export_and_check(ready):
    s, clean, *_ = ready
    text = json.loads(s.text(s.store.sources("ch01")["clean"], 1).read_text(encoding="utf-8"))
    body = [ln for ln in text["lines"] if ln["role"] == "body" and ln["side"] == "left"]
    pick = lambda n, a, b: "".join(c[0] for c in text["chars"][body[n]["from"] + a:body[n]["from"] + b])  # noqa: E731
    rows = [{**BASE, "id": "E01", "kind": "replace", "quote": pick(0, 0, 4), "after": pick(0, 4, 10), "target": "訂正した語"},
            {**BASE, "id": "E02", "kind": "delete", "quote": pick(1, 2, 5), "before": pick(1, 0, 2), "after": pick(1, 5, 12)},
            {**BASE, "id": "E03", "kind": "insert", "quote": pick(2, 0, 6), "edge": "after", "target": "挿入文"},
            {**BASE, "id": "E04", "kind": "replace", "quote": "紙面にない表記", "target": "別"}]
    p = s.import_preview("e.jsonl", "\n".join(json.dumps(r, ensure_ascii=False) for r in rows).encode())
    assert not p["errors"], p["errors"]
    r = s.import_commit(p["token"], False)
    assert r["added"] == 4
    settle(s)
    items = {i["id"]: i for i in s.store.items("ch01")}
    assert [items[k]["position"] for k in ("E01", "E02", "E03", "E04")] == ["proposed", "proposed", "proposed", "missing"], {k: v["anchors"]["marked"]["evidence"] for k, v in items.items()}
    for k in ("E01", "E03", "E04"):
        i = items[k]
        s.store.decide(i["uid"], "accept", 0, seen={"anchor_revision": i["anchors"]["marked"]["revision"]})
    s.store.decide(items["E02"]["uid"], "reject", 0)
    out = Outputs(s)
    v = out.survey("ch01")
    assert [x["id"] for x in v["excluded"]] == ["E04"] and len(v["included"]) == 2
    res = wait(out.start("ch01", ["pdf", "submission", "internal", "excel"], "trial"), 240)
    assert [f["state"] for f in res["files"]] == ["ok"] * 4
    path, x = out.file(res["files"][0]["id"])
    assert {m["id"] for m in x["items"]} == {"E01", "E03"} and x["checks"]["ok"]
    doc = pymupdf.open(path)
    found = "".join((a.info.get("content") or "") for p in doc for a in p.annots())
    assert "訂正した語" in found and "挿入文" in found and "内部の理由" not in found
    n = sum(1 for p in doc for _ in p.annots())
    doc.close()
    again = wait(out.start("ch01", ["pdf"], "trial"), 240)
    doc = pymupdf.open(out.file(again["files"][0]["id"])[0])
    assert sum(1 for p in doc for _ in p.annots()) == n
    doc.close()
    assert out.thumb(res["files"][0]["id"], 0).stat().st_size > 1000
    path.write_bytes(path.read_bytes() + b"\n")  # changed by hand after the check
    with pytest.raises(StoreError):
        out.file(res["files"][0]["id"])


def test_new_wording_under_a_known_id_starts_pending_and_is_located(ready):
    s, *_ = ready
    old = next(i for i in s.store.items("ch01") if i["id"] == "E03")
    row = {**BASE, **{k: old[k] for k in BASE if k in old}, "id": "E03", "kind": "insert", "quote": old["quote"], "edge": "after", "target": "直した挿入文"}
    p = s.import_preview("e2.jsonl", json.dumps(row, ensure_ascii=False).encode())
    assert not p["errors"], p["errors"]
    s.import_commit(p["token"], False)
    [c] = s.store.open_conflicts("ch01")
    r = s.resolve_conflict(c["id"], True)
    assert r["job"] and not s.store.open_conflicts("ch01")
    for _ in range(4):
        s.start_job("locate", "ch01", lambda j: s._locate(j, "ch01"), exclusive=False)
    settle(s)
    assert [e["action"] for e in s.store.history("item", r["item"]["uid"])] == ["supersede", "locate"]  # five jobs, one search
    new = next(i for i in s.store.items("ch01") if i["id"] == "E03")
    assert new["uid"] == r["item"]["uid"] != old["uid"] and new["decision"]["status"] == "pending" and new["target"] == "直した挿入文"
    assert new["position"] == "proposed" and new["anchors"]["marked"]["rect"] == old["anchors"]["marked"]["rect"]
    s.store.withdraw(new["uid"], "紙面ではすでに直っていた")
    out = Outputs(s)
    v = out.survey("ch01")
    assert new["uid"] not in v["included"] and "E03" not in {x["id"] for x in v["excluded"]}
    res = wait(out.start("ch01", ["submission", "excel"], "trial"), 240)
    texts = {}
    for f in res["files"]:
        path = out.file(f["id"])[0]
        with zipfile.ZipFile(path) as z:
            texts[path.suffix] = html.unescape("".join(z.read(n).decode("utf-8", "replace") for n in z.namelist() if n.endswith(".xml")))
    assert "直した挿入文" not in texts[".docx"]
    assert [t for t in ("直した挿入文", "取り下げ", "紙面ではすでに直っていた") if t not in texts[".xlsx"]] == []


def test_selection_on_the_scan_becomes_a_correction(ready):
    s, *_ = ready
    src = s.store.sources("ch01")
    t = json.loads(s.text(src["marked"], 1).read_text(encoding="utf-8"))
    ln = [x for x in t["lines"] if x["role"] == "body" and x["side"] == "right"][1]
    i = s.new_item({"ch": "ch01", "kind": "replace", "doc": src["marked"], "sheet": 1, "side": "right", "range": {"from": ln["from"] + 1, "to": ln["from"] + 4}, "target": "新しい", "accept": True})
    assert i["exportable"] and i["quote"] == "".join(c[0] for c in t["chars"][ln["from"] + 1:ln["from"] + 4]) and i["printed"] == "11"
    r, c = i["anchors"]["marked"]["rect"], t["chars"][ln["from"] + 1]
    assert abs(r[0] - c[1]) < 1 and abs(r[1] - c[2]) < 1.5
    box = s.new_item({"ch": "ch01", "kind": "query", "doc": src["marked"], "sheet": 2, "side": "left", "rect": [100, 100, 160, 130], "target": "確認してください", "accept": True})
    assert box["exportable"] and box["anchors"]["marked"]["rect"] == [100, 100, 160, 130]
    out = Outputs(s)
    assert out._op(box, "M1", src["marked"])["quads"] == [] and out._op(i, "M2", src["marked"])["quads"]  # drawn as a frame, not as a line
    s.store.set_leaf(src["marked"], 2, "left", printed="前4")
    row = out._rows([box], [], {}, {box["id"]: "M1"})[0]
    assert row["printed"] == "前4" and row["current"]
    for locator, shown in (("ab02-76-0123abcd", ""), ("用語", ""), ("図 2-3 の説明", "図 2-3 の説明")):  # keys of the source file are no landmark
        row = out._rows([{**i, "locator": locator}], [], {}, {i["id"]: "M2"})[0]
        assert row["landmark"] == shown and row["internal"].get("候補の所在") == (None if shown else locator)


def test_bulk_accept_leaves_out_what_needs_a_look(ready):
    s, *_ = ready
    p = s.bulk("ch01")
    pending = {i["uid"]: i for i in s.store.items("ch01") if i["decision"]["status"] == "pending"}
    assert len(p["ready"]) + len(p["single"]) == len(pending) and all(pending[r["uid"]]["position"] in ("proposed", "verified") for r in p["ready"])
    with pytest.raises(StoreError):
        s.bulk_accept("ch01", [{"uid": 10 ** 6, "revision": 0, "anchor_revision": 1}])
    if p["ready"]:
        assert s.bulk_accept("ch01", p["ready"]) == {"accepted": len(p["ready"]), "left": 0}
        now = {i["uid"]: i for i in s.store.items("ch01")}
        assert all(now[r["uid"]]["exportable"] for r in p["ready"])
        assert {i["id"] for i in now.values() if i["decision"]["status"] == "pending"} == {x["id"] for x in p["single"]}


def test_a_crashing_worker_is_replaced(ready):
    import os
    s, *_ = ready
    pid = s.workers.fast.run("ping")
    os.kill(pid, 9)
    time.sleep(0.3)
    assert s.workers.fast.run("ping") != pid
    assert s.image(s.store.sources("ch01")["marked"], 1, 1.0).exists()


def test_looking_again_at_the_marks_changes_nothing(ready):
    s, *_ = ready
    before = s.store.notes("ch01")
    for status in ("open", "rejected"):
        j = s.sift("ch01", status)
        for _ in range(300):
            if j.state != "running":
                break
            time.sleep(0.1)
        assert j.state == "done" and j.result["failed"] == 0
        want = {n["uid"] for n in before if n["status"] == status and (status == "rejected" or n["colour"] != "red") and n["origin"] == "ink" and n["kind"] not in ("stamp", "crossed_out")}
        assert {m["uid"] for m in j.result["marks"]} == want
    assert s.store.notes("ch01") == before and all(j["result"] is None for j in s.state()["jobs"])


def test_picture_of_a_formula_shows_all_its_rows():
    rows = [("これは式の前の普通の文である", 100), ("x = 1 （2.3）", 130), ("a = b + c", 150), ("+ d （2.4）", 170), ("と書くことができる", 200)]
    chars, lines = [], []
    for s, y in rows:
        lines.append({"side": "left", "no": 1, "role": "body", "rect": [50, y, 50 + 10 * len(s), y + 10], "from": len(chars), "to": len(chars) + len(s)})
        chars += [[c, 50 + 10 * k, y, 60 + 10 * k, y + 10] for k, c in enumerate(s)]
    t = {"lines": lines, "chars": chars}
    number = lines[3]["rect"]
    assert _formula_area(t, "left", [number[2] - 30, 171, number[2], 179]) == [44, 145, 146, 185]  # both rows, not the formula above with its own number
    assert _formula_area(t, "left", [60, 101, 80, 109]) is None and _formula_area(t, "right", number) is None
