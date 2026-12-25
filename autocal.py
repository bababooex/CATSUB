"""SDR-free auto-calibration for CATSUB.

Two complementary ways to find the real sampling period (`effective_step_us =
rxraw_step_us + overhead_us`) without needing a HackRF/RTL-SDR or knowing a
fob's textbook TE beforehand:

1. **Loop-rate measurement (`measure_loop_rate` / `run_loop_rate_calibration`)**
   Runs `rxraw <step>` in silence for a few seconds and fits a line through
   the host wall-clock arrival timestamps of the incoming hex stream. Because
   each hex digit is 4 samples, the slope gives the firmware + UART loop's
   true sampling period directly, plus UART utilization and stream linearity
   (R^2) so baud-rate bottlenecks show up immediately.

2. **KAT decode sweep (`kat_sweep_calibrate`)**
   Takes a captured frame from any KAT-supported fob and sweeps the effective
   step across a wide scale range (coarse grid + binary search on both edges)
   to find the exact `[min_us, max_us]` window where `kat --decode` succeeds.
   The midpoint of that window centers the timing inside the decoder's
   tolerance margin, absorbing both firmware loop overhead and CC1101
   demodulator bias without any SDR.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple

try:  # package import (python -m catsub.cli)
    from . import capture, katcli, parse
except ImportError:  # flat import (python cli.py)
    import capture  # type: ignore
    import katcli  # type: ignore
    import parse  # type: ignore


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_ECHO_HINTS = ("rxraw", "showraw", "complete", "ok", "error", "unknown")


@dataclass
class LoopRateResult:
    """Result of wall-clock `rxraw` stream rate measurement."""
    step_us: int
    effective_step_us: float
    overhead_us: float
    bits_per_sec: float
    bytes_per_sec: float
    total_bits: int
    duration_s: float
    points: int
    r_squared: float
    baud: int = 0
    uart_utilization: float = 0.0
    uart_saturated: bool = False
    # "burst" when firmware alternates sampling into RAM and dumping blocks
    # over UART; "continuous" when chunks stream without >35 ms quiet gaps.
    mode: str = "continuous"
    overall_step_us: float = 0.0
    burst_count: int = 0
    burst_bits: int = 0
    sample_phase_ms: float = 0.0
    dump_pause_ms: float = 0.0


@dataclass
class KatSweepResult:
    """Result of 2-pass KAT decode sweep calibration."""
    ok: bool
    protocol: str = ""
    step_us: int = 0
    eff_min_us: float = 0.0
    eff_max_us: float = 0.0
    optimal_effective_us: float = 0.0
    optimal_overhead_us: float = 0.0
    margin_pct: float = 0.0
    probes: int = 0
    clipped_low: bool = False
    clipped_high: bool = False
    error: Optional[str] = None


def _ols_slope_r2(xs: Sequence[float], ys: Sequence[float]) -> Optional[Tuple[float, float]]:
    """Ordinary least squares slope and R^2 for (xs, ys)."""
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = 0.0
    sxy = 0.0
    syy = 0.0
    for x, y in zip(xs, ys):
        dx = x - mx
        dy = y - my
        sxx += dx * dx
        sxy += dx * dy
        syy += dy * dy
    if sxx <= 0.0:
        return None
    slope = sxy / sxx
    if syy <= 0.0:
        return slope, 1.0
    r2 = (sxy * sxy) / (sxx * syy)
    return slope, max(0.0, min(1.0, r2))


def _median(values: Sequence[float]) -> float:
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return float(s[mid])
    return 0.5 * (s[mid - 1] + s[mid])


def _count_hex_in_chunk(text: str, is_first_lines: bool) -> int:
    """Count hex digits in a decoded serial chunk, skipping command echo lines."""
    if not is_first_lines:
        return sum(1 for ch in text if ch in _HEX_CHARS)
    total = 0
    for line in text.splitlines():
        low = line.strip().lower()
        if not low:
            continue
        if any(hint in low for hint in _ECHO_HINTS):
            continue
        total += sum(1 for ch in low if ch in _HEX_CHARS)
    return total


def _segment_bursts(
    chunk_stats: Sequence[Tuple[float, int, int]],
    burst_gap_s: float = 0.035,
) -> List[Tuple[float, float, int, int]]:
    """Group `(t, bits, raw_bytes)` chunks into `(t_start, t_end, bits, bytes)` bursts."""
    bursts: List[Tuple[float, float, int, int]] = []
    cur_start = 0.0
    cur_end = 0.0
    cur_bits = 0
    cur_bytes = 0
    active = False

    for t, bits, nbytes in chunk_stats:
        if bits <= 0:
            continue
        if not active:
            cur_start = cur_end = t
            cur_bits = bits
            cur_bytes = nbytes
            active = True
        elif (t - cur_end) <= burst_gap_s:
            cur_end = t
            cur_bits += bits
            cur_bytes += nbytes
        else:
            bursts.append((cur_start, cur_end, cur_bits, cur_bytes))
            cur_start = cur_end = t
            cur_bits = bits
            cur_bytes = nbytes
    if active:
        bursts.append((cur_start, cur_end, cur_bits, cur_bytes))
    return bursts


def measure_loop_rate(
    chunks: Sequence[Tuple[float, bytes]],
    step_us: int,
    baud: int = 0,
    warmup_s: float = 0.4,
) -> Optional[LoopRateResult]:
    """Estimate real `rxraw` sampling period from timestamped serial chunks.

    Handles both streaming styles:
    - **Burst / block-dump mode** (e.g. cc1101-tool filling a RAM buffer then
      pausing sampling to print it over UART): detects quiet sampling gaps
      between dump bursts and computes `quiet_gap_us / burst_bits`, excluding
      the UART dump pause so it does not inflate `effective_step_us`.
    - **Continuous stream mode**: discards `warmup_s` and fits an OLS line to
      cumulative bits vs. time.

    Returns None when too little data arrived to get a reliable rate.
    """
    if not chunks or step_us <= 0:
        return None

    t_end = chunks[-1][0]
    effective_warmup = min(warmup_s, t_end * 0.2) if t_end > 0 else 0.0

    chunk_stats: List[Tuple[float, int, int]] = []
    cum_bits = 0
    cum_bytes = 0
    ts: List[float] = []
    bits_series: List[float] = []
    bytes_series: List[float] = []

    for t, raw in chunks:
        if not raw:
            continue
        text = raw.decode("utf-8", "replace")
        hex_count = _count_hex_in_chunk(text, is_first_lines=(t <= effective_warmup))
        bits = hex_count * 4
        chunk_stats.append((float(t), bits, len(raw)))
        cum_bits += bits
        cum_bytes += len(raw)
        if t >= effective_warmup and bits > 0:
            ts.append(float(t))
            bits_series.append(float(cum_bits))
            bytes_series.append(float(cum_bytes))

    # First check whether the firmware is sending discrete dump bursts separated
    # by quiet sampling gaps (e.g. sample 1024 B into RAM -> dump over UART).
    bursts = _segment_bursts(chunk_stats)
    # Keep full bursts (ignore tiny echo fragments or a truncated final burst).
    if len(bursts) >= 3:
        max_bits = max(b[2] for b in bursts)
        full_bursts = [b for b in bursts if b[2] >= max(256, int(0.8 * max_bits))]
        # Consecutive full bursts: quiet gap between prev.end and cur.start is
        # the time spent sampling `cur`.
        step_samples: List[float] = []
        gap_ms_list: List[float] = []
        dump_ms_list: List[float] = []
        burst_rates: List[float] = []
        for prev, cur in zip(full_bursts, full_bursts[1:]):
            quiet_s = cur[0] - prev[1]
            dump_s = cur[1] - cur[0]
            if quiet_s >= 0.04 and dump_s >= 0.01 and cur[2] >= 256:
                step_samples.append((quiet_s * 1_000_000.0) / float(cur[2]))
                gap_ms_list.append(quiet_s * 1000.0)
                dump_ms_list.append(dump_s * 1000.0)
                burst_rates.append(float(cur[3]) / dump_s)
        if len(step_samples) >= 2:
            eff_us = _median(step_samples)
            overhead = eff_us - float(step_us)
            med_gap_ms = _median(gap_ms_list)
            med_dump_ms = _median(dump_ms_list)
            med_bits = int(round(_median([float(b[2]) for b in full_bursts])))
            total_span = full_bursts[-1][1] - full_bursts[0][0]
            total_bits_b = sum(b[2] for b in full_bursts[1:])
            overall_us = (
                (total_span * 1_000_000.0) / float(total_bits_b)
                if total_bits_b > 0 and total_span > 0 else eff_us
            )
            bytes_per_sec = _median(burst_rates) if burst_rates else 0.0
            util = (bytes_per_sec * 10.0 / float(baud)) if baud > 0 else 0.0
            return LoopRateResult(
                step_us=int(step_us),
                effective_step_us=eff_us,
                overhead_us=overhead,
                bits_per_sec=1_000_000.0 / eff_us,
                bytes_per_sec=bytes_per_sec,
                total_bits=total_bits_b,
                duration_s=total_span,
                points=len(ts),
                r_squared=1.0,
                baud=int(baud),
                uart_utilization=util,
                uart_saturated=(util >= 0.85),
                mode="burst",
                overall_step_us=overall_us,
                burst_count=len(full_bursts),
                burst_bits=med_bits,
                sample_phase_ms=med_gap_ms,
                dump_pause_ms=med_dump_ms,
            )

    if len(ts) < 2:
        return None
    span = ts[-1] - ts[0]
    delta_bits = int(bits_series[-1] - bits_series[0])
    if span < 0.2 or delta_bits < 128:
        return None

    bit_fit = _ols_slope_r2(ts, bits_series)
    if bit_fit is None or bit_fit[0] <= 0.0:
        return None
    bits_per_sec, r2 = bit_fit

    byte_fit = _ols_slope_r2(ts, bytes_series)
    bytes_per_sec = byte_fit[0] if (byte_fit is not None and byte_fit[0] > 0.0) else 0.0

    effective_us = 1_000_000.0 / bits_per_sec
    overhead = effective_us - float(step_us)
    util = (bytes_per_sec * 10.0 / float(baud)) if baud > 0 else 0.0

    return LoopRateResult(
        step_us=int(step_us),
        effective_step_us=effective_us,
        overhead_us=overhead,
        bits_per_sec=bits_per_sec,
        bytes_per_sec=bytes_per_sec,
        total_bits=delta_bits,
        duration_s=span,
        points=len(ts),
        r_squared=r2,
        baud=int(baud),
        uart_utilization=util,
        uart_saturated=(util >= 0.85),
        mode="continuous",
        overall_step_us=effective_us,
    )


def run_loop_rate_calibration(
    radio,
    cfg,
    seconds: float = 4.0,
    step_us: Optional[int] = None,
    on_start: Optional[Callable[[float], None]] = None,
) -> Optional[LoopRateResult]:
    """Configure RX, stream `rxraw` for `seconds`, and return `LoopRateResult`."""
    step = int(step_us if step_us is not None else cfg.step_for())
    capture.configure_rx(radio, cfg.freq_mhz, cfg.preset)
    radio.cmd("flush", idle=0.15)
    chunks = radio.read_rxraw_timed(step, float(seconds), on_start=on_start)
    return measure_loop_rate(chunks, step_us=step, baud=int(getattr(cfg, "baud", 0)))


def kat_sweep_calibrate(
    runs: Sequence[Tuple[bool, int]],
    step_us: int,
    current_overhead_us: float,
    freq_hz: int,
    preset_sub_name: str,
    kat_path: str = "kat",
    min_scale: float = 0.60,
    max_scale: float = 1.50,
    coarse_step: float = 0.05,
    fine_tol_us: float = 0.25,
    decode_fn: Optional[Callable[[str], Tuple[List, Optional[str]]]] = None,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> KatSweepResult:
    """Find the optimal effective step by sweeping `kat --decode` over a capture.

    Pass 1 probes a coarse grid of scale factors around `step_us + current_overhead_us`.
    Pass 2 refines the lower and upper decode boundaries with binary search and
    returns the midpoint of the widest passing window.
    """
    if not runs or step_us <= 0:
        return KatSweepResult(ok=False, step_us=int(step_us),
                              error="Empty capture or invalid step.")

    decoder = decode_fn if decode_fn is not None else (lambda p: katcli.decode(kat_path, p))
    center = max(1.0, float(step_us) + float(current_overhead_us))

    # Build coarse scale grid (always including 1.0).
    scales: List[float] = []
    s = float(min_scale)
    while s <= float(max_scale) + 1e-9:
        scales.append(round(s, 4))
        s += float(coarse_step)
    if all(abs(x - 1.0) > 1e-4 for x in scales):
        scales.append(1.0)
        scales.sort()

    grid = [center * sc for sc in scales if center * sc >= 1.0]
    if not grid:
        return KatSweepResult(ok=False, step_us=int(step_us),
                              error="No valid candidate steps in sweep range.")

    probes = 0
    fatal_error: Optional[str] = None

    with tempfile.TemporaryDirectory(prefix="catsub_cal_") as tmpdir:
        sub_path = os.path.join(tmpdir, "probe.sub")

        def probe(eff_us: float) -> Optional[str]:
            nonlocal probes, fatal_error
            probes += 1
            pulses = parse.runs_to_pulses(list(runs), eff_us)
            sub_text = parse.pulses_to_sub(pulses, freq_hz, preset_sub_name)
            with open(sub_path, "w", encoding="utf-8") as fh:
                fh.write(sub_text)
            decodes, err = decoder(sub_path)
            if err:
                fatal_error = err
                return None
            if not decodes:
                return None
            return decodes[0].protocol

        # Pass 1: coarse grid
        results: List[Optional[str]] = []
        total_coarse = len(grid)
        for idx, eff in enumerate(grid):
            if on_progress is not None:
                on_progress(idx + 1, total_coarse, f"Coarse sweep {eff:.1f} us")
            proto = probe(eff)
            if fatal_error:
                return KatSweepResult(ok=False, step_us=int(step_us),
                                      probes=probes, error=fatal_error)
            results.append(proto)

        # Pick the dominant decoded protocol.
        counts: dict = {}
        for proto in results:
            if proto:
                counts[proto] = counts.get(proto, 0) + 1
        if not counts:
            return KatSweepResult(
                ok=False,
                step_us=int(step_us),
                probes=probes,
                error=(
                    f"KAT did not decode this capture at any effective step "
                    f"between {grid[0]:.1f} us and {grid[-1]:.1f} us."
                ),
            )
        target_proto = max(counts.items(), key=lambda kv: kv[1])[0]

        # Find the widest contiguous passing band for target_proto.
        best_band = (-1, -1)
        cur_start = -1
        for i, proto in enumerate(results):
            if proto == target_proto:
                if cur_start == -1:
                    cur_start = i
                if (i - cur_start) > (best_band[1] - best_band[0]):
                    best_band = (cur_start, i)
            else:
                cur_start = -1

        lo_idx, hi_idx = best_band
        eff_min = grid[lo_idx]
        eff_max = grid[hi_idx]
        clipped_low = (lo_idx == 0)
        clipped_high = (hi_idx == len(grid) - 1)

        # Pass 2: binary search lower edge (between fail=grid[lo_idx-1] and pass=grid[lo_idx])
        if not clipped_low:
            fail_v = grid[lo_idx - 1]
            pass_v = eff_min
            for _ in range(8):
                if (pass_v - fail_v) <= fine_tol_us:
                    break
                mid = 0.5 * (fail_v + pass_v)
                if on_progress is not None:
                    on_progress(probes, total_coarse + 12, f"Refining low edge {mid:.2f} us")
                if probe(mid) == target_proto:
                    pass_v = mid
                else:
                    fail_v = mid
                if fatal_error:
                    return KatSweepResult(ok=False, step_us=int(step_us),
                                          probes=probes, error=fatal_error)
            eff_min = pass_v

        # Pass 2: binary search upper edge (between pass=grid[hi_idx] and fail=grid[hi_idx+1])
        if not clipped_high:
            pass_v = eff_max
            fail_v = grid[hi_idx + 1]
            for _ in range(8):
                if (fail_v - pass_v) <= fine_tol_us:
                    break
                mid = 0.5 * (pass_v + fail_v)
                if on_progress is not None:
                    on_progress(probes, total_coarse + 12, f"Refining high edge {mid:.2f} us")
                if probe(mid) == target_proto:
                    pass_v = mid
                else:
                    fail_v = mid
                if fatal_error:
                    return KatSweepResult(ok=False, step_us=int(step_us),
                                          probes=probes, error=fatal_error)
            eff_max = pass_v

    optimal_eff = 0.5 * (eff_min + eff_max)
    optimal_overhead = optimal_eff - float(step_us)
    margin_pct = ((eff_max - eff_min) / (2.0 * optimal_eff) * 100.0) if optimal_eff > 0 else 0.0

    return KatSweepResult(
        ok=True,
        protocol=target_proto,
        step_us=int(step_us),
        eff_min_us=eff_min,
        eff_max_us=eff_max,
        optimal_effective_us=optimal_eff,
        optimal_overhead_us=optimal_overhead,
        margin_pct=margin_pct,
        probes=probes,
        clipped_low=clipped_low,
        clipped_high=clipped_high,
    )
