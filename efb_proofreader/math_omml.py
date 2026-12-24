"""TeX -> MathML -> OMML (editable Word equations).

One MathML string is the common source: the browser shows it as the preview and
`mathml_to_omml` turns the very same string into a Word equation.

    tex_to_mathml(tex)      -> str              canonical MathML (display block)
    mathml_to_omml(mathml)  -> lxml element     <m:oMath>
    tex_to_omml(tex)        -> lxml element     both steps
    check_roundtrip(tex)    -> RoundTrip        compares source, MathML and OMML symbol by symbol
    omml_sequence(element)  -> list[str]        also usable on a document that Word saved again
    PREVIEW_CSS             rules the preview needs (the browser ignores several MathML attributes)

How the first step works. latex2mathml is good at structure (fractions, scripts, roots,
tables) but it passes unknown commands through as text, invents equation numbers, drops table
rows that end in an empty cell and resolves nested fonts wrongly. So the source is first read by
a strict lexer: every symbol is resolved here to a character plus style and handed over as one
private-use character ("atom"), only structural commands are left as TeX. Afterwards the atoms
are put back into the tree. An atom that is missing or doubled is an error, never a silent loss.

Conventions (documented because Word and TeX differ):
  - Latin and lower-case Greek letters are italic, upper-case Greek is upright (\\varGamma italic).
  - \\mathrm and \\mathbf also act on Greek letters and on nabla/partial (as in unicode-math).
  - \\bm and \\boldsymbol keep the shape and add weight: italic -> bold italic, upright -> bold.
  - An unescaped % is refused, because TeX would drop the rest of the line.
  - \\big( ... \\big) pairs become growing delimiters; single \\big| keeps its normal size.
  - Negative spaces exist only in the preview; Word has no such character.
"""

from __future__ import annotations

import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field

from lxml import etree

MATHML_NS = "http://www.w3.org/1998/Math/MathML"
OMML_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

MATH_FONT = "Cambria Math"
TEXT_FONT_EAST_ASIA = "Yu Mincho"

#: Attribute selectors only, so that the page needs no inline style and no extra classes.
PREVIEW_CSS = """
math { font-size: 1.15em; }
math mtext { font-family: "Cambria", "Yu Mincho", serif; }
math [mathvariant="bold"], math [mathvariant="bold-italic"] { font-weight: bold; }
math mtext[mathvariant="italic"], math mtext[mathvariant="bold-italic"] { font-style: italic; }
math mtd[columnalign="left"] { text-align: -webkit-left; }
math mtd[columnalign="right"] { text-align: -webkit-right; }
math mtd[columnalign="center"] { text-align: -webkit-center; }
math mtable[columnspacing="0em"] > mtr > mtd { padding-left: 0; padding-right: 0; }
math mtable[columnspacing="0em"] > mtr > mtd:nth-child(2n+3) { padding-left: 2em; }
math menclose[notation="box"] { border: 1px solid currentColor; padding: 0.2em; }
math menclose[notation="top"] { border-top: 0.06em solid currentColor; padding-top: 0.1em; }
math menclose[notation="bottom"] { border-bottom: 0.06em solid currentColor; padding-bottom: 0.1em; }
math menclose[notation="updiagonalstrike"] { background: linear-gradient(to top left, transparent calc(50% - 0.06em), currentColor calc(50% - 0.04em), currentColor calc(50% + 0.04em), transparent calc(50% + 0.06em)); }
math menclose[notation="downdiagonalstrike"] { background: linear-gradient(to top right, transparent calc(50% - 0.06em), currentColor calc(50% - 0.04em), currentColor calc(50% + 0.04em), transparent calc(50% + 0.06em)); }
""".strip()


class MathError(ValueError):
    """The formula cannot be converted faithfully. `str(error)` is a Japanese sentence for the user."""

    def __init__(self, message: str, command: str | None = None):
        super().__init__(message)
        self.command = command


# --------------------------------------------------------------------------- symbol tables

_GREEK_LOWER = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ϵ", "varepsilon": "ε", "zeta": "ζ", "eta": "η",
    "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ", "varkappa": "ϰ", "lambda": "λ", "mu": "μ", "nu": "ν",
    "xi": "ξ", "omicron": "ο", "pi": "π", "varpi": "ϖ", "rho": "ρ", "varrho": "ϱ", "sigma": "σ", "varsigma": "ς",
    "tau": "τ", "upsilon": "υ", "phi": "ϕ", "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω",
}
_GREEK_UPPER = {
    "Alpha": "Α", "Beta": "Β", "Gamma": "Γ", "Delta": "Δ", "Epsilon": "Ε", "Zeta": "Ζ", "Eta": "Η", "Theta": "Θ",
    "Iota": "Ι", "Kappa": "Κ", "Lambda": "Λ", "Mu": "Μ", "Nu": "Ν", "Xi": "Ξ", "Omicron": "Ο", "Pi": "Π", "Rho": "Ρ",
    "Sigma": "Σ", "Tau": "Τ", "Upsilon": "Υ", "Phi": "Φ", "Chi": "Χ", "Psi": "Ψ", "Omega": "Ω",
}
# upright symbols that behave like a letter
_ORD = {
    "infty": "∞", "partial": "∂", "nabla": "∇", "hbar": "ℏ", "hslash": "ℏ", "ell": "ℓ", "Re": "ℜ", "Im": "ℑ", "wp": "℘",
    "aleph": "ℵ", "beth": "ℶ", "forall": "∀", "exists": "∃", "nexists": "∄", "neg": "¬", "lnot": "¬", "emptyset": "∅",
    "varnothing": "∅", "angle": "∠", "measuredangle": "∡", "degree": "°", "prime": "′", "dprime": "″", "top": "⊤",
    "bot": "⊥", "S": "§", "P": "¶", "AA": "Å", "aa": "å", "square": "□", "Box": "□", "triangle": "△", "bigstar": "★",
    "ldots": "…", "dots": "…", "dotsc": "…", "dotso": "…", "cdots": "⋯", "dotsb": "⋯", "dotsm": "⋯", "dotsi": "⋯",
    "vdots": "⋮", "ddots": "⋱", "%": "%", "#": "#", "$": "$", "&": "&", "_": "_", "surd": "√", "micro": "µ",
    "textmu": "µ", "textdegree": "°", "permil": "‰", "textperthousand": "‰", "pounds": "£", "copyright": "©",
    "clubsuit": "♣", "diamondsuit": "♢", "heartsuit": "♡", "spadesuit": "♠", "flat": "♭", "natural": "♮", "sharp": "♯",
    "backslash": "\\", "mho": "℧", "ohm": "Ω", "complement": "∁",
}
_BIN = {
    "pm": "±", "mp": "∓", "times": "×", "div": "÷", "cdot": "⋅", "ast": "∗", "star": "⋆", "circ": "∘", "bullet": "∙",
    "oplus": "⊕", "ominus": "⊖", "otimes": "⊗", "oslash": "⊘", "odot": "⊙", "wedge": "∧", "land": "∧", "vee": "∨",
    "lor": "∨", "cap": "∩", "cup": "∪", "uplus": "⊎", "sqcap": "⊓", "sqcup": "⊔", "setminus": "∖", "wr": "≀",
    "amalg": "⨿", "dagger": "†", "ddagger": "‡", "dag": "†", "ddag": "‡", "centerdot": "⋅", "diamond": "⋄",
    "boxtimes": "⊠", "boxplus": "⊞", "ltimes": "⋉", "rtimes": "⋊", "dotplus": "∔",
}
_REL = {
    "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥", "leqslant": "⩽", "geqslant": "⩾", "leqq": "≦", "geqq": "≧",
    "ne": "≠", "neq": "≠", "lt": "<", "gt": ">", "ll": "≪", "gg": "≫", "lll": "⋘", "ggg": "⋙", "approx": "≈",
    "approxeq": "≊", "sim": "∼", "simeq": "≃", "cong": "≅", "equiv": "≡", "propto": "∝", "varpropto": "∝",
    "asymp": "≍", "doteq": "≐", "triangleq": "≜", "coloneqq": "≔", "eqqcolon": "≕", "lesssim": "≲", "gtrsim": "≳",
    "lessgtr": "≶", "gtrless": "≷", "in": "∈", "ni": "∋", "notin": "∉", "subset": "⊂", "supset": "⊃", "subseteq": "⊆",
    "supseteq": "⊇", "subsetneq": "⊊", "supsetneq": "⊋", "sqsubseteq": "⊑", "sqsupseteq": "⊒", "perp": "⟂",
    "parallel": "∥", "nparallel": "∦", "mid": "∣", "nmid": "∤", "vdash": "⊢", "dashv": "⊣", "models": "⊨",
    "vDash": "⊨", "prec": "≺", "succ": "≻", "preceq": "⪯", "succeq": "⪰", "therefore": "∴", "because": "∵",
    "to": "→", "rightarrow": "→", "leftarrow": "←", "gets": "←", "leftrightarrow": "↔", "Rightarrow": "⇒",
    "Leftarrow": "⇐", "Leftrightarrow": "⇔", "implies": "⟹", "impliedby": "⟸", "iff": "⟺", "longrightarrow": "⟶",
    "longleftarrow": "⟵", "longleftrightarrow": "⟷", "Longrightarrow": "⟹", "Longleftarrow": "⟸",
    "Longleftrightarrow": "⟺", "mapsto": "↦", "longmapsto": "⟼", "uparrow": "↑", "downarrow": "↓", "updownarrow": "↕",
    "Uparrow": "⇑", "Downarrow": "⇓", "nearrow": "↗", "searrow": "↘", "swarrow": "↙", "nwarrow": "↖",
    "rightleftharpoons": "⇌", "leftrightharpoons": "⇋", "rightharpoonup": "⇀", "rightharpoondown": "⇁",
    "leftharpoonup": "↼", "leftharpoondown": "↽", "hookrightarrow": "↪", "hookleftarrow": "↩", "leadsto": "⇝",
    "rightsquigarrow": "⇝", "bowtie": "⋈", "smile": "⌣", "frown": "⌢", "between": "≬",
}
_DELIMS = {
    "(": "(", ")": ")", "[": "[", "]": "]", "|": "|", "/": "/", "<": "⟨", ">": "⟩", ".": "", "\\{": "{", "\\}": "}",
    "\\|": "‖", "\\lbrace": "{", "\\rbrace": "}", "\\lbrack": "[", "\\rbrack": "]", "\\langle": "⟨", "\\rangle": "⟩",
    "\\vert": "|", "\\lvert": "|", "\\rvert": "|", "\\Vert": "‖", "\\lVert": "‖", "\\rVert": "‖", "\\lfloor": "⌊",
    "\\rfloor": "⌋", "\\lceil": "⌈", "\\rceil": "⌉", "\\backslash": "\\", "\\uparrow": "↑", "\\downarrow": "↓",
    "\\updownarrow": "↕", "\\lparen": "(", "\\rparen": ")", "\\llbracket": "⟦", "\\rrbracket": "⟧", "⟨": "⟨", "⟩": "⟩",
    "‖": "‖", "\\Uparrow": "⇑", "\\Downarrow": "⇓",
}
_OPENERS = set("([{⟨⌊⌈⟦")
_CLOSERS = set(")]}⟩⌋⌉⟧")
_BIGOPS = {
    "sum": "∑", "prod": "∏", "coprod": "∐", "bigcup": "⋃", "bigcap": "⋂", "bigoplus": "⨁", "bigotimes": "⨂",
    "bigodot": "⨀", "bigvee": "⋁", "bigwedge": "⋀", "biguplus": "⨄", "bigsqcup": "⨆",
}
_INTEGRALS = {
    "int": "∫", "iint": "∬", "iiint": "∭", "iiiint": "⨌", "oint": "∮", "oiint": "∯", "oiiint": "∰",
    "varointclockwise": "∲", "ointctrclockwise": "∳",
}
_FUNCTIONS = (
    "arccos arcsin arctan arccot arg cos cosh cot coth csc deg dim exp hom ker lg ln log sec sech csch sin sinh tan tanh"
).split()
_LIMIT_FUNCTIONS = {
    "lim": "lim", "max": "max", "min": "min", "sup": "sup", "inf": "inf", "det": "det", "gcd": "gcd", "Pr": "Pr",
    "limsup": "lim sup", "liminf": "lim inf", "argmax": "arg max", "argmin": "arg min",
}
_SPACES = {
    ",": 0.167, "thinspace": 0.167, ":": 0.222, ">": 0.222, "medspace": 0.222, ";": 0.278, "thickspace": 0.278,
    "enspace": 0.5, "enskip": 0.5, "quad": 1.0, "qquad": 2.0, " ": 0.25, "space": 0.25, "nobreakspace": 0.25,
    "!": -0.167, "negthinspace": -0.167, "negmedspace": -0.222, "negthickspace": -0.278,
}
# name: (character in MathML, stretchy, OMML object, character in OMML); bars are drawn as <menclose notation=...>
_OVER = {
    "hat": ("^", False, "acc", "\u0302"), "widehat": ("\u0302", True, "acc", "\u0302"),
    "tilde": ("˜", False, "acc", "\u0303"), "widetilde": ("˜", True, "acc", "\u0303"),
    "bar": ("¯", False, "acc", "\u0305"), "overline": ("top", True, "bar", "top"),
    "vec": ("\u20d7", False, "acc", "\u20d7"), "overrightarrow": ("→", True, "acc", "\u20d7"),
    "overleftarrow": ("←", True, "acc", "\u20d6"), "overleftrightarrow": ("↔", True, "acc", "\u20e1"),
    "dot": ("˙", False, "acc", "\u0307"), "ddot": ("¨", False, "acc", "\u0308"),
    "dddot": ("\u20db", False, "acc", "\u20db"), "ddddot": ("\u20dc", False, "acc", "\u20dc"),
    "acute": ("´", False, "acc", "\u0301"), "grave": ("`", False, "acc", "\u0300"),
    "check": ("ˇ", False, "acc", "\u030c"), "widecheck": ("ˇ", True, "acc", "\u030c"),
    "breve": ("˘", False, "acc", "\u0306"), "mathring": ("˚", False, "acc", "\u030a"),
    "overbrace": ("⏞", True, "group", "⏞"), "overbracket": ("⎴", True, "group", "⎴"), "overparen": ("⏜", True, "group", "⏜"),
}
_UNDER = {
    "underline": ("bottom", True, "bar", "bot"), "underbar": ("bottom", True, "bar", "bot"), "underbrace": ("⏟", True, "group", "⏟"),
    "underbracket": ("⎵", True, "group", "⎵"), "underparen": ("⏝", True, "group", "⏝"),
}
_ACCENT_BY_CHAR = {("over", v[0]): v for v in _OVER.values()} | {("under", v[0]): v for v in _UNDER.values()}

