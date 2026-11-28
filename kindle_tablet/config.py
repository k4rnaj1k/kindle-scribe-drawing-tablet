from __future__ import annotations

"""Configuration for kindle-tablet."""

from dataclasses import asdict, dataclass, field
import json
import logging
import math
import os
from pathlib import Path
import tempfile

log = logging.getLogger("kindle_tablet")
CONFIG_PATH = Path.home() / ".config" / "kindle-tablet" / "config.json"


@dataclass
class KindleConfig:
    host: str = "192.168.1.100"
    port: int = 2222
    username: str = "root"
    password: str = ""
    key_path: str = ""
    # TCP streaming port (used when running tablet-server on Kindle)
    stream_port: int = 8234


@dataclass
class TabletConfig:
    # Fallback digitizer limits; discovered ranges are session-local.
    kindle_max_x: int = 15725
    kindle_max_y: int = 20966
    kindle_max_pressure: int = 4095
    kindle_max_tilt: int = 90
    # Host screen area to map to (0.0 - 1.0 = full screen)
    screen_region: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    # Pressure curve: 1.0 = linear, <1 = softer, >1 = firmer
    pressure_curve: float = 0.7
    # Minimum pressure when pen is touching (prevents Krita ignoring light strokes)
    pressure_floor: float = 0.05
    # Whether to map tilt
    enable_tilt: bool = True


@dataclass
class Config:
    kindle: KindleConfig = field(default_factory=KindleConfig)
    tablet: TabletConfig = field(default_factory=TabletConfig)
    # Connection mode: "ssh" (simple) or "tcp" (lower latency, needs server on kindle)
    mode: str = "ssh"
    # Event device paths on the Kindle (auto-detected if empty)
    pen_device: str = ""



def _finite(value, name):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return value


def validate_tablet(tablet: TabletConfig) -> None:
    """Validate the documented calibration settings before using or saving them."""
    for name in ("kindle_max_x", "kindle_max_y", "kindle_max_pressure", "kindle_max_tilt"):
        value = getattr(tablet, name)
        if type(value) is not int or value <= 0:
            raise ValueError(f"{name} must be a positive integer")
    if _finite(tablet.pressure_curve, "pressure_curve") <= 0:
        raise ValueError("pressure_curve must be positive")
    if not 0 <= _finite(tablet.pressure_floor, "pressure_floor") <= 1:
        raise ValueError("pressure_floor must be between 0 and 1")
    if type(tablet.enable_tilt) is not bool:
        raise ValueError("enable_tilt must be a boolean")
    region = tablet.screen_region
    if not isinstance(region, (list, tuple)) or len(region) != 4:
        raise ValueError("screen_region must contain x, y, width, height")
    x, y, w, h = (_finite(v, "screen_region") for v in region)
    if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > 1 or y + h > 1:
        raise ValueError("screen_region must be a positive rectangle within the screen")


def load_config(path: Path) -> Config:
    """Load the existing JSON format; omitted fields retain their defaults."""
    if not path.exists():
        log.info("No config file found at %s, using defaults.", path)
        return Config()
    with path.open() as f:
        data = json.load(f)
    cfg = Config(kindle=KindleConfig(**data.get("kindle", {})),
                 tablet=TabletConfig(**data.get("tablet", {})),
                 mode=data.get("mode", "ssh"), pen_device=data.get("pen_device", ""))
    validate_tablet(cfg.tablet)
    cfg.tablet.screen_region = tuple(cfg.tablet.screen_region)
    return cfg


def save_config(cfg: Config, path: Path) -> None:
    """Serialize every declared setting, replacing the file only after writing it."""
    validate_tablet(cfg.tablet)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as f:
            temporary = Path(f.name)
            json.dump(asdict(cfg), f, indent=2, allow_nan=False)
            f.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    log.info("Config saved to %s", path)
