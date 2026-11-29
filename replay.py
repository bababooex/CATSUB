"""Transmit direction: .sub -> pulses -> bits -> addraw chunks -> playraw.

The CC1101 in async mode just plays back a bit stream, so a .sub file is turned
into one bit per `playraw_step_us`, packed MSB-first into bytes, uploaded with
`addraw` (in chunks that fit the firmware buffer) and transmitted by `playraw`.

Frequency handling (why replays used to go out on the wrong carrier):
  - the `Frequency:` line of the .sub is normalised (Hz / kHz / MHz) instead of
    being trusted verbatim,
  - `setmhz` is sent *after* setmodulation/setdeviation/setrxbw and again right
    before playraw, because those commands reload the CC1101 registers in the
    firmware and take the carrier with them,
  - the plan carries the frequency from the file *and* the one from settings so
    the UI can show both and let you choose,
  - a frequency outside the CC1101 bands is reported before a byte is sent.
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
    # Frequency found in the .sub file (0 when it had none) and where the
    # frequency actually used came from: file | settings | override.
    file_freq_hz: int = 0
    freq_source: str = "file"
    warnings: List[str] = field(default_factory=list)

    @property
    def bytes_total(self) -> int:
        return sum(len(chunk) // 2 for chunk in self.chunks)

    @property
    def duration_ms(self) -> float:
        return self.duration_us / 1000.0

    @property
    def freq_mhz(self) -> float:
        return self.freq_hz / 1e6

    def summary(self) -> str:
        preset = self.preset_key or "?"
        return (f"{parse.format_mhz(self.freq_hz)}, preset {preset}, "
                f"{self.bits} bits / {self.bytes_total} bytes in {len(self.chunks)} chunk(s)")


def tx_plan(sub_text: str, cfg, freq_mhz: Optional[float] = None,
            use_file_freq: bool = True) -> TxPlan:
    """Turn .sub text into the exact payload that will be uploaded.

    `freq_mhz` (explicit override) wins; otherwise the frequency from the .sub
    is used unless `use_file_freq` is False, in which case the one from the
    settings is used.
    """
    freq_hz, preset_name, pulses = parse.sub_to_pulses(sub_text)
    if not pulses:
        raise ValueError("The .sub file contains no RAW_Data to transmit.")
    file_freq_hz = freq_hz or 0
    cfg_hz = int(round(cfg.freq_mhz * 1e6))

    if freq_mhz is not None:
        freq_hz = int(round(freq_mhz * 1e6))
        source = "override"
    elif file_freq_hz and use_file_freq:
        freq_hz = file_freq_hz
        source = "file"
    else:
        freq_hz = cfg_hz
        source = "settings"

    warnings: List[str] = []
    if not presets.in_cc1101_band(freq_hz / 1e6):
        warnings.append(
            f"{parse.format_mhz(freq_hz)} is outside the CC1101 bands "
            f"({presets.format_band_hint()}); the transmission will be off-band."
        )
    if file_freq_hz and abs(file_freq_hz - cfg_hz) > 1000:
        warnings.append(
            f"The .sub file asks for {parse.format_mhz(file_freq_hz)}, the "
            f"settings say {parse.format_mhz(cfg_hz)}."
        )

    bits = parse.pulses_to_bits(pulses, cfg.playraw_step_us)
    tx_bytes = parse.build_tx_bytes(bits, filler_bytes=1)
    chunks = parse.bytes_to_addraw_chunks(tx_bytes, cfg.addraw_max_bytes)
    return TxPlan(
        freq_hz=freq_hz,
        preset_name=preset_name,
        preset_key=presets.preset_for_sub(preset_name) or cfg.preset,
        pulses=len(pulses),
        bits=len(bits),
        duration_us=sum(duration for _, duration in pulses),
        chunks=chunks,
        file_freq_hz=file_freq_hz,
        freq_source=source,
        warnings=warnings,
    )


def transmit(radio, cfg, sub_text: str, freq_mhz: Optional[float] = None,
             plan: Optional[TxPlan] = None, use_file_freq: bool = True,
             on_progress=None) -> TxPlan:
    """Upload the plan and fire it once with playraw.

    `freq_mhz` overrides the frequency used for the transmission; by default
    the frequency from the .sub file is used.
    """
    if plan is None:
        plan = tx_plan(sub_text, cfg, freq_mhz, use_file_freq=use_file_freq)
    capture.configure_tx(radio, plan.freq_mhz, plan.preset_key)

    total = len(plan.chunks)
    for index, chunk in enumerate(plan.chunks, 1):
        answer = radio.cmd(f"addraw {chunk}", idle=0.10, timeout=2.0)
        low = answer.lower()
        if "error" in low or "unknown" in low:
            raise RuntimeError(
                f"Firmware rejected addraw chunk {index}/{total}: "
                f"{answer.strip().splitlines()[-1] if answer.strip() else 'no answer'}"
            )
        if on_progress is not None:
            on_progress(index, total)

    # Last thing before keying the transmitter: make sure the carrier really is
    # where the plan says (a late `set*` command in the sketch could move it).
    set_mhz = getattr(radio, "set_frequency", None)
    if callable(set_mhz):
        set_mhz(plan.freq_mhz)

    radio.cmd(f"playraw {cfg.playraw_step_us}", idle=1.0, timeout=10.0)
    return plan
