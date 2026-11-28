"""Transmit direction: .sub -> pulses -> bits -> addraw chunks -> playraw.

The CC1101 in async mode just plays back a bit stream, so a .sub file is turned
into one bit per `playraw_step_us`, packed MSB-first into bytes, uploaded with
`addraw` (in chunks that fit the firmware buffer) and transmitted by `playraw`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

try:  # package import
    from . import capture, parse, presets
except ImportError:  # flat import
    import capture  # type: ignore
    import parse  # type: ignore
    import presets  # type: ignore


@dataclass
class TxPlan:
    freq_hz: int
    preset_name: Optional[str]
    preset_key: str
    pulses: int
    bits: int
    duration_us: int = 0
    chunks: List[str] = field(default_factory=list)

    @property
    def bytes_total(self) -> int:
        return sum(len(chunk) // 2 for chunk in self.chunks)

    @property
    def duration_ms(self) -> float:
        return self.duration_us / 1000.0

    def summary(self) -> str:
        preset = self.preset_key or "?"
        return (f"{self.freq_hz / 1e6:g} MHz, preset {preset}, "
                f"{self.bits} bits / {self.bytes_total} bytes in {len(self.chunks)} chunk(s)")


def tx_plan(sub_text: str, cfg) -> TxPlan:
    """Turn .sub text into the exact payload that will be uploaded."""
    freq_hz, preset_name, pulses = parse.sub_to_pulses(sub_text)
    if not pulses:
        raise ValueError("The .sub file contains no RAW_Data to transmit.")
    bits = parse.pulses_to_bits(pulses, cfg.playraw_step_us)
    tx_bytes = parse.build_tx_bytes(bits, filler_bytes=1)
    chunks = parse.bytes_to_addraw_chunks(tx_bytes, cfg.addraw_max_bytes)
    plan = TxPlan(
        freq_hz=freq_hz or int(round(cfg.freq_mhz * 1e6)),
        preset_name=preset_name,
        preset_key=presets.preset_for_sub(preset_name) or cfg.preset,
        pulses=len(pulses),
        bits=len(bits),
        duration_us=sum(duration for _, duration in pulses),
        chunks=chunks,
    )
    return plan


def transmit(radio, cfg, sub_text: str) -> TxPlan:
    """Upload the plan and fire it once with playraw."""
    plan = tx_plan(sub_text, cfg)
    capture.configure_tx(radio, plan.freq_hz / 1e6, plan.preset_key)
    for index, chunk in enumerate(plan.chunks, 1):
        answer = radio.cmd(f"addraw {chunk}", idle=0.3, timeout=5.0)
        low = answer.lower()
        if "error" in low or "unknown" in low:
            raise RuntimeError(
                f"Firmware rejected addraw chunk {index}/{len(plan.chunks)}: "
                f"{answer.strip().splitlines()[-1] if answer.strip() else 'no answer'}"
            )
    radio.cmd(f"playraw {cfg.playraw_step_us}", idle=1.0, timeout=10.0)
    return plan
