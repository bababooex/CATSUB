"""Presets and frequencies aligned with KAT.

Mirrors the universal presets from src/radio/preset.rs (the ones KAT reads and
writes by name, without a register image). Each one carries:
  - sub:      full `Preset:` string for the .sub file,
  - mod:      value for cc1101-tool `setmodulation` (0=2-FSK, 2=ASK/OOK),
  - dev_khz:  deviation for `setdeviation` (FSK only; None for OOK),
  - rxbw_khz: default RX filter width for `setrxbw` (not a calibration - it
              follows from the modulation type; the CC1101 rounds it to the
              nearest available setting).

Note: rxbw is not part of .sub (the preset there is only modulation metadata),
so the script keeps it separately and consistently with the preset.
"""

from __future__ import annotations

from typing import Dict, Optional

# Modulation values for setmodulation (verified against the cc1101-tool sketch).
MOD_2FSK = 0
MOD_ASK_OOK = 2

PRESETS: Dict[str, dict] = {
    "OOK650": {"sub": "FuriHalSubGhzPresetOok650Async",     "mod": MOD_ASK_OOK, "dev_khz": None,  "rxbw_khz": 650},
    "OOK270": {"sub": "FuriHalSubGhzPresetOok270Async",     "mod": MOD_ASK_OOK, "dev_khz": None,  "rxbw_khz": 270},
    # doctor-firmware's own OOK preset (not one of the four built into every
    # Flipper firmware, but KAT reads/writes the name regardless): narrower
    # filter than OOK270, worth trying when even that still looks noisy.
    "OOK101": {"sub": "AM101",                              "mod": MOD_ASK_OOK, "dev_khz": None,  "rxbw_khz": 101},
    "FM476":  {"sub": "FuriHalSubGhzPreset2FSKDev476Async", "mod": MOD_2FSK,    "dev_khz": 47.6,  "rxbw_khz": 270},
    "FM238":  {"sub": "FuriHalSubGhzPreset2FSKDev238Async", "mod": MOD_2FSK,    "dev_khz": 2.38,  "rxbw_khz": 101},
    "FM12K":  {"sub": "FuriHalSubGhzPreset2FSKDev12KAsync", "mod": MOD_2FSK,    "dev_khz": 12.7,  "rxbw_khz": 203},
}

# Defaults used by the menus.
DEFAULT_OOK_PRESET = "OOK650"
DEFAULT_FSK_PRESET = "FM476"

# Built once: sub string (lower case) -> preset key. Turns the linear scan of
# preset_for_sub() into a dict lookup, which matters on replay of long files.
_SUB_INDEX = {preset["sub"].lower(): key for key, preset in PRESETS.items()}


def preset_for_sub(sub_name: Optional[str]) -> Optional[str]:
    """Preset key for the `Preset:` string of a .sub file (used on replay)."""
    if not sub_name:
        return None
    return _SUB_INDEX.get(sub_name.strip().lower())


def sub_name(key: str) -> str:
    """`Preset:` string for a preset key (falls back to OOK650)."""
    preset = PRESETS.get(key) or PRESETS[DEFAULT_OOK_PRESET]
    return preset["sub"]


def preset_spec(key: str) -> dict:
    """Preset dict for a key (falls back to OOK650), never raises."""
    return PRESETS.get(key) or PRESETS[DEFAULT_OOK_PRESET]


def mod_key(preset: str) -> str:
    """"ASK" or "FSK" for a preset key (falls back to OOK650, so always one of the two)."""
    return "FSK" if preset_spec(preset)["mod"] == MOD_2FSK else "ASK"


# ------------------------------- frequencies -------------------------------

# Frequencies the KAT protocols use (from the README), limited to CC1101 bands.
# 195 and 372.4 MHz from the KAT table are OUTSIDE the CC1101 bands - not here.
COMMON_FREQS_MHZ = [314.35, 315.0, 390.0, 433.25, 433.65, 433.92, 434.42, 868.35, 915.0]

# Bands the CC1101 can tune to (datasheet).
CC1101_BANDS_MHZ = [(300.0, 348.0), (387.0, 464.0), (779.0, 928.0)]


def in_cc1101_band(freq_mhz: float) -> bool:
    return any(lo <= freq_mhz <= hi for lo, hi in CC1101_BANDS_MHZ)


def format_band_hint() -> str:
    return ", ".join(f"{lo:g}-{hi:g}" for lo, hi in CC1101_BANDS_MHZ) + " MHz"