_FONTS = {  # command: (shape or None = as in the source, alphabet)
    "mathrm": ("p", ""), "mathup": ("p", ""), "mathbf": ("b", ""), "mathbfup": ("b", ""), "mathit": ("i", ""),
    "mathbfit": ("bi", ""), "mathnormal": (None, ""), "mathcal": ("p", "script"), "mathscr": ("p", "script"),
    "mathfrak": ("p", "fraktur"), "mathbb": ("p", "double-struck"), "Bbb": ("p", "double-struck"),
    "mathsf": ("p", "sans-serif"), "mathtt": ("p", "monospace"),
}
_OLD_FONTS = {"rm": "mathrm", "bf": "mathbf", "it": "mathit", "cal": "mathcal", "sf": "mathsf", "tt": "mathtt", "frak": "mathfrak"}
_TEXT_COMMANDS = {
    "text": "p", "textrm": "p", "textnormal": "p", "textup": "p", "textmd": "p", "mbox": "p", "hbox": "p",
    "textbf": "b", "textit": "i", "emph": "i",
}
_BIG = re.compile(r"\\(?:big|Big|bigg|Bigg)([lrm]?)$")
_ALIGNED = {"aligned", "align", "align*", "alignat", "alignat*", "alignedat", "split", "flalign", "flalign*"}
_GATHERED = {"gathered", "gather", "gather*", "multline", "multline*"}
_WRAPPERS = {"equation", "equation*", "displaymath", "math"}
_MATRIX_FENCES = {
    "matrix": None, "smallmatrix": None, "pmatrix": ("(", ")"), "bmatrix": ("[", "]"), "Bmatrix": ("{", "}"),
    "vmatrix": ("|", "|"), "Vmatrix": ("‖", "‖"),
}
_INTEGRAL_CHARS = set(_INTEGRALS.values())
_BIGOP_CHARS = _INTEGRAL_CHARS | set(_BIGOPS.values())
_REL_CHARS = set(_REL.values()) | {"=", ":"}
_SIGNS = set("+−±∓")
_NO_SPACE_OPS = set("/|‖\\")

_COMMANDS: dict[str, tuple[str, str]] = {}
for _table, _kind in ((_GREEK_LOWER, "lower"), (_GREEK_UPPER, "upper"), (_ORD, "ord"), (_BIN, "op"), (_REL, "op")):
    for _name, _char in _table.items():
        _COMMANDS.setdefault("\\" + _name, (_kind, _char))
for _name, _char in _GREEK_UPPER.items():
    _COMMANDS["\\var" + _name] = ("varupper", _char)
    _COMMANDS["\\up" + _name.lower()] = ("upright", _GREEK_LOWER.get(_name.lower(), _char))
    _COMMANDS["\\Up" + _name.lower()] = ("upright", _char)
_COMMANDS["\\imath"] = ("lower", "ı")
_COMMANDS["\\jmath"] = ("lower", "ȷ")
_COMMANDS["\\colon"] = ("punct", ":")

# ------------------------------------------------------------- mathematical alphanumeric symbols

_LATIN = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_GREEK_BLOCK = "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡϴΣΤΥΦΧΨΩ∇αβγδεζηθικλμνξοπρςστυφχψω∂ϵϑϰϕϱϖ"
_LATIN_BASES = {
    ("b", ""): 0x1D400, ("i", ""): 0x1D434, ("bi", ""): 0x1D468, ("p", "script"): 0x1D49C, ("b", "script"): 0x1D4D0,
    ("p", "fraktur"): 0x1D504, ("p", "double-struck"): 0x1D538, ("b", "fraktur"): 0x1D56C, ("p", "sans-serif"): 0x1D5A0,
    ("b", "sans-serif"): 0x1D5D4, ("i", "sans-serif"): 0x1D608, ("bi", "sans-serif"): 0x1D63C, ("p", "monospace"): 0x1D670,
}
_LATIN_HOLES = {
    ("i", ""): {"h": "ℎ"},
    ("p", "script"): {"B": "ℬ", "E": "ℰ", "F": "ℱ", "H": "ℋ", "I": "ℐ", "L": "ℒ", "M": "ℳ", "R": "ℛ", "e": "ℯ", "g": "ℊ", "o": "ℴ"},
    ("p", "fraktur"): {"C": "ℭ", "H": "ℌ", "I": "ℑ", "R": "ℜ", "Z": "ℨ"},
    ("p", "double-struck"): {"C": "ℂ", "H": "ℍ", "N": "ℕ", "P": "ℙ", "Q": "ℚ", "R": "ℝ", "Z": "ℤ"},
}
_GREEK_BASES = {("b", ""): 0x1D6A8, ("i", ""): 0x1D6E2, ("bi", ""): 0x1D71C, ("b", "sans-serif"): 0x1D756, ("bi", "sans-serif"): 0x1D790}
_DIGIT_BASES = {("b", ""): 0x1D7CE, ("p", "double-struck"): 0x1D7D8, ("p", "sans-serif"): 0x1D7E2, ("b", "sans-serif"): 0x1D7EC, ("p", "monospace"): 0x1D7F6}

_TO_ALNUM: dict[tuple[str, str, str], str] = {}
for _key, _base in _LATIN_BASES.items():
    for _n, _c in enumerate(_LATIN):
        _TO_ALNUM[(_c, *_key)] = _LATIN_HOLES.get(_key, {}).get(_c, chr(_base + _n))
for _key, _base in _GREEK_BASES.items():
    for _n, _c in enumerate(_GREEK_BLOCK):
        _TO_ALNUM[(_c, *_key)] = chr(_base + _n)
for _key, _base in _DIGIT_BASES.items():
    for _n in range(10):
        _TO_ALNUM[(str(_n), *_key)] = chr(_base + _n)
_TO_ALNUM[("ı", "i", "")] = "𝚤"
_TO_ALNUM[("ȷ", "i", "")] = "𝚥"
# The letterlike characters ℜ, ℑ stay symbols of their own (\Re, \Im), all others are decoded.
_FROM_ALNUM = {v: k for k, v in _TO_ALNUM.items() if v not in "ℜℑ"}
#: characters whose slant matters (everything else is only plain or bold)
_LETTERS = set(_LATIN) | set(_GREEK_BLOCK) | {"ı", "ȷ"}

_CJK = re.compile(
    "[\u2e80-\u2fdf\u3000-\u30ff\u3105-\u312f\u31a0-\u4dbf\u4e00-\u9fff\ua000-\ua4cf\uac00-\ud7af\uf900-\ufaff\ufe30-\ufe4f"
    "\uff00-\uffef\U0001f200-\U0001f2ff\U00020000-\U0003ffff]"
)
_VARIATION = re.compile("[\ufe00-\ufe0f\U000e0100-\U000e01ef]")
_APPLY = "\u2061"
_ZWSP = "\u200b"
_ATOM0 = 0xF0000


@dataclass
class _Atom:
    kind: str  # mi mn mo text space func bigop open mid close over under env tag empty nobar enclose phantom
    text: str = ""
    style: str = "p"  # p upright, i italic, b bold, bi bold italic
    scr: str = ""  # alphabet, "" = roman
    attrs: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- step 1: strict lexer

_TOKEN = re.compile(r"\\[A-Za-z]+|\\.|\s+|\d+(?:\.\d+)?|.", re.S)


