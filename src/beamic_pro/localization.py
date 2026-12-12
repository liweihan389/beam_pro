"""Hierarchical geometric localization; pixels and public results stay in raster coordinates.

Native n includes hardware binning. Software reduction cannot undo that binning.
The original fitter remains the baseline and raw-pixel validity auditor.
"""
from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, replace

import numpy as np
from scipy import ndimage, optimize

from .fitting import DEFAULT_SETTINGS, _background, _crossings, _ellipse_distance, fit_beam


MIN_DIAMETER = 14.5


def block_mean(pixels, n):
    """Means of complete, nonoverlapping n×n blocks, never decimation.

    Partial right/bottom blocks are excluded; the original-pixel auditor still
    checks the whole ROI, and the global guard includes these edge strips.
    """
    h, w = pixels.shape
    h, w = h // n * n, w // n * n
    return pixels[:h, :w].reshape(h // n, n, w // n, n).mean(axis=(1, 3), dtype=np.float64)


def strict_max_n(diameter, margin=0., maximum=8):
    if not math.isfinite(diameter) or diameter <= 0:
        return 0
    return max(0, min(maximum, math.ceil(diameter * (1 - margin) / MIN_DIAMETER) - 1))


def choose_software_n(diameter_native, hardware, settings, previous=None):
    """Only integer software blocks available on this acquired raster are legal."""
    candidate = strict_max_n(diameter_native, settings.sampling_margin) // hardware
    if previous is not None and candidate > previous:
        promoted = strict_max_n(diameter_native,
                               1 - (1 - settings.sampling_margin) / (1 + settings.sampling_hysteresis)) // hardware
        candidate = max(previous, min(candidate, promoted))
    return max(1, candidate)


def unsmoothed_diameter(frame, fit, settings):
    """Conservative local sampling check near the original-raster limit.

    The legacy 3×3 median/Gaussian preprocessing broadens tiny spots. Its
    geometric diameter alone cannot certify adequate original sampling.
    This estimate changes sampling eligibility, never the displayed contour.
    """
    x0, y0, x1, y1 = fit.roi
    y, x = np.ogrid[y0:y1, x0:x1]
    corrected = frame.pixels[y0:y1, x0:x1] - (
        fit.background_origin + fit.background_slope_x*x + fit.background_slope_y*y)
    level = float(corrected.max()) * settings.boundary_fraction
    labels, _ = ndimage.label(corrected >= level, np.ones((3, 3)))
    cx, cy = fit.boundary_center - [x0, y0]
    px, py = int(round(cx)), int(round(cy))
    if not (0 <= py < labels.shape[0] and 0 <= px < labels.shape[1]) or labels[py, px] == 0:
        return 0.
    filled = ndimage.binary_fill_holes(labels == labels[py, px])
    points = _crossings(corrected, level, filled)
    if len(points) < 20:
        return 0.
    initial = [cx, cy, fit.radius_major, fit.radius_minor, fit.angle_rad]
    try:
        solution = optimize.least_squares(lambda p: _ellipse_distance(points, p), initial,
                                          bounds=([-x1, -y1, .1, .1, -2*math.pi],
                                                  [2*x1, 2*y1, 2*x1, 2*y1, 2*math.pi]),
                                          loss='soft_l1', f_scale=.35, max_nfev=35)
        return 2*float(min(solution.x[2:4])) if solution.success else 0.
    except (ValueError, FloatingPointError, np.linalg.LinAlgError):
        return 0.


def restore_fit(fit, origin, n, roi):
    """Block centers, half axes and background plane in the acquired raster."""
    offset = np.asarray(origin, dtype=float) + (n - 1) / 2
    def center(x, y):
        return (None, None) if x is None or y is None else tuple(offset + n * np.array([x, y]))
    cx, cy = center(fit.center_x, fit.center_y)
    bx, by = center(fit.boundary_center_x, fit.boundary_center_y)
    ax, ay = center(fit.area_center_x, fit.area_center_y)
    sx, sy = fit.background_slope_x / n, fit.background_slope_y / n
    intercept = None if fit.background_origin is None else fit.background_origin - sx * offset[0] - sy * offset[1]
    return replace(fit, center_x=cx, center_y=cy, boundary_center_x=bx, boundary_center_y=by,
                   area_center_x=ax, area_center_y=ay, radius_major=fit.radius_major * n,
                   radius_minor=fit.radius_minor * n, roi=roi, background_origin=intercept,
                   background_slope_x=sx, background_slope_y=sy)


@dataclass
class LocalizationTiming:
    coarse_ms: float = 0.
    local_prepare_ms: float = 0.
    bin_ms: float = 0.
    refine_ms: float = 0.
    raw_audit_ms: float = 0.
    global_guard_ms: float = 0.
    total_ms: float = 0.
    native_n: int = 0
    software_n: int = 0
    hardware_n: int = 1
    roi: tuple | None = None
    valid: bool = False
    strict_sampling_ok: bool = False
    diameter_native_px: float = 0.
    confirmed_diameter_native_px: float | None = None
    fallback: str = ""


class AdaptiveLocalizer:
    """One analyzer owns this state; no image queue or retained image buffers."""
    def __init__(self):
        self.key = None
        self.previous_n = None
        self.last_timing = LocalizationTiming()

    def fit(self, frame, selection=None, settings=DEFAULT_SETTINGS, identity=None):
        started = time.perf_counter()
        hardware = int(frame.metadata.get("binning", 1) or 1)
        if hardware not in (1, 2):
            raise ValueError("未知硬件分箱倍率，无法确认采样坐标")
        timing = LocalizationTiming(hardware_n=hardware)
        self.last_timing = timing
        key = (frame.coordinate_key, tuple(selection) if selection else None, settings,
               frame.exposure_epoch, frame.metadata.get("control_generation"), identity)
        if self.key != key:
            self.previous_n = None
            self.key = key
        def finish(fit, software=1):
            timing.roi = fit.roi
            timing.native_n = software * hardware
            timing.software_n = software
            timing.diameter_native_px = 2 * fit.radius_minor * hardware
            conservative_diameter = min(timing.diameter_native_px,
                                        timing.diameter_native_px if timing.confirmed_diameter_native_px is None else timing.confirmed_diameter_native_px)
            timing.strict_sampling_ok = conservative_diameter / timing.native_n > MIN_DIAMETER
            if fit.valid and (not timing.strict_sampling_ok or
                              conservative_diameter * (1 - settings.sampling_margin) / timing.native_n <= MIN_DIAMETER):
                fit = replace(fit, valid=False, defect_level="severe",
                              reason="光斑采样不足；当前硬件2×2时请启用全幅" if hardware == 2 else "光斑原图采样不足（短轴须严格大于14.5像素）")
            timing.valid = fit.valid
            timing.total_ms = (time.perf_counter() - started) * 1000
            self.previous_n = software if fit.valid else None
            return fit
        def original(reason, roi=selection):
            timing.fallback = reason
            t = time.perf_counter()
            result = fit_beam(frame, roi, settings)
            timing.raw_audit_ms += (time.perf_counter() - t) * 1000
            return result
        if not settings.adaptive_enabled:
            # Baseline comparison keeps the historical validity behavior.
            result = original("legacy")
            timing.total_ms = (time.perf_counter() - started) * 1000
            timing.valid, timing.roi = result.valid, result.roi
            return result
        h, w = frame.shape
        bounds = (0, 0, w, h) if selection is None else (
            max(0, int(selection[0])), max(0, int(selection[1])), min(w, int(selection[2])), min(h, int(selection[3])))
        x0, y0, x1, y1 = bounds
        if x1 - x0 < 9 or y1 - y0 < 9:
            return finish(original("small_selection"))
        coarse_n = 8 // hardware
        t = time.perf_counter()
        coarse = block_mean(frame.pixels[y0:y1, x0:x1], coarse_n)
        background, noise = _background(coarse)
        signal = coarse - background
        peak = float(signal.max())
        # A weak or unresolved coarse spot needs original pixels, not a claim
        # of no signal made from averaged pixels.
        if peak < max(settings.min_snr * noise, .005 * (frame.full_scale or 0)):
            # Dark-frame fast path is safe only if original extrema also cannot
            # reach the signal floor, including the incomplete edge blocks.
            raw = frame.pixels[y0:y1, x0:x1]
            if float(raw.max() - raw.min()) < .005 * (frame.full_scale or 0):
                coarse_fit = fit_beam(replace(frame, pixels=coarse), settings=settings)
                timing.coarse_ms = (time.perf_counter() - t) * 1000
                return finish(replace(coarse_fit, roi=bounds))
            timing.coarse_ms = (time.perf_counter() - t) * 1000
            return finish(original("unresolved_coarse"))
        labels, _ = ndimage.label(signal > max(peak * min(settings.boundary_fraction, .03) * .5, 4 * noise))
        energies = np.bincount(labels.ravel(), weights=np.maximum(signal, 0).ravel())
        energies[0] = 0
        yy, xx = np.nonzero(labels == int(np.argmax(energies)))
        if not len(xx):
            timing.coarse_ms = (time.perf_counter() - t) * 1000
            return finish(original("coarse_candidate_missing"))
        # Low boundary threshold plus 15% and at least two coarse blocks of
        # background. Clamp only to the user selection or physical image.
        pad = max(2 * coarse_n, int(max(np.ptp(xx), np.ptp(yy)) * coarse_n * .15))
        roi = (max(x0, x0 + int(xx.min()) * coarse_n - pad),
               max(y0, y0 + int(yy.min()) * coarse_n - pad),
               min(x1, x0 + (int(xx.max()) + 1) * coarse_n + pad),
               min(y1, y0 + (int(yy.max()) + 1) * coarse_n + pad))
        timing.coarse_ms = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        # Confirm the selected diameter and audit topology/defects in original
        # local pixels. This deliberately costs more than a coarse-only fit.
        # A broad spot may safely use n=8, but that cannot replace this audit.
        confirmed = fit_beam(frame, roi, settings)
        timing.raw_audit_ms += (time.perf_counter() - t) * 1000
        diameter = 2 * confirmed.radius_minor
        if confirmed.valid and diameter < MIN_DIAMETER * 1.3:
            # Do not let preprocessing blur turn 14.493 acquired pixels into
            # a false pass at the strict 14.5-pixel original-sampling boundary.
            audit_start = time.perf_counter()
            diameter = min(diameter, unsmoothed_diameter(frame, confirmed, settings))
            timing.raw_audit_ms += (time.perf_counter() - audit_start) * 1000
        timing.confirmed_diameter_native_px = diameter * hardware
        software = choose_software_n(diameter * hardware, hardware, settings, self.previous_n)
        timing.local_prepare_ms = max(0., (time.perf_counter() - t) * 1000 - timing.raw_audit_ms)
        if confirmed is not None and not confirmed.valid:
            return finish(original("local_invalid_research"))
        if confirmed.warnings:
            # Keep the exact original geometric solve for defects and pairs;
            # averaging must not alter their envelope/area-center semantics.
            timing.fallback = "raw_defect_or_pair"
            software = 1
        while True:
            if software == 1:
                result = confirmed
                break
            rx, ry, ex, ey = roi
            t = time.perf_counter()
            reduced = block_mean(frame.pixels[ry:ey, rx:ex], software)
            local_frame = replace(frame, pixels=reduced)
            timing.bin_ms += (time.perf_counter() - t) * 1000
            t = time.perf_counter()
            small = fit_beam(local_frame, settings=settings)
            geometry = restore_fit(small, (rx, ry), software, roi)
            timing.refine_ms += (time.perf_counter() - t) * 1000
            # Use original diagnostics, especially the original area centroid.
            # The two independent geometric fits must both be valid.
            result = replace(geometry, amplitude=confirmed.amplitude,
                             area_center_x=confirmed.area_center_x, area_center_y=confirmed.area_center_y,
                             saturated_fraction=confirmed.saturated_fraction, warnings=confirmed.warnings,
                             defect_level=confirmed.defect_level, reason=confirmed.reason,
                             background=confirmed.background, background_origin=confirmed.background_origin,
                             background_slope_x=confirmed.background_slope_x, background_slope_y=confirmed.background_slope_y)
            if settings.center_mode == "area":
                result = replace(result, center_x=confirmed.center_x, center_y=confirmed.center_y)
            strict = 2 * result.radius_minor / software > MIN_DIAMETER
            guarded = 2 * result.radius_minor * (1 - settings.sampling_margin) / software > MIN_DIAMETER
            if small.valid and result.valid and strict and guarded:
                break
            timing.fallback = "lower_n"
            software -= 1
        if not result.valid:
            result, software = original("invalid_research"), 1
        return finish(result, software)

    def diagnostics(self):
        return asdict(self.last_timing)
