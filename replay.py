"""Transmit direction: .sub -> pulses -> bits -> addraw chunks -> playraw.

The CC1101 in async mode just plays back a bit stream, so a .sub file is turned
into one bit per effective step (a capture's own tagged step, or else
`cfg.effective_step_us` - the same rxraw_step_us + overhead rxraw/recraw use;
there is no separate playraw step setting, see config.py), packed MSB-first
into bytes, uploaded with `addraw` (in chunks that fit the firmware buffer)
and transmitted by `playraw` - with the assumed TX overhead subtracted from
the step before it is sent as `playraw`'s own argument, so the firmware does
not add that overhead a second time (see `tx_plan`'s comment on `step_us` vs
`firmware_step_us`; this is a best-effort estimate reusing rxraw's calibrated
overhead, not an independently measured TX calibration - see the README's
Limits).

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
    # The EFFECTIVE step (real us/bit) the bits above were built at - same meaning as a
    # capture's own tagged step (rxraw_step + overhead) - and where it came from: tag
    # (cli._read_tx_meta) | settings | override.
    step_us: float = 0.0
    step_source: str = "settings"
    # The RAW argument actually sent to `playraw` (step_us minus the assumed TX overhead -
    # see tx_plan). Separate from step_us because the firmware re-adds its own overhead to
    # whatever raw number it is given; sending it step_us directly would add that overhead
    # on top of the overhead already baked into step_us, stretching every pulse.
    firmware_step_us: float = 0.0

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
            use_file_freq: bool = True, step_us: Optional[float] = None,
            step_source: str = "settings",
            overhead_us: Optional[float] = None) -> TxPlan:
    """Turn .sub text into the exact payload that will be uploaded.

    `freq_mhz` (explicit override) wins; otherwise the frequency from the .sub
    is used unless `use_file_freq` is False, in which case the one from the
    settings is used.

    `step_us` (explicit override, e.g. this capture's own tagged step - see
    cli._read_tx_meta) wins over `cfg.effective_step_us`; `step_source` is just
    for display (it does not change what is built).

    `overhead_us` (explicit override, the overhead that was in effect when
    `step_us` was tagged - see cli._read_tx_meta) wins over the calibrated
    overhead for `preset_key` for the firmware_step below. It MUST pair with
    the tagged step: the step is raw + that overhead, so subtracting the SAME
    overhead back out reconstructs the raw argument the capture used (see
    below). Falling back to the live overhead here is what let a later
    overhead change in Settings skew the TX timing of every previously-tagged
    .sub.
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

    # Unlike frequency, the preset/modulation has no override - a .sub whose Preset: line this
    # tool does not recognise (a Flipper preset it has no entry for in presets.py, a custom one,
    # or a missing line) silently falls back to cfg.preset below, which may be the wrong
    # modulation entirely. Warn instead of transmitting on a guessed modulation.
    preset_key = presets.preset_for_sub(preset_name)
    if preset_key is None:
        warnings.append(
            (f"The .sub file's preset ({preset_name!r}) is not one this tool recognises"
             if preset_name else "The .sub file has no Preset: line")
            + f" - falling back to the settings preset ({cfg.preset}), which may be the wrong modulation."
        )
        preset_key = cfg.preset

    # `step` is the EFFECTIVE us/bit (same meaning as a tagged capture's own step: raw rxraw
    # argument + overhead) - that is the right divisor for turning real pulse durations back
    # into a bit count, because that is exactly how they were built from the capture in the
    # first place (see cli.py's save flow: runs_to_pulses(frame, effective_step)).
    #
    # The firmware's playraw loop (digitalWrite(gdo0, bitRead(...)); delayMicroseconds(raw_arg))
    # is the same shape as rxraw/recraw's (bitWrite(..., digitalRead(gdo0)); delayMicroseconds(
    # raw_arg)) - same delayMicroseconds(raw_arg) call either way - so it is assumed to add
    # about the same overhead already calibrated for rxraw on this preset (not independently
    # calibrated - see README). Sending `step` itself as the raw argument would have the
    # firmware add that overhead AGAIN on top of the one already folded into `step`, stretching
    # every bit; subtracting it back out here cancels that, the same way it would cancel if you
    # replayed a raw buffer with rxraw's own raw argument (same bit count, same real overhead on
    # both ends) instead of going through a .sub's effective, overhead-inclusive durations.
    #
    # preset_key (not cfg.preset) both here and for the fallback overhead below: this
    # transmission tunes to preset_key (see configure_tx call in transmit()), and overhead is
    # mostly the CC1101's own demodulator group delay for that preset's deviation/RXBW, not a
    # firmware constant - using cfg.preset's calibration here would be wrong whenever the .sub's
    # own preset differs from whatever happens to be selected in Settings right now.
    step = (float(step_us) if step_us is not None
            else float(cfg.step_for(preset_key)) + cfg.overhead_for(preset_key))
    # The overhead to subtract must be the one `step` was built with, not whatever is in
    # Settings now: `step` = raw + overhead_at_tag_time, so `step - overhead_at_tag_time`
    # gives back exactly the raw argument the capture used, and the firmware re-adds its own
    # (physically identical) overhead on playback - reproducing the capture timing without
    # ever needing to know that overhead's true value (it cancels). A tagged .sub carries
    # that overhead (overhead_us here); only an untagged/old-format .sub falls back to the
    # live calibrated overhead for preset_key, which is the pre-fix behaviour.
    overhead = float(overhead_us) if overhead_us is not None else cfg.overhead_for(preset_key)
    # cfg.tx_overhead_trim_us stays LIVE on purpose (not frozen into the tag): it is the
    # user's manual "nudge until the replay sounds right" TX correction, so a later change
    # must apply to every file, unlike the per-capture overhead above.
    # The firmware parses playraw's argument with atoi() (whole microseconds), so round
    # to int here and build the bitstream against the actual effective step that integer
    # will produce (firmware_step + overhead + tx_trim) instead of letting atoi() silently
    # truncate a float while the bits were built for the un-truncated value.
    tx_trim = float(getattr(cfg, "tx_overhead_trim_us", 0.0))
    firmware_step = max(1, int(round(step - overhead - tx_trim)))
    actual_step = float(firmware_step) + overhead + tx_trim
    bits = parse.pulses_to_bits(pulses, actual_step)
    tx_bytes = parse.build_tx_bytes(bits, filler_bytes=1)
    # playraw plays back the SAME fixed-size bigrecordingbuffer[] the firmware uses for
    # rxraw/recraw (RECORDINGBUFFERSIZE, cfg.buffer_bytes) - addraw happily uploads more
    # bytes than that, but the firmware's playraw loop only iterates over the first
    # buffer_bytes of them, silently dropping the rest. A finer step needs more bytes for
    # the same real duration, so this is easy to hit without the step itself looking wrong -
    # warn here instead of letting the transmission come out truncated and too fast.
    buffer_bytes = int(getattr(cfg, "buffer_bytes", 1024))
    if len(tx_bytes) > buffer_bytes:
        warnings.append(
            f"This transmission needs {len(tx_bytes)} bytes, more than the firmware's "
            f"RECORDINGBUFFERSIZE ({buffer_bytes}) - playraw will only send the first "
            f"{buffer_bytes} and cut the rest off. Use a coarser step (larger rxraw "
            "step/effective step) or raise buffer_bytes in Settings to match your "
            "firmware's actual #define."
        )
    chunks = parse.bytes_to_addraw_chunks(tx_bytes, cfg.addraw_max_bytes)
    return TxPlan(
        freq_hz=freq_hz,
        preset_name=preset_name,
        preset_key=preset_key,
        pulses=len(pulses),
        bits=len(bits),
        duration_us=sum(duration for _, duration in pulses),
        chunks=chunks,
        file_freq_hz=file_freq_hz,
        freq_source=source,
        warnings=warnings,
        step_us=actual_step,
        step_source=step_source if step_us is not None else "settings",
        firmware_step_us=float(firmware_step),
    )


