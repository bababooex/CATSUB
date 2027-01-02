"""Experimental Live Read mode for CATSUB.

Streams `rxraw` continuously from the CC1101 + Arduino, extracts frames
incrementally as soon as a silence gap (`min_gap_samples`) arrives, decodes
them in a background worker thread with KAT, and renders a lightweight
Termux-compatible terminal dashboard with a rolling signal-activity
sparkline / mini-waterfall and single-key hotkeys:

  [f] cycle frequency    [p] cycle preset (ASK/FSK)   [h] toggle freq hop
  [s] save last frame    [d] toggle denoise           [w] toggle waterfall
  [q] quit to menu
"""

from __future__ import annotations

import json
import os
import queue
import select
import shutil
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Deque, List, Optional, Sequence, Tuple

try:  # package import (python -m catsub.cli)
    from . import capture, config, inspector, katcli, parse, presets, replay
    from .serialio import RadioError
except ImportError:  # flat import (python cli.py)
    import capture  # type: ignore
    import config  # type: ignore
    import inspector  # type: ignore
    import katcli  # type: ignore
    import parse  # type: ignore
    import presets  # type: ignore
    import replay  # type: ignore
    from serialio import RadioError  # type: ignore

try:
    import termios
    import tty
    _HAS_TERMIOS = True
except ImportError:  # Windows fallback
    termios = None
    tty = None
    _HAS_TERMIOS = False

"""constants, play with them as you like"""
_SPARK_CHARS = " ▁▂▃▄▅▆▇█"
_WF_CHARS = " ·░▒▓█"
_HOP_FREQS_MHZ = (433.92, 868.35)
_HOP_INTERVAL_S = 1.5
_MOD_HOP_INTERVAL_S = 2.0
_HOP_HOLD_ON_SIGNAL_S = 4.0


@dataclass
class LiveFrame:
    """One frame extracted from the live `rxraw` stream."""
    seq: int
    timestamp: str
    freq_mhz: float
    preset: str
    step_us: int
    overhead_us: float
    runs: List[parse.Run]
    duration_ms: float
    status: str = "decoding..."
    decodes: List[katcli.Decode] = field(default_factory=list)

    @property
    def effective_step_us(self) -> float:
        return float(self.step_us) + float(self.overhead_us)

    def format_line(self) -> str:
        base = (
            f"[{self.timestamp}] #{self.seq:<3d} "
            f"{self.freq_mhz:6.2f} {self.preset:<6s} | "
            f"{len(self.runs):3d} runs, {self.duration_ms:5.1f} ms"
        )
        if self.decodes:
            first = self.decodes[0]
            extra = f" (+{len(self.decodes) - 1})" if len(self.decodes) > 1 else ""
            return f"{base} -> {first}{extra}"
        return f"{base} | {self.status}"