class _Lexer:
    """Checks the source and rewrites it as pure structure plus atoms for latex2mathml."""

    def __init__(self, tex: str):
        self.toks = _TOKEN.findall(tex)
        self.pos = 0
        self.atoms: list[_Atom] = []
        self.font: tuple[str | None, str] = (None, "")
        self.bold = False
        self.tag: str | None = None
        self.depth = 0

    # -- token access
    def peek(self, skip_space: bool = True) -> str | None:
        if skip_space:
            while self.pos < len(self.toks) and self.toks[self.pos].isspace():
                self.pos += 1
        return self.toks[self.pos] if self.pos < len(self.toks) else None

    def next(self, skip_space: bool = True) -> str | None:
        tok = self.peek(skip_space)
        if tok is not None:
            self.pos += 1
        return tok

    def push_back(self, text: str) -> None:
        self.toks[self.pos:self.pos] = _TOKEN.findall(text)

    def atom(self, kind: str, text: str = "", style: str = "p", scr: str = "", **attrs) -> str:
        if len(self.atoms) >= 0xFFFE:
            raise MathError("数式が長すぎるため変換できません。式を分けてください。")
        self.atoms.append(_Atom(kind, text, style, scr, attrs))
        return chr(_ATOM0 + len(self.atoms) - 1)

    def last_atom(self, pieces: list[str]) -> _Atom | None:
        if pieces and len(pieces[-1]) == 1 and 0 <= ord(pieces[-1]) - _ATOM0 < len(self.atoms):
            return self.atoms[ord(pieces[-1]) - _ATOM0]
        return None

    # -- rows
    def items(self, until: frozenset[str]) -> list[str]:
        """Read items up to (not including) a token of `until`; end of source ends it as well."""
        self.depth += 1
        if self.depth > 60:
            raise MathError("数式の入れ子が深すぎるため変換できません。")
        out: list[str] = []
        try:
            while True:
                tok = self.peek()
                if tok is None or tok in until:
                    return out
                self.pos += 1
                if tok in ("^", "_"):
                    if not out:
                        out.append("{}")
                    out.append(tok + "{" + self.argument(tok) + "}")
                elif tok in ("'", "’"):
                    count = 1
                    while self.peek() in ("'", "’"):
                        self.pos += 1
                        count += 1
                    inner = self.atom("mi", "′" * count)
                    if self.peek() == "^":
                        self.pos += 1
                        inner += self.argument("^")
                    if not out:
                        out.append("{}")
                    out.append("^{" + inner + "}")
                elif tok in ("\\over", "\\atop", "\\choose"):
                    num = "".join(out)
                    den = "".join(self.items(until))
                    return [self.fraction(num, den, bar=tok == "\\over", fence=("(", ")") if tok == "\\choose" else None)]
                elif tok in ("\\displaystyle", "\\textstyle", "\\scriptstyle", "\\scriptscriptstyle"):
                    out.append("{" + tok + " " + "".join(self.items(until)) + "}")
                    return out
                elif tok in ("\\limits", "\\nolimits"):
                    prev = self.last_atom(out)
                    if prev is None or prev.kind not in ("bigop", "func"):
                        raise MathError(f"「{tok}」は ∑ や ∫、lim などの直後に置いてください。", tok)
                    prev.attrs["limits"] = tok == "\\limits"
                    prev.attrs["forced"] = True
                elif tok == "{":
                    out.append("{" + self.group() + "}")
                elif tok.startswith("\\"):
                    piece = self.command(tok, until)
                    if piece:
                        out.append(piece)
                else:
                    out.extend(self.plain(tok))
        finally:
            self.depth -= 1

    def group(self) -> str:
        """Content of a brace group whose opening brace has been read."""
        saved = self.font, self.bold
        pieces = self.items(frozenset({"}"}))
        if self.next() != "}":
            raise MathError("数式の波かっこ { } が閉じていません。")
        self.font, self.bold = saved
        return "".join(pieces)

    def argument(self, owner: str) -> str:
        tok = self.next()
        if tok is None or tok in ("}", "&", "\\\\", "^", "_", "\\right", "\\end"):
            raise MathError(f"「{owner}」の後に必要な内容がありません。", owner)
        if tok == "{":
            return self.group()
        if tok[0].isdigit() and len(tok) > 1:
            self.push_back(tok[1:])
            tok = tok[0]
        if tok.startswith("\\"):
            return self.command(tok, frozenset({"}"}))
        if len(tok) == 1:
            return "".join(self.plain(tok, single=True))
        return "".join(self.plain(tok))

    def raw_group(self, owner: str) -> str:
        """Unparsed text of a brace group."""
        if self.next() != "{":
            raise MathError(f"「{owner}」の後には {{ }} が必要です。", owner)
        depth, out = 1, []
        while True:
            tok = self.next(skip_space=False)
            if tok is None:
                raise MathError("数式の波かっこ { } が閉じていません。", owner)
            depth += (tok == "{") - (tok == "}")
            if depth == 0:
                return "".join(out)
            out.append(tok)

    # -- symbols
    def letter(self, char: str, natural: str) -> str:
        shape, scr = self.font
        style = natural if shape is None else shape
        if self.bold:
            style = {"p": "b", "i": "bi"}.get(style, style)
        if char.isdigit() and style in ("i", "bi"):
            style = "p" if style == "i" else "b"
        if scr and (char, style, scr) not in _TO_ALNUM:
            if (char, "p", scr) in _TO_ALNUM:
                raise MathError(f"「{char}」の太字は、この書体では Word に対応する字がありません。")
            if char in _LETTERS or char.isdigit():
                raise MathError(f"「{char}」には指定された書体（{scr}）の字がありません。")
            scr = ""
        return self.atom("mn" if char.isdigit() else "mi", char, style, scr)

    def symbol(self, char: str) -> str:
        """Upright symbol that is not a letter; only \\boldsymbol changes it (plus \\mathbf for nabla and partial)."""
        bold = self.bold or (char in "∇∂" and self.font[0] in ("b", "bi"))
        return self.atom("mi", char, "b" if bold else "p")

    def operator(self, char: str, cls: str = "op") -> str:
        return self.atom("mo", char, "b" if self.bold else "p", cls=cls)

    def plain(self, tok: str, single: bool = False) -> list[str]:
        if tok[0].isdigit() and tok[0].isascii():
            if self.font == (None, "") and not self.bold:
                return [self.atom("mn", tok)]
            return ["".join(self.letter(c, "p") if c.isdigit() else self.symbol(c) for c in tok)] if single or len(tok) == 1 else [
                self.letter(c, "p") if c.isdigit() else self.symbol(c) for c in tok
            ]
        c = tok
        if c in _FROM_ALNUM:
            base, style, scr = _FROM_ALNUM[c]
            return [self.atom("mn" if base.isdigit() else "mi", base, style, scr)]
        if c in _LATIN:
            return [self.letter(c, "i")]
        if c == "-":
            return [self.operator("−")]
        if c == "*":
            return [self.operator("∗")]
        if c in "=<>+:−±∓×÷∗⋅·" or c in _REL_CHARS:
            return [self.operator(c)]
        if c in ",;":
            return [self.operator(c, "punct")]
        if c in "()[]⟨⟩⌊⌋⌈⌉":
            return [self.operator(c, "open" if c in _OPENERS else "close")]
        if c in "|/‖":
            return [self.operator(c, "tight")]
        if c in ".!?@":
            return [self.symbol(c)]
        if c == "~":
            return [self.atom("space", attrs_width=0.25)]
        if c == "%":
            raise MathError("数式の中の % は \\% と書いてください（TeX では % 以降が無視されます）。", "%")
        if c == "&":
            raise MathError("数式の & は行列や aligned の中でだけ使えます。文字の & は \\& と書いてください。", "&")
        if c == "}":
            raise MathError("数式の閉じ波かっこ } が多すぎます。")
        if c in "$#\"`\\":
            raise MathError(f"数式の中の「{c}」は解釈できません。", c)
        if c in _INTEGRAL_CHARS or c in _BIGOP_CHARS:
            return [self.atom("bigop", c, "b" if self.bold else "p", limits=c not in _INTEGRAL_CHARS)]
        if c in _GREEK_LOWER.values() or c in "ıȷ":
            return [self.letter(c, "i")]
        if c in _GREEK_UPPER.values():
            return [self.letter(c, "p")]
        if _CJK.match(c):
            text = c
            while not single and (nxt := self.peek(skip_space=False)) and (_CJK.match(nxt) or _VARIATION.match(nxt)):
                text += nxt
                self.pos += 1
            while (nxt := self.peek(skip_space=False)) and _VARIATION.match(nxt):
                text += nxt
                self.pos += 1
            return [self.atom("text", text)]
        category = unicodedata.category(c)
        if category in ("Mn", "Me", "Mc"):
            raise MathError("数式の中に結合文字があります。\\vec や \\hat などの命令で書いてください。")
        if category[0] == "C":
            raise MathError(f"数式の中に使えない文字があります（U+{ord(c):04X}）。")
        if category == "Sm":
            return [self.operator(c)]
        return [self.symbol(c)]

    # -- commands
    def command(self, tok: str, until: frozenset[str]) -> str:
        name = tok[1:]
        if name in _SPACES:
            return self.atom("space", attrs_width=_SPACES[name])
        if tok in ("\\{", "\\}", "\\lbrace", "\\rbrace", "\\langle", "\\rangle", "\\lfloor", "\\rfloor", "\\lceil", "\\rceil",
                   "\\lbrack", "\\rbrack", "\\lparen", "\\rparen", "\\llbracket", "\\rrbracket"):
            char = _DELIMS[tok]
            return self.operator(char, "open" if char in _OPENERS else "close")
        if tok in ("\\|", "\\vert", "\\Vert", "\\lvert", "\\rvert", "\\lVert", "\\rVert"):
            return self.operator(_DELIMS[tok], "tight")
        if tok in _COMMANDS:
            kind, char = _COMMANDS[tok]
            if kind == "lower":
                return self.letter(char, "i")
            if kind == "upper":
                return self.letter(char, "p")
            if kind == "varupper":
                saved, self.font = self.font, ("i", "") if self.font[0] is None else self.font
                piece = self.letter(char, "i")
                self.font = saved
                return piece
            if kind == "upright":
                return self.atom("mi", char, "b" if self.bold or self.font[0] in ("b", "bi") else "p")
            if kind == "ord":
                return self.symbol(char)
            return self.operator(char, kind)
        if name in _BIGOPS or name in _INTEGRALS:
            return self.atom("bigop", _BIGOPS.get(name) or _INTEGRALS[name], "b" if self.bold else "p", limits=name in _BIGOPS)
        if name in _FUNCTIONS:
            return self.atom("func", name, "b" if self.bold else "p", limits=False)
        if name in _LIMIT_FUNCTIONS:
            return self.atom("func", _LIMIT_FUNCTIONS[name], "b" if self.bold else "p", limits=True)
        if name in _FONTS:
            return self.styled(lambda: setattr(self, "font", _FONTS[name]), tok)
        if name in ("bm", "boldsymbol", "pmb"):
            def make_bold() -> None:
                self.font, self.bold = (None, ""), True
            return self.styled(make_bold, tok)
        if name in _OLD_FONTS:
            self.font = _FONTS[_OLD_FONTS[name]]
            return ""
        if name in _TEXT_COMMANDS:
            return self.text(self.raw_group(tok), _TEXT_COMMANDS[name])
        if name == "operatorname":
            star = self.peek() == "*"
            if star:
                self.pos += 1
            word = re.sub(r"\\[,;:! ]|~", " ", self.raw_group(tok))
            word = re.sub(r"^\\mathrm\{(.*)\}$", r"\1", word.strip())
            if not re.fullmatch(r"[A-Za-z0-9 \-]+", word):
                raise MathError("\\operatorname の中には英数字だけを書いてください。", tok)
            return self.atom("func", word, "b" if self.bold else "p", limits=star)
        if name in ("frac", "dfrac", "tfrac", "cfrac"):
            piece = self.fraction(self.argument(tok), self.argument(tok))
            style = {"dfrac": "\\displaystyle ", "cfrac": "\\displaystyle ", "tfrac": "\\textstyle "}.get(name)
            return "{" + style + piece + "}" if style else piece
        if name in ("binom", "dbinom", "tbinom"):
            return self.fraction(self.argument(tok), self.argument(tok), bar=False, fence=("(", ")"))
        if name == "sqrt":
            if self.peek() == "[":
                self.pos += 1
                degree = "".join(self.items(frozenset({"]"})))
                if self.next() != "]":
                    raise MathError("\\sqrt[ ] の角かっこが閉じていません。", tok)
                if degree:
                    return "\\sqrt[{" + degree + "}]{" + self.argument(tok) + "}"
            return "\\sqrt{" + self.argument(tok) + "}"
        if name in _OVER or name in _UNDER:
            return self.accent(name, tok)
        if name in ("overset", "stackrel", "underset"):
            mark, base = self.argument(tok), self.argument(tok)
            return "{\\" + ("underset" if name == "underset" else "overset") + "{" + mark + "}{" + base + "}}"
        if name in ("xrightarrow", "xleftarrow"):
            below = ""
            if self.peek() == "[":
                self.pos += 1
                below = "".join(self.items(frozenset({"]"})))
                self.next()
            piece = self.operator("→" if name == "xrightarrow" else "←")
            piece = "\\overset{" + self.argument(tok) + "}{" + piece + "}"
            return "{\\underset{" + below + "}{" + piece + "}}" if below else "{" + piece + "}"
        if name == "left":
            return self.fence(self.delimiter(tok), frozenset({"\\right"}), tok)
        if name == "right":
            raise MathError("\\right に対応する \\left がありません。", tok)
        if name == "middle":
            raise MathError("\\middle は \\left と \\right の間に直接置いてください。", tok)
        if big := _BIG.match(tok):
            return self.big(tok, big.group(1), until)
        if name == "begin":
            return self.environment(self.raw_group(tok).strip())
        if name == "end":
            raise MathError("\\end に対応する \\begin がありません。", tok)
        if name == "substack":
            rows = self.sub_source(self.raw_group(tok), lambda lx: lx.rows(None))
            return self.table("substack", rows, [])
        if name == "not":
            negated = unicodedata.normalize("NFC", self.negation_target() + "\u0338")
            if len(negated) != 1:
                raise MathError("\\not の後の記号には、否定形の文字がありません。", tok)
            return self.operator(negated)
        if name == "bmod":
            return self.atom("space", attrs_width=0.222) + self.atom("mi", "mod") + self.atom("space", attrs_width=0.222)
        if name == "pmod":
            inner = self.atom("mi", "mod") + self.atom("space", attrs_width=0.333) + self.argument(tok)
            return self.atom("space", attrs_width=0.5) + self.fenced("(", inner, ")")
        if name in ("bra", "ket", "braket"):
            left, right = {"bra": ("⟨", "|"), "ket": ("|", "⟩"), "braket": ("⟨", "⟩")}[name]
            return self.fenced(left, self.argument(tok), right)
        if name in ("boxed", "fbox"):
            return "{" + self.atom("enclose", notation="box") + self.argument(tok) + "}"
        if name in ("cancel", "bcancel"):
            kind = "updiagonalstrike" if name == "cancel" else "downdiagonalstrike"
            return "{" + self.atom("enclose", notation=kind) + self.argument(tok) + "}"
        if name == "phantom":
            return "{" + self.atom("phantom") + self.argument(tok) + "}"
        if name in ("mathop", "mathbin", "mathrel", "mathord", "mathopen", "mathclose", "mathinner", "mathpunct", "ensuremath"):
            return "{" + self.argument(tok) + "}"
        if name in ("hspace", "kern", "mkern", "mskip", "mspace", "hskip"):
            return self.atom("space", attrs_width=self.dimension(tok))
        if name == "tag":
            star = self.peek() == "*"
            if star:
                self.pos += 1
            if self.tag is not None:
                raise MathError("1 行に式番号（\\tag）が二つあります。", tok)
            label = self.plain_text(self.raw_group(tok)).strip()
            self.tag = label if star else f"({label})"
            return ""
        if name in ("notag", "nonumber", "relax", "strut", "mathstrut", "allowbreak", "nobreak"):
            return ""
        if name == "label":
            self.raw_group(tok)
            return ""
        if name in ("\\", "cr"):
            raise MathError("改行 \\\\ は aligned などの環境の中でだけ使えます。", tok)
        if name in ("hline", "cline", "hdashline"):
            raise MathError("表の罫線は Word の数式では表せません。画像と指示文で示してください。", tok)
        raise MathError(f"数式の命令「{tok}」には対応していません。つづりを確かめるか、別の書き方にしてください。", tok)

    def styled(self, change, owner: str) -> str:
        saved = self.font, self.bold
        change()
        try:
            return "{" + self.argument(owner) + "}"
        finally:
            self.font, self.bold = saved

    def negation_target(self) -> str:
        tok = self.next()
        if tok == "{":
            inner = self.next()
            if self.next() != "}":
                raise MathError("\\not の後には記号を一つだけ書いてください。", "\\not")
            tok = inner
        if tok in _COMMANDS:
            return _COMMANDS[tok][1]
        if tok and len(tok) == 1:
            return tok
        raise MathError("\\not の後に記号がありません。", "\\not")

    def dimension(self, owner: str) -> float:
        if self.peek() == "{":
            text = self.raw_group(owner)
        else:
            text = ""
            while (tok := self.peek(skip_space=False)) and not re.search(r"(?:em|ex|mu|pt|mm|cm|in)$", text):
                if not re.fullmatch(r"[-.\d a-z]+", tok):
                    break
                text += tok
                self.pos += 1
        match = re.fullmatch(r"\s*(-?\d*\.?\d+)\s*(em|ex|mu|pt|mm|cm|in)\s*", text)
        if not match:
            raise MathError(f"「{owner}」の長さを読み取れません。", owner)
        per_em = {"em": 1.0, "ex": 0.43, "mu": 1 / 18, "pt": 0.1, "mm": 0.2845, "cm": 2.845, "in": 7.227}
        return round(float(match.group(1)) * per_em[match.group(2)], 3)

    def sub_source(self, source: str, read):
        """Parse a stored piece of source with the same atoms and fonts."""
        saved = self.toks, self.pos
        self.toks, self.pos = _TOKEN.findall(source), 0
        try:
            result = read(self)
            if self.peek() is not None:
                raise MathError(f"数式の「{self.peek()}」の位置が正しくありません。", self.peek())
            return result
        finally:
            self.toks, self.pos = saved

    def plain_text(self, raw: str) -> str:
        raw = raw.replace("~", "\u00a0")
        raw = re.sub(r"\\textdegree(?![A-Za-z])\s*", "°", raw)
        raw = re.sub(r"\\([%#$&_{} ])", lambda m: {"{": "\ue0f1", "}": "\ue0f2"}.get(m.group(1), m.group(1)), raw)
        raw = raw.replace("\\,", "\u2009").replace("\\quad", "\u2003").replace("{", "").replace("}", "")
        if bad := re.search(r"\\(?:[A-Za-z]+|.)?", raw):
            raise MathError(f"文字列の中の命令「{bad.group(0)}」には対応していません。", bad.group(0))
        return raw.replace("\ue0f1", "{").replace("\ue0f2", "}")

    def text(self, raw: str, style: str) -> str:
        out = []
        for n, part in enumerate(re.split(r"(?<!\\)\$", raw)):
            if n % 2:
                out.append("{" + "".join(self.sub_source(part, lambda lx: lx.items(frozenset()))) + "}")
                continue
            while nested := re.search(r"\\(textbf|textit|textrm|textup|emph)\{([^{}]*)\}", part):
                if nested.start():
                    out.append(self.atom("text", self.plain_text(part[: nested.start()]), style))
                inner = _TEXT_COMMANDS[nested.group(1)]
                out.append(self.atom("text", self.plain_text(nested.group(2)), {"bi", "ib"} & {style + inner} and "bi" or inner))
                part = part[nested.end():]
            if part:
                out.append(self.atom("text", self.plain_text(part), style))
        return "{" + "".join(out) + "}"

    def fraction(self, num: str, den: str, bar: bool = True, fence: tuple[str, str] | None = None) -> str:
        piece = "\\frac{" + ("" if bar else self.atom("nobar")) + num + "}{" + den + "}"
        return self.fenced(fence[0], piece, fence[1]) if fence else piece

    def accent(self, name: str, tok: str) -> str:
        over = name in _OVER
        mark = self.atom("over" if over else "under", name)
        cmd = "\\overset" if over else "\\underset"
        piece = f"{cmd}{{{mark}}}{{{self.argument(tok)}}}"
        if (_OVER.get(name) or _UNDER[name])[2] == "group" and self.peek() == ("^" if over else "_"):
            self.pos += 1
            piece = f"{cmd}{{{self.argument(tok)}}}{{{piece}}}"
        return "{" + piece + "}"

    # -- delimiters
    def delimiter(self, owner: str) -> str:
        tok = self.next()
        if tok not in _DELIMS:
            raise MathError(f"「{owner}」の後のかっこ「{tok or ''}」は使えません。", owner)
        return _DELIMS[tok]

    def fenced(self, left: str, inner: str, right: str) -> str:
        return "{" + self.atom("open", left) + inner + self.atom("close", right) + "}"

    def fence(self, left: str, stop: frozenset[str], owner: str) -> str:
        opening = self.atom("open", left)
        saved = self.font, self.bold
        inner = ""
        while True:
            inner += "".join(self.items(stop | {"\\middle", "&", "\\\\", "}", "\\end"}))
            tok = self.next()
            if tok == "\\middle":
                inner += self.atom("mid", self.delimiter(tok))
            elif tok in stop:
                break
            else:
                raise MathError("\\left に対応する \\right がありません。", owner)
        self.font, self.bold = saved
        return "{" + opening + inner + self.atom("close", self.delimiter("\\right")) + "}"

    def big(self, tok: str, side: str, until: frozenset[str]) -> str:
        char = self.delimiter(tok)
        opening = side == "l" or (not side and char in _OPENERS)
        if opening:
            # Look for the partner first; without one the delimiter stays a normal character.
            start, atoms = self.pos, len(self.atoms)
            closers = frozenset(t for t in set(self.toks) if (m := _BIG.match(t)) and m.group(1) in ("r", ""))
            saved = self.font, self.bold
            try:
                inner = "".join(self.items(until | closers | {"&", "\\\\", "\\end", "\\right", "\\middle"}))
                partner = self.next()
                if partner in closers:
                    right = self.delimiter(partner)
                    if _BIG.match(partner).group(1) == "r" or right in _CLOSERS:
                        return "{" + self.atom("open", char) + inner + self.atom("close", right) + "}"
            except MathError:
                pass
            self.pos, self.font, self.bold = start, *saved
            del self.atoms[atoms:]
        if not char:
            return ""
        cls = "open" if char in _OPENERS else "close" if char in _CLOSERS else "tight"
        return self.operator(char, cls)

    # -- environments
    def rows(self, end: str | None) -> list[tuple[list[str], str | None]]:
        rows: list[tuple[list[str], str | None]] = []
        cells: list[str] = []
        outer_tag, self.tag = self.tag, None
        saved = self.font, self.bold
        while True:
            pieces = self.items(frozenset({"&", "\\\\", "\\cr", "\\end"}))
            self.font, self.bold = saved
            cells.append("".join(pieces))
            tok = self.next()
            if tok == "&":
                continue
            if any(cells) or self.tag or tok in ("\\\\", "\\cr"):
                rows.append((cells, self.tag))
            cells, self.tag = [], None
            if tok in ("\\\\", "\\cr"):
                self.skip_row_gap()
                continue
            if tok == "\\end" and end is not None:
                closing = self.raw_group("\\end").strip()
                if closing != end:
                    raise MathError(f"\\begin{{{end}}} が \\end{{{closing}}} で閉じられています。", "\\end")
            elif end is not None:
                raise MathError(f"\\begin{{{end}}} に対応する \\end がありません。", "\\begin")
            elif tok is not None:
                raise MathError("\\end に対応する \\begin がありません。", "\\end")
            self.tag = outer_tag
            return rows

    def skip_row_gap(self) -> None:
        if self.peek(skip_space=False) == "*":
            self.pos += 1
        rest = "".join(self.toks[self.pos : self.pos + 12])
        if match := re.match(r"\[\s*-?\d*\.?\d+\s*(?:pt|em|ex|mm|cm|in)\s*\]", rest):
            used = 0
            while used < match.end():
                used += len(self.toks[self.pos])
                self.pos += 1

    def environment(self, name: str) -> str:
        if name in _WRAPPERS:
            pieces = self.items(frozenset({"\\end"}))
            self.next()
            closing = self.raw_group("\\end").strip() if self.pos < len(self.toks) else ""
            if closing != name:
                raise MathError(f"\\begin{{{name}}} に対応する \\end がありません。", "\\begin")
            return "{" + "".join(pieces) + "}"
        spec: list[str] = []
        fence: tuple[str, str] | None = None
        kind = "matrix"
        if name in _ALIGNED:
            kind = "aligned"
            if name in ("alignat", "alignat*", "alignedat"):
                self.raw_group(name)
            elif name == "aligned" and self.peek() == "[":
                self.pos += 3
        elif name in _GATHERED:
            kind = "gathered"
        elif name in ("eqnarray", "eqnarray*"):
            kind, spec = "eqnarray", ["right", "center", "left"]
        elif name in ("cases", "dcases", "rcases"):
            kind, spec = "cases", ["left", "left"]
            fence = ("", "}") if name == "rcases" else ("{", "")
        elif name == "array":
            letters = re.sub(r"[\s]|@\{[^{}]*\}", "", self.raw_group("array"))
            if "|" in letters:
                raise MathError("表の罫線は Word の数式では表せません。画像と指示文で示してください。", "array")
            if not re.fullmatch(r"[lcr]+", letters):
                raise MathError("array の列指定は l、c、r だけを使ってください。", "array")
            spec = [{"l": "left", "c": "center", "r": "right"}[c] for c in letters]
        elif name in _MATRIX_FENCES:
            fence = _MATRIX_FENCES[name]
        else:
            raise MathError(f"数式の環境「{name}」には対応していません。", name)
        if name in ("dcases",):
            kind = "dcases"
        opening = self.atom("open", fence[0]) if fence else ""
        piece = self.table(kind, self.rows(name), spec)
        return "{" + opening + piece + (self.atom("close", fence[1]) if fence else "") + "}"

    def table(self, kind: str, rows: list[tuple[list[str], str | None]], spec: list[str]) -> str:
        if not rows:
            raise MathError("行列や複数行の式の中身がありません。")
        width = max(len(cells) for cells, _ in rows)
        if kind == "eqnarray" and width > 3:
            raise MathError("eqnarray の 1 行に & が多すぎます。", "eqnarray")
        env = self.atom("env", kind, spec=spec, width=width)
        lines = []
        for cells, tag in rows:
            filled = [c or self.atom("empty") for c in cells + [""] * (width - len(cells))]
            if tag is not None:
                filled[-1] += self.atom("tag", tag)
            lines.append("&".join("{" + c + "}" for c in filled))
        lines[0] = "{" + env + lines[0][1:]
        return "\\begin{matrix}" + "\\\\".join(lines) + "\\end{matrix}"

    # -- whole formula
    def read(self) -> str:
        depth = env = 0
        top_break = top_amp = False
        for tok in self.toks:
            depth += (tok == "{") - (tok == "}")
            env += (tok == "\\begin") - (tok == "\\end")
            if depth == 0 and env == 0:
                top_break |= tok == "\\\\"
                top_amp |= tok == "&"
        if top_break or top_amp:
            rows = self.rows(None)
            return "{" + self.table("aligned" if top_amp else "gathered", rows, []) + "}"
        pieces = self.items(frozenset({"\\end"}))
        if self.peek() is not None:
            raise MathError("\\end に対応する \\begin がありません。", "\\end")
        out = "".join(pieces)
        if self.tag is not None:
            out += self.atom("tag", self.tag)
        return out


