"""Textové menu CATSUB (Termux-friendly).

Spuštění:
    python -m catsub.cli          (z nadřazené složky repozitáře)
    python catsub/cli.py          (funguje díky úpravě sys.path níže)
"""

from __future__ import annotations

import collections
import os
import sys
import time

# Ať jde skript spustit i přímo souborem, ne jen přes -m.
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catsub import katcli, parse, replay  # noqa: E402
from catsub.capture import capture_raw, capture_rxraw, capture_to_sub, configure_rx  # noqa: E402
from catsub.config import Config  # noqa: E402
from catsub.presets import (  # noqa: E402
    COMMON_FREQS_MHZ,
    PRESETS,
    in_cc1101_band,
)
from catsub.serialio import open_radio  # noqa: E402


# ─────────────────────────── drobné vstupní pomůcky ───────────────────────────

def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        val = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        return default
    return val or default


def ask_float(prompt: str, default: float) -> float:
    while True:
        raw = ask(prompt, str(default))
        try:
            return float(raw)
        except ValueError:
            print("  Zadej číslo.")


def ask_int(prompt: str, default: int) -> int:
    while True:
        raw = ask(prompt, str(default))
        try:
            return int(raw)
        except ValueError:
            print("  Zadej celé číslo.")


def confirm(prompt: str) -> bool:
    return ask(f"{prompt} (a/n)", "n").lower().startswith("a")


def choose(title: str, options: list) -> "int | None":
    print(title)
    for i, opt in enumerate(options, 1):
        print(f"  {i}) {opt}")
    raw = ask("Volba", "")
    if not raw.isdigit():
        return None
    idx = int(raw) - 1
    return idx if 0 <= idx < len(options) else None


def work_path(cfg: Config, name: str) -> str:
    """Cesta ve work_dir; složku vytvoří, když chybí."""
    try:
        os.makedirs(cfg.work_dir, exist_ok=True)
    except OSError:
        return name
    return os.path.join(cfg.work_dir, name)


def show_decode(cfg: Config, path: str) -> list:
    """Spustí `kat --decode` a vypíše, co signál je. Vrátí seznam dekódů
    (prázdný = nic se nedekódovalo)."""
    decodes, err = katcli.decode(cfg.kat_path, path)
    if err:
        print(f"  ! KAT: {err}")
        return []
    if not decodes:
        print("  Typ signálu: nerozpoznán (žádný protokol).")
        return []
    print("  Typ signálu:")
    for d in decodes:
        print(f"    • {d}")
    return decodes


# ─────────────────────────── jednotlivé akce ───────────────────────────

def pick_frequency(cfg: Config) -> float:
    opts = [f"{f} MHz" for f in COMMON_FREQS_MHZ] + ["jiná…"]
    idx = choose("Frekvence:", opts)
    if idx is None:
        return cfg.freq_mhz
    if idx < len(COMMON_FREQS_MHZ):
        freq = COMMON_FREQS_MHZ[idx]
    else:
        freq = ask_float("Frekvence v MHz", cfg.freq_mhz)
    if not in_cc1101_band(freq):
        print(f"  ! {freq} MHz je mimo pásma CC1101 (300–348 / 387–464 / 779–928).")
        if not confirm("  Použít přesto?"):
            return cfg.freq_mhz
    return freq


def pick_preset(cfg: Config) -> str:
    keys = list(PRESETS.keys())
    labels = [f"{k} — {PRESETS[k]['sub']}" for k in keys]
    idx = choose("Preset (modulace):", labels)
    return keys[idx] if idx is not None else cfg.preset


