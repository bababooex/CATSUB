"""Capture pipeline: configure the CC1101, sample GDO0, cut the signal into frames.

`recraw` is gone on purpose. One `rxraw <step_us>` window for a fixed number of
seconds is all we need: the firmware streams one bit per sample and the frame
boundaries are found afterwards by `parse.split_frames`. That makes a capture a
plain time window (no trigger to miss), so a weak or late fob press can still be
saved, re-inspected or retried instead of being thrown away.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

try:  # package import (python -m catsub.cli)
    from . import parse, presets
except ImportError:  # flat import (python catsub/cli.py)
    import parse  # type: ignore
    import presets  # type: ignore


@dataclass
class Capture:
    """Everything produced by one rxraw window."""
    runs: list
    frames: List[list]
    hex_text: str
    step_us: int
    seconds: float
    report: dict = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        """True when at least one frame contains a HIGH run (a real signal)."""
        return any(any(level for level, _ in frame) for frame in self.frames)


def configure_rx(radio, freq_mhz: float, preset_key: str) -> None:
    """Tune the radio for reception with the given preset."""
    preset = presets.PRESETS.get(preset_key) or presets.PRESETS[presets.DEFAULT_OOK_PRESET]
    radio.cmd(f"setmhz {freq_mhz:g}", idle=0.2)
    radio.cmd(f"setmodulation {preset['mod']}", idle=0.2)
    if preset["dev_khz"] is not None:
        radio.cmd(f"setdeviation {preset['dev_khz']:g}", idle=0.2)
    if preset.get("rxbw_khz"):
        radio.cmd(f"setrxbw {preset['rxbw_khz']:g}", idle=0.2)


def configure_tx(radio, freq_mhz: float, preset_key: str) -> None:
    """Same tuning, but the transmit step is done by the caller (playraw)."""
    configure_rx(radio, freq_mhz, preset_key)


# Lines the firmware echoes back that are not sample data.
_ECHO_HINTS = ("rxraw", "showraw", "complete", "ok", "error", "unknown")


def hex_payload(text: str) -> str:
    """Keep only the hex sample lines of an rxraw/showraw answer.

    The first lines of the answer echo the command (`rxraw 70`) and the firmware
    prints status words; those contain characters that are valid hex digits
    (`70`, `ee`, `c0`), so they must be dropped before decoding.
    """
    kept: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip().strip(">").strip()
        if not line:
            continue
        low = line.lower()
        if any(hint in low for hint in _ECHO_HINTS):
            continue
        kept.append(line)
    return "\n".join(kept)


def capture(radio, cfg, seconds: float, step_us: Optional[int] = None) -> Capture:
    """One rxraw time window -> runs -> frames -> report."""
    step = int(step_us if step_us is not None else cfg.rxraw_step_us)
    configure_rx(radio, cfg.freq_mhz, cfg.preset)
    text = radio.read_rxraw_for(step, seconds)
    payload = hex_payload(text)
    runs = parse.hex_to_runs(payload)
    frames = parse.split_frames(runs)
    return Capture(
        runs=runs,
        frames=frames,
        hex_text=payload,
        step_us=step,
        seconds=seconds,
        report=parse.capture_report(runs, cfg.buffer_bytes),
    )
