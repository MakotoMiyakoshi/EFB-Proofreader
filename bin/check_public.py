"""Refuses a push when tracked or staged files contain something taken from the private inputs.

    .runtime\\python\\python.exe bin\\check_public.py --private <folder> [--private <folder> ...] [--words <file>]

Compares runs of characters and words of every file git knows about with the text of all PDFs, Word files and tables
below the private folders, and looks for their names and hashes, e-mail addresses, user folders, and any
word listed in the (private) words file. Prints file and line, never the matching text.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
import unicodedata
import zipfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
JA, EN = 11, 7  # length of a run that cannot be chance: characters, words
BINARY = {".pdf", ".docx", ".xlsx", ".png", ".jpg", ".jpeg", ".zip", ".sqlite3", ".db", ".log", ".jsonl", ".csv"}


def ja_runs(text: str) -> set[str]:
    out = set()
    for run in re.findall(r"[\u3040-\u30ff\u3400-\u9fff\uff66-\uff9f々ー]{%d,}" % JA, re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))):
        out.update(run[i:i + JA] for i in range(len(run) - JA + 1))
    return out


def en_runs(text: str) -> set[str]:
    w = re.findall(r"[a-z]{2,}", text.lower())
    return {" ".join(w[i:i + EN]) for i in range(len(w) - EN + 1)}


def private_text(path: str) -> tuple[set[str], set[str], str]:
    p = Path(path)
    data = p.read_bytes()
    text = ""
    if p.suffix.lower() == ".pdf":
        import pymupdf
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            text = "\n".join(page.get_text("text") + " " + " ".join(a.info.get("content", "") for a in page.annots()) for page in doc)
    elif p.suffix.lower() in (".docx", ".xlsx"):
        with zipfile.ZipFile(p) as z:
            text = " ".join(re.sub(r"<[^>]+>", "", z.read(n).decode("utf-8", "ignore")) for n in z.namelist() if n.endswith(".xml") and ("document" in n or "sharedStrings" in n))
    elif p.suffix.lower() in (".csv", ".txt"):
        text = data.decode("utf-8-sig", "ignore")
    return ja_runs(text), en_runs(text), hashlib.sha256(data).hexdigest()


def main() -> int:
    a = argparse.ArgumentParser()
    a.add_argument("--private", action="append", required=True)
    a.add_argument("--words")
    a.add_argument("--allow", action="append", default=[], help="file whose text is public although it lies in a private folder")
    args = a.parse_args()
    files = [p for d in args.private for p in Path(d).rglob("*") if p.is_file() and p.suffix.lower() in (".pdf", ".docx", ".xlsx", ".csv", ".txt")]
    ja, en, marks = set(), set(), set()
    with ProcessPoolExecutor(8) as pool:
        for p, (j, e, sha) in zip(files, pool.map(private_text, map(str, files))):
            ja |= j
            en |= e
            marks |= {sha[:16], p.name.lower()}
    words = [w.strip() for w in Path(args.words).read_text(encoding="utf-8-sig").splitlines() if w.strip()] if args.words else []
    listed = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=CODE, capture_output=True, check=True).stdout.decode("utf-8").split("\0")
    bad = 0
    for name in filter(None, listed):
        p = CODE / name
        if not p.is_file():
            continue
        if p.suffix.lower() in BINARY:
            print(f"{name}: this kind of file must not be published")
            bad += 1
            continue
        text = p.read_text(encoding="utf-8-sig", errors="replace")
        lines = text.splitlines()
        for n, line in enumerate(lines, 1):
            window = " ".join(lines[n - 1:n + 1])
            why = []
            if ja_runs(line) & ja:
                why.append("Japanese wording")
            if en_runs(window) & en:
                why.append("English wording")
            low = unicodedata.normalize("NFKC", line).lower()
            if any(m in low for m in marks if len(m) > 9):
                why.append("name or hash of an input")
            if re.search(r"[\w.+-]+@[\w-]+\.[\w.]{2,}", line) and "noreply" not in line:
                why.append("e-mail address")
            if re.search(r"[a-z]:[\\/]+users[\\/]+(?!public|<)\w", low):
                why.append("user folder")
            if any(w.lower() in low for w in words):
                why.append("listed private word")
            if why:
                bad += 1
                print(f"{name}:{n}: {', '.join(why)}")
    print(f"{len(files)} private files, {len(ja)} + {len(en)} runs compared; {'NOT SAFE: ' + str(bad) + ' findings' if bad else 'nothing private found'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
