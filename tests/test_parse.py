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

import autocal  # noqa: E402
import capture  # noqa: E402
import config  # noqa: E402
import inspector  # noqa: E402
import katcli  # noqa: E402
import liveread  # noqa: E402
import parse  # noqa: E402
import presets  # noqa: E402
import replay  # noqa: E402
import ui  # noqa: E402
from pathlib import Path  # noqa: E402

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

    denoised = parse.denoise_runs([(True, 5), (False, 1), (True, 4)], min_samples=2)
    check("denoise_runs preserves total pulse duration", denoised == [(True, 10)], denoised)

    _, _, nonzero = parse.sub_to_pulses("Frequency: 433920000\nRAW_Data: 400 0 -400\n")
    check("sub_to_pulses ignores zero entries",
          nonzero == [(True, 400), (False, 400)], nonzero)

    banner_text = (
        "CC1101 initialized.\n"
        "Recording raw data...\n"
        "Frequency: 433.92\n"
        "FF00 AA55\n"
        "---\n"
        "00, FF\n"
    )
    cleaned = capture.hex_payload(banner_text)
    check("hex_payload drops banners/status text and keeps hex lines",
          cleaned == "FF00 AA55\n00, FF", cleaned)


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

        cfg.preset = "OOK270"
        cfg.set_overhead(8.25)
        check("overhead is shared across ASK presets (OOK270 -> OOK650)",
              cfg.overhead_for("OOK650") == 8.25, cfg.overhead_for("OOK650"))
        check("FSK overhead is unaffected by ASK calibration",
              cfg.overhead_for("FM476") == 9.0, cfg.overhead_for("FM476"))

        p2 = os.path.join(d, "legacy.json")
        with open(p2, "w", encoding="utf-8") as f:
            f.write('{"overhead_us": 0, "overhead_by_preset": {"OOK270": 8.5, "FM476": 11.0}}')
        cfg2 = config.load(p2)
        check("legacy overhead_by_preset migrates to ASK/FSK",
              cfg2.overhead_for("OOK650") == 8.5 and cfg2.overhead_for("FM238") == 11.0,
              cfg2.overhead_by_mod)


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
        self.preset = ""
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


