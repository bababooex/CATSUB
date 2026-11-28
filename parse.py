"""Jádro CATSUB: čisté funkce bez hardwaru, plně testovatelné offline.

Překládají mezi třemi světy:
  - hex výpis z CC1101 (příkaz `showraw` firmwaru cc1101-tool),
  - pulzy = seznam (level, délka v µs) = společný mezijazyk,
  - Flipper `.sub` RAW formát, který načítá KAT přes `:load`.

Žádné importy mimo standardní knihovnu, aby šlo vše spustit a otestovat
kdekoliv (Termux, PC) bez připojeného Arduina a bez pyserial.

Konvence (ověřeno ve zdrojích KAT a ve sketchi cc1101-tool):
  - recraw ukládá vzorky GDO0 do bajtů MSB-first (smyčka j=7..0), takže
    první vzorek je nejvyšší bit prvního bajtu.
  - V `.sub` RAW_Data je kladná hodnota HIGH, záporná LOW, |hodnota| = µs
    (src/export/flipper.rs::parse_sub).
  - playraw přeskakuje bajt na indexu 0, proto se před data vkládá jeden
    výplňový bajt.
  - Bity do addraw se balí také MSB-first.
"""

from __future__ import annotations

import re
from typing import List, Tuple

# Pulz: (True = HIGH / nosná zapnutá, False = LOW, délka v µs).
Pulse = Tuple[bool, int]
# Běh (run): (úroveň, počet vzorků) — nezávislý na časovém kroku.
Run = Tuple[bool, int]


# ─────────────────────────── hex → vzorky ───────────────────────────

def _iter_bytes(hex_str: str):
    """Vytáhne bajty z výpisu `showraw`.

    Zvládne mezerami oddělené bajty ("AB CD"), čárky i souvislý řetězec
    ("ABCD..."). Tokeny liché délky (poškozený výpis) přeskočí, ať jeden
    chybný znak nerozhodí celý zbytek.
    """
    for tok in re.split(r"[^0-9A-Fa-f]+", hex_str):
        if not tok or len(tok) % 2 == 1:
            continue
        for i in range(0, len(tok), 2):
            yield int(tok[i:i + 2], 16)


def hex_to_runs(hex_str: str) -> List[Run]:
    """Hex výpis → seznam běhů (úroveň, počet vzorků), MSB-first.

    Běhy jsou záměrně bez časového kroku: na nich stojí adaptivní ladění
    rozlišení i kalibrace (viz report / effective_step_us)."""
    runs: List[Run] = []
    for byte in _iter_bytes(hex_str):
        for k in range(7, -1, -1):  # MSB-first: bit 7 je nejstarší vzorek
            level = bool((byte >> k) & 1)
            if runs and runs[-1][0] == level:
                runs[-1] = (level, runs[-1][1] + 1)
            else:
                runs.append((level, 1))
    return runs


def runs_to_pulses(runs: List[Run], step_us: float) -> List[Pulse]:
    """Běhy × efektivní krok → pulzy v µs (zaokrouhlené na celé µs)."""
    return [(level, int(round(count * step_us))) for level, count in runs]


def hex_to_pulses(hex_str: str, step_us: float) -> List[Pulse]:
    """Zkratka hex → pulzy pro daný efektivní krok vzorkování."""
    return runs_to_pulses(hex_to_runs(hex_str), step_us)


def split_frames(runs: List[Run], min_gap_samples: int = 400) -> List[List[Run]]:
    """Rozdělí dlouhý proud běhů (např. z `rxraw`, víc stisků/opakování za sebou)
    na jednotlivé rámce: hranice je LOW běh dlouhý aspoň `min_gap_samples`
    vzorků (ticho mezi přenosy). Krátké LOW mezery uvnitř rámce (mezery mezi
    bity) hranici netvoří. Prázdné/čistě tiché úseky se zahodí.

    Výchozí 400 vzorků (~28 ms při ~70 µs/vzorek) je zvoleno tak, aby
    nesplietlo protokolovou hlavičku s tichem mezi opakováními — např. CAME
    má vlastní úvodní LOW pulz dlouhý 16–76× TE_SHORT (320 µs), tedy až
    ~24 ms; skutečné ticho mezi stisky bývá řádově stovky ms až sekundy."""
    frames: List[List[Run]] = []
    current: List[Run] = []
    for level, count in runs:
        if not level and count >= min_gap_samples:
            if current:
                frames.append(current)
                current = []
        else:
            current.append((level, count))
    if current:
        frames.append(current)
    return frames


# ─────────────────────────── pulzy → .sub ───────────────────────────

RAW_VALUES_PER_LINE = 512  # jako KAT (src/export/flipper.rs)


def pulses_to_sub(pulses: List[Pulse], freq_hz: int, preset_sub_name: str) -> str:
    """Pulzy → text Flipper `.sub` RAW, který KAT načte přes `:load`.

    `preset_sub_name` je plný řetězec presetu (např.
    "FuriHalSubGhzPresetOok650Async") — rozhoduje, zda KAT pustí AM, nebo
    FM dekodéry (src/app/files.rs)."""
    values = [dur if level else -dur for level, dur in pulses]
    lines = [
        "Filetype: Flipper SubGhz RAW File",
        "Version: 1",
        f"Frequency: {freq_hz}",
        f"Preset: {preset_sub_name}",
        "Protocol: RAW",
    ]
    for i in range(0, len(values), RAW_VALUES_PER_LINE):
        chunk = values[i:i + RAW_VALUES_PER_LINE]
        lines.append("RAW_Data: " + " ".join(str(v) for v in chunk))
    return "\n".join(lines) + "\n"