class StreamFrameExtractor:
    """Incremental hex -> runs -> frame extractor for a live `rxraw` stream.

    Handles arbitrary serial chunk boundaries (including hex pairs or lines
    split across two reads), drops firmware echo/banner lines using the same
    strict rules as `capture.hex_payload()`, and tracks per-interval edge
    activity for the live sparkline/waterfall.

    On FSK presets (`fsk_squelch=True`), the CC1101 FM discriminator outputs
    continuous thermal noise (~2.0 samples/run) with no quiet LOW idle state,
    so a plain LOW-gap splitter would accumulate 10+ seconds of noise. The
    soft FM squelch monitors a sliding window of run lengths: it stays closed
    during random 1-2 sample noise, opens (with a small pre-roll buffer to
    preserve preambles) when FM capture produces structured runs (avg >= 3.0),
    and closes + trims trailing noise once the window drops back into hiss.
    """

    def __init__(
        self,
        min_gap_samples: int = 900,
        min_runs: int = 10,
        denoise_enabled: bool = False,
        denoise_min_samples: int = 2,
        fsk_squelch: bool = False,
        fsk_squelch_open: float = 3.0,
        max_frame_samples: int = 35000,
    ) -> None:
        self.min_gap_samples = max(10, int(min_gap_samples))
        self.min_runs = max(2, int(min_runs))
        self.denoise_enabled = bool(denoise_enabled)
        self.denoise_min_samples = max(2, int(denoise_min_samples))
        self.fsk_squelch = bool(fsk_squelch)
        self.fsk_squelch_open = float(fsk_squelch_open)
        self.max_frame_samples = max(1000, int(max_frame_samples))

        self._line_buf: str = ""
        self._odd_nibble: str = ""
        self._last_bit: int = -1
        self._last_count: int = 0
        self._current: List[parse.Run] = []
        self._cur_samples: int = 0

        # FSK soft-squelch state (sliding window of 20 runs + 24-run pre-buffer).
        self._sq_win: Deque[int] = deque(maxlen=20)
        self._sq_sum: int = 0
        self._sq_pre: Deque[parse.Run] = deque(maxlen=24)
        self._sq_open: bool = False
        self._sq_noise_samples: int = 0
        self._sq_noise_runs: int = 0

        # Activity counters since last pop_activity() call.
        self._act_transitions: int = 0
        self._act_high: int = 0
        self._act_total: int = 0

    def reset(self) -> None:
        """Clear partial parser state (call after retuning/restarting rxraw)."""
        self._line_buf = ""
        self._odd_nibble = ""
        self._last_bit = -1
        self._last_count = 0
        self._current = []
        self._cur_samples = 0
        self._sq_win.clear()
        self._sq_sum = 0
        self._sq_pre.clear()
        self._sq_open = False
        self._sq_noise_samples = 0
        self._sq_noise_runs = 0
        self._act_transitions = 0
        self._act_high = 0
        self._act_total = 0

    def pop_activity(self) -> Tuple[int, int, int]:
        """Return and reset `(transitions, high_samples, total_samples)`."""
        out = (self._act_transitions, self._act_high, self._act_total)
        self._act_transitions = 0
        self._act_high = 0
        self._act_total = 0
        return out

    def _emit_if_valid(self, out_frames: List[List[parse.Run]]) -> None:
        if not self._current:
            self._cur_samples = 0
            return
        frame = self._current
        self._current = []
        self._cur_samples = 0
        if self.denoise_enabled:
            frame = parse.denoise_runs(frame, self.denoise_min_samples)
        if len(frame) >= self.min_runs and any(lvl for lvl, _ in frame):
            out_frames.append(frame)

    def _push_run_fsk(self, level: bool, count: int, out_frames: List[List[parse.Run]]) -> None:
        # Hard LOW gap still splits immediately if one occurs.
        if not level and count >= self.min_gap_samples:
            if self._sq_open:
                self._sq_open = False
                self._sq_noise_samples = 0
                self._sq_noise_runs = 0
                self._emit_if_valid(out_frames)
            self._sq_pre.clear()
            return

        open_th = self.fsk_squelch_open
        close_th = max(1.6, open_th - 0.4)
        hold_th = max(1.8, open_th - 0.2)

        # Update O(1) sliding window of recent run lengths (cap single run at 40
        # so one giant spike doesn't falsely keep squelch open for 20 runs).
        capped = min(count, 40)
        if len(self._sq_win) == self._sq_win.maxlen:
            self._sq_sum -= self._sq_win[0]
        self._sq_win.append(capped)
        self._sq_sum += capped
        avg_run = (self._sq_sum / float(len(self._sq_win))) if self._sq_win else 0.0

        if not self._sq_open:
            self._sq_pre.append((level, count))
            if len(self._sq_win) >= 16 and avg_run >= open_th:
                # Carrier detected: open squelch and prepend pre-roll buffer so
                # the leading preamble pulses are not lost.
                self._sq_open = True
                self._sq_noise_samples = 0
                self._sq_noise_runs = 0
                self._current = list(self._sq_pre)
                self._cur_samples = sum(c for _, c in self._current)
                self._sq_pre.clear()
            return

        # Squelch is open: accumulate run and watch for return to FM thermal noise.
        self._current.append((level, count))
        self._cur_samples += count

        if avg_run < close_th:
            self._sq_noise_samples += count
            self._sq_noise_runs += 1
        elif avg_run >= hold_th:
            self._sq_noise_samples = 0
            self._sq_noise_runs = 0

        hangover = min(self.min_gap_samples, 700)
        if self._sq_noise_samples >= hangover:
            # Trim trailing FM hiss runs that triggered the close.
            if 0 < self._sq_noise_runs < len(self._current):
                del self._current[-self._sq_noise_runs:]
            self._sq_open = False
            self._sq_noise_samples = 0
            self._sq_noise_runs = 0
            self._emit_if_valid(out_frames)
            return

        if self._cur_samples >= self.max_frame_samples:
            self._sq_open = False
            self._sq_noise_samples = 0
            self._sq_noise_runs = 0
            self._emit_if_valid(out_frames)

    def _push_run(self, level: bool, count: int, out_frames: List[List[parse.Run]]) -> None:
        if self.fsk_squelch and self.fsk_squelch_open > 0.0:
            self._push_run_fsk(level, count, out_frames)
            return
        if not level and count >= self.min_gap_samples:
            self._emit_if_valid(out_frames)
        else:
            self._current.append((level, count))
            self._cur_samples += count
            if self._cur_samples >= self.max_frame_samples:
                self._emit_if_valid(out_frames)

    def _consume_bytes(self, data: bytes, out_frames: List[List[parse.Run]]) -> None:
        segments = parse._BYTE_SEGMENTS
        for byte in data:
            for bit, count in segments[byte]:
                self._act_total += count
                if bit:
                    self._act_high += count
                if bit == self._last_bit:
                    self._last_count += count
                    # Flush an active frame as soon as a long LOW gap crosses the
                    # threshold, without waiting for the next HIGH edge to arrive.
                    if bit == 0 and self._current and self._last_count >= self.min_gap_samples:
                        self._sq_open = False
                        self._sq_noise_samples = 0
                        self._sq_noise_runs = 0
                        self._emit_if_valid(out_frames)
                else:
                    if self._last_count:
                        self._act_transitions += 1
                        self._push_run(self._last_bit == 1, self._last_count, out_frames)
                    self._last_bit = bit
                    self._last_count = count

    def _process_hex_line(self, raw_line: str, out_frames: List[List[parse.Run]]) -> None:
        line = raw_line.strip().strip(">").strip()
        if not line:
            return
        if not capture._HEX_LINE_RE.match(line):
            return
        if any(map(line.lower().__contains__, capture._ECHO_HINTS)):
            return
        hex_only = "".join(ch for ch in line if ch in "0123456789abcdefABCDEF")
        if not hex_only:
            return
        if self._odd_nibble:
            hex_only = self._odd_nibble + hex_only
            self._odd_nibble = ""
        if len(hex_only) & 1:
            self._odd_nibble = hex_only[-1]
            hex_only = hex_only[:-1]
        if hex_only:
            self._consume_bytes(bytes.fromhex(hex_only), out_frames)

    def feed(self, chunk: bytes) -> List[List[parse.Run]]:
        """Feed raw bytes from `read_rxraw_chunk()`; returns any completed frames."""
        if not chunk:
            return []
        out_frames: List[List[parse.Run]] = []
        self._line_buf += chunk.decode("utf-8", "replace")

        while "\n" in self._line_buf:
            line, self._line_buf = self._line_buf.split("\n", 1)
            self._process_hex_line(line, out_frames)

        # Support firmwares that stream long hex lines without frequent newlines.
        if len(self._line_buf) >= 128 and capture._HEX_LINE_RE.match(self._line_buf):
            self._process_hex_line(self._line_buf, out_frames)
            self._line_buf = ""

        return out_frames

    def flush(self) -> List[List[parse.Run]]:
        """Flush any buffered hex line and in-progress frame (e.g. on retune/stop)."""
        out_frames: List[List[parse.Run]] = []
        if self._line_buf:
            self._process_hex_line(self._line_buf, out_frames)
            self._line_buf = ""
        if self._last_count:
            self._push_run(self._last_bit == 1, self._last_count, out_frames)
            self._last_bit = -1
            self._last_count = 0
        self._emit_if_valid(out_frames)
        return out_frames