def _strip_dollars(tex: str) -> str:
    text = tex.strip()
    for left, right in (("$$", "$$"), ("\\[", "\\]"), ("\\(", "\\)"), ("$", "$")):
        if text.startswith(left) and text.endswith(right) and len(text) >= len(left) + len(right):
            return text[len(left) : len(text) - len(right)].strip()
    return text


# --------------------------------------------------------------------------- step 2: canonical MathML


def _el(tag: str, *children, text: str | None = None, **attrs) -> etree._Element:
    node = etree.Element(f"{{{MATHML_NS}}}{tag}", {k: v for k, v in attrs.items() if v is not None}, nsmap={None: MATHML_NS})
    if text is not None:
        node.text = text
    node.extend(children)
    return node


def _name(node) -> str:
    return etree.QName(node).localname


def _wrap(nodes: list) -> etree._Element:
    return nodes[0] if len(nodes) == 1 else _el("mrow", *nodes)


class _Cleaner:
    """Turns the latex2mathml tree plus atoms into canonical MathML."""

    def __init__(self, atoms: list[_Atom]):
        self.atoms = atoms
        self.used = [0] * len(atoms)

    def look(self, node) -> _Atom | None:
        """The atom behind a node (also through single-child groups), without consuming it."""
        while node.tag in ("mrow", "mstyle") and len(node) == 1:
            node = node[0]
        text = node.text or ""
        if len(node) == 0 and len(text) == 1 and 0 <= ord(text) - _ATOM0 < len(self.atoms):
            return self.atoms[ord(text) - _ATOM0]
        return None

    def take(self, node) -> _Atom:
        while node.tag in ("mrow", "mstyle"):
            node = node[0]
        index = ord(node.text) - _ATOM0
        self.used[index] += 1
        return self.atoms[index]

    def one(self, node, left_cell: bool = False) -> etree._Element:
        return _wrap(self.row([node], left_cell))

    def row(self, nodes, left_cell: bool = False) -> list:
        return self.finish(self.collect(nodes), left_cell)

    def collect(self, nodes) -> list:
        out: list = []
        for node in nodes:
            out.extend(self.item(node))
        return out

    def item(self, node) -> list:
        tag = node.tag
        if tag == "mrow" or tag == "math":
            kids = list(node)
            first = self.look(kids[0]) if kids else None
            if first and first.kind == "open":
                return [self.fence(kids)]
            if first and first.kind in ("enclose", "phantom"):
                self.take(kids[0])
                inner = self.row(kids[1:])
                if first.kind == "phantom":
                    return [_el("mphantom", *inner)]
                return [_el("menclose", *inner, notation=first.attrs["notation"])]
            return self.collect(kids)
        if tag == "mstyle":
            display = node.get("displaystyle", "false")
            return [_el("mstyle", *self.row(list(node)), displaystyle=display, scriptlevel=node.get("scriptlevel", "0"))]
        if tag == "mi" and not len(node):
            return self.leaf(node) if node.text else []
        if tag == "mfrac":
            num, den = node
            kids = list(num) if num.tag == "mrow" else [num]
            thickness = None
            if kids and (atom := self.look(kids[0])) and atom.kind == "nobar":
                self.take(kids[0])
                kids, thickness = kids[1:], "0"
            return [_el("mfrac", _wrap(self.row(kids)), self.one(den), linethickness=thickness)]
        if tag == "msqrt":
            return [_el("msqrt", *self.row(list(node)))]
        if tag == "mroot":
            return [_el("mroot", self.one(node[0]), self.one(node[1]))]
        if tag in ("msub", "msup", "msubsup"):
            return self.scripts(node)
        if tag in ("mover", "munder"):
            return self.over_under(node)
        if tag == "mtable":
            return [self.table(node)]
        raise MathError("数式の構造を変換できませんでした（" + tag + "）。")

    def leaf(self, node) -> list:
        atom = self.look(node)
        if atom is None:
            raise MathError("数式の一部を解釈できませんでした。")
        self.take(node)
        kind = atom.kind
        if kind == "mn":
            text = "".join(_TO_ALNUM.get((c, atom.style, atom.scr), c) for c in atom.text)
            return [_el("mn", text=text)]
        if kind == "mi":
            return [self.identifier(atom)]
        if kind == "mo":
            return [self.operator(atom)]
        if kind == "text":
            variant = {"b": "bold", "i": "italic", "bi": "bold-italic"}.get(atom.style)
            return [_el("mtext", text=atom.text.replace(" ", "\u00a0"), mathvariant=variant)]
        if kind == "space":
            return [_el("mspace", width=f"{atom.attrs['attrs_width']:g}em")]
        if kind == "bigop":
            return [self.big_operator(atom)]
        if kind == "func":
            return [self.function(atom), _el("mo", text=_APPLY)]
        if kind == "tag":
            return [_el("mspace", width="2em"), _el("mtext", text=atom.text, **{"class": "efb-tag"})]
        if kind == "empty":
            return []
        raise MathError("数式のかっこや環境の組み合わせを解釈できませんでした。")

    @staticmethod
    def identifier(atom: _Atom) -> etree._Element:
        if len(atom.text) > 1:
            return _el("mi", text=atom.text, mathvariant="bold" if atom.style == "b" else None)
        if mapped := _TO_ALNUM.get((atom.text, atom.style, atom.scr)):
            if atom.style == "i" and not atom.scr:
                return _el("mi", text=atom.text)  # italic is the default for a single letter
            return _el("mi", text=mapped)
        return _el("mi", text=atom.text, mathvariant="bold" if atom.style in ("b", "bi") else "normal")

    @staticmethod
    def operator(atom: _Atom) -> etree._Element:
        attrs: dict[str, str | None] = {"mathvariant": "bold" if atom.style == "b" else None}
        cls = atom.attrs.get("cls")
        if cls in ("open", "close"):
            attrs |= {"form": "prefix" if cls == "open" else "postfix", "stretchy": "false"}
        elif cls == "tight" or atom.text in _NO_SPACE_OPS:
            attrs |= {"form": "infix", "stretchy": "false", "lspace": "0", "rspace": "0"}
        elif cls == "punct":
            attrs |= {"form": "infix", "lspace": "0", "rspace": "0.167em"}
        return _el("mo", text=atom.text, **attrs)

    @staticmethod
    def big_operator(atom: _Atom) -> etree._Element:
        limits = atom.attrs.get("limits")
        movable = None if not limits else "false" if atom.attrs.get("forced") else "true"
        return _el("mo", text=atom.text, movablelimits=movable, mathvariant="bold" if atom.style == "b" else None)

    @staticmethod
    def function(atom: _Atom) -> etree._Element:
        text = atom.text.replace(" ", "\u2009")
        variant = "bold" if atom.style == "b" else None
        if atom.attrs.get("limits"):
            movable = "false" if atom.attrs.get("forced") else "true"
            return _el("mo", text=text, form="prefix", lspace="0", rspace="0", movablelimits=movable, mathvariant=variant)
        return _el("mi", text=text, mathvariant=variant or ("normal" if len(text) == 1 else None))

    def fence(self, kids) -> etree._Element:
        def delimiter(atom: _Atom, form: str) -> etree._Element:
            gap = "0.05em" if form == "infix" else "0"
            return _el("mo", text=atom.text, form=form, fence="true", stretchy="true", lspace=gap, rspace=gap)

        last = self.look(kids[-1])
        if last is None or last.kind != "close":
            raise MathError("数式のかっこの組み合わせを解釈できませんでした。")
        out = [delimiter(self.take(kids[0]), "prefix")]
        part: list = []
        for node in kids[1:-1]:
            atom = self.look(node)
            if atom and atom.kind == "mid":
                out += self.row(part) + [delimiter(self.take(node), "infix")]
                part = []
            else:
                part.append(node)
        out += self.row(part) + [delimiter(self.take(kids[-1]), "postfix")]
        return _el("mrow", *out)

    def scripts(self, node) -> list:
        base = self.look(node[0])
        marks = [self.one(child) for child in node[1:]]
        tag = node.tag
        if base and base.kind == "func":
            self.take(node[0])
            head, tail = self.function(base), [_el("mo", text=_APPLY)]
        elif base and base.kind == "bigop":
            self.take(node[0])
            head, tail = self.big_operator(base), []
        else:
            inner = self.collect([node[0]])
            return [_el(tag, _wrap(self.finish(inner)), *marks)]
        if base.attrs.get("limits"):
            tag = {"msub": "munder", "msup": "mover", "msubsup": "munderover"}[tag]
        return [_el(tag, head, *marks), *tail]

    def over_under(self, node) -> list:
        base, mark = node
        atom = self.look(mark)
        if atom and atom.kind in ("over", "under"):
            self.take(mark)
            char, stretchy, kind, _ = _OVER[atom.text] if atom.kind == "over" else _UNDER[atom.text]
            if kind == "bar":
                return [_el("menclose", *self.row([base]), notation=char)]
            sign = _el("mo", text=char, stretchy="true" if stretchy else "false")
            accent = {"accent" if atom.kind == "over" else "accentunder": "true"} if kind != "group" else {}
            return [_el(node.tag, self.one(base), sign, **accent)]
        return [_el(node.tag, self.one(base), self.one(mark))]

    def table(self, node) -> etree._Element:
        first = node[0][0]
        while first.tag in ("mtd", "mrow") and len(first):
            first = first[0]
        env = self.take(first)
        kind, spec, width = env.text, env.attrs["spec"], env.attrs["width"]
        aligned = kind == "aligned"
        out = _el("mtable", displaystyle="true" if kind in ("aligned", "gathered", "eqnarray", "dcases") else "false",
                  columnspacing="0em" if aligned else None)
        if kind == "substack":
            out.set("rowspacing", "0")
        for r, line in enumerate(node):
            row = _el("mtr")
            for c, cell in enumerate(line):
                kids = list(cell)
                if len(kids) == 1 and kids[0].tag == "mrow":
                    kids = list(kids[0])
                if r == 0 and c == 0:
                    kids = kids[1:]
                tag_atom = None
                if kids and (last := self.look(kids[-1])) and last.kind == "tag":
                    tag_atom, kids = self.take(kids[-1]), kids[:-1]
                if aligned:
                    side = "right" if c % 2 == 0 else "left"
                else:
                    side = spec[c] if c < len(spec) else "center"
                left_cell = (aligned and c % 2 == 1) or (kind == "eqnarray" and c > 0)
                content = self.row(kids, left_cell)
                if left_cell and content and _name(content[0]) == "mo":
                    content.insert(0, _el("mi"))  # keeps the space around a leading "=" in the browser
                row.append(_el("mtd", *content, columnalign=side))
                if tag_atom is not None:
                    row.append(_el("mtd", _el("mtext", text=tag_atom.text, **{"class": "efb-tag"}), columnalign="right"))
            out.append(row)
        if any(len(row) not in (width, width + 1) for row in out):
            raise MathError("行列の列数を正しく変換できませんでした。")
        return out

    # -- a finished row: prescripts, spacing around functions, operator forms
    def finish(self, items: list, left_cell: bool = False) -> list:
        items = self.prescripts(items)
        items = self.merge_words(items)
        out: list = []
        for n, node in enumerate(items):
            following = items[n + 1] if n + 1 < len(items) else None
            is_function = following is not None and _is_apply(following)
            if is_function and out and _is_ordinary(out[-1]):
                out.append(_auto_space())
            out.append(node)
            if _is_apply(node):
                node.set("lspace", "0")
                node.set("rspace", "0")
                if following is not None and (_is_ordinary(following) and not _is_fence(following)):
                    out.append(_auto_space())
        previous = None
        for node in out:
            if _name(node) == "mo" and node.get("form") is None and node.text != _APPLY and node.text not in _BIGOP_CHARS:
                unary = node.text in _SIGNS and (
                    (previous is None and not left_cell)
                    or (previous is not None and _name(previous) == "mo" and previous.get("form") != "postfix" and previous.text != _APPLY)
                )
                node.set("form", "prefix" if unary else "infix")
                if unary:
                    node.set("lspace", "0")
                    node.set("rspace", "0")
            if _name(node) != "mspace":
                previous = node
        return out

    @staticmethod
    def prescripts(items: list) -> list:
        out: list = []
        for node in reversed(items):
            if _name(node) in ("msub", "msup", "msubsup") and _is_empty(node[0]) and out and _is_ordinary(out[0]):
                index = items.index(node)
                before = items[index - 1] if index else None
                follows_function = len(out) > 1 and _is_apply(out[1])
                if (before is None or not _is_ordinary(before)) and not follows_function:
                    base = out.pop(0)
                    sub = node[1] if _name(node) != "msup" else _el("mrow")
                    sup = node[-1] if _name(node) != "msub" else _el("mrow")
                    none = [_el("mrow"), _el("mrow")]
                    if _name(base) in ("msub", "msup", "msubsup") and base[0].text not in _BIGOP_CHARS:
                        post_sub = base[1] if _name(base) != "msup" else none[0]
                        post_sup = base[-1] if _name(base) != "msub" else none[1]
                        base, none = base[0], [post_sub, post_sup]
                    out.insert(0, _el("mmultiscripts", base, *none, _el("mprescripts"), sub, sup))
                    continue
            out.insert(0, node)
        return out

    @staticmethod
    def merge_words(items: list) -> list:
        """Adjacent upright Latin letters form one word (\\mathrm{max}); digits next to digits one number."""
        out: list = []
        for node in items:
            prev = out[-1] if out else None
            if prev is not None and _name(node) == _name(prev) == "mi" and all(
                n.get("mathvariant") == "normal" and n.text and all(c in _LATIN for c in n.text) for n in (prev, node)
            ):
                prev.text += node.text
                continue
            out.append(node)
        for node in out:
            if _name(node) == "mi" and node.text and len(node.text) > 1 and node.get("mathvariant") == "normal":
                del node.attrib["mathvariant"]
        return out


