"""Plain data shared by the analysis modules. Coordinates are canonical (see pdfgeo)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from .pdfgeo import Quad, Rect, SheetGeom


@dataclass
class Char:
    c: str
    quad: Quad
    line: int  # index into SheetText.lines
    font: str = ""
    size: float = 0.0
    bold: bool = False
    italic: bool = False
    sup: bool = False
    sub: bool = False


@dataclass
class Line:
    side: str  # left | right | single
    start: int  # chars[start:end], in reading order
    end: int
    rect: Rect
    role: str = "body"  # body | header | folio | slug | mark (crop-mark area) | figure
    no: int | None = None  # 1-based line number inside the body of its leaf


@dataclass
class Leaf:
    side: str
    rect: Rect  # trimmed page area on the sheet
    printed: str | None = None
    printed_source: str | None = None  # slug | folio | manual
    blank: bool = False


@dataclass
class SheetText:
    sheet: int  # 1-based
    geom: SheetGeom
    leaves: list[Leaf] = field(default_factory=list)
    lines: list[Line] = field(default_factory=list)
    chars: list[Char] = field(default_factory=list)

    def line_text(self, line: Line) -> str:
        return "".join(ch.c for ch in self.chars[line.start:line.end])

    def leaf(self, side: str) -> Leaf | None:
        return next((lf for lf in self.leaves if lf.side == side), None)

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["geom"] = asdict(self.geom)
        d["chars"] = [[c.c, [round(v, 2) for v in c.quad], c.line, c.font, round(c.size, 2), int(c.bold) | int(c.italic) << 1 | int(c.sup) << 2 | int(c.sub) << 3] for c in self.chars]
        return d

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "SheetText":
        g = dict(d["geom"])
        g["crop"] = tuple(g["crop"])
        return cls(
            sheet=d["sheet"],
            geom=SheetGeom(**g),
            leaves=[Leaf(**x) for x in d["leaves"]],
            lines=[Line(**x) for x in d["lines"]],
            chars=[Char(c, q, ln, f, s, bool(b & 1), bool(b & 2), bool(b & 4), bool(b & 8)) for c, q, ln, f, s, b in d["chars"]],
        )
