from dataclasses import replace

import numpy as np

from conftest import image_frame
from beamic_pro.exposure import ExposureController, ExposurePolicy
from beamic_pro.preview import PreviewFrame


def test_dark_search_steps_are_50ms_and_stop_at_400ms():
    controller = ExposureController()
    exposure, requests = 14., []
    for identity in range(1, 15):
        value = controller.inspect(image_frame(amplitude=0, frame_id=identity, epoch=identity, exposure=exposure))
        assert not controller.state.stable
        if value is None:
            break
        requests.append(value)
        exposure = value
        controller.acknowledge(value, identity+1)
    assert requests == list(np.arange(50_000, 400_001, 50_000))
    assert controller.state.phase == 'no_signal'


def test_device_ceiling_takes_precedence_and_steps_are_quantized():
    controller = ExposureController()
    controller.minimum_us, controller.maximum_us, controller.step_us = 14., 399997.9858, 391.
    assert controller.quantize(50_000) == 50062
    assert controller.quantize(400_000) == controller.maximum_us
    controller.maximum_us = 70000
    assert controller.quantize(200_000) == 70000


def test_preview_uses_inward_corrected_ceiling_and_dark_search_stops_there():
    controller = ExposureController()
    controller.minimum_us,controller.maximum_us = 14.,399997.98583984375
    controller.state.preview_only = True
    controller.set_preview_ceiling(399991.9738769531)
    assert controller.ceiling_us == 399991.9738769531
    assert controller.quantize(400000) == controller.ceiling_us
    assert controller.inspect_preview(preview(1,exposure=controller.ceiling_us,amplitude=0)) is None
    assert controller.state.phase == 'no_signal'
    assert not controller.state.stable
    controller.reset_scene()
    assert controller.ceiling_us == 399991.9738769531
    controller.state.preview_only = False
    assert controller.ceiling_us == controller.maximum_us  # No inferred formal ceiling.


def test_preview_increment_is_not_assumed_to_be_a_hardware_lattice():
    controller = ExposureController()
    controller.minimum_us, controller.maximum_us, controller.step_us = 14., 399997.9858, 391.
    request = controller.inspect_preview(preview(1, exposure=14., amplitude=600))
    assert 14 < request < 100
    assert request != controller.minimum_us


def test_preview_holds_unsaturated_quantized_level_and_resets_for_new_beam():
    controller=ExposureController()
    controller.minimum_us,controller.step_us=14.,391.
    assert controller.inspect_preview(preview(1,exposure=78.,amplitude=4050)) < 78
    controller.acknowledge_preview(67.,2,2,now=0)
    for identity in range(2,7):
        controller.inspect_preview(preview(identity,exposure=67.,epoch=2,generation=2,amplitude=3300),now=1)
    assert controller.state.stable and controller.state.phase=='quantized'
    assert not controller.state.target_reached
    assert controller.preview_unsafe_us==78
    controller.set_mode('finding')
    assert controller.preview_unsafe_us is None
    assert controller.inspect_preview(preview(8,exposure=67.,epoch=2,generation=2,amplitude=1200),now=2)>67


def test_preview_does_not_repeat_upward_requests_that_round_to_same_readback():
    controller=ExposureController(ExposurePolicy(lower=.97))
    controller.minimum_us,controller.step_us=14.,391.
    request=controller.inspect_preview(preview(1,exposure=56.,amplitude=3800))
    assert 56 < request < 70
    controller.acknowledge_preview(56.,2,2,now=0)
    for identity in range(2,5):
        next_request=controller.inspect_preview(preview(identity,exposure=56.,epoch=2,generation=2,amplitude=3800),now=1)
    assert next_request >= 66


