"""Display-only linear levels. Never change numerical frames or fit results."""
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path

import numpy as np


@dataclass(frozen=True)
class DisplaySettings:
    mode: str = "fixed"

    def __post_init__(self):
        if self.mode not in ("fixed", "auto"):
            raise ValueError("Unknown display mode")

    @classmethod
    def load(cls, path: Path):
        try:
            return cls(json.loads(path.read_text(encoding="utf-8"))["mode"])
        except (OSError, ValueError, TypeError, KeyError):
            return cls()

    def save(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)


@dataclass(frozen=True)
class DisplayLevels:
    black: float = 0.
    white: float | None = None
    basis: str = "unavailable"

    @property
    def note(self):
        if self.basis == "frame_peak":
            return "自动拉伸 · 白色=当前显示峰值；颜色不用于判断饱和。"
        if self.white is None:
            return "固定量程缺少白点参考，暂不显色；可在设置中选择自动拉伸。"
        reference = "预览参考" if self.basis == "preview_nominal_ceiling" else "设备量程"
        return f"固定量程 · 黑=0 · 白≥{self.white:g}（{reference}）；饱和状态以曝光提示为准。"


def display_levels(frame, pixels, mode):
    if mode == "auto":
        stride = max(1, math.ceil(math.sqrt(pixels.size / 4096)))
        low = float(np.percentile(pixels[::stride, ::stride], 20))
        high = float(pixels.max())
        if high <= low:
            low = min(0., high)
        return DisplayLevels(low, high, "frame_peak")
    if mode != "fixed":
        raise ValueError("Unknown display mode")
    for value, basis in ((frame.full_scale, "frame_full_scale"),
                         (frame.metadata.get("preview_nominal_ceiling"), "preview_nominal_ceiling")):
        try:
            scale = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if not isinstance(value, bool) and math.isfinite(scale) and scale > 0:
            return DisplayLevels(0., scale, basis)
    # Do not silently stretch unknown-range noise to white or reuse another format's scale.
    return DisplayLevels()


def display_indices(pixels, levels):
    if levels.white is None:
        return np.zeros(pixels.shape, dtype=np.uint8)
    normalized = np.subtract(pixels, levels.black, dtype=np.float32)
    normalized /= max(levels.white - levels.black, 1e-12)
    np.clip(normalized, 0, 1, out=normalized)
    normalized *= 255
    return normalized.astype(np.uint8)
