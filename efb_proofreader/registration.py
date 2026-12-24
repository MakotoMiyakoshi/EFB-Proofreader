"""Finding where the print of a clean proof lies on the proof that carries the editor's handwriting.

The clean proof is a vector PDF, the marked one normally a scan of a paper print-out (it may also be a vector PDF).
Everything the application draws on the marked sheet goes through the mapping made here, so the module prefers "no
answer" to a doubtful one: `register_sheet` reports ok=False with a reason, and the mapping functions of such a result
raise `NotRegistered`.

Method
1. Both sheets become grey rasters whose pixels are tied to canonical points (`load_raster`). A scanned page is taken
   at the scanner's own pixels and tied to the page by the placement matrix of the image; no resolution is assumed.
2. ORB features and RANSAC give a similarity transform. This step has no opinion about page size, scale or rotation,
   so reduced, shifted, skewed, sideways and upside-down scans are found in the same way.
3. The clean print is warped onto the scan and small windows ("patches") that hold structure in both directions are
   compared by normalised correlation, which measures the remaining displacement at each patch.
4. Two thirds of the patches determine a homography and, on top of it, a smooth displacement field on a coarse grid
   (robust weights, second-difference smoothing whose strength is chosen by cross-validation inside that part).
   The remaining third is never used for fitting; all quoted residuals come from it.

Tolerance
The tolerance is a share of the measured height h of the body characters of the sheet: h / 6 (`TOLERANCE_SHARE`).
Japanese body text is set solid, so characters follow each other at a pitch of about h. A box displaced by h/6 still
covers five sixths of its own character and at most one sixth of a neighbour: the character that is meant stays
obvious, for subscripts and superscripts (about 0.6 h) as well, where the displacement is a little over a quarter of
the glyph. For 9 pt text this is 1.5 pt. It is a limit for acceptance, not the expected error.

All coordinates in the public functions are canonical points (see pdfgeo).
"""

from __future__ import annotations

import concurrent.futures as cf
import math
import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

import cv2
import numpy as np
import pymupdf

from . import pdfgeo
from .pdfgeo import Quad, Rect

WORK_DPI = 200.0  # raster resolution for vector pages; scans keep their own unless they are much finer
PX = WORK_DPI / 72.0  # pixels per point at that resolution
TOLERANCE_SHARE = 1.0 / 6.0
DEFAULT_CHAR_HEIGHT = 9.0

PATCH_HALF = (24, 20)  # px at WORK_DPI: about 17 x 15 pt, two characters by one and a half lines
PATCH_STEP = 44  # px, so that neighbouring patches hardly share pixels
PATCH_NCC = 0.60  # a patch below this has not been recognised on the scan
GRID_STEP = 60.0  # pt between the nodes of the displacement field
SMOOTHING = (25.0, 1.6, 0.1, 0.01)  # candidates, tried from stiff to soft
WEAK_CELL = 24.0  # pt
WEAK_RADIUS = 48.0  # pt

MIN_INLIERS = 30
MIN_PATCHES = 24
MIN_AGREEMENT = 0.5
MIN_COVERAGE = 0.35


class NotRegistered(ValueError):
    """The two sheets have no trustworthy mapping; the user has to draw a rectangle by hand."""


# ---------------------------------------------------------------------------------------------- rasters


@dataclass
class Raster:
    """A page as pixels, with the affine that takes pixel coordinates (centre of the first pixel = 0, 0) to canonical."""

    rgb: np.ndarray
    to_canon: np.ndarray  # 2 x 3
    width: float  # canonical page size, pt
    height: float
    kind: str  # "scan" | "vector"
    bilevel: bool = False

    @property
    def px_per_pt(self) -> float:
        a = self.to_canon[:, :2]
        return 1.0 / math.sqrt(abs(float(np.linalg.det(a))))

    @property
    def from_canon(self) -> np.ndarray:
        return cv2.invertAffineTransform(self.to_canon)

    def gray(self) -> np.ndarray:
        return self.rgb if self.rgb.ndim == 2 else cv2.cvtColor(self.rgb, cv2.COLOR_RGB2GRAY)


def _affine(m: np.ndarray, pts: np.ndarray) -> np.ndarray:
    pts = np.asarray(pts, np.float64).reshape(-1, 2)
    return pts @ m[:, :2].T + m[:, 2]


def _homography(h: np.ndarray, pts: np.ndarray) -> np.ndarray:
    pts = np.asarray(pts, np.float64).reshape(-1, 2)
    q = pts @ h[:, :2].T + h[:, 2]
    return q[:, :2] / q[:, 2:3]


def open_pdf(source):
    """A path, or the bytes of a PDF."""
    if isinstance(source, (bytes, bytearray)):
        return pymupdf.open(stream=bytes(source), filetype="pdf")
    return pymupdf.open(source)


def load_raster(source, sheet: int) -> Raster:
    """Raster of a sheet (1-based) in canonical orientation, without annotations."""
    doc = open_pdf(source)
    try:
        page = doc[sheet - 1]
        geom = pdfgeo.sheet_geom(page)
        page.set_rotation(0)  # in memory only: canonical space is the page before /Rotate
        page = doc[sheet - 1]
        scan = _scan_raster(doc, page, geom)
        if scan is not None:
            return scan
        px = page.get_pixmap(matrix=pymupdf.Matrix(PX, PX), colorspace=pymupdf.csRGB, alpha=False, annots=False)
        rgb = np.frombuffer(px.samples, np.uint8).reshape(px.height, px.stride)[:, : px.width * 3].reshape(px.height, px.width, 3).copy()
        to_canon = np.array([[1 / PX, 0, (px.x + 0.5) / PX], [0, 1 / PX, (px.y + 0.5) / PX]], np.float64)
        return Raster(rgb, to_canon, geom.width, geom.height, "vector")
    finally:
        doc.close()


def _scan_raster(doc, page, geom) -> Raster | None:
    """The image itself when the page is nothing but one page-filling image that is placed upright."""
    infos, images = page.get_image_info(), page.get_images()
    if len(infos) != 1 or len(images) != 1:
        return None
    info = infos[0]
    a, b, c, d, e, f = info["transform"]
    if abs(b) > 1e-3 or abs(c) > 1e-3 or a <= 0 or d <= 0:
        return None
    if a * d < 0.85 * geom.width * geom.height or page.get_text("text").strip() or page.get_drawings():
        return None
    px = pymupdf.Pixmap(doc, images[0][0])
    if px.alpha:
        return None
    bilevel = info["bpc"] == 1
    if px.n != 3:
        px = pymupdf.Pixmap(pymupdf.csRGB, px)
    rgb = np.frombuffer(px.samples, np.uint8).reshape(px.height, px.stride)[:, : px.width * 3].reshape(px.height, px.width, 3)
    h, w = rgb.shape[:2]
    finest = max(w / a, h / d)
    if finest > 1.5 * PX:  # a 400 or 600 dpi scan would only cost time
        nw, nh = max(1, round(w * PX / finest)), max(1, round(h * PX / finest))
        rgb = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_AREA)
        h, w = nh, nw
    else:
        rgb = rgb.copy()
    to_canon = np.array([[a / w, 0, e + 0.5 * a / w], [0, d / h, f + 0.5 * d / h]], np.float64)
    return Raster(rgb, to_canon, geom.width, geom.height, "scan", bilevel)


def red_mask(rgb: np.ndarray, margin: int = 40) -> np.ndarray:
    """Pixels coloured by a red pen (uint8 0/1)."""
    r, g, b = cv2.split(rgb)
    other = cv2.max(g, b)
    return (cv2.subtract(r, other) > margin).astype(np.uint8)


def print_gray(raster: Raster) -> np.ndarray:
    """Grey raster for comparison: red ink turned into paper, grey pencil lifted towards white."""
    g = raster.gray()
    if raster.rgb.ndim == 3 and raster.kind == "scan" and not raster.bilevel:
        red = cv2.dilate(red_mask(raster.rgb, 30), np.ones((3, 3), np.uint8))
        g = np.where(red > 0, np.uint8(255), g)
        lut = np.clip((np.arange(256) - 40) * 255.0 / 165.0, 0, 255).astype(np.uint8)  # pencil is lighter than print
        g = cv2.LUT(g, lut)
    return g


def char_height(source, sheet: int) -> float | None:
    """Median size of the characters on a sheet with a text layer, weighted by their number."""
    doc = open_pdf(source)
    try:
        sizes: list[float] = []
        for block in doc[sheet - 1].get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]:
            for line in block.get("lines", ()):
                for span in line["spans"]:
                    sizes += [span["size"]] * len(span["text"].strip())
        return float(np.median(sizes)) if len(sizes) >= 20 else None
    finally:
        doc.close()


# ---------------------------------------------------------------------------------------------- features