def do_capture(cfg: Config) -> None:
    freq = pick_frequency(cfg)
    preset = pick_preset(cfg)
    print(f"\nKrok vzorkování ~{cfg.effective_step_us:.1f} µs "
          f"(recraw {cfg.recraw_arg} + režie {cfg.overhead_us:.1f}); "
          f"max záznam ~{cfg.max_capture_ms:.0f} ms.")
    radio = open_radio(cfg.serial_port, cfg.baud)
    if radio is None:
        return
    try:
        print("Čekám na signál (zmáčkni fob)…")
        configure_rx(radio, freq, preset)
        text = capture_raw(radio, cfg)
    finally:
        radio.close()

    runs = parse.hex_to_runs(text)
    if not runs:
        print("Nic nezachyceno.")
        return
    pick_frame_and_save(cfg, runs, cfg.recraw_arg, cfg.overhead_us,
                       f"capture_{int(time.time())}.sub", raw_text=text)


def do_replay(cfg: Config) -> None:
    path = ask("Cesta k .sub souboru", "")
    if not path or not os.path.exists(path):
        print("Soubor neexistuje.")
        return
    replay_path(cfg, path)


def replay_path(cfg: Config, path: str) -> None:
    """Přehraje .sub soubor na CC1101 (po potvrzení). Sdílí ho replay i emit-next."""
    with open(path, "r", encoding="utf-8") as f:
        sub_text = f.read()

    freq_hz, key, chunks, info = replay.build_tx_plan(sub_text, cfg)
    print(f"\nK vysílání: {info['freq_mhz']:.3f} MHz, preset {key} "
          f"({PRESETS[key]['sub']}), {info['pulses']} pulzů, "
          f"{info['tx_bytes']} bajtů v {len(chunks)} dávkách.")
    if not in_cc1101_band(info["freq_mhz"]):
        print("  ! Frekvence je mimo pásma CC1101.")
    if not info["fits_buffer"]:
        print(f"  ! Nevejde se do bufferu ({info['tx_bytes']} > "
              f"{info['buffer_bytes']} B) — zvětši playraw krok.")
        return
    if info["preset_sub"] is None:
        print("  ! .sub nemá preset — použit výchozí OOK650. Zkontroluj modulaci.")

    if not confirm("VYSÍLAT? (fyzický RF přenos)"):
        print("Zrušeno.")
        return
    radio = open_radio(cfg.serial_port, cfg.baud)
    if radio is None:
        return
    try:
        replay.send(radio, cfg, freq_hz, key, chunks)
        print("Odvysíláno.")
    finally:
        radio.close()


def do_emit_next(cfg: Config) -> None:
    """Zachycený .sub → KAT dekód (brána) → další rolling kód → vyslat."""
    src = ask("Zdrojový .sub (zachycený stisk)", "")
    if not src or not os.path.exists(src):
        print("Soubor neexistuje.")
        return

    # Decode je povinný: když se nic nedekóduje, nemá cenu generovat další kód.
    decodes = show_decode(cfg, src)
    if not decodes:
        print("Nic se nedekódovalo — další kód se nedá vygenerovat. Končím.")
        return

    button = ask("Tlačítko (lock/unlock/trunk/panic nebo kód; prázdné = zachycené)", "")
    stem = os.path.splitext(os.path.basename(src))[0]
    tag = button or "next"
    out = work_path(cfg, f"{stem}_{tag}.sub")
    ok, msg = katcli.emit_next(cfg.kat_path, src, out, button or None)
    if not ok:
        print(f"  ! KAT: {msg}")
        return
    print(f"Vygenerováno: {msg}")

    if confirm("Přehrát teď na CC1101?"):
        replay_path(cfg, out)
    else:
        print(f"Soubor připraven: {os.path.abspath(out)}")