def test_preview_does_not_repeat_downward_requests_that_round_to_same_readback():
    controller=ExposureController()
    controller.minimum_us,controller.step_us=14.,391.
    request=controller.inspect_preview(preview(1,exposure=46.,amplitude=4050))
    assert 36 < request < 46
    controller.acknowledge_preview(46.,2,2,now=0)
    for identity in range(2,5):
        next_request=controller.inspect_preview(preview(identity,exposure=46.,epoch=2,generation=2,amplitude=4050),now=1)
    assert 14 < next_request <= 36
    controller.acknowledge_preview(35.,3,3,now=2)
    for identity in range(5,10):
        assert controller.inspect_preview(preview(identity,exposure=35.,epoch=3,generation=3,amplitude=3080),now=3) is None
    assert controller.state.stable and not controller.state.target_reached
    assert controller.pending_us is None


def test_adequate_unsaturated_peak_does_not_chase_the_98_percent_reference():
    for fraction in (.72,.80,.90,.96):
        for preview_only in (False,True):
            controller=ExposureController()
            for identity in range(1,4):
                amplitude=4095*fraction-12
                frame=preview(identity,amplitude=amplitude) if preview_only else image_frame(frame_id=identity,amplitude=amplitude)
                assert (controller.inspect_preview(frame) if preview_only else controller.inspect(frame)) is None
                assert controller.state.stable == (identity==3)
            assert not controller.state.target_reached
            assert controller.pending_us is None


def test_preview_support_cache_keeps_per_frame_dark_and_clipping_protection(monkeypatch):
    for changed_amplitude in (0,6000):
        controller=ExposureController()
        clock=[10.]
        monkeypatch.setattr('beamic_pro.exposure.time.perf_counter',lambda:clock[0])
        calls=[]
        original=controller._spot_present
        def detect(frame,scale):
            calls.append(frame.frame_id)
            return original(frame,scale)
        controller._spot_present=detect
        for identity in range(1,5):
            controller.inspect_preview(preview(identity,amplitude=3300))
        assert controller.state.stable and calls==[1,2,3]
        clock[0]+=.3
        controller.inspect_preview(preview(5,amplitude=3300))
        assert calls==[1,2,3,5]
        request=controller.inspect_preview(preview(6,amplitude=changed_amplitude))
        assert not controller.state.stable
        if changed_amplitude:
            assert request is not None and request < 1000
        else:
            assert request is None  # A single dark frame pauses measurement, not a 50 ms jump.
            for identity in (7, 8):
                request = controller.inspect_preview(preview(identity, amplitude=0))
            assert 1000 < request <= 2000


def test_peak_and_saturation_are_global_even_with_manual_selection():
    controller = ExposureController()
    frame = image_frame(amplitude=1200)
    pixels = frame.pixels.copy()
    pixels[3, 4] = 4095  # A single brightest point outside the selected beam.
    frame = replace(frame, pixels=pixels)
    request = controller.inspect(frame, (70, 50, 230, 190))
    assert request < frame.exposure_us
    assert not controller.state.stable


def test_one_hot_pixel_is_not_a_detected_spot():
    controller = ExposureController()
    frame = image_frame(amplitude=0)
    pixels = frame.pixels.copy()
    pixels[10, 10] = 4010
    request = controller.inspect(replace(frame, pixels=pixels))
    assert request is None
    assert not controller.state.stable
    assert '未检出光斑' in controller.state.reason


def test_detected_spot_leaves_search_ladder_and_tunes_peak():
    controller = ExposureController()
    request = controller.inspect(image_frame(amplitude=1200, exposure=50000))
    assert 50000 < request < 200000
    assert request not in (100000, 150000)
    assert controller.state.phase == 'adjust'


def test_three_new_unsaturated_target_frames_are_required():
    controller = ExposureController()
    for identity in range(1, 4):
        assert controller.inspect(image_frame(amplitude=4000, frame_id=identity)) is None
        assert controller.state.stable == (identity == 3)
    assert controller.state.target_reached
    assert controller.state.peak_fraction < .999
    controller.inspect(image_frame(amplitude=6000, frame_id=4))
    assert not controller.state.stable


