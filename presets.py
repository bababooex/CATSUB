"""Presety a frekvence sladěné s KAT.

Zrcadlí univerzální presety z src/radio/preset.rs (ty, které KAT píše i
čte jménem, bez register image). Každý nese:
  - sub:      plný řetězec do `Preset:` v .sub,
  - mod:      číslo pro `setmodulation` cc1101-tool (0=2-FSK, 2=ASK/OOK),
  - dev_khz:  odchylka pro `setdeviation` (jen FSK; None u OOK),
  - rxbw_khz: výchozí šířka RX filtru pro `setrxbw` (NENÍ kalibrace —
              vychází z typu modulace; CC1101 si ji zaokrouhlí na nejbližší).

Pozn.: rxbw není v .sub (preset je jen metadata o modulaci), proto ji
drží skript zvlášť a v souladu s presetem.
"""

from __future__ import annotations

# Modulace pro setmodulation (ověřeno ve sketchi cc1101-tool).
MOD_2FSK = 0
MOD_ASK_OOK = 2

PRESETS = {
    "OOK650": {"sub": "FuriHalSubGhzPresetOok650Async",    "mod": MOD_ASK_OOK, "dev_khz": None, "rxbw_khz": 650},
    "OOK270": {"sub": "FuriHalSubGhzPresetOok270Async",    "mod": MOD_ASK_OOK, "dev_khz": None, "rxbw_khz": 270},
    "FM476":  {"sub": "FuriHalSubGhzPreset2FSKDev476Async", "mod": MOD_2FSK,   "dev_khz": 47.6, "rxbw_khz": 270},
    "FM238":  {"sub": "FuriHalSubGhzPreset2FSKDev238Async", "mod": MOD_2FSK,   "dev_khz": 2.38, "rxbw_khz": 101},
    "FM12K":  {"sub": "FuriHalSubGhzPreset2FSKDev12KAsync", "mod": MOD_2FSK,   "dev_khz": 12.7, "rxbw_khz": 203},
}

# Výchozí volby pro menu.
DEFAULT_OOK_PRESET = "OOK650"
DEFAULT_FSK_PRESET = "FM476"


def preset_for_sub(sub_name: "str | None") -> "str | None":
    """Klíč presetu podle řetězce `Preset:` z .sub (např. při replay)."""
    if not sub_name:
        return None
    for key, p in PRESETS.items():
        if p["sub"].lower() == sub_name.lower():
            return key
    return None


# ─────────────────────────── frekvence ───────────────────────────

# Frekvence, se kterými protokoly KAT pracují (z README), omezené na pásma
# CC1101. 195 a 372.4 MHz z tabulky KAT leží MIMO pásma CC1101 — nejsou tu.
COMMON_FREQS_MHZ = [315.0, 433.92, 868.35, 390.0, 430.5, 434.25, 434.42]

# Pásma, která CC1101 dokáže naladit (datasheet).
CC1101_BANDS_MHZ = [(300.0, 348.0), (387.0, 464.0), (779.0, 928.0)]


def in_cc1101_band(freq_mhz: float) -> bool:
    return any(lo <= freq_mhz <= hi for lo, hi in CC1101_BANDS_MHZ)
