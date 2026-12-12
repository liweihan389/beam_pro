"""Default ISO second-moment localization through the upstream laserbeamsize API.

No geometric center fit is used to prepare, validate or rescue the default path.
Geometry is a separately selected alternative; SDK Frame pixels are never changed.
"""
from __future__ import annotations

import math
import os
import time
from dataclasses import asdict, dataclass

import numpy as np
from beamic_sdk import BeamFit
from scipy import ndimage

from .fitting import DEFAULT_SETTINGS, _background
from .localization import block_mean
from .laserbeamsize_engine import beam_size_with_background


@dataclass
class BeamTiming:
    algorithm: str = "laserbeamsize"
    coarse_ms: float = 0.
    local_prepare_ms: float = 0.
    bin_ms: float = 0.
    refine_ms: float = 0.
    raw_audit_ms: float = 0.
    global_guard_ms: float = 0.
    total_ms: float = 0.
    native_n: int = 1
    software_n: int = 1
    hardware_n: int = 1
    roi: tuple | None = None
    valid: bool = False
    strict_sampling_ok: bool = False
    diameter_native_px: float = 0.
    fallback: str = ""
    package_version: str = "2.5.0"


class LaserBeamLocalizer:
    def __init__(self):
        self.last_timing = BeamTiming()

    def fit(self, frame, selection=None, settings=DEFAULT_SETTINGS, identity=None):
        started = time.perf_counter()
        hardware = int(frame.metadata.get('binning', 1) or 1)
        timing = BeamTiming(native_n=hardware, hardware_n=hardware)
        self.last_timing = timing
        semantics = {'center_mode': 'intensity', 'boundary_kind': 'second_moment_d4sigma',
                     'boundary_fraction': math.exp(-2)}
        def finish(fit):
            timing.valid, timing.roi = fit.valid, fit.roi
            timing.diameter_native_px = 2*fit.radius_minor*hardware
            timing.strict_sampling_ok = 2*fit.radius_minor*(1-settings.sampling_margin) > 14.5
            timing.total_ms = (time.perf_counter()-started)*1000
            return fit
        def fail(reason, roi):
            return finish(BeamFit(frame.frame_id, reason=reason, roi=roi, **semantics))
        height, width = frame.shape
        bounds = (0, 0, width, height) if selection is None else tuple(int(v) for v in selection)
        x0, y0, x1, y1 = bounds
        bounds = (max(0, x0), max(0, y0), min(width, x1), min(height, y1))
        x0, y0, x1, y1 = bounds
        if x1-x0 < 16 or y1-y0 < 16:
            return fail('框选区域过小，请包含光斑和周围背景', bounds)
        if hardware not in (1, 2):
            return fail('未知硬件分箱倍率', bounds)
        t = time.perf_counter()
        factor = 8//hardware
        coarse = block_mean(frame.pixels[y0:y1, x0:x1], factor)
        plane, coarse_noise = _background(coarse)
        signal = ndimage.median_filter(coarse-plane, 3)
        peak = float(signal.max())
        ch, cw = coarse.shape
        sx = float((plane[0,-1]-plane[0,0])/max(cw-1,1)/factor)
        sy = float((plane[-1,0]-plane[0,0])/max(ch-1,1)/factor)
        intercept = float(plane[0,0]-sx*(x0+(factor-1)/2)-sy*(y0+(factor-1)/2))
        support = signal >= max(peak*math.exp(-2), coarse_noise*5)
        if peak < settings.min_snr*coarse_noise or np.count_nonzero(support) < 2:
            timing.coarse_ms = (time.perf_counter()-t)*1000
            return fail('未检出可靠光斑或信噪比不足', bounds)
        # Include all supported light in the selected field. No peak counting,
        # competing-spot veto or silent exclusion of secondary bright regions.
        ys, xs = np.nonzero(support)
        # Coarse pixels only select a window. All moments use acquired pixels.
        pad_x = max(16, int((np.ptp(xs)+1)*factor*1.3))
        pad_y = max(16, int((np.ptp(ys)+1)*factor*1.3))
        roi = (max(x0, x0+int(xs.min())*factor-pad_x),
               max(y0, y0+int(ys.min())*factor-pad_y),
               min(x1, x0+(int(xs.max())+1)*factor+pad_x),
               min(y1, y0+(int(ys.max())+1)*factor+pad_y))
        timing.coarse_ms = (time.perf_counter()-t)*1000
        t = time.perf_counter()
        rx, ry, ex, ey = roi
        raw = frame.pixels[ry:ey, rx:ex]
        yy, xx = np.ogrid[ry:ey, rx:ex]
        corrected = raw-(intercept+sx*xx+sy*yy)
        # The package itself subtracts ISO background and iterates its original
        # 3-diameter integration mask, retaining positive and negative noise.
        os.environ.setdefault('MPLBACKEND', 'Agg')
        from laserbeamsize.background import iso_background
        try:
            background, iso_noise = iso_background(corrected)
            noise = max(.15, float(iso_noise))
            amplitude = float(np.max(corrected)-background)
        except (ValueError, FloatingPointError) as error:
            return fail('背景估计失败：'+str(error), roi)
        timing.local_prepare_ms = (time.perf_counter()-t)*1000
        if amplitude < max(settings.min_snr*noise, .005*(frame.full_scale or 0)):
            return fail('光斑信号过弱，无法可靠计算二阶矩', roi)
        t = time.perf_counter()
        try:
            cx, cy, major, minor, phi = beam_size_with_background(corrected, background, iso_noise)
        except (ValueError, FloatingPointError, np.linalg.LinAlgError) as error:
            return fail('laserbeamsize计算失败：'+str(error), roi)
        timing.refine_ms = (time.perf_counter()-t)*1000
        if minor is None or not np.isfinite([cx, cy, major, minor, phi]).all() or minor <= 0 or major <= 0:
            return fail('laserbeamsize返回退化二阶矩，暂停测量', roi)
        cx, cy, major, minor, phi = map(float, (cx, cy, major, minor, phi))
        angle = (-phi+math.pi/2)%math.pi-math.pi/2  # upstream y-up -> acquired y-down
        cx, cy = cx+rx, cy+ry
        t = time.perf_counter()
        reference = corrected-background >= amplitude*math.exp(-2)
        components, ncomponents = ndimage.label(reference, np.ones((3,3)))
        component_areas = np.bincount(components.ravel(), minlength=ncomponents+1)
        if ncomponents:
            component_areas[0] = 0
            primary_raw = int(np.argmax(component_areas))
            component = components == primary_raw
        else:
            component = reference
        filled = ndimage.binary_fill_holes(component)
        holes = float(np.count_nonzero(filled & ~component)/max(1, filled.sum()))
        warnings = []
        if holes > .003:
            warnings.append('内部暗洞或缺陷；二阶矩包含实际强度分布')
        scale = frame.full_scale or frame.metadata.get('preview_nominal_ceiling')
        saturation = float(np.mean(raw >= scale*.999)) if scale else 0.
        valid, reason = True, '有效 · laserbeamsize强度质心／D4σ'
        a, b = major/2, minor/2
        extent_x = math.hypot(a*math.cos(angle), b*math.sin(angle))
        extent_y = math.hypot(a*math.sin(angle), b*math.cos(angle))
        touches = (filled[0].any() or filled[-1].any() or filled[:,0].any() or filled[:,-1].any()
                   or cx-extent_x <= x0 or cx+extent_x >= x1-1 or cy-extent_y <= y0 or cy+extent_y >= y1-1)
        if saturation:
            valid, reason = False, '光斑饱和，等待降低曝光'
        elif touches:
            valid, reason = False, '光斑被画面或框选截断，请扩大有效视野'
        elif minor*(1-settings.sampling_margin) <= 14.5:
            valid, reason = False, '光斑采样不足；2×2时请启用全幅复核'
        elif holes > .20:
            valid, reason = False, '光斑大面积暗洞或遮挡，暂停测量'
        elif not (rx <= cx < ex and ry <= cy < ey):
            valid, reason = False, '二阶矩质心超出积分窗口，暂停测量'
        timing.raw_audit_ms = (time.perf_counter()-t)*1000
        if frame.full_scale is None:
            reason = '预览定位 · 曝光与量程未验证 · '+reason
        if warnings:
            reason += ' · '+'、'.join(warnings)
        return finish(BeamFit(frame.frame_id, cx, cy, a, b, angle, amplitude,
                              float(intercept+sx*(rx+ex-1)/2+sy*(ry+ey-1)/2+background),
                              saturated_fraction=saturation, valid=bool(valid), reason=reason, roi=roi,
                              boundary_center_x=cx, boundary_center_y=cy, area_center_x=cx, area_center_y=cy,
                              shape_kind='circle' if a/b < 1.015 else 'ellipse',
                              defect_level='severe' if not valid else ('mild' if warnings else 'none'),
                              warnings=tuple(warnings), background_origin=intercept+float(background),
                              background_slope_x=sx, background_slope_y=sy, **semantics))

    def diagnostics(self):
        return asdict(self.last_timing)


class SpotLocalizer:
    """Selection is explicit; failed default results never invoke geometry."""
    def __init__(self):
        self.laser = LaserBeamLocalizer()
        self.geometry = None
        self.active = self.laser

    def fit(self, frame, selection=None, settings=DEFAULT_SETTINGS, identity=None):
        if settings.algorithm == 'geometry':
            if self.geometry is None:
                from .localization import AdaptiveLocalizer
                self.geometry = AdaptiveLocalizer()
            self.active = self.geometry
        else:
            self.active = self.laser
        return self.active.fit(frame, selection, settings, identity)

    def diagnostics(self):
        return {**self.active.diagnostics(), 'algorithm': 'laserbeamsize' if self.active is self.laser else 'geometry'}
