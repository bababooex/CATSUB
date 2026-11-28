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

    def __init__(self, protocol: str, source: str, freq_hz: int, detail: str):
        self.protocol = protocol      # "Kia V0", "Honda Static", ...
        self.source = source          # "raw" / "key" / "am" / "fm"
        self.freq_hz = freq_hz
        self.detail = detail          # "data=.../... sn= btn= cnt= crc= tx="

    def __str__(self) -> str:
        return f"{self.protocol}  [{self.detail}]" if self.detail else self.protocol


def _run(kat_path: str, args: List[str], timeout: float = 60.0) -> subprocess.CompletedProcess:
    return subprocess.run([kat_path, *args], capture_output=True, text=True, timeout=timeout)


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
    for line in proc.stdout.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 2 and parts[1].startswith("error:"):
            return [], parts[1]
        if len(parts) >= 4 and parts[3] == "(none)":
            continue  # this source (raw/am/fm) gave nothing
        if len(parts) >= 4:
            freq_tok = parts[1].split()[0] if parts[1] else "0"
            try:
                freq_hz = int(freq_tok)
            except ValueError:
                freq_hz = 0
            detail = parts[5] if len(parts) > 5 else ""
            decodes.append(Decode(parts[3], parts[2], freq_hz, detail))
    return decodes, None


def emit_next(kat_path: str, source: str, out_path: str, button: Optional[str] = None) -> Tuple[bool, str]:
    """`kat --emit-next <source> -o <out> [--button b]` -> (ok, message).

    `button`: command name (lock/unlock/trunk/panic) or a native code (3, 0x0A)."""
    args = ["--emit-next", source, "-o", out_path]
    if button:
        args += ["--button", button]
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