def _features(gray: np.ndarray, to_canon: np.ndarray, px_per_pt: float, count: int) -> tuple[np.ndarray, np.ndarray | None]:
    """ORB features at about 100 dpi. Positions are canonical points."""
    f = (100.0 / 72.0) / px_per_pt
    small = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA) if f < 0.9 else gray
    fx, fy = small.shape[1] / gray.shape[1], small.shape[0] / gray.shape[0]
    keys, desc = cv2.ORB_create(count, fastThreshold=8).detectAndCompute(small, None)
    if not keys:
        return np.zeros((0, 2)), None
    p = np.float64([k.pt for k in keys])
    p = np.column_stack(((p[:, 0] + 0.5) / fx - 0.5, (p[:, 1] + 0.5) / fy - 0.5))
    return _affine(to_canon, p), desc


def _similarity(fa, fb, iterations: int = 4000) -> tuple[int, np.ndarray | None]:
    """RANSAC similarity from matched features, in points. The seed is fixed: the same input gives the same answer."""
    if fa[1] is None or fb[1] is None or len(fa[0]) < 12 or len(fb[0]) < 12:
        return 0, None
    m = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True).match(fa[1], fb[1])
    if len(m) < 12:
        return 0, None
    p = fa[0][[x.queryIdx for x in m]].astype(np.float32)
    q = fb[0][[x.trainIdx for x in m]].astype(np.float32)
    cv2.setRNGSeed(20)
    a, inl = cv2.estimateAffinePartial2D(p, q, method=cv2.RANSAC, ransacReprojThreshold=2.0, maxIters=iterations, confidence=0.9995)
    if a is None:
        return 0, None
    return int(inl.sum()), np.vstack([a, [0, 0, 1]])


# ---------------------------------------------------------------------------------------------- mapping


class _Map:
    """Homography plus displacement field, vectorised. Clean canonical -> marked canonical."""

    def __init__(self, h: np.ndarray, grid: dict[str, Any] | None = None):
        self.h = np.asarray(h, np.float64)
        self.hi = np.linalg.inv(self.h)
        self.grid = grid
        if grid is not None:
            self.d = np.stack([np.asarray(grid["dx"], np.float64), np.asarray(grid["dy"], np.float64)], -1)

    def field(self, pts: np.ndarray) -> np.ndarray:
        if self.grid is None:
            return np.zeros_like(pts)
        ny, nx = self.d.shape[:2]
        gx = np.clip(pts[:, 0] / self.grid["step_x"], 0, nx - 1 - 1e-9)
        gy = np.clip(pts[:, 1] / self.grid["step_y"], 0, ny - 1 - 1e-9)
        ix, iy = gx.astype(int), gy.astype(int)
        u, v = (gx - ix)[:, None], (gy - iy)[:, None]
        d = self.d
        return (d[iy, ix] * (1 - u) + d[iy, ix + 1] * u) * (1 - v) + (d[iy + 1, ix] * (1 - u) + d[iy + 1, ix + 1] * u) * v

    def forward(self, pts) -> np.ndarray:
        pts = np.asarray(pts, np.float64).reshape(-1, 2)
        return _homography(self.h, pts) + self.field(pts)

    def inverse(self, pts) -> np.ndarray:
        q = np.asarray(pts, np.float64).reshape(-1, 2)
        p = _homography(self.hi, q)
        if self.grid is not None:
            for _ in range(12):  # contraction: the field changes by a few thousandths per point
                n = _homography(self.hi, q - self.field(p))
                done = float(np.abs(n - p).max(initial=0.0)) < 1e-7
                p = n
                if done:
                    break
        return p


def _node_basis(pts: np.ndarray, size: tuple[float, float]) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """Bilinear interpolation of node values: per point the four nodes and their weights."""
    nx, ny = max(2, round(size[0] / GRID_STEP) + 1), max(2, round(size[1] / GRID_STEP) + 1)
    sx, sy = size[0] / (nx - 1), size[1] / (ny - 1)
    gx = np.clip(pts[:, 0] / sx, 0, nx - 1 - 1e-9)
    gy = np.clip(pts[:, 1] / sy, 0, ny - 1 - 1e-9)
    ix, iy = gx.astype(int), gy.astype(int)
    u, v = gx - ix, gy - iy
    k = iy * nx + ix
    return (np.column_stack((k, k + 1, k + nx, k + nx + 1)),
            np.column_stack(((1 - u) * (1 - v), u * (1 - v), (1 - u) * v, u * v)),
            {"nx": nx, "ny": ny, "step_x": sx, "step_y": sy})


def _smoothness(nx: int, ny: int) -> np.ndarray:
    """Second differences in both directions and the mixed one: straight fields cost nothing."""
    rows = []
    for j in range(ny):
        for i in range(nx):
            k = j * nx + i
            if 0 < i < nx - 1:
                rows.append({k - 1: 1, k: -2, k + 1: 1})
            if 0 < j < ny - 1:
                rows.append({k - nx: 1, k: -2, k + nx: 1})
            if i < nx - 1 and j < ny - 1:
                rows.append({k: 1.4, k + 1: -1.4, k + nx: -1.4, k + nx + 1: 1.4})
    m = np.zeros((len(rows), nx * ny))
    for r, row in enumerate(rows):
        for k, v in row.items():
            m[r, k] = v
    return m.T @ m + 1e-6 * np.eye(nx * ny)


def _robust_field(node: np.ndarray, weight: np.ndarray, pen: np.ndarray, d: np.ndarray, w0: np.ndarray, lam: float, rounds: int = 6) -> np.ndarray:
    """Penalised least squares with Tukey weights on the length of the residual.

    Assembled by hand and solved with OpenCV: the threaded BLAS behind NumPy slows down badly when several worker
    processes solve many small systems at the same time.
    """
    n = len(pen)
    pair = (node[:, :, None] * n + node[:, None, :]).ravel()
    prod = weight[:, :, None] * weight[:, None, :]
    w = w0.copy()
    c = np.zeros((n, 2))
    for _ in range(rounds):
        a = np.bincount(pair, (prod * w[:, None, None]).ravel(), n * n).reshape(n, n) + lam * pen
        b = np.column_stack([np.bincount(node.ravel(), (weight * (w * d[:, k])[:, None]).ravel(), n) for k in (0, 1)])
        c = cv2.solve(a, b, flags=cv2.DECOMP_CHOLESKY)[1]
        r = np.hypot(*(d - (weight[:, :, None] * c[node]).sum(1)).T)
        s = max(0.12, 1.4826 * float(np.median(r)))  # pt; never tighter than the noise of one patch
        w = w0 * np.clip(1 - (r / (4.0 * s)) ** 2, 0, None) ** 2
    return c


def _fit_field(pts: np.ndarray, d: np.ndarray, w: np.ndarray, size: tuple[float, float], lam: float | None = None) -> dict[str, Any]:
    node, weight, g = _node_basis(pts, size)
    pen = _smoothness(g["nx"], g["ny"])
    if lam is None:
        fold = (np.arange(len(pts)) * 7) % 3
        best = math.inf
        for cand in SMOOTHING:
            e = []
            for k in range(3):
                tr, te = fold != k, fold == k
                c = _robust_field(node[tr], weight[tr], pen, d[tr], w[tr], cand, 3)
                e.append(np.hypot(*(d[te] - (weight[te][:, :, None] * c[node[te]]).sum(1)).T))
            cost = float(np.minimum(np.concatenate(e), 1.0).mean())
            if cost < best - 0.002:
                best, lam = cost, cand
    c = _robust_field(node, weight, pen, d, w, lam)
    ny, nx = g["ny"], g["nx"]
    return {"nx": nx, "ny": ny, "step_x": g["step_x"], "step_y": g["step_y"], "smoothing": lam,
            "dx": np.round(c[:, 0].reshape(ny, nx), 4).tolist(), "dy": np.round(c[:, 1].reshape(ny, nx), 4).tolist()}


# ---------------------------------------------------------------------------------------------- patches


@dataclass
class _Patches:
    clean: np.ndarray  # n x 2, centre on the clean sheet, canonical
    disp: np.ndarray  # n x 2, measured minus predicted position on the marked sheet, pt
    ncc: np.ndarray
    good: np.ndarray  # recognised, unique and sharp in both directions