def _auto_space() -> etree._Element:
    return _el("mspace", width="0.167em", **{"class": "efb-auto"})


def _is_apply(node) -> bool:
    return _name(node) == "mo" and node.text == _APPLY


def _is_empty(node) -> bool:
    return _name(node) == "mrow" and len(node) == 0


def _is_fence(node) -> bool:
    return _name(node) == "mrow" and len(node) >= 2 and node[0].get("fence") == "true" and node[-1].get("fence") == "true"


def _is_ordinary(node) -> bool:
    if _name(node) == "mo":
        return node.get("form") == "postfix"
    return _name(node) not in ("mspace",) and not (_name(node) == "mrow" and not len(node))


def tex_to_mathml(tex: str) -> str:
    """Convert one formula to canonical MathML. Raises MathError with a Japanese message."""
    from latex2mathml.converter import convert_to_element

    if not isinstance(tex, str) or not _strip_dollars(tex):
        raise MathError("数式が空です。")
    lexer = _Lexer(_strip_dollars(tex))
    source = lexer.read()
    try:
        tree: ET.Element = convert_to_element(source, display="block")
    except RecursionError as error:
        raise MathError("数式の入れ子が深すぎるため変換できません。") from error
    except Exception as error:  # latex2mathml has a dozen exception classes without messages
        reason = {
            "DoubleSubscriptsError": "下付きが二重になっています。{ } でくくってください。",
            "DoubleSuperscriptsError": "上付きが二重になっています。{ } でくくってください。",
        }.get(type(error).__name__, f"数式の構造を解釈できませんでした（{type(error).__name__}）。")
        raise MathError(reason) from error
    cleaner = _Cleaner(lexer.atoms)
    math = _el("math", *cleaner.row(list(tree)), display="block")
    missing = [a for a, n in zip(lexer.atoms, cleaner.used) if n != 1]
    if missing:
        raise MathError(f"数式の変換で記号が失われました（{len(missing)} 個）。別の書き方にしてください。")
    return etree.tostring(math, encoding="unicode")


