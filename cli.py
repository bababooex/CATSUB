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

import os
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

try:  # package import (python -m catsub.cli)
    from . import capture, config, parse, presets, replay, ui
    from .serialio import Radio, RadioError
except ImportError:  # flat import (python catsub/cli.py)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import capture
    import config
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


def _raw_dump(cap, cfg, label: str) -> str:
    header = [
        "# CATSUB raw capture",
        f"# source: {label}",
        f"# time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"# frequency: {cap.freq_mhz or cfg.freq_mhz:g} MHz",
        f"# preset: {cfg.preset}",
        f"# rxraw step: {cap.step_us} us"
        f" (effective {cap.step_us + cfg.overhead_us} us)",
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


def pick_preset(cfg) -> Optional[str]:
    keys = list(presets.PRESETS)
    items = [f"{key}  ({presets.sub_name(key)})" for key in keys]
    items.append(f"Keep {cfg.preset}")
    default = keys.index(cfg.preset) if cfg.preset in keys else 0
    index = ui.menu(
        "Preset",
        items,
        f"Current: {cfg.preset}\nModulation / bandwidth profile used by the firmware.",
        default=default,
    )
    if index is None:
        return None
    if index == len(items) - 1:
        return cfg.preset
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
       repeats of the same press collapse into one "xN" entry instead of N
       near-duplicate rows - that, not the dialog's size, was most of why
       the old list did not fit), with noise blips (single-run frames)
       dropped unless nothing else is left to choose from.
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
        rep = reports[indices[0]]
        count_note = f"  x{len(indices)}" if len(indices) > 1 else ""
        items.append(
            f"{rep['runs']} runs, {length} samples "
            f"(~{rep['duration_us'] / 1000:.1f} ms){count_note}"
        )
        representative.append(indices[0])
    default_pos = representative.index(suggested) if suggested in representative else 0
    choice = ui.menu(title, items, "Pick the candidate to convert.", default=default_pos)
    if choice is None:
        return None
    return representative[choice]


# ------------------------------- save dialog ---------------------------------

