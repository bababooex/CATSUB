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

Performance notes (v0.2):
  - hex -> runs walks *byte segments* from a 256-entry lookup table instead of
    testing all 8 bits one by one (8x fewer Python-level operations).
  - aggregates over runs/frames use map(itemgetter(...)) + built-in min/sum/max,
    which run in C.
  - bit packing is a single int(binary_string, 2).to_bytes() instead of a
    per-bit shift loop.
  - RAW_Data parsing is one map(int, ...) per line, with the old per-word loop
    kept only as a fallback for damaged files.
"""

from __future__ import annotations

import re
from operator import itemgetter
from typing import Dict, List, Optional, Tuple

# Pulse: (True = HIGH / carrier on, False = LOW, duration in us).
Pulse = Tuple[bool, int]
# Run: (level, number of samples) - independent of the sampling step.
Run = Tuple[bool, int]

# Precompiled once instead of re-splitting with a fresh pattern per call.
_HEX_TOKEN_RE = re.compile(r"[^0-9A-Fa-f]+")
_RAW_SPLIT_RE = re.compile(r"[\s,]+")

_FIRST = itemgetter(0)   # level   of a run
_SECOND = itemgetter(1)  # samples of a run

# Default carrier when a .sub file does not say (same as the KAT parser).
DEFAULT_FREQ_HZ = 433_920_000

# ---------------------------------------------------------------------------
# byte -> alternating segments lookup table
#
# _BYTE_SEGMENTS[0xA5] == ((1, 1), (0, 1), (1, 2), (0, 1), (1, 1), (0, 1)) for
# the bit pattern 1010 0101 read MSB-first. Built once at import (~0.2 ms) and
# reused for every capture, which removes the inner `for k in range(7, -1, -1)`
# bit loop from the hot path.
# ---------------------------------------------------------------------------


def _byte_segments(value: int) -> Tuple[Tuple[int, int], ...]:
    segments = []
    level = (value >> 7) & 1
    count = 1
    for shift in range(6, -1, -1):
        bit = (value >> shift) & 1
        if bit == level:
            count += 1
        else:
            segments.append((level, count))
            level = bit
            count = 1
    segments.append((level, count))
    return tuple(segments)


_BYTE_SEGMENTS = tuple(_byte_segments(value) for value in range(256))


# ------------------------------ hex -> samples ------------------------------


def hex_to_bytes(hex_str: str) -> bytes:
    """Hex dump -> bytes, tolerating spaces, commas, dashes and line wraps.

    Tokens with an odd length (damaged dump) are skipped, so a single bad
    character cannot shift the whole rest of the recording.
    """
    tokens = [token for token in _HEX_TOKEN_RE.split(hex_str) if token]
    if not tokens:
        return b""
    # Fast path: every token is whole bytes -> one C-level decode of one string.
    if all(not len(token) & 1 for token in tokens):
        return bytes.fromhex("".join(tokens))
    even = [token for token in tokens if not len(token) & 1]
    return bytes.fromhex("".join(even)) if even else b""


def _iter_bytes(hex_str: str):
    """Yield bytes from a `showraw`-style dump (kept for backwards compat)."""
    yield from hex_to_bytes(hex_str)


def hex_to_runs(hex_str: str) -> List[Run]:
    """Hex dump -> list of runs (level, sample count), MSB-first.

    Runs are deliberately time-free: resolution tuning and calibration are
    built on them (see capture_report / effective_step_us).
    """
    runs: List[Run] = []
    append = runs.append
    segments = _BYTE_SEGMENTS
    last_bit = -1          # -1 = "nothing seen yet", 0/1 afterwards
    last_count = 0
    for byte in hex_to_bytes(hex_str):
        for bit, count in segments[byte]:
            if bit == last_bit:
                last_count += count
            else:
                if last_count:
                    append((last_bit == 1, last_count))
                last_bit = bit
                last_count = count
    if last_count:
        append((last_bit == 1, last_count))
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
    gaps) do not split.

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


_EMPTY_REPORT = {
    "runs": 0,
    "high_runs": 0,
    "low_runs": 0,
    "min_run_samples": 0,
    "max_run_samples": 0,
    "total_samples": 0,
    "duration_us": 0,
    "silent": True,
}


def frame_report(frame: List[Run], step_us: float) -> dict:
    """Summary of one frame, used to suggest a usable frame and to explain
    why a capture is bad.  All aggregates run in C via map()/min()/sum().
    """
    if not frame:
        return dict(_EMPTY_REPORT)
    counts = list(map(_SECOND, frame))
    # levels are bools, so sum() of the level column counts the HIGH runs
    high_runs = sum(map(_FIRST, frame))
    total = sum(counts)
    return {
        "runs": len(frame),
        "high_runs": high_runs,
        "low_runs": len(frame) - high_runs,
        "min_run_samples": min(counts),
        "max_run_samples": max(counts),
        "total_samples": total,
        "duration_us": int(round(total * step_us)),
        # A frame with no carrier at all is noise / a silent window.
        "silent": high_runs == 0,
    }


def describe_frame_report(report: dict) -> str:
    """One-line human readable description of an already-computed report
    (frame_report()'s output) - for callers that have it, so they are not
    forced to recompute it from the frame just to get this text."""
    if report["silent"]:
        return "silent (no carrier)"
    return (f"{report['runs']} runs, {report['duration_us'] / 1000:.1f} ms, "
            f"shortest {report['min_run_samples']} sample(s)")


def describe_frame(frame: List[Run], step_us: float) -> str:
    """One-line human readable description of a frame."""
    return describe_frame_report(frame_report(frame, step_us))


# ------------------------- the "which frame?" catalogue ----------------------

# Suffix used to point at the repeats of one transmission.
REPEAT_MARK = "  <- most frequent length (likely a pure repetition)"


def _plural(count: int) -> str:
    return "sample" if count == 1 else "samples"


def format_frame_line(index: int, report: dict, width: int = 1,
                      repeated: bool = False) -> str:
    """`  3) 267 runs, 2385 samples (~170.3 ms), shortest run 1 sample`."""
    if report["silent"]:
        body = "silent (no carrier)"
    else:
        total = report["total_samples"]
        runs = report["runs"]
        body = (f"{runs} {'run' if runs == 1 else 'runs'}, "
                f"{total} {_plural(total)} "
                f"(~{report['duration_us'] / 1000.0:.1f} ms), "
                f"shortest run {report['min_run_samples']} "
                f"{_plural(report['min_run_samples'])}")
    line = f"  {index:>{width}}) {body}"
    return line + REPEAT_MARK if repeated else line


def _is_transmission(report: dict) -> bool:
    """A single-run frame is a noise blip, not a transmission."""
    return not report["silent"] and report["runs"] >= 2


def frame_catalog(
    frames: List[List[Run]], step_us: float
) -> Tuple[List[dict], Optional[int]]:
    """Reports for every frame plus the most frequent frame length.

    The most frequent *sample* length is the best guess for a clean, complete
    repetition: a frame cut by the buffer end or clipped by the trigger has a
    different length and therefore falls out of the group. Degenerate frames
    (silent, or a single run) are ignored for the vote - otherwise a fob that
    was pressed once inside a noisy window would "win" with 1 sample.
    """
    reports = [frame_report(frame, step_us) for frame in frames]
    counts: Dict[int, int] = {}
    for rep in reports:
        if _is_transmission(rep):
            total = rep["total_samples"]
            counts[total] = counts.get(total, 0) + 1
    repeated: Optional[int] = None
    if counts:
        length, times = max(counts.items(), key=lambda item: (item[1], item[0]))
        if times > 1:
            repeated = length
    return reports, repeated


def suggest_frame(reports: List[dict],
                  repeated: Optional[int] = None) -> Optional[int]:
    """Index of the frame most worth converting, or None if there is none.

    A frame with the most frequent length (a pure repetition) wins; ties go to
    the frame with more runs and then to the longer one.
    """
    usable = [i for i, rep in enumerate(reports) if not rep["silent"]]
    if not usable:
        return None
    candidates = [i for i in usable if _is_transmission(reports[i])] or usable
    if repeated is not None:
        same = [i for i in candidates if reports[i]["total_samples"] == repeated]
        if same:
            candidates = same
    return max(candidates,
               key=lambda i: (reports[i]["runs"], reports[i]["total_samples"]))


def format_frame_catalog(frames: List[List[Run]], step_us: float,
                         reports: Optional[List[dict]] = None,
                         repeated: Optional[int] = None) -> str:
    """The whole catalogue as text, ready for a menu/msgbox body."""
    if reports is None:
        reports, repeated = frame_catalog(frames, step_us)
    width = len(str(len(reports))) or 1
    lines = [f"Frames found: {len(reports)}"]
    lines.extend(
        format_frame_line(index, rep, width, rep["total_samples"] == repeated)
        for index, rep in enumerate(reports, 1)
    )
    return "\n".join(lines)


# ------------------------------ pulses -> .sub ------------------------------

RAW_VALUES_PER_LINE = 512  # same as KAT (src/export/flipper.rs)


def pulses_to_sub(pulses: List[Pulse], freq_hz: int, preset_sub_name: str) -> str:
    """Pulses -> Flipper `.sub` RAW text that KAT can load.

    `freq_hz` is the carrier frequency in **hertz** (e.g. 433920000), matching
    the Flipper `.sub` format. `preset_sub_name` is the full preset string
    (e.g. "FuriHalSubGhzPresetOok650Async") - it decides whether KAT runs AM
    or FM decoders (src/app/files.rs).
    """
    values = [dur if level else -dur for level, dur in pulses]
    lines = [
        "Filetype: Flipper SubGhz RAW File",
        "Version: 1",
        f"Frequency: {freq_hz}",
        f"Preset: {preset_sub_name}",
        "Protocol: RAW",
    ]
    append = lines.append
    for i in range(0, len(values), RAW_VALUES_PER_LINE):
        append("RAW_Data: " + " ".join(map(str, values[i:i + RAW_VALUES_PER_LINE])))
    return "\n".join(lines) + "\n"


# ---------------------------- frequency handling ----------------------------

def frequency_token_to_hz(token: str) -> Optional[int]:
    """`433920000` / `433.92` / `433920` (kHz) -> Hz, or None when unusable.

    The magnitude decides the unit, because .sub files in the wild carry Hz
    (Flipper/KAT), MHz (hand written) and - from some tools - kHz.  Reading a
    kHz value as Hz is what makes a 433.92 MHz fob go out at 0.43 MHz, so this
    normalisation is deliberate.
    """
    token = token.strip().replace(",", ".").replace("_", "")
    if not token:
        return None
    try:
        value = float(token)
    except ValueError:
        return None
    if value <= 0:
        return None
    if value < 1_000:            # 433.92   -> MHz
        return int(round(value * 1_000_000))
    if value < 1_000_000:        # 433920   -> kHz
        return int(round(value * 1_000))
    return int(round(value))     # 433920000-> Hz


def format_mhz(freq_hz: Optional[int]) -> str:
    """433920000 -> '433.92 MHz' (never scientific notation)."""
    if not freq_hz:
        return "? MHz"
    text = f"{freq_hz / 1e6:.4f}".rstrip("0").rstrip(".")
    return text + " MHz"


def sub_to_pulses(text: str) -> Tuple[int, Optional[str], List[Pulse]]:
    """`.sub` text -> (frequency Hz, preset name or None, pulses).

    Lenient like the KAT parser: a missing Frequency means 433.92 MHz, a
    missing Preset means None, commas inside RAW_Data are tolerated. Both
    ``Frequency: 433920000`` (Hz) and ``Frequency: 433.92`` (MHz) are accepted.
    """
    freq_hz = DEFAULT_FREQ_HZ
    preset: Optional[str] = None
    raw: List[int] = []
    extend = raw.extend
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("RAW_Data:"):
            body = line[9:].strip()
            if not body:
                continue
            words = _RAW_SPLIT_RE.split(body)
            try:  # fast path: whole line in one C-level map(int, ...)
                extend(map(int, words))
            except ValueError:  # damaged line -> old per-word behaviour
                for word in words:
                    if word:
                        try:
                            raw.append(int(word))
                        except ValueError:
                            pass
        elif line.startswith("Frequency:"):
            parsed = frequency_token_to_hz(line[10:])
            if parsed is not None:
                freq_hz = parsed
        elif line.startswith("Preset:"):
            preset = line[7:].strip() or None
    pulses = [(value > 0, abs(value)) for value in raw if value != 0]
    return freq_hz, preset, pulses


# ------------------------------ pulses -> TX -------------------------------

def pulses_to_bits(pulses: List[Pulse], step_us: float) -> List[int]:
    """Pulses -> bitstream for transmission: each pulse becomes
    round(duration / step) bits of its level (at least 1), 1 = HIGH, 0 = LOW.

    Carries the rounding remainder into the next pulse (Bresenham-style) instead
    of rounding each pulse in isolation: a real capture's durations are already
    exact multiples of `step_us` (built from sample counts in the first place),
    so the carry stays ~0 and nothing changes for it. A KAT-generated .sub
    (--emit-next), though, carries the protocol's own exact timing constants,
    almost never exact multiples of this tool's calibrated step - rounding each
    one independently lets that error accumulate over a whole frame; carrying it
    forward keeps the total drift bounded to about one step instead."""
    bits: List[int] = []
    extend = bits.extend
    carry = 0.0
    for level, dur in pulses:
        total = dur + carry
        n = int(round(total / step_us))
        if n < 1:
            n = 1
        carry = total - n * step_us
        extend(_ONES * n if level else _ZEROS * n)
    return bits


_ONES = [1]
_ZEROS = [0]


def bits_to_bytes(bits: List[int]) -> List[int]:
    """Pack bits MSB-first into bytes; pad the last byte with zeros (LOW).

    int(text, 2) + to_bytes() does the packing in C: for an 8k-bit frame this
    is ~6x faster than shifting bit by bit in Python.
    """
    n = len(bits)
    if not n:
        return []
    text = "".join(["01"[bool(bit)] for bit in bits])
    pad = -n % 8
    if pad:
        text += "0" * pad  # pad the last partial byte with LOW bits
    return list(int(text, 2).to_bytes((n + 7) // 8, "big"))


def build_tx_bytes(bits: List[int], filler_bytes: int = 1) -> List[int]:
    """Bytes for the CC1101 buffer: `filler_bytes` filler bytes in front,
    because playraw skips the byte at index 0."""
    return [0x00] * filler_bytes + bits_to_bytes(bits)


def pulses_to_tx_bytes(pulses: List[Pulse], step_us: float,
                       filler_bytes: int = 1) -> Tuple[List[int], int]:
    """Pulses -> (buffer bytes, bit count) in one pass, without building the
    intermediate list of 0/1 ints. Used by the replay path."""
    parts: List[str] = []
    append = parts.append
    total_bits = 0
    carry = 0.0
    for level, dur in pulses:
        total = dur + carry
        n = int(round(total / step_us))
        if n < 1:
            n = 1
        carry = total - n * step_us
        total_bits += n
        append(("1" if level else "0") * n)
    if not total_bits:
        return [0x00] * filler_bytes, 0
    text = "".join(parts)
    pad = -total_bits % 8
    if pad:
        text += "0" * pad
    data = list(int(text, 2).to_bytes((total_bits + 7) // 8, "big"))
    return [0x00] * filler_bytes + data, total_bits


def bytes_to_addraw_chunks(tx_bytes: List[int], max_bytes: int = 60) -> List[str]:
    """Split TX bytes into chunks of at most `max_bytes` and return them as
    continuous hex ("AABBCC") for the `addraw` command. The 60 byte limit comes
    from BUF_LENGTH 128 in the sketch: "addraw " (7) + 120 hex chars < 128."""
    if not max_bytes or max_bytes < 1:
        max_bytes = 60
    return [bytes(tx_bytes[i:i + max_bytes]).hex().upper()
            for i in range(0, len(tx_bytes), max_bytes)]


# ------------------------ calibration and resolution ------------------------

def effective_step_us(short_run_samples: int, nominal_short_us: float) -> float:
    """Effective step derived from one capture of a signal that KAT decoded:
    the shortest building block of the protocol (nominal te_short in us)
    divided by the number of samples that same pulse took in the dump."""
    if short_run_samples <= 0:
        raise ValueError("short_run_samples must be > 0")
    return nominal_short_us / short_run_samples


def run_histogram(runs: List[Run]) -> List[Tuple[int, int]]:
    """Distinct run lengths and how often each occurs, shortest first."""
    counts: Dict[int, int] = {}
    for count in map(_SECOND, runs):
        counts[count] = counts.get(count, 0) + 1
    return sorted(counts.items())


def estimate_quantum(lengths, min_quantum: float = 1.2,
                     max_units: int = 32,
                     glitch_share: float = 0.15) -> Optional[float]:
    """Estimate the shortest timing unit of a digital OOK/FSK signal, in samples.

    Every run of a real remote is an integer multiple of one fundamental unit u
    (Manchester: u = te/2, PWM: u = the short pulse), so with a sampling step s
    a run of n samples satisfies n ~= k * q for the "quantum" q = u/s.

    The estimate is a *greatest common divisor*, not a least-squares fit: a
    smaller q can always explain the data at least as well (q/2 halves every
    residual), so the answer is the **largest** q that still keeps every run
    within a truncation-sized error of an integer multiple.  Picking the best
    residual instead is what made the old attempts drift to q/2 and report "go
    finer" on a capture that was already perfectly sampled.

    Two guards keep that search honest:

    * an anchor: candidate q values come from the data itself (n/k for every
      observed length n and plausible k), but only inside a window around the
      shortest *credible* run - a length seen at least twice and in at least
      `glitch_share` of all runs - so a one-sample spike cannot collapse it;
    * a floor: runs shorter than `min_quantum` are physically impossible for
      this step and are dropped before fitting.

    A final least-squares pass removes the granularity of the candidate grid.
    Returns None when there is nothing to fit.
    """
    hist: Dict[int, int] = {}
    for length in lengths:
        if length >= max(1.0, min_quantum):
            hist[length] = hist.get(length, 0) + 1
    if not hist:                                # everything was glitch-sized
        for length in lengths:
            if length > 0:
                hist[length] = hist.get(length, 0) + 1
    if not hist:
        return None
    total = sum(hist.values())
    if len(hist) == 1:                          # one length is the unit
        return float(next(iter(hist)))
    # -- anchor window around the shortest credible run ----------------------
    need = max(2.0, total * glitch_share)
    solid = [n for n, c in hist.items() if n >= 2 and c >= need]
    shortest = min(solid) if solid else min(hist)
    low = max(shortest * 0.78, min_quantum)
    # A unit run can read up to one sample short (truncation), so the window
    # reaches just past the shortest credible run - no further, or a coarse
    # capture aliases onto a 2x harmonic and looks healthy when it is not.
    high = max(shortest + 1.0, low * 1.05)
    candidates = {float(shortest)}
    for length in hist:
        for units in range(1, min(length, max_units) + 1):
            value = length / units
            if low <= value <= high:
                candidates.add(round(value, 4))
    # -- score every candidate, keep the largest that is consistent ----------
    scaled: List[Tuple[float, float, float]] = []   # (mean err, max err, q)
    for candidate in candidates:
        error = 0.0
        worst = 0.0
        for length, count in hist.items():
            units = int(length / candidate + 0.5) or 1
            miss = abs(length - units * candidate)
            error += count * miss
            if miss > worst:
                worst = miss
        scaled.append((error / total, worst, candidate))
    # A run of k units can come out up to one sample short (truncation) or a
    # little long (jitter), so the tolerance grows with q, not with the data.
    feasible = [q for mean_err, worst, q in scaled
                if mean_err <= max(0.5, 0.30 * q)
                and worst <= max(1.2, 0.30 * q)]
    if feasible:
        quantum = max(feasible)                 # the GCD-like answer
    else:                                       # nothing fits: least bad one
        best = min(item[0] for item in scaled)
        quantum = max([q for mean_err, _worst, q in scaled
                       if mean_err <= best * 1.25] or
                      [min(scaled, key=lambda item: item[0])[2]])
        # Stay inside the credible window: a 2x harmonic fits coarse captures
        # well and would report "healthy" when the step is really too big.
        quantum = min(quantum, high)
    # -- local least squares on the winning assignment -----------------------
    for _ in range(2):
        numerator = 0.0
        denominator = 0.0
        for length, count in hist.items():
            units = int(length / quantum + 0.5) or 1
            numerator += count * length * units
            denominator += count * units * units
        if not denominator:
            break
        fitted = numerator / denominator
        if not low * 0.95 <= fitted <= high * 1.05:
            break
        quantum = fitted
    return quantum


def calibration_plan(runs: List[Run], step_us: float, overhead: float,
                     target_samples: float = 7.0,
                     unit_us: Optional[float] = None,
                     min_unit_us: float = 150.0) -> Optional[dict]:
    """Turn a capture into a verdict on the rxraw sampling step.

    The healthy range is narrower than it looks at first: at the low end (3-4
    samples per unit) a single capture's +-1-sample jitter is a +-25-33% error
    on the quantum/overhead estimate, not just a blurry edge - confirmed on a
    real FSK overhead calibration that landed 35% off nominal at ~4.5 samples
    per unit. 7 +-2 (5-9) is the range that holds up in practice; much above
    that just spends the 8 KiB buffer on resolution nobody uses.

    target_samples  wanted samples per fundamental unit when a change is needed
    unit_us         known fundamental in us (Manchester users can pass te/2);
                    overrides the value measured from the capture
    min_unit_us     shortest physically plausible unit; shorter runs are
                    treated as sampling glitches. Ignored when `unit_us` is
                    given - see below.

    Returns a dict of plain numbers plus `advice` in {"ok", "finer", "coarser"},
    or None when the capture is unusable.
    """
    if step_us <= 0:
        return None
    lengths = list(map(_SECOND, runs))
    if not lengths:
        return None
    if unit_us:
        # A known nominal is a much tighter floor than the fixed min_unit_us:
        # at an uncalibrated step, jitter of +-1-2 samples around the real
        # unit can otherwise read as a shorter "credible" run and pull
        # estimate_quantum onto that instead (e.g. nominal=250 at step=50 is
        # 5 samples, but min_unit_us=150 floors at 3 - right where the jitter
        # lands, so it never even gets a chance to see 5). 0.75x the nominal's
        # sample count still leaves a one-sample-short truncation visible but
        # drops runs that are only a 2x-undershoot of the real unit, which a
        # fixed, nominal-unaware floor cannot tell from genuine jitter.
        floor = max(1.1, 0.75 * float(unit_us) / step_us)
    else:
        floor = max(1.1, min_unit_us / step_us)
    quantum = estimate_quantum(lengths, min_quantum=floor)
    if not quantum:
        return None
    measured = quantum * step_us
    unit = float(unit_us) if unit_us else measured
    if unit <= 0:
        return None
    target = max(2.0, float(target_samples))
    ideal = unit / target                       # desired *effective* step
    raw = int(round(ideal - overhead))
    # effective = raw + overhead can never go below ~1 + overhead, so when
    # overhead alone is already bigger than the desired effective step, NO
    # raw argument can reach it - clamping to 1 used to hide that and
    # present a meaningless "use step 1" as if it were a real answer. This
    # is usually a sign that `overhead` itself is wrong (see cmd_calibrate's
    # cross-check), not that 1 us is actually the right step.
    unreachable = raw < 1 or raw > 255
    if raw < 1:
        raw = 1
    elif raw > 255:                             # firmware step is a byte
        raw = 255
    effective = raw + overhead
    # The firmware samples one bit every (raw + overhead) us, not every raw us -
    # dividing by step_us alone here used to hide a too-large overhead: it could
    # make a borderline setup (overhead a sizeable fraction of the raw step)
    # read as comfortably "ok" while the real per-sample resolution the
    # firmware actually captures at was already outside the healthy range.
    per_unit = unit / (step_us + overhead)
    if per_unit < 5.0:
        advice = "finer"
    elif per_unit > 9.0:
        advice = "coarser"
    else:
        advice = "ok"
        # "ok" means no change is needed: keep the current rxraw argument
        # as it is. The previous `step_us - overhead` here was wrong twice
        # over - it conflated the raw argument with the effective step, and
        # subtracted overhead instead of adding it - so a current step close
        # in size to the overhead (e.g. step=56, overhead=55) came out as
        # "use step=1", which the `or 1` clamp then hid as a plausible-
        # looking but meaningless suggestion instead of an obvious error.
        raw, effective = int(round(step_us)), step_us + overhead
    credible = [n for n in lengths if n >= floor] or lengths
    return {
        "runs": len(lengths),
        "shortest_run_samples": min(lengths),
        "shortest_credible_samples": min(credible),
        "glitch_runs": len(lengths) - len(credible),
        "min_unit_us": min_unit_us,
        "quantum_samples": quantum,
        "measured_unit_us": measured,
        "unit_us": unit,
        "step_us": step_us,
        "per_unit": per_unit,
        "target_samples": target,
        "ideal_step_us": ideal,
        "raw_step_us": raw,
        "effective_step_us": effective,
        "unreachable": unreachable if advice != "ok" else False,
        "per_unit_new": unit / effective,
        "advice": advice,
        "reliable": per_unit >= 2.0,
        "changed": advice != "ok" and abs(effective - step_us) / step_us > 0.05,
    }


def nearest_common_length(lengths, near: float, window: float = 0.4) -> Optional[int]:
    """Most frequent run length within +/- `window` of `near` (e.g. 0.4 =
    +/-40%), or None if nothing qualifies.

    Used to cross-check a quantum/overhead estimate against a SECOND,
    independent anchor (e.g. te_long, after te_short already gave one) -
    `estimate_quantum` can lock onto half the real unit (its own docstring
    warns about this exact failure mode) and still look internally
    consistent on a single anchor; a second, unrelated anchor that disagrees
    is the only way to catch that before it gets saved."""
    lo, hi = near * (1 - window), near * (1 + window)
    hist: Dict[int, int] = {}
    for length in lengths:
        if lo <= length <= hi:
            hist[length] = hist.get(length, 0) + 1
    if not hist:
        return None
    return max(hist.items(), key=lambda kv: kv[1])[0]


def overhead_us(effective_step: float, rxraw_step: float) -> float:
    """Firmware behaviour: effective_step = rxraw_step + overhead."""
    return effective_step - rxraw_step


def capture_report(runs: List[Run], buffer_bytes: int) -> dict:
    """Capture summary used for adaptive resolution tuning."""
    max_samples = buffer_bytes * 8
    if not runs:
        return {
            "runs": 0,
            "total_samples": 0,
            "max_samples": max_samples,
            "min_run_samples": 0,
            # Close to the end of the buffer => the signal may have been cut off.
            "saturated": False,
        }
    counts = list(map(_SECOND, runs))
    total = sum(counts)
    return {
        "runs": len(runs),
        "total_samples": total,
        "max_samples": max_samples,
        "min_run_samples": min(counts),
        # Close to the end of the buffer => the signal may have been cut off.
        "saturated": total >= max_samples - 8,
    }


def denoise_runs(runs: List[Run], min_samples: int = 2) -> List[Run]:
    """Drop very short noise spikes (runs shorter than `min_samples` samples)
    and merge the two neighbouring runs back together - with alternating levels
    they always share the level of the run before the spike. Useful on a weak
    signal where a one-sample spike splits a real pulse in half (typical
    symptom: capture_report / resolution_advice reporting a "shortest run of
    1 sample" even in an otherwise clean, long frame).

    Single left-to-right pass (O(n)): the original repeated-scan version was
    O(n^2) when many spikes were present.
    """
    if len(runs) < 3:
        return list(runs)
    out: List[Run] = []
    append = out.append
    index = 0
    last = len(runs) - 1
    while index <= last:
        count = runs[index][1]
        if (count < min_samples and out and index < last
                and count * 2 < min(out[-1][1], runs[index + 1][1])):
            # A real glitch splits a pulse in two, so both halves are long.
            # A one-sample run between two one-sample runs is genuine signal
            # (a 250 us half-bit sampled at 150 us) and must be kept, or the
            # capture looks coarser than it is.
            prev_level, prev_count = out[-1]
            out[-1] = (prev_level, prev_count + count + runs[index + 1][1])
            index += 2  # the spike and its right neighbour were consumed
        else:
            append(runs[index])
            index += 1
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