# --------------------------------------------------------------------------- step 3: OMML


def _q(tag: str) -> str:
    prefix, name = tag.split(":")
    return f"{{{OMML_NS if prefix == 'm' else WORD_NS}}}{name}"


def _m(tag: str, *children, **attrs) -> etree._Element:
    prefix = tag.split(":")[0]
    node = etree.Element(_q(tag), nsmap={"m": OMML_NS, "w": WORD_NS})
    for key, value in attrs.items():
        node.set(_q(f"{prefix}:{key}"), value)
    node.extend(children)
    return node


def _math_fonts() -> etree._Element:
    # Without the eastAsia font a Japanese document takes primes from the text font and misplaces scripts.
    return _m("w:rFonts", ascii=MATH_FONT, hAnsi=MATH_FONT, eastAsia=MATH_FONT)


def _control() -> etree._Element:
    fonts = _math_fonts()
    return _m("m:ctrlPr", _m("w:rPr", fonts))


def _run(text: str, style: str = "p", scr: str = "") -> etree._Element:
    props = _m("m:rPr")
    if scr:
        props.append(_m("m:scr", val=scr))
    props.append(_m("m:sty", val=style))
    word = _m("w:rPr", _math_fonts())
    if style in ("b", "bi"):
        word.append(_m("w:b"))
    if style in ("i", "bi"):
        word.append(_m("w:i"))
    body = _m("m:t")
    body.text = text
    body.set(XML_SPACE, "preserve")
    return _m("m:r", props, word, body)


def _text_run(text: str, bold: bool = False, italic: bool = False) -> etree._Element:
    fonts = _m("w:rFonts", ascii=MATH_FONT, hAnsi=MATH_FONT, eastAsia=TEXT_FONT_EAST_ASIA)
    if _CJK.search(text):
        fonts.set(_q("w:hint"), "eastAsia")
    word = _m("w:rPr", fonts)
    if bold:
        word.append(_m("w:b"))
    if italic:
        word.append(_m("w:i"))
    body = _m("m:t")
    body.text = text.replace("\u00a0", " ")
    body.set(XML_SPACE, "preserve")
    return _m("m:r", _m("m:rPr", _m("m:nor")), word, body)


def _space_text(width: float) -> str:
    units = ((1.0, "\u2003"), (0.5, "\u2002"), (0.333, "\u2004"), (0.25, "\u2005"), (0.222, "\u205f"), (0.167, "\u2009"), (0.1, "\u200a"))
    out = ""
    while width > 0.08 and len(out) < 40:
        size, char = next(((s, c) for s, c in units if s <= width + 0.03), units[-1])
        out += char
        width -= size
    return out


def _decode(char: str, tag: str, variant: str | None, single: bool) -> tuple[str, str, str]:
    """Character of a MathML token -> (plain character, style, alphabet)."""
    if char in _FROM_ALNUM:
        base, style, scr = _FROM_ALNUM[char]
        return base, style, scr
    if variant in ("bold", "bold-italic"):
        return char, "b", ""
    if tag == "mi" and single and variant is None and char in _LETTERS:
        return char, "i", ""
    return char, "p", ""


