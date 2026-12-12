"""Manual exposure requests; the SDK readback defines the actual setting."""
from __future__ import annotations

import math


def format_exposure(exposure_us):
    if exposure_us is None or not math.isfinite(exposure_us) or exposure_us <= 0:
        return "—"
    value, unit = (exposure_us, "μs") if exposure_us < 1000 else (exposure_us / 1000, "ms")
    return f"{value:.3f}".rstrip("0").rstrip(".") + f" {unit}"


def adjust_manual_exposure(current, direction, minimum, maximum, setter, *, canceled=lambda: False):
    """Try ±10%, then successive 10 μs request boundaries if readback is unchanged.

    Ten microseconds is only a probing hint, never a claimed hardware lattice.
    A bounded synchronous operation belongs on the camera worker, not the UI.
    Every attempted write is retained so its final epoch can be acknowledged.
    """
    if direction not in (-1, 1) or not all(math.isfinite(v) for v in (current, minimum, maximum)):
        raise ValueError("无效的手动曝光参数")
    if minimum <= 0 or maximum < minimum or not minimum - .1 <= current <= maximum + .1:
        raise ValueError("曝光超出设备范围")
    bound = maximum if direction > 0 else minimum
    if direction * (bound - current) <= .001:
        return {"changed": False, "attempts": [], "actual_us": current, "value": None}
    requested = min(maximum, max(minimum, float(round(current * (1 + .1 * direction)))))
    attempts, value = [], None
    actual = current
    for _ in range(16):
        if canceled():
            break
        value = setter(requested)
        actual = float(value.get("exposure_setting_us", value.get("exposure_us", float("nan"))))
        if not math.isfinite(actual) or not minimum - .1 <= actual <= maximum + .1:
            raise ValueError("相机曝光回读无效")
        attempts.append({"requested_us": requested, "actual_us": actual})
        if direction * (actual - current) > .1 or abs(requested - bound) < .001:
            break
        if direction > 0:
            requested = min(maximum, (math.floor(max(current, requested) / 10) + 1) * 10.)
        else:
            requested = max(minimum, (math.ceil(min(current, requested) / 10) - 1) * 10.)
    return {"changed": direction * (actual - current) > .1, "attempts": attempts,
            "actual_us": actual, "value": value}
