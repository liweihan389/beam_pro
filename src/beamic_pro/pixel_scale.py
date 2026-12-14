"""Camera pixel presets for display conversion, separate from measurement approval."""
from dataclasses import dataclass
import math


# Native sensor pitch supplied for the SP932U setup. Hardware binning is applied
# to this native value exactly once; a preset is not an optical calibration.
# Manufacturer: https://www.ophiropt.com/en/f/sp932u-beam-profiling-camera
NATIVE_PIXEL_PITCH_UM = {"SP932U": 3.45}


@dataclass(frozen=True)
class PixelScale:
    pitch_um: float | None
    basis: str
    model: str = ""
    binning: int | None = None
    reason: str = ""


def positive_number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def frame_pixel_scale(frame, source="", preset="auto"):
    """Return micrometres per *acquired* pixel without changing Frame metadata."""
    factor = positive_number(frame.metadata.get("binning"))
    binning = int(factor) if factor in (1., 2.) else None
    # Frame.pixel_pitch_um is already multiplied by the hardware factor in the
    # bridge. Never multiply it a second time or replace it with a model preset.
    pitch = positive_number(frame.pixel_pitch_um)
    if pitch is not None:
        return PixelScale(pitch, "frame_pixel_pitch", binning=binning)
    name = str(frame.metadata.get("source") or source or "")
    model = name.split("#", 1)[0].strip().upper() if preset == "auto" else preset
    native = NATIVE_PIXEL_PITCH_UM.get(model)
    if native is None:
        return PixelScale(None, "unavailable", model, binning, "当前相机没有像元预设")
    if binning is None:
        return PixelScale(None, "unavailable", model, reason="当前帧缺少已知分箱倍率")
    return PixelScale(native * binning, "camera_preset", model, binning)
