"""Offline tests: no Arduino, no pyserial, no KAT binary.

Run:  python tests/test_parse.py      (or: python -m pytest tests)
"""

from __future__ import annotations

import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.dirname(os.path.abspath(__file__))
for _p in (ROOT, PKG):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402
import parse  # noqa: E402
import presets  # noqa: E402
import ui  # noqa: E402

import cli  # noqa: E402


FAILS = []


def check(name, cond, info=""):
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {info}")
        FAILS.append(name)


# ---------------------------------- parse ------------------------------------

def test_parse():
    print("parse:")
    # A 433.92 MHz OOK frame: 8 sample HIGH, 8 LOW, repeated.
    hex_text = "FF00" * 8
    runs = parse.hex_to_runs(hex_text)
    check("hex_to_runs merges bytes into runs", runs[:2] == [(True, 8), (False, 8)] and len(runs) == 16, runs)

    pulses = parse.runs_to_pulses(runs, 10.0)
    check("runs_to_pulses scales by step", [p[1] for p in pulses[:2]] == [80, 80], pulses)

    sub = parse.pulses_to_sub(pulses, 433_920_000, "FuriHalSubGhzPresetOok650Async")
    check("pulses_to_sub has Frequency", "Frequency: 433920000" in sub, sub)
    check("pulses_to_sub has RAW_Data", "RAW_Data:" in sub)

    freq, preset, back = parse.sub_to_pulses(sub)
    check("sub_to_pulses round trip", (freq, back) == (433_920_000, pulses), (freq, back))

    bits = parse.pulses_to_bits(pulses, 10.0)
    check("pulses_to_bits", isinstance(bits, list) and bits, bits[:8])

    # Two frames separated by a long LOW gap.
    long_gap = [(True, 16), (False, 900), (True, 16), (False, 40)]
    frames = parse.split_frames(long_gap, min_gap_samples=400)
    check("split_frames splits on a long gap", len(frames) == 2, frames)

    silent = [(False, 900)]
    check("frame_report flags a silent frame", parse.frame_report(silent, 10.0)["silent"] is True)
    check("capture_report counts samples",
          parse.capture_report(runs, 1024)["total_samples"] == 128)
    check("resolution_advice on nothing captured",
          "No signal" in (parse.resolution_advice({"runs": 0}) or ""))
    check("resolution_advice silent on a clean capture",
          parse.resolution_advice({"runs": 40, "min_run_samples": 8, "saturated": False}) is None)


# --------------------------------- presets -----------------------------------

def test_presets():
    print("presets:")
    check("OOK650 exists", "OOK650" in presets.PRESETS)
    check("in_cc1101_band 433.92", presets.in_cc1101_band(433.92) is True)
    check("in_cc1101_band 195", presets.in_cc1101_band(195.0) is False)


# --------------------------------- config ------------------------------------

def test_config():
    print("config:")
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "catsub.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write('{"serial_port": "/dev/ttyUSB1", "recraw_arg": 40, "overhead_us": 9}')
        cfg = config.load(p)
        check("legacy serial_port is read", cfg.port == "/dev/ttyUSB1", cfg.port)
        check("legacy recraw_arg maps to rxraw_step_us", cfg.rxraw_step_us == 40, cfg.rxraw_step_us)
        check("effective step adds overhead", cfg.effective_step_us == 49.0, cfg.effective_step_us)
        out = config.save(cfg, p)
        check("save writes new key names", '"rxraw_step_us"' in out.read_text(), out)

        check("mod_key tells ASK/FSK apart", presets.mod_key("OOK650") == "ASK"
              and presets.mod_key("FM238") == "FSK")
        cfg.preset = "OOK650"
        check("step_for falls back to rxraw_step_us", cfg.step_for() == 40, cfg.step_for())
        cfg.set_step(55)
        check("set_step only changes OOK650's modulation (ASK)", cfg.step_for() == 55, cfg.step_for())
        cfg.preset = "FM238"
        check("FSK step is unaffected by the ASK calibration", cfg.step_for() == 40, cfg.step_for())
        check("step_for(preset) reads another preset's modulation without switching",
              cfg.step_for("OOK650") == 55, cfg.step_for("OOK650"))


# ------------------------- save flow (the old dead end) ----------------------