class _OmmlWriter:
    def row(self, nodes, display: bool) -> list:
        """Convert a list of MathML siblings."""
        nodes = list(nodes)
        out: list = []
        n = 0
        while n < len(nodes):
            node = nodes[n]
            tag = _name(node)
            if n + 1 < len(nodes) and _is_apply(nodes[n + 1]):
                start = n + 2
                while start < len(nodes) and nodes[start].get("class") == "efb-auto":
                    start += 1
                end = self.function_end(nodes, start)
                name = self.function_name(node, display)
                if end > start:
                    out.append(_m("m:func", _m("m:funcPr", _control()), _m("m:fName", *name),
                                  _m("m:e", *self.row(nodes[start:end], display))))
                else:
                    out.extend(name)
                n = end
                continue
            if self.big_base(node) is not None:
                end = self.nary_end(nodes, n + 1, self.big_base(node) in _INTEGRAL_CHARS)
                operand = self.row(nodes[n + 1 : end], display)
                if operand:
                    out.append(self.nary(node, operand, display))
                    n = end
                    continue
            if tag == "mspace":
                if node.get("class") != "efb-auto" and (gap := _space_text(float(node.get("width", "0em")[:-2]))):
                    out.append(_run(gap))
            else:
                out.extend(self.item(node, display))
            n += 1
        return self.merge(out)

    def arg(self, name: str, node, display: bool) -> etree._Element:
        """One argument element; an empty one gets an invisible character so that Word shows no placeholder box."""
        content = self.row([node] if _name(node) != "mrow" or _is_fence(node) else list(node), display)
        return _m("m:" + name, *(content or [_run(_ZWSP)]))

    # -- extents
    @staticmethod
    def function_end(nodes: list, start: int) -> int:
        if start >= len(nodes):
            return start
        first = nodes[start]
        if _name(first) == "mspace":
            return start
        if _name(first) == "mo":
            if first.get("form") != "prefix" or first.text not in _OPENERS:
                if first.get("movablelimits") is None:
                    return start
            else:
                depth = 0
                for n in range(start, len(nodes)):
                    if _name(nodes[n]) == "mo":
                        depth += (nodes[n].get("form") == "prefix" and nodes[n].text in _OPENERS) - (nodes[n].text in _CLOSERS)
                        if depth == 0:
                            return n + 1
                return start
        n = start
        while n < len(nodes):
            if n + 1 < len(nodes) and _is_apply(nodes[n + 1]):
                if n != start:
                    return n
                inner = n + 2
                while inner < len(nodes) and nodes[inner].get("class") == "efb-auto":
                    inner += 1
                return max(_OmmlWriter.function_end(nodes, inner), n + 2)
            simple = _name(nodes[n]) in ("mi", "mn", "msub", "msup", "msubsup", "mover")
            if n > start and (not simple or nodes[n].text == "d"):
                return n
            n += 1
            if not simple:
                return n
        return n

    @classmethod
    def nary_end(cls, nodes: list, start: int, integral: bool) -> int:
        depth = 0
        first_sign: int | None = None
        n = start
        while n < len(nodes):
            node = nodes[n]
            text = node.text or ""
            if _name(node) == "mo" and text != _APPLY:
                if text in _OPENERS and node.get("form") == "prefix":
                    depth += 1
                elif text in _CLOSERS and node.get("form") == "postfix":
                    depth -= 1
                    if depth < 0:
                        break
                elif depth == 0:
                    if text in _REL_CHARS or text in ",;":
                        break
                    if text in _SIGNS and node.get("form") == "infix" and n > start and first_sign is None:
                        first_sign = n
                        if not integral:
                            return n
            elif depth == 0 and _name(node) == "mspace" and float(node.get("width", "0em")[:-2]) >= 0.9:
                break
            elif depth == 0 and node.get("class") == "efb-tag":
                break
            if integral and depth == 0:
                if first_sign is not None and cls.big_base(node) in _INTEGRAL_CHARS:
                    return first_sign
                if cls.is_differential(nodes, n):
                    n += 2
                    while True:
                        gap = n
                        while gap < len(nodes) and _name(nodes[gap]) == "mspace":
                            gap += 1
                        if not cls.is_differential(nodes, gap):
                            return n
                        n = gap + 2
            n += 1
        return first_sign if first_sign is not None else n

    @staticmethod
    def is_differential(nodes: list, n: int) -> bool:
        if n + 1 >= len(nodes) or _name(nodes[n]) not in ("mi", "msup"):
            return False
        head = nodes[n] if _name(nodes[n]) == "mi" else nodes[n][0]
        return head.text == "d" and _name(nodes[n + 1]) in ("mi", "msub", "msup", "msubsup", "mover")

    @staticmethod
    def big_base(node) -> str | None:
        head = node[0] if _name(node) in ("msub", "msup", "msubsup", "munder", "mover", "munderover") else node
        if head is not node and node[1].get("stretchy") is not None and node[1].get("form") is None:
            return None  # an accent over the sign, not a limit
        return head.text if _name(head) == "mo" and head.text in _BIGOP_CHARS else None

    # -- objects
    def nary(self, node, operand: list, display: bool) -> etree._Element:
        tag = _name(node)
        head = node if tag == "mo" else node[0]
        sub = node[1] if tag in ("msub", "msubsup", "munder", "munderover") else None
        sup = node[-1] if tag in ("msup", "msubsup", "mover", "munderover") else None
        under = tag.startswith(("munder", "mover")) and (display or head.get("movablelimits") == "false")
        props = _m("m:naryPr", _m("m:chr", val=head.text), _m("m:limLoc", val="undOvr" if under else "subSup"))
        props.append(_m("m:grow", val="0"))
        props.append(_m("m:subHide", val="0" if sub is not None else "1"))
        props.append(_m("m:supHide", val="0" if sup is not None else "1"))
        control = _control()
        if head.get("mathvariant") == "bold":
            control[0].append(_m("w:b"))
        props.append(control)
        return _m("m:nary", props, self.arg("sub", sub, False) if sub is not None else _m("m:sub"),
                  self.arg("sup", sup, False) if sup is not None else _m("m:sup"), _m("m:e", *operand))

    def function_name(self, node, display: bool) -> list:
        if _name(node) in ("mi", "mo"):
            return self.token(node)
        return self.item(node, display)

    def token(self, node) -> list:
        text = node.text or ""
        tag = _name(node)
        out: list = []
        for char in text:
            base, style, scr = _decode(char, tag, node.get("mathvariant"), len(text) == 1)
            out.append(_run(base, style, scr))
        return out

    def item(self, node, display: bool) -> list:
        tag = _name(node)
        if tag in ("mi", "mn", "mo"):
            return [] if node.text == _APPLY else self.token(node)
        if tag == "mtext":
            variant = node.get("mathvariant") or ""
            return [_text_run(node.text or "", "bold" in variant, "italic" in variant)]
        if tag == "mrow":
            return [self.fence(node, display)] if _is_fence(node) else self.row(node, display)
        if tag == "mstyle":
            return self.row(node, node.get("displaystyle") == "true")
        if tag == "mfrac":
            kind = "noBar" if node.get("linethickness") == "0" else "bar"
            return [_m("m:f", _m("m:fPr", _m("m:type", val=kind), _control()), self.arg("num", node[0], False), self.arg("den", node[1], False))]
        if tag == "msqrt":
            body = self.row(node, display) or [_run(_ZWSP)]
            return [_m("m:rad", _m("m:radPr", _m("m:degHide", val="1"), _control()), _m("m:deg"), _m("m:e", *body))]
        if tag == "mroot":
            return [_m("m:rad", _m("m:radPr", _m("m:degHide", val="0"), _control()), self.arg("deg", node[1], False), self.arg("e", node[0], display))]
        if tag == "msub":
            return [_m("m:sSub", _m("m:sSubPr", _control()), self.arg("e", node[0], display), self.arg("sub", node[1], False))]
        if tag == "msup":
            return [_m("m:sSup", _m("m:sSupPr", _control()), self.arg("e", node[0], display), self.arg("sup", node[1], False))]
        if tag == "msubsup":
            return [_m("m:sSubSup", _m("m:sSubSupPr", _control()), self.arg("e", node[0], display),
                       self.arg("sub", node[1], False), self.arg("sup", node[2], False))]
        if tag == "mmultiscripts":
            base, sub, sup, _, pre_sub, pre_sup = node
            inner = [base]
            if len(sub) or sub.text or len(sup) or sup.text:
                if _is_empty(sub):
                    inner = [_el("msup", _copy(base), _copy(sup))]
                elif _is_empty(sup):
                    inner = [_el("msub", _copy(base), _copy(sub))]
                else:
                    inner = [_el("msubsup", _copy(base), _copy(sub), _copy(sup))]
            return [_m("m:sPre", _m("m:sPrePr", _control()), self.arg("sub", pre_sub, False), self.arg("sup", pre_sup, False),
                       _m("m:e", *self.row(inner, display)))]
        if tag in ("munder", "mover", "munderover"):
            return [self.limits(node, display)]
        if tag == "menclose":
            return [self.enclose(node, display)]
        if tag == "mphantom":
            props = _m("m:phantPr", _m("m:show", val="0"), _control())
            return [_m("m:phant", props, _m("m:e", *(self.row(node, display) or [_run(_ZWSP)])))]
        if tag == "mtable":
            return [self.table(node)]
        raise MathError(f"数式の要素「{tag}」を Word の数式に変換できません。")

    def fence(self, node, display: bool) -> etree._Element:
        parts: list[list] = [[]]
        separators: list[str] = []
        for child in node[1:-1]:
            if _name(child) == "mo" and child.get("fence") == "true" and child.get("form") == "infix":
                separators.append(child.text or "")
                parts.append([])
            else:
                parts[-1].append(child)
        if len(set(separators)) > 1:
            raise MathError("一組のかっこの中に種類の違う \\middle があり、Word の数式では表せません。", "\\middle")
        props = _m("m:dPr", _m("m:begChr", val=node[0].text or ""))
        if separators:
            props.append(_m("m:sepChr", val=separators[0]))
        props.append(_m("m:endChr", val=node[-1].text or ""))
        props.append(_m("m:grow", val="1"))
        props.append(_control())
        return _m("m:d", props, *[_m("m:e", *(self.row(p, display) or [_run(_ZWSP)])) for p in parts])

    def limits(self, node, display: bool) -> etree._Element:
        tag = _name(node)
        head = node[0]
        if tag in ("munder", "mover") and _name(node[1]) == "mo" and node[1].get("stretchy") is not None:
            info = _ACCENT_BY_CHAR.get(("over" if tag == "mover" else "under", node[1].text))
            if info is not None and node[1].get("form") is None:
                _, _, kind, char = info
                if kind == "acc":
                    return _m("m:acc", _m("m:accPr", _m("m:chr", val=char), _control()), self.arg("e", head, display))
                pos, anchor = ("top", "bot") if tag == "mover" else ("bot", "top")
                props = _m("m:groupChrPr", _m("m:chr", val=char), _m("m:pos", val=pos), _m("m:vertJc", val=anchor), _control())
                return _m("m:groupChr", props, self.arg("e", head, display))
        movable = head.get("movablelimits")
        if movable == "true" and not display:
            flat = {"munder": "msub", "mover": "msup", "munderover": "msubsup"}[tag]
            return self.item(_el(flat, *[_copy(c) for c in node]), display)[0]
        base = self.token(head) if movable else None
        inner = _m("m:e", *base) if base else self.arg("e", head, display)
        if tag in ("munder", "munderover"):
            inner = _m("m:limLow", _m("m:limLowPr", _control()), inner, self.arg("lim", node[1], False))
            if tag == "munder":
                return inner
            inner = _m("m:e", inner)
        elif [etree.QName(c).localname for c in inner if etree.QName(c).localname != "ctrlPr"] == ["limLow"]:
            # A sign with its own lower limit is the base: the box keeps it apart from one sign with two limits.
            low = inner.find(_q("m:limLow"))
            inner.replace(low, _m("m:box", _m("m:boxPr", _control()), _m("m:e", _copy(low))))
        return _m("m:limUpp", _m("m:limUppPr", _control()), inner, self.arg("lim", node[-1], False))

    def enclose(self, node, display: bool) -> etree._Element:
        notation = node.get("notation")
        content = self.row(node, display) or [_run(_ZWSP)]
        if notation in ("top", "bottom"):
            return _m("m:bar", _m("m:barPr", _m("m:pos", val="top" if notation == "top" else "bot"), _control()), _m("m:e", *content))
        props = _m("m:borderBoxPr")
        if notation != "box":
            for side in ("hideTop", "hideBot", "hideLeft", "hideRight"):
                props.append(_m("m:" + side, val="1"))
            props.append(_m("m:strikeBLTR" if notation == "updiagonalstrike" else "m:strikeTLBR", val="1"))
        props.append(_control())
        return _m("m:borderBox", props, _m("m:e", *content))

    def table(self, node) -> etree._Element:
        rows = [[c for c in row if not (len(c) == 1 and c[0].get("class") == "efb-tag")] for row in node]
        tags = [next((c[0].text for c in row if len(c) == 1 and c[0].get("class") == "efb-tag"), None) for row in node]
        display = node.get("displaystyle") == "true"
        one_column = max(len(r) for r in rows) == 1
        # In an equation array & and # are markup and Word offers no reliable escape, so such formulas use a matrix.
        if (node.get("columnspacing") == "0em" or (display and one_column) or any(tags)) and not _has_array_markup(node):
            array = _m("m:eqArr", _m("m:eqArrPr", *([_m("m:maxDist", val="1")] if any(tags) else []), _control()))
            for cells, tag in zip(rows, tags):
                line = _m("m:e")
                for n, cell in enumerate(cells):
                    if n:
                        line.append(_run("&"))
                        if n % 2 == 0:
                            line.append(_run("\u2003\u2003"))
                    line.extend(self.row(cell, display))
                if tag is not None:
                    line.extend(_tag_runs(tag))
                if not len(line):
                    line.append(_run(_ZWSP))
                array.append(line)
            return array
        columns = _m("m:mcs")
        for cell in rows[0]:
            columns.append(_m("m:mc", _m("m:mcPr", _m("m:count", val="1"), _m("m:mcJc", val=cell.get("columnalign", "center")))))
        matrix = _m("m:m", _m("m:mPr", _m("m:plcHide", val="1"), columns, _control()))
        for cells, tag in zip(rows, tags):
            line = [_m("m:e", *self.row(cell, display)) for cell in cells]
            if tag is not None:
                line[-1].extend([_run("\u2003\u2003"), _text_run(tag)])
            matrix.append(_m("m:mr", *line))
        return matrix

    @staticmethod
    def merge(nodes: list) -> list:
        """Join neighbouring runs of equal properties; plain signs and digits do not interrupt an italic run."""
        out: list = []
        for node in nodes:
            prev = out[-1] if out else None
            if prev is not None and etree.QName(prev).localname == etree.QName(node).localname == "r" \
                    and not {"&", "#"} & {prev[-1].text, node[-1].text}:
                if etree.tostring(prev[0]) == etree.tostring(node[0]) and etree.tostring(prev[1]) == etree.tostring(node[1]):
                    prev[-1].text += node[-1].text
                    continue
            out.append(node)
        return out


def _copy(node) -> etree._Element:
    return etree.fromstring(etree.tostring(node, with_tail=False))


def _has_array_markup(node) -> bool:
    return any("&" in text or "#" in text for text in node.itertext())


def _tag_runs(tag: str) -> list:
    return [_run("#"), _text_run(tag)]


def mathml_to_omml(mathml: str | etree._Element, number_right: bool = True) -> etree._Element:
    """Convert canonical MathML (the output of tex_to_mathml) to <m:oMath>.

    An equation number goes to the right edge, as Word does it itself. Word cannot break such an equation
    into lines, so `number_right=False` puts the number behind the formula instead (for very long ones).
    """
    if isinstance(mathml, str):
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        mathml = etree.fromstring(mathml.encode("utf-8"), parser)
    if _name(mathml) != "math":
        raise MathError("MathML の数式ではありません。")
    nodes = list(mathml)
    writer = _OmmlWriter()
    if nodes and nodes[-1].get("class") == "efb-tag":
        # Word's own form of a numbered equation: an equation array with "#" before the number.
        tag = nodes.pop()
        if nodes and _name(nodes[-1]) == "mspace":
            nodes.pop()
        if not number_right or _has_array_markup(mathml):
            return _m("m:oMath", *writer.row(nodes, True), _run("\u2003\u2003"), _text_run(tag.text))
        line = _m("m:e", *writer.row(nodes, True), *_tag_runs(tag.text))
        array = _m("m:eqArr", _m("m:eqArrPr", _m("m:maxDist", val="1"), _control()), line)
        return _m("m:oMath", array)
    return _m("m:oMath", *writer.row(nodes, True))


def tex_to_omml(tex: str, number_right: bool = True) -> etree._Element:
    return mathml_to_omml(tex_to_mathml(tex), number_right)


def estimated_width(mathml: str | etree._Element) -> tuple[float, bool]:
    """Rough width in em and whether Word can break the formula into lines (not inside tables and arrays)."""
    root = etree.fromstring(mathml.encode("utf-8")) if isinstance(mathml, str) else mathml

    def width(node) -> float:
        tag = _name(node)
        if tag in ("mi", "mn", "mo", "mtext"):
            text = node.text or ""
            total = sum(1.0 if _CJK.match(c) else 0.0 if c == _APPLY else 0.55 for c in text)
            spaced = tag == "mo" and node.get("form") == "infix" and node.get("lspace") is None
            return total + (0.55 if spaced else 0.0) + (0.4 if text in _BIGOP_CHARS and text else 0.0)
        if tag == "mspace":
            return max(0.0, float(node.get("width", "0em")[:-2]))
        if tag == "mfrac":
            return max(width(node[0]), width(node[1])) + 0.2
        if tag in ("msub", "msup", "msubsup"):
            return width(node[0]) + 0.7 * max(width(n) for n in node[1:])
        if tag in ("munder", "mover", "munderover"):
            return max([width(node[0])] + [0.7 * width(n) for n in node[1:]])
        if tag == "mtable":
            columns = max(len(row) for row in node)
            gap = 0.0 if node.get("columnspacing") == "0em" else 1.0
            return sum(max((width(row[c]) for row in node if c < len(row)), default=0.0) + gap for c in range(columns))
        return sum(width(child) for child in node) + (0.8 if tag in ("msqrt", "mroot") else 0.0)

    breakable = not any(_name(node) == "mtable" and node.get("displaystyle") == "true" for node in root.iter("{*}mtable"))
    return width(root), breakable


# --------------------------------------------------------------------------- independent comparison


def _symbol(char: str, style: str, scr: str = "") -> str:
    if char in _FROM_ALNUM:
        char, style, scr = _FROM_ALNUM[char]
    if scr == "fraktur" and style == "p" and char in "IR":
        return "ℑ" if char == "I" else "ℜ"  # the same characters as \\Im and \\Re
    if scr == "script" and style == "p" and char == "l":
        return "ℓ"  # what Word makes of \\ell when it saves
    if char in "&#":
        return char
    char = {"-": "−", "'": "′"}.get(char, char)  # Word stores these two as ASCII in math runs and draws the same glyph
    if char not in _LETTERS:
        style = "b" if style in ("b", "bi") else ""
        scr = scr if char.isdigit() else ""
    return ":".join(x for x in (char, style, scr) if x)


