"""CATSUB core: pure functions, no hardware, fully testable offline.

Translates between three worlds:
  - the hex dump from the CC1101 (`showraw` / `rxraw` of the cc1101-tool firmware),
  - pulses = list of (level, duration in us) = the shared intermediate form,
  - the Flipper `.sub` RAW format that KAT reads.

Standard library only, so everything runs anywhere (Termux, PC) without an
Arduino attached and without pyserial.

Conventions (verified against the KAT sources and the cc1101-tool sketch):
  - rxraw stores GDO0 samples MSB-first (loop j=7..0), so the first sample is
    the most significant bit of the first byte.
  - In `.sub` RAW_Data a positive value is HIGH, a negative one is LOW and
    |value| is the duration in us (src/export/flipper.rs::parse_sub).
  - playraw skips the byte at index 0, hence one filler byte in front of data.
  - Bits for addraw are packed MSB-first as well.
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

# Pulse: (True = HIGH / carrier on, False = LOW, duration in us).
Pulse = Tuple[bool, int]
# Run: (level, number of samples) - independent of the sampling step.
Run = Tuple[bool, int]


# ------------------------------ hex -> samples ------------------------------

def _iter_bytes(hex_str: str):
    """Yield bytes from a `showraw`-style dump.

    Handles space separated bytes ("AB CD"), commas and one long string
    ("ABCD..."). Tokens with an odd length (damaged dump) are skipped so a
    single bad character cannot shift the whole rest.
    """
    for tok in re.split(r"[^0-9A-Fa-f]+", hex_str):
        if not tok or len(tok) % 2 == 1:
            continue
        for i in range(0, len(tok), 2):
            yield int(tok[i:i + 2], 16)


def hex_to_runs(hex_str: str) -> List[Run]:
    """Hex dump -> list of runs (level, sample count), MSB-first.

    Runs are deliberately time-free: resolution tuning and calibration are
    built on them (see capture_report / effective_step_us).
    """
    runs: List[Run] = []
    for byte in _iter_bytes(hex_str):
        for k in range(7, -1, -1):  # MSB-first: bit 7 is the oldest sample
            level = bool((byte >> k) & 1)
            if runs and runs[-1][0] == level:
                runs[-1] = (level, runs[-1][1] + 1)
            else:
                runs.append((level, 1))
    return runs


def runs_to_pulses(runs: List[Run], step_us: float) -> List[Pulse]:
    """Runs x effective step -> pulses in us (rounded to whole us)."""
    return [(level, int(round(count * step_us))) for level, count in runs]


def hex_to_pulses(hex_str: str, step_us: float) -> List[Pulse]:
    """Shortcut: hex -> pulses for a given effective sampling step."""
    return runs_to_pulses(hex_to_runs(hex_str), step_us)


def split_frames(runs: List[Run], min_gap_samples: int = 400) -> List[List[Run]]:
    """Split one long run stream (e.g. from `rxraw`, several presses in a row)
    into individual frames: a boundary is a LOW run at least `min_gap_samples`
    long (silence between transmissions). Short LOW gaps inside a frame (bit
    gaps) do not split. Empty / fully silent slices are dropped.

    The default of 400 samples (~28 ms at ~70 us per sample) is chosen so that
    a protocol header is not mistaken for silence between repeats - e.g. CAME
    has its own leading LOW pulse of 16-76 x TE_SHORT (320 us), i.e. up to
    ~24 ms, while real silence between presses is hundreds of ms to seconds.
    """
    frames: List[List[Run]] = []
    current: List[Run] = []
    for level, count in runs:
        if not level and count >= min_gap_samples:
            if current:
                frames.append(current)
                current = []
        else:
            current.append((level, count))
    if current:
        frames.append(current)
    return frames


def frame_report(frame: List[Run], step_us: float) -> dict:
    """Summary of one frame, used to suggest a usable frame and to explain
    why a capture is bad."""
    high = [c for level, c in frame if level]
    low = [c for level, c in frame if not level]
    total = sum(c for _, c in frame)
    return {
        "runs": len(frame),
        "high_runs": len(high),
        "low_runs": len(low),
        "min_run_samples": min((c for _, c in frame), default=0),
        "max_run_samples": max((c for _, c in frame), default=0),
        "total_samples": total,
        "duration_us": int(round(total * step_us)),
        # A frame with no carrier at all is noise / a silent window.
        "silent": not high,
    }


def describe_frame(frame: List[Run], step_us: float) -> str:
    """One-line human readable description of a frame."""
    rep = frame_report(frame, step_us)
    if rep["silent"]:
        return "silent (no carrier)"
    return (f"{rep['runs']} runs, {rep['duration_us'] / 1000:.1f} ms, "
            f"shortest {rep['min_run_samples']} sample(s)")


# ------------------------------ pulses -> .sub ------------------------------

RAW_VALUES_PER_LINE = 512  # same as KAT (src/export/flipper.rs)


def pulses_to_sub(pulses: List[Pulse], freq_hz: int, preset_sub_name: str) -> str:
    """Pulses -> Flipper `.sub` RAW text that KAT can load.

    `preset_sub_name` is the full preset string (e.g.
    "FuriHalSubGhzPresetOok650Async") - it decides whether KAT runs AM or FM
    decoders (src/app/files.rs).
    """
    values = [dur if level else -dur for level, dur in pulses]
    lines = [
        "Filetype: Flipper SubGhz RAW File",
        "Version: 1",
        f"Frequency: {freq_hz}",
        f"Preset: {preset_sub_name}",
        "Protocol: RAW",
    ]
    for i in range(0, len(values), RAW_VALUES_PER_LINE):
        chunk = values[i:i + RAW_VALUES_PER_LINE]
        lines.append("RAW_Data: " + " ".join(str(v) for v in chunk))
    return "\n".join(lines) + "\n"


def sub_to_pulses(text: str) -> Tuple[int, Optional[str], List[Pulse]]:
    """`.sub` text -> (frequency Hz, preset name or None, pulses).

    Lenient like the KAT parser: a missing Frequency means 433.92 MHz, a
    missing Preset means None, commas inside RAW_Data are tolerated.
    """
    freq_hz = 433_920_000
    preset: Optional[str] = None
    raw: List[int] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Frequency:"):
            try:
                freq_hz = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith("Preset:"):
            preset = line.split(":", 1)[1].strip() or None
        elif line.startswith("RAW_Data:"):
            body = line.split(":", 1)[1].strip()
            for word in re.split(r"[\s,]+", body):
                if word:
                    try:
                        raw.append(int(word))
                    except ValueError:
                        pass
    pulses = [(v >= 0, abs(v)) for v in raw]
    return freq_hz, preset, pulses


# ------------------------------ pulses -> TX -------------------------------

def pulses_to_bits(pulses: List[Pulse], step_us: float) -> List[int]:
    """Pulses -> bitstream for transmission: each pulse becomes
    round(duration / step) bits of its level (at least 1), 1 = HIGH, 0 = LOW."""
    bits: List[int] = []
    for level, dur in pulses:
        n = max(1, int(round(dur / step_us)))
        bits.extend([1 if level else 0] * n)
    return bits


def bits_to_bytes(bits: List[int]) -> List[int]:
    """Pack bits MSB-first into bytes; pad the last byte with zeros (LOW)."""
    out: List[int] = []
    for i in range(0, len(bits), 8):
        chunk = bits[i:i + 8]
        value = 0
        for k, bit in enumerate(chunk):
            if bit:
                value |= 1 << (7 - k)  # MSB-first
        out.append(value)
    return out


def build_tx_bytes(bits: List[int], filler_bytes: int = 1) -> List[int]:
    """Bytes for the CC1101 buffer: `filler_bytes` filler bytes in front,
    because playraw skips the byte at index 0."""
    return [0x00] * filler_bytes + bits_to_bytes(bits)


def bytes_to_addraw_chunks(tx_bytes: List[int], max_bytes: int = 60) -> List[str]:
    """Split TX bytes into chunks of at most `max_bytes` and return them as
    continuous hex ("AABBCC") for the `addraw` command. The 60 byte limit comes
    from BUF_LENGTH 128 in the sketch: "addraw " (7) + 120 hex chars < 128."""
    chunks: List[str] = []
    for i in range(0, len(tx_bytes), max_bytes):
        part = tx_bytes[i:i + max_bytes]
        chunks.append("".join(f"{b:02X}" for b in part))
    return chunks


# ------------------------ calibration and resolution ------------------------

def effective_step_us(short_run_samples: int, nominal_short_us: float) -> float:
    """Effective step derived from one capture of a signal that KAT decoded:
    the shortest building block of the protocol (nominal te_short in us)
    divided by the number of samples that same pulse took in the dump."""
    if short_run_samples <= 0:
        raise ValueError("short_run_samples must be > 0")
    return nominal_short_us / short_run_samples


def overhead_us(effective_step: float, rxraw_step: float) -> float:
    """Firmware behaviour: effective_step = rxraw_step + overhead."""
    return effective_step - rxraw_step


def capture_report(runs: List[Run], buffer_bytes: int) -> dict:
    """Capture summary used for adaptive resolution tuning."""
    max_samples = buffer_bytes * 8
    total = sum(c for _, c in runs)
    min_run = min((c for _, c in runs), default=0)
    return {
        "runs": len(runs),
        "total_samples": total,
        "max_samples": max_samples,
        "min_run_samples": min_run,
        # Close to the end of the buffer => the signal may have been cut off.
        "saturated": total >= max_samples - 8,
    }


def denoise_runs(runs: List[Run], min_samples: int = 2) -> List[Run]:
    """Drop very short noise spikes (runs shorter than `min_samples` samples)
    and merge the two neighbouring runs back together - with alternating levels
    they always share the level of the run before the spike. Useful on a weak
    signal where a one-sample spike splits a real pulse in half (typical
    symptom: capture_report / resolution_advice reporting a "shortest run of
    1 sample" even in an otherwise clean, long frame)."""
    out = list(runs)
    changed = True
    while changed:
        changed = False
        for i, (_, count) in enumerate(out):
            if count < min_samples and 0 < i < len(out) - 1:
                merged = out[i - 1][1] + out[i + 1][1]
                out[i - 1:i + 2] = [(out[i - 1][0], merged)]
                changed = True
                break
    return out


def resolution_advice(report: dict, min_good_samples: int = 3) -> Optional[str]:
    """English hint on how to improve the capture, or None when it looks fine."""
    if report.get("runs", 0) == 0:
        return ("No signal captured - check the frequency and preset, press the "
                "fob during the capture window and try a longer window.")
    if report.get("saturated"):
        return ("The buffer filled up, so the frame is probably cut off. Use a "
                "shorter window or a larger rxraw step (in us).")
    if report["min_run_samples"] < min_good_samples:
        return (f"The shortest run is only {report['min_run_samples']} sample(s) - "
                "the resolution is coarse. Decrease the rxraw step and press the "
                "fob again.")
    return None
