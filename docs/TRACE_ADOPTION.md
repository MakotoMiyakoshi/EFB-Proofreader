# TRACE adoption record

| Field | Value |
| --- | --- |
| Rulebook | [TRACE Rulebook](https://github.com/MakotoMiyakoshi/Topologically-Ranked-Analysis-Convention-for-Execution-TRACE) v1.7.2, commit `1c53289feae45d2b59d590b50321c2c2ce03a9dc` |
| Adopted | 2026-12-24T11:36:30-05:00 |
| Source snapshot | Git commit `be346f18cf7b28fe68736ec65ca2d4ffeb25458e` of this repository, covering all numbered scripts and their names |
| MATLAB Profile | not applicable, the project contains no MATLAB code |
| Reference environment | Windows 11, private CPython and packages as pinned in `env/` |

How the rules apply here:

- The interactive application is not a stage and has no number (E1, L4). It lives in the package `efb_proofreader/` and never writes into the project root.
- Decisions, backups and results are user data, not outputs of a stage. They are kept outside the project root.
- `p0000_downloaded` is an input node and is only read (L5, O4).
- No order or dependency list of stages is kept in any document (D5).
