"""Coordinate conversions, checked against what MuPDF really returns and really paints."""
import itertools

import numpy as np
import pymupdf
import pytest

from efb_proofreader import pdfgeo as G

CASES = list(itertools.product((0, 90, 180, 270), ((0, 0, 600, 800, None), (-419.5, 0, 493, 669, None), (-100, 50, 500, 900, (-50, 100, 450, 850)))))


def make(rotation, box):
    x0, y0, x1, y1, crop = box
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    doc.xref_set_key(page.xref, "MediaBox", f"[{x0} {y0} {x1} {y1}]")
    if crop:
        doc.xref_set_key(page.xref, "CropBox", "[%g %g %g %g]" % crop)
    vis = crop or (x0, y0, x1, y1)
    ux, uy = vis[0] + 120, vis[1] + 200  # a small black box and a letter at a known user-space place
    font = doc.get_new_xref()
    doc.update_object(font, "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>")
    doc.xref_set_key(page.xref, "Resources", f"<</Font<</F1 {font} 0 R>>>>")
    c = doc.get_new_xref()
    doc.update_object(c, "<<>>")
    doc.update_stream(c, f"{ux} {uy} 10 6 re f BT /F1 12 Tf {ux + 40} {uy} Td (A) Tj ET".encode())
    doc.xref_set_key(page.xref, "Contents", f"{c} 0 R")
    doc.xref_set_key(page.xref, "Rotate", str(rotation))
    box10 = f"/Rect[{ux} {uy} {ux + 10} {uy + 6}]"
    annot, link = doc.get_new_xref(), doc.get_new_xref()
    doc.update_object(annot, f"<</Type/Annot/Subtype/Square{box10}/C[0 0 0]/F 2>>")
    doc.update_object(link, f"<</Type/Annot/Subtype/Link{box10}/A<</S/URI/URI(about:blank)>>>>")
    doc.xref_set_key(page.xref, "Annots", f"[{annot} 0 R {link} 0 R]")
    doc = pymupdf.open(stream=doc.tobytes(), filetype="pdf")
    return doc, doc[0], (ux, uy)


@pytest.mark.parametrize("rotation,box", CASES)
def test_known_point_everywhere(rotation, box):
    doc, page, (ux, uy) = make(rotation, box)
    g = G.sheet_geom(page)
    vis = box[4] or box[:4]
    assert (g.width, g.height) == pytest.approx((vis[2] - vis[0], vis[3] - vis[1]))
    assert g.display_size == pytest.approx((page.rect.width, page.rect.height))
    # text origin returned by MuPDF
    span = page.get_text("rawdict")["blocks"][0]["lines"][0]["spans"][0]["chars"][0]
    assert G.mupdf_to_canon(g, *span["origin"]) == pytest.approx(G.user_to_canon(g, ux + 40, uy), abs=0.02)
    # vector drawing, annotation and link at the same known place
    want = pytest.approx([*G.user_to_canon(g, ux, uy + 6), *G.user_to_canon(g, ux + 10, uy)], abs=0.02)
    d = page.get_drawings()[0]["rect"]
    assert [*G.mupdf_to_canon(g, d.x0, d.y0), *G.mupdf_to_canon(g, d.x1, d.y1)] == want
    a = next(page.annots()).rect
    assert [*G.mupdf_to_canon(g, a.x0, a.y0), *G.mupdf_to_canon(g, a.x1, a.y1)] == want
    link = page.get_links()[0]["from"]
    p, q = G.link_to_canon(g, link.x0, link.y0), G.link_to_canon(g, link.x1, link.y1)
    assert [min(p[0], q[0]), min(p[1], q[1]), max(p[0], q[0]), max(p[1], q[1])] == want
    # painted box, measured in the rendered image
    z = 4
    px = page.get_pixmap(matrix=pymupdf.Matrix(z, z), colorspace=pymupdf.csGRAY)
    a = np.frombuffer(px.samples, np.uint8).reshape(px.height, px.width)
    cx, cy = G.user_to_canon(g, ux + 5, uy + 3)
    dx, dy = G.canon_to_display(g, cx, cy)
    assert a[int(dy * z), int(dx * z)] < 40
    ys, xs = np.nonzero(a < 40)
    keep = (abs(xs / z - dx) < 9) & (abs(ys / z - dy) < 9)
    assert xs[keep].mean() / z == pytest.approx(dx, abs=0.3)
    assert ys[keep].mean() / z == pytest.approx(dy, abs=0.3)


@pytest.mark.parametrize("rotation", (0, 90, 180, 270))
def test_round_trips(rotation):
    g = G.SheetGeom(900.0, 640.0, (-410.5, 12.0, 489.5, 652.0), rotation)
    for x, y in ((0, 0), (900.0, 640), (101.25, 33.5)):
        assert G.display_to_canon(g, *G.canon_to_display(g, x, y)) == pytest.approx((x, y))
        assert G.user_to_canon(g, *G.canon_to_user(g, x, y)) == pytest.approx((x, y))


def test_quad_helpers():
    q = G.rect_to_quad([1, 2, 5, 4])
    assert q == [1, 2, 5, 2, 1, 4, 5, 4]
    assert G.quad_bbox(q) == [1, 2, 5, 4]
    assert G.quads_bbox([q, G.rect_to_quad([0, 9, 2, 12])]) == [0, 2, 5, 12]
    assert G.quads_bbox([]) is None
    g = G.SheetGeom(100, 50, (10, 20, 110, 70), 0)
    assert G.user_quadpoints(g, [q]) == [11, 68, 15, 68, 11, 66, 15, 66]
