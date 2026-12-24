"""Registration on synthetic sheets whose true mapping is known. The text is random characters."""

from __future__ import annotations

import json
import math

import cv2
import numpy as np
import pymupdf
import pytest

from efb_proofreader import pdfgeo
from efb_proofreader import registration as R

W, H = 460.0, 340.0  # clean sheet, pt
EM, LEAD = 9.0, 16.0
KANJI = "山川木花草虫魚鳥雨雪風空海町村道橋門家窓机紙筆墨糸布米豆茶塩火水土金石竹松梅桜秋冬春夏朝昼夕夜星雲光音色形左右上下前後内外東西南北"
KANA = "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをん"
FONT = pymupdf.Font("cjk")


# ---- synthetic sheets (also used by test_ink) ------------------------------------------------


def text_lines(seed: int, lines: int = 16, chars: int = 20) -> list[list[str]]:
    """Two leaves of random lines."""
    rng = np.random.default_rng(seed)
    pool = KANJI + KANA + KANA
    return [["".join(rng.choice(list(pool), chars)) for _ in range(lines)] for _ in range(2)]


def clean_pdf(path, sheets, box=(0.0, 0.0), rotate: int = 0) -> str:
    """One page per entry: {"text": two leaves} | {"picture": seed} | {} (blank). `box` is the origin of the CropBox."""
    doc = pymupdf.open()
    for spec in sheets:
        page = doc.new_page(width=W + 2 * box[0], height=H + 2 * box[1])
        tw = pymupdf.TextWriter(page.rect)
        for side, leaf in enumerate(spec.get("text", ())):
            for i, line in enumerate(leaf):
                if line.strip():
                    tw.append((box[0] + 25 + side * 225, box[1] + 50 + i * LEAD), line, font=FONT, fontsize=EM)
        tw.write_text(page)
        if "picture" in spec:
            rng = np.random.default_rng(spec["picture"])
            a = cv2.resize(rng.integers(0, 255, (24, 32), np.uint8), (640, 480), interpolation=cv2.INTER_CUBIC)
            page.insert_image(pymupdf.Rect(box[0] + 60, box[1] + 40, box[0] + 400, box[1] + 295), stream=cv2.imencode(".png", a)[1].tobytes())
        if box != (0.0, 0.0):
            page.set_cropbox(pymupdf.Rect(box[0], box[1], box[0] + W, box[1] + H))
        if rotate:
            page.set_rotation(rotate)
    doc.subset_fonts()
    doc.save(str(path), deflate=True)
    doc.close()
    return str(path)


def render(path, sheet: int) -> np.ndarray:
    with pymupdf.open(path) as doc:
        px = doc[sheet - 1].get_pixmap(matrix=pymupdf.Matrix(R.PX, R.PX), alpha=False)
        return np.frombuffer(px.samples, np.uint8).reshape(px.height, px.width, 3).copy()


class Truth:
    """Clean pt -> page pt of the scan: similarity plus a smooth wave, as a paper feed produces it."""

    def __init__(self, angle=0.7, scale=1.0, shift=(30.0, 20.0), wave=0.6, page=(520.0, 380.0)):
        self.page, self.wave = page, wave
        a = math.radians(angle)
        self.a = scale * np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]])
        c = np.array([W / 2, H / 2])
        self.t = np.array(page) / 2 + (np.array(shift) - [30.0, 20.0]) - self.a @ c

    def __call__(self, pts):
        p = np.asarray(pts, float).reshape(-1, 2)
        bend = np.column_stack((self.wave * np.sin(p[:, 1] / 70), self.wave * np.sin(p[:, 0] / 110 + 1)))
        return (p + bend) @ self.a.T + self.t

    def back(self, pts):
        q = (np.asarray(pts, float).reshape(-1, 2) - self.t) @ np.linalg.inv(self.a).T
        p = q.copy()
        for _ in range(20):
            p = q - np.column_stack((self.wave * np.sin(p[:, 1] / 70), self.wave * np.sin(p[:, 0] / 110 + 1)))
        return p