def test_autocal():
    print("autocal:")
    # 1) Loop-rate measurement: simulate rxraw 50 with true effective step = 62.5 us
    #    (16,000 samples/s = 4,000 hex chars/s; 200 hex chars per 0.05 s chunk).
    chunks = [(0.02, b"rxraw 50\r\nok\r\n")]
    for i in range(1, 61):  # 0.05 s .. 3.00 s
        t = i * 0.05
        chunks.append((t, b"AA" * 100 + b"\r\n"))
    res = autocal.measure_loop_rate(chunks, step_us=50, baud=250000)
    check("loop rate returns a result", res is not None, res)
    if res is not None:
        check("loop rate measures effective step (~62.5 us)",
              abs(res.effective_step_us - 62.5) < 0.2, res.effective_step_us)
        check("loop rate measures overhead (~12.5 us)",
              abs(res.overhead_us - 12.5) < 0.2, res.overhead_us)
        check("loop rate R^2 is near 1.0", res.r_squared > 0.999, res.r_squared)
        check("loop rate not saturated at 250000 baud", not res.uart_saturated, res.uart_utilization)

    # 2) Same byte rate (~4040 B/s) at 38400 baud (~3840 B/s max) flags saturation.
    sat = autocal.measure_loop_rate(chunks, step_us=50, baud=38400)
    check("loop rate flags UART saturation at low baud",
          sat is not None and sat.uart_saturated, sat)

    # 3) Burst / block-dump mode (cc1101-tool style): 8192 samples (2048 hex chars)
    #    recorded in 0.480 s (58.59 us/sample), then dumped over UART in 0.150 s
    #    (overall average ~76.9 us/sample). Must recover ~58.59 us, NOT 76.9 us.
    burst_chunks = [(0.01, b"rxraw 50\r\n")]
    t = 0.01
    for _ in range(5):
        t += 0.480  # quiet sampling phase (8192 samples @ 58.59 us)
        # 16 chunks over 0.150 s (128 hex chars each = 2048 hex chars = 8192 bits)
        for j in range(16):
            burst_chunks.append((t + j * 0.010, b"A" * 128 + b"\r\n"))
        t += 15 * 0.010
    bres = autocal.measure_loop_rate(burst_chunks, step_us=50, baud=250000)
    check("burst mode detected", bres is not None and bres.mode == "burst", bres)
    if bres is not None:
        check("burst mode recovers sampling step (~58.6 us, ignoring dump pause)",
              abs(bres.effective_step_us - 58.59) < 0.5, bres.effective_step_us)
        check("burst mode reports dump pause (~150 ms)",
              abs(bres.dump_pause_ms - 150.0) < 5.0, bres.dump_pause_ms)

    # 4) Too little data returns None.
    check("loop rate returns None on empty stream",
          autocal.measure_loop_rate([], step_us=50) is None)

    # 4) 2-pass KAT sweep: 8-sample runs, mock decoder accepts 350..450 us pulses
    #    -> true effective step window is [43.75, 56.25] us, midpoint = 50.0 us.
    #    Start intentionally off (step=40, current_overhead=25 -> center=65 us).
    runs = [(True, 8), (False, 8)] * 10

    def mock_decode(path):
        text = open(path, encoding="utf-8").read()
        _, _, pulses = parse.sub_to_pulses(text)
        dur = pulses[0][1]
        if 350 <= dur <= 450:
            return [katcli.Decode("MockProto", "raw", 433920000, "ok")], None
        return [], None

    sw = autocal.kat_sweep_calibrate(
        runs=runs,
        step_us=40,
        current_overhead_us=25.0,
        freq_hz=433_920_000,
        preset_sub_name="FuriHalSubGhzPresetOok650Async",
        decode_fn=mock_decode,
    )
    check("kat sweep succeeds", sw.ok and sw.protocol == "MockProto", sw)
    check("kat sweep centers optimal effective step (~50.0 us)",
          abs(sw.optimal_effective_us - 50.0) < 0.6, sw.optimal_effective_us)
    check("kat sweep recovers optimal overhead (~10.0 us)",
          abs(sw.optimal_overhead_us - 10.0) < 0.6, sw.optimal_overhead_us)
    check("kat sweep computes margin (~12.5%)",
          10.0 <= sw.margin_pct <= 15.0, sw.margin_pct)

    # 5) KAT sweep failure and fatal error propagation.
    no_dec = autocal.kat_sweep_calibrate(
        runs=runs, step_us=40, current_overhead_us=0.0,
        freq_hz=433_920_000, preset_sub_name="FuriHalSubGhzPresetOok650Async",
        decode_fn=lambda _p: ([], None),
    )
    check("kat sweep reports failure when nothing decodes", not no_dec.ok and bool(no_dec.error))

    err_dec = autocal.kat_sweep_calibrate(
        runs=runs, step_us=40, current_overhead_us=0.0,
        freq_hz=433_920_000, preset_sub_name="FuriHalSubGhzPresetOok650Async",
        decode_fn=lambda _p: ([], "KAT binary not found"),
    )
    check("kat sweep stops on fatal KAT error",
          not err_dec.ok and err_dec.probes == 1 and "not found" in (err_dec.error or ""))


def test_replay():
    print("replay:")
    pulses = [(True, 400), (False, 400)] * 5
    sub = parse.pulses_to_sub(pulses, 433_920_000, "FuriHalSubGhzPresetOok270Async")
    cfg = config.Config(preset="OOK270", rxraw_step_us=50, overhead_us=8.27, tx_overhead_trim_us=0.73)
    # step = 58.27, overhead = 8.27, tx_trim = 0.73 -> raw = 49.27 -> rounds to 49
    # actual_step = 49 + 8.27 + 0.73 = 58.0
    plan = replay.tx_plan(sub, cfg)
    check("tx_plan rounds firmware_step_us to integer",
          plan.firmware_step_us == 49.0, plan.firmware_step_us)
    check("tx_plan aligns effective step_us with rounded integer",
          abs(plan.step_us - 58.0) < 1e-6, plan.step_us)

    # Verify transmit() sends integer playraw and checks for firmware errors.
    sent = []

    class FakeRadio:
        def __init__(self, fail_playraw=False):
            self.fail_playraw = fail_playraw

        def cmd(self, command, **_kw):
            sent.append(command)
            if self.fail_playraw and command.startswith("playraw"):
                return "error: bad argument"
            return "ok"

        def set_frequency(self, freq_mhz):
            sent.append(f"setmhz {freq_mhz:g}")
            return "ok"

    replay.transmit(FakeRadio(), cfg, sub, plan=plan)
    playraw_cmds = [c for c in sent if c.startswith("playraw")]
    check("transmit sends integer playraw argument",
          playraw_cmds == ["playraw 49"], playraw_cmds)

    raised = False
    try:
        replay.transmit(FakeRadio(fail_playraw=True), cfg, sub, plan=plan)
    except RuntimeError as exc:
        raised = "playraw" in str(exc).lower()
    check("transmit raises RuntimeError when firmware rejects playraw", raised)


