from dataclasses import replace

import pytest

from beamic_pro.exposure import ExposureController
from test_exposure_policy import preview
from conftest import image_frame


@pytest.mark.parametrize('preview_only', [False, True])
def test_transient_loss_pauses_measurement_without_exposure_jump(preview_only):
    c = ExposureController()
    def inspect(i, amplitude):
        f = preview(i, exposure=67, amplitude=amplitude) if preview_only else image_frame(frame_id=i, exposure=67, amplitude=amplitude)
        return c.inspect_preview(f) if preview_only else c.inspect(f)
    for i in range(1, 4):
        assert inspect(i, 3300) is None
    assert c.state.stable
    assert inspect(4, 0) is None
    assert not c.state.stable
    for i in range(5, 8):
        assert inspect(i, 3300) is None
    assert c.state.stable and c.pending_us is None
    assert inspect(8, 0) is None
    assert inspect(9, 0) is None
    assert 67 < inspect(10, 0) <= 134


def test_fast_descent_scales_with_clipped_area_and_never_ignores_hot_pixel():
    small, broad = ExposureController(), ExposureController()
    f = image_frame(amplitude=0)
    pixels = f.pixels.copy()
    pixels[0, 0] = 4095
    assert small.inspect(replace(f, pixels=pixels)) == 500
    pixels = pixels.copy()
    pixels[:100, :100] = 4095
    assert broad.inspect(replace(f, pixels=pixels)) == 250
    assert not small.state.stable and not broad.state.stable


@pytest.mark.parametrize('preview_only', [False, True])
def test_large_overexposure_recovers_in_few_writes_and_compensates_weak_signal(preview_only):
    c = ExposureController()
    c.minimum_us = 14
    current, epoch, generation = 64000., 1, 1
    requests = []
    weak_after_descent = False
    for i in range(1, 60):
        amplitude = (4095*.85-12)*current/3000
        f = preview(i, exposure=current, amplitude=amplitude, epoch=epoch, generation=generation) if preview_only else image_frame(frame_id=i, exposure=current, epoch=epoch, amplitude=amplitude)
        value = c.inspect_preview(f, now=i) if preview_only else c.inspect(f)
        if value is not None:
            if value > current:
                weak_after_descent = True
                assert value <= 2*current
                assert value < c.recovery_upper_us
            requests.append(value)
            current, epoch, generation = value, epoch+1, generation+1
            if preview_only:
                c.acknowledge_preview(current, epoch, generation, now=i)
            else:
                c.acknowledge(current, epoch)
        if c.state.stable:
            break
    assert c.state.stable and .70 <= c.state.peak_fraction <= .99
    assert len(requests) <= 7
    assert weak_after_descent
    if preview_only:
        assert not f.exposure_verified and not f.saturation_verified


def test_exposure_jump_returns_below_recent_safe_setting():
    c = ExposureController()
    for i in range(1, 4):
        c.inspect(image_frame(frame_id=i, exposure=1000, amplitude=3400))
    assert c.state.stable
    requested = c.inspect(image_frame(frame_id=4, exposure=64000, amplitude=500000))
    assert requested == 800
    assert c.history[-1]['requested_us'] == 800
    assert not c.state.stable
    c.set_mode('finding')
    assert c.tracked_exposure_us is None and c.recovery_upper_us is None


def test_large_deliberate_exposure_change_is_not_inferred_as_hardware_quantum():
    c = ExposureController()
    c.last_exposure = 64000
    c.pending_us = 16000
    c.acknowledge_preview(16000, 2, 2, now=0)
    assert c.preview_observed_step_us is None


def test_real_light_reduction_releases_stale_saturation_bound():
    c = ExposureController()
    c.inspect(image_frame(frame_id=1, exposure=1000, amplitude=6000))
    c.acknowledge(500, 2)
    requested = c.inspect(image_frame(frame_id=2, exposure=500, epoch=2, amplitude=500))
    assert c.recovery_upper_us is None
    assert requested > 1000
