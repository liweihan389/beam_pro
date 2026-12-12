import time

from beamic_pro.app import Window


def test_localization_cadence_keeps_preview_running_and_uses_latest_frame(application, tmp_path):
    window = Window(tmp_path, demo=True, localization_interval=.4)
    window.show()
    try:
        deadline = time.monotonic() + 2.1
        while time.monotonic() < deadline:
            application.processEvents()
            time.sleep(.004)
        starts = list(window.analysis_starts)
        assert 3 <= len(starts) <= 6
        assert all(b - a >= .395 for a, b in zip(starts, starts[1:]))
        assert window.last_frame.frame_id >= 25
        assert window.last_fit.valid
        # A fresh mailbox packet is used at each interval, rather than a queued old frame.
        assert window.last_frame.frame_id - window.last_fit.frame_id < 15
        window.localization_input.setValue(.8)
        assert window.localization_interval_s == .8
    finally:
        window.close()
        application.processEvents()
