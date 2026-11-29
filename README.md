# CATSUB

Translation layer between **CC1101 + Arduino** (firmware [cc1101-tool](https://github.com/mcore1976/cc1101-tool), Arduino Nano build) and the **KAT** tool, via Flipper `.sub` files.

It changes neither KAT nor the firmware. Everything goes through files: a captured signal is saved as `.sub` and you open it in KAT with `:load`; conversely a `.sub` from KAT can be replayed over the CC1101. Runs on a PC and in Termux on a phone.

## What it does

- **Capture over `rxraw` (time window)**: no trigger, no race with your finger. A countdown tells you exactly when the recording starts, the firmware samples the air for a fixed time, then every frame found is listed with its length and sample count so you can see what you are choosing from.
- **Save that never loses a capture**: the raw dump is written to `work_dir` first, then a menu asks which frame to convert. A bad window, a fob pressed too late or a wrong preset leads back to the menu (convert another frame / show the dump / capture again / discard) instead of throwing the capture away.
- **Replay**: `.sub` -> bits -> `addraw`/`playraw` (OOK and 2-FSK), with the transmit frequency shown and chosen explicitly.
- **Next rolling code via KAT**: calls `kat --decode` (shows what the signal is; nothing decoded means nothing to roll) and `kat --emit-next`, then replays the result. The finished KAT binary does the thinking - none of its logic is reimplemented.
- **Embedded-import**: a `showraw` hex dump from a text file -> `.sub`, same frame chooser, no hardware needed.
- **Resolution calibration**: measures the firmware overhead from one capture KAT can decode.
- **Adaptive tuning**: after a capture it tells you whether to make the step finer or coarser.

## What was fixed in 0.2

**1. "It never tells me when to press the fob."**
The capture used to start the moment the progress box appeared, while you were
still reading it. Now the UI owns the timing:

```
== Get ready ==
   Press and hold the fob button down for the WHOLE window.
   After you press OK a 3 s countdown starts. Start pressing when it says GO.

   PRESS AND HOLD THE FOB BUTTON NOW  in  2.4s   [####----------------]
   PRESS AND HOLD THE FOB BUTTON NOW  in  0.1s   [##################--]
   RECORDING   5.6s left  [-------------------#]
```

`rxraw` is written at the exact moment the countdown hits zero (`ui.progress`
fires `on_lead_end`, which starts the worker thread, which writes the command),
and the bar switches to "RECORDING" only then. Calibration uses the same flow.
The countdown length is `press_lead_s` in Settings.

**2. "Replay goes out on 426 MHz instead of 433.92 MHz."**
Three causes, all in this layer, all fixed:

- `setmhz` was sent **first**, before `setmodulation` / `setdeviation` /
  `setrxbw`. Those commands reload the CC1101 configuration in the sketch and
  take the FREQ registers with them, so the carrier ended up wherever the
  firmware's own default was. `setmhz` is now applied **last**, and re-applied
  once more immediately before `playraw`.
- the frequency argument was formatted with `f"{mhz:g}"`, which can emit
  `4.3392e+02`; it is now always a plain decimal (`433.92`).
- the `Frequency:` line of the `.sub` was trusted verbatim. It is now
  normalised by magnitude (Hz / kHz / MHz) and, if the file and the settings
  disagree, Replay asks which carrier you actually want:

```
== Transmit frequency ==
   The .sub file says 426 MHz.
   The settings say 433.92 MHz.
 * 1) Use 433.92 MHz (settings)
   2) Use 426 MHz (from the .sub file)
   3) Other frequency...
```

After transmitting it asks the firmware for its own idea of the frequency
(`getmhz`/`getfreq`) and prints it, so a sketch that does not understand a
decimal point shows up immediately instead of as a mystery carrier.

**3. "Show me every frame that was found, not just a suggestion."**
After `rxraw` the whole catalogue is listed - and it is the same list the frame
chooser uses:

```
Frames found: 17
   1) 266 runs, 2331 samples (~166.4 ms), shortest run 1 sample
   2) 269 runs, 2385 samples (~170.3 ms), shortest run 1 sample  <- most frequent length (likely a pure repetition)
   3) 319 runs, 3664 samples (~261.6 ms), shortest run 1 sample
   4) 255 runs, 2385 samples (~170.3 ms), shortest run 1 sample  <- most frequent length (likely a pure repetition)
   ...
  17) 61 runs, 435 samples (~31.1 ms), shortest run 1 sample
```

The marker follows the most frequent frame length (a clean repetition), which
is what the suggested frame is picked from. Frames made of a single run are
noise blips: they are listed but never suggested. Noise spikes are removed
before the numbers are computed, so the "shortest run is 1 sample" warning only
appears when the resolution really is too coarse.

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

- `port` - e.g. `/dev/ttyUSB0` (Termux/Linux), `COM3` (Windows).
- `buffer_bytes` - from your `#define RECORDINGBUFFERSIZE` (Nano: 1024 -> 8192 samples).
- `overhead_us` - **measure** it via menu -> Calibrate (it is only a placeholder).
- `rxraw_step_us` / `playraw_step_us` - resolution; smaller = finer.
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
- **Transmitting is real RF** - only use it where you are allowed to.
