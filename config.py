"""CATSUB configuration - hardware/firmware constants persisted to JSON.

Values you may need to verify/tune on your Arduino are at the top. The config
is stored next to the package in `catsub.json` so it survives restarts; old
(Czech-era) key names are still read so an existing file keeps working.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Dict, Optional

CONFIG_PATH = Path(__file__).resolve().parent / "catsub.json"

# Old key names -> current English ones (read-only backward compatibility).
LEGACY_KEYS = {
    "serial_port": "port",
    "recraw_arg": "rxraw_step_us",
    "recraw_step": "rxraw_step_us",
    "krok": "rxraw_step_us",
    "freq": "freq_mhz",
    "frekvence": "freq_mhz",
    "preset_key": "preset",
    "rezie": "overhead_us",
    "kat": "kat_path",
    "adresar": "work_dir",
}


@dataclass
class Config:
    port: str = "/dev/ttyUSB0"
    baud: int = 115200
    freq_mhz: float = 433.92
    preset: str = "OOK650"
    # Sampling step handed to the firmware `rxraw` command (us).
    rxraw_step_us: int = 70
    # Firmware sampling overhead: effective step = rxraw_step_us + overhead_us.
    overhead_us: int = 12
    # Step used when transmitting with playraw (us).
    playraw_step_us: int = 70
    # Max bytes per addraw command (BUF_LENGTH 128 in the sketch).
    addraw_max_bytes: int = 60
    # RECORDINGBUFFERSIZE of the sketch, in bytes.
    buffer_bytes: int = 1024
    # UI backend: auto | whiptail | curses | plain (see ui.py).
    ui: str = "auto"
    kat_path: str = "kat"
    work_dir: str = str(Path.home() / "catsub-captures")

    @property
    def effective_step_us(self) -> float:
        """Step the samples really represent: rxraw step plus firmware overhead."""
        return float(self.rxraw_step_us + self.overhead_us)


def load(path: Optional[Path] = None) -> Config:
    """Read the JSON config (missing file or bad values fall back to defaults)."""
    cfg = Config()
    p = Path(path) if path else CONFIG_PATH
    if not p.exists():
        return cfg
    try:
        data: Dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(data, dict):
        return cfg

    for old, new in LEGACY_KEYS.items():
        if old in data and new not in data:
            data[new] = data[old]

    known = {f.name: f.type for f in fields(Config)}
    for key, value in data.items():
        if key not in known:
            continue
        current = getattr(cfg, key)
        try:
            if isinstance(current, int) and not isinstance(current, bool):
                setattr(cfg, key, int(value))
            elif isinstance(current, float):
                setattr(cfg, key, float(value))
            else:
                setattr(cfg, key, str(value))
        except (TypeError, ValueError):
            pass
    return cfg


def save(cfg: Config, path: Optional[Path] = None) -> Path:
    """Write the config as UTF-8 JSON; returns the path written."""
    p = Path(path) if path else CONFIG_PATH
    p.write_text(json.dumps(asdict(cfg), indent=2, ensure_ascii=False) + "\n",
                 encoding="utf-8")
    return p
