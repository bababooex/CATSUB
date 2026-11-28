# CATSUB

Translation layer between **CC1101 + Arduino** (firmware [cc1101-tool](https://github.com/mcore1976/cc1101-tool), Arduino Nano build) and the **KAT** tool, via Flipper `.sub` files.

It changes neither KAT nor the firmware. Everything goes through files: a captured signal is saved as `.sub` and you open it in KAT with `:load`; conversely a `.sub` from KAT can be replayed over the CC1101. Runs on a PC and in Termux on a phone.

## What it does

- **Capture over `rxraw` (time window)**: no trigger, no race with your finger. The firmware samples the air for a fixed time, then the most common frame length (most likely the clean one, not the one cut off by the buffer) is picked from the repeats - see `parse.split_frames`.
- **Save that never loses a capture**: the raw dump is written to `work_dir` first, then a menu asks which frame to convert. A bad window, a fob pressed too late or a wrong preset leads back to the menu (convert another frame / show the dump / capture again / discard) instead of throwing the capture away.
- **Replay**: `.sub` -> bits -> `addraw`/`playraw` (OOK and 2-FSK).
- **Next rolling code via KAT**: calls `kat --decode` (shows what the signal is; nothing decoded means nothing to roll) and `kat --emit-next`, then replays the result. The finished KAT binary does the thinking - none of its logic is reimplemented.
- **Embedded-import**: a `showraw` hex dump from a text file -> `.sub`, same frame chooser, no hardware needed.
- **Resolution calibration**: measures the firmware overhead from one capture KAT can decode.
- **Adaptive tuning**: after a capture it tells you whether to make the step finer or coarser.

## UI

One API (`ui.py`), three interchangeable backends picked at runtime:

| Backend | When | Look |
|---|---|---|
| `whiptail` (or `dialog`) | installed on the system | real full-screen dialog boxes |
| `curses` | no whiptail, Python has curses (Linux/Termux) | arrow-key menus in the terminal |
| `plain` | piped stdin, no TTY, `CATSUB_UI=plain` | numbered prompts (scriptable) |

Force one with `CATSUB_UI=whiptail|curses|plain`; otherwise the best available is detected. Termux usually has no whiptail, so `pkg install dialog` upgrades the look, but curses works out of the box.

## Layout

| File | What it does | HW |
|---|---|---|
| `parse.py` | pure functions (hex<->pulses<->sub<->bits), calibration | no |
| `presets.py` | presets and frequencies matching KAT | no |
| `config.py` | constants + `catsub.json` persistence | no |
| `ui.py` | menu / input / msgbox / textbox / progress layer | no |
| `serialio.py` | serial link (pyserial, lazy import) | yes |
| `capture.py` | capture over `rxraw` | yes |
| `replay.py` | replay (the plan is pure/offline) | yes |
| `katcli.py` | calls the KAT binary (`--decode`, `--emit-next`) | no* |
| `cli.py` | the application itself (menu actions) | - |
| `analyze_capture.py` | offline analysis of a hex dump | no |
| `tests/test_parse.py` | offline tests of the core and of the save flow | no |

## Running

```bash
bash run.sh
```

or from the repository root:

```bash
python -m catsub.cli
```

Capture/replay needs `pip install pyserial`. The core and the tests run without it.

## Offline tests (no Arduino)

```bash
python tests/test_parse.py
```

## What to tune on your hardware

Everything lives in `config.py` (or menu -> Settings):

- `serial_port` - e.g. `/dev/ttyUSB0` (Termux/Linux), `COM3` (Windows).
- `buffer_bytes` - from your `#define RECORDINGBUFFERSIZE` (Nano: 1024 -> 8192 samples).
- `overhead_us` - **measure** it via menu -> Calibrate (10 us is only a placeholder).
- `rxraw_step_us` / `playraw_step_us` - resolution; smaller = finer.
- `kat_path` - `kat` (on PATH) or the path to a build (`target/release/kat`); needed for the KAT menu entry.
- `work_dir` - where `.sub` and `.hex` files are written.

\* `katcli.py` needs no hardware itself, it just runs the external `kat` binary.

## Limits (honestly)

- **Resolution** = `rxraw_step_us + overhead`. Coarse OOK fobs (pulses >= ~300 us) are fine. Fast FSK auto-fobs (half-bit ~13-65 us, e.g. Kia V3-V7, Ford V1, Honda) are borderline - you have to measure; they may not decode.
- **Recording length**: 8192 samples. At a fine step that is ~120 ms - enough for one frame, not for a long sequence.
- **Frequency**: only CC1101 bands (300-348 / 387-464 / 779-928 MHz). 195 and 372.4 MHz from KAT's table are not supported by the CC1101.
- **Transmitting is real RF** - only use it where you are allowed to.
