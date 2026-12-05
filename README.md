# CATSUB

Translation layer between **CC1101 + Arduino** (firmware [cc1101-tool](https://github.com/mcore1976/cc1101-tool), Arduino Nano build) and the **KAT** tool, via Flipper `.sub` files.

It changes neither KAT nor the firmware. Everything goes through files: a captured signal is saved as `.sub` and you open it in KAT with `:load`. Runs on a PC and in Termux on a phone.

**This tool's own transmit is in the menu.** `Replay .sub` (replaying a capture over this
CC1101 via `playraw`) reuses the receive-side calibration: the firmware's `playraw` loop is
the same shape as `rxraw`/`recraw`'s (same `delayMicroseconds(raw_arg)` per bit either way -
see **Limits**), so it is assumed to add about the same overhead, and that estimate is
subtracted from the step before it is sent to `playraw` (instead of sending the step as-is
and letting the firmware add its own overhead on top of one already baked in, doubling it).
In practice, whenever KAT decodes the result, the replay has matched the original - see
**Limits** below for what else is already handled (each `.sub` is tagged with its own
capture step, and the preset/frequency are read from the file with a warning if either
looks wrong, instead of silently guessing).

**`kat --emit-next` is wired in (after Decode)** - it does not go through this tool's
`playraw` at all: it writes the next rolling code as a RAW `.sub` for KAT's own,
already-calibrated radio (Flipper, HackRF, ...) to send, so it does not depend on this
tool's TX calibration. When KAT has no key/encoder for the remote (a receive-only decoder,
or an unknown manufacturer key), there is no "next" code to generate - the tool says so and
the captured `.sub` is then **replay only**: it can still be resent exactly as captured
(same code, no rolling-code advance), but the car may reject it if that exact code was
already used.

## What it does

- **Capture over `rxraw` (time window)**: no trigger, no race with your finger. A countdown tells you exactly when the recording starts, the firmware samples the air for a fixed time, then every frame found is listed with its length and sample count so you can see what you are choosing from.
- **Capture over `recraw` (single trigger)**: a fixed-length buffer capture, with a host-side retry when a result looks like a false trigger rather than a real press. Its buffer is fixed-size, so a fine step directly shortens how long one capture can span - `rxraw` has no such ceiling.
- **Save that never loses a capture**: the raw dump is written to `work_dir` first, then a menu asks which frame to convert. A bad window, a fob pressed too late or a wrong preset leads back to the menu (convert another frame / show the dump / capture again / discard) instead of throwing the capture away.
- **Decode via KAT**: calls `kat --decode` and shows what the signal is, then optionally `kat --emit-next` to write the next rolling code as a `.sub` for KAT's own radio to send.
- **Embedded-import**: a `showraw` hex dump from a text file -> `.sub`, same frame chooser, no hardware needed.
- **Resolution calibration**: measures the firmware's sampling overhead from one capture KAT can decode, with an optional cross-check against a second (te_long) reference value so a bad estimate on one anchor does not get saved silently.
- **Each `.sub` carries its own step**: a saved `.sub` is tagged (a `<name>.sub.step.json` beside it) with the step *and the overhead* it was built at, so replay uses the right resolution for that protocol - and subtracts the overhead that step was paired with - instead of whatever `effective_step_us`/`overhead_us` happen to be in Settings at replay time - see **Limits**.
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

**2. "Show me every frame that was found, not just a suggestion."**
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
| `capture.py` | capture over `rxraw` / `recraw` | yes |
| `replay.py` | replay over `playraw` (see above) | yes |
| `katcli.py` | calls the KAT binary (`--decode`, `--emit-next`) | no* |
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
- `overhead_us` / `overhead_by_preset` - **measure** it via menu -> Calibrate (it is only a
  placeholder). Calibrated **per preset** (`overhead_by_preset`, keyed by preset name): most of
  it is the CC1101's own demodulator group delay, which depends on that preset's
  deviation/RXBW, not a single firmware constant - a value measured on one preset does not
  carry over to another (ASK/FSK or otherwise). `overhead_us` is just the fallback for a preset
  that has not been calibrated yet. Works best with `rxraw_step_us` set low first (e.g. 50) and
  the overhead calibrated against that - a fine step leaves Calibrate more room to find the
  right overhead than a coarse one does. **When Calibrate asks for the known pulse length,
  give the real value for the exact fob/preset in front of you, not a protocol's documented
  TE_SHORT.** A decoder's tolerance window can be wider than the real signal (e.g. Kia V6's
  decoder tolerates ~200 us, but a real FM476 capture's actual pulse is ~172 us) - feeding the
  documented figure instead of the real one still produces a plausible-looking (not obviously
  wrong) suggestion, because the sanity check only catches a nominal that is wildly off, not
  one that is merely a bit off the real encoding. If unsure, calibrate with "No - use the
  length measured from the capture" first, or compare the capture's raw pulse histogram
  against a known-good reference `.sub` for that
  exact fob before trusting a documented TE value.
