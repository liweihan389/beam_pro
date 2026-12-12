"""laserbeamsize 2.5.0 iteration with a caller-supplied ISO background.

Adapted from Scott Prahl's MIT-licensed laserbeamsize.analysis.beam_size;
Copyright 2017-2025 Scott Prahl. See third-party/laserbeamsize-LICENSE.txt.
The upstream moment and mask functions are used unchanged. The only shortcut
is reusing the identical ISO background instead of calculating it three times.
"""
from __future__ import annotations

import numpy as np


def beam_size_with_background(image, background, noise):
    from laserbeamsize.analysis import basic_beam_size
    from laserbeamsize.background import rotated_rect_mask

    original = image.astype(float)
    original -= background
    initial = original.copy()
    np.place(initial, initial < 3*noise, 0)
    xc, yc, major, minor, phi = basic_beam_size(initial)
    for _ in range(1,25):
        if minor is None:
            return xc,yc,major,minor,phi
        previous = xc,yc,major,minor
        mask = rotated_rect_mask(image,xc,yc,3*major,3*minor,-phi)
        masked = original.copy()
        masked[~mask] = 0
        xc,yc,major,minor,phi = basic_beam_size(masked)
        if minor is None:
            return xc,yc,major,minor,phi
        if all(abs(a-b)<1 for a,b in zip((xc,yc,major,minor),previous)):
            break
    return xc,yc,major,minor,phi
