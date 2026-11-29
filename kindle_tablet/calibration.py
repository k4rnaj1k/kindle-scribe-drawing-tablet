"""Pure digitizer calibration; hardware ranges and rotation are not preferences."""
from __future__ import annotations

from dataclasses import dataclass
import math

from .config import TabletConfig, validate_tablet


@dataclass(frozen=True)
class DeviceCapabilities:
    x: tuple[int, int]
    y: tuple[int, int]
    pressure: tuple[int, int]
    tilt_x: tuple[int, int]
    tilt_y: tuple[int, int]

    @classmethod
    def from_config(cls, tablet: TabletConfig, reported=None):
        """Use valid discovered ranges independently, falling back to settings."""
        validate_tablet(tablet)
        defaults = cls((0, tablet.kindle_max_x), (0, tablet.kindle_max_y),
                       (0, tablet.kindle_max_pressure),
                       (-tablet.kindle_max_tilt, tablet.kindle_max_tilt),
                       (-tablet.kindle_max_tilt, tablet.kindle_max_tilt))
        if reported is None:
            return defaults
        axes = {}
        for name in ("x", "y", "pressure", "tilt_x", "tilt_y"):
            bounds = reported.get(name, getattr(defaults, name))
            lo, hi = bounds
            # Tilt is signed about zero; pressure may not have a negative minimum.
            if (lo >= hi or (name.startswith("tilt_") and not lo < 0 < hi)
                    or (name == "pressure" and lo < 0)):
                bounds = getattr(defaults, name)
            axes[name] = bounds
        return cls(**axes)


def _clamp(value, lo, hi):
    return min(max(value, lo), hi)


@dataclass(frozen=True)
class Calibration:
    capabilities: DeviceCapabilities
    rotation: int
    offset_x: float
    offset_y: float
    scale: float
    width: int
    height: int
    pressure_curve: float
    pressure_floor: float
    enable_tilt: bool

    @classmethod
    def build(cls, tablet, capabilities, screen_width, screen_height, rotation=0):
        validate_tablet(tablet)
        if not (math.isfinite(screen_width) and math.isfinite(screen_height)
                and screen_width > 0 and screen_height > 0):
            raise ValueError("Screen dimensions must be positive and finite")
        if rotation not in (0, 90, 180, 270):
            raise ValueError("Unsupported rotation")
        width = capabilities.x[1] - capabilities.x[0]
        height = capabilities.y[1] - capabilities.y[0]
        if rotation in (90, 270):
            width, height = height, width
        rx, ry, rw, rh = tablet.screen_region
        region_w, region_h = rw * screen_width, rh * screen_height
        scale = min(region_w / width, region_h / height)
        ox = rx * screen_width + (region_w - width * scale) / 2
        oy = ry * screen_height + (region_h - height * scale) / 2
        return cls(capabilities, rotation, ox, oy, scale, width, height,
                   tablet.pressure_curve, tablet.pressure_floor, tablet.enable_tilt)

    def map_coords(self, x, y):
        xlo, xhi = self.capabilities.x
        ylo, yhi = self.capabilities.y
        x, y = _clamp(x, xlo, xhi) - xlo, _clamp(y, ylo, yhi) - ylo
        if self.rotation == 90:
            x, y = y, (xhi - xlo) - x
        elif self.rotation == 180:
            x, y = (xhi - xlo) - x, (yhi - ylo) - y
        elif self.rotation == 270:
            x, y = (yhi - ylo) - y, x
        return self.offset_x + x * self.scale, self.offset_y + y * self.scale

    def map_pressure(self, raw, touching=False):
        lo, hi = self.capabilities.pressure
        normalized = (_clamp(raw, lo, hi) - lo) / (hi - lo)
        pressure = math.pow(normalized, self.pressure_curve)
        return max(pressure, self.pressure_floor) if touching else pressure

    def map_tilt(self, raw, axis="x"):
        lo, hi = self.capabilities.tilt_x if axis == "x" else self.capabilities.tilt_y
        return _clamp(raw / (hi if raw >= 0 else -lo), -1.0, 1.0)

    def map_tilt_pair(self, x, y):
        if not self.enable_tilt:
            return 0.0, 0.0
        x, y = self.map_tilt(x, "x"), self.map_tilt(y, "y")
        # Same linear transform as the position mapping; no translation for vectors.
        if self.rotation == 90:
            return y, -x
        if self.rotation == 180:
            return -x, -y
        if self.rotation == 270:
            return -y, x
        return x, y
