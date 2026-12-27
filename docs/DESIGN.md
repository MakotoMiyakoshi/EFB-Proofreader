# EFB Proofreader: design and module contracts

Single-user, offline, Windows 11 tool for deciding corrections and index terms on book proofs, one spread at a time.
This file is the contract between modules. Change it first when an interface has to change.

## 1. Ground rules

1. Inputs are read-only. The app reads each input once, copies it into its own workspace under a content-addressed name, checks the copy's SHA-256, and works on the copy.
2. A wrong position is worse than no position. Anything not matched uniquely goes to the user; "first hit wins" is forbidden.
3. The user interface may say "saved" only after the database transaction has committed.
4. Nothing leaves the machine. No CDN, telemetry, update check or external URL. The server listens on 127.0.0.1 only.
5. Text from inputs is data: never executed, never inserted as HTML, never written to logs.
6. TRACE: top level of this folder holds only numbered scripts plus README/LICENSE/.git*. Non-numbered code must not contain or build the name of a ranked directory; it receives paths as arguments or from the workspace configuration.
7. This repository is public. No text, image, file name, hash or statistic taken from a real proof may enter it, including tests, fixtures, comments and commit messages. Tests build synthetic PDFs. Checks on real files read their location from the environment variable `EFB_LOCAL_CONFIG` and are skipped when it is unset.

## 2. Folders

```
<project>/code/                 this repository
  efb_proofreader/              the application package (interactive, therefore not a numbered stage)
    static/                     HTML, CSS and ES modules, no build step
  bin/                          Windows scripts (setup, start, stop, doctor)
  env/                          pinned dependencies with hashes, runtime description
  tests/                        pytest suite, synthetic data only
  docs/
  .runtime/                     private Python runtime (not tracked)
<data root>/                    outside the project root, chosen at setup
  config.json                   input folders, port, access token
  test/  production/            two separate workspaces, never mixed
    efb.sqlite3                 the record of decisions
    inputs/<sha256>.pdf         verified working copies
    cache/                      disposable renderings and analyses
    backups/  exports/  logs/
```

`.ps1` files are UTF-8 with BOM (Windows PowerShell 5.1 otherwise misreads Japanese). `.cmd` files are ASCII only.

## 3. Runtime

Python 3.13 (private copy), PyMuPDF 1.28.2, OpenCV (headless), NumPy, Starlette + uvicorn, pydantic, python-docx, lxml, openpyxl, latex2mathml. Plain HTML/CSS/JS in the browser.

Decisions that differ from the original candidate list, with reasons:

| Candidate | Chosen | Reason |
|---|---|---|
| existing Python 3.9.1 | private Python 3.13 | heap corruption reproduced with PyMuPDF on 3.9.1, none on 3.13 |
| FastAPI | Starlette + pydantic | same engine, fewer packages, no OpenTelemetry dependency |
| PDF.js | page images from PyMuPDF plus an SVG overlay | marked proofs are scans without a text layer, so PDF.js offers no selection there; one library then owns every coordinate |
| MathJax | the browser's own MathML | the same MathML is converted to Word equations, so preview and output share one source |

PyMuPDF is not thread-safe. All PDF and OpenCV work runs in worker processes (`workers.py`); the web process never opens a PDF.

## 4. Coordinates (`pdfgeo.py` is the only place that converts)

- **Canonical space**: origin at the top-left corner of the visible CropBox, before rotation; x to the right, y down; unit pt. Every stored or transmitted coordinate is canonical.
- `sheet` is the 1-based PDF page. `side` is `left`, `right` or `single`. `printed` is the folio printed on the paper, a string (`"42"`, `"xiv"`).
- **Quad**: 8 floats `[x_ul,y_ul, x_ur,y_ur, x_ll,y_ll, x_lr,y_lr]`, one per text line fragment, never spanning two lines.
- **Rect**: `[x0,y0,x1,y1]`.
- PDF default user space, MuPDF page space, rotated display space and CSS pixels exist only inside `pdfgeo.py` (Python) and `viewer.js` (browser).

```python
@dataclass(frozen=True)
class SheetGeom:
    width: float; height: float                 # canonical size, pt
    crop: tuple[float, float, float, float]     # CropBox in PDF user space (x0, y0, x1, y1)
    rotation: int                               # 0/90/180/270, clockwise for display
def sheet_geom(page) -> SheetGeom
def canon_to_user(g, x, y) -> tuple[float, float]
def user_to_canon(g, X, Y) -> tuple[float, float]
def canon_to_display(g, x, y) -> tuple[float, float]
def display_to_canon(g, x, y) -> tuple[float, float]
def mupdf_to_canon(g, x, y) -> tuple[float, float]   # for coordinates returned by Page.get_text and friends
def quad_bbox(quad) -> Rect
```

## 5. Modules and their contracts