def scan_image(rgb: np.ndarray, truth, seed: int = 0, colour: bool = True) -> np.ndarray:
    """What a copier makes of the clean print: resampled, softened, slightly noisy."""
    w, h = (round(v * R.PX) for v in truth.page)
    c = 8  # px between the nodes at which the mapping is computed exactly
    ys, xs = np.mgrid[0: h // c + 2, 0: w // c + 2] * c
    src = (truth.back(np.column_stack((xs.ravel() + 0.5, ys.ravel() + 0.5)) / R.PX) * R.PX - 0.5).astype(np.float32).reshape(*xs.shape, 2)
    m = cv2.warpAffine(src, np.float32([[1 / c, 0, 0], [0, 1 / c, 0]]), (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
    out = cv2.remap(rgb, m[..., 0], m[..., 1], cv2.INTER_LINEAR, borderValue=(255, 255, 255))
    out = cv2.GaussianBlur(out, (0, 0), 0.7).astype(np.float32)
    out += np.random.default_rng(seed).normal(0, 4, out.shape[:2])[..., None]
    out = np.clip(out, 0, 255).astype(np.uint8)
    return out if colour else np.where(out < 150, 0, 255).astype(np.uint8)


def pen(img: np.ndarray, points, colour=(225, 40, 50), width: float = 1.2) -> None:
    """Handwritten stroke through page points (pt)."""
    p = np.round(np.asarray(points, float) * R.PX * 16).astype(np.int32)
    cv2.polylines(img, [p.reshape(-1, 1, 2)], False, colour, max(1, round(width * R.PX)), cv2.LINE_AA, 4)


def image_pdf(path, images, page=(520.0, 380.0), bilevel: bool = False, place=None) -> str:
    doc = pymupdf.open()
    for img in images:
        pg = doc.new_page(width=page[0], height=page[1])
        if bilevel:
            data = cv2.imencode(".png", cv2.cvtColor(img, cv2.COLOR_RGB2GRAY), [cv2.IMWRITE_PNG_BILEVEL, 1])[1]
        else:
            data = cv2.imencode(".jpg", cv2.cvtColor(img, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 85])[1]
        pg.insert_image(pymupdf.Rect(place or pg.rect), stream=data.tobytes(), keep_proportion=False)
    doc.save(str(path))
    doc.close()
    return str(path)


# ---- fixtures --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def lines():
    return {k: text_lines(k) for k in range(1, 6)}


@pytest.fixture(scope="module")
def clean(tmp_path_factory, lines):
    return clean_pdf(tmp_path_factory.mktemp("reg") / "clean.pdf", [{"text": lines[k]} for k in range(1, 5)] + [{}, {"picture": 3}])


@pytest.fixture(scope="module")
def body(clean):
    """Centres of the characters on sheet 1."""
    return np.array([[(r[0] + r[2]) / 2, (r[1] + r[3]) / 2] for _, r in R.page_chars(clean, 1)])


@pytest.fixture(scope="module")
def good(tmp_path_factory, clean):
    """Colour scan of sheet 1 with red pen and pencil across the text."""
    t = Truth()
    img = scan_image(render(clean, 1), t)
    pen(img, t([[60, 60], [200, 160], [120, 260]]), width=1.5)
    pen(img, t([[255, 70], [430, 250]]), (150, 150, 155))
    path = image_pdf(tmp_path_factory.mktemp("reg") / "scan.pdf", [img])
    return path, t, R.register_sheet(path, 1, clean, 1)


def error(reg, truth, pts) -> np.ndarray:
    return np.hypot(*(reg.map_points(pts) - truth(pts)).T)


# ---- accuracy --------------------------------------------------------------------------------


def test_scan_with_handwriting_is_accurate(good, body):
    _, truth, reg = good
    assert reg.ok, reg.reason
    e = error(reg, truth, body)
    assert np.percentile(e, 95) < 0.35 and e.max() < 0.6
    m = reg.metrics
    assert m["held_out"] > 20 and m["p95"] < m["tolerance"]
    assert m["tolerance"] == pytest.approx(m["char_height"] / 6, abs=0.01)
    assert abs(m["rotation"] - 0.7) < 0.3


def test_quoted_residual_is_honest(good, body):
    """The residual measured on held-out patches must not be smaller than what really happens by more than its noise."""
    _, truth, reg = good
    assert np.median(error(reg, truth, body)) < reg.metrics["median"] + 0.15


def test_inverse_and_json(good, body):
    _, _, reg = good
    assert np.abs(reg.inverse_points(reg.map_points(body)) - body).max() < 1e-3
    again = R.Registration.from_json(json.loads(json.dumps(reg.to_json())))
    assert np.array_equal(again.map_points(body), reg.map_points(body))
    assert again.weak_regions == reg.weak_regions and again.metrics == reg.metrics
    q = [100, 100, 130, 100, 100, 110, 130, 110]
    assert np.allclose(reg.inverse_quad(reg.map_quad(q)), q, atol=1e-3)


def test_one_bit_scan(tmp_path, clean, body):
    t = Truth(angle=-0.5)
    path = image_pdf(tmp_path / "s.pdf", [scan_image(render(clean, 1), t, colour=False)], bilevel=True)
    assert R.load_raster(path, 1).bilevel
    reg = R.register_sheet(path, 1, clean, 1)
    assert reg.ok and np.percentile(error(reg, t, body), 95) < 0.4


@pytest.mark.parametrize("angle, scale, page", [(180.6, 1.0, (520, 380)), (90.4, 1.0, (380, 520)), (-89.5, 1.0, (380, 520)), (0.4, 0.72, (520, 380)), (0.3, 1.4, (700, 520)), (11, 1.0, (560, 460))])
def test_unusual_placement_is_handled(tmp_path, clean, body, angle, scale, page):
    """Upside down, sideways, reduced, enlarged, heavily skewed: right or refused, never confidently wrong."""
    t = Truth(angle=angle, scale=scale, page=page)
    path = image_pdf(tmp_path / "s.pdf", [scan_image(render(clean, 1), t)], page=page)
    reg = R.register_sheet(path, 1, clean, 1)
    assert reg.ok, reg.reason
    assert np.percentile(error(reg, t, body), 95) < 0.6
    assert bool(reg.warnings) == (abs(angle) > 45)


def test_image_placed_off_centre_on_a_cropped_rotated_page(tmp_path, clean, body):
    """The position on the paper comes from the image placement and the page boxes, not from an assumed resolution."""
    t = Truth()
    img = scan_image(render(clean, 1), t)
    doc = pymupdf.open()
    pg = doc.new_page(width=600, height=460)
    pg.insert_image(pymupdf.Rect(50, 40, 50 + 520 * 0.9, 40 + 380 * 0.9), stream=cv2.imencode(".png", cv2.cvtColor(img, cv2.COLOR_RGB2BGR))[1].tobytes())
    pg.set_cropbox(pymupdf.Rect(45, 30, 560, 420))
    pg.set_rotation(90)
    doc.save(tmp_path / "s.pdf")
    reg = R.register_sheet(str(tmp_path / "s.pdf"), 1, clean, 1)
    assert reg.ok, reg.reason
    want = t(body) * 0.9 + [5, 10]
    assert np.percentile(np.hypot(*(reg.map_points(body) - want).T), 95) < 0.45
    assert reg.marked_size == pytest.approx((515, 390))


def test_two_vector_proofs(tmp_path, clean, body, lines):
    same = R.register_sheet(clean, 1, clean, 1)
    assert same.ok and np.abs(same.map_points(body) - body).max() < 0.02
    other = clean_pdf(tmp_path / "v.pdf", [{"text": lines[1]}], box=(35.0, 22.0), rotate=90)  # other boxes, same print
    reg = R.register_sheet(other, 1, clean, 1)
    assert reg.ok and np.abs(reg.map_points(body) - body).max() < 0.1


# ---- refusal ---------------------------------------------------------------------------------


@pytest.mark.parametrize("sheet, codes", [(2, {"no_match", "disagree", "implausible"}), (5, {"blank_clean"}), (6, {"blank_clean", "no_match", "disagree", "few_patches", "implausible"})])
def test_wrong_pair_blank_and_picture_are_refused(good, clean, sheet, codes):
    path, _, _ = good
    reg = R.register_sheet(path, 1, clean, sheet)
    assert not reg.ok and reg.code in codes and reg.reason
    with pytest.raises(R.NotRegistered):
        reg.map_point(100, 100)
    with pytest.raises(R.NotRegistered):
        R.Registration.from_json(reg.to_json()).map_point(100, 100)


def test_blank_scan_and_mirror_image_are_refused(tmp_path, clean):
    t = Truth()
    white = np.full((round(380 * R.PX), round(520 * R.PX), 3), 253, np.uint8)
    path = image_pdf(tmp_path / "s.pdf", [white, scan_image(render(clean, 1), t)[:, ::-1]])
    assert R.register_sheet(path, 1, clean, 1).code == "blank_marked"
    assert not R.register_sheet(path, 2, clean, 1).ok


def test_picture_only_sheet_is_right_or_refused(tmp_path, clean):
    t = Truth()
    path = image_pdf(tmp_path / "s.pdf", [scan_image(render(clean, 6), t)])
    reg = R.register_sheet(path, 1, clean, 6)
    if reg.ok:
        assert error(reg, t, [[100, 80], [230, 170], [380, 280]]).max() < reg.tolerance


def test_margins_and_empty_half_are_weak(tmp_path, clean, lines):
    half = clean_pdf(tmp_path / "c.pdf", [{"text": [lines[5][0], ["" for _ in range(16)]]}])
    t = Truth()
    reg = R.register_sheet(image_pdf(tmp_path / "s.pdf", [scan_image(render(half, 1), t)]), 1, half, 1)
    assert reg.ok
    assert reg.weak_at([330, 150, 360, 170]) and not reg.weak_at([80, 150, 120, 170])
    assert {w.code for w in reg.weak_regions} <= {"no_text", "extrapolation", "large_residual"}


# ---- pairing ---------------------------------------------------------------------------------


def older(lines, share: float, seed: int = 9):
    """The same leaf with some lines reworded."""
    rng = np.random.default_rng(seed)
    other = text_lines(77)
    return [[other[s][i] if rng.random() < share else line for i, line in enumerate(leaf)] for s, leaf in enumerate(lines)]


def test_pairing_by_content(tmp_path, clean, lines):
    draft = clean_pdf(tmp_path / "old.pdf", [{"text": older(lines[1], 0.25)}, {"text": text_lines(50)}])
    pages = [(draft, 2), (draft, 1), (clean, 1), (clean, 3), (clean, 2)]  # foreign, older version, right, swapped order; clean 4 missing
    scan = image_pdf(tmp_path / "s.pdf", [scan_image(render(p, k), Truth(angle=0.3 * i)) for i, (p, k) in enumerate(pages)])
    got = R.match_sheets(scan, clean)
    assert [m.clean_sheet for m in got] == [None, None, 1, 3, 2]
    assert [m.status for m in got] == ["none", "similar", "matched", "matched", "matched"]
    assert got[1].similar_to == 1 and got[1].preferred_sheet == 3 and "別の版" in got[1].reason
    assert got[2].confidence > 0.9 and got[4].confidence <= 0.7 and "順序" in got[4].reason
    assert R.unmatched_clean(got, 6) == [4, 5, 6]
    assert all(R.SheetMatch.from_json(json.loads(json.dumps(m.to_json()))) == m for m in got)


def test_older_version_alone_is_not_paired_silently():
    a = [R.Candidate(1, 1, 300, None, 0.80), R.Candidate(2, 2, 300, None, 0.99)]
    got = R.decide_matches([1, 2], a)
    assert got[0].status == "doubtful" and got[0].confidence <= 0.5 and "別の版" in got[0].reason
    assert got[1].status == "matched"


def test_equal_prints_are_told_apart_by_order_and_reported():
    a = [R.Candidate(m, c, 300, None, 0.99) for m, c in ((1, 1), (2, 2), (3, 2), (4, 3))]  # sheet 2 scanned twice
    got = R.decide_matches([1, 2, 3, 4], a)
    assert sorted(m.clean_sheet or 0 for m in got) == [0, 1, 2, 3]
    pair = got[1:3]
    assert {m.status for m in pair} == {"doubtful", "similar"} and all("確認" in m.reason or "重複" in m.reason for m in pair)


# ---- print against scan ----------------------------------------------------------------------


def line_quad(clean, line: int, a: int, b: int) -> list[float]:
    """Characters a..b-1 of a line of the left leaf of sheet 1."""
    r = [x for _, x in R.page_chars(clean, 1)][line * 20: line * 20 + 20][a:b]
    return pdfgeo.rect_to_quad([r[0][0], r[0][1], r[-1][2], r[-1][3]])


def test_location_check(tmp_path, clean, lines, good):
    path, _, reg = good
    pair = R.load_pair(path, 1, clean, 1)
    for q in (line_quad(clean, 13, 4, 5), line_quad(clean, 12, 2, 9), line_quad(clean, 14, 0, 20)):
        chk = R.check_location(path, 1, clean, 1, reg, [q], pair)
        assert chk.verdict == "match" and chk.score > 0.85 and math.hypot(chk.dx, chk.dy) < 0.6
    # a mapping that is off by one character or one line must be noticed
    for dx, dy in ((EM, 0), (-EM, 0), (0, LEAD)):
        off = R.Registration.from_json(reg.to_json())
        off.homography = (np.array([[1, 0, dx], [0, 1, dy], [0, 0, 1]]) @ np.array(reg.homography)).tolist()
        assert R.check_location(path, 1, clean, 1, off, [line_quad(clean, 12, 2, 9)], pair).verdict == "different"
    chk = R.check_location(path, 1, clean, 1, off, [line_quad(clean, 12, 2, 9)])  # without a prepared pair
    assert chk.verdict == "different"
    assert R.check_location(path, 1, clean, 1, R.Registration(1, 1), [line_quad(clean, 12, 2, 9)]).verdict == "unclear"


def test_changed_wording_is_found(tmp_path, clean, lines):
    left = list(lines[1][0])
    left[5] = left[5][:7] + ("霧" if left[5][7] != "霧" else "灯") + left[5][8:]
    left[9] = text_lines(60)[0][9]
    edited = clean_pdf(tmp_path / "e.pdf", [{"text": [left, lines[1][1]]}])
    t = Truth()
    path = image_pdf(tmp_path / "s.pdf", [scan_image(render(edited, 1), t)])
    reg = R.register_sheet(path, 1, clean, 1)
    assert reg.ok
    pair = R.load_pair(path, 1, clean, 1)
    assert R.check_location(path, 1, clean, 1, reg, [line_quad(clean, 5, 7, 8)], pair).verdict == "different"
    assert R.check_location(path, 1, clean, 1, reg, [line_quad(clean, 5, 1, 5)], pair).verdict == "match"
    rep = R.compare_versions(path, 1, clean, 1, reg, pair)
    assert rep.verdict in ("minor", "different") and len(rep.areas) == 2
    assert all(a.kind == "changed" for a in rep.areas)
    ys = sorted((a.rect[1] + a.rect[3]) / 2 for a in rep.areas)
    assert ys == pytest.approx([50 + 5 * LEAD - 3, 50 + 9 * LEAD - 3], abs=3)


def test_handwriting_is_not_a_changed_print(good, clean):
    path, _, reg = good
    rep = R.compare_versions(path, 1, clean, 1, reg)
    assert rep.verdict == "same" and rep.judged > 500


def test_print_that_only_the_scan_has(tmp_path, clean, lines):
    short = [lines[2][0][:8] + [""] * 3 + lines[2][0][11:], lines[2][1]]
    c = clean_pdf(tmp_path / "c.pdf", [{"text": short}])
    path = image_pdf(tmp_path / "s.pdf", [scan_image(render(clean, 2), Truth())])
    reg = R.register_sheet(path, 1, c, 1)
    rep = R.compare_versions(path, 1, c, 1, reg)
    assert [a.kind for a in rep.areas] == ["extra"] * 3


def test_local_distortion_is_never_hidden(tmp_path, clean, body):
    """A crease moves a few lines by half a character: such places are weak or fail the check at the target."""
    t = Truth(wave=0.0)
    img = scan_image(render(clean, 1), t)
    a, b = (round(v * R.PX) for v in (150, 200))
    img[a:b] = np.roll(img[a:b], round(5 * R.PX), axis=1)
    path = image_pdf(tmp_path / "s.pdf", [img])
    reg = R.register_sheet(path, 1, clean, 1)
    if not reg.ok:
        return
    pair = R.load_pair(path, 1, clean, 1)
    truth = t(body)
    truth[(truth[:, 1] > 150) & (truth[:, 1] < 200), 0] += 5
    off = np.hypot(*(reg.map_points(body) - truth).T)
    chars = [r for _, r in R.page_chars(clean, 1)]
    for i in np.nonzero(off > reg.tolerance)[0]:
        r = chars[i]
        assert reg.weak_at(r) or R.check_location(path, 1, clean, 1, reg, [pdfgeo.rect_to_quad(r)], pair).verdict != "match"
