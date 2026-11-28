"""Konfigurace CATSUB — konstanty závislé na HW/firmwaru a uložení do JSON.

Hodnoty, které je nutné ověřit/doladit na tvém Arduinu, jsou nahoře.
Config se ukládá vedle balíčku do `catsub.json`, aby šel měnit z menu
i z bashe a přežil restart.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass

_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "catsub.json")


@dataclass
class Config:
    # ── Sériový port ──
    # Windows: "COM3"; Linux/PC: "/dev/ttyUSB0"; Termux: "/dev/ttyUSB0".
    serial_port: str = "/dev/ttyUSB0"
    baud: int = 115200

    # ── Pevné vlastnosti firmwaru (z tvých #define, verze pro Arduino Nano) ──
    buffer_bytes: int = 1024     # RECORDINGBUFFERSIZE → 8192 vzorků
    addraw_max_bytes: int = 60   # z BUF_LENGTH 128

    # ── Časové rozlišení (jediné, co se kalibruje) ──
    # efektivní_krok = recraw_arg + overhead_us
    recraw_arg: int = 5          # výchozí jemné rozlišení; laditelné v menu
    overhead_us: float = 10.0    # PLACEHOLDER — změř přes volbu Kalibrace
    playraw_step_us: int = 100   # krok při vysílání (addraw/playraw)

    # ── Výchozí RF volby ──
    freq_mhz: float = 433.92
    preset: str = "OOK650"

    # ── Napojení na KAT (volá se binárka, nereimplementuje se logika) ──
    # "kat" (na PATH) nebo cesta k buildu, např. "target/release/kat".
    kat_path: str = "kat"
    # Složka na .sub soubory (zachycení i vygenerované další kódy).
    work_dir: str = "captures"

    @property
    def effective_step_us(self) -> float:
        """Reálný krok vzorkování pro aktuální recraw_arg."""
        return self.recraw_arg + self.overhead_us

    @property
    def max_capture_ms(self) -> float:
        """Nejdelší záznam, který se vejde do bufferu, v ms."""
        return self.buffer_bytes * 8 * self.effective_step_us / 1000.0

    def save(self) -> None:
        with open(_CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2, ensure_ascii=False)

    @classmethod
    def load(cls) -> "Config":
        if not os.path.exists(_CONFIG_PATH):
            return cls()
        try:
            with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return cls()
        # Vezmi jen známá pole, ať starý/ručně upravený soubor nespadne.
        known = {k: v for k, v in data.items() if k in cls().__dict__}
        return cls(**known)
