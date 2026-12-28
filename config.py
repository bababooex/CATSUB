"""CATSUB configuration - hardware/firmware constants persisted to JSON.

Values you may need to verify/tune on your Arduino are at the top. The config
is stored next to the package in `catsub.json` so it survives restarts; old
(Czech-era) key names are still read so an existing file keeps working.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, Optional

import presets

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
    # Per-modulation rxraw step, keyed "ASK" or "FSK" (see presets.mod_key), overriding
    # rxraw_step_us once a modulation has its own calibrated step (step_for/set_step below).
    # Coarser than overhead_by_preset on purpose: the step is how finely the firmware times
    # samples (ASK vs FSK demodulator output shape), not the CC1101 group delay, which is why
    # overhead needs a value per preset but the step only per modulation. rxraw_step_us remains
    # the fallback for a modulation that has not been set.
    rxraw_step_by_mod: Dict[str, int] = field(default_factory=dict)
    # Firmware sampling overhead: effective step = rxraw_step_us + overhead_us.
    # Float on purpose: a calibrated value is rarely a whole number (e.g.
    # 6.43) and this one is never sent to the firmware, only added in here.
    #
    # Also used as the TX overhead estimate for playraw (see replay.tx_plan):
    # the firmware's playraw loop is the same shape as rxraw/recraw's (same
    # delayMicroseconds(raw_arg) per bit either way), so its overhead is
    # assumed to be about the same - not independently measured, see README.
    # There is no separate playraw_step_us: replay uses a capture's own
    # tagged step when there is one (cli._read_tx_meta), else effective_step_us
    # below, the same value rxraw/recraw would use - one step setting instead
    # of two that could silently drift apart.
    overhead_us: float = 12.0
    # Per-modulation calibrated overhead, keyed "ASK" or "FSK" (see presets.mod_key),
    # overriding overhead_us once a modulation has been calibrated (see
    # overhead_for/set_overhead below). Matches rxraw_step_by_mod so switching
    # between OOK650/OOK270/OOK101 or FM476/FM238/FM12K does not require
    # recalibrating every preset individually. overhead_us remains the fallback
    # for a modulation that has not been calibrated yet.
    overhead_by_mod: Dict[str, float] = field(default_factory=dict)
    # Manual fine-tune added on top of the calibrated overhead for playraw only (see
    # replay.tx_plan) - the TX overhead is only an estimate (reusing rxraw's calibrated
    # overhead), and the two can differ for real hardware reasons (digitalWrite vs
    # digitalRead+bitWrite cost). If a replay consistently plays a bit slow/fast, nudge this
    # (positive = playraw gets a smaller raw argument, i.e. assume more TX overhead) rather
    # than touching the calibrated overhead, which rxraw/recraw also depend on. Not a
    # calibration - just a manual correction until one exists.
    tx_overhead_trim_us: float = 0.0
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
    # A LOW run this long (in samples) separates two transmissions (~50 ms at ~58 us
    # step, safely above 11-35 ms inter-repeat headers used by CAME/Ansonic/automotive).
    min_gap_samples: int = 900
    # Countdown shown before rxraw starts, so the fob is already keyed.
    press_lead_s: float = 3.0
    # A pause here (recraw_min_runs guard, recraw_settle_s) was tried and
    # removed while chasing the first-capture-of-a-session "only ~11 samples"
    # bug - it was never a reaction-time race, so a guard/delay here couldn't
    # have fixed it. The "flush" calls added at the time (capture_recraw_with_
    # retry, transmit()) only zero the firmware's RAM buffer, which rxraw/
    # recraw overwrite in full anyway - the real cause was the Arduino's own
    # DTR-reset reboot racing the first command sent after opening the serial
    # port (see Radio.open()/_wait_for_boot_banner in serialio.py).
    # UI backend: auto | whiptail | curses | plain (see ui.py).
    ui: str = "auto"
    kat_path: str = "kat"
    work_dir: str = str(Path.home() / "catsub-captures")
    # Live Read soft-squelch threshold per modulation (ASK default OFF=0.0, FSK default 3.0).
    squelch_by_mod: Dict[str, float] = field(default_factory=lambda: {"ASK": 0.0, "FSK": 3.0})
    # Live Read max capture window in seconds (1..5, default 2) per modulation.
    window_s_by_mod: Dict[str, int] = field(default_factory=lambda: {"ASK": 2, "FSK": 2})
    # Remembered Termux USB-UART bridge chip (cp210x | ch340 | ft232r) for --quick/--live.
    termux_chip: str = ""

    def overhead_for(self, preset: Optional[str] = None) -> float:
        """Calibrated overhead for `preset`'s modulation (default: the current
        preset), falling back to overhead_us when not yet calibrated."""
        return self.overhead_by_mod.get(
            presets.mod_key(preset if preset is not None else self.preset), self.overhead_us)

    def set_overhead(self, value: float, preset: Optional[str] = None) -> None:
        """Store a calibrated overhead for `preset`'s modulation (ASK or FSK)."""
        self.overhead_by_mod[presets.mod_key(preset if preset is not None else self.preset)] = float(value)

    def step_for(self, preset: Optional[str] = None) -> int:
        """Calibrated rxraw step for `preset`'s modulation (default: the current preset),
        falling back to rxraw_step_us for a modulation that has not been calibrated."""
        return self.rxraw_step_by_mod.get(
            presets.mod_key(preset if preset is not None else self.preset), self.rxraw_step_us)

    def set_step(self, value: int, preset: Optional[str] = None) -> None:
        """Store a calibrated rxraw step for `preset`'s modulation (default: the current one)."""
        self.rxraw_step_by_mod[presets.mod_key(preset if preset is not None else self.preset)] = int(value)

    def squelch_for(self, preset: Optional[str] = None) -> float:
        """Live Read soft-squelch threshold for `preset`'s modulation (ASK default 0.0, FSK default 3.0)."""
        mod = presets.mod_key(preset if preset is not None else self.preset)
        default = 3.0 if mod == "FSK" else 0.0
        return float(self.squelch_by_mod.get(mod, default))

    def set_squelch(self, value: float, preset: Optional[str] = None) -> None:
        """Store Live Read soft-squelch threshold for `preset`'s modulation."""
        mod = presets.mod_key(preset if preset is not None else self.preset)
        self.squelch_by_mod[mod] = round(max(0.0, min(6.0, float(value))), 1)

    def window_s_for(self, preset: Optional[str] = None) -> int:
        """Live Read max capture window (1..5 s, default 2) for `preset`'s modulation."""
        mod = presets.mod_key(preset if preset is not None else self.preset)
        val = int(self.window_s_by_mod.get(mod, 2))
        return max(1, min(5, val))

    def set_window_s(self, value: int, preset: Optional[str] = None) -> None:
        """Store Live Read max capture window (1..5 s) for `preset`'s modulation."""
        mod = presets.mod_key(preset if preset is not None else self.preset)
        self.window_s_by_mod[mod] = max(1, min(5, int(value)))

    @property
    def effective_step_us(self) -> float:
        """Step the samples really represent: this modulation's rxraw step (see
        step_for) plus its calibrated overhead (see overhead_for)."""
        return float(self.step_for() + self.overhead_for())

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

    # Migrate legacy per-preset overhead_by_preset -> per-modulation overhead_by_mod.
    if "overhead_by_preset" in data and isinstance(data["overhead_by_preset"], dict):
        migrated: Dict[str, float] = {}
        for pkey, pval in data["overhead_by_preset"].items():
            try:
                fval = float(pval)
            except (TypeError, ValueError):
                continue
            mkey = presets.mod_key(str(pkey))
            # Prefer a non-zero calibrated entry if multiple presets share a modulation.
            if mkey not in migrated or (migrated[mkey] == 0.0 and fval != 0.0):
                migrated[mkey] = fval
        if migrated:
            existing = data.get("overhead_by_mod")
            if isinstance(existing, dict):
                merged = dict(migrated)
                merged.update(existing)
                data["overhead_by_mod"] = merged
            else:
                data["overhead_by_mod"] = migrated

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
            elif isinstance(current, dict):
                if isinstance(value, dict):
                    # rxraw_step_by_mod and window_s_by_mod hold integers;
                    # overhead_by_mod and squelch_by_mod hold floats.
                    elem = int if key in ("rxraw_step_by_mod", "window_s_by_mod") else float
                    merged = dict(current)
                    merged.update({str(k): elem(v) for k, v in value.items()})
                    setattr(cfg, key, merged)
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