def _text_symbols(text: str, bold: bool, italic: bool) -> list[str]:
    flags = ("b" if bold else "") + ("i" if italic else "")
    return [c if c in "&#" else f"{' ' if c.isspace() else c}:text{flags}" for c in text if c != _ZWSP]


def _is_blank(char: str) -> bool:
    return char.isspace() or char in (_APPLY, _ZWSP, "\u205f", "\u2062", "\u2063")


def _takes_limits(base: str) -> bool:
    """A big operator or a word such as "lim": beside or below it, a limit means the same."""
    text = "".join(_FROM_ALNUM.get(c, (c,))[0] for c in base if not _is_blank(c))
    return text in _BIGOP_CHARS or bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9\-−]+", text))


def mathml_sequence(mathml: str | etree._Element) -> list[str]:
    """Symbols with style plus structure marks, in a normal order shared with omml_sequence."""
    root = etree.fromstring(mathml.encode("utf-8")) if isinstance(mathml, str) else mathml
    out: list[str] = []

    def many(nodes) -> None:
        for child in nodes:
            visit(child)

    def script(kind: str, node, base, sub, sup) -> None:
        out.append(kind + "(")
        visit(base)
        for mark, name in ((sub, "_"), (sup, "^")):
            if mark is not None:
                out.append(name)
                visit(mark)
        out.append(")")

    def visit(node) -> None:
        tag = _name(node)
        text = node.text or ""
        if tag == "mspace" or tag == "mprescripts":
            return
        if tag in ("mi", "mn", "mo"):
            if node.get("fence") == "true":
                out.append("|" + text if node.get("form") == "infix" else text)
                return
            for char in text:
                if not _is_blank(char):
                    base, style, scr = _decode(char, tag, node.get("mathvariant"), len(text) == 1)
                    out.append(_symbol(base, style, scr))
        elif tag == "mtext":
            variant = node.get("mathvariant") or ""
            out.extend(_text_symbols(text, "bold" in variant, "italic" in variant))
        elif tag == "mrow" and _is_fence(node):
            out.append("fence(")
            out.append("open:" + (node[0].text or ""))
            for child in node[1:-1]:
                if child.get("fence") == "true" and child.get("form") == "infix":
                    out.append("sep:" + (child.text or ""))
                else:
                    visit(child)
            out.append("close:" + (node[-1].text or ""))
            out.append(")")
        elif tag in ("math", "mrow", "mstyle"):
            many(node)
        elif tag == "mfrac":
            out.append("frac(" if node.get("linethickness") != "0" else "stack(")
            visit(node[0])
            out.append("/")
            visit(node[1])
            out.append(")")
        elif tag == "msqrt":
            out.append("root(")
            many(node)
            out.append(")")
        elif tag == "mroot":
            out.append("root[")
            visit(node[1])
            out.append("](")
            visit(node[0])
            out.append(")")
        elif tag in ("msub", "msup", "msubsup"):
            script("script", node, node[0], node[1] if tag != "msup" else None, node[-1] if tag != "msub" else None)
        elif tag in ("munder", "mover", "munderover"):
            info = _ACCENT_BY_CHAR.get(("under" if tag == "munder" else "over", node[1].text)) if _name(node[1]) == "mo" else None
            if info and node[1].get("stretchy") is not None and node[1].get("form") is None:
                out.append(f"{info[2]}:{info[3]}(")
                visit(node[0])
                out.append(")")
            else:
                flat = {_name(n) for n in node[0].iter()} <= {"mi", "mn", "mo", "mrow", "mspace", "mtext"}
                word, _, operand = "".join(node[0].itertext()).partition(_APPLY)
                kind = "script" if flat and all(map(_is_blank, operand)) and _takes_limits(word) else "limit"
                script(kind, node, node[0], node[1] if tag != "mover" else None, node[-1] if tag != "munder" else None)
        elif tag == "mmultiscripts":
            out.append("pre(_")
            visit(node[4])
            out.append("^")
            visit(node[5])
            out.append(")")
            if _is_empty(node[1]) and _is_empty(node[2]):
                visit(node[0])
            else:
                script("script", node, node[0], None if _is_empty(node[1]) else node[1], None if _is_empty(node[2]) else node[2])
        elif tag == "menclose":
            notation = node.get("notation")
            out.append({"top": "bar:top(", "bottom": "bar:bot("}.get(notation, f"box:{notation}("))
            many(node)
            out.append(")")
        elif tag == "mphantom":
            out.append("phantom(")
            many(node)
            out.append(")")
        elif tag == "mtable":
            out.append("table(")
            for row in node:
                out.append("row")
                for n, cell in enumerate(row):
                    if not (len(cell) == 1 and cell[0].get("class") == "efb-tag") and n:
                        out.append("cell")
                    many(cell)
            out.append(")")
        else:
            out.append("?" + tag)

    visit(root)
    return out


def omml_sequence(element: etree._Element) -> list[str]:
    """The same sequence read from OMML, written by this module or saved again by Word."""
    out: list[str] = []

    def val(node, path: str, default: str = "") -> str:
        found = node.find("/".join(_q("m:" + p) for p in path.split("/")))
        return default if found is None else found.get(_q("m:val"), "1")

    def on(node, path: str) -> bool:
        return val(node, path, "0") in ("1", "on", "true")

    def kids(node, name: str) -> list:
        return node.findall(_q("m:" + name))

    def inside(node, name: str) -> None:
        for found in kids(node, name)[:1]:
            for child in found:
                visit(child)

    def script(kind: str, base, marks) -> None:
        out.append(kind + "(")
        base()
        for sign, node, name in marks:
            out.append(sign)
            inside(node, name)
        out.append(")")

    def letters(node) -> None:
        props = node.find(_q("m:rPr"))
        word = node.find(_q("w:rPr"))
        text = "".join(t.text or "" for t in kids(node, "t"))
        normal = props is not None and props.find(_q("m:nor")) is not None and on(node, "rPr/nor")
        if normal:
            flags = [word is not None and (f := word.find(_q(t))) is not None and f.get(_q("w:val"), "1") not in ("0", "false") for t in ("w:b", "w:i")]
            out.extend(_text_symbols(text, *flags))
            return
        style, scr = val(node, "rPr/sty", "i"), val(node, "rPr/scr", "roman")
        for char in text:
            if in_array and char in "&#":
                out.extend(["cell"] if char == "&" else [])  # "#" only precedes the equation number
            elif not _is_blank(char):
                out.append(_symbol(char, style, "" if scr == "roman" else scr))

    in_array = 0

    def visit(node) -> None:
        nonlocal in_array
        if not isinstance(node.tag, str) or etree.QName(node).namespace != OMML_NS:
            return
        tag = etree.QName(node).localname
        if tag == "r":
            letters(node)
        elif tag in ("oMath", "oMathPara", "e", "box"):
            for child in node:
                visit(child)
        elif tag == "f":
            out.append("stack(" if val(node, "fPr/type", "bar") == "noBar" else "frac(")
            inside(node, "num")
            out.append("/")
            inside(node, "den")
            out.append(")")
        elif tag == "rad":
            if on(node, "radPr/degHide"):
                out.append("root(")
            else:
                out.append("root[")
                inside(node, "deg")
                out.append("](")
            inside(node, "e")
            out.append(")")
        elif tag in ("sSub", "sSup", "sSubSup"):
            marks = [("_", node, "sub")] if tag != "sSup" else []
            marks += [("^", node, "sup")] if tag != "sSub" else []
            script("script", lambda: inside(node, "e"), marks)
        elif tag == "sPre":
            out.append("pre(_")
            inside(node, "sub")
            out.append("^")
            inside(node, "sup")
            out.append(")")
            inside(node, "e")
        elif tag == "nary":
            bold = node.find(f"{_q('m:naryPr')}/{_q('m:ctrlPr')}/{_q('w:rPr')}/{_q('w:b')}") is not None
            sign = _symbol(val(node, "naryPr/chr", "∫"), "b" if bold else "p")
            marks = [("_", node, "sub")] if not on(node, "naryPr/subHide") else []
            marks += [("^", node, "sup")] if not on(node, "naryPr/supHide") else []
            if marks:
                script("script", lambda: out.append(sign), marks)
            else:
                out.append(sign)
            inside(node, "e")
        elif tag == "func":
            inside(node, "fName")
            inside(node, "e")
        elif tag in ("limLow", "limUpp"):
            inner, marks = node, []
            if tag == "limUpp":
                marks.append(("^", node, "lim"))
                nested = [c for c in kids(node, "e")[0] if etree.QName(c).localname != "ctrlPr"]
                if len(nested) == 1 and etree.QName(nested[0]).localname == "limLow":
                    inner = nested[0]
            if etree.QName(inner).localname == "limLow":
                marks.insert(0, ("_", inner, "lim"))
            words = "".join(t.text or "" for t in kids(inner, "e")[0].iter(_q("m:t")))
            only_runs = all(etree.QName(c).localname in ("r", "ctrlPr") for c in kids(inner, "e")[0])
            script("script" if only_runs and _takes_limits(words) else "limit", lambda: inside(inner, "e"), marks)
        elif tag == "acc":
            out.append(f"acc:{val(node, 'accPr/chr', chr(0x302))}(")
            inside(node, "e")
            out.append(")")
        elif tag == "bar":
            out.append(f"bar:{val(node, 'barPr/pos', 'bot')}(")
            inside(node, "e")
            out.append(")")
        elif tag == "groupChr":
            out.append(f"group:{val(node, 'groupChrPr/chr', '⏟')}(")
            inside(node, "e")
            out.append(")")
        elif tag == "d":
            out.append("fence(")
            out.append("open:" + val(node, "dPr/begChr", "("))
            for n, part in enumerate(kids(node, "e")):
                if n:
                    out.append("sep:" + val(node, "dPr/sepChr", "|"))
                visit(part)
            out.append("close:" + val(node, "dPr/endChr", ")"))
            out.append(")")
        elif tag == "borderBox":
            kind = "updiagonalstrike" if on(node, "borderBoxPr/strikeBLTR") else "downdiagonalstrike" if on(node, "borderBoxPr/strikeTLBR") else "box"
            out.append(f"box:{kind}(")
            inside(node, "e")
            out.append(")")
        elif tag == "phant":
            out.append("phantom(")
            inside(node, "e")
            out.append(")")
        elif tag == "m":
            out.append("table(")
            for row in kids(node, "mr"):
                out.append("row")
                for n, cell in enumerate(kids(row, "e")):
                    if n:
                        out.append("cell")
                    visit(cell)
            out.append(")")
        elif tag == "eqArr":
            numbered = len(kids(node, "e")) == 1 and val(node, "eqArrPr/maxDist") == "1"
            out.extend([] if numbered else ["table("])
            for row in kids(node, "e"):
                out.extend([] if numbered else ["row"])
                in_array += 1
                visit(row)
                in_array -= 1
            out.extend([] if numbered else [")"])
        elif tag not in ("ctrlPr",) and not tag.endswith("Pr"):
            out.append("?" + tag)

    visit(element)
    return out


@dataclass
class RoundTrip:
    ok: bool
    mathml: list[str]
    omml: list[str]
    message: str = ""  # Japanese, empty when ok


def check_roundtrip(tex: str) -> RoundTrip:
    """Convert and compare source symbols, MathML and OMML. Conversion errors raise MathError."""
    lexer = _Lexer(_strip_dollars(tex))
    lexer.read()
    expected: Counter[str] = Counter()
    for atom in lexer.atoms:
        if atom.kind in ("mi", "mn", "mo", "func", "bigop"):
            expected.update(_symbol(c, atom.style, atom.scr) for c in atom.text if not _is_blank(c))
        elif atom.kind in ("text", "tag"):
            expected.update(_text_symbols(atom.text, "b" in atom.style, "i" in atom.style))
    mathml = tex_to_mathml(tex)
    left, right = mathml_sequence(mathml), omml_sequence(mathml_to_omml(mathml))
    if left != right:
        n = next((k for k, (a, b) in enumerate(zip(left, right)) if a != b), min(len(left), len(right)))
        show = lambda seq: seq[n] if n < len(seq) else "（なし）"  # noqa: E731
        return RoundTrip(False, left, right, f"プレビューと Word の数式が {n + 1} 番目の記号で食い違います（{show(left)} と {show(right)}）。")
    found = Counter(left)
    lost = [s for s, count in expected.items() if found[s] < count]
    if lost:
        return RoundTrip(False, left, right, "変換後の数式に無い記号があります：" + "、".join(s.split(":")[0] for s in lost[:5]))
    return RoundTrip(True, left, right)
