# **CATSUB**

Translation layer between **CC1101 + Arduino** (firmware [cc1101-tool](https://github.com/mcore1976/cc1101-tool), Arduino Nano build) and the **[KAT](https://github.com/KaraZajac/KAT)** tool, via Flipper `.sub` files. It changes neither KAT nor the firmware - everything goes through `.sub` files, which KAT can load (`:load`) or this tool can decode/replay directly. Runs on a PC and in Termux on a phone.

<!-- TODO: a screenshot or two of the menu (capture, calibrate, decode) here -->

## Requirements

**Hardware:** an Arduino Nano (or compatible) flashed with [cc1101-tool](https://github.com/mcore1976/cc1101-tool), wired to a CC1101 module per that firmware's pinout, connected over USB.

**Software:** Python 3 and [`pyserial`](https://pypi.org/project/pyserial/) (`pip install pyserial`) to actually talk to the hardware; [KAT](https://github.com/KaraZajac/KAT) (build it or grab a release) for the Decode/emit-next menu entries; `whiptail` or `dialog` for the nicest UI (optional, see below).

## Installation

```bash
git clone https://github.com/bababooex/CATSUB.git
cd CATSUB
pip install pyserial
```

Then run it with `bash run.sh` or `python cli.py`. No build step, plain Python.

## User menu
| Menu option | Purpose |
|---|---|
| 0. Capture (rxraw) -> .sub | Default rx raw mode, captures raw data on set modulation and frequency, not limited by buffer size |
| 1. Capture (recraw, single trigger) -> .sub | Single trigger mode, good for short bursts and slow protocols |
| 2. Import hex dump -> .sub | Tries to convert existing hex dump from cc1101-tool, needs step, what was used for capture |
| 3. Replay .sub | Replays .sub files exactly as they were saved (uses json config file with exact capture data, otherwise from settings) |
| 4. Calibrate timing | Timing calibration, recommended for automotive protocols, differs on ASK and FSK and per protocol |
| 5. Decode with KAT | Allows to decode saved .sub files with KAT, needs path to KAT binary to work |
| 6. Settings | Global converter settings, more info below |
| 7. Quit | Same as cancel, exits program |

### Settings
- Baud rate - this needs to match baud rate of cc1101-tool, higher speeds are recommended (for me, with 8 MHz external crystal 250000 baud is optimal)
- Frequency - global frequency configuration, makes this default selected before receiving, you can change it directly before recording too
- Preset - global preset (modulation) configuration, makes this default selected before receiving, you can change it directly before recording too
- rxraw step - sets sampling step, differs by modulation (ASK/FSK)
- firmware overhead - different trimmed value for every board, calibrated via calibration option in menu, differs by preset
- TX overhead trim - global recalibration of replay speed, usually does not need change, leave at 0
- Buffer - size for recraw buffer, default for arduino nano
- Frame gap - selects gap between frames, leave also at default, only required for more precision
- Press countdown - cli countdown before capturing starts, applies to recraw and rxraw
- KAT binary - sets path to KAT binary, for decoding and emulating signals
- Work directory - sets data save directory, leave at default
- Denoise before export - turns on denoiser, this basically merges lone us pulses together
- Denoise threshold - sets the merging, rxraw step * N samples
- Back - go back to menu

## How to use the tool?
I highly recommend calibration first, if you plan to capture automotive protocols. Otherwise, you may never get successfull decode at all. For slower static protocols, like Princeton etc. is calibration not needed. This is done separately for ASK and FSK, with overhead made for each preset.
Guide for calibration is in the tool gui directly.

## Limitations (honestly)

- **Resolution** = rxraw step + overhead. Coarse OOK fobs (pulses >= ~300 us) are fine. Fast FSK auto-fobs (half-bit ~13-65 us, e.g. Kia V3-V7, Ford V1, Honda) are borderline - you have to measure, and they may still not decode. Even once calibrated, their timing carries a real hardware error from the CC1101's FSK discriminator (its group delay is data-pattern dependent, unlike ASK's envelope detector) - slower FSK fobs (e.g. Kia V5) have enough margin in KAT's own decode tolerance to absorb it; faster ones may not, no matter how carefully you calibrate.
- **`recraw` is not recommended on fast FSK presets**, due to thermal noise and calibration. On ASK, GDO0 (the pin it triggers on) rests low without a carrier, so noise rarely trips it. On FSK, GDO0 is an FM discriminator's output with no quiet idle state - it can toggle on thermal noise alone, the same way FM radio hisses between stations - so recraw's trigger can fire before the fob is even pressed. `rxraw` tends to work better there.
- **Recording length**: 8192 samples. At a fine step that is ~120 ms - enough for one frame, not for a long sequence.
- **Frequency**: only CC1101 bands (300-348 / 387-464 / 779-928 MHz).
- **Each `.sub` carries its own step, overhead, frequency and preset** (tagged alongside it), so replay uses what the file was captured with, not whatever is currently in Settings - with a warning instead of a silent guess when a file's own frequency/preset disagrees with Settings.
- **Transmitting is real RF** - only use it against a car you own or are authorized to test, and only where you are allowed to.

## Thanks

- [Kara Zajac (.kara)](https://github.com/KaraZajac) for [KAT](https://github.com/KaraZajac/KAT), the protocol analysis this tool exists to feed.
- [mcore1976](https://github.com/mcore1976) for [cc1101-tool](https://github.com/mcore1976/cc1101-tool), the firmware this tool talks to.

## License

[MIT](LICENSE).