def preview(identity, exposure=1000, epoch=1, generation=1, amplitude=4000, nominal=True):
    frame = image_frame(frame_id=identity, amplitude=amplitude)
    return PreviewFrame(identity, frame.pixels, frame.received_ns, 'preview', exposure_epoch=epoch,
                        metadata={'exposure_setting_us': exposure, 'control_generation': generation,
                                  'preview_nominal_ceiling': 4095 if nominal else None})


def test_preview_waits_for_ack_generation_discard_and_exposure_time():
    controller = ExposureController()
    controller.last_exposure = 50000
    controller.acknowledge_preview(100000, 2, 3, now=10.)
    assert controller.inspect_preview(preview(1, exposure=100000, epoch=1, generation=3), now=11.) is None
    assert controller.inspect_preview(preview(2, exposure=100000, epoch=2, generation=2), now=11.) is None
    for identity in (3, 4):
        assert controller.inspect_preview(preview(identity, exposure=100000, epoch=2, generation=3), now=10.1) is None
        assert controller.state.stable_frames == 0
    assert controller.inspect_preview(preview(5, exposure=100000, epoch=2, generation=3), now=10.15) is None
    assert controller.state.stable_frames == 0
    for identity in (6, 7, 8):
        assert controller.inspect_preview(preview(identity, exposure=100000, epoch=2, generation=3), now=11.) is None
    assert controller.state.stable and controller.state.preview_only
    frame = preview(9)
    assert frame.full_scale is None and frame.exposure_us is None
    assert not frame.exposure_verified and not frame.saturation_verified


def test_preview_without_reference_stops_and_write_errors_require_opt_in_retry():
    controller = ExposureController()
    assert controller.inspect_preview(preview(1, nominal=False)) is None
    assert not controller.state.stable
    controller.reject_request('写入失败')
    assert controller.inspect_preview(preview(2, amplitude=500)) is None
    assert '重新开启' in controller.state.reason
    controller.set_enabled(False)
    controller.set_enabled(True)
    assert controller.inspect_preview(preview(3, amplitude=500)) > 1000


def test_manual_preview_acks_new_epoch_without_enabling_auto_or_certifying_frames():
    controller = ExposureController()
    controller.set_enabled(False)
    controller.last_exposure = 56
    controller.acknowledge_preview(67,2,3,now=0)
    assert controller.inspect_preview(preview(1,exposure=56,epoch=1,generation=2),now=1) is None
    for identity in range(2,7):
        frame = preview(identity,exposure=67,epoch=2,generation=3,amplitude=3000)
        assert controller.inspect_preview(frame,now=1) is None
    assert controller.pending_us is None and controller.state.stable
    assert controller.state.phase == 'manual' and controller.state.preview_only
    assert not frame.exposure_verified and frame.full_scale is None
    assert not controller.enabled
    assert controller.inspect_preview(preview(7,exposure=67,epoch=2,generation=3,amplitude=6000),now=1) is None
    assert not controller.state.stable and '手动降低' in controller.state.reason


def test_manual_preview_can_finish_exposure_transition_without_nominal_ceiling():
    controller = ExposureController()
    controller.set_enabled(False)
    controller.acknowledge_preview(67,2,3,now=0)
    for identity in range(1,5):
        assert controller.inspect_preview(preview(identity,exposure=67,epoch=2,generation=3,nominal=False),now=1) is None
    assert controller.pending_us is None and not controller.state.stable
    assert '可手动' in controller.state.reason


def test_both_modes_keep_peak_unsaturated_and_minimum_saturation_stops():
    for mode in ('measurement', 'finding'):
        controller = ExposureController()
        controller.set_mode(mode)
        assert controller.inspect(image_frame(amplitude=6000)) < 1000
    controller = ExposureController()
    controller.minimum_us = 1000
    assert controller.inspect(image_frame(amplitude=6000)) is None
    assert '最小曝光仍饱和' in controller.state.reason