class FakeCap:
    """Stands in for capture.Capture - only what the save flow touches."""

    def __init__(self, frames, step_us=10.0):
        self.runs = [r for f in frames for r in f]
        self.frames = frames
        self.step_us = step_us
        self.seconds = 2.0
        self.hex_text = "FF00" * 8
        self.freq_mhz = 433.92
        self.report = parse.capture_report(self.runs, 1024)

    @property
    def usable(self):
        return any(not parse.frame_report(f, self.step_us)["silent"] for f in self.frames)


def _scripted(menu_answers, int_answers, log):
    """Replace the UI with canned answers and record what was asked."""
    answers = list(menu_answers)
    ints = list(int_answers)

    def fake_menu(title, items=None, text="", default=0):
        log.append(("menu", title, list(items or []), text))
        return answers.pop(0) if answers else None

    def fake_ask_int(title, default=0, lo=None, hi=None):
        log.append(("ask_int", title, default))
        return ints.pop(0) if ints else None

    def fake_ask_float(title, text="", default=0.0):
        log.append(("ask_float", title))
        return float(default)

    def fake_ask(title, text="", default=""):
        log.append(("ask", title))
        return str(default)

    def fake_confirm(title, text="", default=True):
        log.append(("confirm", title))
        return True

    def fake_msg(title, text=""):
        log.append(("msg", title, text))

    def fake_textbox(title, text=""):
        log.append(("textbox", title))

    ui.menu, ui.ask_int, ui.confirm, ui.msg, ui.textbox = (
        fake_menu, fake_ask_int, fake_confirm, fake_msg, fake_textbox)
    ui.ask_float, ui.ask = fake_ask_float, fake_ask


def test_save_flow():
    print("save flow:")
    real = (ui.menu, ui.ask_int, ui.confirm, ui.msg, ui.textbox, ui.ask_float, ui.ask)
    with tempfile.TemporaryDirectory() as d:
        cfg = config.Config(work_dir=d)

        # 1) A silent first frame and a good second one: the suggestion must be
        #    the good frame, and the .sub must be written.
        log = []
        silent = [(False, 700)]
        good = [(True, 8), (False, 8)] * 20
        _scripted([0], [], log)          # 0 = "convert the suggested frame"
        try:
            cap = FakeCap([silent, good])
            res = cli.save_frame_interactive(cap, cfg)
        finally:
            (ui.menu, ui.ask_int, ui.confirm, ui.msg, ui.textbox,
             ui.ask_float, ui.ask) = real
        sub = str(res[1]) if res and res[0] == "saved" else None
        check("bad first frame is skipped by the suggestion",
              res and res[0] == "saved", res)
        check("the .sub file exists", bool(sub) and os.path.exists(sub), sub)
        if sub:
            text = open(sub, encoding="utf-8").read()
            check(".sub has a Frequency line", "Frequency:" in text)
            check(".sub has RAW_Data", "RAW_Data:" in text)
        check("a raw .hex companion was written first",
              any(os.path.exists(os.path.join(d, f)) for f in os.listdir(d) if f.endswith(".hex")))

        # 2) An empty window (fob pressed too late) must not dead-end:
        #    only show / raw / retry / discard, and no .sub.
        log = []
        _scripted([0], [], log)          # 0 = first item of the reduced menu
        try:
            res = cli.save_frame_interactive(FakeCap([]), cfg)
        finally:
            (ui.menu, ui.ask_int, ui.confirm, ui.msg, ui.textbox,
             ui.ask_float, ui.ask) = real
        items = log[0][2]
        check("empty capture offers no 'convert' entry",
              not any("onvert" in i for i in items), items)
        check("empty capture still allows saving the raw dump",
              any("raw" in i.lower() for i in items), items)
        check("empty capture ends without a .sub", not res or res[0] != "saved", res)

        # 3) An out-of-range frame number re-prompts instead of dropping the capture.
        log = []
        _scripted([1, 0], [99, 2], log)  # "choose another frame" -> 99 -> 2 -> then suggested/save
        try:
            res = cli.save_frame_interactive(FakeCap([silent, good, good]), cfg)
        finally:
            (ui.menu, ui.ask_int, ui.confirm, ui.msg, ui.textbox,
             ui.ask_float, ui.ask) = real
        check("an invalid frame number is rejected with a message",
              any(m[0] == "msg" for m in log), [m[0] for m in log])
        check("...and the capture survives (menu shown again or a .sub saved)",
              sum(1 for m in log if m[0] == "menu") >= 2 or (res and res[0] == "saved"), res)


def main():
    test_parse()
    test_presets()
    test_config()
    test_save_flow()
    print()
    if FAILS:
        print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
        return 1
    print("all offline tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
