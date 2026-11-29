"""CATSUB configuration - hardware/firmware constants persisted to JSON.

Values you may need to verify/tune on your Arduino are at the top. The config
is stored next to the package in `catsub.json` so it survives restarts; old
(Czech-era) key names are still read so an existing file keeps working.
"""

from __future__ import annotations

import json
import os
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
    # Sampling step handed to the firmware `rxraw` command (us). Always a
    # whole number: it goes over serial as the literal argument to `rxraw`/
    # `recraw`, which the sketch parses with atoi() - int here on purpose, so
    # ask_int's default (str(70) == "70") round-trips through int() cleanly.
    # (A float here, e.g. 70.0, used to make ask_int reject its own
    # pre-filled default: int("70.0") raises, even though 70.0 is whole.)
    rxraw_step_us: int = 70
    # Firmware sampling overhead: effective step = rxraw_step_us + overhead_us.
    # Float on purpose: a calibrated value is rarely a whole number (e.g.
    # 6.43) and this one is never sent to the firmware, only added in here.
    overhead_us: float = 12.0
    # Step used when transmitting with playraw (us). Same atoi() constraint
    # as rxraw_step_us above - keep this an int too.
    playraw_step_us: int = 70
    # Apply denoise_runs() to every frame before showing/exporting it. Off by
    # default: turn it on (Settings) once you have compared a capture with and
    # without it and are happy with `denoise_min_samples` for your signal.
    denoise_enabled: bool = False
    # Runs shorter than this many samples count as a noise spike (denoise_runs).
    denoise_min_samples: int = 2
    # Max bytes per addraw command (BUF_LENGTH 128 in the sketch).
    addraw_max_bytes: int = 60
    # RECORDINGBUFFERSIZE of the sketch, in bytes.
    buffer_bytes: int = 1024
    # A LOW run this long (in samples) separates two transmissions.
    min_gap_samples: int = 400
    # Countdown shown before rxraw starts, so the fob is already keyed.
    press_lead_s: float = 3.0
    # UI backend: auto | whiptail | curses | plain (see ui.py).
    ui: str = "auto"
    kat_path: str = "kat"
    work_dir: str = str(Path.home() / "catsub-captures")

    @property
    def effective_step_us(self) -> float:
        """Step the samples really represent: rxraw step plus firmware overhead."""
        return float(self.rxraw_step_us + self.overhead_us)

    @property
    def freq_hz(self) -> int:
        return int(round(self.freq_mhz * 1e6))


# Field names of the dataclass, computed once (fields() is not free).
KNOWN_KEYS = frozenset(field.name for field in fields(Config))


def load(path: Optional[Path] = None) -> Config:
    """Read the JSON config (missing file or bad values fall back to defaults)."""
    cfg = Config()
    p = Path(path) if path else CONFIG_PATH
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError:
        return cfg
    try:
        data: Dict[str, Any] = json.loads(raw)
    except ValueError:
        return cfg
    if not isinstance(data, dict):
        return cfg

    for old, new in LEGACY_KEYS.items():
        if old in data and new not in data:
            data[new] = data[old]

    for key, value in data.items():
        if key not in KNOWN_KEYS:
            continue
        # The type of the *default* decides how the JSON value is coerced.
        current = getattr(cfg, key)
        try:
            if isinstance(current, bool):
                # bool is an int subclass, so this must come before the int
                # branch - otherwise a bool field is silently skipped and
                # always resets to the dataclass default on every load.
                if isinstance(value, str):
                    setattr(cfg, key, value.strip().lower() in ("1", "true", "yes", "on"))
                else:
                    setattr(cfg, key, bool(value))
            elif isinstance(current, int):
                setattr(cfg, key, int(value))
            elif isinstance(current, float):
                setattr(cfg, key, float(value))
            else:
                setattr(cfg, key, str(value))
        except (TypeError, ValueError):
            pass
    return cfg


def save(cfg: Config, path: Optional[Path] = None) -> Path:
    """Write the config as UTF-8 JSON; returns the path written.

    Written to a temporary file and renamed over the old one, so an interrupted
    write (phone sleeping, Termux killed) cannot leave a truncated config that
    would reset every setting on the next start.
    """
    p = Path(path) if path else CONFIG_PATH
    payload = json.dumps(asdict(cfg), indent=2, ensure_ascii=False) + "\n"
    tmp = p.with_name(p.name + ".tmp")
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        # Read-only directory or odd filesystem: fall back to a direct write.
        p.write_text(payload, encoding="utf-8")
        try:
            tmp.unlink()
        except OSError:
            pass
    return p
