"""RAW RF signal inspector & KAT protocol matcher for CATSUB.

Analyzes Flipper `.sub` files or live `LiveFrame` pulse streams offline:
  - Pulse-length clustering & compact ASCII histogram (short / long / sync)
  - TE_short, TE_long, ratio, and coding estimation (PWM 1:3, PWM 1:2, Manchester)
  - Sub-frame repeat detection, approximate bit count, and rough bitstream preview
  - Protocol suggestions matched against KAT's own `docs/data/protocols.json`
    (auto-located from `cfg.kat_path`, zero manual database maintenance)
  - Actionable capture diagnostics (too short, noisy spikes, coarse step, TE drift)
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

try:  # package import (python -m catsub.cli)
    from . import katcli, parse, presets
except ImportError:  # flat import (python cli.py)
    import katcli  # type: ignore
    import parse  # type: ignore
    import presets  # type: ignore


@dataclass
class PulseCluster:
    center_us: float
    count: int
    high_count: int
    low_count: int
    min_us: int
    max_us: int


@dataclass
class ProtocolHint:
    name: str
    make: str
    category: str
    score: float
    te_short: int
    te_long: int
    coding: str
    rf: str
    bits: int
    presets: List[str]
    note: str = ""


@dataclass
class InspectReport:
    source_name: str = ""
    freq_hz: Optional[int] = None
    preset_key: Optional[str] = None
    mod_key: Optional[str] = None
    step_us: Optional[float] = None
    total_pulses: int = 0
    duration_ms: float = 0.0
    duty_pct: float = 0.0
    short_noise_pct: float = 0.0
    clusters: List[PulseCluster] = field(default_factory=list)
    gap_clusters: List[PulseCluster] = field(default_factory=list)
    te_short_us: Optional[float] = None
    te_long_us: Optional[float] = None
    ratio: Optional[float] = None
    coding_guess: str = "Unknown"
    subframe_count: int = 0
    est_bits_per_frame: Optional[int] = None
    bitstream_preview: str = ""
    hints: List[ProtocolHint] = field(default_factory=list)
    kat_db_source: Optional[str] = None
    kat_db_count: int = 0
    diagnostics: List[str] = field(default_factory=list)


def _cluster_durations(
    items: Sequence[Tuple[bool, int]],
    rel_tol: float = 0.28,
    min_count: int = 3,
) -> List[PulseCluster]:
    """Greedy 1D clustering of pulse durations (in us), sorted by duration."""
    if not items:
        return []
    ordered = sorted(items, key=lambda pair: pair[1])
    groups: List[List[Tuple[bool, int]]] = []
    cur: List[Tuple[bool, int]] = [ordered[0]]
    cur_sum = ordered[0][1]

    for lvl, dur in ordered[1:]:
        mean = cur_sum / float(len(cur))
        # Allow a small absolute floor (45 us) so quantized 1-2 sample pulses
        # merge cleanly alongside relative tolerance.
        if dur <= mean * (1.0 + rel_tol) or (dur - mean) <= 45.0:
            cur.append((lvl, dur))
            cur_sum += dur
        else:
            groups.append(cur)
            cur = [(lvl, dur)]
            cur_sum = dur
    groups.append(cur)

    clusters: List[PulseCluster] = []
    for grp in groups:
        if len(grp) < min_count:
            continue
        durs = [d for _, d in grp]
        hi = sum(1 for lvl, _ in grp if lvl)
        lo = len(grp) - hi
        clusters.append(PulseCluster(
            center_us=sum(durs) / float(len(durs)),
            count=len(grp),
            high_count=hi,
            low_count=lo,
            min_us=min(durs),
            max_us=max(durs),
        ))
    clusters.sort(key=lambda c: c.center_us)
    return clusters


def _split_subframes(
    pulses: Sequence[parse.Pulse],
    gap_threshold_us: float,
) -> List[List[parse.Pulse]]:
    """Split a pulse sequence into sub-frames on long LOW sync/inter-frame gaps."""
    frames: List[List[parse.Pulse]] = []
    cur: List[parse.Pulse] = []
    for lvl, dur in pulses:
        if not lvl and dur >= gap_threshold_us:
            if len(cur) >= 10:
                frames.append(cur)
            cur = []
        else:
            cur.append((lvl, dur))
    if len(cur) >= 10:
        frames.append(cur)
    return frames


def _classify_and_decode_subframe(
    frame: Sequence[parse.Pulse],
    te_short: float,
    te_long: float,
) -> Tuple[str, Optional[int], str]:
    """Estimate coding (PWM 1:3, PWM 1:2, Manchester), bit count, and preview."""
    ratio = te_long / te_short if te_short > 0 else 0.0
    mid = 0.5 * (te_short + te_long)
    max_data = te_long * 1.45

    # Extract adjacent (HIGH, LOW) pairs inside the data range.
    pairs: List[Tuple[int, int]] = []
    i = 0
    n = len(frame)
    while i + 1 < n:
        l1, d1 = frame[i]
        l2, d2 = frame[i + 1]
        if l1 and not l2:
            if d1 <= max_data and d2 <= max_data:
                pairs.append((d1, d2))
            i += 2
        else:
            i += 1

    if 2.45 < ratio <= 4.3:
        bits = "".join("1" if h > l else "0" for h, l in pairs)
        return "PWM (1:3)", len(pairs) if pairs else None, bits[:64]

    if 1.50 <= ratio <= 2.45:
        same_kind = 0
        diff_kind = 0
        for h, l in pairs:
            hs = h < mid
            ls = l < mid
            if hs == ls:
                same_kind += 1
            else:
                diff_kind += 1
        total_p = same_kind + diff_kind
        # In Manchester/BiPhase, S+S and L+L transitions occur frequently (>=25%).
        # In PWM 1:2, almost every pair is (S, L) or (L, S).
        if total_p >= 6 and (same_kind / float(total_p)) >= 0.25:
            total_us = sum(d for _, d in frame if d <= max_data)
            est_bits = int(round(total_us / (2.0 * te_short))) if te_short > 0 else None
            # Rough Manchester half-bit preview (IEEE 802.3 convention).
            half_bits: List[int] = []
            for lvl, dur in frame:
                if dur > max_data:
                    continue
                units = 2 if dur >= mid else 1
                half_bits.extend([1 if lvl else 0] * units)
            m_bits: List[str] = []
            for j in range(0, len(half_bits) - 1, 2):
                a, b = half_bits[j], half_bits[j + 1]
                if a == 0 and b == 1:
                    m_bits.append("1")
                elif a == 1 and b == 0:
                    m_bits.append("0")
                else:
                    m_bits.append("?")
            preview = "".join(m_bits)[:64]
            return "Manchester", est_bits, preview
        bits = "".join("1" if h > l else "0" for h, l in pairs)
        return "PWM (1:2)", len(pairs) if pairs else None, bits[:64]

    if ratio > 0:
        return f"Other (1:{ratio:.1f})", len(pairs) if pairs else None, ""
    return "Unknown", None, ""


def find_kat_protocols_db(kat_path: str = "") -> Optional[Path]:
    """Locate KAT's `docs/data/protocols.json` from `kat_path` or common folders."""
    candidates: List[Path] = []
    if kat_path:
        try:
            kp = Path(kat_path).expanduser().resolve()
            for parent in kp.parents:
                candidates.append(parent / "docs" / "data" / "protocols.json")
                if len(candidates) >= 5:
                    break
        except OSError:
            pass
    home = Path.home()
    candidates.extend([
        home / "KAT" / "docs" / "data" / "protocols.json",
        home / "kat" / "docs" / "data" / "protocols.json",
        Path(__file__).resolve().parent / "kat_protocols.json",
    ])
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def load_kat_protocols(db_path: Path) -> List[Dict]:
    """Load protocol entries from KAT's `docs/data/protocols.json`."""
    try:
        raw = json.loads(db_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    protos = raw.get("protocols") if isinstance(raw, dict) else None
    return protos if isinstance(protos, list) else []


def _coding_compatible(guess: str, kat_coding: str) -> Tuple[bool, bool]:
    """Return `(exact_match, compatible)` between inspector guess and KAT coding."""
    g = guess.lower()
    k = (kat_coding or "").lower()
    if "pwm" in g and k == "pwm":
        return True, True
    if "manchester" in g and "manchester" in k:
        return True, True
    if "nrz" in g and k == "nrz":
        return True, True
    if "unknown" in g or "other" in g:
        return False, True
    return False, False


def match_kat_protocols(
    report: InspectReport,
    db_entries: Sequence[Dict],
    top_n: int = 5,
) -> List[ProtocolHint]:
    """Rank KAT protocols that best match `report`'s measured timing & modulation."""
    if report.te_short_us is None or report.te_long_us is None or not db_entries:
        return []

    te_s = report.te_short_us
    te_l = report.te_long_us
    mod = report.mod_key  # "ASK" or "FSK" or None
    freq_hz = report.freq_hz
    est_bits = report.est_bits_per_frame

    scored: List[ProtocolHint] = []
    for entry in db_entries:
        p_s = entry.get("te_short")
        p_l = entry.get("te_long")
        if not isinstance(p_s, (int, float)) or not isinstance(p_l, (int, float)):
            continue
        if p_s <= 0 or p_l <= 0:
            continue

        err_s = (te_s - float(p_s)) / float(p_s)
        err_l = (te_l - float(p_l)) / float(p_l)
        if abs(err_s) > 0.30 or abs(err_l) > 0.35:
            continue

        # 1) Timing score (0..50 pts)
        avg_err = 0.5 * (abs(err_s) + abs(err_l))
        timing_pts = max(0.0, 50.0 * (1.0 - avg_err / 0.32))

        # 2) Modulation compatibility (0..20 pts, penalty if opposite mod)
        rf = str(entry.get("rf") or "Both")
        mod_note = ""
        if mod is None or rf == "Both":
            mod_pts = 18.0
        elif (mod == "ASK" and rf == "AM") or (mod == "FSK" and rf == "FM"):
            mod_pts = 20.0
        else:
            mod_pts = -12.0
            pr_list = entry.get("presets") or []
            pr_hint = "/".join(pr_list[:2]) if pr_list else rf
            mod_note = f"needs {rf} ({pr_hint})"

        # 3) Coding match (0..15 pts)
        k_coding = str(entry.get("coding") or "")
        exact_c, compat_c = _coding_compatible(report.coding_guess, k_coding)
        coding_pts = 15.0 if exact_c else (6.0 if compat_c else -8.0)

        # 4) Bit count match (0..10 pts)
        p_bits = entry.get("bits")
        bits_pts = 0.0
        if est_bits is not None and isinstance(p_bits, int) and p_bits > 0:
            diff = abs(est_bits - p_bits)
            if diff <= 4:
                bits_pts = 10.0
            elif diff <= max(8, int(0.22 * p_bits)):
                bits_pts = 5.0

        # 5) Frequency match (0..5 pts)
        freq_pts = 0.0
        p_freqs = entry.get("frequencies") or []
        if freq_hz and p_freqs:
            if any(abs(int(f) - freq_hz) <= 1_500_000 for f in p_freqs if isinstance(f, (int, float))):
                freq_pts = 5.0

        total_score = timing_pts + mod_pts + coding_pts + bits_pts + freq_pts
        if total_score < 42.0:
            continue

        notes: List[str] = []
        if mod_note:
            notes.append(mod_note)
        if abs(err_s) >= 0.08:
            notes.append(f"TE {err_s * 100:+.0f}% vs {int(p_s)}/{int(p_l)}us")

        scored.append(ProtocolHint(
            name=str(entry.get("name") or "?"),
            make=str(entry.get("make") or ""),
            category=str(entry.get("category") or ""),
            score=min(99.0, round(total_score, 1)),
            te_short=int(p_s),
            te_long=int(p_l),
            coding=k_coding,
            rf=rf,
            bits=int(p_bits) if isinstance(p_bits, int) else 0,
            presets=[str(x) for x in (entry.get("presets") or [])],
            note=", ".join(notes),
        ))

    scored.sort(key=lambda h: (-h.score, h.name))
    return scored[:top_n]


def inspect_pulses(
    pulses: Sequence[parse.Pulse],
    *,
    source_name: str = "",
    freq_hz: Optional[int] = None,
    preset_key: Optional[str] = None,
    step_us: Optional[float] = None,
    kat_path: str = "",
    db_entries: Optional[Sequence[Dict]] = None,
) -> InspectReport:
    """Analyze a list of `(is_high, duration_us)` pulses and return an `InspectReport`."""
    rep = InspectReport(
        source_name=source_name,
        freq_hz=freq_hz,
        preset_key=preset_key,
        mod_key=presets.mod_key(preset_key) if preset_key else None,
        step_us=step_us,
    )
    clean = [(bool(lvl), abs(int(d))) for lvl, d in pulses if int(d) != 0]
    if not clean:
        rep.diagnostics.append("No pulses found in capture.")
        return rep

    rep.total_pulses = len(clean)
    total_us = sum(d for _, d in clean)
    high_us = sum(d for lvl, d in clean if lvl)
    rep.duration_ms = total_us / 1000.0
    rep.duty_pct = (100.0 * high_us / float(total_us)) if total_us > 0 else 0.0

    noise_cut = max(110.0, 2.1 * float(step_us)) if step_us else 110.0
    short_noise = sum(1 for _, d in clean if d <= noise_cut)
    rep.short_noise_pct = 100.0 * short_noise / float(len(clean))

    # Separate data pulses from long sync/inter-frame gaps (>= 2500 us).
    data_items = [(lvl, d) for lvl, d in clean if d < 2500]
    gap_items = [(lvl, d) for lvl, d in clean if d >= 2500]

    min_c = max(3, int(len(data_items) * 0.015))
    rep.clusters = _cluster_durations(data_items, rel_tol=0.28, min_count=min_c)
    rep.gap_clusters = _cluster_durations(gap_items, rel_tol=0.35, min_count=1)

    # Pick TE_short & TE_long from the strongest non-noise data clusters.
    sig_clusters = [c for c in rep.clusters if c.center_us >= 100.0]
    if len(sig_clusters) < 2:
        sig_clusters = list(rep.clusters)
    by_pop = sorted(sig_clusters, key=lambda c: c.count, reverse=True)

    if len(by_pop) >= 2:
        top2 = sorted(by_pop[:2], key=lambda c: c.center_us)
        rep.te_short_us = top2[0].center_us
        rep.te_long_us = top2[1].center_us
        rep.ratio = rep.te_long_us / rep.te_short_us if rep.te_short_us > 0 else None
    elif len(by_pop) == 1:
        rep.te_short_us = by_pop[0].center_us
        rep.te_long_us = by_pop[0].center_us
        rep.ratio = 1.0

    # Split into sub-frames on long LOW gaps and decode the cleanest sub-frame.
    gap_thr = max(2500.0, (rep.te_long_us or 500.0) * 3.5)
    subframes = _split_subframes(clean, gap_threshold_us=gap_thr)
    rep.subframe_count = len(subframes)
    if subframes and rep.te_short_us and rep.te_long_us:
        # Pick the median-length sub-frame (avoids truncated first/last repeats).
        ordered_sf = sorted(subframes, key=len)
        best_sf = ordered_sf[len(ordered_sf) // 2]
        coding, est_bits, preview = _classify_and_decode_subframe(
            best_sf, rep.te_short_us, rep.te_long_us
        )
        rep.coding_guess = coding
        rep.est_bits_per_frame = est_bits
        rep.bitstream_preview = preview
    elif rep.ratio is not None and rep.ratio == 1.0:
        rep.coding_guess = "NRZ / Uniform"

    # Match against KAT's protocol database (if available or provided).
    entries: Sequence[Dict] = []
    if db_entries is not None:
        entries = db_entries
        rep.kat_db_source = "memory"
        rep.kat_db_count = len(entries)
    else:
        db_path = find_kat_protocols_db(kat_path)
        if db_path is not None:
            entries = load_kat_protocols(db_path)
            rep.kat_db_source = str(db_path)
            rep.kat_db_count = len(entries)
    if entries:
        rep.hints = match_kat_protocols(rep, entries, top_n=5)

    # Actionable diagnostics.
    if rep.short_noise_pct >= 20.0:
        rep.diagnostics.append(
            f"High spike noise ({rep.short_noise_pct:.0f}% pulses <= {noise_cut:.0f} us) -> try enabling Denoise [d]."
        )
    if rep.subframe_count <= 1 and rep.duration_ms < 160.0:
        rep.diagnostics.append(
            f"Short capture ({rep.duration_ms:.0f} ms, {rep.subframe_count} frame) -> hold fob button ~0.3-0.5 s for 2-3 repeats."
        )
    if step_us and rep.te_short_us and (rep.te_short_us / float(step_us)) < 4.0:
        rep.diagnostics.append(
            f"Coarse step ({step_us:.1f} us vs TE {rep.te_short_us:.0f} us) -> try a smaller rxraw_step_us (e.g. 30-40)."
        )
    if rep.hints and rep.hints[0].note:
        rep.diagnostics.append(
            f"Top KAT match '{rep.hints[0].name}': {rep.hints[0].note}."
        )
    if not rep.hints and rep.kat_db_count > 0 and rep.te_short_us:
        rep.diagnostics.append(
            "No close KAT timing match -> check modulation (ASK vs FSK) or calibration overhead."
        )

    return rep


def inspect_sub_file(
    path: Path,
    *,
    step_us: Optional[float] = None,
    kat_path: str = "",
    db_entries: Optional[Sequence[Dict]] = None,
) -> InspectReport:
    """Parse a Flipper `.sub` file and run `inspect_pulses()` on it."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    freq_hz, preset_sub, pulses = parse.sub_to_pulses(text)
    preset_key = presets.preset_for_sub(preset_sub)
    return inspect_pulses(
        pulses,
        source_name=Path(path).name,
        freq_hz=freq_hz,
        preset_key=preset_key,
        step_us=step_us,
        kat_path=kat_path,
        db_entries=db_entries,
    )


def format_report(rep: InspectReport, max_width: int = 62) -> str:
    """Render an `InspectReport` as compact, Termux-friendly plain text."""
    lines: List[str] = []
    title = f"RAW Inspector: {rep.source_name}" if rep.source_name else "RAW Inspector"
    lines.append(title)
    lines.append("-" * min(max_width, 56))

    freq_s = f"{rep.freq_hz / 1e6:g} MHz" if rep.freq_hz else "? MHz"
    pre_s = f"{rep.preset_key} ({rep.mod_key})" if rep.preset_key else (rep.mod_key or "?")
    lines.append(f"RF: {freq_s} | {pre_s} | {rep.duration_ms:.1f} ms | {rep.total_pulses} pulses")
    bits_s = f"~{rep.est_bits_per_frame} bits/fr" if rep.est_bits_per_frame else "? bits/fr"
    lines.append(f"Duty: {rep.duty_pct:.0f}% | Repeats: {rep.subframe_count} | {bits_s}")

    if rep.te_short_us and rep.te_long_us:
        ratio_s = f" (1:{rep.ratio:.2f})" if rep.ratio else ""
        lines.append(
            f"TE: short ~{rep.te_short_us:.0f} us, long ~{rep.te_long_us:.0f} us{ratio_s}"
        )
    lines.append(f"Coding: {rep.coding_guess}")

    # Compact ASCII pulse-length histogram (top 6 data clusters + longest gap).
    if rep.clusters:
        lines.append("")
        lines.append("Pulse histogram (us):")
        shown = sorted(rep.clusters, key=lambda c: c.count, reverse=True)[:6]
        shown.sort(key=lambda c: c.center_us)
        peak = max(c.count for c in shown)
        bar_w = max(8, min(18, max_width - 34))
        for c in shown:
            n_bar = max(1, int(round(bar_w * c.count / float(peak))))
            bar = "█" * n_bar
            hl = "H" if c.low_count == 0 else ("L" if c.high_count == 0 else "H/L")
            lines.append(f"  {c.center_us:5.0f} us | {bar:<{bar_w}} | {c.count:3d} ({hl})")
        if rep.gap_clusters:
            top_gap = max(rep.gap_clusters, key=lambda c: c.count)
            lines.append(
                f"  {top_gap.center_us:5.0f} us | sync/gap ({top_gap.count}x)"
            )

    if rep.bitstream_preview:
        lines.append("")
        lines.append(f"Bits ({len(rep.bitstream_preview)} shown):")
        # Split into 32-bit chunks for narrow Termux screens.
        bs = rep.bitstream_preview
        for i in range(0, len(bs), 32):
            lines.append(f"  {bs[i:i + 32]}")

    lines.append("")
    if rep.hints:
        lines.append(f"Similar KAT protocols (db: {rep.kat_db_count}):")
        for idx, h in enumerate(rep.hints, 1):
            extra = f" [{h.note}]" if h.note else ""
            bits_tag = f" {h.bits}b" if h.bits else ""
            lines.append(
                f"  {idx}. {h.name} ({h.score:.0f}%) "
                f"{h.rf} {h.coding} {h.te_short}/{h.te_long}us{bits_tag}{extra}"
            )
    elif rep.kat_db_count == 0:
        lines.append("KAT protocol DB not found (clone KAT repo for protocol hints).")
    else:
        lines.append(f"Similar KAT protocols (db: {rep.kat_db_count}): none within +/-30% TE")

    if rep.diagnostics:
        lines.append("")
        lines.append("Tips:")
        for tip in rep.diagnostics:
            lines.append(f"  - {tip}")

    return "\n".join(lines)


@dataclass
class AutoFixResult:
    ok: bool
    decodes: List[katcli.Decode] = field(default_factory=list)
    method: str = ""
    scale_factor: float = 1.0
    fixed_sub_text: Optional[str] = None
    probes: int = 0
    error: Optional[str] = None


def _scale_pulses(pulses: Sequence[parse.Pulse], factor: float) -> List[parse.Pulse]:
    """Uniformly scale every pulse duration by `factor` (pure timing calibration fix)."""
    return [(bool(lvl), max(10, int(round(abs(int(d)) * factor)))) for lvl, d in pulses if int(d) != 0]


def _denoise_pulses(pulses: Sequence[parse.Pulse], min_us: float) -> List[parse.Pulse]:
    """Absorb short isolated noise spikes (<= `min_us`) into neighboring pulses while
    preserving total duration (same duration-preserving principle as `parse.denoise_runs`)."""
    out: List[Tuple[bool, int]] = []
    for lvl, dur in pulses:
        d = abs(int(dur))
        if d == 0:
            continue
        b = bool(lvl)
        if d <= min_us and out:
            prev_lvl, prev_d = out[-1]
            out[-1] = (prev_lvl, prev_d + d)
        elif out and out[-1][0] == b:
            prev_lvl, prev_d = out[-1]
            out[-1] = (prev_lvl, prev_d + d)
        else:
            out.append((b, d))
    return out


def _soft_snap_pulses(
    pulses: Sequence[parse.Pulse],
    te_short: float,
    te_long: float,
    tol: float = 0.28,
) -> List[parse.Pulse]:
    """Gently pull pulses already inside the short/long cluster tolerance toward
    `(te_short, te_long)` to reduce CC1101 quantization jitter. Leaves gaps and
    out-of-cluster pulses untouched."""
    s_lo, s_hi = te_short * (1.0 - tol), te_short * (1.0 + tol)
    l_lo, l_hi = te_long * (1.0 - tol), te_long * (1.0 + tol)
    # Prevent overlap if te_short and te_long are close (1:2).
    mid = 0.5 * (te_short + te_long)
    s_hi = min(s_hi, mid)
    l_lo = max(l_lo, mid)

    ti_s = max(10, int(round(te_short)))
    ti_l = max(10, int(round(te_long)))
    out: List[parse.Pulse] = []
    for lvl, dur in pulses:
        d = abs(int(dur))
        if d == 0:
            continue
        if s_lo <= d <= s_hi:
            out.append((bool(lvl), ti_s))
        elif l_lo <= d <= l_hi:
            out.append((bool(lvl), ti_l))
        else:
            out.append((bool(lvl), d))
    return out


def try_autofix_decode(
    pulses: Sequence[parse.Pulse],
    freq_hz: int,
    preset_sub_name: str,
    report: InspectReport,
    kat_path: str,
    *,
    step_us: Optional[float] = None,
    decode_fn: Optional[Callable[[str], Tuple[List[katcli.Decode], Optional[str]]]] = None,
) -> AutoFixResult:
    """Try safe timing/denoise corrections on temporary `.sub` copies and verify
    each candidate with `kat --decode`. Stops on the first verified KAT decode.

    Order of attempts (least invasive first):
      1. Pure spike denoise (if spike noise >= 5%).
      2. Pure time-scale toward top KAT protocol hints (fixes calibration drift).
      3. Denoise + time-scale toward top KAT protocol hints.
      4. Denoise + soft quantization snap toward top 2 KAT hints.
    """
    clean = [(bool(lvl), abs(int(d))) for lvl, d in pulses if int(d) != 0]
    if not clean:
        return AutoFixResult(ok=False, error="No pulses to fix.")

    run_decode = decode_fn or (lambda path_str: katcli.decode(kat_path, path_str))
    noise_cut = max(110.0, 2.1 * float(step_us)) if step_us else 110.0
    denoised = _denoise_pulses(clean, noise_cut)

    attempts: List[Tuple[str, float, List[parse.Pulse]]] = []
    if report.short_noise_pct >= 5.0 and len(denoised) < len(clean):
        attempts.append(("denoise", 1.0, denoised))

    seen_te: set = set()
    if report.te_short_us and report.te_short_us > 0:
        for hint in report.hints[:4]:
            key = (hint.te_short, hint.te_long)
            if key in seen_te:
                continue
            seen_te.add(key)
            scale = float(hint.te_short) / float(report.te_short_us)
            if 0.70 <= scale <= 1.38 and abs(scale - 1.0) >= 0.03:
                attempts.append((
                    f"scale x{scale:.2f} ({hint.name})",
                    scale,
                    _scale_pulses(clean, scale),
                ))
                if len(denoised) < len(clean):
                    attempts.append((
                        f"denoise + scale x{scale:.2f} ({hint.name})",
                        scale,
                        _scale_pulses(denoised, scale),
                    ))

    # Final pass: soft-snap quantization jitter toward top 2 hints.
    seen_snap: set = set()
    for hint in report.hints[:2]:
        key = (hint.te_short, hint.te_long)
        if key in seen_snap:
            continue
        seen_snap.add(key)
        base = denoised if len(denoised) < len(clean) else clean
        scale = (
            float(hint.te_short) / float(report.te_short_us)
            if (report.te_short_us and report.te_short_us > 0) else 1.0
        )
        scaled_base = _scale_pulses(base, scale) if (0.70 <= scale <= 1.38) else base
        attempts.append((
            f"soft-snap ({hint.name} {hint.te_short}/{hint.te_long}us)",
            scale if 0.70 <= scale <= 1.38 else 1.0,
            _soft_snap_pulses(scaled_base, hint.te_short, hint.te_long),
        ))

    if not attempts:
        return AutoFixResult(ok=False, error="No correction candidates (no KAT hints or spike noise).")

    probes = 0
    with tempfile.TemporaryDirectory(prefix="catsub_autofix_") as tmpdir:
        tmp_sub = Path(tmpdir) / "probe.sub"
        for label, scale, cand_pulses in attempts:
            probes += 1
            sub_text = parse.pulses_to_sub(cand_pulses, freq_hz, preset_sub_name)
            tmp_sub.write_text(sub_text, encoding="utf-8")
            decodes, err = run_decode(str(tmp_sub))
            if err:
                return AutoFixResult(ok=False, probes=probes, error=err)
            if decodes:
                return AutoFixResult(
                    ok=True,
                    decodes=decodes,
                    method=label,
                    scale_factor=scale,
                    fixed_sub_text=sub_text,
                    probes=probes,
                )
    return AutoFixResult(ok=False, probes=probes, error="KAT still did not decode after corrections.")


def format_autofix(res: AutoFixResult, current_eff_step_us: Optional[float] = None) -> str:
    """Format an `AutoFixResult` for display in Live Read or CLI dialogs."""
    if not res.ok:
        return f"Auto-fix failed after {res.probes} probe(s): {res.error or 'no match'}"
    lines = [
        f"Auto-fix SUCCEEDED ({res.method}, {res.probes} probe(s))!",
    ]
    for i, dec in enumerate(res.decodes, 1):
        lines.append(f"  {i}. {dec}")
    if current_eff_step_us and abs(res.scale_factor - 1.0) >= 0.03:
        suggested = current_eff_step_us * res.scale_factor
        delta = suggested - current_eff_step_us
        lines.append(
            f"Calibration hint: effective step ~{suggested:.2f} us "
            f"({delta:+.2f} us vs current {current_eff_step_us:.2f} us)."
        )
    return "\n".join(lines)


def suggested_overhead_us(
    step_us: int,
    current_overhead_us: float,
    scale_factor: float,
) -> float:
    """Compute the new `overhead_us` that produces `effective_step * scale_factor`."""
    cur_eff = float(step_us) + float(current_overhead_us)
    new_eff = cur_eff * float(scale_factor)
    return round(new_eff - float(step_us), 2)