def _save_frame(frame, cap, cfg, label: str) -> Optional[Path]:
    """Turn one frame into a .sub file, asking for the effective step."""
    step = float(cap.step_us)
    effective = step + cfg.overhead_us
    report = parse.frame_report(frame, step)
    value = ui.ask_float(
        "Effective step in us",
        f"Frame: {report['runs']} runs, {report['total_samples']} samples, "
        f"{report['duration_us'] / 1000.0:.1f} ms, "
        f"shortest run {report['min_run_samples']} sample(s)\n\n"
        f"Effective step = rxraw step ({step:g}) + firmware overhead "
        f"({cfg.overhead_us:g}) = {effective:g} us.\n"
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
    freq_hz = int(round(cfg.freq_mhz * 1e6))
    sub_text = parse.pulses_to_sub(pulses, freq_hz, presets.sub_name(cfg.preset))
    name = f"sub_{cfg.freq_mhz:g}MHz_{cfg.preset}_{_stamp()}.sub"
    path = _write(cfg, name, sub_text)
    ui.msg(
        "Saved",
        f"{path}\n\n{len(pulses)} pulses, step {float(value):g} us, "
        f"{cfg.freq_mhz:g} MHz, preset {cfg.preset}\n"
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
    while True:
        freq = pick_frequency(cfg)
        if freq is None:
            return
        preset = pick_preset(cfg)
        if preset is None:
            return
        seconds = ui.ask_float("Capture window in seconds", default=6.0)
        if seconds is None or seconds <= 0:
            return
        step = ui.ask_int(
            f"rxraw step in us (Enter = {cfg.rxraw_step_us})",
            default=cfg.rxraw_step_us,
            lo=10, hi=2000,
        )
        if step is None:
            return

        cfg.freq_mhz = float(freq)
        cfg.preset = preset
        config.save(cfg)

        lead = float(getattr(cfg, "press_lead_s", 3.0))
        ui.msg(
            "Get ready",
            f"Press and hold the fob button down for the WHOLE window.\n\n"
            f"Window: {seconds:g} s, {freq:g} MHz, preset {preset}, "
            f"step {step} us (effective {step + cfg.overhead_us} us).\n\n"
            f"After you press OK a {lead:g} s countdown starts. Start pressing "
            f"when it says GO - the recording begins at that exact moment.",
        )
        try:
            cap = _run_with_progress(
                "Capturing", f"{freq:g} MHz, sampling every {step} us",
                float(seconds),
                lambda: capture.capture(session.radio(), cfg, float(seconds), step),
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
        return


def cmd_capture_recraw(session: Session) -> None:
    """Single triggered capture (recraw) alongside the main rxraw time
    window (cmd_capture). recraw's own trigger still has no debounce, so
    this retries on the host side when a result looks like a false
    trigger rather than a real press (see capture._looks_like_signal)."""
    cfg = session.cfg
    while True:
        freq = pick_frequency(cfg)
        if freq is None:
            return
        preset = pick_preset(cfg)
        if preset is None:
            return
        step = ui.ask_int(
            f"rxraw step in us (Enter = {cfg.rxraw_step_us})",
            default=cfg.rxraw_step_us, lo=10, hi=2000,
        )
        if step is None:
            return
        attempts = ui.ask_int("Retries on a bad-looking capture", default=3, lo=1, hi=10)
        if attempts is None:
            return

        cfg.freq_mhz = float(freq)
        cfg.preset = preset
        config.save(cfg)

        ui.msg(
            "recraw",
            "Single triggered capture (recraw) - an alternative to the main "
            "rxraw time window.\n\n"
            f"{freq:g} MHz, preset {preset}, step {step} us "
            f"(effective {step + cfg.overhead_us} us).\n\n"
            "recraw's own trigger has no debounce - a stray noise sample can "
            "still start it. This retries on the host side when that "
            "happens; it does not change the firmware.\n\n"
            "Press OK, then press the fob once the radio is waiting.",
        )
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
                freq_mhz=float(freq), on_attempt=_note,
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
        f"rxraw step the dump was captured with (Enter = {cfg.rxraw_step_us})",
        default=cfg.rxraw_step_us,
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
    )
    save_frame_interactive(cap, cfg, label=f"import {getattr(path, 'name', 'pasted')}",
                           allow_retry=False)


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
    try:
        sample = replay.tx_plan(text, cfg)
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
        choice = ui.menu(
            "Transmit frequency",
            [f"Use {cfg_mhz:g} MHz (settings)",
             f"Use {file_mhz:g} MHz (from the .sub file)",
             "Other frequency..."],
            f"The .sub file says {file_mhz:g} MHz.\n"
            f"The settings say {cfg_mhz:g} MHz.\n\n"
            "The CC1101 transmits exactly where `setmhz` points it, so pick "
            "the carrier you actually want on the air.",
            default=0,
        )
        if choice is None:
            return
        if choice == 0:
            use_file_freq = False          # use the frequency from settings
        elif choice == 2:
            value = ui.ask_float("Transmit frequency in MHz", default=cfg_mhz)
            if value is None:
                return
            override_mhz = float(value)
            use_file_freq = False

    try:
        plan = replay.tx_plan(text, cfg, freq_mhz=override_mhz,
                              use_file_freq=use_file_freq)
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
        f"playraw step {cfg.playraw_step_us} us"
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


def cmd_calibrate(session: Session) -> None:
    """Work out whether the rxraw step is right for the protocol on the fob."""
    cfg = session.cfg
    ui.msg(
        "Calibrate timing",
        "Use a fob whose protocol KAT already decodes.\n\n"
        "1. You get a countdown, then the recording starts.\n"
        "2. Press and HOLD the fob button for the whole window.\n"
        "3. CATSUB measures the shortest pulse of the capture and tells you\n"
        "   whether the current sample step is fine, too fine or too coarse.\n\n"
        "No need to know the protocol beforehand.",
    )
    seconds = ui.ask_float("Capture window in seconds", default=6.0)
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

    info = analyse_capture(cap, cfg)
    best = info["suggested"]
    if best is None:
        ui.msg("No signal", "No frame with a carrier was found in this window.")
        return
    choice = ui.menu(
        "Frame to calibrate",
        [f"Frame {best + 1} (suggested)", "Choose another frame..."],
        "Pick the frame with the cleanest repetition.\n\n" + info["catalog"],
        default=0,
    )
    if choice is None:
        return
    if choice == 1:
        best = _choose_frame(info, "Frame to calibrate")
        if best is None:
            return

    runs = info["frames"][best]
    if not runs:
        ui.msg("No signal", "That frame holds no pulses.")
        return
    # Measure across the repeats of the same press, not just one frame: a
    # single frame of a coarse capture is ambiguous (a 2x harmonic explains it
    # just as well and would report a healthy step when it is far too big).
    span = sum(run[1] for run in runs) or 1
    peers = [f for f in info["frames"]
             if f and 0.75 <= (sum(run[1] for run in f) or 1) / span <= 1.33]
    pool = [run for frame in peers for run in frame] if len(peers) > 1 else runs
    measured = ui.confirm(
        "Known pulse length?",
        "Do you know the shortest pulse of this protocol?\n\n"
        "Yes - I will enter it (e.g. 250 for a 250 us half-bit).\n"
        "No  - use the length measured from the capture.",
        default=False,
    )
    nominal = None
    nominal_long = None
    if measured:
        nominal = ui.ask_float("Shortest pulse of that protocol (us)",
                               default=250.0)
        if nominal is None or nominal <= 0:
            return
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
        pool, float(cfg.rxraw_step_us), float(cfg.overhead_us),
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
    if nominal:
        lines.append(f"Nominal shortest pulse:  {plan['unit_us']:.0f} us")
    lines += [
        "",
        f"Samples per pulse now:  {plan['per_unit']:.2f}  "
        f"(rxraw step {cfg.rxraw_step_us} us)",
        "Healthy range:          3 - 12 samples per pulse",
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
            f"~1 + overhead ({cfg.overhead_us:g} us), so the step this protocol "
            "wants is not reachable with your CURRENT overhead at all. This "
            "points at overhead_us itself being wrong, not at the step. Do not "
            "save this suggestion; recalibrate overhead first (ideally with the "
            "te_long cross-check above, on a precisely-timed fob).",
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
    if nominal and quantum > 0:
        correct_step = nominal / quantum
        overhead_suggestion = correct_step - cfg.rxraw_step_us
        lines += [
            "",
            f"Overhead check: at the current rxraw step ({cfg.rxraw_step_us:g} us), "
            f"matching {nominal:.0f} us exactly needs overhead = "
            f"{overhead_suggestion:.2f} us (now {cfg.overhead_us:g} us).",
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
                overhead_long = correct_step_long - cfg.rxraw_step_us
                tolerance = max(1.0, 0.1 * cfg.rxraw_step_us)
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
            and abs(overhead_suggestion - cfg.overhead_us) > 0.1
            and ui.confirm("Save overhead",
                           f"Set firmware overhead to {overhead_suggestion:.2f} us?\n"
                           f"(now {cfg.overhead_us:g} us)")):
        cfg.overhead_us = round(overhead_suggestion, 2)
        config.save(cfg)
        ui.msg("Saved", f"overhead_us = {cfg.overhead_us:g} us.\n\n"
                        "Capture a fob again and run Decode to confirm KAT "
                        "still reads it.")

    if plan["advice"] == "ok" or plan.get("unreachable"):
        return
    new_step = int(round(plan["effective_step_us"] - cfg.overhead_us))
    if new_step == int(cfg.rxraw_step_us):
        return
    if not ui.confirm("Save", f"Set rxraw step to {new_step} us?"):
        return
    cfg.rxraw_step_us = new_step
    if ui.confirm("playraw step",
                  f"Also set the playraw step to {new_step} us?\n"
                  f"(now {cfg.playraw_step_us} us)"):
        cfg.playraw_step_us = new_step
    config.save(cfg)
    ui.msg("Saved", f"rxraw step = {new_step} us "
                    f"(effective {new_step + cfg.overhead_us:.0f} us).\n\n"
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
    if not path.exists():
        ui.msg("Missing file", str(path))
        return

    decodes, error = katcli.decode(cfg.kat_path, str(path))
    if error:
        ui.msg("KAT error", error)
        return
    if not decodes:
        ui.msg("No match", f"{path.name}: KAT recognised nothing.")
        return
    lines = [f"{i + 1}. {item}" for i, item in enumerate(decodes)]
    ui.msg("Decoded", "\n".join(lines))
    # emit-next deliberately left out here: it generates the next rolling
    # code for TRANSMISSION, which is out of scope while this build is
    # decode-only (playraw's own timing isn't calibrated yet - see main()'s
    # item list). katcli.emit_next still exists and works on its own.


def _settings_rows(cfg) -> List[str]:
    """Menu labels, rebuilt from the config on every iteration."""
    return [
        f"Port: {cfg.port}",
        f"Baud rate: {cfg.baud}",
        f"Frequency: {cfg.freq_mhz:g} MHz",
        f"Preset: {cfg.preset}",
        f"rxraw step: {cfg.rxraw_step_us} us (effective "
        f"{cfg.rxraw_step_us + cfg.overhead_us} us)",
        f"Firmware overhead: {cfg.overhead_us} us",
        f"playraw step: {cfg.playraw_step_us} us",
        f"Buffer: {cfg.buffer_bytes} bytes / max {cfg.addraw_max_bytes} bytes per addraw",
        f"Frame gap: {getattr(cfg, 'min_gap_samples', 400)} samples",
        f"Press countdown: {getattr(cfg, 'press_lead_s', 3.0):g} s",
        f"KAT binary: {cfg.kat_path}",
        f"Work directory: {cfg.work_dir}",
        f"Denoise before export: {'on' if getattr(cfg, 'denoise_enabled', False) else 'off'}",
        f"Denoise threshold: {getattr(cfg, 'denoise_min_samples', 2)} samples",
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
            value = ui.ask("Serial port", cfg.port)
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
            value = ui.ask_int("rxraw step in us", default=cfg.rxraw_step_us,
                               lo=10, hi=2000)
            if value:
                cfg.rxraw_step_us = value
        elif index == 5:
            # ask_float, not ask_int: a calibrated overhead is rarely a whole
            # number (e.g. 6.43 us) and used to get silently rounded here.
            # ask_float has no lo/hi (unlike ask_int), so check the range here.
            value = ui.ask_float("Firmware overhead in us", default=cfg.overhead_us)
            if value is not None and 0 <= value <= 200:
                cfg.overhead_us = float(value)
        elif index == 6:
            value = ui.ask_int("playraw step in us", default=cfg.playraw_step_us,
                               lo=10, hi=2000)
            if value:
                cfg.playraw_step_us = value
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
                f"At {cfg.rxraw_step_us + cfg.overhead_us} us per sample, "
                f"400 samples = {(cfg.rxraw_step_us + cfg.overhead_us) * 400 / 1000:.0f} ms.",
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
            value = ui.ask(f"KAT binary path (now: {current})", cfg.kat_path)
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

        config.save(cfg)


# ----------------------------------- main ------------------------------------

def main(argv: Optional[list] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cfg = config.load()

    # --ui=whiptail|curses|plain (a flag wins over the config and the env var).
    forced = next((a.split("=", 1)[1] for a in argv if a.startswith("--ui=")), None)
    if forced is None:
        for flag in ("--no-ui", "--plain"):
            if flag in argv:
                forced = "plain"
    if forced:
        cfg.ui = forced
    if cfg.ui and cfg.ui != "auto":
        os.environ["CATSUB_UI"] = cfg.ui
        ui.reset()

    session = Session(cfg)
    # Decode-only for now: TX (Replay .sub / emit-next) is taken out of the
    # menu until playraw's own timing is calibrated the same way rxraw's is -
    # right now a replayed .sub comes out with scattered, wrong pulse widths
    # (see cmd_replay/parse.pulses_to_tx_bytes, still in the code but
    # unreachable from here on purpose).
    items = [
        "Capture (rxraw) -> .sub",
        "Capture (recraw, single trigger) -> .sub",
        "Import hex dump -> .sub",
        "Calibrate timing",
        "Decode with KAT",
        "Settings",
        "Quit",
    ]
    handlers = {
        0: cmd_capture,
        1: cmd_capture_recraw,
        2: cmd_import_hex,
        3: cmd_calibrate,
        4: cmd_decode,
        5: cmd_settings,
    }
    try:
        while True:
            body = (
                f"{cfg.port} @ {cfg.baud} baud\n"
                f"{cfg.freq_mhz:g} MHz, preset {cfg.preset}, "
                f"rxraw step {cfg.rxraw_step_us} us "
                f"(effective {cfg.rxraw_step_us + cfg.overhead_us} us)\n"
                f"work dir: {cfg.work_dir}\n"
                f"UI backend: {ui.backend()}"
            )
            index = ui.menu("CATSUB - CC1101 <-> KAT", items, body,
                            default=len(items) - 1)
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
