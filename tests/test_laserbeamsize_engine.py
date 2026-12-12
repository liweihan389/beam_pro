import numpy as np
import pytest

from beamic_pro.laserbeamsize_engine import beam_size_with_background
from beamic_pro.validation import showcase_cases


@pytest.mark.parametrize('case',showcase_cases(),ids=lambda c:c.name)
def test_cached_iso_background_is_identical_to_upstream_iteration(case):
    from laserbeamsize.analysis import beam_size
    from laserbeamsize.background import iso_background
    image=case.frame.pixels
    original=image.copy()
    background,noise=iso_background(image)
    expected=beam_size(image)
    actual=beam_size_with_background(image,background,noise)
    for a,b in zip(actual,expected):
        if b is None:
            assert a is None
        else:
            assert a==b
    np.testing.assert_array_equal(image,original)