def _patch_centres(gray: np.ndarray, half: tuple[int, int], step: int) -> np.ndarray:
    """Pixel positions of windows with structure in both directions (text, not a lone rule or white paper)."""
    g = cv2.GaussianBlur(gray, (0, 0), 1.0)
    gx, gy = cv2.Sobel(g, cv2.CV_32F, 1, 0) / 8, cv2.Sobel(g, cv2.CV_32F, 0, 1) / 8
    k = (2 * half[0] + 1, 2 * half[1] + 1)
    xx, yy, xy = (cv2.boxFilter(v, cv2.CV_32F, k) for v in (gx * gx, gy * gy, gx * gy))
    weak = (xx + yy) / 2 - np.sqrt(((xx - yy) / 2) ** 2 + xy * xy)
    ys = np.arange(half[1] + 2, gray.shape[0] - half[1] - 2, step)
    xs = np.arange(half[0] + 2, gray.shape[1] - half[0] - 2, step)
    if not len(ys) or not len(xs):
        return np.zeros((0, 2), int)
    keep = weak[np.ix_(ys, xs)] > 25.0
    iy, ix = np.nonzero(keep)
    return np.column_stack((xs[ix], ys[iy]))


def _warp(gray: np.ndarray, clean: Raster, marked: Raster, m: _Map, shape: tuple[int, int]) -> np.ndarray:
    """The clean print as it should appear in the pixels of the marked raster."""
    h, w = shape
    cell = 16
    gw, gh = w // cell + 2, h // cell + 2
    xs, ys = np.arange(gw) * cell, np.arange(gh) * cell
    nodes = np.stack(np.meshgrid(xs, ys), -1).reshape(-1, 2).astype(np.float64)
    src = _affine(clean.from_canon, m.inverse(_affine(marked.to_canon, nodes))).astype(np.float32).reshape(gh, gw, 2)
    # bilinear interpolation between the nodes, evaluated at every pixel
    up = np.float32([[1 / cell, 0, 0], [0, 1 / cell, 0]])
    mx = cv2.warpAffine(src[..., 0], up, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
    my = cv2.warpAffine(src[..., 1], up, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
    return cv2.remap(gray, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=255)


def _peak(r: np.ndarray) -> tuple[float, float, float, float, float]:
    """Position (sub-pixel), height, height of the best rival, and the flatter of the two curvatures."""
    _, top, _, (px, py) = cv2.minMaxLoc(r)
    h, w = r.shape
    sx = sy = 0.0
    curve = 1.0
    if 0 < px < w - 1:
        a, b, c = float(r[py, px - 1]), float(r[py, px]), float(r[py, px + 1])
        k = a - 2 * b + c
        sx, curve = (0.5 * (a - c) / k if k < -1e-6 else 0.0), min(curve, -k)
    else:
        curve = 0.0
    if 0 < py < h - 1:
        a, b, c = float(r[py - 1, px]), float(r[py, px]), float(r[py + 1, px])
        k = a - 2 * b + c
        sy, curve = (0.5 * (a - c) / k if k < -1e-6 else 0.0), min(curve, -k)
    else:
        curve = 0.0
    rest = r.copy()
    rest[max(0, py - 4): py + 5, max(0, px - 4): px + 5] = -1
    return px + sx, py + sy, float(top), float(rest.max()), curve


def _measure(gc: np.ndarray, clean: Raster, gm: np.ndarray, marked: Raster, m: _Map, centres: np.ndarray,
             half: tuple[int, int], search: int) -> _Patches:
    """Displacement of each clean patch on the marked sheet relative to what the mapping predicts."""
    warped = cv2.GaussianBlur(_warp(gc, clean, marked, m, gm.shape), (0, 0), 0.9)
    pts = _affine(clean.to_canon, centres)
    q = _affine(marked.from_canon, m.forward(pts))
    # window extent follows a rotation by a quarter turn
    n = len(pts)
    disp, ncc, good = np.zeros((n, 2)), np.zeros(n), np.zeros(n, bool)
    h, w = gm.shape
    lin = marked.to_canon[:, :2]
    hx, hy = half
    e = _affine(marked.from_canon, m.forward(pts[:1] + [[10.0, 0.0]])) - q[:1] if n else np.zeros((1, 2))
    if n and abs(e[0, 1]) > abs(e[0, 0]):
        hx, hy = hy, hx
    for i in range(n):
        x, y = int(round(q[i, 0])), int(round(q[i, 1]))
        if x - hx - search < 0 or y - hy - search < 0 or x + hx + search >= w or y + hy + search >= h:
            continue
        t = warped[y - hy: y + hy + 1, x - hx: x + hx + 1]
        if int(t.max()) - int(t.min()) < 40:
            continue
        win = gm[y - hy - search: y + hy + search + 1, x - hx - search: x + hx + search + 1]
        px, py, top, rival, curve = _peak(cv2.matchTemplate(win, t, cv2.TM_CCOEFF_NORMED))
        ncc[i] = top
        disp[i] = lin @ np.array([px - search, py - search])
        good[i] = top >= PATCH_NCC and top - rival > 0.08 and curve > 0.012
    return _Patches(pts, disp, ncc, good)


# ---------------------------------------------------------------------------------------------- registration


@dataclass
class WeakRegion:
    rect: Rect  # on the clean sheet
    code: str  # no_text | large_residual | extrapolation
    reason: str


WEAK_REASON = {
    "no_text": "近くに位置合わせの手がかりになる印刷がありません。",
    "large_residual": "この付近では位置合わせの誤差が許容差を超えています。",
    "extrapolation": "位置合わせに使った印刷の外側です。",
}


@dataclass
class Registration:
    """Mapping from the clean sheet to the marked sheet, with the evidence for it."""

    marked_sheet: int
    clean_sheet: int
    ok: bool = False
    code: str = ""  # machine-readable outcome
    reason: str = ""  # the same for the user
    homography: list[list[float]] | None = None
    grid: dict[str, Any] | None = None
    clean_size: tuple[float, float] = (0.0, 0.0)
    marked_size: tuple[float, float] = (0.0, 0.0)
    metrics: dict[str, Any] = field(default_factory=dict)
    weak_regions: list[WeakRegion] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    # -- mapping
    def _m(self) -> _Map:
        if not self.ok or self.homography is None:
            raise NotRegistered(self.reason or "この面は位置合わせができていません。")
        m = self.__dict__.get("_cache")
        if m is None:
            m = self.__dict__["_cache"] = _Map(np.array(self.homography), self.grid)
        return m

    def map_points(self, pts) -> np.ndarray:
        """n x 2 clean canonical -> n x 2 marked canonical."""
        return self._m().forward(pts)

    def inverse_points(self, pts) -> np.ndarray:
        return self._m().inverse(pts)

    def map_point(self, x: float, y: float) -> tuple[float, float]:
        p = self._m().forward([[x, y]])[0]
        return float(p[0]), float(p[1])

    def inverse_point(self, x: float, y: float) -> tuple[float, float]:
        p = self._m().inverse([[x, y]])[0]
        return float(p[0]), float(p[1])

    def map_quad(self, quad: Sequence[float]) -> Quad:
        return [float(v) for v in self._m().forward(np.asarray(quad, np.float64).reshape(4, 2)).ravel()]

    def inverse_quad(self, quad: Sequence[float]) -> Quad:
        return [float(v) for v in self._m().inverse(np.asarray(quad, np.float64).reshape(4, 2)).ravel()]

    def map_rect(self, rect: Rect) -> Rect:
        return pdfgeo.quad_bbox(self.map_quad(pdfgeo.rect_to_quad(rect)))

    def inverse_rect(self, rect: Rect) -> Rect:
        return pdfgeo.quad_bbox(self.inverse_quad(pdfgeo.rect_to_quad(rect)))

    # -- trust
    @property
    def tolerance(self) -> float:
        return float(self.metrics.get("tolerance", DEFAULT_CHAR_HEIGHT * TOLERANCE_SHARE))

    def weak_at(self, rect: Rect) -> list[WeakRegion]:
        """Weak regions touched by a rectangle on the clean sheet; empty means the mapping may be used there."""
        x0, y0, x1, y1 = rect
        return [w for w in self.weak_regions if w.rect[0] < x1 and x0 < w.rect[2] and w.rect[1] < y1 and y0 < w.rect[3]]

    # -- storage
    def to_json(self) -> dict[str, Any]:
        d = {k: v for k, v in self.__dict__.items() if not k.startswith("_")}
        d["weak_regions"] = [asdict(w) for w in self.weak_regions]
        d["clean_size"], d["marked_size"] = list(self.clean_size), list(self.marked_size)
        d["format"] = 1
        return d

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Registration":
        d = {k: v for k, v in d.items() if k != "format"}
        d["weak_regions"] = [WeakRegion(**w) for w in d.get("weak_regions", ())]
        d["clean_size"], d["marked_size"] = tuple(d["clean_size"]), tuple(d["marked_size"])
        return cls(**d)

    def __getstate__(self):
        return {k: v for k, v in self.__dict__.items() if not k.startswith("_")}


FAIL_REASON = {
    "blank_clean": "清刷りのこの面には、位置合わせに使える印刷がほとんどありません。",
    "blank_marked": "校閲入りのこの面には、位置合わせに使える印刷がほとんどありません。",
    "no_match": "二つの面に共通する印刷が見つかりません。別の頁か、別の版の可能性があります。",
    "implausible": "求めた変換が紙のスキャンとしてあり得ない形になりました。位置合わせを採用しません。",
    "few_patches": "照合できた箇所が少なすぎるため、位置合わせを採用しません。",
    "disagree": "面の多くの箇所で印刷が一致しません。別の頁か、別の版の可能性があります。",
    "one_sided": "照合できた箇所が面の一部に偏っているため、位置合わせを採用しません。",
    "inaccurate": "位置合わせの誤差が許容差を超えています。",
    "ok": "位置合わせができました。",
}


def _fail(reg: Registration, code: str) -> Registration:
    reg.ok, reg.code, reg.reason = False, code, FAIL_REASON[code]
    return reg


def register_sheet(marked_path, marked_sheet: int, clean_path, clean_sheet: int) -> Registration:
    """Map one clean sheet onto one marked sheet. Check `.ok` before using the mapping."""
    marked, clean = load_raster(marked_path, marked_sheet), load_raster(clean_path, clean_sheet)
    return register_rasters(marked, clean, marked_sheet, clean_sheet, char_height(clean_path, clean_sheet))


def register_rasters(marked: Raster, clean: Raster, marked_sheet: int = 1, clean_sheet: int = 1, height: float | None = None) -> Registration:
    reg = Registration(marked_sheet, clean_sheet, clean_size=(clean.width, clean.height), marked_size=(marked.width, marked.height))
    height = height or DEFAULT_CHAR_HEIGHT
    gm, gc = print_gray(marked), print_gray(clean)
    fc = _features(gc, clean.to_canon, clean.px_per_pt, 4000)
    fm = _features(gm, marked.to_canon, marked.px_per_pt, 4000)
    if len(fc[0]) < 60:
        return _fail(reg, "blank_clean")
    if len(fm[0]) < 60:
        return _fail(reg, "blank_marked")
    inliers, h = _similarity(fc, fm)
    reg.metrics["inliers"] = inliers
    if h is None or inliers < MIN_INLIERS:
        return _fail(reg, "no_match")
    if not _plausible(h):
        return _fail(reg, "implausible")

    centres = _patch_centres(gc, PATCH_HALF, PATCH_STEP)
    if len(centres) < MIN_PATCHES:
        return _fail(reg, "blank_clean")
    gmb = cv2.GaussianBlur(gm, (0, 0), 0.6)
    held = ((centres[:, 0] // PATCH_STEP) + 2 * (centres[:, 1] // PATCH_STEP)) % 3 == 0
    size = (clean.width, clean.height)
    m = _Map(h)
    for search, smoothing in ((16, 1.6), (9, None)):
        p = _measure(gc, clean, gmb, marked, m, centres, PATCH_HALF, search)
        use = p.good & ~held
        if use.sum() < MIN_PATCHES * 2 // 3:
            reg.metrics["patches"], reg.metrics["agreement"] = len(centres), round(float(p.good.mean()), 3)
            return _fail(reg, "disagree" if len(centres) >= 2 * MIN_PATCHES else "few_patches")
        target = m.forward(p.clean) + p.disp
        h2, _ = cv2.findHomography(p.clean[use].astype(np.float64), target[use], cv2.RANSAC, 1.5, maxIters=4000, confidence=0.999)
        if h2 is None or not _plausible(h2):
            return _fail(reg, "implausible")
        d = target - _homography(h2, p.clean)
        m = _Map(h2, _fit_field(p.clean[use], d[use], p.ncc[use], size, smoothing))
    p = _measure(gc, clean, gmb, marked, m, centres, PATCH_HALF, 9)
    if marked.kind == "vector":
        m, p = _simplest(m, p, held)
    err = np.hypot(*p.disp.T)
    judge = p.good & held
    if judge.sum() < MIN_PATCHES // 3:
        return _fail(reg, "few_patches")

    e = err[judge]
    lin = _linear_part(m, p.clean[p.good])
    tol = height * TOLERANCE_SHARE
    recognised = p.ncc >= PATCH_NCC
    reg.homography = [[float(v) for v in row] for row in m.h]
    reg.grid = m.grid
    reg.metrics.update({
        "patches": int(len(centres)), "fitted": int((p.good & ~held).sum()), "held_out": int(judge.sum()),
        "median": round(float(np.median(e)), 3), "p95": round(float(np.percentile(e, 95)), 3), "max": round(float(e.max()), 3),
        "tolerance": round(tol, 3), "char_height": round(height, 2),
        "agreement": round(float(recognised.mean()), 3), "coverage": round(_coverage(p.clean, p.good), 3),
        "scale_x": round(float(np.hypot(*lin[:, 0])), 5), "scale_y": round(float(np.hypot(*lin[:, 1])), 5),
        "rotation": round(math.degrees(math.atan2(lin[1, 0], lin[0, 0])), 3),
        "smoothing": m.grid["smoothing"] if m.grid else None,
    })
    if reg.metrics["agreement"] < MIN_AGREEMENT:
        return _fail(reg, "disagree")
    if reg.metrics["coverage"] < MIN_COVERAGE:
        return _fail(reg, "one_sided")
    if reg.metrics["p95"] > tol:
        return _fail(reg, "inaccurate")
    reg.ok, reg.code, reg.reason = True, "ok", FAIL_REASON["ok"]
    reg.weak_regions, share = _weak_regions(p, held, err, size, tol)
    reg.metrics["weak_share"] = round(share, 4)
    if abs(reg.metrics["rotation"]) > 45:
        reg.warnings.append("スキャンの向きが清刷りと違います（約%d度）。" % round(reg.metrics["rotation"]))
    if reg.metrics["agreement"] < 0.93:
        reg.warnings.append("印刷が一致しない箇所があります。版が違う可能性があります。")
    return reg


def _linear_part(m: _Map, pts: np.ndarray) -> np.ndarray:
    """2 x 2 matrix of the affine map closest to the whole mapping over the printed area: scale and rotation."""
    a = np.column_stack((pts - pts.mean(0), np.ones(len(pts))))
    return cv2.solve(a, m.forward(pts), flags=cv2.DECOMP_SVD)[1][:2].T


def _plausible(h: np.ndarray) -> bool:
    """A sheet of paper on a scanner: not mirrored, nearly the same scale both ways, right angles, no perspective."""
    a = h[:2, :2] / h[2, 2]
    sx, sy = np.hypot(*a[:, 0]), np.hypot(*a[:, 1])
    if not (0.3 < sx < 3.5 and 0.3 < sy < 3.5) or np.linalg.det(a) <= 0:
        return False
    skew = abs(float(a[:, 0] @ a[:, 1]) / (sx * sy))
    return abs(sx / sy - 1) < 0.06 and skew < 0.04 and float(np.hypot(*h[2, :2] / h[2, 2])) < 1e-4


def _simplest(m: _Map, p: _Patches, held: np.ndarray) -> tuple[_Map, _Patches]:
    """Between two vector pages a plain shift (or none) is preferred when it explains the held-out patches as well."""
    q = m.forward(p.clean) + p.disp  # where the print was found
    fit, judge = p.good & ~held, p.good & held
    if not judge.any():
        return m, p
    full = np.percentile(np.hypot(*p.disp[judge].T), 95)
    shift = np.median((q - p.clean)[fit], axis=0)
    if np.hypot(*shift) < 0.08:
        shift = np.zeros(2)
    cand = _Map(np.array([[1, 0, shift[0]], [0, 1, shift[1]], [0, 0, 1.0]]))
    d = q - cand.forward(p.clean)
    if np.percentile(np.hypot(*d[judge].T), 95) <= full + 0.08:
        return cand, _Patches(p.clean, d, p.ncc, p.good)
    return m, p


def _coverage(pts: np.ndarray, good: np.ndarray) -> float:
    """Area spanned by the recognised patches relative to the area spanned by all of them."""
    if good.sum() < 3:
        return 0.0
    a = cv2.contourArea(cv2.convexHull(pts.astype(np.float32)))
    return float(cv2.contourArea(cv2.convexHull(pts[good].astype(np.float32))) / a) if a > 0 else 0.0


def _weak_regions(p: _Patches, held: np.ndarray, err: np.ndarray, size: tuple[float, float], tol: float) -> tuple[list[WeakRegion], float]:
    """Cells of the clean sheet where the mapping is not supported by print nearby, joined into rectangles."""
    pts = p.clean[p.good]
    nx, ny = math.ceil(size[0] / WEAK_CELL), math.ceil(size[1] / WEAK_CELL)
    c = np.stack(np.meshgrid((np.arange(nx) + 0.5) * WEAK_CELL, (np.arange(ny) + 0.5) * WEAK_CELL), -1).reshape(-1, 2)
    dist = np.hypot(c[:, None, 0] - pts[None, :, 0], c[:, None, 1] - pts[None, :, 1])
    near = dist < WEAK_RADIUS
    hull = cv2.convexHull(pts.astype(np.float32))
    inside = np.array([cv2.pointPolygonTest(hull, (float(x), float(y)), True) for x, y in c]) > -WEAK_CELL / 2
    code = np.zeros(len(c), int)
    code[near.sum(1) < 3] = 1
    # judged on held-out patches where there are some, otherwise on all recognised ones
    hp, he = p.clean[p.good & held], err[p.good & held]
    hd = np.hypot(c[:, None, 0] - hp[None, :, 0], c[:, None, 1] - hp[None, :, 1]) < WEAK_RADIUS
    for i in np.nonzero(hd.any(1))[0]:
        if np.percentile(he[hd[i]], 80) > tol:
            code[i] = 2
    code[~inside & (code != 1)] = 3
    code = code.reshape(ny, nx)
    # share of the printed part of the sheet that is weak
    q = np.floor(p.clean / WEAK_CELL).astype(int)
    share = float((code[np.clip(q[:, 1], 0, ny - 1), np.clip(q[:, 0], 0, nx - 1)] > 0).mean())
    names = {1: "no_text", 2: "large_residual", 3: "extrapolation"}
    out: list[WeakRegion] = []
    open_: dict[tuple[int, int, int], list[int]] = {}
    for j in range(ny + 1):
        runs: dict[tuple[int, int, int], int] = {}
        if j < ny:
            i = 0
            while i < nx:
                k = i
                while k < nx and code[j, k] == code[j, i]:
                    k += 1
                if code[j, i]:
                    runs[(i, k, int(code[j, i]))] = j
                i = k
        for key in [k for k in open_ if k not in runs]:
            a, b = open_.pop(key)
            out.append(WeakRegion([key[0] * WEAK_CELL, a * WEAK_CELL, min(size[0], key[1] * WEAK_CELL), min(size[1], b * WEAK_CELL)],
                                  names[key[2]], WEAK_REASON[names[key[2]]]))
        for key in runs:
            if key in open_:
                open_[key][1] = j + 1
            else:
                open_[key] = [j, j + 1]
    return out, share


# ---------------------------------------------------------------------------------------------- pairing of sheets

MATCH_DPI = 100.0
MATCH_FEATURES = 1000
SAME = 0.93  # share of recognised patches above which the print counts as the same version
CLOSE = 0.02  # two partners whose shares differ by less are told apart by the order of the sheets


@dataclass
class SheetFeatures:
    """What pairing needs to know about a sheet. Small enough to be sent between processes."""

    sheet: int
    points: np.ndarray
    desc: np.ndarray | None
    gray: np.ndarray  # MATCH_DPI
    to_canon: np.ndarray
    width: float
    height: float

    @property
    def from_canon(self) -> np.ndarray:
        return cv2.invertAffineTransform(self.to_canon)

    def light(self) -> "SheetFeatures":
        return SheetFeatures(self.sheet, self.points, self.desc, self.gray[:0], self.to_canon, self.width, self.height)


@dataclass
class Candidate:
    marked_sheet: int
    clean_sheet: int
    inliers: int
    similarity: list[list[float]] | None = None
    agreement: float = 0.0  # share of the clean print found again on the marked sheet


@dataclass
class SheetMatch:
    marked_sheet: int
    clean_sheet: int | None  # None: nothing to pair with, see status
    status: str  # matched | doubtful | similar | none
    confidence: float  # 0..1
    reason: str
    alternatives: list[dict[str, Any]] = field(default_factory=list)  # {"clean_sheet", "agreement", "inliers"}
    similar_to: int | None = None  # clean sheet that a "similar" sheet resembles
    preferred_sheet: int | None = None  # the marked sheet that was paired with it instead

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "SheetMatch":
        return cls(**d)


def sheet_features(source, sheet: int) -> SheetFeatures:
    """Step 1 of pairing, once per sheet of either document."""
    ra = load_raster(source, sheet)
    g = print_gray(ra)
    f = (MATCH_DPI / 72.0) / ra.px_per_pt
    small = cv2.resize(g, None, fx=f, fy=f, interpolation=cv2.INTER_AREA) if f < 1 else g
    kx, ky = g.shape[1] / small.shape[1], g.shape[0] / small.shape[0]
    up = np.array([[kx, 0, 0.5 * kx - 0.5], [0, ky, 0.5 * ky - 0.5], [0, 0, 1]])
    to_canon = ra.to_canon @ up
    pts, desc = _features(small, to_canon, MATCH_DPI / 72.0, MATCH_FEATURES)
    return SheetFeatures(sheet, pts, desc, small, to_canon, ra.width, ra.height)


def rank_candidates(marked: SheetFeatures, clean: Sequence[SheetFeatures], keep: int = 3) -> list[Candidate]:
    """Step 2, once per marked sheet: clean sheets with a consistent arrangement of common features, best first."""
    out = []
    for c in clean:
        n, h = _similarity((c.points, c.desc), (marked.points, marked.desc), 1500)
        if h is not None and n >= 12 and _plausible(h):
            out.append(Candidate(marked.sheet, c.sheet, n, h.tolist()))
    return sorted(out, key=lambda x: -x.inliers)[:keep]


def verify_candidate(marked: SheetFeatures, clean: SheetFeatures, cand: Candidate) -> Candidate:
    """Step 3, once per candidate: how much of the clean print is found again on the marked sheet."""
    half, step = (18, 15), 32
    centres = _patch_centres(clean.gray, half, step)
    if len(centres) >= 12:
        p = _measure(clean.gray, clean, marked.gray, marked, _Map(np.array(cand.similarity)), centres, half, 9)
        cand.agreement = round(float((p.ncc >= PATCH_NCC).mean()), 4)
    return cand


def decide_matches(marked_sheets: Iterable[int], candidates: Iterable[Candidate]) -> list[SheetMatch]:
    """Step 4: one partner for each sheet, the closest print first, the order of the sheets where prints are equal."""
    cands = [c for c in candidates if c.agreement >= MIN_AGREEMENT]
    by_m: dict[int, list[Candidate]] = {}
    by_c: dict[int, list[Candidate]] = {}
    for c in sorted(cands, key=lambda x: -x.agreement):
        by_m.setdefault(c.marked_sheet, []).append(c)
        by_c.setdefault(c.clean_sheet, []).append(c)

    def margin(c: Candidate) -> float:
        rivals = [x.agreement for x in by_m[c.marked_sheet] + by_c[c.clean_sheet] if x is not c]
        return c.agreement - max(rivals, default=0.0)

    chosen: dict[int, Candidate] = {}
    used: set[int] = set()
    for c in sorted(cands, key=lambda x: -margin(x)):
        if margin(c) >= CLOSE and c.marked_sheet not in chosen and c.clean_sheet not in used:
            chosen[c.marked_sheet] = c
            used.add(c.clean_sheet)
    anchors = dict(chosen)

    def disorder(c: Candidate) -> int:
        """Number of steps by which a pair breaks the sequence given by its nearest certain neighbours."""
        before = [m for m in anchors if m < c.marked_sheet]
        after = [m for m in anchors if m > c.marked_sheet]
        d = 0
        if before:
            m = max(before)
            d += abs((c.clean_sheet - anchors[m].clean_sheet) - (c.marked_sheet - m))
        if after:
            m = min(after)
            d += abs((anchors[m].clean_sheet - c.clean_sheet) - (m - c.marked_sheet))
        return d

    by_order: set[int] = set()
    for c in sorted((c for c in cands if c.marked_sheet not in chosen), key=lambda x: (-round(x.agreement / CLOSE), disorder(x), -x.agreement)):
        if c.marked_sheet not in chosen and c.clean_sheet not in used:
            chosen[c.marked_sheet] = c
            used.add(c.clean_sheet)
            by_order.add(c.marked_sheet)

    seq = sorted(chosen)
    clean_seq = [chosen[m].clean_sheet for m in seq]
    out = []
    for m in marked_sheets:
        alt = [{"clean_sheet": c.clean_sheet, "agreement": c.agreement, "inliers": c.inliers} for c in by_m.get(m, []) if chosen.get(m) is not c]
        c = chosen.get(m)
        if c is None:
            best = by_m.get(m)
            if not best:
                out.append(SheetMatch(m, None, "none", 0.0, "清刷りに対応する面が見つかりません。"))
                continue
            k = best[0].clean_sheet
            other = next((x for x in chosen.values() if x.clean_sheet == k), None)
            same = best[0].agreement >= SAME and other.agreement - best[0].agreement < CLOSE
            text = (f"清刷りの第{k}面と同じ印刷ですが、校閲入りの第{other.marked_sheet}面を対応させました。同じ面が重複している可能性があります。" if same else
                    f"清刷りの第{k}面に似ていますが、印刷の一致は{best[0].agreement:.0%}です。別の版の可能性があります。第{k}面には校閲入りの第{other.marked_sheet}面を対応させました。")
            out.append(SheetMatch(m, None, "similar", 0.0, text, alt, k, other.marked_sheet))
            continue
        i = seq.index(m)
        in_order = (i == 0 or clean_seq[i - 1] < c.clean_sheet) and (i == len(seq) - 1 or c.clean_sheet < clean_seq[i + 1])
        conf = min(1.0, max(0.0, (c.agreement - 0.6) / 0.35))
        notes = [f"印刷の{c.agreement:.0%}が一致しました。"]
        status = "matched"
        if c.agreement < SAME:
            status, conf = "doubtful", min(conf, 0.5)
            notes.append("一致しない箇所が多く、別の版の可能性があります。確認してください。")
        if m in by_order:
            status, conf = "doubtful", min(conf, 0.5)
            notes.append("ほぼ同じ印刷の面がほかにもあり、面の順序から選びました。確認してください。")
        if not in_order:
            conf = min(conf, 0.7)
            notes.append("面の順序が清刷りと異なります。")
        out.append(SheetMatch(m, c.clean_sheet, status, round(conf, 3), "".join(notes), alt))
    return out


def unmatched_clean(matches: Iterable[SheetMatch], clean_count: int) -> list[int]:
    """Clean sheets that no marked sheet was paired with."""
    used = {m.clean_sheet for m in matches}
    return [k for k in range(1, clean_count + 1) if k not in used]


def sheet_count(source) -> int:
    doc = open_pdf(source)
    try:
        return doc.page_count
    finally:
        doc.close()


def _single_thread() -> None:
    cv2.setNumThreads(1)


def match_sheets(marked_path, clean_path, workers: int = 1, progress: Callable[[int, int], None] | None = None) -> list[SheetMatch]:
    """Pair the sheets of the two proofs by their content. One entry per marked sheet; see also `unmatched_clean`.

    workers > 1 starts a process pool; inside a worker process call the four steps above, or leave workers at 1.
    """
    nm, nc = sheet_count(marked_path), sheet_count(clean_path)
    total = 2 * nm + nc
    done = 0

    def tick():
        nonlocal done
        done += 1
        if progress:
            progress(done, total)

    pool = cf.ProcessPoolExecutor(workers, initializer=_single_thread) if workers > 1 else None
    try:
        def run(fn, jobs):
            if pool is None:
                return [fn(*j) for j in jobs]
            return [pool.submit(fn, *j) for j in jobs]

        def get(x):
            return x if pool is None else x.result()

        feats = []
        for f in run(sheet_features, [(marked_path, i + 1) for i in range(nm)] + [(clean_path, i + 1) for i in range(nc)]):
            feats.append(get(f))
            tick()
        fm, fc = feats[:nm], feats[nm:]
        light = [f.light() for f in fc]
        ranked = []
        for r in run(rank_candidates, [(f.light(), light) for f in fm]):
            ranked += get(r)
            tick()
        checked = [get(r) for r in run(verify_candidate, [(fm[c.marked_sheet - 1], fc[c.clean_sheet - 1], c) for c in ranked])]
    finally:
        if pool is not None:
            pool.shutdown()
    return decide_matches(range(1, nm + 1), checked)


# ---------------------------------------------------------------------------------------------- comparing print and scan


@dataclass
class SheetPair:
    """Both sheets of a pair as rasters, so that several checks on one sheet do not read the files again."""

    marked: Raster
    clean: Raster
    char_height: float
    chars: list[tuple[str, Rect]] = field(default_factory=list)  # printed characters of the clean sheet

    _flat: Any = None

    def flat(self, reg: Registration) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """(clean print, scan brought into the clean raster, ink mask), all in the pixels of the clean raster."""
        key = (repr(reg.homography), repr(reg.grid and (reg.grid["dx"], reg.grid["dy"])))
        if self._flat is None or self._flat[0] != key:
            h, w = self.clean.rgb.shape[:2]
            cell = 16
            gw, gh = w // cell + 2, h // cell + 2
            nodes = np.stack(np.meshgrid(np.arange(gw) * cell, np.arange(gh) * cell), -1).reshape(-1, 2).astype(np.float64)
            src = _affine(self.marked.from_canon, reg.map_points(_affine(self.clean.to_canon, nodes))).astype(np.float32).reshape(gh, gw, 2)
            up = np.float32([[1 / cell, 0, 0], [0, 1 / cell, 0]])
            mx, my = (cv2.warpAffine(src[..., k], up, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE) for k in (0, 1))
            scan = cv2.remap(print_gray(self.marked), mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=255)
            red = np.zeros((h, w), np.uint8)
            if self.marked.kind == "scan" and not self.marked.bilevel:
                red = cv2.remap(cv2.dilate(red_mask(self.marked.rgb, 30), np.ones((3, 3), np.uint8)), mx, my, cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
            blur = lambda g: cv2.GaussianBlur(g, (0, 0), 0.9)  # noqa: E731  same softness for both prints
            self._flat = (key, blur(print_gray(self.clean)), blur(scan), red)
        return self._flat[1:]

    def __getstate__(self):
        d = dict(self.__dict__)
        d["_flat"] = None
        return d


def load_pair(marked_path, marked_sheet: int, clean_path, clean_sheet: int) -> SheetPair:
    chars = page_chars(clean_path, clean_sheet)
    height = char_height(clean_path, clean_sheet) or DEFAULT_CHAR_HEIGHT
    return SheetPair(load_raster(marked_path, marked_sheet), load_raster(clean_path, clean_sheet), height, chars)


_recent: list[tuple[tuple, SheetPair]] = []


def _recent_pair(*key) -> SheetPair:
    """The last two pairs stay in memory: items of one sheet are usually checked one after the other."""
    if any(isinstance(k, (bytes, bytearray)) for k in key):
        return load_pair(*key)
    key = tuple(str(k) for k in key) + tuple(os.stat(k).st_mtime_ns for k in (key[0], key[2]))
    for k, pair in _recent:
        if k == key:
            return pair
    pair = load_pair(key[0], int(key[1]), key[2], int(key[3]))
    _recent.insert(0, (key, pair))
    del _recent[2:]
    return pair


def page_chars(source, sheet: int) -> list[tuple[str, Rect]]:
    """Visible characters with their boxes, in the order of the file. Boxes are canonical."""
    doc = open_pdf(source)
    try:
        page = doc[sheet - 1]
        geom = pdfgeo.sheet_geom(page)
        out = []
        for block in page.get_text("rawdict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]:
            for line in block.get("lines", ()):
                for span in line["spans"]:
                    for ch in span["chars"]:
                        if ch["c"].strip():
                            x0, y0, x1, y1 = ch["bbox"]
                            a, b = pdfgeo.mupdf_to_canon(geom, x0, y0), pdfgeo.mupdf_to_canon(geom, x1, y1)
                            out.append((ch["c"], [min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])]))
        return out
    finally:
        doc.close()


def cell_scores(print_: np.ndarray, scan: np.ndarray, ink: np.ndarray, cells: np.ndarray, reach: int = 1, base: tuple[int, int] = (0, 0)) -> dict[str, np.ndarray]:
    """`_cell_scores`, but only windows that do not agree at once are moved around."""
    cells = np.asarray(cells, int).reshape(-1, 4)
    out = _cell_scores(print_, scan, ink, cells, 0, base)
    low = np.nonzero(out["score"] < 0.92)[0]
    if reach and len(low):
        for k, v in _cell_scores(print_, scan, ink, cells[low], reach, base).items():
            out[k][low] = v
    return out


def _cell_scores(print_: np.ndarray, scan: np.ndarray, ink: np.ndarray, cells: np.ndarray, reach: int, base: tuple[int, int]) -> dict[str, np.ndarray]:
    """Agreement of print and scan inside many small windows at once.

    cells: n x 4 pixel boxes (x0, y0, x1, y1). Red pixels are left out of the comparison. Each window may move by
    `reach` pixels around `base`; the best correlation counts. Returns score, recall (share of the printed strokes that
    are dark on the scan), covered (share of the window under red ink) and strokes (printed dark pixels).
    """
    h, w = print_.shape
    cells = np.asarray(cells, int).reshape(-1, 4)
    n = len(cells)
    out = {k: np.zeros(n) for k in ("score", "recall", "covered", "strokes")}
    if not n:
        return out
    cw, ch = np.maximum(cells[:, 2] - cells[:, 0], 1), np.maximum(cells[:, 3] - cells[:, 1], 1)
    order = np.argsort(np.maximum(cw, ch), kind="stable")
    for part in np.array_split(order, max(1, n // 400)):  # similar sizes together, so that little is computed in vain
        gw, gh = int(cw[part].max()), int(ch[part].max())
        gx, gy = np.arange(gw), np.arange(gh)
        inside = (gx[None, None, :] < cw[part][:, None, None]) & (gy[None, :, None] < ch[part][:, None, None])
        px, py = cells[part, 0][:, None, None] + gx[None, None, :], cells[part, 1][:, None, None] + gy[None, :, None]

        def take(img, dx=0, dy=0, outside=255):
            x, y = px + dx, py + dy
            v = img[np.clip(y, 0, h - 1), np.clip(x, 0, w - 1)]
            return np.where((x >= 0) & (y >= 0) & (x < w) & (y < h), v, outside)

        raw = take(print_)
        p = 255.0 - raw.astype(np.float32)
        dark = ((raw < 170) & inside).astype(np.float32)
        area = inside.sum((1, 2))
        best = np.full(len(part), -1.0)
        for dy in range(base[1] - reach, base[1] + reach + 1):
            for dx in range(base[0] - reach, base[0] + reach + 1):
                keep = (inside & (take(ink, dx, dy, 0) == 0)).astype(np.float32)
                s = (255.0 - take(scan, dx, dy).astype(np.float32)) * keep
                q = p * keep
                m = np.maximum(keep.sum((1, 2)), 1)
                sp, ss = q.sum((1, 2)), s.sum((1, 2))
                vp, vs = (q * q).sum((1, 2)) - sp * sp / m, (s * s).sum((1, 2)) - ss * ss / m
                r = ((q * s).sum((1, 2)) - sp * ss / m) / np.sqrt(np.maximum(vp, 1) * np.maximum(vs, 1))
                r = np.where((vp > 100 * m) & (vs > 25 * m), r, 0.0)
                up = r > best
                if not up.any():
                    continue
                best = np.where(up, r, best)
                hit = (dark * (s > 90)).sum((1, 2)) / np.maximum((dark * keep).sum((1, 2)), 1)
                out["recall"][part[up]] = hit[up]
                out["covered"][part[up]] = (1 - keep.sum((1, 2)) / area)[up]
        out["score"][part] = best
        out["strokes"][part] = dark.sum((1, 2))
    return out


# Thresholds for one character cell. Measured on true positions, positions shifted by one character or one line, and
# characters replaced by others, on colour and on 1-bit scans: true positions stay above CELL_SAME except for a few in
# ten thousand (those lie under handwriting), wrong ones stay below CELL_OTHER except for a few in a thousand (the same
# character next to itself, or a near twin). What lies between is "unclear" and goes to the user.
CELL_SAME = 0.85
CELL_OTHER = 0.72
MIN_STROKES = 15  # printed dark pixels; dots, commas and thin rules say nothing about a position
HANDWRITING_RECALL = 0.90  # all printed strokes are there, only something was added on top


@dataclass
class LocalCheck:
    verdict: str  # match | different | unclear
    score: float  # weakest character cell, 0..1
    mean: float
    dx: float  # pt on the marked sheet: where the print was found relative to the mapped position
    dy: float
    cells: int  # character cells that could be judged
    covered: int  # cells under handwriting
    code: str = ""
    reason: str = ""
    suspects: list[Rect] = field(default_factory=list)  # clean rectangles of the cells that differ

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


CHECK_REASON = {
    "same": "校閲入りの同じ位置に同じ印刷があります。",
    "neighbours": "文字が小さいか書き込みと重なっているため、前後の印刷の一致で位置を確かめました。",
    "not_registered": "この面は位置合わせができていません。",
    "displaced": "同じ印刷が、求めた位置からずれた所にあります。",
    "changed": "この位置の印刷が清刷りと一致しません。",
    "covered": "書き込みと重なっているため、印刷の一致を確かめられません。",
    "too_little": "照合できる印刷が少なすぎます。",
    "doubtful": "印刷の一致がはっきりしません。",
}


def _cells_for(pair: SheetPair, quads: Sequence[Sequence[float]]) -> tuple[np.ndarray, np.ndarray]:
    """Character boxes covered by the quads (n x 4, pt) and the boxes of the quads themselves.

    A narrow quad is an insertion point: the characters on both sides stand for it. Without a text layer the quads are
    cut into pieces of one character height.
    """
    em = pair.char_height
    boxes = []
    for q in quads:
        x0, y0, x1, y1 = pdfgeo.quad_bbox(q)
        if x1 - x0 < 0.5 * em:
            c = (x0 + x1) / 2
            x0, x1 = c - 1.1 * em, c + 1.1 * em
        boxes.append([x0, y0, x1, y1])
    out: list[list[float]] = []
    for x0, y0, x1, y1 in boxes:
        hit = [r for _, r in pair.chars if x0 - 0.1 <= (r[0] + r[2]) / 2 <= x1 + 0.1 and y0 <= (r[1] + r[3]) / 2 <= y1]
        if hit:
            out += [_char_cell(r, em) for r in hit]
        else:
            n = max(1, round((x1 - x0) / em))
            w = (x1 - x0) / n
            out += [[x0 + i * w, y0, x0 + (i + 1) * w, y1] for i in range(n)]
    return np.array(out, np.float64).reshape(-1, 4), np.array(boxes, np.float64).reshape(-1, 4)


def _char_cell(r: Rect, em: float) -> list[float]:
    """Window around a glyph: at most one body character wide and high, half a point of paper around it."""
    cx, cy = (r[0] + r[2]) / 2, (r[1] + r[3]) / 2
    w = min(r[2] - r[0], 1.6 * em) / 2 + 0.5
    h = min(r[3] - r[1], 1.6 * em) / 2 if r[3] - r[1] > 1.3 * em else em / 2
    return [cx - w, cy - h - 0.5, cx + w, cy + h + 0.5]


def _to_px(pair: SheetPair, boxes: np.ndarray) -> np.ndarray:
    a, b = _affine(pair.clean.from_canon, boxes[:, :2]), _affine(pair.clean.from_canon, boxes[:, 2:])
    return np.round(np.hstack([a, b])).astype(int)


def check_location(marked_path, marked_sheet: int, clean_path, clean_sheet: int, registration: Registration,
                   quads: Sequence[Sequence[float]], pair: SheetPair | None = None) -> LocalCheck:
    """Is the print under these quads (clean sheet) really found at their mapped position on the marked sheet?

    Pass the same `pair` (see `load_pair`) when several places of one sheet are checked.
    """
    if not registration.ok:
        return LocalCheck("unclear", 0.0, 0.0, 0.0, 0.0, 0, 0, "not_registered", CHECK_REASON["not_registered"])
    pair = pair or _recent_pair(marked_path, marked_sheet, clean_path, clean_sheet)
    print_, scan, ink = pair.flat(registration)
    cells, boxes = _cells_for(pair, quads)
    if not len(cells):
        return LocalCheck("unclear", 0.0, 0.0, 0.0, 0.0, 0, 0, "too_little", CHECK_REASON["too_little"])
    em, tol = pair.char_height, registration.tolerance

    # 1. where does the surrounding print lie? Search a good character height in every direction.
    reach = int(round(1.4 * em * PX))
    near = int(round(tol * PX))
    found = []
    for x0, y0, x1, y1 in _to_px(pair, boxes + np.array([-em, -0.2 * em, em, 0.2 * em])):
        if x1 - x0 > 14 * em * PX:  # a long line: its beginning and its end are enough
            mid = int(7 * em * PX)
            parts = [(x0, x0 + mid), (x1 - mid, x1)]
        else:
            parts = [(x0, x1)]
        for a, b in parts:
            t = print_[max(0, y0): y1, max(0, a): b]
            if t.size == 0 or int(t.max()) - int(t.min()) < 60:
                continue
            win = cv2.copyMakeBorder(scan, reach, reach, reach, reach, cv2.BORDER_CONSTANT, value=255) if min(a, y0) < reach or b + reach >= scan.shape[1] or y1 + reach >= scan.shape[0] else None
            ox, oy = max(0, a), max(0, y0)
            w = scan[oy - reach: oy + t.shape[0] + reach, ox - reach: ox + t.shape[1] + reach] if win is None else win[oy: oy + t.shape[0] + 2 * reach, ox: ox + t.shape[1] + 2 * reach]
            if w.shape[0] < t.shape[0] + 2 * reach or w.shape[1] < t.shape[1] + 2 * reach:
                continue
            r = cv2.matchTemplate(w, t, cv2.TM_CCOEFF_NORMED)
            _, top, _, (tx, ty) = cv2.minMaxLoc(r)
            px, py, here, _, _ = _peak(r[reach - near: reach + near + 1, reach - near: reach + near + 1])
            found.append((top, tx - reach, ty - reach, here, px - near, py - near))
    dx = dy = 0.0
    if found:
        f = np.array(found)
        far = (f[:, 0] - f[:, 3] > 0.12) & (f[:, 0] > 0.7)
        if far.mean() >= 0.5:  # the same print is close by, but not here
            k = int(np.argmax(np.where(far, f[:, 0], -1)))
            dx, dy = f[k, 1] / PX, f[k, 2] / PX
            q = cell_scores(print_, scan, ink, _to_px(pair, cells))
            return LocalCheck("different", round(float(q["score"].min()), 3), round(float(q["score"].mean()), 3), round(dx, 2), round(dy, 2),
                              len(cells), 0, "displaced", CHECK_REASON["displaced"], cells.round(2).tolist())
        dx, dy = float(np.median(f[:, 4])) / PX, float(np.median(f[:, 5])) / PX

    # 2. is every single character the same? One or two characters, or a comma, prove little: their neighbours testify too
    own = len(cells)
    if own < 3 or (cell_scores(print_, scan, ink, _to_px(pair, cells), 0)["strokes"] >= MIN_STROKES).sum() < 3:
        more, _ = _cells_for(pair, [pdfgeo.rect_to_quad([b[0] - 2.2 * em, b[1], b[2] + 2.2 * em, b[3]]) for b in boxes])
        if pair.chars:
            cells = np.array(cells.tolist() + [c for c in more.tolist() if c not in cells.tolist()])
    q = cell_scores(print_, scan, ink, _to_px(pair, cells), 1, (int(round(dx * PX)), int(round(dy * PX))))
    usable = q["strokes"] >= MIN_STROKES
    if not usable.any():
        return LocalCheck("unclear", 0.0, 0.0, round(dx, 2), round(dy, 2), 0, 0, "too_little", CHECK_REASON["too_little"])
    mine = np.arange(len(cells)) < own
    low = usable & (q["score"] < CELL_SAME)
    covered = usable & ((q["covered"] > 0.35) | (low & (q["recall"] >= HANDWRITING_RECALL)))
    judged = usable & ~covered
    other = judged & (q["score"] < CELL_OTHER)
    base = q["score"][judged] if judged.any() else q["score"][usable]
    if (other & mine).any() or (other.sum() >= 2 and other.sum() > judged.sum() / 2):
        verdict, code = "different", "changed"
    elif (low & judged).any():
        verdict, code = "unclear", "doubtful"
    elif not judged.any() or covered.sum() > judged.sum():
        verdict, code = "unclear", "covered"
    elif not (judged & mine).any():
        verdict, code = "match", "neighbours"
    else:
        verdict, code = "match", "same"
    return LocalCheck(verdict, round(float(base.min()), 3), round(float(base.mean()), 3), round(dx, 2), round(dy, 2),
                      int(judged.sum()), int(covered.sum()), code, CHECK_REASON[code], cells[other | (low & judged)].round(2).tolist())


@dataclass
class DiffArea:
    rect: Rect  # clean sheet
    marked_rect: Rect
    kind: str  # changed: printed on the clean sheet but not like this on the scan | extra: printed on the scan only
    cells: int  # differing characters (estimated for "extra")
    score: float


@dataclass
class VersionReport:
    verdict: str  # same | minor | different | unclear
    message: str
    judged: int  # characters compared
    changed: int
    areas: list[DiffArea] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def compare_versions(marked_path, marked_sheet: int, clean_path, clean_sheet: int, registration: Registration,
                     pair: SheetPair | None = None) -> VersionReport:
    """Places where the printed text itself differs between the two proofs. Handwriting is left out.

    The strip outside the trimmed page (file name, date and time of the print-out) is not compared.
    """
    if not registration.ok:
        return VersionReport("unclear", CHECK_REASON["not_registered"], 0, 0)
    pair = pair or load_pair(marked_path, marked_sheet, clean_path, clean_sheet)
    print_, scan, ink = pair.flat(registration)
    em, height = pair.char_height, pair.clean.height
    rects = [r for _, r in pair.chars if r[1] > 0.06 * height and r[3] < 0.94 * height]
    if len(rects) < 10:
        return VersionReport("unclear", "清刷りのこの面には、比べられる文字がほとんどありません。", 0, 0)
    cells = np.array([_char_cell(r, em) for r in rects])
    q = cell_scores(print_, scan, ink, _to_px(pair, cells))
    judged = (q["strokes"] >= MIN_STROKES) & (q["covered"] < 0.35)
    bad = judged & (q["score"] < CELL_OTHER) & (q["recall"] < HANDWRITING_RECALL)
    changed = int(bad.sum())
    areas = []
    for group in _join(cells[bad], em):
        k = cells[bad][group]
        r = [float(k[:, 0].min()), float(k[:, 1].min()), float(k[:, 2].max()), float(k[:, 3].max())]
        if len(group) <= 3 and _touched(ink, _to_px(pair, np.array([r]))[0], int(0.5 * em * PX)):  # overwritten, not reprinted
            changed -= len(group)
            continue
        areas.append(DiffArea(pdfgeo.rounded(r, 2), pdfgeo.rounded(registration.map_rect(r), 2), "changed", len(group), round(float(q["score"][bad][group].mean()), 3)))
    for r in _extra_print(print_, scan, ink, cells, pair):
        areas.append(DiffArea(pdfgeo.rounded(r, 2), pdfgeo.rounded(registration.map_rect(r), 2), "extra", max(1, round((r[2] - r[0]) / em)), 0.0))
    if not areas:
        verdict, text = "same", "印刷の違いは見つかりませんでした。"
    elif changed >= 0.03 * judged.sum():
        verdict, text = "different", f"印刷が違う箇所が多くあります（{len(areas)}か所）。別の版の可能性があります。"
    else:
        verdict, text = "minor", f"印刷が違って見える箇所が{len(areas)}か所あります。確認してください。"
    return VersionReport(verdict, text, int(judged.sum()), changed, areas)


def _touched(ink: np.ndarray, box: np.ndarray, pad: int) -> bool:
    x0, y0, x1, y1 = box
    return bool(ink[max(0, y0 - pad): y1 + pad, max(0, x0 - pad): x1 + pad].any())


def _join(cells: np.ndarray, em: float) -> list[np.ndarray]:
    """Groups of cells on the same or neighbouring lines that nearly touch."""
    n = len(cells)
    parent = list(range(n))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        gap_x = np.maximum(cells[:, 0], cells[i, 0]) - np.minimum(cells[:, 2], cells[i, 2])
        gap_y = np.maximum(cells[:, 1], cells[i, 1]) - np.minimum(cells[:, 3], cells[i, 3])
        for j in np.nonzero((gap_x < 2.0 * em) & (gap_y < 0.9 * em))[0]:
            parent[root(int(j))] = root(i)
    roots = np.array([root(i) for i in range(n)])
    return [np.nonzero(roots == r)[0] for r in np.unique(roots)]


def _extra_print(print_: np.ndarray, scan: np.ndarray, ink: np.ndarray, cells: np.ndarray, pair: SheetPair) -> list[Rect]:
    """Runs of printed characters on the scan, inside the text columns, where the clean sheet has none."""
    em = pair.char_height * PX
    known = cv2.dilate((print_ < 200).astype(np.uint8), np.ones((9, 9), np.uint8))
    extra = ((scan < 110) & (known == 0) & (ink == 0)).astype(np.uint8)
    columns = np.zeros_like(extra)
    px = _to_px(pair, cells)
    mid = pair.clean.width * pair.clean.px_per_pt / 2
    centre = (px[:, 0] + px[:, 2]) / 2
    for side in (centre < mid, centre >= mid):
        if side.sum() > 20:
            x0, y0, x1, y1 = np.percentile(px[side], 1, axis=0)[:2].tolist() + np.percentile(px[side], 99, axis=0)[2:].tolist()
            columns[int(max(0, y0)): int(y1), int(max(0, x0)): int(x1)] = 1
    extra &= columns
    glue = cv2.morphologyEx(extra, cv2.MORPH_CLOSE, np.ones((3, int(0.9 * em) | 1), np.uint8))
    n, lab, st, _ = cv2.connectedComponentsWithStats(glue)
    out = []
    for i in range(1, n):
        x, y, w, h, _ = st[i]
        if w < 2.5 * em or not 0.55 * em <= h <= 1.7 * em:
            continue
        part = extra[y: y + h, x: x + w] * (lab[y: y + h, x: x + w] == i)
        share = float(part.mean())
        pieces = cv2.connectedComponents(part)[0] - 1
        if 0.1 < share < 0.6 and (part.any(0)).mean() > 0.55 and pieces >= w / em:
            a, b = _affine(pair.clean.to_canon, np.array([[x, y], [x + w, y + h]]))
            out.append([float(a[0]), float(a[1]), float(b[0]), float(b[1])])
    if not out:
        return out
    boxes = np.array(out)
    return [[*boxes[g][:, :2].min(0).tolist(), *boxes[g][:, 2:].max(0).tolist()] for g in _join(boxes, pair.char_height)]
