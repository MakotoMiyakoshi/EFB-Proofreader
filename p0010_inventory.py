"""Inventory of the input folder: SHA-256 of every file, structure of every PDF, and which file plays which role.

Reads  p0000_downloaded (never written)
Writes p0010_inventory: files.csv, pdf_sheets.csv, inventory.json, app_inputs.json

Roles are found from the content, not from publisher file names: a chapter's marked proof is the PDF whose sheets
are scans, its clean proof the PDF with a text layer and the same chapter number; the original is the long PDF
with an outline. Run: .runtime\\python\\python.exe p0010_inventory.py
"""

import csv
import hashlib
import json
import re
import shutil
import sys
import unicodedata
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "p0000_downloaded"
OUT = ROOT / "p0010_inventory"


def chapter_number(name: str) -> int | None:
    m = re.findall(r"\d+", unicodedata.normalize("NFKC", Path(name).stem))
    return int(m[-1]) if m and 0 < int(m[-1]) < 100 else None


def describe(path: str) -> dict:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    p = Path(path)
    data = p.read_bytes()
    out = {"path": p.relative_to(SRC).as_posix(), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "error": ""}
    if p.suffix.lower() == ".pdf":
        import pymupdf

        from efb_proofreader import pdfgeo
        try:
            if b"%%EOF" not in data[-4096:]:
                raise ValueError("no end-of-file mark: incomplete download?")
            doc = pymupdf.open(stream=data, filetype="pdf")
            rows = []
            for n, page in enumerate(doc, 1):
                g = pdfgeo.sheet_geom(page)
                images = page.get_image_info()
                cover = max((abs(pymupdf.Rect(i["bbox"])) for i in images), default=0) / max(1, g.width * g.height)
                text = len(page.get_text("text").strip())
                rows.append({"sheet": n, "width": round(g.width, 2), "height": round(g.height, 2), "rotation": g.rotation, "crop_x0": round(g.crop[0], 2), "crop_y0": round(g.crop[1], 2),
                             "text_chars": text, "images": len(images), "annotations": sum(1 for _ in page.annots()), "scan": int(cover > 0.8 and text == 0)})
            out["pdf"] = {"sheets": rows, "outline": len(doc.get_toc()), "encrypted": bool(doc.is_encrypted or doc.metadata.get("encryption")), "signed": doc.get_sigflags() > 0,
                          "permissions": doc.permissions}
        except Exception as e:  # noqa: BLE001 - reported per file, see ERROR_ markers
            out["error"] = f"{type(e).__name__}: {e}"
    return out


def role(f: dict) -> str:
    pdf = f.get("pdf")
    if not pdf:
        return ""
    n = len(pdf["sheets"])
    if sum(s["scan"] for s in pdf["sheets"]) * 2 > n:
        return "marked"
    if n > 300 and pdf["outline"]:
        return "english"
    return "annotated" if any(s["annotations"] for s in pdf["sheets"]) else "clean"


def main() -> None:
    if OUT.exists():
        shutil.rmtree(OUT)  # O2: this stage recomputes in seconds
    OUT.mkdir()
    paths = [str(p) for p in sorted(SRC.rglob("*")) if p.is_file() and p.name not in ("desktop.ini", "Thumbs.db")]
    with ProcessPoolExecutor(8) as pool:
        files = list(pool.map(describe, paths))
    if not files or all(f["error"] for f in files):
        raise SystemExit("no readable input")
    for f in files:
        f["role"] = role(f)
        if f["error"]:
            (OUT / f"ERROR_{re.sub(r'[^A-Za-z0-9_.-]+', '_', f['path'])[-80:]}.txt").touch()

    manifest = {}
    for m in SRC.rglob("MANIFEST.csv"):
        with m.open(encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                manifest[(m.parent / r["path"]).relative_to(SRC).as_posix()] = r["sha256"].lower()
    for f in files:
        f["manifest"] = "" if f["path"] not in manifest else "same" if manifest[f["path"]] == f["sha256"] else "DIFFERENT"
    missing = sorted(set(manifest) - {f["path"] for f in files})

    with (OUT / "files.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["path", "bytes", "sha256", "role", "sheets", "manifest", "error"])
        w.writerows([f["path"], f["bytes"], f["sha256"], f["role"], len(f["pdf"]["sheets"]) if f.get("pdf") else "", f["manifest"], f["error"]] for f in files)
    with (OUT / "pdf_sheets.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        keys = ["sheet", "width", "height", "rotation", "crop_x0", "crop_y0", "text_chars", "images", "annotations", "scan"]
        w = csv.writer(fh)
        w.writerow(["path", *keys])
        w.writerows([f["path"], *(s[k] for k in keys)] for f in files if f.get("pdf") for s in f["pdf"]["sheets"])

    pick = {}
    for f in files:
        n = chapter_number(f["path"])
        if f["role"] in ("marked", "clean") and n:
            pick.setdefault(n, {}).setdefault(f["role"], []).append(f["path"])
        if f["path"].lower().endswith(".docx") and n and re.fullmatch(r"ch\d+", Path(f["path"]).stem):
            pick.setdefault(n, {}).setdefault("draft", []).append(f["path"])
    chapters, problems = [], [f"listed but not present: {m}" for m in missing]
    for n, roles in sorted(pick.items()):
        if not (roles.get("marked") or roles.get("clean")):
            continue
        for r, found in roles.items():
            if len(found) > 1:
                problems.append(f"chapter {n}: {len(found)} candidates for {r}")
        only = {r: str((SRC / found[0]).resolve()) if len(found) == 1 else None for r, found in roles.items()}
        chapters.append({"ch": f"ch{n:02d}", "title": f"第{n}章", "marked": only.get("marked"), "clean": only.get("clean"), "draft": only.get("draft")})
    english = [f["path"] for f in files if f["role"] == "english"]
    app = {"chapters": chapters, "english": str((SRC / english[0]).resolve()) if len(english) == 1 else None}
    (OUT / "app_inputs.json").write_text(json.dumps(app, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {"created_at": datetime.now().astimezone().isoformat(timespec="seconds"), "files": len(files), "bytes": sum(f["bytes"] for f in files),
               "manifest_same": sum(f["manifest"] == "same" for f in files), "manifest_different": [f["path"] for f in files if f["manifest"] == "DIFFERENT"], "problems": problems,
               "sha256_of_all": hashlib.sha256("\n".join(f"{f['sha256']}  {f['path']}" for f in files).encode()).hexdigest()}
    (OUT / "inventory.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("files", "manifest_same", "manifest_different", "problems", "sha256_of_all")}, ensure_ascii=False))
    print(f"chapters: {len(chapters)}, english: {bool(app['english'])}")
    if summary["manifest_different"]:
        raise SystemExit("inputs differ from the delivered manifest")


if __name__ == "__main__":
    main()
