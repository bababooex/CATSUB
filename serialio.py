"""Thin pyserial wrapper around the cc1101-tool firmware.

pyserial is imported lazily inside `open()` so `parse.py`, the `.sub` writer and
the offline tests work on a machine without it. The firmware reads
newline-terminated commands at 115200 baud and answers on the same port.

Only two primitives are needed now that recraw is gone:
  - `cmd()`           send one command, collect its output until the port goes
                      quiet (or the timeout expires),
  - `read_rxraw_for()` send `rxraw <step>` and keep reading for the requested
                      number of seconds, returning everything that arrived.
"""

from __future__ import annotations

import time
from typing import List, Optional


class RadioError(RuntimeError):
    """Serial port problem reported in a way the menu can print."""


class Radio:
    """One serial link to the Arduino running cc1101-tool."""

    def __init__(self, port: str, baud: int = 115200, timeout: float = 3.0):
        self.port = port
        self.baud = baud
        self.timeout = timeout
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
            self._ser = serial.Serial(self.port, self.baud, timeout=0.05)
        except Exception as exc:  # serial.SerialException and friends
            raise RadioError(f"Cannot open {self.port}: {exc}") from exc
        # Drop whatever the Arduino printed while booting.
        self._drain(0.3)
        return self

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

    def _drain(self, seconds: float) -> str:
        """Read and discard for a fixed time; returns what was read."""
        if self._ser is None:
            raise RadioError("Serial port is not open")
        end = time.time() + seconds
        out: List[str] = []
        while time.time() < end:
            chunk = self._ser.readline()
            if chunk:
                out.append(chunk.decode("utf-8", "replace"))
        return "".join(out)

    def _read_until_quiet(self, idle: float = 0.4,
                          timeout: Optional[float] = None) -> str:
        """Collect lines until the port has been silent for `idle` seconds."""
        if self._ser is None:
            raise RadioError("Serial port is not open")
        deadline = time.time() + (timeout if timeout is not None else self.timeout)
        last_data = time.time()
        out: List[str] = []
        while time.time() < deadline:
            chunk = self._ser.readline()
            if chunk:
                out.append(chunk.decode("utf-8", "replace"))
                last_data = time.time()
            elif time.time() - last_data > idle:
                break
        return "".join(out)

    # ------------------------------ commands ------------------------------

    def cmd(self, command: str, timeout: Optional[float] = None,
            idle: float = 0.4) -> str:
        """Send one command and return its output (echo line included)."""
        if self._ser is None:
            raise RadioError("Serial port is not open")
        try:
            self._ser.write((command.strip() + "\n").encode("ascii"))
            self._ser.flush()
        except Exception as exc:
            raise RadioError(f"Write failed on {self.port}: {exc}") from exc
        return self._read_until_quiet(idle=idle, timeout=timeout)

    def read_rxraw_for(self, step_us: int, seconds: float) -> str:
        """Start `rxraw <step_us>` and read for `seconds` (+ a small margin).

        The firmware samples GDO0 in the background and streams the samples as
        hex bytes, so we simply listen for the whole window and return the raw
        text; the caller extracts and decodes the hex payload.
        """
        if self._ser is None:
            raise RadioError("Serial port is not open")
        try:
            self._ser.write(f"rxraw {int(step_us)}\n".encode("ascii"))
            self._ser.flush()
        except Exception as exc:
            raise RadioError(f"Write failed on {self.port}: {exc}") from exc
        end = time.time() + max(0.1, seconds)
        out: List[str] = []
        while time.time() < end:
            chunk = self._ser.readline()
            if chunk:
                out.append(chunk.decode("utf-8", "replace"))
        # Let the tail of the last line arrive.
        out.append(self._drain(0.2))
        return "".join(out)
