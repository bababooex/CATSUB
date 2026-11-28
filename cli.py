"""CATSUB command line - a menu driven front end for the CC1101 tool.

Launch either way:
    python -m catsub.cli
    python catsub/cli.py          (works from the repository folder)

UI backend is picked at runtime: whiptail -> dialog -> curses -> plain text
(override with the CATSUB_UI environment variable). Nothing is terminal
specific, so the same menu works in Termux, over ssh or in a pipe.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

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
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _raw_dump(cap, cfg, label: str) -> str:
    header = [
        "# CATSUB raw capture",
        f"# source: {label}",
        f"# time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"# frequency: {cfg.freq_mhz:g} MHz",
        f"# preset: {cfg.preset}",
        f"# rxraw step: {cap.step_us} us"
        f" (effective {cap.step_us + cfg.overhead_us} us)",
        f"# window: {cap.seconds:g} s",
        f"# runs: {cap.report.get('runs', 0)}",
        f"# frames: {len(cap.frames)}",
        "",
    ]
    return "\n".join(header) + cap.hex_text.strip() + "\n"


def _run_with_progress(title: str, text: str, seconds: float, func):
    """Run `func` while the UI shows a progress bar for `seconds`."""
    box: dict = {}

    def worker() -> None:
        try:
            box["value"] = func()
        except BaseException as exc:  # re-raised in the calling thread
            box["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    ui.progress(title, text, seconds)
    thread.join()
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

def pick_frequency(cfg) -> Optional[float]:
    items = [f"{freq:g} MHz" for freq in presets.COMMON_FREQS_MHZ]
    items.append("Other frequency...")
    items.append(f"Keep {cfg.freq_mhz:g} MHz")
    index = ui.menu(
        "Frequency",
        items,
        f"Current: {cfg.freq_mhz:g} MHz\nPick a band or type your own value.",
        default=len(items) - 1,
    )
    if index is None:
        return None
    if index == len(items) - 1:
        return float(cfg.freq_mhz)
    if index == len(items) - 2:
        value = ui.ask_float("Frequency in MHz", cfg.freq_mhz)
        if value is None:
            return None
        freq = float(value)
    else:
        freq = float(presets.COMMON_FREQS_MHZ[index])
    if not presets.in_cc1101_band(freq):
        ui.msg(
            "Frequency warning",
            f"{freq:g} MHz is outside the usable CC1101 bands "
            "(300-348, 387-464, 779-928 MHz).\n\n"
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


# ------------------------------- save dialog ---------------------------------

def _save_frame(frame, cap, cfg, label: str) -> Optional[Path]:
    """Turn one frame into a .sub file, asking for the effective step."""
    step = float(cap.step_us)
    effective = step + cfg.overhead_us
    report = parse.frame_report(frame, step)
    body = (
        f"{report['runs']} runs, {report['duration_us'] / 1000.0:.1f} ms, "
        f"shortest run {report['min_run_samples']} sample(s)\n\n"
        f"Effective step = rxraw step ({step:g}) + firmware overhead "
        f"({cfg.overhead_us:g}) = {effective:g} us.\n"
        "Fine tune it if KAT does not decode the result."
    )
    value = ui.ask_float(
        "Effective step in us",
        f"rxraw step {cap.step_us:g} us + firmware overhead {cfg.overhead_us:g} us",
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
    sub_text = parse.pulses_to_sub(pulses, cfg.freq_mhz, presets.sub_name(cfg.preset))
    name = f"sub_{cfg.freq_mhz:g}MHz_{cfg.preset}_{_stamp()}.sub"
    path = _write(cfg, name, sub_text)
    ui.msg(
        "Saved",
        f"{path}\n\n{pulses.__len__()} pulses, step {float(value):g} us, "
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
    step = float(cap.step_us)
    raw_path = _write(cfg, f"raw_{_stamp()}.hex", _raw_dump(cap, cfg, label))

    frames = list(cap.frames)
    reports = [parse.frame_report(frame, step) for frame in frames]
    usable = [i for i, rep in enumerate(reports) if not rep["silent"]]
    suggested = max(usable, key=lambda i: reports[i]["runs"]) if usable else None
    advice = parse.resolution_advice(cap.report)

    while True:
        body = [f"Raw dump saved to:\n{raw_path}", ""]
        if advice:
            body.append(f"Note: {advice}")
            body.append("")
        if suggested is None:
            body.append("No frame with a carrier was found in this window.")
        else:
            body.append(f"{len(frames)} frame group(s) found:")
            for i, frame in enumerate(frames):
                mark = " <-- suggested" if i == suggested else ""
                body.append(f"  {i + 1}. {parse.describe_frame(frame, step)}{mark}")

        actions = []
        items = []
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

        index = ui.menu("Save capture", items, "\n".join(body))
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
        else:  # choose -> stay here until a valid frame is picked
            while True:
                body_line = "\n".join(
                    f"{i + 1}. {parse.describe_frame(frame, step)}"
                    + ("  (silent - no carrier)" if reports[i]["silent"] else "")
                    for i, frame in enumerate(frames)
                )
                value = ui.ask_int(
                    "Frame to convert", (suggested or 0) + 1,
                    lo=1, hi=len(frames),
                )
                if value is None:
                    chosen = None
                    break
                if 1 <= value <= len(frames):
                    if reports[value - 1]["silent"]:
                        ui.msg(
                            "Silent frame",
                            f"Frame {value} contains no carrier (no HIGH run), so "
                            "it would not decode.\n\nFrames:\n" + body_line,
                        )
                        continue
                    chosen = value - 1
                    break
                ui.msg(
                    "Invalid choice",
                    f"Pick a number between 1 and {len(frames)}.\n\n{body_line}",
                )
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
        seconds = ui.ask_float("Capture window in seconds", 6.0)
        if seconds is None or seconds <= 0:
            return
        step = ui.ask_int(
            f"rxraw step in us (Enter = {cfg.rxraw_step_us})", cfg.rxraw_step_us,
            lo=10, hi=2000,
        )
        if step is None:
            return

        cfg.freq_mhz = float(freq)
        cfg.preset = preset
        config.save(cfg)

        ui.msg(
            "Get ready",
            f"Confirm, then press and hold the fob button.\n\n"
            f"Window: {seconds:g} s, {freq:g} MHz, preset {preset}, "
            f"step {step} us (effective {step + cfg.overhead_us} us).",
        )
        try:
            cap = _run_with_progress(
                "Capturing", f"{freq:g} MHz, sampling every {step} us ...",
                float(seconds),
                lambda: capture.capture(session.radio(), cfg, float(seconds), step),
            )
        except RadioError as exc:
            session.drop()
            ui.msg("Radio error", str(exc))
            return

        result = save_frame_interactive(cap, cfg, label="rxraw capture")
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

    payload = capture.hex_payload(text)
    if not payload:
        ui.msg("Empty dump", "No hex bytes were found in that file.")
        return
    step = ui.ask_int(
        f"rxraw step the dump was captured with (Enter = {cfg.rxraw_step_us})",
        cfg.rxraw_step_us, lo=10, hi=2000,
    )
    if step is None:
        return

    runs = parse.hex_to_runs(payload)
    cap = capture.Capture(
        runs=runs,
        frames=parse.split_frames(runs),
        hex_text=payload,
        step_us=int(step),
        seconds=0.0,
        report=parse.capture_report(runs, cfg.buffer_bytes),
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
        plan = replay.tx_plan(text, cfg)
    except Exception as exc:
        ui.msg("Cannot read .sub", f"{path.name}: {exc}")
        return

    body = (
        f"File: {path.name}\n"
        f"{plan.freq_hz / 1e6:g} MHz, preset {plan.preset_key}\n"
        f"{plan.pulses} pulses -> {plan.bits} bits -> {plan.bytes_total} bytes\n"
        f"{len(plan.chunks)} addraw chunk(s), {plan.duration_ms:.1f} ms\n"
        f"playraw step {cfg.playraw_step_us} us"
    )
    if not ui.confirm("Transmit", body + "\n\nSend it now?"):
        return
    try:
        replay.transmit(session.radio(), cfg, text)
    except RadioError as exc:
        session.drop()
        ui.msg("Radio error", str(exc))
        return
    ui.msg("Sent", f"{plan.pulses} pulses transmitted from {path.name}.")


def cmd_calibrate(session: Session) -> None:
    """Measure the real sampling step from a fob signal KAT can decode."""
    cfg = session.cfg
    ui.msg(
        "Calibrate timing",
        "Use a fob whose protocol KAT already decodes.\n\n"
        "1. Press and hold it during the capture.\n"
        "2. Enter the short pulse length of that protocol.\n"
        "CATSUB then derives the real sampling step from the shortest run.",
    )
    seconds = ui.ask_float("Capture window in seconds", 6.0)
    if seconds is None or seconds <= 0:
        return
    try:
        cap = _run_with_progress(
            "Calibrating", "Press and hold the fob now ...", float(seconds),
            lambda: capture.capture(session.radio(), cfg, float(seconds)),
        )
    except RadioError as exc:
        session.drop()
        ui.msg("Radio error", str(exc))
        return
    if not cap.usable:
        ui.msg("No signal", "No carrier was captured. Try again with a longer "
                            "window and check the frequency/preset.")
        return

    reports = [parse.frame_report(frame, cap.step_us) for frame in cap.frames]
    usable = [i for i, rep in enumerate(reports) if not rep["silent"]]
    best = max(usable, key=lambda i: reports[i]["runs"])
    shortest = reports[best]["min_run_samples"]
    nominal = ui.ask_float("Nominal short pulse of that protocol (us)", 320.0)
    if nominal is None or nominal <= 0:
        return
    effective = float(nominal) / max(1, shortest)
    new_step = int(round(effective - cfg.overhead_us))
    if new_step < 10:
        new_step = 10
    ui.msg(
        "Result",
        f"Frame {best + 1}: shortest run = {shortest} sample(s)\n"
        f"Nominal short pulse = {float(nominal):g} us\n\n"
        f"Effective step  ~ {effective:.1f} us\n"
        f"rxraw step      ~ {new_step} us "
        f"(effective - overhead {cfg.overhead_us:g})\n\n"
        f"Current rxraw step: {cfg.rxraw_step_us} us",
    )
    if not ui.confirm("Save", f"Set rxraw step to {new_step} us?"):
        return
    cfg.rxraw_step_us = new_step
    config.save(cfg)
    ui.msg("Saved", f"rxraw step = {new_step} us "
                    f"(effective {new_step + cfg.overhead_us} us).")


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
    if not ui.confirm("Emit", "Write the next code with KAT (emit next)?"):
        return
    out = path.with_name(path.stem + "_next.sub")
    ok, message = katcli.emit_next(cfg.kat_path, str(path), str(out))
    ui.msg("Done" if ok else "Failed", message or str(out))


def cmd_settings(session: Session) -> None:
    cfg = session.cfg
    labels = [
        f"Port: {cfg.port}",
        f"Baud rate: {cfg.baud}",
        f"Frequency: {cfg.freq_mhz:g} MHz",
        f"Preset: {cfg.preset}",
        f"rxraw step: {cfg.rxraw_step_us} us (effective "
        f"{cfg.rxraw_step_us + cfg.overhead_us} us)",
        f"Firmware overhead: {cfg.overhead_us} us",
        f"playraw step: {cfg.playraw_step_us} us",
        f"Buffer: {cfg.buffer_bytes} bytes / max {cfg.addraw_max_bytes} bytes per addraw",
        f"KAT binary: {cfg.kat_path}",
        f"Work directory: {cfg.work_dir}",
        "Back",
    ]
    while True:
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
            value = ui.ask_int("Baud rate", cfg.baud, lo=1200, hi=2000000)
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
            value = ui.ask_int("rxraw step in us", cfg.rxraw_step_us, lo=10, hi=2000)
            if value:
                cfg.rxraw_step_us = value
        elif index == 5:
            value = ui.ask_int("Firmware overhead in us", cfg.overhead_us, lo=0, hi=200)
            if value is not None and value >= 0:
                cfg.overhead_us = value
        elif index == 6:
            value = ui.ask_int("playraw step in us", cfg.playraw_step_us, lo=10,
                               hi=2000)
            if value:
                cfg.playraw_step_us = value
        elif index == 7:
            value = ui.ask_int("RECORDINGBUFFERSIZE (bytes)", cfg.buffer_bytes,
                               lo=128, hi=8192)
            if value:
                cfg.buffer_bytes = value
            value = ui.ask_int("Max bytes per addraw", cfg.addraw_max_bytes,
                               lo=8, hi=120)
            if value:
                cfg.addraw_max_bytes = value
        elif index == 8:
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
        elif index == 9:
            value = ui.ask("Work directory", cfg.work_dir)
            if value:
                cfg.work_dir = str(Path(value).expanduser())

        config.save(cfg)
        labels[0] = f"Port: {cfg.port}"
        labels[1] = f"Baud rate: {cfg.baud}"
        labels[2] = f"Frequency: {cfg.freq_mhz:g} MHz"
        labels[3] = f"Preset: {cfg.preset}"
        labels[4] = (f"rxraw step: {cfg.rxraw_step_us} us (effective "
                     f"{cfg.rxraw_step_us + cfg.overhead_us} us)")
        labels[5] = f"Firmware overhead: {cfg.overhead_us} us"
        labels[6] = f"playraw step: {cfg.playraw_step_us} us"
        labels[7] = (f"Buffer: {cfg.buffer_bytes} bytes / max "
                     f"{cfg.addraw_max_bytes} bytes per addraw")
        labels[8] = f"KAT binary: {cfg.kat_path}"
        labels[9] = f"Work directory: {cfg.work_dir}"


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
    items = [
        "Capture (rxraw) -> .sub",
        "Replay .sub",
        "Import hex dump -> .sub",
        "Calibrate timing",
        "Decode with KAT",
        "Settings",
        "Quit",
    ]
    handlers = {
        0: cmd_capture,
        1: cmd_replay,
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