def sub_to_pulses(text: str) -> Tuple[int, "str | None", List[Pulse]]:
    """Text `.sub` → (frekvence Hz, název presetu | None, pulzy).

    Shovívavé jako parser KAT: chybějící Frequency = 433.92 MHz, chybějící
    Preset = None, čárky v RAW_Data se tolerují."""
    freq_hz = 433_920_000
    preset: "str | None" = None
    raw: List[int] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Frequency:"):
            try:
                freq_hz = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith("Preset:"):
            preset = line.split(":", 1)[1].strip() or None
        elif line.startswith("RAW_Data:"):
            body = line.split(":", 1)[1].strip()
            for word in re.split(r"[\s,]+", body):
                if word:
                    try:
                        raw.append(int(word))
                    except ValueError:
                        pass
    pulses = [(v >= 0, abs(v)) for v in raw]
    return freq_hz, preset, pulses


# ─────────────────────────── pulzy → TX (addraw/playraw) ───────────────────────────

def pulses_to_bits(pulses: List[Pulse], step_us: float) -> List[int]:
    """Pulzy → bitstream pro vysílání: každý pulz = round(délka/krok) bitů
    dané úrovně (minimálně 1), kde 1 = HIGH, 0 = LOW."""
    bits: List[int] = []
    for level, dur in pulses:
        n = max(1, int(round(dur / step_us)))
        bits.extend([1 if level else 0] * n)
    return bits


def bits_to_bytes(bits: List[int]) -> List[int]:
    """Zabalí bity MSB-first do bajtů; poslední bajt doplní nulami (LOW)."""
    out: List[int] = []
    for i in range(0, len(bits), 8):
        chunk = bits[i:i + 8]
        value = 0
        for k, bit in enumerate(chunk):
            if bit:
                value |= 1 << (7 - k)  # MSB-first
        out.append(value)
    return out


def build_tx_bytes(bits: List[int], filler_bytes: int = 1) -> List[int]:
    """Bajty pro buffer CC1101: vpředu `filler_bytes` výplňových bajtů,
    protože playraw přeskakuje bajt na indexu 0."""
    return [0x00] * filler_bytes + bits_to_bytes(bits)


def bytes_to_addraw_chunks(tx_bytes: List[int], max_bytes: int = 60) -> List[str]:
    """Rozdělí TX bajty na kousky ≤ max_bytes a vrátí je jako souvislý
    velký hex ("AABBCC") pro příkaz `addraw`. Limit 60 plyne z BUF_LENGTH
    128 ve sketchi: "addraw " (7) + 120 hex znaků < 128."""
    chunks: List[str] = []
    for i in range(0, len(tx_bytes), max_bytes):
        part = tx_bytes[i:i + max_bytes]
        chunks.append("".join(f"{b:02X}" for b in part))
    return chunks


# ─────────────────────────── kalibrace a report rozlišení ───────────────────────────

def effective_step_us(short_run_samples: int, nominal_short_us: float) -> float:
    """Efektivní krok z jednoho záchytu signálu, který KAT dekódoval:
    nejkratší stavební prvek protokolu (nominální te_short v µs) dělený
    počtem vzorků, které tentýž pulz ve výpisu zabral."""
    if short_run_samples <= 0:
        raise ValueError("short_run_samples musí být > 0")
    return nominal_short_us / short_run_samples


def overhead_us(effective_step: float, recraw_arg: float) -> float:
    """Režie firmwaru: efektivní_krok = recraw_arg + režie."""
    return effective_step - recraw_arg


def capture_report(runs: List[Run], buffer_bytes: int) -> dict:
    """Shrnutí záchytu pro adaptivní ladění rozlišení."""
    max_samples = buffer_bytes * 8
    total = sum(c for _, c in runs)
    min_run = min((c for _, c in runs), default=0)
    return {
        "runs": len(runs),
        "total_samples": total,
        "max_samples": max_samples,
        "min_run_samples": min_run,
        # Blízko konce bufferu ⇒ signál mohl být uříznutý.
        "saturated": total >= max_samples - 8,
    }


def denoise_runs(runs: List[Run], min_samples: int = 2) -> List[Run]:
    """Odstraní krátké šumové zákmity (běhy kratší než `min_samples` vzorků)
    a spojí sousední běhy zpět — ty jsou díky střídání úrovní vždy stejná
    úroveň jako před zákmitem. Užitečné na slabším signálu, kde se mezi
    dvě poloviny jednoho reálného pulzu vloudí jednovzorkový šumový hrot a
    rozdělí ho (typický projev: `capture_report`/`resolution_advice` hlásí
    "nejkratší běh 1 vzorek" i v jinak čistém, dlouhém rámci)."""
    out = list(runs)
    changed = True
    while changed:
        changed = False
        for i, (_, count) in enumerate(out):
            if count < min_samples and 0 < i < len(out) - 1:
                merged = out[i - 1][1] + out[i + 1][1]
                out[i - 1:i + 2] = [(out[i - 1][0], merged)]
                changed = True
                break
    return out


def resolution_advice(report: dict, min_good_samples: int = 4) -> "str | None":
    """Rada k rozlišení z reportu, nebo None když je vše v pořádku."""
    if report["runs"] == 0:
        return "Nezachyceno nic (prázdný buffer) — zkontroluj frekvenci, rxbw a sílu signálu."
    if report["saturated"]:
        return ("Buffer naběhl na konec — signál je nejspíš uříznutý. "
                "Zvětši recraw krok (hrubší rozlišení), ať se rámec vejde.")
    if report["min_run_samples"] < min_good_samples:
        return (f"Nejkratší pulz má jen {report['min_run_samples']} vzorků — "
                "rozlišení je hrubé. Zmenši recraw krok a zmáčkni fob znovu.")
    return None
