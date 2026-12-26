"""Shapes that the writer and the checker of the annotations must agree on."""
from __future__ import annotations

import math
from typing import Sequence

SLASH = 1.6  # pt by which the stroke through a single character stands out at both ends


def slash(quads: Sequence[Sequence[float]]) -> list[tuple[float, float]] | None:
    """Lower left and upper right end of the stroke that crosses out a single character; None for anything longer.

    A level line through one letter reads as a part of it (an L becomes an H), a slanting one does not.
    """
    if len(quads) != 1:
        return None
    (ulx, uly), (urx, ury), (llx, lly) = (tuple(map(float, quads[0][i: i + 2])) for i in (0, 2, 4))
    if math.hypot(urx - ulx, ury - uly) > 1.15 * math.hypot(llx - ulx, lly - uly):
        return None
    dx, dy = urx - llx, ury - lly
    k = SLASH / math.hypot(dx, dy)
    return [(llx - k * dx, lly - k * dy), (urx + k * dx, ury + k * dy)]