def pick_frame_and_save(cfg: Config, runs: List[parse.Run], arg: float, overhead: float,
                        default_name: str, raw_text: str = "") -> None:
    """Sdílený ocas pro „zachycení/soubor → .sub": ukáže efektivní krok
    (argument + overhead) a NECHÁ HO DOLADIT, než se cokoli spočítá — to
    samé číslo je u recraw i rxraw, žádná cesta ho nespočítá potichu. Pak
    najde rámce (`split_frames`), navrhne nejpravděpodobněji čistý
    (nejčastější délka napříč rámci — useknuté kusy bývají outliery),
    necháš vybrat/potvrdit, uloží .sub a pošle do `kat --decode`.

    `raw_text`: syrový hex výpis (recraw/rxraw/showraw), jak přišel po
    sériovce nebo ze souboru — uloží se vedle .sub jako .hex, s hlavičkou
    (efektivní krok, který rámec byl vybraný), pro sdílení/dokumentaci."""
    print(f"\nEfektivní krok: {arg} (argument) + {overhead} (overhead) = {arg + overhead:.2f} µs")
    new_overhead = ask_float("Uprav overhead, nebo potvrď Enter", overhead)
    step_us = arg + new_overhead
    if abs(new_overhead - overhead) > 1e-9:
        print(f"  Nový efektivní krok: {step_us:.2f} µs")
        if confirm("Uložit tenhle overhead do configu natrvalo?"):
            cfg.overhead_us = round(new_overhead, 2)
            cfg.save()

    frames = parse.split_frames(runs)
    if not frames:
        print("Nenašel jsem žádný rámec (jen ticho).")
        return

    lengths = [sum(c for _, c in f) for f in frames]
    mode_len = collections.Counter(lengths).most_common(1)[0][0]
    suggested = next(i for i, l in enumerate(lengths, 1) if l == mode_len)

    print(f"\nNalezeno rámců: {len(frames)}")
    for i, (frame, length) in enumerate(zip(frames, lengths), 1):
        shortest = min((c for _, c in frame), default=0)
        mark = "  <- nejčastější délka (nejspíš čisté opakování)" if length == mode_len else ""
        print(f"  {i}) {len(frame)} běhů, {length} vzorků (~{length*step_us/1000:.1f} ms), "
              f"nejkratší běh {shortest} vzorků{mark}")

    idx = ask_int("Který rámec převést (Enter = navržený)", suggested)
    if not (1 <= idx <= len(frames)):
        print("Neplatná volba.")
        return
    frame = frames[idx - 1]
    report = parse.capture_report(frame, cfg.buffer_bytes)
    advice = parse.resolution_advice(report)
    if advice:
        print(f"  ! {advice}")
        # "Nejkratší běh 1 vzorek" u rámce s desítkami/stovkami běhů je
        # skoro vždy šumový zákmit uprostřed delšího pulzu (reálný bit
        # na tomhle kroku vychází na víc vzorků), ne skutečná kvantizace —
        # nabídni vyčištění, než se z toho udělají pulzy.
        if report["min_run_samples"] <= 1 and len(frame) > 20:
            print(f"  (tenhle warning se týká jen pár ojedinělých zákmitů; "
                  f"rámec má {len(frame)} běhů celkem — spíš šum na slabším "
                  f"signálu než špatné rozlišení)")
            if confirm("Vyčistit krátké šumové zákmity (denoise) před uložením?"):
                before = len(frame)
                frame = parse.denoise_runs(frame)
                new_shortest = min((c for _, c in frame), default=0)
                print(f"  Běhů: {before} → {len(frame)}; nejkratší běh teď {new_shortest} vzorků.")

    freq = pick_frequency(cfg)
    preset = pick_preset(cfg)
    pulses = parse.runs_to_pulses(frame, step_us)
    sub_text = parse.pulses_to_sub(pulses, int(freq * 1_000_000), PRESETS[preset]["sub"])

    name = ask("Uložit jako soubor", default_name)
    out = work_path(cfg, name) if os.path.dirname(name) == "" else name
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(sub_text)
    print(f"Uloženo: {os.path.abspath(out)}")

    if raw_text:
        hex_path = os.path.splitext(out)[0] + ".hex"
        with open(hex_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"# Syrový hex výpis (recraw/rxraw/showraw) k {os.path.basename(out)}\n")
            f.write(f"# Efektivní krok: {arg} (argument) + {new_overhead} (overhead) = {step_us:.2f} µs\n")
            f.write(f"# Vybraný rámec: {idx}/{len(frames)}, {len(frame)} běhů\n\n")
            f.write(raw_text)
        print(f"Syrový hex uložen vedle: {os.path.abspath(hex_path)}")

    show_decode(cfg, out)


