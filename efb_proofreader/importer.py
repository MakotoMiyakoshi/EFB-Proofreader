"""Reads candidate files (UTF-8 JSONL, one candidate per line) and reports problems by line number.

Nothing in the file is trusted: approval states, coordinates, paths and unknown fields are refused, every
candidate starts undecided, and `=1+1` stays a string.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError, model_validator

MAX_BYTES = 20_000_000
MAX_LINE = 200_000


class Term(BaseModel):
    model_config = ConfigDict(extra="forbid")
    head: StrictStr = Field(min_length=1, max_length=200)
    reading: StrictStr = Field(default="", max_length=200)
    en: StrictStr = Field(default="", max_length=300)
    aliases: list[StrictStr] = Field(default_factory=list, max_length=50)
    parent: StrictStr = ""
    see: StrictStr = ""
    note: StrictStr = ""


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    schema_: StrictInt = Field(alias="schema", ge=1, le=1)
    id: StrictStr = Field(min_length=1, max_length=80, pattern=r"^[^\s\x00-\x1f/\\]+$")
    project: StrictStr = Field(min_length=1, max_length=80)
    chapter: StrictStr = Field(pattern=r"^(ch\d{2}|[a-z][a-z0-9_-]{0,23})$")
    source: StrictStr = Field(max_length=200)
    document: StrictStr = Field(pattern=r"^([0-9a-f]{64}|DEMO)$")
    kind: Literal["replace", "delete", "insert", "underline", "equation", "query", "index"]
    printed: StrictStr | None = Field(default=None, max_length=20)
    sheet: StrictInt | None = Field(default=None, ge=1, le=100_000)
    side: Literal["left", "right", "single"] | None = None
    english: StrictStr = Field(default="", max_length=4000)
    english_sheet: StrictInt | None = Field(default=None, ge=1, le=100_000)
    locator: StrictStr = Field(default="", max_length=500)
    quote: StrictStr = Field(default="", max_length=4000)
    before: StrictStr = Field(default="", max_length=1000)
    after: StrictStr = Field(default="", max_length=1000)
    target: StrictStr = Field(default="", max_length=8000)
    reason: StrictStr = Field(default="", max_length=8000)
    priority: Literal["A", "B", "C"]
    edge: Literal["before", "after"] | None = None
    term: Term | None = None
    ext: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _complete(self) -> "Candidate":
        k = self.kind
        if k != "query" and not self.quote.strip():
            raise ValueError("quote:空です。紙面の表記をそのまま入れてください。")
        if k in ("replace", "insert") and not self.target.strip():
            raise ValueError("target:訂正文が空です。")
        if k == "replace" and self.target == self.quote:
            raise ValueError("target:現行の表記と同じです。")
        if k == "delete" and self.target:
            raise ValueError("target:削除では空文字にしてください。")
        if k == "underline" and self.target:
            raise ValueError("target:下線では空文字にしてください。")
        if k == "insert" and self.edge is None:
            raise ValueError("edge:挿入では before か after が必要です。")
        if k != "insert" and self.edge is not None:
            raise ValueError("edge:挿入のときだけ使います。")
        if k == "index" and self.term is None:
            raise ValueError("term:索引では見出し語が必要です。")
        if k != "index" and self.term is not None:
            raise ValueError("term:索引のときだけ使います。")
        return self


_FIELD = {
    "missing": "必要な項目がありません。", "extra_forbidden": "この項目は受け付けません(承認状態、座標、パスなどは取り込めません)。",
    "literal_error": "使えない値です。", "string_type": "文字列にしてください。", "int_type": "整数にしてください。", "greater_than_equal": "1以上にしてください。",
    "less_than_equal": "大きすぎます。", "string_pattern_mismatch": "形式が正しくありません。", "string_too_long": "長すぎます。", "string_too_short": "空です。",
}


def _messages(e: ValidationError) -> list[str]:
    out = []
    for err in e.errors(include_url=False, include_input=False):
        field = ".".join(str(x) for x in err["loc"]) or ""
        if err["type"] == "value_error":
            field, _, text = str(err["ctx"]["error"]).partition(":")
            out.append(f"{field}: {text}")
        elif err["type"] == "model_type":
            out.append("1行に1件のJSONオブジェクトを書いてください。")
        else:
            out.append(f"{field}: {_FIELD.get(err['type'], '値が正しくありません。')}")
    return out


def _no_duplicate_keys(pairs):
    seen = {}
    for k, v in pairs:
        if k in seen:
            raise ValueError(f"同じ項目「{k[:40]}」が2回あります。")
        seen[k] = v
    return seen


def _refuse_constant(name: str):
    raise ValueError(f"{name} は使えません。")


def parse(data: bytes) -> tuple[list[tuple[int, dict]], list[dict]]:
    """(line number, payload) of valid lines, and the errors. A payload always has every field."""
    if len(data) > MAX_BYTES:
        return [], [{"line": 0, "messages": ["ファイルが大きすぎます(上限20MB)。"]}]
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        line = data[: e.start].count(b"\n") + 1
        return [], [{"line": line, "messages": ["UTF-8として読めません。文字コードをUTF-8にして保存し直してください。"]}]
    good, errors = [], []
    for n, line in enumerate(text.split("\n"), 1):
        line = line.strip("\r \t")
        if not line:
            continue
        if len(line) > MAX_LINE:
            errors.append({"line": n, "messages": ["1行が長すぎます。"]})
            continue
        try:
            raw = json.loads(line, object_pairs_hook=_no_duplicate_keys, parse_constant=_refuse_constant)
        except RecursionError:
            errors.append({"line": n, "messages": ["入れ子が深すぎます。"]})
            continue
        except ValueError as e:
            text_e = str(e) if not isinstance(e, json.JSONDecodeError) else f"JSONとして読めません({e.colno}文字目付近)。"
            errors.append({"line": n, "messages": [text_e]})
            continue
        try:
            good.append((n, to_payload(raw)))
        except ValidationError as e:
            errors.append({"line": n, "id": str(raw.get("id", ""))[:80] if isinstance(raw, dict) else "", "messages": _messages(e)})
    return good, errors


def to_payload(raw: Any) -> dict:
    return Candidate.model_validate(raw).model_dump(by_alias=True)


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s))


def preview(data: bytes, chapters: dict[str, dict[str, str]], known: dict[tuple[str, str], str], projects: set[str], demo: bool, sha_of) -> dict:
    """What an import would do, without doing it.

    chapters: chapter -> {role: sha256}; known: (project, id) -> payload hash already stored; sha_of: payload -> hash.
    """
    rows, errors = parse(data)
    accepted, counts, warnings = [], {"new": 0, "same": 0, "changed": 0, "other_version": 0, "without_place": 0}, []
    first_line: dict[tuple[str, str], tuple[int, str]] = {}
    places: dict[tuple, tuple[int, str]] = {}
    per_chapter: dict[str, int] = {}
    for n, p in rows:
        problems = []
        key, sha = (p["project"], p["id"]), sha_of(p)
        if p["project"] not in projects:
            problems.append(f"project: この作業では「{'、'.join(sorted(projects))}」だけを受け付けます。")
        if p["document"] == "DEMO" and not demo:
            problems.append("document: DEMO は試験用の作業領域でだけ使えます。清刷りPDFのSHA-256を入れてください。")
        if p["chapter"] not in chapters:
            problems.append(f"chapter: {p['chapter']} は登録されていません。")
        if key in first_line:
            line0, sha0 = first_line[key]
            problems.append(f"id: {line0}行目と同じIDです" + ("(内容も同じ)。" if sha0 == sha else "が、内容が違います。"))
        if problems:
            errors.append({"line": n, "id": p["id"], "messages": problems})
            continue
        first_line[key] = (n, sha)
        accepted.append(p)
        per_chapter[p["chapter"]] = per_chapter.get(p["chapter"], 0) + 1
        counts["new" if key not in known else "same" if known[key] == sha else "changed"] += 1
        if p["document"] != "DEMO" and p["document"] != chapters[p["chapter"]].get("clean"):
            counts["other_version"] += 1
            warnings.append({"line": n, "id": p["id"], "message": "別の版の清刷りに対する候補です。取り込みますが、現在の版で確かめるまで採用できません。"})
        if p["sheet"] is None and p["printed"] is None:
            counts["without_place"] += 1
        place = (p["chapter"], p["kind"] == "index", p["printed"] or p["sheet"], p["side"], _norm(p["before"])[-6:], _norm(p["quote"]), _norm(p["after"])[:6])
        if p["quote"] and place in places:
            line0, id0 = places[place]
            warnings.append({"line": n, "id": p["id"], "message": f"{line0}行目の {id0} と同じ箇所を指しています。"})
        else:
            places[place] = (n, p["id"])
    errors.sort(key=lambda e: e["line"])
    return {"sha256": hashlib.sha256(data).hexdigest(), "lines": len(rows) + sum(1 for e in errors if e["line"] and not any(e["line"] == n for n, _ in rows)),
            "counts": counts, "per_chapter": per_chapter, "errors": errors, "warnings": warnings, "payloads": accepted}


def template_header(ch: str, project: str, clean_sha: str, sheets: int, folios: list[tuple[int, str, str | None]]) -> dict:
    """The per-chapter header given to another assistant that prepares candidates."""
    return {"schema": 1, "project": project, "chapter": ch, "document": clean_sha, "sheets": sheets,
            "pages": [{"sheet": s, "side": side, "printed": printed} for s, side, printed in folios]}
