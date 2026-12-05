"""Thin subprocess bridge to the finished KAT binary.

Deliberately does NOT reimplement KAT logic (decoders, encoders, crypto) - it only
calls `kat` as an external program and parses its output. KAT is the brain,
catsub is the hands.

Two headless KAT commands are used:
  - `kat --decode <file>`                        -> what the signal is (protocol, serial, counter...)
  - `kat --emit-next <file> -o <out> [--button b]` -> next rolling code as .sub
"""

from __future__ import annotations

import subprocess
from typing import List, Optional, Tuple


class Decode:
    """One decode from `kat --decode` (one line of its output)."""

    __slots__ = ("protocol", "source", "freq_hz", "detail")

    def __init__(self, protocol: str, source: str, freq_hz: int, detail: str):
        self.protocol = protocol      # "Kia V0", "Honda Static", ...
        self.source = source          # "raw" / "key" / "am" / "fm"
        self.freq_hz = freq_hz
        self.detail = detail          # "data=.../... sn= btn= cnt= crc= tx="

    def __str__(self) -> str:
        return f"{self.protocol}  [{self.detail}]" if self.detail else self.protocol

    def __repr__(self) -> str:
        return f"Decode({self.protocol!r}, {self.source!r}, {self.freq_hz}, {self.detail!r})"


def _run(kat_path: str, args: List[str], timeout: float = 60.0) -> subprocess.CompletedProcess:
    return subprocess.run([kat_path, *args], capture_output=True, text=True,
                          timeout=timeout)


def version(kat_path: str) -> Optional[str]:
    """KAT version, or None when the binary cannot be run (settings self-test)."""
    try:
        proc = _run(kat_path, ["--version"], timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def decode(kat_path: str, path: str) -> Tuple[List[Decode], Optional[str]]:
    """`kat --decode <path>` -> (list of decodes, error | None).

    Empty list without an error means KAT decoded nothing (then generating the
    next code makes no sense). KAT output format (see src/headless.rs):
        <file> | <freq Hz> | <source> | <protocol> | x<n> | <detail>
        <file> | <freq Hz> | <source> | (none)
        <file> | error: <message>
    """
    try:
        proc = _run(kat_path, ["--decode", path])
    except FileNotFoundError:
        return [], f"KAT binary not found: {kat_path} (set kat_path in menu -> Settings)"
    except (OSError, subprocess.SubprocessError) as e:
        return [], f"KAT --decode failed: {e}"

    decodes: List[Decode] = []
    append = decodes.append
    for line in proc.stdout.splitlines():
        # `split("|")` once, no second pass over the fields.
        parts = line.split("|")
        if len(parts) < 2:
            continue
        second = parts[1].strip()
        if second.startswith("error:"):
            return [], second
        if len(parts) < 4:
            continue
        protocol = parts[3].strip()
        if protocol == "(none)":
            continue  # this source (raw/am/fm) gave nothing
        freq_token = second.split()[0] if second else "0"
        try:
            freq_hz = int(freq_token)
        except ValueError:
            freq_hz = 0
        append(Decode(protocol, parts[2].strip(), freq_hz,
                      parts[5].strip() if len(parts) > 5 else ""))
    return decodes, None


def emit_next(kat_path: str, source: str, out_path: str,
              button: Optional[str] = None, count: int = 1) -> Tuple[bool, str]:
    """`kat --emit-next <source> -o <out> [--button b] [--count n]` -> (ok, message).

    `button`: command name (lock/unlock/trunk/panic) or a native code (3, 0x0A).
    `count`: how many presses ahead (1 = the next code). KAT chains `count`
    codes, each one press further than the last, and writes each but the
    first as "<out stem> (cnt i).<ext>" (see headless.rs's emit_out_path) -
    the caller is expected to look for that name when count > 1."""
    args = ["--emit-next", source, "-o", out_path]
    if button:
        args += ["--button", button]
    if count > 1:
        args += ["--count", str(count)]
    try:
        proc = _run(kat_path, args)
    except FileNotFoundError:
        return False, f"KAT binary not found: {kat_path}"
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"KAT --emit-next failed: {e}"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip().splitlines()
        return False, err[-1] if err else f"exit code {proc.returncode}"
    return True, proc.stdout.strip()
