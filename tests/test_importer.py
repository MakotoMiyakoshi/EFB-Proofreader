import json

from efb_proofreader import importer
from efb_proofreader.store import payload_sha

CLEAN = "c" * 64
BASE = {"schema": 1, "id": "X01", "project": "DEMO", "chapter": "ch01", "source": "synthetic", "document": "DEMO", "kind": "replace", "printed": "10", "sheet": 1, "side": "left",
        "english": "", "english_sheet": None, "locator": "", "quote": "古い語", "before": "前", "after": "後", "target": "新しい語", "reason": "", "priority": "B"}


def lines(*rows):
    return "\n".join(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in rows).encode()


def run(data, known=None, demo=True):
    return importer.preview(data, {"ch01": {"clean": CLEAN}}, known or {}, {"DEMO"}, demo, payload_sha)


def test_counts_and_line_numbers():
    r = run(lines(BASE, "", {**BASE, "id": "X02", "document": CLEAN}, "{bad", {**BASE, "id": "X03", "sheet": -1, "side": "unknown"}, {**BASE, "id": "X04", "document": "e" * 64, "quote": "別"}))
    assert [e["line"] for e in r["errors"]] == [4, 5] and r["errors"][1]["id"] == "X03" and len(r["errors"][1]["messages"]) == 2
    assert r["counts"] == {"new": 3, "same": 0, "changed": 0, "other_version": 1, "without_place": 0} and r["lines"] == 5
    assert [w["line"] for w in r["warnings"]] == [3, 6]


def test_reimport_is_recognised():
    p = importer.to_payload(BASE)
    known = {("DEMO", "X01"): payload_sha(p)}
    assert run(lines(BASE), known)["counts"]["same"] == 1
    assert run(lines({**BASE, "target": "違う"}), known)["counts"]["changed"] == 1
    assert run(lines(dict(reversed(BASE.items()))), known)["counts"]["same"] == 1


def test_untrusted_fields_and_values_are_refused():
    for extra in ({"status": "accepted"}, {"quads": [[1]]}, {"path": "C:\\x"}, {"sheet": "1"}, {"sheet": 1.5}, {"schema": 2}, {"schema": True}, {"id": "a b"}, {"id": "../x"},
                  {"kind": "insert"}, {"kind": "delete"}, {"kind": "index"}, {"target": "古い語"}, {"chapter": "other"}, {"project": "REAL"}):
        r = run(lines({**BASE, **extra}))
        assert len(r["errors"]) == 1 and not r["payloads"], extra


def test_demo_documents_never_enter_real_work():
    assert run(lines(BASE), demo=False)["errors"][0]["messages"][0].startswith("document")


def test_broken_encodings_and_structures():
    assert run("日本語".encode("cp932"))["errors"][0]["line"] == 1
    assert run(b"[" * 100_000)["errors"]
    assert run(b'{"schema":1,"schema":1}')["errors"][0]["messages"][0].startswith("同じ項目")
    assert run(b"NaN")["errors"] and run(b"[]")["errors"] and run(b"5")["errors"]
    assert run(b"\xef\xbb\xbf" + lines(BASE))["counts"]["new"] == 1


def test_formula_like_strings_stay_strings():
    assert run(lines({**BASE, "target": "=1+1"}))["payloads"][0]["target"] == "=1+1"


def test_same_id_twice_in_one_file():
    r = run(lines(BASE, BASE, {**BASE, "target": "違う"}))
    assert [e["line"] for e in r["errors"]] == [2, 3] and r["counts"]["new"] == 1
