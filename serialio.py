"""Thin pyserial wrapper around the cc1101-tool firmware.

pyserial is imported lazily inside `open()` so `parse.py`, the `.sub` writer and
the offline tests work on a machine without it. The firmware reads
newline-terminated commands at 115200 baud and answers on the same port.

What the rest of the tool needs:
  - `cmd()`              send one command, collect its output until the port
                         goes quiet (or the timeout expires),
  - `set_frequency()`    tuned *last*, see the note in capture.configure_rx,
  - `read_frequency_mhz()` ask the firmware what it is actually tuned to
                         (readback of `getmhz`/`getfreq`, None if unsupported),
  - `read_rxraw_for()`   send `rxraw <step>` and keep reading for the requested
                         number of seconds, returning everything that arrived.

Performance: reads are batched through `in_waiting` (one `read()` per burst
instead of one `readline()` per 50 ms poll), and every wait is driven by
`time.monotonic()` with a 4 ms poll, so `idle` is honoured accurately instead
of being rounded up to the serial port timeout. That turns a 5-chunk addraw
upload from ~2.0 s into ~0.3 s.
"""

from __future__ import annotations

import re
import time
from typing import List, Optional, Tuple

_POLL_S = 0.004          # granularity of the quiet-port detector
_MHZ_IN_ANSWER_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(mhz|khz|hz)?", re.IGNORECASE)

# Commands that report the current frequency, in the order we try them.
_FREQ_READBACK_CMDS = ("getmhz", "getfreq", "getfrequency")


class RadioError(RuntimeError):
    """Serial port problem reported in a way the menu can print."""


def format_mhz_arg(freq_mhz: float) -> str:
    """433.92 -> '433.92', 315.0 -> '315' (never scientific notation).

    `f"{value:g}"` switches to exponents for small or very precise values,
    which the firmware parses as garbage - that is one way to end up
    transmitting a few MHz away from where you asked.
    """
    text = f"{float(freq_mhz):.6f}".rstrip("0").rstrip(".")
    return text or "0"