def do_capture_rxraw(cfg: Config) -> None:
    """Živé zachycení přes `rxraw` s pevným časovým oknem — žádný trigger,
    žádná race condition s časováním stisku (viz diskuze k `recraw`). Stiskni
    fob kdykoliv v tom okně, klidně víckrát; z opakování vybereme to čisté."""
    freq = pick_frequency(cfg)
    preset = pick_preset(cfg)
    duration = ask_float("Jak dlouho sbírat (s) — nech čas i na pár opakování", 5.0)
    radio = open_radio(cfg.serial_port, cfg.baud)
    if radio is None:
        return
    try:
        print(f"Sbírám {duration:.1f} s — zmáčkni fob kdykoliv teď…")
        text = capture_rxraw(radio, cfg, freq, preset, duration)
    finally:
        radio.close()

    runs = parse.hex_to_runs(text)
    if not runs:
        print("Nic nezachyceno.")
        return
    pick_frame_and_save(cfg, runs, cfg.recraw_arg, cfg.overhead_us,
                       f"rxraw_{int(time.time())}.sub", raw_text=text)


def do_hex_file_to_sub(cfg: Config) -> None:
    """Offline: uložený syrový hex text (z ručního `rxraw`/`recraw`/`showraw`,
    třeba přes terminál mimo tenhle nástroj) → najde rámce → .sub → decode."""
    path = ask("Soubor s hex výpisem", "")
    if not path or not os.path.exists(path):
        print("Soubor neexistuje.")
        return
    # Tohle je ARGUMENT zadaný recraw/rxraw, ne reálný čas na vzorek — ten je
    # o režii firmwaru delší (efektivní krok = argument + overhead), na což se
    # ptá a co necháš doladit společný ocas pick_frame_and_save níže.
    arg = ask_float("recraw/rxraw argument, jak jsi ho zadal (µs)", cfg.recraw_arg)

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    runs = parse.hex_to_runs(text)
    if not runs:
        print("V souboru nejsou žádná hex data.")
        return
    pick_frame_and_save(cfg, runs, arg, cfg.overhead_us,
                       f"hexfile_{int(time.time())}.sub", raw_text=text)


def do_calibrate(cfg: Config) -> None:
    """Změří režii firmwaru z jednoho záchytu signálu, který KAT dekóduje."""
    print("\nKalibrace rozlišení:")
    print("1) Zachyť fob, který KAT dekóduje (uvidíš protokol a te_short).")
    print("2) Sem zadej nominální te_short daného protokolu a který běh mu odpovídá.")
    freq = pick_frequency(cfg)
    preset = pick_preset(cfg)
    radio = open_radio(cfg.serial_port, cfg.baud)
    if radio is None:
        return
    try:
        print("Čekám na signál…")
        _, runs, report = capture_to_sub(radio, cfg, freq, preset)
    finally:
        radio.close()
    if not runs:
        print("Nic nezachyceno.")
        return

    # Histogram délek běhů (ve vzorcích) — ať uživatel pozná ten krátký pulz.
    hist = collections.Counter(c for _, c in runs)
    print("\nDélky pulzů (ve vzorcích) → kolikrát se objevily:")
    for samples, count in sorted(hist.items())[:12]:
        print(f"  {samples:4d} vzorků  ×{count}")

    short_samples = ask_int("Kolik vzorků měl nejkratší smysluplný pulz",
                            report["min_run_samples"])
    nominal = ask_float("Nominální te_short protokolu v µs (z KAT)", 65.0)
    step = parse.effective_step_us(short_samples, nominal)
    overhead = parse.overhead_us(step, cfg.recraw_arg)
    print(f"\nEfektivní krok ≈ {step:.2f} µs → režie ≈ {overhead:.2f} µs "
          f"(při recraw {cfg.recraw_arg}).")
    if confirm("Uložit tuto režii do configu?"):
        cfg.overhead_us = round(overhead, 2)
        cfg.save()
        print("Uloženo.")


