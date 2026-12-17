import threading
import time
from dataclasses import replace

import numpy as np

from beamic_pro.exposure import ExposureController
from beamic_pro.preview_presence import PreviewPresenceWorker, spot_present
from test_exposure_policy import preview


def wait_for(condition):
    deadline = time.monotonic() + 3
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(.002)


def test_pending_detection_holds_exposure_but_saturation_still_descends_immediately():
    entered, release = threading.Event(), threading.Event()
    caller = threading.get_ident()
    def detector(frame, scale):
        assert threading.get_ident() != caller
        entered.set()
        assert release.wait(3)
        return spot_present(frame, scale)
    worker = PreviewPresenceWorker(detector)
    controller = ExposureController()
    controller.preview_presence_provider = worker.get
    try:
        assert controller.inspect_preview(preview(1, exposure=100, amplitude=3300)) is None
        assert entered.wait(2)
        assert controller.pending_us is None and controller.missing_frames == 0
        # A spatial check is deliberately blocked; the GUI can still cut exposure.
        assert controller.inspect_preview(preview(2, exposure=100, amplitude=9000)) == 50
        assert not controller.state.stable
    finally:
        release.set()
        worker.close()


def test_worker_keeps_only_latest_pending_frame_and_reset_rejects_running_result():
    entered, release = threading.Event(), threading.Event()
    identities = []
    def detector(frame, scale):
        identities.append(frame.frame_id)
        if len(identities) == 1:
            entered.set()
            assert release.wait(3)
        return True, 12.
    worker = PreviewPresenceWorker(detector)
    try:
        frames = [preview(i) for i in range(1, 8)]
        worker.get(frames[0], 4095, 3200, .25)
        assert entered.wait(2)
        for frame in frames[1:]:
            worker.get(frame, 4095, 3200, .25)
        assert worker.diagnostics()['pending_jobs'] == 1
        worker.reset()
        worker.get(frames[-1], 4095, 3200, .25)
        release.set()
        wait_for(lambda: worker.diagnostics()['completed'] == 1)
        assert identities == [1, 7]
        assert worker.get(frames[-1], 4095, 3200, .25) == (True, 12.)
        changed = replace(frames[-1], exposure_epoch=9)
        assert worker.get(changed, 4095, 3200, .25) is None
    finally:
        release.set()
        worker.close()
    assert not worker.thread.is_alive()


def test_one_negative_result_cannot_confirm_three_missing_frames():
    worker = PreviewPresenceWorker(lambda frame, scale: (False, 0.))
    try:
        frame = preview(1, amplitude=0)
        worker.get(frame, 4095, 0., .25)
        wait_for(lambda: worker.diagnostics()['completed'] >= 1)
        assert worker.get(frame, 4095, 0., .25) == (False, 0.)
        for _ in range(5):
            assert worker.get(frame, 4095, 0., .25) is None
    finally:
        worker.close()


def test_positive_reuse_requires_stability_and_keeps_peak_and_control_guards():
    worker = PreviewPresenceWorker(lambda frame, scale: (True, 12.))
    frame = preview(1)
    try:
        assert worker.get(frame, 4095, 3200, .25, False) is None
        wait_for(lambda: worker.diagnostics()['completed'] >= 1)
        assert worker.get(frame, 4095, 3200, .25, False) == (True, 12.)
        assert worker.get(frame, 4095, 3200, .25, False) is None
        assert worker.get(frame, 4095, 3200, .25, True) == (True, 12.)
        assert worker.get(frame, 4095, 100, .25, True) is None
        assert worker.get(replace(frame, coordinate_key='changed'), 4095, 3200, .25) is None
        assert worker.get(frame, 4095, 3200, -1) is None
    finally:
        worker.close()


def test_detector_failure_holds_preview_and_never_starts_dark_search():
    def fail(frame, scale):
        raise ValueError('test failure')
    worker = PreviewPresenceWorker(fail)
    controller = ExposureController()
    controller.preview_presence_provider = worker.get
    try:
        controller.inspect_preview(preview(1))
        wait_for(lambda: worker.diagnostics()['completed'] >= 1)
        assert controller.inspect_preview(preview(2)) is None
        assert controller.pending_us is None and controller.dark_attempts == 0
        assert worker.diagnostics()['last_error'] == 'test failure'
    finally:
        worker.close()


def test_spatial_detector_rejects_hot_pixels_and_accepts_supported_gaussians():
    assert not spot_present(preview(1, amplitude=0), 4095)[0]
    for amplitude in (300, 3300):
        assert spot_present(preview(1, amplitude=amplitude), 4095)[0]
    dark = preview(2, amplitude=0)
    pixels = np.zeros_like(dark.pixels)
    pixels[100, 100] = 4095
    assert not spot_present(replace(dark, pixels=pixels), 4095)[0]


def test_queued_frame_wakeup_consumes_latest_without_polling(application, tmp_path):
    from beamic_pro.app import Window
    window = Window(tmp_path)
    try:
        generation = window.begin_source()
        window.tick_timer.stop()
        frames = [preview(i) for i in range(1, 9)]
        def publish():
            for frame in frames:
                window.enqueue_frame(generation, frame)
        thread = threading.Thread(target=publish)
        thread.start()
        thread.join()
        assert window.last_frame is None  # Worker never touches Qt.
        application.processEvents()
        assert window.last_frame is frames[-1]
        assert len(window.received_rate.times) == 1
        window.enqueue_frame(generation-1, preview(100))
        application.processEvents()
        assert window.last_frame is frames[-1]  # Stale source still rejected.
    finally:
        window.close()
        application.processEvents()