class Radio:
    """One serial link to the Arduino running cc1101-tool."""

    def __init__(self, port: str, baud: int = 115200, timeout: float = 3.0):
        self.port = port
        self.baud = baud
        self.timeout = timeout
        self.freq_sent_mhz: Optional[float] = None
        self._ser = None

    # ------------------------------ lifecycle ------------------------------

    def open(self) -> "Radio":
        if self._ser is not None:
            return self
        try:
            import serial  # lazy: offline use must not need pyserial
        except ImportError as exc:
            raise RadioError(
                "pyserial is not installed - run: pip install pyserial"
            ) from exc
        try:
            if "://" in self.port:
                # serial.Serial() takes self.port as a literal device path even
                # for a URL string like "socket://..." - only serial_for_url()
                # actually dispatches on the scheme (used for the Termux USB
                # bridge, see termux_usb_bridge.py: no real /dev/ttyUSB0 exists
                # there, so port is "socket://127.0.0.1:<port>" instead).
                self._ser = serial.serial_for_url(self.port, baudrate=self.baud,
                                                   timeout=0.05)
            else:
                self._ser = serial.Serial(self.port, self.baud, timeout=0.05)
        except Exception as exc:  # serial.SerialException and friends
            raise RadioError(f"Cannot open {self.port}: {exc}") from exc
        # Opening the port resets the Arduino (DTR), which re-runs cc1101-tool's
        # setup() - including cc1101initialize(), with no delay() of its own to
        # wait out. A fixed drain here can end before that finishes, letting the
        # first real command race the chip's own init (the old "first capture of
        # a session sometimes lands on ~11 samples" bug). Wait for the sketch's
        # own one-time banner ("cc1101 initialized. Connection OK", or the wiring-
        # error variant) instead of guessing a delay.
        banner = self._wait_for_boot_banner(5.0)
        if banner == "error":
            self.close()
            raise RadioError(
                "Arduino reported CC1101 'Connection Error' on boot - "
                "check SPI wiring and 3.3 V power to the CC1101 module."
            )
        # Drain any trailing lines of the boot banner (or settle older firmware
        # without a banner) so nothing leaks into the first command's reply.
        self._drain(0.25)
        return self

    def _wait_for_boot_banner(self, timeout: float) -> Optional[str]:
        """Return 'ok' or 'error' once cc1101-tool's post-init banner has been
        seen, or None on timeout."""
        ser = self._port()
        deadline = time.monotonic() + timeout
        buf = b""
        while time.monotonic() < deadline:
            pending = self._pending(ser)
            if pending:
                buf += ser.read(pending)
                low = buf.lower()
                if b"connection error" in low:
                    return "error"
                if b"connection ok" in low:
                    return "ok"
            else:
                time.sleep(_POLL_S)
        return None

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

    def __enter__(self) -> "Radio":
        return self.open()

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ------------------------------ internals -----------------------------

    def _port(self):
        if self._ser is None:
            raise RadioError("Serial port is not open")
        return self._ser

    def _pending(self, ser) -> int:
        """Bytes already buffered by the OS/driver (0 when not supported)."""
        try:
            return int(getattr(ser, "in_waiting", 0) or 0)
        except Exception:
            return 0

    def _read_bursts(self, deadline: float, idle: float) -> bytes:
        """Read until `deadline` or until the line has been quiet for `idle`."""
        ser = self._port()
        chunks: List[bytes] = []
        last_data = time.monotonic()
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            pending = self._pending(ser)
            if pending:
                try:
                    chunks.append(ser.read(pending))
                except Exception as exc:
                    raise RadioError(f"Read failed on {self.port}: {exc}") from exc
                last_data = now
                continue
            if now - last_data > idle:
                break
            time.sleep(_POLL_S)
        return b"".join(chunks)

    def _drain(self, seconds: float) -> str:
        """Read and discard for a fixed time; returns what was read."""
        data = self._read_bursts(time.monotonic() + max(0.0, seconds), 1e9)
        return data.decode("utf-8", "replace")

    def _read_until_quiet(self, idle: float = 0.4,
                          timeout: Optional[float] = None) -> str:
        """Collect output until the port has been silent for `idle` seconds."""
        limit = self.timeout if timeout is None else timeout
        data = self._read_bursts(time.monotonic() + limit, idle)
        return data.decode("utf-8", "replace")

    def write(self, command: str) -> None:
        """Send one newline-terminated command (no read-back)."""
        ser = self._port()
        try:
            ser.write((command.strip() + "\n").encode("ascii"))
            ser.flush()
        except Exception as exc:
            raise RadioError(f"Write failed on {self.port}: {exc}") from exc

    # ------------------------------ commands ------------------------------

    def cmd(self, command: str, timeout: Optional[float] = None,
            idle: float = 0.4) -> str:
        """Send one command and return its output (echo line included)."""
        self.write(command)
        return self._read_until_quiet(idle=idle, timeout=timeout)

    def cmd_until_marker(self, command: str, marker: str,
                         timeout: Optional[float] = None) -> str:
        """Send a command and read until `marker` shows up in the output, or
        `timeout`. PoC-only helper for `recraw`, which is not used by the
        main rxraw capture path (see capture.py's module docstring): it
        blocks indefinitely waiting for a real trigger and prints nothing
        while waiting, so cmd()'s "silence == done" (_read_until_quiet)
        would return right after its initial echo - long before the actual
        capture happens - and the reply would be read far too early.

        Any bytes already sitting in the OS read buffer before `command` is
        even sent are necessarily leftover from an earlier exchange (this
        call hasn't written anything yet) - and since the marker ("complete")
        is the same word every recraw cycle ends with, an unread tail from a
        PREVIOUS cycle would otherwise satisfy the search instantly, before
        this new recraw has had any chance to actually trigger. That silently
        turns every retry into a re-read of whatever was last captured
        (reproducibly the same run/sample count) instead of ever waiting for
        a fresh press. Discard whatever is pending right now - it cannot be
        part of this command's reply - before writing it."""
        limit = self.timeout if timeout is None else timeout
        ser = self._port()
        stale = self._pending(ser)
        if stale:
            try:
                ser.read(stale)
            except Exception as exc:
                raise RadioError(f"Read failed on {self.port}: {exc}") from exc
        self.write(command)
        deadline = time.monotonic() + limit
        chunks: List[bytes] = []
        text = ""
        while time.monotonic() < deadline:
            pending = self._pending(ser)
            if pending:
                try:
                    chunks.append(ser.read(pending))
                except Exception as exc:
                    raise RadioError(f"Read failed on {self.port}: {exc}") from exc
                text = b"".join(chunks).decode("utf-8", "replace")
                if marker in text:
                    break
            else:
                time.sleep(_POLL_S)
        return text

    def set_frequency(self, freq_mhz: float, verify: bool = False,
                      idle: float = 0.15) -> str:
        """Tune the carrier and remember what was asked for.

        Always the *last* tuning command: on the cc1101-tool sketch
        `setmodulation` / `setdeviation` / `setrxbw` reload the chip
        configuration, which overwrites the FREQ registers with the firmware's
        own default. Sending `setmhz` first (as the old code did) is exactly
        how you ask for 433.92 MHz and get a carrier somewhere else.
        """
        self.freq_sent_mhz = float(freq_mhz)
        answer = self.cmd(f"setmhz {format_mhz_arg(freq_mhz)}", idle=idle)
        if verify:
            actual = self.read_frequency_mhz()
            if actual is not None and abs(actual - freq_mhz) > 0.01:
                raise RadioError(
                    f"Firmware reports {actual:g} MHz after being told "
                    f"{format_mhz_arg(freq_mhz)} MHz - check that the sketch "
                    "supports `setmhz <MHz>` (decimal point) and that the "
                    "CC1101 sits in a valid band."
                )
        low = answer.lower()
        if "error" in low or "unknown" in low:
            line = answer.strip().splitlines()
            raise RadioError(
                "Firmware rejected setmhz: " + (line[-1] if line else "no answer")
            )
        return answer

    def read_frequency_mhz(self) -> Optional[float]:
        """Ask the firmware for its current frequency; None when it cannot say.

        Harmless on sketches without the command (they answer "unknown"), and
        invaluable when the carrier lands somewhere unexpected.
        """
        for command in _FREQ_READBACK_CMDS:
            answer = self.cmd(command, idle=0.12, timeout=0.8)
            text = answer.lower()
            if not text.strip() or "unknown" in text or "error" in text:
                continue
            for match in _MHZ_IN_ANSWER_RE.finditer(answer):
                value = float(match.group(1).replace(",", "."))
                unit = (match.group(2) or "mhz").lower()
                if unit == "khz":
                    value /= 1000.0
                elif unit == "hz":
                    value /= 1e6
                if 100.0 <= value <= 1500.0:  # plausible CC1101 carrier
                    return value
        return None

    def read_rxraw_for(self, step_us: int, seconds: float,
                       on_start: Optional[callable] = None) -> str:
        """Start `rxraw <step_us>` and read for `seconds` (+ a small margin).

        The firmware samples GDO0 in the background and streams the samples as
        hex bytes, so we simply listen for the whole window and return the raw
        text; the caller extracts and decodes the hex payload.

        `on_start` is called the instant the command has been written - that is
        the moment the recording really begins, so it is what the UI must use
        to tell the user "now hold the button".
        """
        ser = self._port()
        stale = self._pending(ser)
        if stale:
            try:
                ser.read(stale)
            except Exception as exc:
                raise RadioError(f"Read failed on {self.port}: {exc}") from exc
        window = max(0.1, float(seconds))
        self.write(f"rxraw {int(step_us)}")
        start = time.monotonic()
        if on_start is not None:
            try:
                on_start(start)
            except Exception:
                pass
        # +0.15 s margin so the last bytes of the window are not cut off.
        data = self._read_bursts(start + window, idle=window + 1.0)
        # Let the tail of the last line arrive.
        tail = self._read_bursts(time.monotonic() + 0.12, idle=0.12)
        return (data + tail).decode("utf-8", "replace")

    def read_rxraw_timed(
        self, step_us: int, seconds: float,
        on_start: Optional[callable] = None,
    ) -> List[Tuple[float, bytes]]:
        """Run `rxraw <step_us>` for `seconds` and return `(elapsed_s, chunk)` pairs.

        Used by auto-calibration to measure the firmware's real sampling period
        directly from wall-clock arrival times of the hex stream (no fob or SDR
        needed). Drains stale bytes before starting and drains the short tail
        afterwards so the port stays clean for the next command.
        """
        ser = self._port()
        stale = self._pending(ser)
        if stale:
            # If the Arduino was left streaming rxraw from an interrupted
            # session, stop it cleanly before issuing a fresh rxraw command.
            self.stop_rxraw()

        window = max(0.5, float(seconds))
        self.write(f"rxraw {int(step_us)}")
        start = time.monotonic()
        if on_start is not None:
            try:
                on_start(start)
            except Exception:
                pass

        chunks: List[Tuple[float, bytes]] = []
        deadline = start + window
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            pending = self._pending(ser)
            if pending:
                try:
                    data = ser.read(pending)
                except Exception as exc:
                    raise RadioError(f"Read failed on {self.port}: {exc}") from exc
                if data:
                    chunks.append((time.monotonic() - start, data))
            else:
                time.sleep(_POLL_S)

        # Cleanly exit rxraw ("Stopping the sniffer.") so the Arduino is back
        # at the command prompt for Live Read or subsequent calibrations.
        self.stop_rxraw()
        return chunks

    def start_rxraw(self, step_us: int) -> None:
        """Flush stale OS input bytes and start continuous `rxraw <step_us>`."""
        ser = self._port()
        stale = self._pending(ser)
        if stale:
            try:
                ser.read(stale)
            except Exception as exc:
                raise RadioError(f"Read failed on {self.port}: {exc}") from exc
        self.write(f"rxraw {int(step_us)}")

    def read_rxraw_chunk(self) -> bytes:
        """Non-blocking read of whatever bytes are currently buffered from `rxraw`."""
        ser = self._port()
        pending = self._pending(ser)
        if not pending:
            return b""
        try:
            return ser.read(pending)
        except Exception as exc:
            raise RadioError(f"Read failed on {self.port}: {exc}") from exc

    def stop_rxraw(self, timeout_s: float = 1.8) -> None:
        """Send a newline to interrupt `rxraw` and wait for 'Stopping the sniffer.'.

        In cc1101-tool, `rxraw` samples a full 1024 B block (~480 ms at step=50)
        before checking `Serial.available()`, then dumps the block and prints
        'Stopping the sniffer.'. Waiting for that marker (instead of a short
        idle timeout that fires during the quiet sampling phase) guarantees
        the Arduino is cleanly back at the command prompt before any retune or
        TX command is sent.
        """
        ser = self._port()
        try:
            ser.write(b"\n")
            ser.flush()
        except Exception as exc:
            raise RadioError(f"Write failed on {self.port}: {exc}") from exc

        deadline = time.monotonic() + max(0.5, float(timeout_s))
        buf = b""
        while time.monotonic() < deadline:
            pending = self._pending(ser)
            if pending:
                try:
                    buf += ser.read(pending)
                except Exception as exc:
                    raise RadioError(f"Read failed on {self.port}: {exc}") from exc
                if b"stopping the sniffer" in buf.lower():
                    break
            else:
                time.sleep(_POLL_S)
        # Drain any trailing CRLF after the marker.
        self._read_bursts(time.monotonic() + 0.08, idle=0.05)