Pure functions on paths, arrays and plain data. No module below touches the database or HTTP.

### 5.1 `textlayer.py` (clean proof, English original)
```python
def extract_sheet(page) -> SheetText
    # .geom, .chars: list[Char], .lines: list[Line], .leaves: list[Leaf]
    # Char: c, quad, line (index), size, font, bold, italic, sup, sub
    # Line: side, no (1-based within the body of its leaf, None for folio, header, slug), chars range, rect, role
    # Leaf: side, rect, printed, printed_source ("slug"|"folio"|"manual"|None), blank
class ChapterText:            # searchable text of a whole document
    def __init__(self, sheets: list[SheetText])
    def locate(self, quote, before="", after="", sheet=None, side=None, printed=None, edge=None) -> Located
    # Located: status "unique"|"ambiguous"|"none", hits: list[Hit]; Hit: sheet, side, printed, quads, rect,
    #          caret (x, y_top, y_bottom) for insertions, line_no, context_before, context_after, exact (bool), notes
def underlines(page, sheet_text) -> list[Underline]      # typeset underlines (emphasis; useful as index suggestions), fraction bars excluded
    # Underline: text, quads, side, line_no
def to_json / from_json for SheetText
```
Reading order comes from geometry inside one leaf, never from the extraction order. Search ignores line breaks and spaces but maps every hit back to original glyphs. Characters that look alike (full/half width, minus/hyphen, micro sign/mu, superscript, bold) are never merged silently: a hit that needed such folding is returned with `exact=False` and a note.

### 5.2 `registration.py` (clean sheet onto scanned marked sheet)
```python
def match_sheets(marked_path, clean_path, workers=...) -> list[SheetMatch]    # content based; extra sheets allowed on either side
    # SheetMatch: marked_sheet, clean_sheet|None, confidence, alternatives, reason
def register_sheet(marked_path, marked_sheet, clean_path, clean_sheet) -> Registration
class Registration:           # clean canonical -> marked canonical
    def map_point(x, y), map_quad(quad), inverse_point(x, y)
    metrics: residuals on held-out patches (median, p95, max, count), tolerance, ok, weak_regions
    def to_json(), from_json()
def check_location(marked_path, marked_sheet, clean_path, clean_sheet, registration, quads) -> LocalCheck
    # local agreement between print and scan at one place: score, dx, dy (pt), verdict "match"|"different"|"unclear"
```

### 5.3 `ink.py` (editor's handwriting on scans; existing PDF annotations on non-scans)
```python
def detect_marks(marked_path, sheet, clean_path=None, clean_sheet=None, registration=None) -> list[Mark]
    # Mark: rect, parts (rects), colour "red"|"pencil"|"other", tip (x, y)|None, near (clean quads or None), near_text, confidence
def read_annotations(path) -> list[ExistingAnnot]        # type, contents, author id, dates, rect, quads, reply_to, group, state, colour
```

### 5.4 `pdf_export.py` and `pdf_verify.py`
```python
@dataclass
class AnnotOp:
    id: str; op: str            # replace|delete|insert|underline|equation|index|query|reply
    sheet: int; quads: list; caret: tuple|None; rect: Rect|None
    new_text: str; popup: str; callout: str
def build(src_copy, out_path, ops, style, test_stamp: str|None) -> BuildReport   # appended update on a copy; the source bytes stay a prefix of the output
def verify(src, out, ops) -> VerifyReport      # independent re-read: old annotations, links, text, images, boxes, raster with and without annotations
```

### 5.5 `word_export.py`, `math_omml.py`, `excel_export.py`
```python
def tex_to_mathml(tex) -> str ; def mathml_to_omml(mathml) -> lxml element ; def tex_to_omml(tex) -> element
def build_internal(rows, meta, out_path, paper="Letter")     # page order: original / current / proposal / reason / decision
def build_submission(rows, meta, out_path, paper="Letter")   # only what the publisher needs; no internal reasons
def build_xlsx(rows, meta, out_path)
```

### 5.6 `bilingual.py` (English original to Japanese proof)
```python
def chapter_ranges(english_path) -> dict[str, (first_sheet, last_sheet)]
def align_chapter(english_path, en_range, clean_sheets: list[SheetText], bilingual_docx=None) -> list[Segment]
    # Segment: jp {sheet, side, line0, line1, rect}, en {sheet, rect}, score, method; monotone, gaps left as gaps
```

### 5.7 `store.py`, `importer.py`, `backup.py`, `workers.py`, `server.py`, `security.py`, `config.py`, `cli.py`
Owned by the integrator. `store.py` is the only module that writes the database.

## 6. Record of decisions (SQLite)

