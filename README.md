# EFB Proofreader

An offline Windows 11 tool for a translator who has to decide, one by one, what goes back to the publisher on a set of book proofs.
It shows the English original, the marked-up proof and the clean proof side by side, records every accept / reject / hold / edit decision safely, and writes the accepted ones into a copy of the proof as standard PDF annotations, with a Word correction sheet and an Excel copy.

日本語の使い方は [docs/README_JA.md](docs/README_JA.md) をご覧ください。

## What it takes care of

- **The proof files are never changed.** The program reads each input once, works on a verified copy and appends annotations to that copy; the bytes of the original stay a prefix of the result.
- **A wrong position is worse than none.** A quotation that is not found exactly once is handed to the user. On scanned proofs the clean text is laid over the scan, and the agreement of the print is checked again at the very place that is marked.
- **"Saved" means saved.** The word appears only after the database transaction has been committed. The history is append-only, undo is a new entry, and two windows editing the same item produce a visible conflict instead of a lost edit.
- **Every result is read back** by independent code before it gets its final name: old annotations, links, text, images, positions, and the page image with annotations hidden and shown.
- **Nothing leaves the computer.** No cloud, telemetry, CDN or update check. The server answers only on 127.0.0.1 and only to the browser opened from the start icon.

## Placement and inputs

This repository is the `code/` directory of a project that follows the [TRACE Rulebook](https://github.com/MakotoMiyakoshi/Topologically-Ranked-Analysis-Convention-for-Execution-TRACE). Clone it into that place:

```
git clone https://github.com/MakotoMiyakoshi/EFB-Proofreader <project>/code
```

The proofs are private and are not part of this repository. Put them, unchanged, anywhere below `<project>/p0000_downloaded`: per chapter one scanned or annotated proof and one clean PDF whose file names contain the chapter number, the original book as a PDF with an outline, and optionally the translator's bilingual drafts as `chNN.docx`. Decisions, backups and results are kept outside the project, by default in `<project>_ProofreaderData`.

## Setup and start

1. Run `bin\setup.cmd` once. It creates a private Python in `code\.runtime` from pinned versions with recorded SHA-256 values. An installed Python, PATH and the registry are not touched; no administrator rights are needed. From then on the program works without a network.
2. Run `.runtime\python\python.exe` with the inventory script in this folder, then `-m efb_proofreader configure --inputs <its app_inputs.json>`.
3. Start with `bin\start.cmd` (test workspace) or `bin\start.cmd production`. The two workspaces have separate databases and output folders, and results of the test workspace are stamped as not returnable.

## Development

`bin\setup.ps1 -Dev` adds the test tools; `.runtime\python\python.exe -m pytest -q` runs the suite. All tests use invented text and generated PDFs. [docs/DESIGN.md](docs/DESIGN.md) describes modules, coordinates and the local HTTP interface.

## License

AGPL-3.0-or-later, see [LICENSE](LICENSE). The program uses PyMuPDF, which is available under the AGPL; the other dependencies are under MIT, BSD or Apache licenses.