class ActivityWaterfall:
    """Lightweight top-to-bottom SDR-style signal waterfall + rolling sparkline."""

    def __init__(self, width: int = 44, rows: int = 6) -> None:
        self.width = max(16, int(width))
        self.rows = max(1, int(rows))
        self._history: Deque[int] = deque([0] * self.width, maxlen=self.width)
        self._wf_rows: Deque[str] = deque([" " * self.width] * self.rows, maxlen=self.rows)

    def clear(self) -> None:
        self._history = deque([0] * self.width, maxlen=self.width)
        self._wf_rows = deque([" " * self.width] * self.rows, maxlen=self.rows)

    def resize(self, width: int, rows: int) -> None:
        new_w = max(16, int(width))
        new_r = max(1, int(rows))
        if new_w == self.width and new_r == self.rows:
            return
        self.width = new_w
        self.rows = new_r
        old_hist = list(self._history)
        pad = [0] * max(0, new_w - len(old_hist))
        self._history = deque((pad + old_hist)[-new_w:], maxlen=new_w)
        # Re-center/crop existing waterfall rows to the new width & row count.
        resized_rows = []
        for row in list(self._wf_rows)[:new_r]:
            if len(row) > new_w:
                trim = (len(row) - new_w) // 2
                resized_rows.append(row[trim:trim + new_w])
            elif len(row) < new_w:
                left = (new_w - len(row)) // 2
                right = new_w - len(row) - left
                resized_rows.append((" " * left) + row + (" " * right))
            else:
                resized_rows.append(row)
        while len(resized_rows) < new_r:
            resized_rows.append(" " * new_w)
        self._wf_rows = deque(resized_rows, maxlen=new_r)

    @staticmethod
    def score(
        transitions: int,
        high_samples: int,
        total_samples: int,
        fsk_mode: bool = False,
        fsk_floor: float = 2.6,
    ) -> int:
        """Map sample activity into 0..8 for sparkline/waterfall rendering.

        On FSK, thermal noise produces ~2.0 samples/run constantly, so score
        structured signal coherence (avg_run > fsk_floor) rather than raw edges.
        """
        if total_samples <= 0:
            return 0
        if fsk_mode:
            if transitions <= 0:
                return 0
            avg_run = float(total_samples) / float(transitions)
            if avg_run <= fsk_floor:
                return 0
            raw = min(1.0, (avg_run - fsk_floor) / 5.0)
            return max(1, min(8, int(round(raw * 8.0))))
        edge_rate = transitions / float(total_samples)
        duty = high_samples / float(total_samples)
        # Edge density is the primary cue (real OOK frames have many edges);
        # carrier duty adds a small floor for steady carrier bursts.
        raw = min(1.0, edge_rate * 12.0 + duty * 0.25)
        level = int(round(raw * 8.0))
        if transitions > 0 and level == 0:
            level = 1
        return max(0, min(8, level))

    def _build_wf_row(self, level: int, lane: Optional[int] = None) -> str:
        """Render one horizontal waterfall slice (top = newest, scrolls down).

        In single-frequency mode (`lane is None`), renders a centered RF plume
        whose width and intensity track signal activity. In hopping mode
        (`lane=0` left / `lane=1` right), draws the plume in that frequency's lane.
        """
        w = self.width
        chars = [" "] * w
        if lane == 0:
            center = w // 4
            max_half = max(3, w // 4 - 1)
        elif lane == 1:
            center = (3 * w) // 4
            max_half = max(3, w // 4 - 1)
        else:
            center = w // 2
            max_half = max(4, w // 2 - 2)

        if level <= 0:
            chars[center] = "·"
            return "".join(chars)

        # Plume half-width scales with activity level (1..8).
        half = max(1, int(round((level / 8.0) * max_half)))
        max_idx = len(_WF_CHARS) - 1
        for offset in range(-half, half + 1):
            pos = center + offset
            if 0 <= pos < w:
                # Brightest at the carrier center, tapering smoothly to edges.
                falloff = 1.0 - (abs(offset) / float(half + 1))
                intensity = (level / 8.0) * (0.4 + 0.6 * falloff)
                idx = max(1, min(max_idx, int(round(intensity * max_idx))))
                chars[pos] = _WF_CHARS[idx]
        return "".join(chars)

    def push(
        self,
        transitions: int,
        high_samples: int,
        total_samples: int,
        lane: Optional[int] = None,
        fsk_mode: bool = False,
        fsk_floor: float = 2.6,
    ) -> int:
        level = self.score(
            transitions, high_samples, total_samples,
            fsk_mode=fsk_mode, fsk_floor=fsk_floor,
        )
        self._history.append(level)
        # Push newest time slice at the TOP so older slices scroll DOWN like an SDR waterfall.
        self._wf_rows.appendleft(self._build_wf_row(level, lane=lane))
        return level

    def render_sparkline(self) -> str:
        return "".join(_SPARK_CHARS[v] for v in self._history)

    def render_waterfall(self) -> List[str]:
        return list(self._wf_rows)


class DecodeWorker:
    """Background worker that decodes LiveFrames with KAT without blocking RX."""

    def __init__(
        self,
        kat_path: str,
        kat_available: bool = True,
        decode_fn: Optional[Callable[[str], Tuple[List[katcli.Decode], Optional[str]]]] = None,
        on_update: Optional[Callable[[LiveFrame], None]] = None,
    ) -> None:
        self.kat_path = kat_path
        self.kat_available = kat_available
        self._decode_fn = decode_fn if decode_fn is not None else (
            lambda p: katcli.decode(kat_path, p)
        )
        self._on_update = on_update
        self._q: "queue.Queue[Optional[LiveFrame]]" = queue.Queue(maxsize=16)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def submit(self, frame: LiveFrame) -> None:
        if not self.kat_available:
            frame.status = "captured (KAT not configured)"
            return
        try:
            self._q.put_nowait(frame)
        except queue.Full:
            frame.status = "decode queue full"

    def stop(self) -> None:
        self._stop.set()
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def _run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="catsub_live_") as tmpdir:
            sub_path = os.path.join(tmpdir, "live.sub")
            while not self._stop.is_set():
                try:
                    frame = self._q.get(timeout=0.2)
                except queue.Empty:
                    continue
                if frame is None:
                    break
                try:
                    pulses = parse.runs_to_pulses(frame.runs, frame.effective_step_us)
                    # Ensure a trailing LOW gap so KAT decoders can close the
                    # final bit/frame on a single press without needing a second burst.
                    if pulses and pulses[-1][0]:
                        pulses.append((False, 10000))
                    freq_hz = int(round(frame.freq_mhz * 1e6))
                    sub_text = parse.pulses_to_sub(
                        pulses, freq_hz, presets.sub_name(frame.preset)
                    )
                    with open(sub_path, "w", encoding="utf-8") as fh:
                        fh.write(sub_text)
                    decodes, err = self._decode_fn(sub_path)
                    if err:
                        frame.status = f"KAT error: {err}"
                    elif decodes:
                        frame.decodes = decodes
                        frame.status = "decoded"
                    else:
                        frame.status = "no KAT match"
                except Exception as exc:
                    frame.status = f"decode error: {exc}"
                if self._on_update is not None:
                    try:
                        self._on_update(frame)
                    except Exception:
                        pass


def _frame_to_sub(frame: LiveFrame) -> str:
    """Convert a LiveFrame to Flipper .sub text with a trailing LOW gap."""
    pulses = parse.runs_to_pulses(frame.runs, frame.effective_step_us)
    if pulses and pulses[-1][0]:
        pulses.append((False, 10000))
    freq_hz = int(round(frame.freq_mhz * 1e6))
    return parse.pulses_to_sub(pulses, freq_hz, presets.sub_name(frame.preset))


def save_live_frame(frame: LiveFrame, work_dir: Path) -> Path:
    """Save a LiveFrame as a Flipper .sub + sidecar .meta in `work_dir`."""
    work_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    sub_text = _frame_to_sub(frame)

    proto_tag = ""
    if frame.decodes:
        safe = "".join(
            ch if ch.isalnum() else "_" for ch in frame.decodes[0].protocol
        ).strip("_")
        if safe:
            proto_tag = f"_{safe}"
    name = f"live_{stamp}_{frame.freq_mhz:g}MHz_{frame.preset}{proto_tag}.sub"
    sub_path = work_dir / name
    sub_path.write_text(sub_text, encoding="utf-8")

    meta_path = sub_path.with_name(sub_path.name + ".meta")
    meta = {
        "step_us": frame.effective_step_us,
        "overhead_us": frame.overhead_us,
    }
    try:
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
    except OSError:
        pass
    return sub_path


_TX_BUTTONS: Tuple[Optional[str], ...] = (None, "lock", "unlock", "trunk", "panic")


def prepare_emit_next_tx(
    frame: LiveFrame,
    cfg,
    kat_path: str,
    button: Optional[str] = None,
    emit_fn: Optional[Callable[[str, str], Tuple[bool, str]]] = None,
) -> Tuple[Optional[str], Optional[replay.TxPlan], Optional[str]]:
    """Build the next-code .sub via `kat --emit-next` and prepare a `TxPlan`.

    Runs purely on the host CPU (touches neither serial nor CC1101) so `rxraw`
    can keep running uninterrupted until the exact moment of TX. Returns
    `(sub_text, plan, None)` on success or `(None, None, error_message)` when
    KAT cannot emulate/encode this capture.
    """
    emitter = emit_fn if emit_fn is not None else (
        lambda src, out: katcli.emit_next(kat_path, src, out, button=button)
    )
    with tempfile.TemporaryDirectory(prefix="catsub_live_tx_") as tmpdir:
        src_path = Path(tmpdir) / "src.sub"
        out_path = Path(tmpdir) / "next.sub"
        src_path.write_text(_frame_to_sub(frame), encoding="utf-8")

        ok, msg = emitter(str(src_path), str(out_path))
        if not ok:
            return None, None, msg or "KAT --emit-next failed"
        if not out_path.exists():
            return None, None, "KAT did not produce an output .sub file"
        out_text = out_path.read_text(encoding="utf-8", errors="replace")

    try:
        plan = replay.tx_plan(
            out_text,
            cfg,
            step_us=frame.effective_step_us,
            step_source="tag",
            overhead_us=frame.overhead_us,
        )
    except Exception as exc:
        return None, None, f"Cannot build TX plan: {exc}"
    return out_text, plan, None


def prepare_replay_tx(
    frame: LiveFrame,
    cfg,
) -> Tuple[Optional[str], Optional[replay.TxPlan], Optional[str]]:
    """Build a direct replay `TxPlan` from a captured `LiveFrame` (fallback when
    KAT cannot decode or emulate the next code, e.g. static protocols)."""
    sub_text = _frame_to_sub(frame)
    try:
        plan = replay.tx_plan(
            sub_text,
            cfg,
            step_us=frame.effective_step_us,
            step_source="tag",
            overhead_us=frame.overhead_us,
        )
    except Exception as exc:
        return None, None, f"Cannot build replay TX plan: {exc}"
    return sub_text, plan, None


def _decode_key_bytes(data: bytes) -> List[str]:
    """Decode raw stdin bytes into key tokens (handles CSI/SS3 arrows atomically)."""
    keys: List[str] = []
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        if b in (13, 10):  # \r, \n
            keys.append("ENTER")
            i += 1
        elif b == 3:  # Ctrl-C
            keys.append("\x03")
            i += 1
        elif b == 27:  # ESC or ANSI escape sequence
            if i + 2 < n and data[i + 1] in (ord("["), ord("O")):
                code = data[i + 2]
                if code == ord("A"):
                    keys.append("UP")
                    i += 3
                    continue
                if code == ord("B"):
                    keys.append("DOWN")
                    i += 3
                    continue
                # Consume any other CSI sequence (e.g. Left/Right/PgUp/Home)
                # so its final letter never leaks into normal hotkeys like 'b'/'c'.
                j = i + 2
                while j < n and not (0x40 <= data[j] <= 0x7E):
                    j += 1
                i = min(n, j + 1)
                continue
            keys.append("ESC")
            i += 1
        else:
            try:
                keys.append(bytes([b]).decode("utf-8", "ignore"))
            except Exception:
                pass
            i += 1
    return keys


class _KeyReader:
    """Unbuffered non-blocking key reader using os.read() on stdin fd.

    Avoids Python's TextIOWrapper buffering bug where `sys.stdin.read(1)`
    consumes an entire 3-byte arrow sequence (`\\x1b[B`) into its internal
    buffer, causing `select()` on the OS fd to see nothing left and leaking
    the trailing `'B'` as a normal `'b'` keypress.
    """

    def __init__(self) -> None:
        self._buf: Deque[str] = deque()

    def clear(self) -> None:
        self._buf.clear()

    def poll(self) -> Optional[str]:
        if self._buf:
            return self._buf.popleft()
        if not sys.stdin.isatty():
            return None
        fd = sys.stdin.fileno()
        try:
            ready, _, _ = select.select([fd], [], [], 0.0)
        except (OSError, ValueError):
            return None
        if not ready:
            return None
        try:
            data = os.read(fd, 32)
        except OSError:
            return None
        if not data:
            return None
        for k in _decode_key_bytes(data):
            if k:
                self._buf.append(k)
        return self._buf.popleft() if self._buf else None


_DEFAULT_SQ_BY_MOD = {"ASK": 0.0, "FSK": 3.0}
_DEFAULT_WIN_S = 2
_WIN_MIN_S = 1
_WIN_MAX_S = 5


def _max_samples_for_window(win_s: int, step_us: int, overhead_us: float) -> int:
    """Convert a capture window in seconds (1..5) to sample count using effective step."""
    eff = max(10.0, float(step_us) + float(overhead_us))
    clamped = max(_WIN_MIN_S, min(_WIN_MAX_S, int(win_s)))
    return max(1000, int(round(clamped * 1_000_000.0 / eff)))


def run_live_read(
    session,
    on_actions: Optional[Callable[[object, Path], None]] = None,
) -> None:
    """Interactive terminal Live Read loop (Termux & PC compatible)."""
    cfg = session.cfg
    kat_ver = katcli.version(cfg.kat_path)
    kat_ok = bool(kat_ver)

    preset_list = list(presets.PRESETS.keys())
    freq_list = list(presets.COMMON_FREQS_MHZ)

    cur_freq = float(cfg.freq_mhz)
    cur_preset = cfg.preset if cfg.preset in presets.PRESETS else presets.DEFAULT_OOK_PRESET
    cur_denoise = bool(getattr(cfg, "denoise_enabled", False))
    # Per-modulation live soft-squelch (ASK default OFF, FSK default 3.0) and max window (1-5s, default 2s),
    # loaded from and persisted back to catsub.json.
    if hasattr(cfg, "squelch_for") and hasattr(cfg, "window_s_for"):
        sq_by_mod = {
            "ASK": cfg.squelch_for(presets.DEFAULT_OOK_PRESET),
            "FSK": cfg.squelch_for(presets.DEFAULT_FSK_PRESET),
        }
        win_by_mod = {
            "ASK": cfg.window_s_for(presets.DEFAULT_OOK_PRESET),
            "FSK": cfg.window_s_for(presets.DEFAULT_FSK_PRESET),
        }
    else:
        sq_by_mod = dict(_DEFAULT_SQ_BY_MOD)
        win_by_mod = {"ASK": _DEFAULT_WIN_S, "FSK": _DEFAULT_WIN_S}
    last_preset_by_mod = {
        "ASK": cur_preset if presets.mod_key(cur_preset) == "ASK" else presets.DEFAULT_OOK_PRESET,
        "FSK": cur_preset if presets.mod_key(cur_preset) == "FSK" else presets.DEFAULT_FSK_PRESET,
    }
    tx_btn_idx = 0  # index into _TX_BUTTONS (0 = keep captured button)
    hop_mode = "off"  # "off" | "freq" (433.92/868.35) | "mod" (ASK/FSK on current freq)
    hop_idx = 0
    hop_next_at = 0.0
    show_waterfall = True

    history: Deque[LiveFrame] = deque(maxlen=25)
    # None = auto-follow the latest frame; int = locked onto frame.seq.
    selected_seq: Optional[int] = None
    seq = 0
    decoded_count = 0
    status_note = f"KAT: {kat_ver}" if kat_ok else "KAT not found (capture-only mode)"
    dirty = threading.Event()
    dirty.set()

    def _selected_frame() -> Optional[LiveFrame]:
        if not history:
            return None
        if selected_seq is not None:
            for item in history:
                if item.seq == selected_seq:
                    return item
        # In auto-follow mode, prefer the newest decoded frame so a trailing
        # cut-off repeat or noise blip ("no KAT match") does not steal focus
        # from the valid decoded frame right above it.
        for item in reversed(history):
            if item.decodes:
                return item
        return history[-1]

    def _visible_frames(max_rows: int = 10) -> List[LiveFrame]:
        items = list(history)
        if len(items) <= max_rows:
            return items
        sel = _selected_frame()
        if sel is None:
            return items[-max_rows:]
        idx = next((i for i, f in enumerate(items) if f.seq == sel.seq), len(items) - 1)
        end = max(max_rows, idx + 1)
        start = max(0, end - max_rows)
        return items[start:end]

    def _move_selection(delta: int) -> None:
        nonlocal selected_seq
        items = list(history)
        if not items:
            return
        cur = _selected_frame()
        seqs = [f.seq for f in items]
        if cur is not None and cur.seq in seqs:
            idx = seqs.index(cur.seq)
        else:
            idx = len(seqs) - 1
        new_idx = max(0, min(len(seqs) - 1, idx + delta))
        selected_seq = None if new_idx == len(seqs) - 1 else seqs[new_idx]

    def _on_decode(frame: LiveFrame) -> None:
        nonlocal decoded_count
        if frame.decodes:
            decoded_count += 1
        dirty.set()

    worker = DecodeWorker(cfg.kat_path, kat_available=kat_ok, on_update=_on_decode)
    extractor = StreamFrameExtractor(
        min_gap_samples=int(getattr(cfg, "min_gap_samples", 900)),
        min_runs=10,
        denoise_enabled=cur_denoise,
        denoise_min_samples=int(getattr(cfg, "denoise_min_samples", 2)),
    )
    waterfall = ActivityWaterfall(width=44, rows=6)
    keys = _KeyReader()

    radio = session.radio()

    def _apply_mod_settings() -> None:
        mod = presets.mod_key(cur_preset)
        sq = sq_by_mod[mod]
        win_s = win_by_mod[mod]
        extractor.fsk_squelch = (sq > 0.0)
        extractor.fsk_squelch_open = sq
        extractor.max_frame_samples = _max_samples_for_window(
            win_s, cfg.step_for(cur_preset), cfg.overhead_for(cur_preset)
        )

    def _persist_live_tuning() -> None:
        if hasattr(cfg, "squelch_by_mod"):
            cfg.squelch_by_mod = dict(sq_by_mod)
        if hasattr(cfg, "window_s_by_mod"):
            cfg.window_s_by_mod = dict(win_by_mod)
        try:
            config.save(cfg)
        except OSError:
            pass

    _apply_mod_settings()

    def _tune_and_start(full_preset: bool = True) -> None:
        step = cfg.step_for(cur_preset)
        if full_preset:
            capture.configure_rx(radio, cur_freq, cur_preset, idle=0.08)
        else:
            radio.set_frequency(cur_freq, idle=0.08)
        radio.cmd("flush", idle=0.08)
        _apply_mod_settings()
        extractor.reset()
        radio.start_rxraw(step)

    def _clip(text: str, max_cols: int) -> str:
        if max_cols <= 1:
            return ""
        if len(text) <= max_cols:
            return text
        return text[:max_cols - 1] + "…"

    def _wrap_line(text: str, max_cols: int, cont_indent: str = "    ") -> List[str]:
        """Wrap `text` into physical lines <= `max_cols` so nothing is truncated."""
        if max_cols <= 4:
            return [text[:max_cols]]
        if len(text) <= max_cols:
            return [text]
        out: List[str] = []
        first = True
        rem = text
        while rem:
            limit = max_cols if first else max(4, max_cols - len(cont_indent))
            if len(rem) <= limit:
                out.append(rem if first else cont_indent + rem)
                break
            # Prefer breaking on a space when reasonable.
            cut = rem.rfind(" ", 1, limit + 1)
            if cut < limit // 2:
                cut = limit
            chunk = rem[:cut].rstrip()
            out.append(chunk if first else cont_indent + chunk)
            rem = rem[cut:].lstrip()
            first = False
        return out

    def _frame_lines(item: LiveFrame, marker: str, max_cols: int) -> List[str]:
        """Render one frame with full (untruncated, wrapped) KAT decode data."""
        head = (
            f"{marker}#{item.seq} {item.timestamp} "
            f"{item.freq_mhz:g} {item.preset} ({len(item.runs)}r/{item.duration_ms:.0f}ms)"
        )
        if item.decodes:
            first_dec = item.decodes[0]
            extra = f" (+{len(item.decodes) - 1})" if len(item.decodes) > 1 else ""
            out = _wrap_line(f"{head} -> {first_dec.protocol}{extra}", max_cols, "    ")
            if first_dec.detail:
                out.extend(_wrap_line("    " + first_dec.detail, max_cols, "    "))
            return out
        return _wrap_line(f"{head} | {item.status}", max_cols, "    ")

    def _render() -> None:
        term = shutil.get_terminal_size((80, 24))
        cols = max(30, term.columns)
        rows = max(12, term.lines)
        max_col = cols - 1

        # Adapt waterfall dimensions to the live terminal size (works when
        # opening/closing the Android keyboard in Termux).
        wf_width = max(16, min(44, max_col - 14))
        wf_rows = 3 if rows < 18 else (4 if rows < 24 else 5)
        waterfall.resize(wf_width, wf_rows)

        step = cfg.step_for(cur_preset)
        oh = cfg.overhead_for(cur_preset)
        mod = presets.mod_key(cur_preset)
        if hop_mode == "freq":
            hop_txt = f"FRQ ({'/'.join(f'{f:g}' for f in _HOP_FREQS_MHZ)})"
        elif hop_mode == "mod":
            hop_txt = f"MOD ({last_preset_by_mod['ASK']}/{last_preset_by_mod['FSK']})"
        else:
            hop_txt = "OFF"
        sel = _selected_frame()
        sel_txt = f"#{sel.seq}" if sel is not None else "-"
        btn_txt = _TX_BUTTONS[tx_btn_idx] or "same"
        cur_sq = sq_by_mod[mod]
        cur_win = win_by_mod[mod]
        sq_lbl = f"{cur_sq:.1f}" if cur_sq > 0.0 else "OFF"
        sep = "-" * min(68, max_col)

        header_lines: List[str] = [
            _clip("=== CATSUB Live Read ===", max_col),
            _clip(
                f"Freq: {cur_freq:g} MHz | Preset: {cur_preset} ({mod}) | "
                f"Step: {step}+{oh:g}={step + oh:g} us",
                max_col,
            ),
            _clip(
                f"Btn:{btn_txt} | Sq:{sq_lbl} | Win:{cur_win}s | Sel:{sel_txt} | "
                f"Fr:{seq}({decoded_count}) | Dn:{'ON' if cur_denoise else 'OFF'} | Hop:{hop_txt}",
                max_col,
            ),
        ]
        if show_waterfall:
            if hop_mode == "freq":
                half = wf_width // 2
                wf_hdr = (
                    f"Waterfall: |{_HOP_FREQS_MHZ[0]:^{half}g}"
                    f"{_HOP_FREQS_MHZ[1]:^{wf_width - half}g}|"
                )
            elif hop_mode == "mod":
                half = wf_width // 2
                wf_hdr = (
                    f"Waterfall: |{last_preset_by_mod['ASK']:^{half}}"
                    f"{last_preset_by_mod['FSK']:^{wf_width - half}}|"
                )
            else:
                wf_hdr = f"Waterfall: |{f'{cur_freq:g} MHz (newest at top)':^{wf_width}}|"
            header_lines.append(_clip(wf_hdr, max_col))
            for row in waterfall.render_waterfall():
                header_lines.append(_clip(f"           |{row}|", max_col))
        else:
            header_lines.append(_clip(f"Activity:  [{waterfall.render_sparkline()}]", max_col))
        header_lines.append(sep)

        footer_lines: List[str] = [
            sep,
            _clip(f"Status: {status_note}", max_col),
            _clip("[Up/Down/j/k] sel [Enter/t] TX [b] btn [i] insp [e] act [s] save", max_col),
            _clip("[f] frq [p] pre [+/-] sq [m] win [h] hop [c] clr [d] dn [w] wf [q] quit", max_col),
        ]

        max_frame_rows = max(2, rows - len(header_lines) - len(footer_lines))
        body_lines: List[str] = []
        if not history:
            body_lines.append(_clip("  Listening... press a fob button (keys below work live).", max_col))
        else:
            # Render all frames with full wrapped data; if they overflow the
            # available vertical space in live auto-follow mode, auto-clear
            # older frames so the display stays clean and data is never cut off.
            rendered = []
            for item in history:
                marker = "> " if (sel is not None and item.seq == sel.seq) else "  "
                rendered.append((item, _frame_lines(item, marker, max_col)))
            total_body = sum(len(fl) for _, fl in rendered)
            if total_body > max_frame_rows and selected_seq is None:
                # Auto-clear older frames from history so the newest frame(s) fit cleanly.
                kept_rev = []
                used = 0
                for item, fl in reversed(rendered):
                    if kept_rev and used + len(fl) > max_frame_rows:
                        break
                    kept_rev.append((item, fl))
                    used += len(fl)
                kept = list(reversed(kept_rev))
                history.clear()
                for item, _ in kept:
                    history.append(item)
                rendered = kept
            elif total_body > max_frame_rows and sel is not None:
                # User manually scrolled to an older frame: keep a window around it.
                sel_idx = next(
                    (i for i, (it, _) in enumerate(rendered) if it.seq == sel.seq),
                    len(rendered) - 1,
                )
                picked = [rendered[sel_idx]]
                used = len(rendered[sel_idx][1])
                lo, hi = sel_idx - 1, sel_idx + 1
                while lo >= 0 or hi < len(rendered):
                    added = False
                    if hi < len(rendered) and used + len(rendered[hi][1]) <= max_frame_rows:
                        picked.append(rendered[hi])
                        used += len(rendered[hi][1])
                        hi += 1
                        added = True
                    if lo >= 0 and used + len(rendered[lo][1]) <= max_frame_rows:
                        picked.insert(0, rendered[lo])
                        used += len(rendered[lo][1])
                        lo -= 1
                        added = True
                    if not added:
                        break
                rendered = picked

            for _, fl in rendered:
                body_lines.extend(fl)

        lines = header_lines + body_lines[:max_frame_rows] + footer_lines
        out = "\x1b[H" + "\n".join(line + "\x1b[K" for line in lines[:rows]) + "\x1b[J"
        sys.stdout.write(out)
        sys.stdout.flush()

    old_term = None
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    if _HAS_TERMIOS and sys.stdin.isatty():
        old_term = termios.tcgetattr(sys.stdin.fileno())

    worker.start()
    try:
        if old_term is not None:
            tty.setcbreak(sys.stdin.fileno())
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
        if is_tty:
            # Alternate screen buffer + hide cursor keeps the main scrollback clean
            # and prevents header/waterfall drift on narrow Termux viewports.
            sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J\x1b[H")
            sys.stdout.flush()

        status_note = "Tuning CC1101 & starting rxraw..."
        _render()
        _tune_and_start(full_preset=True)
        status_note = f"Listening... ({kat_ver})" if kat_ok else "Listening (no KAT)"
        _render()
        last_act_tick = time.monotonic()
        last_render = last_act_tick

        while True:
            now = time.monotonic()

            # 1) Read incoming rxraw bytes without blocking.
            chunk = radio.read_rxraw_chunk()
            if chunk:
                frames = extractor.feed(chunk)
                for fr in frames:
                    seq += 1
                    step = cfg.step_for(cur_preset)
                    oh = cfg.overhead_for(cur_preset)
                    eff = float(step) + float(oh)
                    dur_ms = sum(c for _, c in fr) * eff / 1000.0
                    lf = LiveFrame(
                        seq=seq,
                        timestamp=time.strftime("%H:%M:%S"),
                        freq_mhz=cur_freq,
                        preset=cur_preset,
                        step_us=step,
                        overhead_us=oh,
                        runs=fr,
                        duration_ms=dur_ms,
                    )
                    history.append(lf)
                    worker.submit(lf)
                    # Hold hopping briefly so repeats aren't cut off.
                    if hop_mode != "off":
                        hop_next_at = now + _HOP_HOLD_ON_SIGNAL_S
                    dirty.set()

            # 2) Update top-to-bottom waterfall every 150 ms.
            if now - last_act_tick >= 0.15:
                tr, hi, tot = extractor.pop_activity()
                lane = hop_idx if hop_mode != "off" else None
                cur_mod = presets.mod_key(cur_preset)
                cur_sq = sq_by_mod[cur_mod]
                sq_floor = max(1.6, cur_sq - 0.4) if cur_sq > 0.0 else 2.0
                waterfall.push(
                    tr, hi, tot, lane=lane,
                    fsk_mode=(cur_mod == "FSK"),
                    fsk_floor=sq_floor,
                )
                last_act_tick = now
                dirty.set()

            # 3) Frequency / modulation hopping tick.
            if hop_mode == "freq" and now >= hop_next_at:
                hop_idx = (hop_idx + 1) % len(_HOP_FREQS_MHZ)
                cur_freq = _HOP_FREQS_MHZ[hop_idx]
                radio.stop_rxraw()
                _tune_and_start(full_preset=False)
                hop_next_at = time.monotonic() + _HOP_INTERVAL_S
                status_note = f"Hopped to {cur_freq:g} MHz"
                dirty.set()
            elif hop_mode == "mod" and now >= hop_next_at:
                mod_pair = (last_preset_by_mod["ASK"], last_preset_by_mod["FSK"])
                hop_idx = (hop_idx + 1) % len(mod_pair)
                cur_preset = mod_pair[hop_idx]
                radio.stop_rxraw()
                _tune_and_start(full_preset=True)
                hop_next_at = time.monotonic() + _MOD_HOP_INTERVAL_S
                status_note = f"Mod hop -> {cur_preset} ({presets.mod_key(cur_preset)}) @ {cur_freq:g} MHz"
                dirty.set()

            # 4) Handle live hotkeys.
            key = keys.poll()
            if key is not None:
                k = key.lower() if len(key) == 1 else key
                if k == "q" or key == "\x03":  # q or Ctrl-C
                    break
                elif k in ("UP", "k"):
                    _move_selection(-1)
                    sel = _selected_frame()
                    if sel is not None:
                        status_note = f"Selected #{sel.seq} ({sel.freq_mhz:g} {sel.preset})"
                    dirty.set()
                elif k in ("DOWN", "j"):
                    _move_selection(+1)
                    sel = _selected_frame()
                    if sel is not None:
                        status_note = f"Selected #{sel.seq} ({sel.freq_mhz:g} {sel.preset})"
                    dirty.set()
                elif k == "c":
                    history.clear()
                    selected_seq = None
                    waterfall.clear()
                    sys.stdout.write("\x1b[2J\x1b[H")
                    sys.stdout.flush()
                    status_note = "Cleared history & waterfall"
                    dirty.set()
                elif k == "b":
                    tx_btn_idx = (tx_btn_idx + 1) % len(_TX_BUTTONS)
                    btn_label = _TX_BUTTONS[tx_btn_idx] or "same (captured)"
                    status_note = f"TX button set to: {btn_label}"
                    dirty.set()
                elif k in ("ENTER", "t"):
                    # Push-to-talk TX: try KAT --emit-next first while RX stays live;
                    # if KAT cannot handle/emulate the signal (static/unknown/no KAT),
                    # automatically fall back to direct TX replay and note it in Status.
                    target = _selected_frame()
                    if target is None:
                        status_note = "Nothing captured yet to transmit."
                    else:
                        chosen_btn = _TX_BUTTONS[tx_btn_idx]
                        btn_info = f" [{chosen_btn}]" if chosen_btn else ""
                        tx_mode = "next"
                        out_text: Optional[str] = None
                        plan: Optional[replay.TxPlan] = None
                        err: Optional[str] = None

                        if kat_ok:
                            status_note = f"TX #{target.seq}{btn_info}: trying KAT emit-next..."
                            _render()
                            out_text, plan, err = prepare_emit_next_tx(
                                target, cfg, cfg.kat_path, button=chosen_btn
                            )
                        if not kat_ok or err or plan is None or out_text is None:
                            tx_mode = "replay"
                            status_note = f"TX #{target.seq}: KAT fallback -> raw replay..."
                            _render()
                            out_text, plan, err = prepare_replay_tx(target, cfg)

                        if err or plan is None or out_text is None:
                            status_note = f"TX #{target.seq} err: {err}"
                        else:
                            t0 = time.monotonic()
                            radio.stop_rxraw()
                            try:
                                replay.transmit(
                                    radio, cfg, out_text, plan=plan,
                                    fast=True, skip_configure=False,
                                )
                                elapsed_ms = (time.monotonic() - t0) * 1000.0
                                proto = target.decodes[0].protocol if target.decodes else plan.preset_key
                                if tx_mode == "next":
                                    status_note = (
                                        f"TX next #{target.seq} ({proto}{btn_info}) "
                                        f"({plan.bytes_total} B) in {elapsed_ms:.0f} ms -> RX"
                                    )
                                else:
                                    reason = "KAT fallback" if kat_ok else "no KAT"
                                    status_note = (
                                        f"TX replay #{target.seq} ({reason}, {proto}) "
                                        f"({plan.bytes_total} B) in {elapsed_ms:.0f} ms -> RX"
                                    )
                            except Exception as exc:
                                status_note = f"TX failed: {exc}"
                            finally:
                                _tune_and_start(full_preset=True)
                    dirty.set()
                elif k == "i":
                    target = _selected_frame()
                    if target is None:
                        status_note = "Nothing captured yet to inspect."
                    else:
                        radio.stop_rxraw()
                        if is_tty:
                            sys.stdout.write("\x1b[?25h\x1b[?1049l")
                            sys.stdout.flush()
                        if old_term is not None:
                            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_term)
                        try:
                            pulses = parse.runs_to_pulses(target.runs, target.effective_step_us)
                            rep = inspector.inspect_pulses(
                                pulses,
                                source_name=f"#{target.seq} ({target.timestamp})",
                                freq_hz=int(round(target.freq_mhz * 1e6)),
                                preset_key=target.preset,
                                step_us=target.effective_step_us,
                                kat_path=cfg.kat_path,
                            )
                            cols = max(40, shutil.get_terminal_size((64, 24)).columns - 1)
                            sys.stdout.write("\n" + inspector.format_report(rep, max_width=cols) + "\n\n")
                            can_fix = kat_ok and (bool(rep.hints) or rep.short_noise_pct >= 5.0)
                            prompt = (
                                "[f] try auto-fix & re-decode with KAT | [Enter] return: "
                                if can_fix
                                else "Press Enter to return to Live Read..."
                            )
                            sys.stdout.write(prompt)
                            sys.stdout.flush()
                            try:
                                ans = input().strip().lower()
                            except (EOFError, KeyboardInterrupt):
                                ans = ""
                            if can_fix and ans == "f":
                                sys.stdout.write("Running auto-fix probes with KAT...\n")
                                sys.stdout.flush()
                                fix_res = inspector.try_autofix_decode(
                                    pulses,
                                    int(round(target.freq_mhz * 1e6)),
                                    presets.sub_name(target.preset),
                                    rep,
                                    cfg.kat_path,
                                    step_us=target.effective_step_us,
                                )
                                sys.stdout.write(
                                    "\n" + inspector.format_autofix(
                                        fix_res, current_eff_step_us=target.effective_step_us
                                    ) + "\n\n"
                                )
                                can_apply = fix_res.ok and abs(fix_res.scale_factor - 1.0) >= 0.03
                                if can_apply:
                                    new_oh = inspector.suggested_overhead_us(
                                        target.step_us, target.overhead_us, fix_res.scale_factor
                                    )
                                    t_mod = presets.mod_key(target.preset)
                                    sys.stdout.write(
                                        f"[a] apply calibration ({t_mod} overhead -> {new_oh:g} us) "
                                        "| [Enter] return: "
                                    )
                                else:
                                    sys.stdout.write("Press Enter to return to Live Read...")
                                sys.stdout.flush()
                                try:
                                    ans2 = input().strip().lower()
                                except (EOFError, KeyboardInterrupt):
                                    ans2 = ""
                                if can_apply and ans2 == "a":
                                    cfg.set_overhead(new_oh, target.preset)
                                    try:
                                        config.save(cfg)
                                    except OSError:
                                        pass
                                    status_note = (
                                        f"Applied {t_mod} calibration: "
                                        f"overhead={new_oh:g} us (eff {target.step_us + new_oh:g} us)"
                                    )
                        finally:
                            if old_term is not None:
                                tty.setcbreak(sys.stdin.fileno())
                                termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
                            keys.clear()
                            if is_tty:
                                sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J\x1b[H")
                                sys.stdout.flush()
                            _tune_and_start(full_preset=True)
                        if not status_note.startswith("Applied "):
                            status_note = f"Resumed RX after inspecting #{target.seq}"
                    dirty.set()
                elif k == "e":
                    target = _selected_frame()
                    if target is None:
                        status_note = "Nothing captured yet."
                    elif on_actions is None:
                        status_note = "Actions menu not wired."
                    else:
                        radio.stop_rxraw()
                        if is_tty:
                            sys.stdout.write("\x1b[?25h\x1b[?1049l")
                            sys.stdout.flush()
                        if old_term is not None:
                            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_term)
                        try:
                            with tempfile.TemporaryDirectory(prefix="catsub_live_act_") as tmpdir:
                                tmp_sub = save_live_frame(target, Path(tmpdir))
                                on_actions(session, tmp_sub)
                        finally:
                            if old_term is not None:
                                tty.setcbreak(sys.stdin.fileno())
                                termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
                            keys.clear()
                            if is_tty:
                                sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J\x1b[H")
                                sys.stdout.flush()
                            radio = session.radio()
                            _tune_and_start(full_preset=True)
                        status_note = f"Resumed RX after actions on #{target.seq}"
                    dirty.set()
                elif k == "f":
                    if hop_mode == "freq":
                        hop_mode = "off"
                    # Pick next frequency in COMMON_FREQS_MHZ.
                    try:
                        idx = min(
                            range(len(freq_list)),
                            key=lambda i: abs(freq_list[i] - cur_freq),
                        )
                        cur_freq = freq_list[(idx + 1) % len(freq_list)]
                    except ValueError:
                        cur_freq = freq_list[0]
                    radio.stop_rxraw()
                    _tune_and_start(full_preset=False)
                    status_note = f"Tuned to {cur_freq:g} MHz"
                    dirty.set()
                elif k == "p":
                    if hop_mode == "mod":
                        hop_mode = "off"
                    idx = preset_list.index(cur_preset) if cur_preset in preset_list else 0
                    cur_preset = preset_list[(idx + 1) % len(preset_list)]
                    last_preset_by_mod[presets.mod_key(cur_preset)] = cur_preset
                    radio.stop_rxraw()
                    _tune_and_start(full_preset=True)
                    status_note = f"Switched preset to {cur_preset} ({presets.mod_key(cur_preset)})"
                    dirty.set()
                elif k == "h":
                    if hop_mode == "off":
                        hop_mode = "freq"
                        hop_idx = 0
                        cur_freq = _HOP_FREQS_MHZ[0]
                        radio.stop_rxraw()
                        _tune_and_start(full_preset=False)
                        hop_next_at = time.monotonic() + _HOP_INTERVAL_S
                        status_note = "Freq hop ON (433.92/868.35 MHz, auto-pauses on signal)"
                    elif hop_mode == "freq":
                        hop_mode = "mod"
                        mod_pair = (last_preset_by_mod["ASK"], last_preset_by_mod["FSK"])
                        hop_idx = 0 if presets.mod_key(cur_preset) == "ASK" else 1
                        cur_preset = mod_pair[hop_idx]
                        radio.stop_rxraw()
                        _tune_and_start(full_preset=True)
                        hop_next_at = time.monotonic() + _MOD_HOP_INTERVAL_S
                        status_note = (
                            f"Mod hop ON ({mod_pair[0]}/{mod_pair[1]} @ {cur_freq:g} MHz)"
                        )
                    else:
                        hop_mode = "off"
                        status_note = f"Hop OFF (locked at {cur_freq:g} MHz {cur_preset})"
                    dirty.set()
                elif k == "d":
                    cur_denoise = not cur_denoise
                    extractor.denoise_enabled = cur_denoise
                    status_note = f"Denoise {'ON' if cur_denoise else 'OFF'}"
                    dirty.set()
                elif k == "w":
                    show_waterfall = not show_waterfall
                    status_note = f"Waterfall {'ON' if show_waterfall else 'OFF'}"
                    dirty.set()
                elif k == "s":
                    target = _selected_frame()
                    if target is None:
                        status_note = "Nothing captured yet to save."
                    else:
                        work = Path(cfg.work_dir).expanduser()
                        saved = save_live_frame(target, work)
                        status_note = f"Saved #{target.seq} -> {saved.name}"
                    dirty.set()
                elif k in ("+", "="):
                    cur_mod = presets.mod_key(cur_preset)
                    cur_sq = sq_by_mod[cur_mod]
                    cur_sq = 2.0 if cur_sq <= 0.0 else min(6.0, round(cur_sq + 0.2, 1))
                    sq_by_mod[cur_mod] = cur_sq
                    _apply_mod_settings()
                    _persist_live_tuning()
                    def_v = _DEFAULT_SQ_BY_MOD[cur_mod]
                    def_lbl = "OFF" if def_v <= 0.0 else f"{def_v:.1f}"
                    status_note = f"{cur_mod} squelch: {cur_sq:.1f} (saved, def {def_lbl})"
                    dirty.set()
                elif k == "-":
                    cur_mod = presets.mod_key(cur_preset)
                    cur_sq = sq_by_mod[cur_mod]
                    cur_sq = 0.0 if cur_sq <= 2.0 else round(cur_sq - 0.2, 1)
                    sq_by_mod[cur_mod] = cur_sq
                    _apply_mod_settings()
                    _persist_live_tuning()
                    def_v = _DEFAULT_SQ_BY_MOD[cur_mod]
                    def_lbl = "OFF" if def_v <= 0.0 else f"{def_v:.1f}"
                    sq_lbl = "OFF" if cur_sq <= 0.0 else f"{cur_sq:.1f}"
                    status_note = f"{cur_mod} squelch: {sq_lbl} (saved, def {def_lbl})"
                    dirty.set()
                elif k == "0":
                    cur_mod = presets.mod_key(cur_preset)
                    sq_by_mod[cur_mod] = _DEFAULT_SQ_BY_MOD[cur_mod]
                    win_by_mod[cur_mod] = _DEFAULT_WIN_S
                    _apply_mod_settings()
                    _persist_live_tuning()
                    def_v = sq_by_mod[cur_mod]
                    def_lbl = "OFF" if def_v <= 0.0 else f"{def_v:.1f}"
                    status_note = f"{cur_mod} reset & saved: sq={def_lbl}, win={_DEFAULT_WIN_S}s"
                    dirty.set()
                elif k == "m":
                    cur_mod = presets.mod_key(cur_preset)
                    nxt = win_by_mod[cur_mod] + 1
                    win_by_mod[cur_mod] = _WIN_MIN_S if nxt > _WIN_MAX_S else nxt
                    _apply_mod_settings()
                    _persist_live_tuning()
                    status_note = (
                        f"{cur_mod} max window: {win_by_mod[cur_mod]}s "
                        f"({extractor.max_frame_samples} samp, saved)"
                    )
                    dirty.set()

            # 5) Redraw UI at most ~10 Hz when dirty.
            if dirty.is_set() and (now - last_render >= 0.10):
                _render()
                dirty.clear()
                last_render = now

            if not chunk:
                time.sleep(0.008)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            radio.stop_rxraw()
        except Exception:
            pass
        worker.stop()
        if old_term is not None:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_term)
        if is_tty:
            sys.stdout.write("\x1b[?25h\x1b[?1049l")
        else:
            sys.stdout.write("\n")
        sys.stdout.flush()