Rollback journal, `synchronous=EXTRA`, `foreign_keys=ON`, one writer. Tables: `documents`, `chapter_sources`, `leaves`, `sheet_maps`, `items`, `decisions`, `anchors`, `notes`, `terms`, `events`, `imports`, `exports`, `settings`, `ui_state`, `meta`.

- `events` is append-only (enforced by triggers) and written in the same transaction as the change it describes. Undo is a new event.
- Each decision carries a `revision`. A write names the revision it was based on; a mismatch stores the losing version as a `conflict` event and returns both.
- Decision: `pending | accepted | rejected | held`. Position: `missing | ambiguous | proposed | verified | stale`. Output route: `pdf | word | both`.
- An imported candidate is immutable. The adopted wording is stored apart from it.

## 7. HTTP API (JSON, same origin only)

All calls need the session cookie; writes also need the header `X-EFB: 1`. Errors: `{"error": {"code": "...", "message": "<Japanese, for the user>", "detail": {...}}}`.

```
GET  /api/state                       workspace, chapters, settings, last position, running jobs
GET  /api/chapters/{ch}               sources, sheets, leaves
GET  /api/chapters/{ch}/items         {"items": [Item]}
GET  /api/chapters/{ch}/notes         {"notes": [Note]}
GET  /api/chapters/{ch}/segments      {"segments": [...], "gaps": [...]}
GET  /api/doc/{sha}/sheet/{n}/image?s=<px per pt>      rendered sheet; the server may return a smaller scale than asked (scans have a native limit)
GET  /api/doc/{sha}/sheet/{n}/text                     characters, lines, leaves in canonical coordinates
                                       (for a scan: the clean text mapped through the registration, "mapped": true)
POST /api/items/{uid}/decision        {action: accept|reject|hold|reset|edit, revision, final?, route?, seen?: {"anchor_revision": n}} -> {"item": Item}
POST /api/items                       {ch, kind, doc, sheet, side, range?: {from, to}, rect?, edge?, quote?, target?, reason?, term?, english?, english_sheet?, priority?, accept?} -> {"item": Item}
                                       doc: sha of the document on screen; range: character indexes of that sheet's /text (end exclusive); the server computes quote, context and quads
POST /api/items/{uid}/anchor          {revision, confirm: true} or {revision, doc, sheet, side, range? | rect?} -> {"item": Item}
GET  /api/items/{uid}/history         {"events": [...]}
POST /api/notes                       {ch, sheet, side, rect} a mark the detection missed -> {"note": Note}
POST /api/notes/{uid}                 {status?, transcription?, reply?, revision} -> {"note": Note}
POST /api/undo                        {event_id?} -> {"entity": "item"|"note", "uid", "undone", "item"|"note": {...}}
POST /api/position                    any subset of {ch, mode, item, note, filters, view}
POST /api/settings                    {key: value, ...}
POST /api/math                        {tex} -> {"mathml": "..."} or error with the reason
POST /api/import/preview?name=        raw file bytes as body -> {token, sha256, lines, counts {new, same, changed, other_version, without_place}, per_chapter, errors [{line, id, messages}], warnings [{line, id, message}]}
POST /api/import/commit               {token, allow_partial?} -> {added, same, conflicts, job}
GET  /api/chapters/{ch}/conflicts     {"conflicts": [{id, item_uid, ext_id, existing, incoming}]}
POST /api/conflicts/{id}              {use_incoming: bool}
GET  /api/chapters/{ch}/output        what would be exported: {included: [uid], excluded: [{uid, reasons: [..], text}], open: {pending, held, notes}, blockers: [{code, message}]}
POST /api/exports                     {ch, kinds: ["pdf", "submission", "internal", "excel"], purpose: "preview"|"trial"|"candidate"} -> {"job": Job}
GET  /api/exports?ch=                 {"exports": [{id, ts, ch, kind, name, state, checks, items, thumbs: n}]}
GET  /api/exports/{id}/file           download ; POST /api/exports/{id}/reveal shows it in Explorer ; GET /api/exports/{id}/thumb/{n} changed place n
GET  /api/jobs/{id}                   Job
POST /api/sheet-map                   {ch, marked_sheet, clean_sheet|null} user's own pairing ; POST /api/leaf {doc, sheet, side, printed?, in_scope?}
POST /api/chapters/{ch}/analyse       {force?: bool} -> {"job": Job}
GET  /api/backups ; POST /api/backup {} ; POST /api/restore/check {name} ; POST /api/restore {name}
GET  /api/diagnostics ; POST /api/shutdown
```

A 409 `revision_conflict` carries `detail: {uid, entity, current: Item|Note, attempt: {...}, event}`.