def test_liveread():
    print("liveread:")
    # 1) StreamFrameExtractor: split across odd nibbles, banners, and silence gap.
    ex = liveread.StreamFrameExtractor(min_gap_samples=64, min_runs=10)
    frames = []
    frames += ex.feed(b"rxraw 50\r\nCC1101 initialized.\r\n")
    check("extractor ignores banner/echo lines", frames == [], frames)

    # 8 repeats of FF00 (= 16 runs of 8 samples), split across odd-length chunks,
    # followed by 10 zero bytes (= 80 LOW samples >= min_gap_samples=64).
    payload = ("FF00" * 8) + ("00" * 10) + "\r\n"
    frames += ex.feed(payload[:7].encode("ascii"))
    frames += ex.feed(payload[7:21].encode("ascii"))
    frames += ex.feed(payload[21:].encode("ascii"))
    check("extractor emits frame once silence gap crosses threshold",
          len(frames) == 1 and len(frames[0]) == 15, frames)

    tr, hi, tot = ex.pop_activity()
    check("extractor tracks activity stats", tr > 0 and hi > 0 and tot > 0, (tr, hi, tot))

    # 2) Short noise blip (< min_runs) is dropped.
    ex2 = liveread.StreamFrameExtractor(min_gap_samples=32, min_runs=10)
    blip = ex2.feed(b"FF0000000000\r\n")
    check("extractor drops short noise blip", blip == [], blip)

    # 3) ActivityWaterfall scoring, top-to-bottom scrolling, and clear.
    wf = liveread.ActivityWaterfall(width=16, rows=4)
    idle_lvl = wf.push(0, 0, 1000)
    sig_lvl = wf.push(80, 500, 1000)
    check("waterfall scores active signal higher than idle",
          idle_lvl == 0 and sig_lvl >= 6, (idle_lvl, sig_lvl))
    rows_after = wf.render_waterfall()
    check("waterfall puts newest signal at top row and scrolls idle down",
          len(rows_after) == 4 and "█" in rows_after[0] and "·" in rows_after[1],
          rows_after[:2])
    wf.clear()
    check("waterfall clear resets rows",
          all(r.strip() == "" for r in wf.render_waterfall()))

    # 3b) Atomic key byte decoder: arrows never leak 'A'/'B' as normal keys.
    check("decode_key_bytes decodes CSI & SS3 arrows and Enter",
          liveread._decode_key_bytes(b"\x1b[A\x1b[B\x1bOA\x1bOB\x1b[C\r") == [
              "UP", "DOWN", "UP", "DOWN", "ENTER"
          ])

    # 4) DecodeWorker decodes in background + save_live_frame writes .sub + .meta.
    done_ev = liveread.threading.Event()

    def mock_decode(_path):
        return [katcli.Decode("MockLive", "raw", 433920000, "sn=1234")], None

    worker = liveread.DecodeWorker(
        "kat", kat_available=True, decode_fn=mock_decode,
        on_update=lambda _f: done_ev.set(),
    )
    lf = liveread.LiveFrame(
        seq=1, timestamp="12:00:00", freq_mhz=433.92, preset="OOK270",
        step_us=50, overhead_us=8.27, runs=[(True, 8), (False, 8)] * 6,
        duration_ms=5.6,
    )
    worker.start()
    try:
        worker.submit(lf)
        done_ev.wait(timeout=2.0)
    finally:
        worker.stop()
    check("decode worker populates decodes",
          lf.status == "decoded" and len(lf.decodes) == 1 and lf.decodes[0].protocol == "MockLive",
          (lf.status, lf.decodes))

    with tempfile.TemporaryDirectory() as d:
        saved = liveread.save_live_frame(lf, Path(d))
        meta = saved.with_name(saved.name + ".meta")
        check("save_live_frame writes .sub and .meta",
              saved.exists() and meta.exists() and "MockLive" in saved.name, saved.name)

    # 5) prepare_emit_next_tx: success + error propagation without touching radio.
    cfg_live = config.Config(preset="OOK270", rxraw_step_us=50, overhead_us=8.27)

    def mock_emit_ok(src, out):
        Path(out).write_text(Path(src).read_text(encoding="utf-8"), encoding="utf-8")
        return True, "ok"

    out_text, txp, err = liveread.prepare_emit_next_tx(lf, cfg_live, "kat", emit_fn=mock_emit_ok)
    check("prepare_emit_next_tx builds TxPlan on success",
          err is None and out_text is not None and txp is not None and txp.firmware_step_us == 50.0,
          (err, txp))

    out_text2, txp2, err2 = liveread.prepare_emit_next_tx(
        lf, cfg_live, "kat", emit_fn=lambda _s, _o: (False, "cannot resend: no encoder")
    )
    check("prepare_emit_next_tx returns error when emulation unsupported",
          out_text2 is None and txp2 is None and "cannot resend" in (err2 or ""), err2)

    rep_text, rep_plan, rep_err = liveread.prepare_replay_tx(lf, cfg_live)
    check("prepare_replay_tx builds fallback TxPlan",
          rep_err is None and rep_text is not None and rep_plan is not None
          and rep_plan.firmware_step_us == 50.0,
          (rep_err, rep_plan))

    # 6) replay.transmit(fast=True, skip_configure=True) skips setmodulation/setrxbw.
    fast_cmds = []

    class FastRadio:
        def cmd(self, command, **_kw):
            fast_cmds.append(command)
            return "ok"

        def set_frequency(self, freq_mhz, **_kw):
            fast_cmds.append(f"setmhz {freq_mhz:g}")
            return "ok"

    replay.transmit(FastRadio(), cfg_live, out_text, plan=txp, fast=True, skip_configure=True)
    check("fast skip_configure transmit skips setmodulation",
          not any(c.startswith("setmodulation") for c in fast_cmds)
          and any(c.startswith("playraw 50") for c in fast_cmds),
          fast_cmds)

    # 7) FSK Soft Squelch: rejects continuous FM thermal hiss, cleanly slices out
    #    a structured FSK burst embedded in hiss without needing a LOW silence gap.
    fsk_ex = liveread.StreamFrameExtractor(min_gap_samples=900, min_runs=10, fsk_squelch=True)
    hiss = ("AA55" * 120).encode("ascii")  # 1-sample toggles (avg_run = 1.0)
    fsk_burst = ("FF00" * 20).encode("ascii")  # 8-sample structured runs
    check("fsk squelch stays closed on continuous FM hiss",
          fsk_ex.feed(hiss + b"\r\n") == [])
    fsk_frames = fsk_ex.feed(hiss + fsk_burst + hiss + hiss + b"\r\n")
    check("fsk squelch extracts embedded FSK burst and trims trailing hiss",
          len(fsk_frames) == 1 and 20 <= len(fsk_frames[0]) <= 80,
          (len(fsk_frames), len(fsk_frames[0]) if fsk_frames else 0))

    # 8) FSK-mode waterfall scores FM hiss (avg_run ~2.0) as idle (0) and real FSK high.
    check("fsk waterfall scores FM hiss as idle and FSK signal high",
          liveread.ActivityWaterfall.score(500, 500, 1000, fsk_mode=True) == 0
          and liveread.ActivityWaterfall.score(150, 500, 1000, fsk_mode=True) >= 6)

    # 9) Adjustable FSK squelch threshold: stricter threshold rejects moderate runs,
    #    and 0.0 disables FSK squelch (falling back to normal silence-gap mode).
    mid_burst = ("F0F0" * 20).encode("ascii")  # 4-sample runs (avg_run = 4.0)
    fsk_strict = liveread.StreamFrameExtractor(
        min_gap_samples=900, min_runs=10, fsk_squelch=True, fsk_squelch_open=5.0,
    )
    check("stricter fsk_squelch_open=5.0 rejects 4-sample burst",
          fsk_strict.feed(hiss + mid_burst + hiss + b"\r\n") == [])
    fsk_strict.fsk_squelch_open = 3.0
    check("lowering fsk_squelch_open live to 3.0 accepts 4-sample burst",
          len(fsk_strict.feed(hiss + mid_burst + hiss + hiss + b"\r\n")) == 1)
    fsk_off = liveread.StreamFrameExtractor(
        min_gap_samples=64, min_runs=10, fsk_squelch=True, fsk_squelch_open=0.0,
    )
    check("fsk_squelch_open=0.0 disables FSK squelch and uses gap mode",
          len(fsk_off.feed(("FF00" * 8 + "00" * 10 + "\r\n").encode("ascii"))) == 1)
    check("fsk waterfall respects custom fsk_floor",
          liveread.ActivityWaterfall.score(250, 500, 1000, fsk_mode=True, fsk_floor=4.5) == 0
          and liveread.ActivityWaterfall.score(250, 500, 1000, fsk_mode=True, fsk_floor=2.2) > 0)

    # 10) Dynamic max capture window (1..5 s, default 2 s) scales with effective step.
    s1 = liveread._max_samples_for_window(1, 50, 8.27)
    s2 = liveread._max_samples_for_window(2, 50, 8.27)
    s5 = liveread._max_samples_for_window(5, 50, 8.27)
    check("max_samples_for_window scales 1s/2s/5s and clamps out-of-range",
          16000 <= s1 <= 18000 and 33000 <= s2 <= 36000 and 84000 <= s5 <= 87000
          and liveread._max_samples_for_window(0, 50, 8.27) == s1
          and liveread._max_samples_for_window(9, 50, 8.27) == s5,
          (s1, s2, s5))

    # 11) Persisted squelch_by_mod and window_s_by_mod round-trip through config.save/load.
    with tempfile.TemporaryDirectory() as d:
        cp = Path(d) / "catsub.json"
        c_out = config.Config()
        c_out.set_squelch(2.6, "OOK650")
        c_out.set_squelch(3.8, "FM476")
        c_out.set_window_s(4, "OOK650")
        c_out.set_window_s(1, "FM476")
        config.save(c_out, cp)
        c_in = config.load(cp)
        check("squelch_by_mod and window_s_by_mod round-trip via JSON",
              c_in.squelch_for("OOK270") == 2.6
              and c_in.squelch_for("FM238") == 3.8
              and c_in.window_s_for("OOK270") == 4
              and c_in.window_s_for("FM238") == 1,
              (c_in.squelch_by_mod, c_in.window_s_by_mod))


