"""Spatial preview checks on a bounded worker, without camera or Qt access."""
from __future__ import annotations

import threading
import time
from collections import deque

import numpy as np
from scipy import ndimage

from .fitting import _background
from .localization import block_mean


def spot_present(frame, scale):
    # Same spatial support and thresholds as the synchronous exposure path.
    factor = max(1, 8 // int(frame.metadata.get('binning', 1) or 1))
    if min(frame.shape) < factor * 3:
        factor = 1
    coarse = block_mean(frame.pixels, factor)
    background, noise = _background(coarse)
    signal = ndimage.median_filter(coarse - background, 3)
    labels, count = ndimage.label(signal > max(8 * noise, .005 * scale), np.ones((3, 3)))
    areas = np.bincount(labels.ravel(), minlength=count + 1)[1:]
    return bool(np.any(areas >= 4)), float(np.median(background))


def presence_key(frame, scale):
    return (frame.coordinate_key, tuple(frame.shape), frame.exposure_epoch, scale,
            frame.metadata.get('exposure_setting_us'), frame.metadata.get('control_generation'))


class PreviewPresenceWorker:
    """One running check plus one replaceable job; unknown never means dark.

    Positive spatial checks have the existing 250 ms validity and peak-ratio
    guard. A negative check may advance lost-signal confirmation only once.
    Every pixel's peak/saturation is still checked synchronously by exposure.
    """
    def __init__(self, detector=spot_present):
        self.detector = detector
        self.condition = threading.Condition()
        self.pending = self.running = self.result = None
        self.serial = 0
        self.consumed_negative = None
        self.consumed_positive = None
        self.stopped = False
        self.timings_ms = deque(maxlen=200)
        self.completed = 0
        self.last_error = None
        self.thread = threading.Thread(target=self._run, daemon=True, name='preview-presence')
        self.thread.start()

    def reset(self):
        with self.condition:
            self.serial += 1
            self.pending = self.result = None
            self.consumed_negative = None
            self.consumed_positive = None
            self.last_error = None

    def get(self, frame, scale, maximum, interval_s, stable=True):
        now = time.perf_counter()
        key = presence_key(frame, scale)
        answer = None
        with self.condition:
            if self.stopped:
                return None
            result = self.result
            usable = (result is not None and result['serial'] == self.serial
                      and result['key'] == key and result['frame_id'] <= frame.frame_id
                      and now - result['captured'] < interval_s
                      and (.5 * result['maximum'] < maximum < 1.5 * result['maximum']
                           or maximum == result['maximum'] == 0))
            if usable:
                if result['present']:
                    identity = result['serial'], result['frame_id']
                    if stable or self.consumed_positive != identity:
                        self.consumed_positive = identity
                        answer = True, result['background']
                elif self.consumed_negative != (result['serial'], result['frame_id']):
                    self.consumed_negative = result['serial'], result['frame_id']
                    answer = False, result['background']
            # Refresh positive results before expiry. While a check is running,
            # overwrite only its pending successor with the newest valid frame.
            needs_check = (not stable or not usable or not result['present']
                           or now - result['captured'] >= interval_s * .5)
            if needs_check:
                identity = (self.serial, key, frame.frame_id)
                if self.running != identity:
                    self.pending = (identity, frame, scale, maximum, now)
                    self.condition.notify()
        return answer

    def _run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.stopped or self.pending is not None)
                if self.stopped:
                    return
                identity, frame, scale, maximum, captured = self.pending
                self.pending = None
                self.running = identity
            started = time.perf_counter()
            try:
                present, background = self.detector(frame, scale)
                error = None
            except Exception as exc:
                present = background = None
                error = str(exc)
            elapsed = (time.perf_counter() - started) * 1000
            with self.condition:
                self.running = None
                if identity[0] != self.serial or self.stopped:
                    continue
                self.completed += 1
                self.timings_ms.append(elapsed)
                self.last_error = error
                if error is None:
                    self.result = dict(serial=identity[0], key=identity[1], frame_id=frame.frame_id,
                                       captured=captured, maximum=maximum,
                                       present=present, background=background)
                else:
                    self.result = None

    def diagnostics(self):
        with self.condition:
            return {'completed': self.completed, 'pending_jobs': int(self.pending is not None),
                    'running_jobs': int(self.running is not None), 'last_error': self.last_error,
                    'recent_ms': list(self.timings_ms)}

    def close(self):
        with self.condition:
            self.stopped = True
            self.pending = None
            self.condition.notify()
        self.thread.join()