- `rxraw_step_us` / `rxraw_step_by_mod` - resolution; smaller = finer. Calibrated **per
  modulation** (`rxraw_step_by_mod`, keyed `"ASK"`/`"FSK"`): coarser than the overhead split
  above on purpose - the step is how finely the firmware times samples, which differs between
  an ASK and an FSK demodulator's output, not between two presets of the same modulation.
  `rxraw_step_us` is the fallback for a modulation that has not been calibrated yet. There is
  no separate playraw step setting: replay uses a capture's own tagged step, or else
  `effective_step_us` (the current preset's modulation step + its calibrated overhead) - see
  **Limits**.
- `min_gap_samples` - a LOW run this long separates two transmissions. Lower it
  if one press produces several frames, raise it if two presses are glued into
  one frame.
- `press_lead_s` - length of the "press now" countdown (3 s is comfortable).
- `kat_path` - `kat` (on PATH) or the path to a build (`target/release/kat`); needed for the KAT menu entry.
- `work_dir` - where `.sub` and `.hex` files are written.

\* `katcli.py` needs no hardware itself, it just runs the external `kat` binary.

## Limits (honestly)

- **Resolution** = `rxraw_step_us + overhead`. Coarse OOK fobs (pulses >= ~300 us) are fine. Fast FSK auto-fobs (half-bit ~13-65 us, e.g. Kia V3-V7, Ford V1, Honda) are borderline - you have to measure; they may not decode. Even once calibrated, their timing carries a real hardware error from the CC1101's FSK discriminator (its group delay is data-pattern dependent, unlike ASK's envelope detector) - slower FSK fobs (e.g. Kia V5) have enough margin in KAT's own decode tolerance to absorb it; faster ones may not, no matter how carefully you calibrate.
- **`recraw` is not recommended on FSK presets**, due to thermal noise and calibration. Its trigger fires on the first HIGH sample on GDO0, with no debounce. On ASK, GDO0 is an envelope detector that rests low without a carrier, so noise rarely trips it. On FSK, GDO0 is an FM discriminator's output, which has **no quiet idle state** - absent a carrier it can still toggle on thermal noise alone, the same way FM radio hisses between stations. So recraw's trigger can fire on that noise before the fob is even pressed, and the host-side retry (`capture._looks_like_signal`) cannot always tell discriminator noise from a real press. `rxraw` (the time-window capture) tends to work better for FSK presets.
- **Recording length**: 8192 samples. At a fine step that is ~120 ms - enough for one frame, not for a long sequence.
- **Frequency**: only CC1101 bands (300-348 / 387-464 / 779-928 MHz). 195 and 372.4 MHz from KAT's table are not supported by the CC1101.
- **A tagged step is a consistency fix**: a `.sub` replays at the step (and overhead) it was captured with, instead of whatever happens to be in Settings at replay time - see below for what that overhead assumption is.
- **`Replay .sub` (over `playraw`) reuses the receive-side overhead**: the firmware's `playraw` loop
  (`digitalWrite(gdo0, bitRead(...)); delayMicroseconds(raw_arg)`) is structurally the same
  shape as `rxraw`/`recraw`'s (`bitWrite(..., digitalRead(gdo0)); delayMicroseconds(raw_arg)`)
  - same `delayMicroseconds(raw_arg)` per bit either way - so `tx_plan` assumes it adds about
  the same overhead as `rxraw` and subtracts it back out of the step before sending it as
  `playraw`'s own argument (otherwise the firmware would add its overhead a second time on
  top of the one already folded into a tagged/effective step, stretching every pulse - this
  was the bug behind early scattered-timing replays). The overhead subtracted is the one
  **tagged alongside the step** when the `.sub` was captured, not the live calibrated overhead:
  the two are a pair (step = raw + overhead), so changing the overhead in Settings after a
  capture no longer silently skews that file's replay - it used to, which came out as a
  uniformly too-slow or too-fast playback. An untagged/old-format `.sub` still falls back to
  the live overhead calibrated for its own preset. In practice this has held up: whenever KAT
  decodes the replayed signal, the timing has matched the original. `kat
  --emit-next` does not depend on any of this - it hands the next code to KAT's own radio,
  not to this tool's `playraw`. Transmitting is real RF in any case - only use it where you
  are allowed to.
- **Frequency and preset/modulation come from the `.sub` file automatically**, with a
  warning (not a silent guess) when the frequency looks wrong for the CC1101 or disagrees
  with Settings, or the file's preset is not one this tool recognises.
