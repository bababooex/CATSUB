"""CATSUB command line - a menu driven front end for the CC1101 tool.

Launch either way:
    python -m catsub.cli
    python catsub/cli.py          (works from the repository folder)

UI backend is picked at runtime: whiptail -> dialog -> curses -> plain text
(override with the CATSUB_UI environment variable). Nothing is terminal
specific, so the same menu works in Termux, over ssh or in a pipe.

What changed in v0.2 (the three things that made the tool feel broken):
  * the capture window and the calibration now run behind a visible countdown
    ("press and hold the fob NOW") and the rxraw command is issued exactly when
    that countdown hits zero, so the press cannot land before the recording;
  * every frame found in the window is listed in one block, with sample counts
    and a marker on the most frequent length (= a clean repetition), and that
    list is what the frame chooser shows;
  * replay shows the frequency that is about to be used (the .sub file and the
    settings can disagree) and lets you pick; `setmhz` is applied last.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional, Tuple

try:  # package import (python -m catsub.cli)
    from . import autocal, capture, config, liveread, parse, presets, replay, ui
    from .serialio import Radio, RadioError
except ImportError:  # flat import (python catsub/cli.py)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import autocal
    import capture
    import config
    import liveread
    import parse
    import presets
    import replay
    import ui
    from serialio import Radio, RadioError


# Sentinel returned by the save dialog when the user wants a new capture.
RETRY = object()


# ------------------------------- small helpers -------------------------------

def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _work(cfg) -> Path:
    path = Path(cfg.work_dir).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write(cfg, name: str, text: str) -> Path:
    path = Path(name)
    if not path.is_absolute():
        path = _work(cfg) / name
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return path


def _tx_meta_path(sub_path: Path) -> Path:
    return sub_path.with_name(sub_path.name + ".step.json")


def _write_tx_meta(sub_path: Path, step_us: float,
                   overhead_us: Optional[float] = None) -> None:
    """Tag a saved .sub with the step it was captured/built at (and the overhead
    that was in effect then).

    Without this, replay would always use whatever cfg.effective_step_us happens
    to be in Settings at the time you replay, which may not match the protocol
    this particular capture needs (see "What to tune" in the README) - each
    .sub carries its own step instead.

    `overhead_us` is frozen alongside the step because the two are a pair: the
    step is raw + overhead, and replay must subtract the SAME overhead back out
    to recover the raw argument (replay.tx_plan). Without freezing it, changing
    overhead_us in Settings between capture and replay silently skews the TX
    timing of this file. Best-effort: a write failure here must not stop the save.
    """
    meta = {"step_us": step_us}
    if overhead_us is not None:
        meta["overhead_us"] = overhead_us
    try:
        import json
        _tx_meta_path(sub_path).write_text(json.dumps(meta), encoding="utf-8")
    except OSError:
        pass


def _read_tx_meta(sub_path: Path) -> Optional[Tuple[float, Optional[float]]]:
    """The (step, overhead) tagged onto `sub_path` by `_write_tx_meta`, or None
    (no tag, unreadable, or no numeric step). The overhead is None for an
    old-format tag that only stored the step - the caller then falls back to the
    live calibrated overhead, the pre-fix behaviour."""
    meta_path = _tx_meta_path(sub_path)
    if not meta_path.exists():
        return None
    try:
        import json
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        step = data.get("step_us")
        if step is None:
            return None
        overhead = data.get("overhead_us")
        return float(step), (float(overhead) if overhead is not None else None)
    except (OSError, ValueError, TypeError):
        return None


def _raw_dump(cap, cfg, label: str) -> str:
    preset = cap.preset or cfg.preset
    header = [
        "# CATSUB raw capture",
        f"# source: {label}",
        f"# time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"# frequency: {cap.freq_mhz or cfg.freq_mhz:g} MHz",
        f"# preset: {preset}",
        f"# rxraw step: {cap.step_us} us"
        f" (effective {cap.step_us + cfg.overhead_for(preset)} us)",
        f"# window: {cap.seconds:g} s",
        f"# runs: {cap.report.get('runs', 0)}",
        f"# samples: {cap.report.get('total_samples', 0)}",
        f"# frames: {len(cap.frames)}",
        "",
    ]
    return "\n".join(header) + cap.hex_text.strip() + "\n"


def _run_with_progress(title: str, text: str, seconds: float, func,
                       lead_in: float = 0.0,
                       cue: str = ui.CUE_PRESS):
    """Countdown -> `func()` -> progress bar, in one uninterrupted flow.

    `func` is started by the UI at the exact moment the countdown reaches zero
    (that is the moment `rxraw` is written), so "press when it says GO" is
    really what happens. Returns None when the operator cancelled the countdown
    before anything was recorded.
    """
    box: dict = {}
    done = threading.Event()
    threads: List[threading.Thread] = []

    def worker() -> None:
        try:
            box["value"] = func()
        except BaseException as exc:  # re-raised in the calling thread
            box["error"] = exc
        finally:
            done.set()

    def start() -> None:
        if threads:
            return
        thread = threading.Thread(target=worker, daemon=True)
        threads.append(thread)
        thread.start()

    completed = ui.progress(title, text, float(seconds), done=done,
                            lead_in=float(lead_in), on_lead_end=start, cue=cue)
    if not threads:
        if not completed:
            return None          # cancelled before GO: nothing was recorded
        start()
    threads[0].join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


class Session:
    """Lazily opened serial port, shared by all menu entries."""

    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self._radio: Optional[Radio] = None

    def radio(self):
        if self._radio is None:
            self._radio = Radio(self.cfg.port, self.cfg.baud)
            self._radio.open()
        return self._radio

    def drop(self) -> None:
        if self._radio is not None:
            try:
                self._radio.close()
            except Exception:
                pass
            self._radio = None

    def close(self) -> None:
        self.drop()


# ----------------------------- frequency / preset ----------------------------

def pick_frequency(cfg, default_mhz: Optional[float] = None) -> Optional[float]:
    current = float(default_mhz if default_mhz is not None else cfg.freq_mhz)
    items = [f"{freq:g} MHz" for freq in presets.COMMON_FREQS_MHZ]
    items.append("Other frequency...")
    items.append(f"Keep {current:g} MHz")
    index = ui.menu(
        "Frequency",
        items,
        f"Current: {current:g} MHz\nPick a band or type your own value.",
        default=len(items) - 1,
    )
    if index is None:
        return None
    if index == len(items) - 1:
        return current
    if index == len(items) - 2:
        value = ui.ask_float("Frequency in MHz", default=current)
        if value is None:
            return None
        freq = float(value)
    else:
        freq = float(presets.COMMON_FREQS_MHZ[index])
    if not presets.in_cc1101_band(freq):
        ui.msg(
            "Frequency warning",
            f"{freq:g} MHz is outside the usable CC1101 bands "
            f"({presets.format_band_hint()}).\n\n"
            "The capture will probably be empty. Continuing anyway.",
        )
    return freq


def pick_preset(cfg, default_preset: Optional[str] = None) -> Optional[str]:
    current = default_preset if default_preset is not None else cfg.preset
    keys = list(presets.PRESETS)
    items = [f"{key}  ({presets.sub_name(key)})" for key in keys]
    items.append(f"Keep {current}")
    default = len(items) - 1
    index = ui.menu(
        "Preset",
        items,
        f"Current: {current}\nModulation / bandwidth profile used by the firmware.",
        default=default,
    )
    if index is None:
        return None
    if index == len(items) - 1:
        return current
    return keys[index]


# ----------------------------- frame selection -------------------------------

def analyse_capture(cap, cfg) -> dict:
    """Denoise, report, and pick the frame worth converting.

    Everything the dialogs need is computed once here (the old code re-ran
    frame_report() for every frame on every redraw of the menu).
    """
    step = float(cap.step_us)
    if getattr(cfg, "denoise_enabled", False):
        min_samples = int(getattr(cfg, "denoise_min_samples", 2))
        frames = [parse.denoise_runs(frame, min_samples=min_samples) for frame in cap.frames]
    else:
        frames = [list(frame) for frame in cap.frames]
    removed = sum(len(raw) - len(clean) for raw, clean in zip(cap.frames, frames))
    reports, repeated = parse.frame_catalog(frames, step)
    usable = [i for i, rep in enumerate(reports) if not rep["silent"]]

    # A frame with the most frequent length (a pure repetition) wins; noise
    # blips made of a single run are never suggested.
    suggested = parse.suggest_frame(reports, repeated)

    # Advice must judge the denoised signal: one 1-sample spike used to trigger
    # "the resolution is coarse" even when the frame itself was clean.
    advice_report = dict(cap.report)
    if usable:
        advice_report["min_run_samples"] = min(
            reports[i]["min_run_samples"] for i in usable)
    return {
        "step": step,
        "frames": frames,
        "reports": reports,
        "repeated": repeated,
        "usable": usable,
        "suggested": suggested,
        "catalog": parse.format_frame_catalog(frames, step, reports, repeated),
        "advice": parse.resolution_advice(advice_report),
        "denoised_runs": removed,
    }


def _is_transmission_report(report: dict) -> bool:
    """A single-run frame is a noise blip, not a transmission (mirrors
    parse._is_transmission, kept local so this UI logic does not reach into
    parse's private helper)."""
    return not report["silent"] and report["runs"] >= 2


def _choose_frame(info: dict, title: str = "Frame to convert") -> Optional[int]:
    """Pick a frame.

    Two steps, both aimed at "press the fob once, it is obvious what it is"
    (the Flipper experience), instead of scrolling a wall of near-duplicate
    candidates:

    1. A dominant repeated length (more than half the real candidates) is
       offered as a single yes/no - the common case needs no list at all.
    2. Otherwise: one scrollable menu entry per DISTINCT length (N identical
       repeats of the same press collapse into one entry, labelled with all
       their original frame numbers (#5, #11, ...), instead of N near-
       duplicate rows - that, not the dialog's size, was most of why the old
       list did not fit), with noise blips (single-run frames) dropped
       unless nothing else is left to choose from.
    """
    reports = info["reports"]
    suggested = info["suggested"]
    repeated = info.get("repeated")
    if suggested is None:
        ui.msg("No signal", "No frame with a carrier was found.")
        return None

    candidates = [i for i, rep in enumerate(reports) if _is_transmission_report(rep)]
    if not candidates:
        candidates = [i for i, rep in enumerate(reports) if not rep["silent"]]
    if not candidates:
        ui.msg("No signal", "No frame with a carrier was found.")
        return None

    groups: Dict[int, List[int]] = {}
    for i in candidates:
        groups.setdefault(reports[i]["total_samples"], []).append(i)

    if repeated is not None and repeated in groups:
        votes = len(groups[repeated])
        if votes >= max(2, (len(candidates) + 1) // 2):
            if ui.confirm(
                title,
                f"Found a repeated signal: {votes} identical copies, "
                f"{parse.describe_frame_report(reports[suggested])}.\n\n"
                "Use it? (No shows every candidate instead.)",
                default=True,
            ):
                return suggested

    # Newest-looking first: most copies, then most runs - matches what
    # suggest_frame() would pick, so the default lands on the same entry.
    ordered = sorted(
        groups.items(),
        key=lambda kv: (len(kv[1]), reports[kv[1][0]]["runs"]),
        reverse=True,
    )
    items: List[str] = []
    representative: List[int] = []
    for length, indices in ordered:
        # Pick suggested itself as the representative when it is in this
        # group, not always indices[0] - otherwise converting the group that
        # contains the suggested frame could silently convert a different
        # (same-length) frame instead, and the pre-highlighted default below
        # would not actually be the suggested entry.
        rep_index = suggested if suggested in indices else indices[0]
        rep = reports[rep_index]
        shown = [f"#{i + 1}" for i in indices[:4]]
        if len(indices) > 4:
            shown.append(f"+{len(indices) - 4} more")
        items.append(
            f"{', '.join(shown)}: {rep['runs']} runs, {length} samples "
            f"(~{rep['duration_us'] / 1000:.1f} ms)"
        )
        representative.append(rep_index)
    default_pos = representative.index(suggested) if suggested in representative else 0
    choice = ui.menu(title, items, "Pick the candidate to convert.", default=default_pos)
    if choice is None:
        return None
    return representative[choice]


# ------------------------------- save dialog ---------------------------------

def _save_frame(frame, cap, cfg, label: str) -> Optional[Path]:
    """Turn one frame into a .sub file, asking for the effective step.

    Uses cap.freq_mhz/cap.preset throughout - what THIS capture actually used
    (a one-off override, or the Settings default at the time) - never cfg's
    current values, which may have moved on to a different fob/preset since."""
    step = float(cap.step_us)
    preset = cap.preset or cfg.preset
    effective = step + cfg.overhead_for(preset)
    report = parse.frame_report(frame, step)
    value = ui.ask_float(
        "Effective step in us",
        f"Frame: {report['runs']} runs, {report['total_samples']} samples, "
        f"{report['duration_us'] / 1000.0:.1f} ms, "
        f"shortest run {report['min_run_samples']} sample(s)\n\n"
        f"Effective step = rxraw step ({step:g}) + firmware overhead for "
        f"{preset} ({cfg.overhead_for(preset):g}) = {effective:g} us.\n"
        "Fine tune it if KAT does not decode the result.",
        effective,
    )
    if value is None:
        return None
    if value <= 0:
        ui.msg("Invalid step", "The step must be greater than zero.")
        return None

    pulses = parse.runs_to_pulses(frame, float(value))
    if not pulses:
        ui.msg("Nothing to save", "This frame has no pulses.")
        return None
    freq_mhz = cap.freq_mhz or cfg.freq_mhz
    freq_hz = int(round(freq_mhz * 1e6))
    sub_text = parse.pulses_to_sub(pulses, freq_hz, presets.sub_name(preset))
    name = f"sub_{freq_mhz:g}MHz_{preset}_{_stamp()}.sub"
    path = _write(cfg, name, sub_text)
    # Freeze the overhead implied by the chosen effective step (value - raw rxraw
    # step), not cfg.overhead_us: if the user fine-tuned `value` above, this still
    # reconstructs the exact raw argument the capture used when replay subtracts it.
    _write_tx_meta(path, float(value), float(value) - step)
    ui.msg(
        "Saved",
        f"{path}\n\n{len(pulses)} pulses, step {float(value):g} us, "
        f"{freq_mhz:g} MHz, preset {preset}\n"
        f"(source: {label})",
    )
    return path


def save_frame_interactive(cap, cfg, label: str = "capture", allow_retry: bool = True):
    """Save dialog that never throws a capture away.

    The raw hex dump is written to the work directory *before* anything is
    asked, so a wrong choice, a bad window or an empty buffer can always be
    recovered. Returns ("saved", path), ("raw", path), RETRY or None.
    """
    info = analyse_capture(cap, cfg)
    raw_path = _write(cfg, f"raw_{_stamp()}.hex", _raw_dump(cap, cfg, label))
    frames = info["frames"]
    suggested = info["suggested"]

    header = [f"Raw dump saved to:\n{raw_path}", ""]
    if info["advice"]:
        header.append(f"Note: {info['advice']}")
        header.append("")
    if info["denoised_runs"]:
        header.append(f"({info['denoised_runs']} noise spike(s) removed "
                      "before the frame numbers below)")
        header.append("")
    if suggested is None:
        header.append("No frame with a carrier was found in this window.")
    body = "\n".join(header) + "\n" + info["catalog"]

    while True:
        items: List[str] = []
        actions: List[str] = []
        if suggested is not None:
            items.append(f"Convert frame {suggested + 1} (suggested)")
            actions.append("suggested")
            items.append("Choose another frame...")
            actions.append("choose")
        items.append("Show raw hex dump")
        actions.append("show")
        items.append("Save raw dump only")
        actions.append("raw")
        if allow_retry:
            items.append("Capture again")
            actions.append("retry")
        items.append("Discard")
        actions.append("discard")

        index = ui.menu("Save capture", items, body,
                        default=0 if suggested is not None else len(items) - 1)
        if index is None:  # cancel == keep the raw dump, touch nothing else
            return ("raw", raw_path)
        action = actions[index]

        if action == "show":
            ui.textbox("Raw hex dump", str(raw_path))
            continue
        if action == "raw":
            ui.msg("Raw dump kept", f"{raw_path}\n\nImport it later with "
                                    "\"Import hex dump -> .sub\".")
            return ("raw", raw_path)
        if action == "retry":
            return RETRY
        if action == "discard":
            if ui.confirm("Discard", f"Delete the raw dump?\n{raw_path}",
                          default=False):
                try:
                    raw_path.unlink()
                except OSError:
                    pass
                return None
            continue

        if action == "suggested":
            chosen = suggested
        else:
            chosen = _choose_frame(info)
            if chosen is None:
                continue

        path = _save_frame(frames[chosen], cap, cfg, label)
        if path is not None:
            return ("saved", path)
        continue  # cancelled the step prompt -> back to the frame menu


# --------------------------------- commands ----------------------------------

def cmd_capture(session: Session) -> None:
    cfg = session.cfg
    last_freq: Optional[float] = None
    last_preset: Optional[str] = None
    while True:
        freq = pick_frequency(cfg, last_freq)
        if freq is None:
            return
        preset = pick_preset(cfg, last_preset)
        if preset is None:
            return
        last_freq, last_preset = freq, preset
        seconds = ui.ask_float("Capture window in seconds", default=4.0)
        if seconds is None or seconds <= 0:
            return
        step = ui.ask_int(
            f"rxraw step in us (Enter = {cfg.step_for(preset)})",
            default=cfg.step_for(preset),
            lo=10, hi=2000,
        )
        if step is None:
            return

        # freq/preset here are one-off, for THIS capture only - not written
        # back to cfg/Settings (capture()/configure_rx take them as explicit
        # overrides instead), so a quick capture on a different fob does not
        # silently become the new Settings default.
        lead = float(getattr(cfg, "press_lead_s", 3.0))
        ui.msg(
            "Get ready",
            f"Press and hold the fob button down for the WHOLE window.\n\n"
            f"Window: {seconds:g} s, {freq:g} MHz, preset {preset}, "
            f"step {step} us (effective {step + cfg.overhead_for(preset)} us).\n\n"
            f"After you press OK a {lead:g} s countdown starts. Start pressing "
            f"when it says GO - the recording begins at that exact moment.",
        )
        try:
            cap = _run_with_progress(
                "Capturing", f"{freq:g} MHz, sampling every {step} us",
                float(seconds),
                lambda: capture.capture(session.radio(), cfg, float(seconds), step,
                                        freq_mhz=freq, preset=preset),
                lead_in=lead,
                cue="PRESS AND HOLD THE FOB BUTTON NOW",
            )
        except RadioError as exc:
            session.drop()
            ui.msg("Radio error", str(exc))
            return

        if cap is None:  # countdown cancelled
            return

        if not cap.frames or not cap.usable:
            ui.msg(
                "Nothing captured",
                f"No carrier was found in {cap.report.get('total_samples', 0)} "
                f"samples.\n\nCheck the frequency ({freq:g} MHz), the preset "
                f"({preset}) and that the fob was pressed during the window.",
            )
            continue

        result = save_frame_interactive(cap, cfg, label="rxraw capture")
        if result is RETRY:
            continue
        _after_save(session, result)
        return


def cmd_capture_recraw(session: Session) -> None:
    """Single triggered capture (recraw) alongside the main rxraw time
    window (cmd_capture). recraw's own trigger still has no debounce, so
    this retries on the host side when a result looks like a false
    trigger rather than a real press (see capture._looks_like_signal).

    Not recommended for fast FSK presets: GDO0 there is an FM discriminator's
    output, which has no quiet idle state without a carrier - it toggles on
    thermal noise alone (unlike ASK's envelope detector, which rests low with
    no carrier). recraw's "trigger on the first HIGH" can fire on that noise
    before the fob is even pressed, and the host-side retry cannot always
    tell real signal from discriminator noise. rxraw (cmd_capture) tends to
    work better there."""
    cfg = session.cfg
    last_freq: Optional[float] = None
    last_preset: Optional[str] = None
    while True:
        freq = pick_frequency(cfg, last_freq)
        if freq is None:
            return
        preset = pick_preset(cfg, last_preset)
        if preset is None:
            return
        last_freq, last_preset = freq, preset
        step = ui.ask_int(
            f"rxraw step in us (Enter = {cfg.step_for(preset)})",
            default=cfg.step_for(preset), lo=10, hi=2000,
        )
        if step is None:
            return
        attempts = ui.ask_int("Retries on a bad-looking capture", default=5, lo=1, hi=10)
        if attempts is None:
            return

        # One-off override for THIS capture only - not written back to cfg/
        # Settings (same reasoning as cmd_capture).
        warning = ""
        if presets.mod_key(preset) == "FSK":
            warning = (
                "\n\n! FSK preset: recraw is not recommended here, due to thermal "
                "noise and calibration - GDO0 is an FM discriminator output with "
                "no quiet idle state, so it can toggle on noise alone with or "
                "without the fob, and recraw's trigger (first HIGH on GDO0) can "
                "fire on that. rxraw (the main Capture menu entry) tends to work "
                "better for FSK presets."
            )
        ui.msg(
            "recraw",
            "Single triggered capture (recraw) - an alternative to the main "
            "rxraw time window.\n\n"
            f"{freq:g} MHz, preset {preset}, step {step} us "
            f"(effective {step + cfg.overhead_for(preset)} us).\n\n"
            "recraw's own trigger has no debounce - a stray noise sample can "
            "still start it, and every attempt rearms it within milliseconds "
            "of the last, far faster than you can react. A countdown runs "
            "next so your press has a fair chance of landing after it, "
            "instead of racing the very first attempt." + warning,
        )
        # Without this, OK -> recraw was near-instant: recraw's trigger (no
        # debounce, fires on the first HIGH sample) usually caught ambient
        # noise before the operator could even reach for the fob, and every
        # automatic retry rearmed just as fast (same lead-in cmd_capture
        # already uses for rxraw, see module docstring's v0.2 note: "the
        # press cannot land before the recording"). This alone did not fix
        # the always-few-runs capture on at least one board - see
        # config.Config.press_lead_s's neighbouring comment for what that
        # turned out to be.
        lead = float(getattr(cfg, "press_lead_s", 3.0))
        ui.lead_in("recraw", "Get ready - press and hold the fob button.", lead)
        # recraw's wait is a blocking, indeterminate-length trigger wait, not
        # a fixed window - it does not fit ui.progress()'s gauge (built for
        # cmd_capture's known-length rxraw window, driven by a background
        # thread + threading.Event). Keep this simple: no live gauge, just
        # report the attempt count once it is over.
        attempt_state = {"n": 0}

        def _note(n: int, total: int) -> None:
            attempt_state["n"] = n

        try:
            cap = capture.capture_recraw_with_retry(
                session.radio(), cfg, max_attempts=attempts, step_us=step,
                freq_mhz=float(freq), preset=preset, on_attempt=_note,
            )
        except RadioError as exc:
            session.drop()
            ui.msg("Radio error", str(exc))
            return

        if not cap.frames or not cap.usable:
            ui.msg(
                "Nothing captured",
                f"{attempt_state['n']} attempt(s), still no usable signal.\n\n"
                f"Check the frequency ({freq:g} MHz), the preset ({preset}) "
                "and the timing of the press - or use the main rxraw "
                "capture instead, which has no trigger to miss.",
            )
            continue

        result = save_frame_interactive(cap, cfg, label="recraw capture")
        if result is RETRY:
            continue
        _after_save(session, result)
        return


def cmd_import_hex(session: Session) -> None:
    cfg = session.cfg
    files = sorted(_work(cfg).glob("*.hex"))
    items = [path.name for path in files]
    items.append("Other file or paste hex...")
    index = ui.menu("Import hex dump", items,
                    "Turn a saved raw dump into a .sub file.")
    if index is None:
        return

    if index == len(files):
        name = ui.ask("Path to a .hex file (empty = paste text)", "")
        if name is None:
            return
        path = Path(name).expanduser() if name else None
        if path is not None and path.exists():
            text = path.read_text(encoding="utf-8", errors="replace")
        else:
            text = ui.ask("Paste the hex dump", "")
            if not text:
                return
    else:
        path = files[index]
        text = path.read_text(encoding="utf-8", errors="replace")
    text = "\n".join(ln for ln in text.splitlines()
                     if not ln.lstrip().startswith("#"))
    payload = capture.hex_payload(text)
    if not payload:
        ui.msg("Empty dump", "No hex bytes were found in that file.")
        return
    step = ui.ask_int(
        f"rxraw step the dump was captured with (Enter = {cfg.step_for()})",
        default=cfg.step_for(),
        lo=10, hi=2000,
    )
    if step is None:
        return

    runs = parse.hex_to_runs(payload)
    cap = capture.Capture(
        runs=runs,
        frames=parse.split_frames(runs, getattr(cfg, "min_gap_samples", 400)),
        hex_text=payload,
        step_us=int(step),
        seconds=0.0,
        report=parse.capture_report(runs, cfg.buffer_bytes),
        freq_mhz=cfg.freq_mhz,
        preset=cfg.preset,
    )
    result = save_frame_interactive(cap, cfg, label=f"import {getattr(path, 'name', 'pasted')}",
                                    allow_retry=False)
    _after_save(session, result)


def cmd_replay(session: Session) -> None:
    cfg = session.cfg
    subs = sorted(_work(cfg).glob("*.sub"))
    items = [path.name for path in subs]
    items.append("Other path...")
    index = ui.menu("Replay .sub", items,
                    "Transmit a .sub file with the CC1101.")
    if index is None:
        return
    if index == len(subs):
        name = ui.ask("Path to .sub file", "")
        if not name:
            return
        path = Path(name).expanduser()
    else:
        path = subs[index]
    if not path.exists():
        ui.msg("Missing file", str(path))
        return

    text = path.read_text(encoding="utf-8", errors="replace")
    # A capture tags its own saved .sub with the step it was built at (see
    # _write_tx_meta) - prefer that over whatever is in Settings right now,
    # since each protocol may need its own resolution (see README).
    tagged = _read_tx_meta(path)
    tagged_step = tagged[0] if tagged else None
    tagged_overhead = tagged[1] if tagged else None
    try:
        sample = replay.tx_plan(text, cfg, step_us=tagged_step, step_source="tag",
                                overhead_us=tagged_overhead)
    except Exception as exc:
        ui.msg("Cannot read .sub", f"{path.name}: {exc}")
        return

    # The .sub and the settings can disagree - that is how a fob captured at
    # one frequency gets replayed on another. Make the choice explicit.
    file_mhz = sample.freq_hz / 1e6
    cfg_mhz = float(cfg.freq_mhz)
    use_file_freq = True
    override_mhz: Optional[float] = None
    if abs(file_mhz - cfg_mhz) > 0.001 or not presets.in_cc1101_band(file_mhz):
        # File frequency is the default/recommended choice: a .sub is normally replayed as
        # captured, and Settings' frequency is whatever happens to be selected for the NEXT
        # capture, not necessarily what this particular file needs.
        choice = ui.menu(
            "Transmit frequency",
            [f"Use {file_mhz:g} MHz (from the .sub file)",
             f"Use {cfg_mhz:g} MHz (settings)",
             "Other frequency..."],
            f"The .sub file says {file_mhz:g} MHz.\n"
            f"The settings say {cfg_mhz:g} MHz.\n\n"
            "The CC1101 transmits exactly where `setmhz` points it, so pick "
            "the carrier you actually want on the air.",
            default=0,
        )
        if choice is None:
            return
        if choice == 1:
            use_file_freq = False          # use the frequency from settings
        elif choice == 2:
            value = ui.ask_float("Transmit frequency in MHz", default=cfg_mhz)
            if value is None:
                return
            override_mhz = float(value)
            use_file_freq = False

    try:
        plan = replay.tx_plan(text, cfg, freq_mhz=override_mhz,
                              use_file_freq=use_file_freq,
                              step_us=tagged_step, step_source="tag",
                              overhead_us=tagged_overhead)
    except Exception as exc:
        ui.msg("Cannot read .sub", f"{path.name}: {exc}")
        return

    body = (
        f"File: {path.name}\n"
        f"Transmitting on: {parse.format_mhz(plan.freq_hz)} "
        f"(from {plan.freq_source})\n"
        f"preset {plan.preset_key}, {plan.pulses} pulses -> {plan.bits} bits "
        f"-> {plan.bytes_total} bytes\n"
        f"{len(plan.chunks)} addraw chunk(s), {plan.duration_ms:.1f} ms\n"
        f"step {plan.step_us:g} us (from {plan.step_source}), "
        f"sending playraw {plan.firmware_step_us:g} (overhead subtracted - see README)"
    )
    if plan.warnings:
        body += "\n\n" + "\n".join(f"! {w}" for w in plan.warnings)
    if not ui.confirm("Transmit", body + "\n\nSend it now?"):
        return
    try:
        radio = session.radio()
        replay.transmit(radio, cfg, text, plan=plan)
        reported = getattr(radio, "read_frequency_mhz", lambda: None)()
    except RadioError as exc:
        session.drop()
        ui.msg("Radio error", str(exc))
        return
    except Exception as exc:
        ui.msg("Transmit failed", f"{type(exc).__name__}: {exc}")
        return

    check = ""
    if reported is not None:
        check = f"\nFirmware reports: {reported:g} MHz"
        if abs(reported - plan.freq_mhz) > 0.01:
            check += ("\n\n! That is not what was requested - the sketch may not "
                      "understand `setmhz <MHz>` with a decimal point.")
    ui.msg("Sent", f"{plan.pulses} pulses transmitted from {path.name} at "
                   f"{parse.format_mhz(plan.freq_hz)}.{check}")


def _calibration_pool(cap, cfg, pool_peers: bool = True) -> Optional[tuple]:
    """Pick a frame to calibrate from and optionally pool it with its peers
    (frames of the same length, i.e. the same repeated press) for a more
    reliable quantum estimate than a single frame gives - see estimate_quantum's
    docstring on why a single frame of a coarse capture can alias onto a 2x
    harmonic. Pass pool_peers=False when feeding a decoder (KAT sweep), which
    needs a single clean frame without gapless concatenation.
    Shared by cmd_calibrate. Shows its own ui.msg and
    returns None on any failure, else (frame index, runs)."""
    info = analyse_capture(cap, cfg)
    best = info["suggested"]
    if best is None:
        ui.msg("No signal", "No frame with a carrier was found in this window.")
        return None
    choice = ui.menu(
        "Frame to calibrate",
        [f"Frame {best + 1} (suggested)", "Choose another frame..."],
        "Pick the frame with the cleanest repetition.\n\n" + info["catalog"],
        default=0,
    )
    if choice is None:
        return None
    if choice == 1:
        best = _choose_frame(info, "Frame to calibrate")
        if best is None:
            return None

    runs = info["frames"][best]
    if not runs:
        ui.msg("No signal", "That frame holds no pulses.")
        return None
    if not pool_peers:
        return best, runs
    # Measure across the repeats of the same press, not just one frame: a
    # single frame of a coarse capture is ambiguous (a 2x harmonic explains it
    # just as well and would report a healthy step when it is far too big).
    span = sum(run[1] for run in runs) or 1
    peers = [f for f in info["frames"]
             if f and 0.75 <= (sum(run[1] for run in f) or 1) / span <= 1.33]
    pool = [run for frame in peers for run in frame] if len(peers) > 1 else runs
    return best, pool


def _cmd_calibrate_loop_rate(session: Session) -> None:
    """Auto-calibrate rxraw loop overhead from host wall-clock timing (no fob/SDR)."""
    cfg = session.cfg
    step = cfg.step_for()
    ui.msg(
        "Auto: Measure firmware loop rate",
        "Measures the real sampling period of rxraw step_us directly from your PC/phone\n"
        "clock while the Arduino streams samples - no fob and no SDR needed!\n\n"
        f"Current preset: {cfg.preset} ({presets.mod_key(cfg.preset)})\n"
        f"Current rxraw step: {step} us @ {cfg.baud} baud\n"
        f"Current overhead:   {cfg.overhead_for():g} us\n\n"
        "This measures the firmware + UART loop overhead and checks whether your\n"
        "baud rate is keeping up. Use KAT sweep then to trim FSK protocols, if needed.\n",
    )
    seconds = ui.ask_float("Measurement duration in seconds", default=7.0)
    if seconds is None or seconds <= 0:
        return
    try:
        res = _run_with_progress(
            "Measuring loop rate",
            f"Streaming rxraw {step} for {seconds:g} s (no need to press anything)...",
            float(seconds),
            lambda: autocal.run_loop_rate_calibration(
                session.radio(), cfg, seconds=float(seconds), step_us=step
            ),
            lead_in=0.0,
        )
    except RadioError as exc:
        session.drop()
        ui.msg("Radio error", str(exc))
        return
    if res is None:
        ui.msg(
            "Measurement failed",
            "Not enough hex data arrived during the window to measure the stream rate.\n"
            "Check the serial connection, baud rate, and that your firmware supports `rxraw`.",
        )
        return

    mod = presets.mod_key(cfg.preset)
    lines = [
        f"Stream mode:           {res.mode}",
        f"rxraw step sent:       {res.step_us} us",
        f"Measured effective:    {res.effective_step_us:.2f} us  "
        f"({res.bits_per_sec:,.0f} samples/s)",
        f"Implied loop overhead: {res.overhead_us:.2f} us  "
        f"(now {cfg.overhead_for():g} us for {mod})",
    ]
    if res.mode == "burst":
        lines += [
            f"Block structure:       {res.burst_bits:,} samples/block "
            f"({res.burst_count} full blocks)",
            f"Timing per block:      ~{res.sample_phase_ms:.1f} ms sampling + "
            f"~{res.dump_pause_ms:.1f} ms UART dump pause",
            f"(Average including dump pauses: {res.overall_step_us:.2f} us/sample)",
        ]
    else:
        lines.append(
            f"Stream linearity R^2:  {res.r_squared:.5f}  "
            f"({res.total_bits:,} samples over {res.duration_s:.2f} s, {res.points} chunks)"
        )
    if res.baud > 0:
        lines.append(
            f"UART utilization:      {res.uart_utilization * 100.0:.1f}% "
            f"({res.bytes_per_sec:,.0f} B/s @ {res.baud} baud)"
        )
    if res.uart_saturated and res.mode != "burst":
        lines += [
            "",
            "! WARNING: UART link is near saturation (>= 85%).",
            "  The serial port is likely throttling `rxraw` - increase baud rate",
            "  (e.g. 250000 on 8 MHz Arduino) or use a coarser rxraw step.",
        ]
    if res.mode == "continuous" and res.r_squared < 0.99:
        lines += [
            "",
            "! Note: stream linearity is low (R^2 < 0.99), possibly due to USB",
            "  buffering jitter or host load. Try a longer window (e.g. 6-8 s).",
        ]
    if res.overhead_us < 0:
        lines += [
            "",
            "! Measured overhead is negative - host/Arduino clock mismatch or stale",
            "  data. Do not save this value.",
        ]

    ui.msg("Loop rate result", "\n".join(lines))

    if res.overhead_us < 0:
        return
    new_oh = round(res.overhead_us, 2)
    save_choice = ui.menu(
        "Save measured overhead?",
        [
            f"Save for {mod} ({new_oh:g} us)",
            f"Save for both ASK and FSK ({new_oh:g} us)",
            "Do not save",
        ],
        f"Measured overhead: {new_oh:g} us (effective {res.step_us + new_oh:g} us)",
    )
    if save_choice == 0:
        cfg.set_overhead(new_oh)
        config.save(cfg)
        ui.msg("Saved", f"overhead for {mod} = {cfg.overhead_for():g} us.")
    elif save_choice == 1:
        cfg.overhead_us = new_oh
        cfg.overhead_by_mod["ASK"] = new_oh
        cfg.overhead_by_mod["FSK"] = new_oh
        config.save(cfg)
        ui.msg("Saved", f"overhead for ASK and FSK = {new_oh:g} us.")


def _cmd_calibrate_kat_sweep(session: Session) -> None:
    """Auto-calibrate overhead by sweeping effective_step_us against `kat --decode`."""
    cfg = session.cfg
    try:
        try:
            from . import katcli
        except ImportError:
            import katcli
    except Exception as exc:
        ui.msg("KAT not available", f"Cannot import katcli: {exc}")
        return

    ver = katcli.version(cfg.kat_path)
    if not ver:
        ui.msg(
            "KAT not found",
            f"KAT sweep requires the kat binary (currently {cfg.kat_path!r}).\n"
            "Set kat_path in Settings, or use Auto: Measure firmware loop rate option instead.",
        )
        return

    ui.msg(
        "Auto: Calibrate with KAT sweep",
        "Uses any fob that KAT supports - no SDR and no need to know TE in us.\n\n"
        "1. Capture a fob signal with rxraw mode.\n"
        "2. CATSUB sweeps the timing scale across 0.60x - 1.50x and runs decode with KAT.\n"
        "3. It finds the exact [min, max] window where KAT decodes the signal and\n"
        "centers your overhead right in the middle of the decoder's tolerance.\n\n"
        f"Preset: {cfg.preset} | rxraw step: {cfg.step_for()} us | "
        f"overhead: {cfg.overhead_for():g} us\n"
        f"KAT: {ver}",
    )

    seconds = ui.ask_float("Capture window in seconds", default=4.0)
    if seconds is None or seconds <= 0:
        return
    lead = float(getattr(cfg, "press_lead_s", 3.0))
    try:
        cap = _run_with_progress(
            "Calibrating (KAT sweep)",
            "Press and hold the fob now and keep holding ...",
            float(seconds),
            lambda: capture.capture(session.radio(), cfg, float(seconds)),
            lead_in=lead,
            cue="PRESS AND HOLD THE FOB BUTTON NOW",
        )
    except RadioError as exc:
        session.drop()
        ui.msg("Radio error", str(exc))
        return
    if cap is None:
        return
    if not cap.usable:
        ui.msg("No signal", "No carrier was captured. Try again with a longer "
                            "window and check the frequency/preset.")
        return

    picked = _calibration_pool(cap, cfg, pool_peers=False)
    if picked is None:
        return
    best, pool = picked

    res = autocal.kat_sweep_calibrate(
        runs=pool,
        step_us=int(cap.step_us),
        current_overhead_us=float(cfg.overhead_for()),
        freq_hz=int(round(cap.freq_mhz * 1e6)) if cap.freq_mhz else cfg.freq_hz,
        preset_sub_name=presets.sub_name(cap.preset or cfg.preset),
        kat_path=cfg.kat_path,
    )
    if not res.ok:
        ui.msg(
            "KAT sweep failed",
            f"{res.error}\n\n"
            f"(Probed {res.probes} timing values on frame {best + 1}.)\n"
            "Check that frequency, preset, and rxraw step are suitable for this fob, "
            "or run Auto: Measure firmware loop rate option first.",
        )
        return

    mod = presets.mod_key(cfg.preset)
    lines = [
        f"Decoded protocol:      {res.protocol}",
        f"Frame used:            {best + 1} ({len(pool)} runs, rxraw {res.step_us} us)",
        f"KAT decode window:     {res.eff_min_us:.2f} us .. {res.eff_max_us:.2f} us "
        f"(+-{res.margin_pct:.1f}% margin)",
        f"Optimal effective:     {res.optimal_effective_us:.2f} us",
        f"Suggested overhead:    {res.optimal_overhead_us:.2f} us  "
        f"(now {cfg.overhead_for():g} us for {mod})",
        f"KAT probes run:        {res.probes}",
    ]
    if res.clipped_low or res.clipped_high:
        lines += [
            "",
            "! Note: the decode window hit the edge of the search range.",
            "  Save this overhead and run the sweep once more to center it further.",
        ]
    if res.optimal_overhead_us < 0:
        lines += [
            "",
            "! Suggested overhead is negative (effective < rxraw step).",
            "  The fob's oscillator may run faster than nominal, or the step is off.",
        ]

    # Check whether the current rxraw step resolution is healthy with the new overhead.
    plan = parse.calibration_plan(
        pool, float(res.step_us), max(0.0, res.optimal_overhead_us)
    )
    if plan is not None:
        lines += [
            "",
            f"Samples per pulse:     {plan['per_unit']:.2f} (healthy: 5 - 9)",
        ]
        if plan["advice"] == "finer":
            lines.append(
                f"Tip: capture is a bit coarse - consider lowering rxraw step to "
                f"~{plan['raw_step_us']} us."
            )
        elif plan["advice"] == "coarser":
            lines.append(
                f"Tip: capture is finer than needed - rxraw step ~{plan['raw_step_us']} us "
                "would also work."
            )

    ui.msg("KAT sweep result", "\n".join(lines))

    new_oh = round(res.optimal_overhead_us, 2)
    if new_oh >= 0 and ui.confirm(
        "Save overhead",
        f"Set overhead for {mod} to {new_oh:g} us?\n"
        f"(now {cfg.overhead_for():g} us; effective {res.step_us + new_oh:g} us)",
    ):
        cfg.set_overhead(new_oh)
        config.save(cfg)
        ui.msg("Saved", f"overhead for {mod} = {cfg.overhead_for():g} us.")


def cmd_calibrate(session: Session) -> None:
    """Calibration submenu: two SDR-free auto modes plus manual TE calibration."""
    cfg = session.cfg
    items = [
        "Auto: Measure firmware loop rate (no fob / no SDR)",
        "Auto: Calibrate with KAT decode sweep (any supported fob, no SDR)",
        "Manual: Calibrate with known pulse length (TE)",
        "Back",
    ]
    body = (
        f"Preset: {cfg.preset} ({presets.mod_key(cfg.preset)}) | "
        f"rxraw step: {cfg.step_for()} us | "
        f"overhead: {cfg.overhead_for():g} us | "
        f"baud: {cfg.baud}\n\n"
        "Frequency for calibration is set from settings, it does not allow change on the go.\n"
        "Tip: run Measure firmware loop rate option first (takes 7 s, needs no fob), "
        "then optionally refine exact protocol with KAT decode sweep.\n"
        "Manual calibration is older and not very precise, so not recommended."
    )
    choice = ui.menu("Calibrate timing", items, body)
    if choice == 0:
        _cmd_calibrate_loop_rate(session)
    elif choice == 1:
        _cmd_calibrate_kat_sweep(session)
    elif choice == 2:
        _cmd_calibrate_manual(session)


def _cmd_calibrate_manual(session: Session) -> None:
    """Work out whether the rxraw step is right for the protocol on the fob."""
    cfg = session.cfg
    ui.msg(
        "Calibrate timing",
        "Use a fob whose protocol KAT already decodes.\n\n"
        "1. You get a countdown, then the recording starts.\n"
        "2. Press and HOLD the fob button for the whole window.\n"
        "3. CATSUB measures the shortest pulse of the capture and tells you\n"
        "   whether the current sample step is fine, too fine or too coarse.\n\n"
        "No need to know the protocol beforehand, but it helps a lot (see the next "
        "question) if you DO know the real TE of the signal you are capturing - "
        "especially on fast FSK protocols, where the margin for error is small. If "
        "you do not have one of those on hand, a known-timing reference fob is a good "
        "stand-in: for FSK, Kia V5 (TE ~400/800 us); for ASK, VAG (TE ~300/600 us).\n\n"
        "Note: a calibration done against one TE tends to carry over fine to SLOWER "
        "fobs than that, but not reliably to FASTER ones - the margin for error "
        "shrinks as TE gets shorter, so a step/overhead that is fine for a slow "
        "reference can still be too coarse for a fast one.\n\n"
        f"Tip: set rxraw step low first (Settings, e.g. 50; now {cfg.step_for()}) and "
        "calibrate overhead against that - it decodes more reliably than calibrating a "
        "coarse step.\n\n"
        f"Overhead is calibrated per preset, not globally - this measures and saves it "
        f"for the CURRENT preset only ({cfg.preset}).",
    )
    seconds = ui.ask_float("Capture window in seconds", default=4.0)
    if seconds is None or seconds <= 0:
        return
    lead = float(getattr(cfg, "press_lead_s", 3.0))
    try:
        cap = _run_with_progress(
            "Calibrating", "Press and hold the fob now and keep holding ...",
            float(seconds),
            lambda: capture.capture(session.radio(), cfg, float(seconds)),
            lead_in=lead,
            cue="PRESS AND HOLD THE FOB BUTTON NOW",
        )
    except RadioError as exc:
        session.drop()
        ui.msg("Radio error", str(exc))
        return
    if cap is None:
        return
    if not cap.usable:
        ui.msg("No signal", "No carrier was captured. Try again with a longer "
                            "window and check the frequency/preset.")
        return

    picked = _calibration_pool(cap, cfg)
    if picked is None:
        return
    best, pool = picked
    measured = ui.confirm(
        "Known pulse length?",
        "Do you know the shortest pulse of the protocol (better: this "
        "signal's exact TE)?\n\n"
        "Yes - I will enter it (e.g. 250 for a 250 us half-bit).\n"
        "No  - use the length measured from the capture.",
        default=False,
    )
    nominal = None
    nominal_long = None
    if measured:
        nominal = ui.ask_float(
            "Shortest pulse of THIS fob/capture (us)",
            "Ideally use the real value for this exact fob and preset, "
            "especially on fast FSK protocols like Kia V6 and similar: a "
            "protocol's documented/decoder TE_SHORT tolerance window can be "
            "wider than the real signal (e.g. Kia V6's decoder tolerates "
            "~200 us, but a real FM476 capture's actual pulse is ~172 us), "
            "and feeding the documented figure instead of the real one "
            "silently miscalibrates - it will not look wrong here, only "
            "when it fails to decode later.",
            default=250.0)
        if nominal is None or nominal <= 0:
            # Used to silently abort the whole calibration here with no
            # message at all - confirmed on hardware to look like the tool
            # just quit for no reason. Fall back to the measured-only
            # estimate instead (same as answering "No" above), since the
            # capture itself is still perfectly good.
            ui.msg("No nominal pulse length",
                   "Continuing without it - using the measured value only.")
            nominal = None
        nominal_long = ui.ask_float(
            "Longest pulse of that protocol (us) - optional, 0 to skip",
            "Cross-checks the estimate against a second, independent value "
            "(te_long) instead of trusting te_short alone. Strongly "
            "recommended: the quantum estimate can lock onto half the real "
            "unit and still look fine on a single anchor.",
            default=0.0,
        )
        if nominal_long is not None and nominal_long <= 0:
            nominal_long = None

    plan = parse.calibration_plan(
        pool, float(cfg.step_for()), float(cfg.overhead_for()),
        unit_us=nominal,
    )
    if plan is None:
        ui.msg("No signal", "Not enough pulses to measure the timing.")
        return

    lines = [
        f"Frame {best + 1}: {plan['runs']} runs, "
        f"shortest {plan['shortest_run_samples']} sample(s)",
        f"Measured shortest pulse: {plan['measured_unit_us']:.0f} us "
        f"({plan['quantum_samples']:.2f} samples)",
    ]
    if plan["glitch_runs"]:
        lines.append(
            f"({plan['glitch_runs']} run(s) shorter than "
            f"{plan['min_unit_us']:.0f} us ignored as sampling glitches)"
        )
    sane_vs_nominal = True
    if nominal:
        lines.append(f"Nominal shortest pulse:  {plan['unit_us']:.0f} us")
        # A real repeated transmission and its nominal TE should land within a
        # small factor of each other - not matching exactly (jitter, the
        # overhead itself), but nowhere near as far off as what a capture that
        # caught mostly silence/noise produces (one giant "run" of near the
        # whole window, everything else filtered as glitches - the user's own
        # report: 10 of 11 runs ignored, "measured" pulse in the thousands of
        # us). Catch that BEFORE offering an overhead number built on it.
        ratio = plan["measured_unit_us"] / nominal if nominal else 0
        if not (0.3 <= ratio <= 3.0):
            sane_vs_nominal = False
            lines.append(
                f"! Measured ({plan['measured_unit_us']:.0f} us) and nominal "
                f"({nominal:.0f} us) are wildly different - this capture "
                "likely did not catch a real repeated signal at all (mostly "
                "noise/silence, wrong frame picked, or a frequency/preset "
                "mismatch), not an overhead problem. Recapture and re-pick "
                "the frame before trusting anything below."
            )
    lines += [
        "",
        f"Samples per pulse now:  {plan['per_unit']:.2f}  "
        f"(effective step {cfg.step_for() + cfg.overhead_for():g} us = "
        f"rxraw {cfg.step_for()} + overhead {cfg.overhead_for():g} for {cfg.preset})",
        "Healthy range:          5 - 9 samples per pulse (optimum ~7)",
    ]
    if not plan["reliable"]:
        lines += [
            "",
            "! Only about one sample per pulse: this capture is too coarse to",
            "  measure exactly. The suggestion below is a starting point only -",
            "  capture again with it and run the calibration once more.",
        ]
    if plan.get("unreachable"):
        lines += [
            "",
            f"! The suggested step ({plan['raw_step_us']}) is only that low because "
            f"it was clamped - effective step = raw + overhead can never go below "
            f"~1 + overhead ({cfg.overhead_for():g} us), so the step this protocol "
            "wants is not reachable with your CURRENT overhead at all. This "
            f"points at the overhead for {cfg.preset} itself being wrong, not at "
            "the step. Do not save this suggestion; recalibrate overhead first "
            "(ideally with the te_long cross-check above, on a precisely-timed fob).",
        ]
    if plan["advice"] == "ok":
        lines += ["", "Verdict: the current step is right for this protocol."]
    elif plan["advice"] == "finer":
        lines += ["", f"Verdict: too coarse - use {plan['effective_step_us']:.0f} us "
                      f"({plan['per_unit_new']:.1f} samples per pulse)."]
        # recraw's buffer is a FIXED number of samples (buffer_bytes * 8), so
        # a finer step directly shortens how much time it can span - the two
        # trade off, they are not independent. rxraw has no such ceiling (it
        # is a time window, not a fixed buffer), so a step this fine is
        # really an rxraw-only recommendation once the window gets tight.
        max_samples = int(getattr(cfg, "buffer_bytes", 1024)) * 8
        recraw_ms = max_samples * plan["effective_step_us"] / 1000.0
        lines.append(
            f"Note: at this step, a single recraw capture only spans "
            f"~{recraw_ms:.0f} ms before its fixed buffer fills "
            f"({max_samples} samples) - likely too tight to reliably catch "
            "a full press and its repeats. This step is best used with "
            "rxraw's time window, which has no such limit."
        )
    else:
        lines += ["", f"Verdict: finer than needed - {plan['effective_step_us']:.0f} us "
                      f"still gives {plan['per_unit_new']:.1f} samples per pulse, "
                      "and captures last longer."]

    # With a known nominal we can also back out the firmware's own sampling
    # overhead directly (the same arithmetic as the step suggestion, just
    # solved for overhead instead of for rxraw_step_us): the measured pulse
    # should equal the nominal one exactly, so effective_step = nominal /
    # quantum_samples, and overhead = effective_step - rxraw_step_us. This is
    # a *different* axis than the step verdict above (samples-per-pulse can
    # be fine while overhead is still off, which is what skews every exported
    # pulse by a constant factor rather than adding noise).
    overhead_suggestion = None
    quantum = plan.get("quantum_samples") or 0
    if nominal and quantum > 0 and sane_vs_nominal:
        correct_step = nominal / quantum
        overhead_suggestion = correct_step - cfg.step_for()
        lines += [
            "",
            f"Overhead check: at the current rxraw step ({cfg.step_for():g} us), "
            f"matching {nominal:.0f} us exactly needs overhead = "
            f"{overhead_suggestion:.2f} us (now {cfg.overhead_for():g} us for {cfg.preset}).",
        ]
        if overhead_suggestion < 0:
            lines.append(
                "(Negative - impossible for this firmware loop, which can only "
                "add time. This fob's own oscillator likely runs off the "
                "textbook nominal; do not trust this number as an overhead fix.)"
            )

        # Cross-check against te_long, independently of the quantum/short-
        # pulse estimate above: if both anchors agree, the number is
        # trustworthy; if they do not, the quantum estimate is probably
        # wrong (classic failure: locked onto half the real unit) and
        # NEITHER number should be saved, even though the short-only view
        # looked perfectly consistent on its own.
        if nominal_long and overhead_suggestion is not None and overhead_suggestion >= 0:
            ratio = nominal_long / nominal
            expected_long_samples = quantum * ratio
            long_samples = parse.nearest_common_length(
                [count for _, count in pool], expected_long_samples)
            if long_samples:
                correct_step_long = nominal_long / long_samples
                overhead_long = correct_step_long - cfg.step_for()
                # Tolerate the disagreement a plain +-1-sample quantization error on each
                # anchor would cause, not a fixed fraction of the raw step. overhead =
                # T_nom/n - raw, so a one-sample miss in n shifts it by ~(T_nom/n)/n =
                # effective_step / n: large when a pulse spans few samples (coarse step),
                # small when it spans many. The old fixed 10%-of-raw tolerance ignored this
                # and, at coarse steps, rejected anchors that actually agreed. A true 2x
                # alias (the failure this guard is for) is a ~one-whole-effective-step
                # disagreement - much bigger than this (1/n_short + 1/n_long < 1 for any
                # usable capture) - so it is still caught. correct_step is the effective
                # step both anchors imply when they agree (nominal / quantum_samples).
                tolerance = max(1.0, correct_step * (1.0 / quantum + 1.0 / long_samples))
                agrees = abs(overhead_long - overhead_suggestion) <= tolerance
                lines += [
                    f"Cross-check from the long pulse ({nominal_long:.0f} us, "
                    f"{long_samples} samples): overhead = {overhead_long:.2f} us.",
                ]
                if agrees:
                    lines.append("  Agrees with the short-pulse estimate.")
                else:
                    lines.append(
                        "  ! Does NOT agree with the short-pulse estimate - the "
                        "quantum is probably wrong (e.g. locked onto half the "
                        "real unit). Not offering to save either number."
                    )
                    overhead_suggestion = None
            else:
                lines.append(
                    f"Cross-check from the long pulse ({nominal_long:.0f} us): "
                    "no run near the expected length was found - cannot verify. "
                    "Not offering to save the overhead."
                )
                overhead_suggestion = None

    ui.msg("Result", "\n".join(lines))

    if (overhead_suggestion is not None and overhead_suggestion >= 0
            and abs(overhead_suggestion - cfg.overhead_for()) > 0.1
            and ui.confirm("Save overhead",
                           f"Set firmware overhead for {presets.mod_key(cfg.preset)} to "
                           f"{overhead_suggestion:.2f} us?\n"
                           f"(now {cfg.overhead_for():g} us)")):
        cfg.set_overhead(round(overhead_suggestion, 2))
        config.save(cfg)
        ui.msg("Saved", f"overhead for {presets.mod_key(cfg.preset)} = {cfg.overhead_for():g} us.\n\n"
                        "Capture a fob again and run Decode to confirm KAT "
                        "still reads it.")

    if plan["advice"] == "ok" or plan.get("unreachable"):
        return
    new_step = int(round(plan["effective_step_us"] - cfg.overhead_for()))
    if new_step == int(cfg.step_for()):
        return
    if not ui.confirm("Save", f"Set rxraw step for {presets.mod_key(cfg.preset)} to {new_step} us?"):
        return
    cfg.set_step(new_step)
    config.save(cfg)
    ui.msg("Saved", f"rxraw step for {presets.mod_key(cfg.preset)} = {new_step} us "
                    f"(effective {new_step + cfg.overhead_for():.0f} us).\n\n"
                    "Capture a fob again and run Decode to confirm KAT still "
                    "reads it.")


def cmd_decode(session: Session) -> None:
    cfg = session.cfg
    try:  # KAT is optional - the rest of the tool must work without it
        try:
            from . import katcli
        except ImportError:
            import katcli
    except Exception as exc:
        ui.msg("KAT not available", f"Cannot import katcli: {exc}")
        return

    version = katcli.version(cfg.kat_path)
    if not version:
        ui.msg("KAT not found", f"Set the KAT binary path in Settings "
                                f"(currently {cfg.kat_path!r}).")
        return
    subs = sorted(_work(cfg).glob("*.sub"))
    if not subs:
        ui.msg("Nothing to decode", "No .sub file in the work directory yet.")
        return
    items = [path.name for path in subs] + ["Other path..."]
    index = ui.menu("Decode with KAT", items, f"KAT: {version}")
    if index is None:
        return
    if index == len(subs):
        name = ui.ask("Path to .sub file", "")
        if not name:
            return
        path = Path(name).expanduser()
    else:
        path = subs[index]
    _decode_and_next(session, path)


def _inspect_sub_path(cfg, path: Path) -> None:
    """Run Raw Inspector on `path`, display the report, and optionally try auto-fix."""
    try:
        try:
            from . import inspector
        except ImportError:
            import inspector  # type: ignore
    except Exception as exc:
        ui.msg("Inspector error", f"Cannot import inspector: {exc}")
        return
    if not path.exists():
        ui.msg("Missing file", str(path))
        return
    text = path.read_text(encoding="utf-8", errors="replace")
    freq_hz, preset_sub, pulses = parse.sub_to_pulses(text)
    preset_key = presets.preset_for_sub(preset_sub)
    rep = inspector.inspect_pulses(
        pulses,
        source_name=path.name,
        freq_hz=freq_hz,
        preset_key=preset_key,
        step_us=cfg.effective_step_us,
        kat_path=cfg.kat_path,
    )
    ui.msg("RAW Inspector", inspector.format_report(rep))

    if not (rep.hints or rep.short_noise_pct >= 5.0):
        return
    try:
        try:
            from . import katcli
        except ImportError:
            import katcli  # type: ignore
        if not katcli.version(cfg.kat_path):
            return
    except Exception:
        return

    if not ui.confirm(
        "Auto-fix & re-decode",
        "Try safe timing/denoise auto-fix on a temporary copy and re-decode with KAT?\n"
        "(Your original .sub file will not be modified.)",
    ):
        return
    fix_res = inspector.try_autofix_decode(
        pulses,
        freq_hz or cfg.freq_hz,
        preset_sub or presets.sub_name(cfg.preset),
        rep,
        cfg.kat_path,
        step_us=cfg.effective_step_us,
    )
    ui.msg(
        "Auto-fix result",
        inspector.format_autofix(fix_res, current_eff_step_us=cfg.effective_step_us),
    )
    if fix_res.ok and abs(fix_res.scale_factor - 1.0) >= 0.03:
        t_preset = preset_key or cfg.preset
        t_mod = presets.mod_key(t_preset)
        t_step = cfg.step_for(t_preset)
        old_oh = cfg.overhead_for(t_preset)
        new_oh = inspector.suggested_overhead_us(t_step, old_oh, fix_res.scale_factor)
        if ui.confirm(
            "Apply calibration?",
            f"Update {t_mod} overhead from {old_oh:g} us to {new_oh:g} us "
            f"(effective step {t_step + new_oh:g} us) in catsub.json?",
        ):
            cfg.set_overhead(new_oh, t_preset)
            config.save(cfg)
            ui.msg("Saved", f"{t_mod} overhead = {new_oh:g} us (effective {t_step + new_oh:g} us).")
    if fix_res.ok and fix_res.fixed_sub_text:
        fixed_path = path.with_name(f"{path.stem}_fixed{path.suffix}")
        if ui.confirm("Save fixed copy?", f"Save corrected .sub to {fixed_path.name}?"):
            fixed_path.write_text(fix_res.fixed_sub_text, encoding="utf-8")
            ui.msg("Saved", str(fixed_path))


def cmd_inspect(session: Session) -> None:
    """Pick a saved .sub file and inspect its raw pulse timing & KAT protocol hints."""
    cfg = session.cfg
    subs = sorted(_work(cfg).glob("*.sub"))
    items = [path.name for path in subs] + ["Other path..."]
    index = ui.menu("Inspect .sub (RAW)", items,
                    "Analyze pulse timings, coding, and similar KAT protocols.")
    if index is None:
        return
    if index == len(subs):
        name = ui.ask("Path to .sub file", "")
        if not name:
            return
        path = Path(name).expanduser()
    else:
        path = subs[index]
    _inspect_sub_path(cfg, path)


def _after_save(session: Session, result) -> None:
    """Offer to decode right after a .sub is saved, so it is not a separate trip
    through the menu. A no-op for RETRY, a raw-dump-only save, or a cancelled one."""
    if isinstance(result, tuple) and result[0] == "saved":
        path = result[1]
        if ui.confirm("Decode with KAT?", f"Decode {path.name} with KAT now?"):
            _decode_and_next(session, path)


def _decode_and_next(session: Session, path: Path) -> None:
    """Decode `path` with KAT and, on success, offer to build/send the next code.
    Shared by cmd_decode's own file picker and _after_save's post-capture prompt."""
    cfg = session.cfg
    try:  # KAT is optional - the rest of the tool must work without it
        try:
            from . import katcli
        except ImportError:
            import katcli
    except Exception as exc:
        ui.msg("KAT not available", f"Cannot import katcli: {exc}")
        return

    version = katcli.version(cfg.kat_path)
    if not version:
        ui.msg("KAT not found", f"Set the KAT binary path in Settings "
                                f"(currently {cfg.kat_path!r}).")
        return
    if not path.exists():
        ui.msg("Missing file", str(path))
        return

    decodes, error = katcli.decode(cfg.kat_path, str(path))
    if error:
        ui.msg("KAT error", error)
        return
    if not decodes:
        if ui.confirm(
            "No match",
            f"{path.name}: KAT recognised nothing.\n\n"
            "Open RAW Inspector to check pulse timings & similar KAT protocols?",
        ):
            _inspect_sub_path(cfg, path)
        return
    lines = [f"{i + 1}. {item}" for i, item in enumerate(decodes)]
    ui.msg("Decoded", "\n".join(lines))

    # Next code via KAT's own --emit-next (shipped upstream in KAT v1.37.0, after this
    # tool's own playraw TX was disabled for being uncalibrated - see main()'s item list).
    # It writes a RAW .sub of what KAT would transmit; send it with KAT's own radio
    # (Flipper/HackRF/etc, already calibrated there), not with this tool's playraw.
    if not ui.confirm("Next code", "Generate the next rolling code with KAT (--emit-next)?"):
        return
    button = _pick_button()
    steps = ui.ask_int("Steps ahead", "How many presses ahead? (1 = the next code)", default=1, lo=1, hi=256)
    if steps is None:
        return
    out = _work(cfg) / f"{path.stem}_next.sub"
    ok, msg = katcli.emit_next(cfg.kat_path, str(path), str(out), button or None, steps)
    if not ok:
        if "cannot resend" in msg:
            # KAT decoded the protocol but has no key/encoder for this specific remote
            # (a receive-only decoder, or an unknown manufacturer key) - there is no "next"
            # code to generate. The captured .sub is still a valid recording of the exact
            # code it was captured with, so it can be sent again as-is (a plain replay) -
            # just note that the car may already have seen that exact code and reject it.
            ui.msg("Replay only", f"{msg}\n\nKAT cannot generate a fresh next code for this "
                                   "capture (no key/encoder for this remote). The captured "
                                   f"{path.name} can still be resent as-is - same code, no "
                                   "rolling-code advance - but the car may reject it if that "
                                   "exact code was already used.")
        elif "could not build a valid next" in msg:
            # Ambiguous on purpose on KAT's side (see headless.rs's emit_one): this is the same
            # error whether the requested --button has no encoder for this protocol at all, the
            # protocol is static/fixed-code (no real "next" to build - a rolling-code check can
            # never pass for it), or a genuine decode-back bug (see this project's CHANGELOG
            # Known Issues). Name all three so a failed `lock`/`unlock` isn't read as "broken"
            # when it may just not apply here.
            ui.msg("Could not build next code",
                   f"{msg}\n\nPossible reasons: the requested button is not implemented for "
                   "this protocol's encoder, this is a static/fixed-code protocol with no real "
                   "rolling \"next\" code to build, or a decode-back mismatch in KAT itself. "
                   "Try without --button (keeps the captured one) or a different button before "
                   "assuming the capture itself is bad.")
        else:
            ui.msg("KAT error", msg)
        return
    # --count > 1 chains several codes, each one press further than the last; KAT names every
    # one "<out stem> (cnt i).<ext>" (even i=1 - the plain `out` path is never written when
    # steps > 1). Take the highest one it actually wrote: a known decode-back quirk (see
    # headless.rs) can stop the chain early, so fewer than `steps` may exist. Delete the rest -
    # each is still a valid, single-use code, and leaving them on disk would be exactly the
    # "unused but unsendable" risk this flow otherwise avoids for a single next code.
    if steps > 1:
        chain = {}
        for i in range(1, steps + 1):
            candidate = out.with_name(f"{out.stem} (cnt {i}){out.suffix}")
            if candidate.exists():
                chain[i] = candidate
        if not chain:
            ui.msg("KAT error", f"{msg}\n\n(no code in the requested chain could be verified)")
            return
        best = max(chain)
        if best < steps:
            ui.msg("Fewer codes than asked", f"{msg}\n\nOnly got to step {best} of {steps} "
                                              "(KAT's decoder could not confirm the rest - see above).")
        out = chain.pop(best)
        for leftover in chain.values():
            try:
                leftover.unlink()
            except OSError:
                pass
    src_meta = _read_tx_meta(path)
    src_step = src_meta[0] if src_meta else None
    src_overhead = src_meta[1] if src_meta else None
    # A rolling code is single-use: an unsent _next.sub left lying around is a code the car
    # has never seen but you may never send either, so don't keep it unless asked. (Note: the
    # source .sub can still generate a fresh next code later regardless of this one's fate.)
    # "Send now" transmits it with THIS tool's own playraw, right here, then deletes it
    # either way: a one-time, not-kept transmission.
    choice = ui.menu(
        "Next code",
        ["Send now (this tool's playraw, one-time)", "Keep file", "Discard"],
        msg,
    )
    if choice is None or choice == 2:
        try:
            out.unlink()
        except OSError:
            pass
        return
    if choice == 1:
        # Tag the kept copy with the SOURCE capture's (step, overhead) pair so it replays
        # at the right resolution later (only written when keeping the file so Discard /
        # one-time Send now do not leave orphan .meta sidecars on disk).
        _write_tx_meta(
            out,
            src_step if src_step is not None else cfg.effective_step_us,
            src_overhead if src_overhead is not None else cfg.overhead_for(),
        )
        ui.msg("Saved", f"{out}\n\nLoad it in KAT (:load), send it from Replay .sub here, or "
                        "use another radio.")
        return

    # choice == 0: send now. Reuse the SOURCE capture's own tagged step (if any), since the
    # next code is built from the same protocol/timing - see _read_tx_meta/_write_tx_meta.
    try:
        sub_text = out.read_text(encoding="utf-8", errors="replace")
        plan = replay.tx_plan(sub_text, cfg, step_us=src_step, step_source="tag",
                              overhead_us=src_overhead)
    except Exception as exc:
        ui.msg("Cannot read .sub", f"{out.name}: {exc}")
        try:
            out.unlink()
        except OSError:
            pass
        return
    body = (
        f"{parse.format_mhz(plan.freq_hz)} (from {plan.freq_source}), preset {plan.preset_key}\n"
        f"step {plan.step_us:g} us (from {plan.step_source}), "
        f"sending playraw {plan.firmware_step_us:g} (overhead subtracted - see README)"
    )
    if plan.warnings:
        body += "\n\n" + "\n".join(f"! {w}" for w in plan.warnings)
    if ui.confirm("Transmit", body + "\n\nSend it now?"):
        try:
            radio = session.radio()
            replay.transmit(radio, cfg, sub_text, plan=plan)
        except RadioError as exc:
            session.drop()
            ui.msg("Radio error", str(exc))
        except Exception as exc:
            ui.msg("Transmit failed", f"{type(exc).__name__}: {exc}")
        else:
            ui.msg("Sent", f"{plan.pulses} pulses transmitted from {out.name}.")
    # One-time either way: sent or not, a next code that isn't kept doesn't stay on disk.
    try:
        out.unlink()
    except OSError:
        pass


def _pick_button() -> Optional[str]:
    """Menu for --emit-next's optional button override: the common ones as a
    one-tap pick, free text for anything else, or keep the captured button
    (the default either way - cancelling this menu does the same, since
    emit_next() already treats None as "use the captured one")."""
    items = ["Keep captured button", "Lock", "Unlock", "Trunk", "Panic", "Custom..."]
    index = ui.menu("Button", items,
                    "Which button should the next code be built for?")
    if index is None or index == 0:
        return None
    if index == len(items) - 1:
        return ui.ask("Button", default="") or None
    return items[index].lower()


def _pick_port(current: str, cfg) -> Optional[str]:
    """Menu for cfg.port: a plain device path, host:port for the Termux USB
    bridge (termux_usb_bridge.py), which has no /dev/ttyUSB0 to point at -
    only a "socket://host:port" URL (see serialio.Radio.open) - or auto-
    detecting the USB device and starting that bridge for you."""
    is_socket = current.startswith("socket://")
    default_host, default_port = "127.0.0.1", "9001"
    if is_socket:
        host, _, port = current[len("socket://"):].partition(":")
        default_host = host or default_host
        default_port = port or default_port
    items = ["Device path (e.g. /dev/ttyUSB0)",
             "TCP socket (Termux USB bridge)",
             "Auto-detect USB + start bridge (Termux)",
             "Stop bridge (Termux)"]
    index = ui.menu("Serial port", items, f"Current: {current}",
                     default=2 if is_socket else 0)
    if index is None:
        return None
    if index == 0:
        return ui.ask("Serial port", default=("" if is_socket else current)) or None
    if index == 1:
        host = ui.ask("Bridge host", default=default_host)
        if not host:
            return None
        port = ui.ask("Bridge port", default=default_port)
        if not port:
            return None
        return f"socket://{host}:{port}"
    if index == 3:
        _termux_usb_stop()
        return None
    return _termux_usb_autostart(cfg)


def _termux_usb_stop() -> None:
    running = subprocess.run(["pgrep", "-f", "termux_usb_bridge.py"],
                             capture_output=True, text=True).stdout.strip()
    if not running:
        ui.msg("Nothing to stop", "No termux_usb_bridge.py process is running.")
        return
    subprocess.run(["pkill", "-f", "termux_usb_bridge.py"], capture_output=True)
    ui.msg("Bridge stopped", f"Stopped pid(s) {running}.")


_TERMUX_BRIDGE_LOG = Path("/data/data/com.termux/files/usr/tmp/termux_usb_bridge.log")


def _termux_bridge_running_url() -> Optional[str]:
    """Return the socket:// URL if termux_usb_bridge.py is already running."""
    running = subprocess.run(["pgrep", "-f", "termux_usb_bridge.py"],
                             capture_output=True, text=True).stdout.strip()
    if not running:
        return None
    try:
        lines = _TERMUX_BRIDGE_LOG.read_text().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if "socket: socket://" in line:
            return line.split("socket: ", 1)[1].strip()
    return None


def _termux_usb_autostart(
    cfg,
    quick: bool = False,
    chip_override: Optional[str] = None,
) -> Optional[str]:
    """Runs `termux-usb -l`, lets the operator pick a device (if more than
    one) and the chip, kills any already-running bridge (its port would
    otherwise be taken, see termux_usb_bridge.py's own git history for that
    exact failure), launches a fresh one through `termux-usb -e` in the
    background, and waits for its log to report the socket URL.

    When `quick=True` (used by `--quick`/`--live`), reuses an already-running
    bridge if present, avoids blocking OK modals, auto-picks the first USB
    device, and reuses `cfg.termux_chip` once saved."""
    def _notify(title: str, text: str) -> None:
        if quick:
            print(f"[quick] {title}: {text}", flush=True)
        else:
            ui.msg(title, text)

    if not shutil.which("termux-usb"):
        _notify("Not on Termux", "termux-usb was not found - this only works "
                "inside Termux, with termux-api installed (pkg install "
                "termux-api) and the Termux:API app.")
        return None
    bridge_path = Path(__file__).resolve().parent / "termux_usb_bridge.py"
    if not bridge_path.exists():
        _notify("Bridge script missing", f"Expected {bridge_path}")
        return None

    if quick:
        live_url = _termux_bridge_running_url()
        if live_url:
            print(f"[quick] Reusing running Termux USB bridge: {live_url}", flush=True)
            return live_url

    try:
        out = subprocess.run(["termux-usb", "-l"], capture_output=True,
                             text=True, timeout=10).stdout
    except Exception as exc:
        _notify("termux-usb -l failed", str(exc))
        return None
    try:
        devices = json.loads(out)
    except ValueError:
        devices = [line.strip() for line in out.splitlines() if line.strip()]
    if not devices:
        _notify("No USB device found", "Check the OTG cable/adapter and that "
                "the device is plugged in, then try again.")
        return None
    if len(devices) == 1 or quick:
        device = devices[0]
        if quick and len(devices) > 1:
            print(f"[quick] Multiple USB devices found, using first: {device}", flush=True)
    else:
        index = ui.menu("Pick a USB device", devices,
                        "termux-usb -l found more than one.")
        if index is None:
            return None
        device = devices[index]

    chip_items = ["cp210x", "ch340", "ft232r"]
    chosen = (chip_override or "").strip().lower()
    if chosen not in chip_items and quick:
        saved_chip = str(getattr(cfg, "termux_chip", "") or "").strip().lower()
        if saved_chip in chip_items:
            chosen = saved_chip
    if chosen in chip_items:
        chip = chosen
    else:
        chip_index = ui.menu("Chip", chip_items, f"Device: {device}")
        if chip_index is None:
            return None
        chip = chip_items[chip_index]
    if getattr(cfg, "termux_chip", "") != chip:
        cfg.termux_chip = chip
        try:
            config.save(cfg)
        except OSError:
            pass

    # A stale instance from a previous attempt would still be holding the
    # port, and the new one fails to bind it instead of taking over - this
    # bit us for real once (see termux_usb_bridge.py's own git log).
    running = subprocess.run(["pgrep", "-f", "termux_usb_bridge.py"],
                             capture_output=True, text=True).stdout.strip()
    if running and not quick and not ui.confirm(
            "Bridge already running",
            "A termux_usb_bridge.py process is already running (pid(s) "
            f"{running}) - stop it and start a fresh one?"):
        return None
    try:
        _TERMUX_BRIDGE_LOG.unlink()
    except OSError:
        pass
    subprocess.run(["pkill", "-f", "termux_usb_bridge.py"], capture_output=True)

    # termux-usb -e alone does not reliably prompt for permission the first
    # time (confirmed on hardware: it just silently does nothing without a
    # prior grant) - request it explicitly first and wait for the Android
    # dialog, same as a manual `termux-usb -r <device>` would.
    _notify("Grant USB permission",
            "Android will ask for permission to access the USB device - allow it.")
    try:
        subprocess.run(["termux-usb", "-r", device], timeout=30)
    except Exception as exc:
        _notify("termux-usb -r failed", str(exc))
        return None

    cmd = f"python3 {bridge_path} --chip {chip} --baud {cfg.baud} --fd"
    try:
        subprocess.Popen(["termux-usb", "-e", cmd, device],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception as exc:
        _notify("Could not start termux-usb", str(exc))
        return None

    deadline = time.monotonic() + 15.0
    url, tail = None, "(no log yet)"
    while time.monotonic() < deadline and url is None:
        time.sleep(0.5)
        try:
            lines = _TERMUX_BRIDGE_LOG.read_text().splitlines()
        except OSError:
            continue
        tail = "\n".join(lines[-10:])
        for line in lines:
            if "socket: socket://" in line:
                url = line.split("socket: ", 1)[1].strip()
    if not url:
        _notify("Bridge did not come up in time", f"Last log lines:\n{tail}")
        return None
    _notify("Bridge started", f"Using {url} (chip={chip}, baud={cfg.baud})")
    return url


def _pick_kat_path(current: str, status: str) -> Optional[str]:
    """Menu for cfg.kat_path: free text as before, plus a quick-pick for the
    common `~/KAT` cargo build layout - only the home directory varies
    between Termux installs, the rest (target/release/kat) comes from a
    plain `cargo build --release` in the KAT repo."""
    termux_default = str(Path.home() / "KAT" / "target" / "release" / "kat")
    items = ["Type a path", f"Termux build ({termux_default})"]
    index = ui.menu("KAT binary", items, f"Current: {current} ({status})",
                     default=0)
    if index is None:
        return None
    if index == 1:
        return termux_default
    return ui.ask("KAT binary path", default=current) or None


def _pick_ui_backend(current: str) -> Optional[str]:
    """Menu for cfg.ui: auto-detect (whiptail/dialog -> curses -> plain, see
    ui.backend()) or force one. Some dialog builds (confirmed on at least one
    real Termux install) do not animate the countdown gauge or reliably
    submit an unedited --inputbox default - plain sidesteps both, at the
    cost of the nicer boxes."""
    items = ["auto", "whiptail", "dialog", "curses", "plain"]
    try:
        index = items.index(current)
    except ValueError:
        index = 0
    choice = ui.menu("UI backend", items,
                     f"Currently resolves to: {ui.backend()}\n\n"
                     "plain is the most reliable if whiptail/dialog act up "
                     "(seen: countdown not animating, an --inputbox default "
                     "not submitted on Enter) - at the cost of the nicer boxes.",
                     default=index)
    if choice is None:
        return None
    return items[choice]


def _settings_rows(cfg) -> List[str]:
    """Menu labels, rebuilt from the config on every iteration."""
    return [
        f"Port: {cfg.port}",
        f"Baud rate: {cfg.baud}",
        f"Frequency: {cfg.freq_mhz:g} MHz",
        f"Preset: {cfg.preset}",
        f"rxraw step ({presets.mod_key(cfg.preset)}): {cfg.step_for()} us (effective "
        f"{cfg.step_for() + cfg.overhead_for():g} us)",
        f"Firmware overhead ({presets.mod_key(cfg.preset)}): {cfg.overhead_for():g} us",
        f"TX overhead trim: {cfg.tx_overhead_trim_us:g} us (playraw only)",
        f"Buffer: {cfg.buffer_bytes} bytes / max {cfg.addraw_max_bytes} bytes per addraw",
        f"Frame gap: {getattr(cfg, 'min_gap_samples', 400)} samples",
        f"Press countdown: {getattr(cfg, 'press_lead_s', 3.0):g} s",
        f"KAT binary: {cfg.kat_path}",
        f"Work directory: {cfg.work_dir}",
        f"Denoise before export: {'on' if getattr(cfg, 'denoise_enabled', False) else 'off'}",
        f"Denoise threshold: {getattr(cfg, 'denoise_min_samples', 2)} samples",
        f"UI backend: {getattr(cfg, 'ui', 'auto')} (now using {ui.backend()})",
        "Back",
    ]


def cmd_settings(session: Session) -> None:
    cfg = session.cfg
    while True:
        labels = _settings_rows(cfg)
        index = ui.menu("Settings", labels,
                        f"Stored in {config.CONFIG_PATH}", default=len(labels) - 1)
        if index is None or index == len(labels) - 1:
            return
        if index == 0:
            value = _pick_port(cfg.port, cfg)
            if value:
                cfg.port = value
                session.drop()
        elif index == 1:
            value = ui.ask_int("Baud rate", default=cfg.baud,
                               lo=1200, hi=2000000)
            if value:
                cfg.baud = value
                session.drop()
        elif index == 2:
            value = pick_frequency(cfg)
            if value is not None:
                cfg.freq_mhz = float(value)
        elif index == 3:
            value = pick_preset(cfg)
            if value is not None:
                cfg.preset = value
        elif index == 4:
            # Stored per modulation (cfg.step_for/set_step): switching preset above
            # switches which value this edits only when it crosses ASK/FSK.
            value = ui.ask_int(
                f"rxraw step for {presets.mod_key(cfg.preset)} in us",
                "Calibrated separately for ASK and FSK - switching preset above "
                "only switches which value this edits when it crosses modulations.",
                default=cfg.step_for(), lo=10, hi=2000)
            if value:
                cfg.set_step(value)
        elif index == 5:
            # Stored per modulation (ASK/FSK), matching rxraw_step_by_mod.
            value = ui.ask_float(
                f"Firmware overhead for {presets.mod_key(cfg.preset)} in us",
                "Calibrated separately for ASK and FSK - switching preset above "
                "only switches which value this edits when it crosses modulations.",
                default=cfg.overhead_for(),
            )
            if value is not None and 0 <= value <= 200:
                cfg.set_overhead(float(value))
        elif index == 6:
            value = ui.ask_float(
                "TX overhead trim in us",
                "Manual correction added on top of the firmware overhead above, for "
                "playraw only (rxraw/recraw never see this). If a replay consistently "
                "plays too slow, raise this; too fast, lower it (negative is fine).",
                default=cfg.tx_overhead_trim_us,
            )
            if value is not None and -200 <= value <= 200:
                cfg.tx_overhead_trim_us = float(value)
        elif index == 7:
            value = ui.ask_int("RECORDINGBUFFERSIZE (bytes)", default=cfg.buffer_bytes,
                               lo=128, hi=8192)
            if value:
                cfg.buffer_bytes = value
            value = ui.ask_int("Max bytes per addraw", default=cfg.addraw_max_bytes,
                               lo=8, hi=120)
            if value:
                cfg.addraw_max_bytes = value
        elif index == 8:
            value = ui.ask_int(
                "Gap that separates two transmissions (samples)",
                "A LOW run this long ends a frame. Lower = more frames found.\n"
                f"At {cfg.step_for() + cfg.overhead_for():g} us per sample, "
                f"400 samples = {(cfg.step_for() + cfg.overhead_for()) * 400 / 1000:.0f} ms.",
                default=getattr(cfg, "min_gap_samples", 400), lo=20, hi=100000)
            if value:
                cfg.min_gap_samples = value
        elif index == 9:
            value = ui.ask_float(
                "Countdown before recording (seconds)",
                "Time between \"OK\" and the rxraw command, so you can get "
                "your thumb on the fob.", default=getattr(cfg, "press_lead_s", 3.0))
            if value is not None and value >= 0:
                cfg.press_lead_s = float(value)
        elif index == 10:
            try:
                try:
                    from . import katcli
                except ImportError:
                    import katcli
                current = katcli.version(cfg.kat_path) or "not found"
            except Exception:
                current = "not available"
            value = _pick_kat_path(cfg.kat_path, current)
            if value:
                cfg.kat_path = value
        elif index == 11:
            value = ui.ask("Work directory", cfg.work_dir)
            if value:
                cfg.work_dir = str(Path(value).expanduser())
        elif index == 12:
            now = getattr(cfg, "denoise_enabled", False)
            on = ui.confirm(
                "Denoise before export",
                "Drop noise spikes (runs shorter than the threshold below) "
                "and merge the pulse back together before showing/exporting "
                "a frame.\n\n"
                "Off by default: compare a capture with it off and on first, "
                "and tune the threshold below, before trusting it.\n\n"
                f"Currently: {'on' if now else 'off'}.",
                default=now,
            )
            if on is not None:
                cfg.denoise_enabled = bool(on)
        elif index == 13:
            value = ui.ask_int(
                "Denoise threshold (samples)",
                "A run shorter than this many samples is treated as a noise "
                "spike (denoise_runs). Raise it if real short pulses are "
                "still getting merged away; lower it if spikes survive.",
                default=getattr(cfg, "denoise_min_samples", 2), lo=1, hi=20)
            if value:
                cfg.denoise_min_samples = value
        elif index == 14:
            value = _pick_ui_backend(getattr(cfg, "ui", "auto"))
            if value is not None:
                cfg.ui = value
                if value == "auto":
                    os.environ.pop("CATSUB_UI", None)
                else:
                    os.environ["CATSUB_UI"] = value
                ui.reset()

        config.save(cfg)


# ----------------------------------- main ------------------------------------

def cmd_live_read(session: Session) -> None:
    """Launch continuous rxraw Live Read monitor."""
    liveread.run_live_read(session, on_actions=_decode_and_next)


_CLI_HELP = """Usage: python cli.py [options]   (or: bash run.sh [options])

Options:
  -q, --quick           Connect Termux USB bridge (if on Termux), auto-calibrate
                        ASK & FSK loop rate (default 7 s), then launch Live Read
                        and exit when Live Read closes.
  --live                Connect Termux USB bridge (if on Termux) and jump straight
                        into Live Read without re-calibrating; exit on quit.
  --no-cal              Skip calibration when used with --quick.
  --cal-sec=N           Loop-rate calibration duration in seconds (default: 7).
  --chip=CHIP           Termux USB-UART chip (cp210x | ch340 | ft232r), saved to config.
  --ui=BACKEND          Force UI backend (auto | whiptail | curses | plain).
  --plain, --no-ui      Shortcut for --ui=plain.
  -h, --help            Show this help message and exit.
"""


def _opt_value(argv: list, name: str) -> Optional[str]:
    """Extract `--name=val` or `--name val` from argv."""
    prefix = f"--{name}="
    flag = f"--{name}"
    for i, arg in enumerate(argv):
        if arg.startswith(prefix):
            return arg.split("=", 1)[1]
        if arg == flag and i + 1 < len(argv):
            return argv[i + 1]
    return None


def _auto_detect_kat(cfg) -> Optional[str]:
    """If cfg.kat_path is unset or not runnable, try the Termux KAT build path
    and PATH, saving the first working binary. Falls back gracefully to None."""
    try:
        try:
            from . import katcli
        except ImportError:
            import katcli  # type: ignore
    except Exception:
        return None
    cur = (cfg.kat_path or "").strip()
    if cur:
        ver = katcli.version(cur)
        if ver:
            return ver
    candidates = [
        str(Path.home() / "KAT" / "target" / "release" / "kat"),
        "kat",
    ]
    for cand in candidates:
        if cand == cur:
            continue
        ver = katcli.version(cand)
        if ver:
            cfg.kat_path = cand
            try:
                config.save(cfg)
            except OSError:
                pass
            print(f"[quick] KAT auto-detected: {cand} ({ver})", flush=True)
            return ver
    print("[quick] KAT not found (continuing without KAT).", flush=True)
    return None


def _run_quick_start(
    session: Session,
    calibrate: bool = True,
    cal_seconds: float = 7.0,
    chip_override: Optional[str] = None,
) -> int:
    """One-shot fast path: KAT detect -> Termux USB bridge -> ASK/FSK cal -> Live Read -> exit."""
    cfg = session.cfg

    # 0) Auto-detect KAT (e.g. ~/KAT/target/release/kat on Termux) if not already set.
    _auto_detect_kat(cfg)

    # 1) Auto-connect Termux USB bridge when running inside Termux.
    if shutil.which("termux-usb"):
        url = _termux_usb_autostart(cfg, quick=True, chip_override=chip_override)
        if not url:
            return 1
        if cfg.port != url:
            cfg.port = url
            config.save(cfg)
            session.drop()
    elif chip_override:
        cfg.termux_chip = chip_override.strip().lower()
        config.save(cfg)

    # 2) Auto-calibrate loop rate for ASK and FSK (7 s default).
    #    Because rxraw <step> timing depends only on the AVR loop + step_us,
    #    a single measurement applies identically to both ASK and FSK whenever
    #    they share the same rxraw_step_us; if their steps differ, measure both.
    if calibrate:
        ask_step = cfg.step_for(presets.DEFAULT_OOK_PRESET)
        fsk_step = cfg.step_for(presets.DEFAULT_FSK_PRESET)
        orig_preset = cfg.preset
        targets = (
            [("ASK & FSK", orig_preset, ask_step, (presets.DEFAULT_OOK_PRESET, presets.DEFAULT_FSK_PRESET))]
            if ask_step == fsk_step
            else [
                ("ASK", presets.DEFAULT_OOK_PRESET, ask_step, (presets.DEFAULT_OOK_PRESET,)),
                ("FSK", presets.DEFAULT_FSK_PRESET, fsk_step, (presets.DEFAULT_FSK_PRESET,)),
            ]
        )
        try:
            for label, tune_preset, step_val, apply_presets in targets:
                cfg.preset = tune_preset
                print(
                    f"[quick] Calibrating {label} loop rate "
                    f"(step={step_val} us, {cal_seconds:g} s, no fob needed)...",
                    flush=True,
                )
                res = autocal.run_loop_rate_calibration(
                    session.radio(), cfg, seconds=float(cal_seconds), step_us=step_val
                )
                if res is not None:
                    for pkey in apply_presets:
                        cfg.set_overhead(res.overhead_us, pkey)
                    print(
                        f"[quick] {label} calibrated: {step_val} + {res.overhead_us:.2f} = "
                        f"{res.effective_step_us:.2f} us "
                        f"({res.total_bits:,} samples in {res.duration_s:.1f} s)",
                        flush=True,
                    )
                else:
                    print(
                        f"[quick] Warning: {label} calibration got insufficient data "
                        "(keeping existing overhead).",
                        flush=True,
                    )
        except RadioError as exc:
            session.drop()
            print(f"[quick] Radio error during calibration: {exc}", file=sys.stderr)
            return 1
        finally:
            cfg.preset = orig_preset
            config.save(cfg)

    # 3) Jump straight into Live Read and exit when the user quits.
    try:
        cmd_live_read(session)
    except RadioError as exc:
        session.drop()
        print(f"[quick] Radio error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


def main(argv: Optional[list] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "-h" in argv or "--help" in argv:
        print(_CLI_HELP)
        return 0

    cfg = config.load()

    # --ui=whiptail|curses|plain (a flag wins over the config and the env var).
    forced = _opt_value(argv, "ui")
    if forced is None:
        for flag in ("--no-ui", "--plain"):
            if flag in argv:
                forced = "plain"
    if forced:
        cfg.ui = forced
    if cfg.ui and cfg.ui != "auto":
        os.environ["CATSUB_UI"] = cfg.ui
        ui.reset()

    quick_mode = ("--quick" in argv) or ("-q" in argv)
    live_mode = "--live" in argv
    no_cal = "--no-cal" in argv
    chip_override = _opt_value(argv, "chip")
    cal_sec_raw = _opt_value(argv, "cal-sec")
    cal_seconds = 7.0
    if cal_sec_raw is not None:
        try:
            cal_seconds = max(1.0, float(cal_sec_raw))
        except ValueError:
            print(f"Invalid --cal-sec value: {cal_sec_raw!r}", file=sys.stderr)
            return 2

    session = Session(cfg)
    if quick_mode or live_mode:
        try:
            return _run_quick_start(
                session,
                calibrate=(quick_mode and not no_cal),
                cal_seconds=cal_seconds,
                chip_override=chip_override,
            )
        finally:
            session.close()

    items = [
        "Live Read",
        "Capture (rxraw) -> .sub",
        "Capture (recraw, single trigger) -> .sub",
        "Import hex dump -> .sub",
        "Replay .sub",
        "Calibrate timing",
        "Decode with KAT",
        "Inspect .sub (RAW)",
        "Settings",
        "Quit",
    ]
    handlers = {
        0: cmd_live_read,
        1: cmd_capture,
        2: cmd_capture_recraw,
        3: cmd_import_hex,
        4: cmd_replay,
        5: cmd_calibrate,
        6: cmd_decode,
        7: cmd_inspect,
        8: cmd_settings,
    }
    try:
        while True:
            body = (
                f"{cfg.port} @ {cfg.baud} baud\n"
                f"{cfg.freq_mhz:g} MHz, preset {cfg.preset}, "
                f"rxraw step {cfg.step_for()} us "
                f"(effective {cfg.step_for() + cfg.overhead_for():g} us)\n"
                f"work dir: {cfg.work_dir}\n"
                f"UI backend: {ui.backend()}"
            )
            index = ui.menu("CATSUB - CC1101 <-> KAT", items, body,
                            default=0)
            if index is None or index == len(items) - 1:
                break
            handler = handlers.get(index)
            if handler is None:
                break
            try:
                handler(session)
            except RadioError as exc:
                session.drop()
                ui.msg("Radio error", str(exc))
            except KeyboardInterrupt:
                break
            except Exception as exc:  # keep the menu alive
                ui.msg("Error", f"{type(exc).__name__}: {exc}")
    finally:
        session.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
