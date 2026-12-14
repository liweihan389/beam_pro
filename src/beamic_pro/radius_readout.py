"""Display pure-LG envelope radii from acquired second moments, in micrometres."""
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path

from .pixel_scale import NATIVE_PIXEL_PITCH_UM, frame_pixel_scale, positive_number


@dataclass(frozen=True)
class RadiusSettings:
    mode: str = "lg"
    azimuthal_order: int = 0
    radial_order: int = 0
    pixel_preset: str = "auto"
    magnification: float = 1.

    def __post_init__(self):
        if self.mode not in ("lg", "gaussian"):
            raise ValueError("Unknown beam mode")
        if type(self.azimuthal_order) is not int or not -1000 <= self.azimuthal_order <= 1000:
            raise ValueError("LG l must be an integer between -1000 and 1000")
        if type(self.radial_order) is not int or not 0 <= self.radial_order <= 1000:
            raise ValueError("LG p must be an integer between 0 and 1000")
        if self.pixel_preset != "auto" and self.pixel_preset not in NATIVE_PIXEL_PITCH_UM:
            raise ValueError("Unknown pixel preset")
        if positive_number(self.magnification) is None or not .0001 <= self.magnification <= 10000:
            raise ValueError("Invalid imaging magnification")

    @classmethod
    def load(cls, path: Path):
        try:
            return cls(**json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)


@dataclass(frozen=True)
class RadiusReadout:
    valid: bool = False
    radius_um: float | None = None
    major_um: float | None = None
    minor_um: float | None = None
    pitch_um: float | None = None
    scale_basis: str = "unavailable"
    mode_factor: int = 1
    reason: str = "等待有效二阶矩定位"


def radius_readout(frame, fit, settings=RadiusSettings(), source=""):
    if not fit.valid:
        return RadiusReadout(reason=fit.reason)
    if fit.boundary_kind != "second_moment_d4sigma":
        return RadiusReadout(reason="LG／高斯束腰换算需使用laserbeamsize二阶矩定位；当前为几何边界")
    if any(positive_number(value) is None for value in (fit.radius_major, fit.radius_minor)):
        return RadiusReadout(reason="二阶矩半径无效")
    scale = frame_pixel_scale(frame, source, settings.pixel_preset)
    if scale.pitch_um is None:
        return RadiusReadout(reason=scale.reason + "；请在设置中选择像元预设")
    # ISO D4sigma radius = 2*sigma. For a pure LG_p^l mode it equals
    # w*sqrt(2*p+abs(l)+1), not the bright-ring peak radius.
    # Andrejic (2018), Eq. 7: https://arxiv.org/abs/1805.00308
    factor = 2 * settings.radial_order + abs(settings.azimuthal_order) + 1 if settings.mode == "lg" else 1
    unit = scale.pitch_um / settings.magnification / math.sqrt(factor)
    major, minor = fit.radius_major * unit, fit.radius_minor * unit
    # Circular equivalent from the radial second moment; principal-axis radii
    # remain visible for astigmatic or non-circular data.
    radius = math.hypot(major, minor) / math.sqrt(2.)
    if not all(math.isfinite(value) and value > 0 for value in (major, minor, radius)):
        return RadiusReadout(reason="尺寸换算超出有效数值范围")
    return RadiusReadout(True, radius, major, minor, scale.pitch_um, scale.basis, factor, fit.reason)


def radius_text(readout, settings):
    if not readout.valid:
        return "半径 — · " + readout.reason
    mode = f"LG(p={settings.radial_order}, l={settings.azimuthal_order})" if settings.mode == "lg" else "高斯 LG(0,0)"
    reference = "预设换算／未标定" if readout.scale_basis == "camera_preset" else "帧像元参数换算"
    return (f"{mode} · 当前面 w≈{readout.radius_um:.2f} μm（束腰面为w₀） · "
            f"长／短轴 {readout.major_um:.2f} / {readout.minor_um:.2f} μm\n"
            f"{reference} · {readout.reason}")
