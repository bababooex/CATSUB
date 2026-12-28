# **CATSUB**

Translation layer between **CC1101 + Arduino** (firmware [cc1101-tool](https://github.com/mcore1976/cc1101-tool), Arduino Nano build) and the **[KAT](https://github.com/KaraZajac/KAT)** tool, via Flipper `.sub` files. Built to never change either KAT or the firmware - everything goes through `.sub` files, which KAT/flipper can load (`:load`) or this tool can decode/replay directly. Runs on a PC and in Termux on a phone, making it very small RF analysis tool!. I made it mainly to allow subghz analysis with cheap (around 6–15 USD) hardware, but is not alternative to much more sensitive and configurable devices, like Hack-RF.

---
> [!WARNING]
> Test this software on systems and vehicles you own or have explicit, written permission to test. Capturing, decoding, or transmitting keyfob and vehicle-access signals without authorization may be illegal in your jurisdiction (e.g. computer misuse, unauthorized access, or radio regulations). You are solely responsible for ensuring your use complies with all applicable laws. The authors and contributors assume no liability for misuse or damage arising from use of this software.
---

## Images
Although visuals look pretty old school, it seems better than working in command line directly and it is enough for this purpose.

<table>
  <tr>
    <td rowspan="2" align="center" valign="middle">
      <img src="images/live_read.jpg" width="240" alt="Live Read in Termux"><br>
      <sub>Live Read &amp; decode running directly in Termux</sub>
    </td>
    <td align="center" valign="middle">
      <img src="images/hondav1.png" width="420" alt="Honda V1 decode"><br>
      <sub>Decoded two Honda V1 frames (rxraw / recraw)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" valign="middle">
      <img src="images/kiav0.png" width="420" alt="Kia V0 emit-next"><br>
      <sub>Option to emulate next code for Kia V0</sub>
    </td>
  </tr>
</table>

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

Quick-start CLI flags (great for Termux):
- `bash run.sh --quick` (or `-q`) - auto-connects the Termux USB bridge (reuses a running one, remembers your USB-UART chip), runs loop-rate calibration for ASK & FSK (`7 s` default, `--cal-sec=N` to change), jumps straight into **Live Read**, and exits when you press `q`.
- `bash run.sh --live` - auto-connects the Termux USB bridge and jumps straight into **Live Read** without re-calibrating (exits on `q`).
- Optional: `--chip=cp210x|ch340|ft232r`, `--cal-sec=7`, `--no-cal`, `--help`.

## Running on Android (Termux)

Termux (no root) cannot open `/dev/ttyUSB0` or the raw USB device directly - only
[`termux-usb`](https://wiki.termux.com/wiki/Termux:API) (part of `termux-api`) can,
via Android's own USB permission dialog. `termux_usb_bridge.py` (in this repo) bridges
a CH340, CP210x or FT232R USB-UART chip into a TCP socket on localhost using that, so CATSUB
can talk to it like any other serial port, no root needed.

### 1. Install prerequisites

```bash
pkg install python termux-api libusb
pip install pyserial
```

Also install the **Termux:API** app (same source as Termux itself - both from
F-Droid, or both from GitHub releases; mixing sources breaks `termux-usb`, see
below) and grant it permission when asked.

### 2. Start the bridge

In CATSUB's **Settings -> Port**, pick **"Auto-detect USB + start bridge (Termux)"**.
It runs `termux-usb -l`, lets you pick the device (if there's more than one) and the
chip (CH340/CP210x/FT232R, last two were tested), starts `termux_usb_bridge.py` in the background, and sets `Port`
to the `socket://127.0.0.1:<port>` it reports - no manual steps needed.

If something goes wrong, the bridge logs every step to
`/data/data/com.termux/files/usr/tmp/termux_usb_bridge.log` - `tail -f` it from
another Termux session while it starts.

**Make sure `Settings -> Baud rate` matches your cc1101-tool build *before*
starting the bridge** - it's passed straight through as the real chip-to-Arduino
UART rate, not just a cosmetic value.

### 3. Build KAT with HackRF support

KAT's Cargo build links against `libhackrf`, which Termux doesn't package - without
it, the build fails at the linker step (`unable to find library -lhackrf`) and
Decode/emit-next won't work at all. Build `libhackrf` from source once, then point
Rust's linker at Termux's own library directory:

```bash
pkg install git cmake clang libusb pkg-config

git clone https://github.com/greatscottgadgets/hackrf.git
cd hackrf/host/libhackrf
mkdir build && cd build
cmake .. -DCMAKE_INSTALL_PREFIX=$PREFIX
make -j$(nproc)
make install

cd ~/KAT   # wherever you cloned KAT
export RUSTFLAGS="-L $PREFIX/lib"
export C_INCLUDE_PATH="$PREFIX/include"
export PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig"
cargo build --release
```

The resulting binary ends up at `~/KAT/target/release/kat` - in CATSUB's
**Settings -> KAT binary**, the "Termux build" quick-pick already points there.

## User menu
Get to know menu and settings first, so you don´t get confused and lost in them.
| Menu option | Purpose |
|---|---|
| 0. Live Read | Continuous `rxraw` monitor with live KAT decoding, SDR-style activity waterfall, frequency hopping, and "push-to-talk style" `TX next` |
| 1. Capture (rxraw) -> .sub | Timed `rxraw` capture window on set modulation and frequency, not limited by buffer size |
| 2. Capture (recraw, single trigger) -> .sub | Single trigger mode, good for short bursts and slow protocols |
| 3. Import hex dump -> .sub | Tries to convert existing hex dump from cc1101-tool, needs step, what was used for capture |
| 4. Replay .sub | Replays .sub files exactly as they were saved (uses json config file with exact capture data, otherwise from settings) |
| 5. Calibrate timing | Timing calibration (two SDR-free auto modes + manual TE), stored separately for ASK and FSK |
| 6. Decode with KAT | Allows to decode saved .sub files with KAT, needs path to KAT binary to work |
| 7. Settings | Global converter settings, more info below |
| 8. Quit | Same as cancel, exits program |

### Settings
- Port - allows to set device path / important for android, running in termux (android guide)
- Baud rate - this needs to match baud rate of cc1101-tool, higher speeds are recommended (for me, with 8 MHz external crystal 250000 baud is optimal)
- Frequency - global frequency configuration, makes this default selected before receiving, can be changed before rx too
- Preset - global preset (modulation) configuration, makes this default selected before receiving, can be changed before rx too
- rxraw step - sets sampling step, differs by modulation (ASK/FSK)
- firmware overhead - trimmed value for your board, calibrated via Calibrate timing, differs by modulation (ASK/FSK)
- TX overhead trim - global recalibration of replay speed, usually does not need change, leave at 0
- Buffer - size for recraw buffer, default for arduino nano
- Frame gap - selects gap between frames, leave also at default, only required for more precision
- Press countdown - cli countdown before capturing starts, applies to recraw and rxraw
- KAT binary - sets path to KAT binary, for decoding and emulating signals
- Work directory - sets data save directory, leave at default
- Denoise before export - turns on denoiser, this basically merges lone us pulses together
- Denoise threshold - sets the merging, rxraw step * N samples
- UI backend - tool displaying option, fixes some bugs on android (plain is recommended, atleast based on my testing)
- Back - go back to menu

## How to use the tool?

### 1. First run

Open **Settings** and set at least:
- `Baud rate` to match your cc1101-tool build.
- `Frequency` to the fobs frequency (usually 433.92 MHz in EU).
- `Preset` to the modulation your fob uses - ASK (`OOK650`/`OOK270`/`OOK101`) or FSK
  (`FM476`/`FM238`/`FM12K`). Not sure which? Pick a guess, calibration (next step)
  will tell you if it's off.
- `KAT binary` if you want to Decode / emit-next (of course this is recommended :-))

### 2. Calibrate timing

I highly recommend calibration first, if you plan to capture automotive protocols.
Otherwise, you may never get a successful decode at all. For slower static
protocols, like Princeton etc., calibration is not needed. Both `rxraw step` and
`firmware overhead` are stored **separately for ASK and FSK**, so switching between
presets of the same modulation (e.g. `OOK270` <-> `OOK650` or `FM476` <-> `FM238`)
does not require recalibrating.

Default configuration is 0 overhead and 50 us step for both ASK and FSK.

**Calibrate timing** offers three modes (no HackRF/RTL-SDR required):
1. **Auto: Measure firmware loop rate (no fob / no SDR, simplest)** - streams `rxraw` for a
   few seconds in silence, measures your board's real sampling period from the host
   clock (automatically separating UART dump pauses), and checks UART utilization.
   Great as a quick first step and hardware sanity check.
2. **Auto: Calibrate with KAT decode sweep (recommended)** - uses any fob that KAT
   already decodes (no need to know TE in us). Sweeps the timing scale to find the
   exact `[min, max]` window where `kat --decode` succeeds and centers your overhead
   right in the middle of the decoder's tolerance.
3. **Manual: Calibrate with known pulse length (TE)** - fallback for advanced tuning
   or protocols KAT does not decode yet. Enter the real TE of the signal you're
   calibrating against if you know it (a protocol's documented TE is not always the
   same as what a specific fob actually transmits).

### 3. Live Read (recommended daily workflow)

**Live Read** streams `rxraw` continuously, extracts frames on the fly, decodes them
in a background thread with KAT, and shows a top-to-bottom SDR-style signal activity
waterfall that adapts to your terminal size (works cleanly in Termux even with the
on-screen keyboard open). On FSK presets, a built-in **soft FM squelch** filters out
continuous thermal hiss automatically and makes captures more consistent.

Live hotkeys:
- `Up`/`Down` (or `j`/`k`) - select a captured frame (auto-follows the latest decoded frame).
- `Enter` / `t` - push-to-talk style **TX next** (`kat --emit-next` runs while RX stays live, then switches briefly to TX and back to RX; automatically falls back to raw **TX replay** if KAT cannot handle/emulate the signal).
- `b` - cycle the TX button on the fly (`same` / `lock` / `unlock` / `trunk` / `panic`).
- `e` - open the full **Decode & Next** actions menu for the selected frame (custom button, steps ahead, keep/discard).
- `f` / `p` - cycle frequency / preset (`ASK` and `FSK` calibrations, squelch, and window switch automatically).
- `+` / `-` - tune soft squelch live, stored separately and persisted to `catsub.json` for `ASK` (default `OFF`, optional for noisy OOK environments) and `FSK` (default `3.0`); `0` resets & saves squelch & window to defaults.
- `m` - cycle max capture window length (`1–5 s`, default `2 s`), stored separately and persisted to `catsub.json` for `ASK` and `FSK`.
- `h` - cycle hopping mode: `OFF` -> **Freq hop** (`433.92 <-> 868.35 MHz`) -> **Mod hop** (`ASK <-> FSK` on the current frequency, e.g. `OOK650 <-> FM476`); auto-pauses when a signal arrives. Of course, because of frequency limitations of cc1101 modules, modulation hop makes more sense to use.
- `s` / `c` / `d` / `w` / `q` - save selected frame as `.sub` + `.meta`, clear screen/history, toggle denoise, toggle waterfall, quit.

### 4. Manual capture, decode & replay

- **Capture (rxraw)** for timed one-off captures (best for fast FSK or inspecting all frames in a window). **Capture (recraw)** only for slower/ASK fobs where a single clean trigger is enough (see Limitations for why FSK + recraw is a bad combo).
- **Decode with KAT** decodes any saved `.sub` and lets you generate and send the next rolling code (`--emit-next`).
- **Replay .sub** picks any saved `.sub` (original capture or a generated next-code file) and sends it over the same CC1101 - frequency, preset and timing all come from the file itself, not from whatever is currently in Settings, so replaying an old capture is safe even after reconfiguring for a different fob.

## Limitations and known bugs

- **Resolution** = rxraw step + overhead. Some ASK/FSK auto-fobs use custom presets (Datsun-Lada, Ford_V1) and are harder to capture - you can try to calibrate against them, but they will probably not decode properly. It is also because their timing speed is often in lower hundreds of uS. This tool is not perfect, it is not replacement of some other supported devices by KAT. For this purpose, use Hack-RF instead. Maybe adding more presets would help this?
- **`recraw` is not recommended on fast FSK presets**, due to thermal noise, calibration and buffer size. On ASK, GDO0 (the pin it triggers on) rests low without a carrier, so noise rarely trips it. On FSK, GDO0 is an FM discriminator's output with no quiet idle state - it can toggle on thermal noise alone, the same way FM radio hisses between stations - so recraw's trigger can fire before the fob is even pressed. `rxraw` (and **Live Read** with its FSK soft squelch, tunable via `+`/`-`) works much better there.
- **Half-duplex & `rxraw` block gaps**: because `cc1101-tool` samples 1024 B blocks (~480 ms) and then pauses ~150 ms to print hex over UART, a very short single press can occasionally land on a block boundary; holding the button slightly longer (~0.5 s) makes single-press decodes in Live Read much more reliable (not recommended for long range short signal capture).
- **Recording length**: 8192 samples (arduino nano). At a fine step that is ~120 ms - enough for one frame, not for a long sequence.
- **Frequency**: only CC1101 bands (300-348 / 387-464 / 779-928 MHz).
- ~~**Capturing for the first time**: sometimes gets stuck on 11 samples for some reason, so discarding capture is the only option, needs fixing.~~ fixed (strict hex-line filtering + boot banner drain)

## TO DO

- Fix some ui issues and make it more understandable in some parts
- Add ability to use decryption, like hitag2 for fiat etc.
- ~~Autocalibration (in testing), make this as easy to calibrate as possible~~ implemented (loop-rate measurement + KAT decode sweep, no SDR needed)
- ~~Experimental Live Read mode (continuous `rxraw` monitoring with live KAT decoding and quick frequency/preset switching)~~ implemented as **Live Read** (with top-to-bottom waterfall, frequency hopping, and push-to-talk TX next)
- ~~Test on android with otg cable to make this device as small as possible!~~ works now via Termux + `termux_usb_bridge.py`, see "Running on Android (Termux)" above

## Thanks

- [Kara Zajac (.kara)](https://github.com/KaraZajac) for [KAT](https://github.com/KaraZajac/KAT), the protocol analysis this tool exists to feed.
- [mcore1976](https://github.com/mcore1976) for [cc1101-tool](https://github.com/mcore1976/cc1101-tool), the firmware this tool talks to.
## PS

- Claude often calls this tool as catsub2, ignore it if you are tinkering with the code, I had few test versions...
## License

[MIT](LICENSE).
