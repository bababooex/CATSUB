"""Směr ZACHYCENÍ: CC1101 → hex → pulzy → .sub.

Nastaví CC1101 podle presetu a frekvence, spustí recraw (jeden burst po
detekci signálu), přečte showraw, převede na pulzy a složí .sub text.
Rádio (serialio.Radio) je parametr, aby šel capture testovat i s atrapou.
"""

from __future__ import annotations

from typing import List, Tuple

from . import parse
from .config import Config
from .presets import PRESETS


def configure_rx(radio, freq_mhz: float, preset_key: str) -> None:
    """Pošle CC1101 modulaci, frekvenci, odchylku (jen FSK) a šířku filtru."""
    p = PRESETS[preset_key]
    radio.cmd(f"setmodulation {p['mod']}")
    radio.cmd(f"setmhz {freq_mhz}")
    if p["dev_khz"] is not None:
        radio.cmd(f"setdeviation {p['dev_khz']}")
    radio.cmd(f"setrxbw {p['rxbw_khz']}")


def capture_raw(radio, cfg: Config, max_wait_s: float = 30.0) -> str:
    """Spustí recraw (čeká na signál) a vrátí syrový výpis showraw.

    `recraw` po spuštění nejdřív vytiskne jen "Waiting for radio signal..." a
    pak může dlouho mlčet, než přijde skutečný stisk — to ticho NENÍ konec
    příkazu. Čekáme proto na doslovnou hlášku firmwaru ("Recording RAW data
    complete"), ne na "ticho = hotovo" (`cmd_until_idle` by tu uťalo čekání
    po ~1 s, dávno před reálným stiskem, a `showraw` by se poslal na
    Arduino, které ještě pořád čeká uvnitř recraw — výsledek by byl
    nesmyslný, vytažený z textu hlášek, ne ze skutečného záznamu)."""
    radio.cmd("flush")
    radio.cmd_until_marker(f"recraw {cfg.recraw_arg}", "complete", max_wait_s=max_wait_s)
    return radio.cmd_until_idle("showraw", max_wait_s=10.0)


def capture_rxraw(radio, cfg: Config, freq_mhz: float, preset_key: str,
                  duration_s: float) -> str:
    """Zachycení bez trigger race condition: `rxraw` sbírá `duration_s` sekund
    bez ohledu na to, kdy přesně přijde signál (stiskni fob kdykoliv v tom
    okně). Vrací SUROVÝ nasbíraný hex text — může obsahovat víc opakování i
    useknuté rámce na hranicích vnitřních bufferů firmwaru; na výběr čistého
    rámce slouží `parse.split_frames` (viz cli.py)."""
    configure_rx(radio, freq_mhz, preset_key)
    return radio.read_rxraw_for(cfg.recraw_arg, duration_s)


def capture_to_sub(radio, cfg: Config, freq_mhz: float, preset_key: str,
                   max_wait_s: float = 30.0) -> Tuple[str, List[parse.Run], dict]:
    """Celý řetězec zachycení → (text .sub, běhy, report rozlišení)."""
    configure_rx(radio, freq_mhz, preset_key)
    raw = capture_raw(radio, cfg, max_wait_s=max_wait_s)
    runs = parse.hex_to_runs(raw)
    report = parse.capture_report(runs, cfg.buffer_bytes)
    pulses = parse.runs_to_pulses(runs, cfg.effective_step_us)
    sub_name = PRESETS[preset_key]["sub"]
    sub_text = parse.pulses_to_sub(pulses, int(freq_mhz * 1_000_000), sub_name)
    return sub_text, runs, report
