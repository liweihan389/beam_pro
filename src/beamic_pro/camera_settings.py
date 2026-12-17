"""Persistent user policy; vendor-specific presets remain in the device profile."""
from dataclasses import asdict, dataclass
import json
from pathlib import Path


@dataclass(frozen=True)
class CameraSettings:
    measurement_full_frame: bool = False
    hotplug_enabled: bool = True

    def format_for_mode(self, measurement: bool) -> str:
        return "full" if measurement and self.measurement_full_frame else "binning"

    @classmethod
    def load(cls, path: Path):
        try:
            values = json.loads(path.read_text(encoding="utf-8"))
            value = values["measurement_full_frame"]
            hotplug = values.get('hotplug_enabled', True)
            if type(value) is not bool or type(hotplug) is not bool:
                raise ValueError("Invalid camera setting")
            return cls(value, hotplug)
        except (OSError, ValueError, TypeError, KeyError):
            return cls()

    def save(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
