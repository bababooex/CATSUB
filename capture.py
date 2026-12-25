"""Capture pipeline: configure the CC1101, sample GDO0, cut the signal into frames.

The main path is `rxraw <step_us>`: one time window for a fixed number of
seconds, no trigger to miss. The firmware streams one bit per sample and the
frame boundaries are found afterwards by `parse.split_frames`, so a weak or
late fob press can still be saved, re-inspected or retried instead of being
thrown away. `recraw` (a single triggered capture, `capture_recraw_with_retry`
below) is kept as an alternative for when a time window is impractical (e.g.
a capture long enough to wait out noise) - see cmd_capture_recraw in cli.py.

Two things this module guarantees for the UI:
  - `configure_rx` applies `setmhz` **last**, because the modulation/deviation/
    bandwidth commands reload the CC1101 configuration in the firmware and
    would undo an earlier frequency setting,
  - `capture(..., on_start=...)` reports the exact instant `rxraw` goes out, so
    the "hold the fob NOW" cue is synchronised with the recording instead of
    being a guess made before the port was even opened.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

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
    freq_mhz: float = 0.0
    preset: str = ""
    started_at: float = 0.0

    @property
    def usable(self) -> bool:
        """True when at least one frame contains a HIGH run (a real signal)."""
        return any(any(level for level, _ in frame) for frame in self.frames)


def configure_rx(radio, freq_mhz: float, preset_key: str,
                 idle: float = 0.15) -> None:
    """Tune the radio for reception with the given preset.

    Order matters: every `set*` command below the frequency reloads the chip
    configuration in the cc1101-tool sketch, so the carrier is set last (and
    `set_frequency` is also called again right before transmitting).
    """
    preset = presets.preset_spec(preset_key)
    radio.cmd(f"setmodulation {preset['mod']}", idle=idle)
    if preset["dev_khz"] is not None:
        radio.cmd(f"setdeviation {preset['dev_khz']:g}", idle=idle)
    if preset.get("rxbw_khz"):
        radio.cmd(f"setrxbw {preset['rxbw_khz']:g}", idle=idle)
    set_mhz = getattr(radio, "set_frequency", None)
    if callable(set_mhz):
        try:
            set_mhz(freq_mhz, idle=idle)
        except TypeError:
            set_mhz(freq_mhz)
    else:  # duck-typed radio in tests
        radio.cmd(f"setmhz {freq_mhz:g}", idle=idle)


def configure_tx(radio, freq_mhz: float, preset_key: str) -> None:
    """Same tuning, but the transmit step is done by the caller (playraw)."""
    configure_rx(radio, freq_mhz, preset_key)


# Lines the firmware echoes back that are not sample data.
_ECHO_HINTS = ("rxraw", "showraw", "complete", "ok", "error", "unknown")
# A real hex dump line contains only hex digits and separators (spaces/commas/
# colons/dashes) - never English status words or boot banners like
# "CC1101 initialized." whose embedded hex-letter substrings ("CC1101", "ed")
# would otherwise be parsed as ~20 fake samples / ~11 runs.
_HEX_LINE_RE = re.compile(r"^[0-9A-Fa-f\s,:-]+$")
_HAS_HEX_BYTE_RE = re.compile(r"[0-9A-Fa-f]{2}")


def hex_payload(text: str) -> str:
    """Keep only the hex sample lines of an rxraw/showraw answer.

    The first lines of the answer echo the command (`rxraw 70`) and the firmware
    prints status words or boot banners; those contain characters that are valid
    hex digits (`70`, `ee`, `c0`, `CC1101`), so any line with non-hex letters or
    status hints must be dropped before decoding.
    """
    kept: List[str] = []
    append = kept.append
    for raw_line in text.splitlines():
        line = raw_line.strip().strip(">").strip()
        if not line:
            continue
        if not _HEX_LINE_RE.match(line) or not _HAS_HEX_BYTE_RE.search(line):
            continue
        if any(map(line.lower().__contains__, _ECHO_HINTS)):
            continue
        append(line)
    return "\n".join(kept)


def _looks_like_signal(frames: List[list], min_runs: int = 10) -> bool:
    """Heuristic for "is this worth keeping, or was it a false trigger":
    a real transmission has tens to hundreds of runs (every protocol we have
    actually decoded this session - VAG, CAME, Princeton - cleared this by a
    wide margin); a `recraw` that fired on a single noise sample instead of
    a real press leaves the rest of its fixed buffer silent, so the busiest
    frame it finds has only a handful of runs."""
    return any(len(frame) >= min_runs for frame in frames)


def capture_recraw_with_retry(
    radio, cfg, max_attempts: int = 3, step_us: Optional[int] = None,
    freq_mhz: Optional[float] = None, preset: Optional[str] = None,
    min_gap_samples: Optional[int] = None,
    trigger_timeout: float = 30.0,
    on_attempt: Optional[Callable[[int, int], None]] = None,
) -> Capture:
    """Alternative to the main rxraw capture above: `recraw` (a single
    fixed-length buffer, triggered on the first HIGH sample on GDO0) with an
    automatic retry when the result looks like a false trigger rather than
    a real press.

    `recraw`'s own trigger still has no debounce (a single noise sample
    starts it) - nothing here changes that firmware behaviour; this adds a
    host-side safety net (retry on a bad-looking result) around it.
    `on_attempt(attempt, max_attempts)` is called before each try.
    """
    step = int(step_us if step_us is not None else cfg.step_for())
    freq = float(freq_mhz if freq_mhz is not None else cfg.freq_mhz)
    gap = int(min_gap_samples if min_gap_samples is not None
              else getattr(cfg, "min_gap_samples", 400))
    preset_used = preset if preset is not None else cfg.preset
    configure_rx(radio, freq, preset_used)

    last: Optional[Capture] = None
    for attempt in range(1, max(1, max_attempts) + 1):
        if on_attempt is not None:
            on_attempt(attempt, max_attempts)
        radio.cmd("flush", idle=0.15)
        # Blocks until a real trigger (or trigger_timeout) - see
        # cmd_until_marker's docstring for why this cannot use cmd()/idle.
        radio.cmd_until_marker(f"recraw {step}", "complete", timeout=trigger_timeout)
        text = radio.cmd("showraw", idle=0.3)
        payload = hex_payload(text)
        runs = parse.hex_to_runs(payload)
        frames = parse.split_frames(runs, gap)
        report = parse.capture_report(runs, cfg.buffer_bytes)
        last = Capture(
            runs=runs, frames=frames, hex_text=payload, step_us=step,
            seconds=0.0, report=report, freq_mhz=freq, preset=preset_used,
            started_at=time.monotonic(),
        )
        if _looks_like_signal(frames):
            return last
    return last  # exhausted: return the last attempt anyway, caller decides


def capture(radio, cfg, seconds: float, step_us: Optional[int] = None,
            freq_mhz: Optional[float] = None, preset: Optional[str] = None,
            min_gap_samples: Optional[int] = None,
            on_start: Optional[Callable[[float], None]] = None) -> Capture:
    """One rxraw time window -> runs -> frames -> report.

    `on_start` is called as soon as the rxraw command has been written, which is
    the only honest moment to tell the operator "hold the fob now".
    """
    step = int(step_us if step_us is not None else cfg.step_for())
    freq = float(freq_mhz if freq_mhz is not None else cfg.freq_mhz)
    gap = int(min_gap_samples if min_gap_samples is not None
              else getattr(cfg, "min_gap_samples", 400))
    preset_used = preset if preset is not None else cfg.preset
    configure_rx(radio, freq, preset_used)
    # Same buffer as recraw/addraw-playraw (see module docstring) - clear
    # whatever is left over from the previous capture/transmission before
    # starting a fresh window, or its tail can bleed into this one.
    radio.cmd("flush", idle=0.15)
    started = [0.0]

    def _mark(_start: float) -> None:
        started[0] = time.monotonic()
        if on_start is not None:
            on_start(started[0])

    try:
        text = radio.read_rxraw_for(step, seconds, on_start=_mark)
    except TypeError:  # older/duck-typed radio without the callback
        text = radio.read_rxraw_for(step, seconds)
    payload = hex_payload(text)
    runs = parse.hex_to_runs(payload)
    frames = parse.split_frames(runs, gap)
    return Capture(
        runs=runs,
        frames=frames,
        hex_text=payload,
        step_us=step,
        seconds=seconds,
        report=parse.capture_report(runs, cfg.buffer_bytes),
        freq_mhz=freq,
        preset=preset_used,
        started_at=started[0],
    )
