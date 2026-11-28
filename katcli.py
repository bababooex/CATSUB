"""Napojení na hotovou binárku KAT přes subprocess.

Záměrně NEreimplementuje logiku KAT (dekodéry, encodery, kryptografii) — jen
volá `kat` jako externí program a čte jeho výstup. KAT je mozek, catsub ruce.

Používá dva headless příkazy KAT:
  - `kat --decode <file>`   → co signál je (protokol, serial, counter…)
  - `kat --emit-next <file> -o <out> [--button b]` → další rolling kód jako .sub
"""

from __future__ import annotations

import subprocess
from typing import List, Optional, Tuple


class Decode:
    """Jeden dekód z `kat --decode` (jeden řádek výstupu)."""

    def __init__(self, protocol: str, source: str, freq_hz: int, detail: str):
        self.protocol = protocol      # "Kia V0", "Honda Static", …
        self.source = source          # "raw" / "key" / "am" / "fm"
        self.freq_hz = freq_hz
        self.detail = detail          # "data=…/… sn= btn= cnt= crc= tx="

    def __str__(self) -> str:
        return f"{self.protocol}  [{self.detail}]" if self.detail else self.protocol


def _run(kat_path: str, args: List[str], timeout: float = 60.0) -> subprocess.CompletedProcess:
    return subprocess.run([kat_path, *args], capture_output=True, text=True, timeout=timeout)


def version(kat_path: str) -> Optional[str]:
    """Verze KAT, nebo None když binárka nejde spustit (test nastavení)."""
    try:
        proc = _run(kat_path, ["--version"], timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def decode(kat_path: str, path: str) -> Tuple[List[Decode], Optional[str]]:
    """`kat --decode <path>` → (seznam dekódů, chyba | None).

    Prázdný seznam bez chyby = KAT nic nedekódoval (pak nemá cenu generovat
    další kód). Výstupní formát KAT (viz src/headless.rs):
        <file> | <freq Hz> | <source> | <protocol> | x<n> | <detail>
        <file> | <freq Hz> | <source> | (none)
        <file> | error: <message>
    """
    try:
        proc = _run(kat_path, ["--decode", path])
    except FileNotFoundError:
        return [], f"KAT binárka nenalezena: {kat_path} (nastav kat_path v menu → Nastavení)"
    except (OSError, subprocess.SubprocessError) as e:
        return [], f"KAT --decode selhal: {e}"

    decodes: List[Decode] = []
    for line in proc.stdout.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 2 and parts[1].startswith("error:"):
            return [], parts[1]
        if len(parts) >= 4 and parts[3] == "(none)":
            continue  # tento zdroj (raw/am/fm) nic nedal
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
    """`kat --emit-next <source> -o <out> [--button b]` → (úspěch, hláška).

    `button`: název příkazu (lock/unlock/trunk/panic) nebo nativní kód (3, 0x0A)."""
    args = ["--emit-next", source, "-o", out_path]
    if button:
        args += ["--button", button]
    try:
        proc = _run(kat_path, args)
    except FileNotFoundError:
        return False, f"KAT binárka nenalezena: {kat_path} (nastav kat_path v menu → Nastavení)"
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"KAT --emit-next selhal: {e}"
    if proc.returncode == 0:
        return True, proc.stdout.strip()
    return False, (proc.stderr.strip() or proc.stdout.strip() or "KAT --emit-next selhalo")