def transmit(radio, cfg, sub_text: str, freq_mhz: Optional[float] = None,
             plan: Optional[TxPlan] = None, use_file_freq: bool = True,
             step_us: Optional[float] = None, on_progress=None,
             fast: bool = False, skip_configure: bool = False) -> TxPlan:
    """Upload the plan and fire it once with playraw.

    `freq_mhz` overrides the frequency used for the transmission; by default
    the frequency from the .sub file is used. Same for `step_us` and
    `cfg.effective_step_us` - see `tx_plan`.

    `fast=True` trims serial `idle` waits for Live Read push-to-talk switching;
    `skip_configure=True` skips `setmodulation`/`setdeviation`/`setrxbw` when
    the caller knows the CC1101 is already tuned to `plan.preset_key`.
    """
    if plan is None:
        plan = tx_plan(sub_text, cfg, freq_mhz, use_file_freq=use_file_freq, step_us=step_us)

    cfg_idle = 0.08 if fast else 0.15
    flush_idle = 0.10 if fast else 0.15
    chunk_idle = 0.10
    play_idle = min(1.0, max(0.25, plan.duration_ms / 1000.0 + 0.25)) if fast else 1.0

    if not skip_configure:
        capture.configure_rx(radio, plan.freq_mhz, plan.preset_key, idle=cfg_idle)
    # addraw/playraw share the firmware's one fixed-size buffer with rxraw/
    # recraw (see capture.py's module docstring) - without clearing it first,
    # leftover bytes from a previous addraw/playraw can still be in there and
    # get sent along with (or instead of) this upload, audible as extra/wrong
    # transmissions.
    radio.cmd("flush", idle=flush_idle)

    total = len(plan.chunks)
    for index, chunk in enumerate(plan.chunks, 1):
        answer = radio.cmd(f"addraw {chunk}", idle=chunk_idle, timeout=2.0)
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
        try:
            set_mhz(plan.freq_mhz, idle=cfg_idle)
        except TypeError:
            set_mhz(plan.freq_mhz)

    # plan.firmware_step_us (not plan.step_us): the integer raw argument, with the assumed
    # TX overhead already subtracted out so the firmware does not add it a second time.
    # cc1101-tool's playraw always replays the full 1023-byte buffer and prints
    # "Replaying RAW data complete." when done - waiting for "complete" in fast mode
    # returns the instant TX finishes without cutting off mid-transmission.
    fw_arg = max(1, int(round(plan.firmware_step_us)))
    wait_marker = getattr(radio, "cmd_until_marker", None)
    if fast and callable(wait_marker):
        answer = wait_marker(f"playraw {fw_arg}", "complete", timeout=10.0)
    else:
        answer = radio.cmd(f"playraw {fw_arg}", idle=play_idle, timeout=10.0)
    low = answer.lower()
    if "error" in low or "unknown" in low:
        raise RuntimeError(
            "Firmware rejected playraw: "
            + (answer.strip().splitlines()[-1] if answer.strip() else "no answer")
        )
    return plan
