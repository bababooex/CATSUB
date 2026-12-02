# CATSUB

Translation layer between **CC1101 + Arduino** (firmware [cc1101-tool](https://github.com/mcore1976/cc1101-tool), Arduino Nano build) and the [KAT](https://github.com/KaraZajac/KAT) tool, via Flipper `.sub` files.

It changes neither KAT nor the firmware. Everything goes through files: a captured signal is saved as `.sub` and you open it in KAT with `:load`.

**Decode-only for now.** Transmitting (`Replay .sub`, `kat --emit-next`) is taken out of
the menu until `playraw`'s own timing is calibrated the same way the receive side
(`rxraw`/`recraw`) already is - a replayed `.sub` currently comes out with scattered, wrong
pulse widths that KAT cannot decode back. The code (`replay.py`, `parse.pulses_to_tx_bytes`,
`katcli.emit_next`) is still there and still works on its own, it is just not wired into the
menu. See **Limits** below.

## What it does

- **Capture over `rxraw` (time window)**: no trigger, no race with your finger. A countdown tells you exactly when the recording starts, the firmware samples the air for a fixed time, then every frame found is listed with its length and sample count so you can see what you are choosing from.
- **Capture over `recraw` (single trigger)**: a fixed-length buffer capture, with a host-side retry when a result looks like a false trigger rather than a real press. Its buffer is fixed-size, so a fine step directly shortens how long one capture can span - `rxraw` has no such ceiling.
- **Save that never loses a capture**: the raw dump is written to `work_dir` first, then a menu asks which frame to convert. A bad window, a fob pressed too late or a wrong preset leads back to the menu (convert another frame / show the dump / capture again / discard) instead of throwing the capture away.
- **Decode via KAT**: calls `kat --decode` and shows what the signal is.
- **Embedded-import**: a `showraw` hex dump from a text file -> `.sub`, same frame chooser, no hardware needed.
- **Resolution calibration**: measures the firmware's sampling overhead from one capture KAT can decode, with an optional cross-check against a second (te_long) reference value so a bad estimate on one anchor does not get saved silently.
- **Adaptive tuning**: after a capture it tells you whether to make the step finer or coarser.

## UI

One API (`ui.py`), three interchangeable backends picked at runtime:

| Backend | When | Look |
|---|---|---|
| `whiptail` (or `dialog`) | installed on the system | real full-screen dialog boxes |
| `curses` | no whiptail, Python has curses (Linux/Termux) | arrow-key menus, countdown and progress bar in the terminal |
| `plain` | piped stdin, no TTY, `CATSUB_UI=plain` | numbered prompts (scriptable) |

Force one with `CATSUB_UI=whiptail|curses|plain`; otherwise the best available is detected. Termux usually has no whiptail, so `pkg install dialog` upgrades the look, but curses works out of the box.

## Layout

| File | What it does | HW |
|---|---|---|
| `parse.py` | pure functions (hex<->pulses<->sub<->bits), frame catalogue, calibration | no |
| `presets.py` | presets and frequencies matching KAT | no |
| `config.py` | constants + `catsub.json` persistence | no |
| `ui.py` | menu / input / msgbox / textbox / countdown / progress layer | no |
| `serialio.py` | serial link (pyserial, lazy import) | yes |
| `capture.py` | capture over `rxraw` / `recraw` | yes |
| `replay.py` | replay (not wired into the menu - see "Decode-only" above) | yes |
| `katcli.py` | calls the KAT binary (`--decode`; `--emit-next` unused for now) | no* |
| `cli.py` | the application itself (menu actions) | - |
| `analyze_capture.py` | offline analysis of a hex dump | no |
| `tests/test_parse.py` | offline tests of the core and of the save flow | no |

## Running

```bash
bash run.sh
```

or from inside `catsub2/`:

```bash
python cli.py
```

Capture/replay needs `pip install pyserial`. The core and the tests run without it.

## Offline tests (no Arduino)

```bash
python tests/test_parse.py
```

## What to tune on your hardware

Everything lives in `config.py` (or menu -> Settings):

- `port` - e.g. `/dev/ttyUSB0` (Termux/Linux), `COM3` (Windows).
- `buffer_bytes` - from your `#define RECORDINGBUFFERSIZE` (Nano: 1024 -> 8192 samples).
- `overhead_us` - **measure** it via menu -> Calibrate (it is only a placeholder).
- `rxraw_step_us` - resolution; smaller = finer. (`playraw_step_us` exists but is
  unused while transmitting is disabled - see "Decode-only" above.)
- `min_gap_samples` - a LOW run this long separates two transmissions. Lower it
  if one press produces several frames, raise it if two presses are glued into
  one frame.
- `press_lead_s` - length of the "press now" countdown (3 s is comfortable).
- `kat_path` - `kat` (on PATH) or the path to a build (`target/release/kat`); needed for the KAT menu entry.
- `work_dir` - where `.sub` and `.hex` files are written.

\* `katcli.py` needs no hardware itself, it just runs the external `kat` binary.

## Limits (honestly)

- **Resolution** = `rxraw_step_us + overhead`. Coarse OOK fobs (pulses >= ~300 us) are fine. Fast FSK auto-fobs (half-bit ~13-65 us, e.g. Kia V3-V7, Ford V1, Honda) are borderline - you have to measure; they may not decode.
- **Recording length**: 8192 samples. At a fine step that is ~120 ms - enough for one frame, not for a long sequence.
- **Frequency**: only CC1101 bands (300-348 / 387-464 / 779-928 MHz). 195 and 372.4 MHz from KAT's table are not supported by the CC1101.
- **Transmit (`Replay .sub`, `kat --emit-next`) is disabled for now**: `playraw`'s own
  timing has never been calibrated the way `rxraw`/`recraw` have been (its bit-bang loop
  is `digitalWrite` + `delayMicroseconds`, not `digitalRead` + `bitWrite` - its overhead
  is not necessarily the same number), and a replayed `.sub` currently comes out with
  scattered pulse widths KAT cannot decode. The code is still there, just not reachable
  from the menu, until that gets its own calibration pass. Transmitting is real RF in any
  case - only use it where you are allowed to.

## TO DO
- **Send next rolling code / replay static code**: Because Kara Zajac, author of the [KAT](https://github.com/KaraZajac/KAT) tool, added --emit-next button option, I will try to finish TX part next, to make it complete translation layer between KAT and CC1101 tool, atleast in script, manual version with option menu, like it is now.
  
