"""Samostatná analýza syrového hex výpisu z recraw/rxraw/showraw.

Spusť u sebe (má to pyserial prostředí, Python tam funguje):
    python3 analyze_capture.py capture.txt

Vstup: textový soubor s hex výpisem (klidně i s okolním textem/promptem,
nehexové znaky se ignorují). Vypíše:
  - celkový počet vzorků,
  - detekované rámce (oddělené dlouhou mezerou ticha) a jejich délku,
  - mezery mezi rámci,
  - nejkratší "běh" (run) v rámci ve vzorcích — ukazatel, jestli krok stačí.
"""
import re
import sys


def hex_to_runs(text):
    runs = []
    for tok in re.split(r"[^0-9A-Fa-f]+", text):
        if not tok or len(tok) % 2 == 1:
            continue
        for i in range(0, len(tok), 2):
            byte = int(tok[i:i + 2], 16)
            for k in range(7, -1, -1):
                level = bool((byte >> k) & 1)
                if runs and runs[-1][0] == level:
                    runs[-1] = (level, runs[-1][1] + 1)
                else:
                    runs.append([level, 1])
    return runs


def find_frames(runs, min_gap_samples=40):
    """Rámce = úseky mezi LOW běhy delšími než min_gap_samples."""
    frames = []
    current = []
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


def main():
    if len(sys.argv) < 2:
        print("Použití: python3 analyze_capture.py <soubor.txt> [step_us]")
        return
    with open(sys.argv[1], "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    step_us = float(sys.argv[2]) if len(sys.argv) > 2 else 65.0

    runs = hex_to_runs(text)
    total_samples = sum(c for _, c in runs)
    print(f"Celkem vzorků: {total_samples} (~{total_samples*step_us/1000:.0f} ms při kroku {step_us} µs)")
    print(f"Celkem běhů (runs): {len(runs)}")

    frames = find_frames(runs)
    print(f"\nDetekováno rámců (oddělených tichem >=40 vzorků): {len(frames)}")
    for i, frame in enumerate(frames, 1):
        samples = sum(c for _, c in frame)
        shortest = min((c for _, c in frame), default=0)
        print(f"  Rámec {i}: {len(frame)} běhů, {samples} vzorků "
              f"(~{samples*step_us:.0f} µs), nejkratší běh {shortest} vzorků")

    # Mezery mezi rámci (čas od konce jednoho rámce po trigger dalšího)
    if len(frames) > 1:
        print("\nTip: pokud se délky a poměry rámců mezi sebou podobají, je zachyceno "
              "víc opakování stejného stisku — to je u VAG očekávané chování.")


if __name__ == "__main__":
    main()