def test_inspector():
    print("inspector:")
    mock_db = [
        {
            "name": "Princeton", "make": "Generic", "category": "Gate",
            "coding": "Pwm", "rf": "AM", "te_short": 400, "te_long": 1200,
            "bits": 24, "frequencies": [433920000], "presets": ["AM650"],
        },
        {
            "name": "Kia V0", "make": "Kia/Hyundai", "category": "Vehicle",
            "coding": "Pwm", "rf": "Both", "te_short": 250, "te_long": 500,
            "bits": 61, "frequencies": [315000000, 433920000], "presets": ["FM476", "AM650"],
        },
        {
            "name": "MockManchFM", "make": "Test", "category": "Vehicle",
            "coding": "Manchester", "rf": "FM", "te_short": 250, "te_long": 500,
            "bits": 40, "frequencies": [433920000], "presets": ["FM476"],
        },
    ]

    # 1) Princeton-like PWM 1:3 (400/1200 us, 24 bits, 3 repeats + 12.4 ms sync gap).
    pattern = "101011001110001010100110"
    one_frame = []
    for ch in pattern:
        if ch == "1":
            one_frame.extend([(True, 1200), (False, 400)])
        else:
            one_frame.extend([(True, 400), (False, 1200)])
    one_frame.extend([(True, 400), (False, 12400)])
    princeton_pulses = one_frame * 3

    rep = inspector.inspect_pulses(
        princeton_pulses,
        source_name="test_princeton.sub",
        freq_hz=433_920_000,
        preset_key="OOK650",
        step_us=58.0,
        db_entries=mock_db,
    )
    check("inspector estimates TE_short ~400 and TE_long ~1200",
          rep.te_short_us is not None and 370 <= rep.te_short_us <= 430
          and rep.te_long_us is not None and 1150 <= rep.te_long_us <= 1250,
          (rep.te_short_us, rep.te_long_us))
    check("inspector classifies PWM (1:3) and counts 3 repeats / 24 bits",
          rep.coding_guess == "PWM (1:3)" and rep.subframe_count == 3
          and rep.est_bits_per_frame == 24 and rep.bitstream_preview == pattern,
          (rep.coding_guess, rep.subframe_count, rep.est_bits_per_frame, rep.bitstream_preview))
    check("inspector ranks Princeton #1 from KAT DB",
          bool(rep.hints) and rep.hints[0].name == "Princeton" and rep.hints[0].score >= 85.0,
          rep.hints[:2])

    # 2) Manchester FM signal (~250/500 us with S+S and L+L transitions).
    manch_frame = (
        [(True, 250), (False, 250), (True, 500), (False, 500),
         (True, 250), (False, 500), (True, 500), (False, 250)] * 5
        + [(False, 6000)]
    )
    rep_m = inspector.inspect_pulses(
        manch_frame * 2,
        freq_hz=433_920_000,
        preset_key="FM476",
        step_us=55.0,
        db_entries=mock_db,
    )
    check("inspector classifies Manchester and ranks FM Manchester #1",
          rep_m.coding_guess == "Manchester"
          and bool(rep_m.hints) and rep_m.hints[0].name == "MockManchFM",
          (rep_m.coding_guess, rep_m.hints[:2]))

    # 3) +15% drifted TE still matches Princeton and emits TE drift note.
    drifted = [(lvl, int(round(d * 1.15))) for lvl, d in princeton_pulses]
    rep_d = inspector.inspect_pulses(
        drifted, freq_hz=433_920_000, preset_key="OOK650", step_us=58.0, db_entries=mock_db
    )
    check("inspector catches +15% drifted TE and reports drift note",
          bool(rep_d.hints) and rep_d.hints[0].name == "Princeton"
          and "+15%" in rep_d.hints[0].note,
          rep_d.hints[:1])

    # 4) inspect_sub_file + format_report round-trip.
    with tempfile.TemporaryDirectory() as d:
        sub_p = Path(d) / "princeton.sub"
        sub_p.write_text(
            parse.pulses_to_sub(princeton_pulses, 433_920_000, "FuriHalSubGhzPresetOok650Async"),
            encoding="utf-8",
        )
        rep_f = inspector.inspect_sub_file(sub_p, step_us=58.0, db_entries=mock_db)
        txt = inspector.format_report(rep_f)
        check("inspect_sub_file + format_report renders histogram and KAT hints",
              "Pulse histogram" in txt and "Princeton" in txt and "PWM (1:3)" in txt,
              txt[:200])

    # 5) try_autofix_decode recovers a +15% drifted signal via time-scale and verifies via KAT.
    def mock_kat_strict(sub_path: str):
        _, _, ps = parse.sub_to_pulses(Path(sub_path).read_text(encoding="utf-8"))
        shorts = [d for _, d in ps if 320 <= d <= 480]
        if len(shorts) >= 20:
            return [katcli.Decode("Princeton", "raw", 433920000, "key=A1B2C3")], None
        return [], None

    fix_ok = inspector.try_autofix_decode(
        drifted, 433_920_000, "FuriHalSubGhzPresetOok650Async", rep_d, "kat",
        step_us=58.0, decode_fn=mock_kat_strict,
    )
    fix_msg = inspector.format_autofix(fix_ok, current_eff_step_us=58.0)
    check("try_autofix_decode scales +15% drifted signal and decodes with KAT",
          fix_ok.ok and fix_ok.decodes[0].protocol == "Princeton"
          and "scale" in fix_ok.method and "Calibration hint" in fix_msg,
          (fix_ok.ok, fix_ok.method, fix_msg))
    check("suggested_overhead_us computes exact updated overhead",
          inspector.suggested_overhead_us(50, 8.0, 1.1) == 13.8,
          inspector.suggested_overhead_us(50, 8.0, 1.1))


def main():
    test_parse()
    test_presets()
    test_config()
    test_save_flow()
    test_autocal()
    test_replay()
    test_liveread()
    test_inspector()
    print()
    if FAILS:
        print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
        return 1
    print("all offline tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
