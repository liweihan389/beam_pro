from __future__ import annotations

import math
import time
from dataclasses import dataclass

import numpy as np
from scipy import ndimage

from .fitting import _background
from .localization import block_mean


@dataclass(frozen=True)
class ExposurePolicy:
    search_step_us: float = 50_000.
    maximum_us: float = 400_000.
    target: float = .98
    lower: float = .70
    upper: float = .99
    stable_frames: int = 3
    preview_step_hint_us: float = 10.
    preview_presence_interval_s: float = .25


@dataclass
class ExposureState:
    mode: str = "measurement"
    stable: bool = False
    reason: str = "等待相机"
    epoch: int = 0
    stable_frames: int = 0
    phase: str = "waiting"
    peak_fraction: float | None = None
    target_reached: bool = False
    preview_only: bool = False


class ExposureController:
    """Full-raster peak control. Preview stability never certifies metrology."""
    def __init__(self, policy=None):
        self.policy = policy or ExposurePolicy()
        self.enabled = True
        self.state = ExposureState()
        self.last_id = -1
        self.last_exposure = None
        self.minimum_us, self.maximum_us, self.step_us = 1., 1_000_000., 1.
        self.preview_maximum_us = None
        self.pending_us = self.pending_epoch = None
        self.dark_attempts = 0
        self.preview_acknowledged = False
        self.preview_generation = None
        self.preview_settle_until = 0.
        self.preview_discard_frames = 0
        self.preview_error = None
        self.preview_unsafe_us = None
        self.preview_observed_step_us = None
        self.preview_bump_up = False
        self.preview_bump_down = False
        self.preview_presence = None

    @property
    def ceiling_us(self):
        high = min(self.maximum_us, self.policy.maximum_us)
        return min(high, self.preview_maximum_us) if self.state.preview_only and self.preview_maximum_us is not None else high

    def set_preview_ceiling(self, value):
        if value is not None and math.isfinite(value) and self.minimum_us <= value <= self.maximum_us:
            self.preview_maximum_us = value

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)
        self.dark_attempts = 0
        self.preview_error = None
        self.reset_scene()
        self.invalidate("等待自动曝光稳定" if self.enabled else "自动曝光已关闭，等待当前曝光的有效帧")

    def set_mode(self, mode):
        if mode not in ("finding", "measurement"):
            raise ValueError("曝光模式无效")
        self.state.mode = mode
        self.dark_attempts = 0
        self.reset_scene()
        self.invalidate("等待曝光稳定")

    def reject_request(self, reason):
        self.pending_us = self.pending_epoch = None
        self.preview_acknowledged = False
        self.reset_scene()
        if self.state.preview_only:
            self.preview_error = reason
        self.invalidate(reason)

    def reset_scene(self, reason=None):
        self.preview_unsafe_us = None
        self.preview_observed_step_us = None
        self.preview_bump_up = False
        self.preview_bump_down = False
        self.preview_presence = None
        if reason is not None:
            self.invalidate(reason)

    def invalidate(self, reason):
        self.state.stable = False
        self.state.stable_frames = 0
        self.state.target_reached = False
        self.state.reason = reason
        self.state.phase = "waiting"

    def acknowledge(self, exposure_us, epoch):
        self.pending_us, self.pending_epoch = float(exposure_us), int(epoch)
        self.state.epoch = int(epoch)
        self.invalidate("等待新曝光帧")

    def acknowledge_preview(self, exposure_us, epoch, generation, *, now=None):
        now = time.perf_counter() if now is None else now
        old = self.last_exposure or exposure_us
        self.preview_bump_up = bool(self.pending_us is not None and self.pending_us > old+.1
                                    and abs(exposure_us-old)<.1)
        self.preview_bump_down = bool(self.pending_us is not None and self.pending_us < old-.1
                                      and abs(exposure_us-old)<.1)
        difference = abs(exposure_us-old)
        if difference > .1:
            self.preview_observed_step_us = min(self.preview_observed_step_us or difference, difference)
        self.acknowledge(exposure_us, epoch)
        self.preview_acknowledged = True
        self.preview_generation = generation
        self.preview_settle_until = now + (old + exposure_us)/1e6 + .05
        self.preview_discard_frames = 2
        self.state.preview_only = True
        self.state.reason = "预览曝光已回读，丢弃过渡帧；逐帧关联未验证"

    def quantize(self, requested, *, downward=False):
        low, high = self.minimum_us, self.ceiling_us
        if high < low:
            return None
        if requested >= high:
            return high
        # A preview EGB increment is not a validated hardware exposure lattice.
        # Send microsecond requests and let the SDK return its actual setting.
        quantum = 1. if self.state.preview_only else max(self.step_us, 1e-6)
        increments = (max(low, requested)-low)/quantum
        steps = math.floor(increments) if downward else math.floor(increments+.5)
        return max(low, min(high, low + steps*quantum))

    def _request(self, value, current, epoch, reason, *, downward=False):
        # About 10 us is an adjustment hint, not a certified hardware lattice.
        # Actual readbacks supersede it; never use EGB's UI increment here.
        preview_nudge = min(self.policy.preview_step_hint_us,
                            self.preview_observed_step_us or self.policy.preview_step_hint_us)
        if self.state.preview_only and self.preview_bump_up and value > current:
            # A small upward request rounded back to the same setting. Probe
            # one bounded larger request instead of repeating the same write.
            value = max(value, current+preview_nudge)
        if self.state.preview_only and self.preview_bump_down and value < current:
            value = min(value, current-preview_nudge)
        requested = self.quantize(value, downward=downward)
        quantum = 1. if self.state.preview_only else self.step_us
        if requested is None or math.isclose(requested, current, rel_tol=0., abs_tol=max(.001, quantum*.05)):
            self.state.phase = "limited"
            self.state.reason = "已到曝光步进或400 ms/设备上限，未达到目标"
            return None
        self.pending_us, self.pending_epoch = requested, epoch+1
        self.preview_acknowledged = False
        self.state.reason = reason
        return requested

    def _spot_present(self, frame, scale):
        # Coarse detection is spatially supported; a lone hot pixel is not a spot.
        factor = max(1, 8//int(frame.metadata.get('binning', 1) or 1))
        if min(frame.shape) < factor*3:
            factor = 1
        coarse = block_mean(frame.pixels, factor)
        background, noise = _background(coarse)
        signal = ndimage.median_filter(coarse-background, 3)
        labels, count = ndimage.label(signal > max(8*noise, .005*scale), np.ones((3, 3)))
        areas = np.bincount(labels.ravel(), minlength=count+1)[1:]
        return bool(np.any(areas >= 4)), float(np.median(background))

    def _presence(self, frame, scale, maximum):
        if not self.state.preview_only:
            return self._spot_present(frame, scale)
        now = time.perf_counter()
        key = (frame.coordinate_key, frame.exposure_epoch, scale,
               frame.metadata.get('exposure_setting_us'), frame.metadata.get('control_generation'))
        cached = self.preview_presence
        if (self.state.stable and cached is not None and cached[0] == key
                and now-cached[1] < self.policy.preview_presence_interval_s
                and .5*cached[2] < maximum < 1.5*cached[2]):
            return True, cached[3]
        present, background = self._spot_present(frame, scale)
        self.preview_presence = (key, now, maximum, background) if present else None
        return present, background

    def _inspect_pixels(self, frame, current, scale):
        if not math.isfinite(current) or current <= 0 or not math.isfinite(scale) or scale <= 0:
            self.invalidate("曝光或参考量程不可用")
            return None
        if self.last_exposure is not None and not math.isclose(current, self.last_exposure, rel_tol=.005):
            self.invalidate("曝光变化，重新稳定")
        self.last_exposure, self.state.epoch = current, frame.exposure_epoch
        # Always full numerical pixels, irrespective of selected spot or ROI.
        maximum = float(np.max(frame.pixels))
        peak = maximum/scale
        self.state.peak_fraction = peak
        saturated = maximum >= scale*.999
        if self.state.preview_only and peak > self.policy.upper:
            self.preview_unsafe_us = min(self.preview_unsafe_us or current, current)
        if not self.enabled:
            present, _ = self._presence(frame, scale, maximum)
            if saturated or not present:
                self.invalidate("自动曝光已关闭；光斑饱和，请手动降低曝光" if saturated else "无信号或信号过弱，暂停测量")
                return None
            self.state.stable_frames += 1
            self.state.stable = self.state.stable_frames >= self.policy.stable_frames
            self.state.phase = "manual"
            self.state.reason = "自动曝光已关闭 · 当前曝光稳定" if self.state.stable else "自动曝光已关闭 · 等待连续有效帧"
            return None
        if saturated:
            self.invalidate("全图最亮点饱和，正在降低曝光")
            self.state.phase = "adjust"
            if current <= self.minimum_us + .001:
                self.state.reason = "最小曝光仍饱和，请降低入射光强"
                self.state.phase = "limited"
                return None
            requested = self._request(current*.8, current, frame.exposure_epoch,
                                      "全图最亮点饱和，正在降低曝光", downward=True)
            if requested is None:
                requested = self._request(current-self.step_us, current, frame.exposure_epoch,
                                          "全图最亮点饱和，正在降低曝光", downward=True)
            return requested
        # Preview spatial support is rechecked at 4 Hz after settling. Full
        # raster peak and saturation above are still checked on every frame.
        present, background = self._presence(frame, scale, maximum)
        if not present:
            self.invalidate("无信号或信号过弱，暂停测量")
            self.state.phase = "search"
            if peak >= self.policy.lower:
                self.state.reason = "最亮点已接近上限但未检出光斑，请检查坏点或背景"
                return None
            max_attempts = math.ceil(self.policy.maximum_us/self.policy.search_step_us)
            if self.dark_attempts < max_attempts and current < self.ceiling_us-.001:
                next_level = (math.floor((current + self.step_us)/self.policy.search_step_us)+1)*self.policy.search_step_us
                requested = self._request(next_level, current, frame.exposure_epoch,
                                          "未发现光斑，按50 ms阶梯搜索曝光（最高400 ms）")
                if requested is not None:
                    self.dark_attempts += 1
                return requested
            self.state.reason = "已到400 ms/设备曝光上限，仍未发现光斑；暂停测量"
            self.state.phase = "no_signal"
            return None
        self.dark_attempts = 0
        if self.state.preview_only and self.preview_unsafe_us is not None:
            unsafe = self.preview_unsafe_us
            # A substantial intensity reduction starts a fresh search. Explicit
            # beam/format/source changes also clear this bound via reset_scene.
            if peak < .65*current/unsafe:
                self.preview_unsafe_us = None
            elif current >= unsafe-.1:
                self.invalidate('最亮点接近上限，选择下一未饱和曝光档位')
                self.state.phase = 'adjust'
                return self._request(current*.9, current, frame.exposure_epoch,
                                     '最亮点接近上限，选择下一未饱和曝光档位', downward=True)
            elif self.preview_observed_step_us is not None and unsafe-current <= self.preview_observed_step_us*1.05:
                self.state.stable_frames += 1
                self.state.stable = self.state.stable_frames >= self.policy.stable_frames
                self.state.target_reached = False
                self.state.phase = 'quantized' if self.state.stable else 'settling'
                self.state.reason = ('曝光稳定 · 保持较低的未饱和档位，98%仅作参考'
                                     if self.state.stable else '等待连续3帧在未饱和曝光档位稳定')
                return None
        if self.policy.lower <= peak <= self.policy.upper:
            self.state.stable_frames += 1
            self.state.stable = self.state.stable_frames >= self.policy.stable_frames
            self.state.target_reached = self.state.stable and abs(peak-self.policy.target) <= .010000001
            self.state.phase = "stable" if self.state.stable else "settling"
            self.state.reason = "曝光稳定 · 信号充足且未饱和，保持当前档位" if self.state.stable else "等待连续3帧信号充足且未饱和（98%仅参考）"
            return None
        self.invalidate("已发现光斑，按参考目标调整曝光，优先保留较低档位")
        self.state.phase = "adjust"
        ratio = (self.policy.target*scale-background)/max(maximum-background, .001)
        requested = current*min(4., max(.25, ratio))
        return self._request(requested, current, frame.exposure_epoch,
                             "已发现光斑，按参考目标调整曝光，优先保留较低档位", downward=True)

    def inspect(self, frame, selection=None):
        """Verified path. Selection never crops exposure statistics."""
        if frame.frame_id <= self.last_id:
            return None
        self.last_id = frame.frame_id
        self.state.preview_only = False
        if not frame.exposure_verified or not frame.saturation_verified:
            self.invalidate("接口尚未验证曝光关联或饱和量程")
            return None
        if self.pending_us is not None:
            if frame.exposure_epoch < self.pending_epoch or not math.isclose(frame.exposure_us, self.pending_us, rel_tol=.005):
                self.invalidate("等待新曝光帧")
                return None
            self.pending_us = self.pending_epoch = None
        return self._inspect_pixels(frame, frame.exposure_us, frame.full_scale)

    def inspect_preview(self, frame, *, now=None):
        """Opt-in preview path; nominal ceiling never becomes Frame.full_scale."""
        if frame.frame_id <= self.last_id:
            return None
        self.last_id = frame.frame_id
        self.state.preview_only = True
        if self.preview_error and self.enabled:
            self.invalidate(self.preview_error + "；请重新开启曝光稳定重试")
            return None
        scale = frame.metadata.get('preview_nominal_ceiling')
        current = frame.metadata.get('exposure_setting_us')
        if current is None:
            self.invalidate("预览曝光设置不可用")
            return None
        if self.pending_us is not None:
            now = time.perf_counter() if now is None else now
            if (not self.preview_acknowledged or frame.exposure_epoch < self.pending_epoch
                    or frame.metadata.get('control_generation', -1) < self.preview_generation
                    or not math.isclose(current, self.pending_us, rel_tol=.005, abs_tol=self.step_us)):
                self.invalidate("等待预览曝光回读和新控制代次")
                return None
            if self.preview_discard_frames > 0:
                self.preview_discard_frames -= 1
                self.invalidate("丢弃曝光过渡帧；逐帧曝光关联未验证")
                return None
            if now < self.preview_settle_until:
                self.invalidate("等待预览曝光生效；逐帧曝光关联未验证")
                return None
            self.pending_us = self.pending_epoch = None
            self.preview_acknowledged = False
        if scale is None:
            self.invalidate("预览参考量程未知；无法判断饱和" + ("，自动曝光暂停" if self.enabled else "，可手动调曝光"))
            return None
        return self._inspect_pixels(frame, float(current), float(scale))