def do_settings(cfg: Config) -> None:
    while True:
        print(f"""
Nastavení:
  1) Port             = {cfg.serial_port}
  2) Baud             = {cfg.baud}
  3) Výchozí frekvence= {cfg.freq_mhz} MHz
  4) Výchozí preset   = {cfg.preset}
  5) recraw krok (rozlišení) = {cfg.recraw_arg}  → efektivní ~{cfg.effective_step_us:.1f} µs
  6) Režie (overhead) = {cfg.overhead_us} µs
  7) playraw krok     = {cfg.playraw_step_us} µs
  8) buffer_bytes     = {cfg.buffer_bytes}  (z tvého .ino)
  9) KAT binárka      = {cfg.kat_path}
 10) work_dir (.sub)  = {cfg.work_dir}
  0) zpět""")
        c = ask("Volba", "0")
        if c == "1":
            cfg.serial_port = ask("Port", cfg.serial_port)
        elif c == "2":
            cfg.baud = ask_int("Baud", cfg.baud)
        elif c == "3":
            cfg.freq_mhz = pick_frequency(cfg)
        elif c == "4":
            cfg.preset = pick_preset(cfg)
        elif c == "5":
            cfg.recraw_arg = ask_int("recraw krok (menší = jemnější)", cfg.recraw_arg)
        elif c == "6":
            cfg.overhead_us = ask_float("Režie µs", cfg.overhead_us)
        elif c == "7":
            cfg.playraw_step_us = ask_int("playraw krok µs", cfg.playraw_step_us)
        elif c == "8":
            cfg.buffer_bytes = ask_int("buffer_bytes", cfg.buffer_bytes)
        elif c == "9":
            cfg.kat_path = ask("Cesta ke KAT binárce", cfg.kat_path)
            v = katcli.version(cfg.kat_path)
            print(f"  {'OK: ' + v if v else '! nejde spustit — zkontroluj cestu'}")
        elif c == "10":
            cfg.work_dir = ask("Složka na .sub", cfg.work_dir)
        else:
            cfg.save()
            return
        cfg.save()


def do_inspect() -> None:
    """Offline: načti .sub a ukaž, jak ho CATSUB čte (bez rádia)."""
    path = ask("Cesta k .sub", "")
    if not path or not os.path.exists(path):
        print("Soubor neexistuje.")
        return
    with open(path, "r", encoding="utf-8") as f:
        freq, preset, pulses = parse.sub_to_pulses(f.read())
    print(f"Frekvence: {freq} Hz ({freq/1e6:.3f} MHz)")
    print(f"Preset: {preset}")
    print(f"Pulzů: {len(pulses)}")
    if pulses:
        durs = [d for _, d in pulses]
        print(f"Délky: min {min(durs)} µs, max {max(durs)} µs")
        print("Prvních 10:", pulses[:10])


# ─────────────────────────── hlavní smyčka ───────────────────────────

def main() -> int:
    cfg = Config.load()
    while True:
        print(f"""
═══ CATSUB ═══  (port {cfg.serial_port}, {cfg.freq_mhz} MHz, {cfg.preset})
  1) Zachytit signál (recraw, okamžitý spouštěč) → .sub
  2) Zachytit signál (rxraw, časové okno, odolnější) → .sub
  3) Přehrát .sub → vysílat
  4) Další kód (KAT) → vyslat
  5) Hex soubor (ruční rxraw/recraw) → .sub
  6) Kalibrace rozlišení
  7) Nastavení
  8) Prohlédnout .sub (offline)
  0) Konec""")
        c = ask("Volba", "0")
        if c == "1":
            do_capture(cfg)
        elif c == "2":
            do_capture_rxraw(cfg)
        elif c == "3":
            do_replay(cfg)
        elif c == "4":
            do_emit_next(cfg)
        elif c == "5":
            do_hex_file_to_sub(cfg)
        elif c == "6":
            do_calibrate(cfg)
        elif c == "7":
            do_settings(cfg)
        elif c == "8":
            do_inspect()
        elif c == "0":
            return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print()
        sys.exit(0)
