"""Směr PŘEHRÁNÍ: .sub → bity → addraw/playraw → CC1101.

Z presetu v .sub odvodí modulaci a nastaví CC1101, naplní buffer přes
addraw (po ≤60 bajtech, s výplňovým bajtem vepředu) a vyšle playraw.
Vysílání je fyzický RF přenos — volající (cli) se ptá na potvrzení.
"""

from __future__ import annotations

from typing import List, Tuple

from . import parse
from .config import Config
from .presets import DEFAULT_FSK_PRESET, DEFAULT_OOK_PRESET, PRESETS, preset_for_sub


def build_tx_plan(sub_text: str, cfg: Config) -> Tuple[int, str, List[str], dict]:
    """Z .sub připraví vše pro vysílání, BEZ dotyku rádia.

    Vrací (frekvence MHz, klíč presetu, kousky pro addraw, info).
    Čisté, testovatelné offline."""
    freq_hz, preset_sub, pulses = parse.sub_to_pulses(sub_text)
    key = preset_for_sub(preset_sub)
    if key is None:
        # Neznámý/chybějící preset: zvol OOK/FSK podle toho, co umíme.
        key = DEFAULT_OOK_PRESET
    bits = parse.pulses_to_bits(pulses, cfg.playraw_step_us)
    tx_bytes = parse.build_tx_bytes(bits)
    chunks = parse.bytes_to_addraw_chunks(tx_bytes, cfg.addraw_max_bytes)
    info = {
        "freq_mhz": freq_hz / 1_000_000,
        "preset_sub": preset_sub,
        "pulses": len(pulses),
        "tx_bytes": len(tx_bytes),
        "fits_buffer": len(tx_bytes) <= cfg.buffer_bytes,
        "buffer_bytes": cfg.buffer_bytes,
    }
    return freq_hz, key, chunks, info


def configure_tx(radio, freq_mhz: float, preset_key: str) -> None:
    p = PRESETS[preset_key]
    radio.cmd(f"setmodulation {p['mod']}")
    radio.cmd(f"setmhz {freq_mhz}")
    if p["dev_khz"] is not None:
        radio.cmd(f"setdeviation {p['dev_khz']}")


def send(radio, cfg: Config, freq_hz: int, preset_key: str,
         chunks: List[str]) -> None:
    """Naplní buffer a vyšle. Předpokládá, že volající už potvrdil přenos."""
    configure_tx(radio, freq_hz / 1_000_000, preset_key)
    radio.cmd("flush")
    for chunk in chunks:
        radio.cmd(f"addraw {chunk}")
    radio.cmd(f"playraw {cfg.playraw_step_us}")