### Shapes
```jsonc
// Item
{"uid": 12, "id": "D01", "chapter": "ch01", "kind": "replace", "origin": "import", "source": "synthetic", "priority": "B",
 "printed": "10", "sheet": 1, "side": "left", "english": "", "english_sheet": null, "locator": "",
 "quote": "...", "before": "...", "after": "...", "edge": null, "target": "...", "reason": "...", "term": null,
 "decision": {"status": "pending", "edited": false, "final": {"target": "..."}, "route": "both", "revision": 0, "updated_at": null, "needs_recheck": false},
 "position": "proposed",
 "anchors": {"clean": Anchor, "marked": Anchor}, "flags": ["duplicate:D06"]}
// Anchor
{"doc": "<sha256>", "sheet": 1, "side": "left", "printed": "10", "quads": [[...8]], "rect": [..4], "caret": null, "line_no": 1,
 "method": "text|registered|manual", "status": "proposed", "score": 0.98, "residual_pt": 0.3, "revision": 1}
// Note (editor mark)
{"uid": 3, "chapter": "ch01", "origin": "ink|annotation", "colour": "red", "sheet": 6, "side": "left", "printed": "8",
 "rect": [..4], "parts": [[..4]], "near_text": "...", "contents": null, "author": null, "reply_to": null,
 "status": "open|agreed|needs_reply|replied|reference|held", "transcription": "", "reply": "", "revision": 0}
```

## 8. Annotation style (defaults, configurable)

The editor writes in red on paper, so red is reserved for the editor. Corrections are blue (strike-out, insertion mark, margin callout), index terms a green box (not an underline: the typography itself may use underlines for emphasis), equations a purple frame with a sheet reference, replies orange. Shape and the item ID carry the meaning; colour is never the only cue.

### `GET /api/state`
```jsonc
{"app": {"version": "0.1.0", "schema": 1},
 "workspace": {"kind": "test|production|demo", "label": "試験"},
 "chapters": [{
   "ch": "ch03", "title": "第3章",
   "sources": {"marked": {"sha": "...", "name": "...", "sheets": 12, "kind": "scan|vector"}, "clean": {"sha": "...", "name": "...", "sheets": 12}},
   "ready": {"text": true, "registration": {"done": 12, "total": 12, "weak": 0}, "ink": true, "segments": true},
   "counts": {
     "items": {"total": 30, "pending": 20, "accepted": 5, "rejected": 2, "held": 3},
     "notes": {"total": 40, "open": 38, "agreed": 0, "needs_reply": 2, "replied": 0, "reference": 0, "held": 0},
     "position": {"missing": 1, "ambiguous": 2, "proposed": 20, "verified": 5, "stale": 0},
     "index": {"accepted": 12, "pending": 9, "marks": 14, "pages": 24, "per_page": 0.5},
     "exportable": 4, "blocked": 1},
   "last_saved": "2026-12-24T11:02:03-05:00", "warnings": [{"code": "...", "message": "..."}]}],
 "english": {"sha": "...", "sheets": 300},
 "settings": {}, "position": {"ch": "ch03", "mode": "proof", "item": 12, "note": null, "filters": {}, "view": {}},
 "jobs": [{"id": "j1", "kind": "analyse", "ch": "ch03", "done": 3, "total": 12, "state": "running|done|failed", "message": ""}]}
```

### `GET /api/chapters/{ch}`
```jsonc
{"ch": "ch03", "title": "第3章",
 "marked": {"sha": "...", "kind": "scan", "sheets": [
   {"sheet": 1, "width": 1000.0, "height": 700.0, "clean_sheet": 1, "map": "auto|confirmed|none|manual",
    "leaves": [{"side": "left", "printed": "40", "rect": [0,0,0,0], "blank": false, "in_scope": false},
               {"side": "right", "printed": "41", "rect": [0,0,0,0], "blank": false, "in_scope": true}]}]},
 "clean": {"sha": "...", "sheets": [{"sheet": 1, "width": 900.0, "height": 640.0, "marked_sheet": 1, "leaves": []}]},
 "english": {"sha": "...", "range": [61, 84], "sheets": {"61": {"width": 432.0, "height": 648.0}}},
 "warnings": []}
```

### `GET /api/doc/{sha}/sheet/{n}/text`
```jsonc
{"sheet": 1, "width": 1000.0, "height": 700.0, "mapped": true,
 "leaves": [{"side": "left", "printed": "40", "rect": [0,0,0,0]}],
 "lines": [{"side": "left", "no": 1, "rect": [0,0,0,0], "from": 0, "to": 34}],
 "chars": [["本", 100.1, 200.2, 109.3, 209.4]]}   // char and its bounding box, in reading order; lines index into it
```

### `GET /api/chapters/{ch}/segments`
```jsonc
{"segments": [{"jp": {"sheet": 1, "side": "right", "line0": 1, "line1": 6, "rect": [0,0,0,0]}, "en": {"sheet": 61, "rect": [0,0,0,0]}, "score": 0.8, "method": "draft|tokens"}]}
// jp coordinates refer to the clean sheet
```
