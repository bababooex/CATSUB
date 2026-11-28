#!/usr/bin/env python3
"""Offline analysis of a raw hex dump (no hardware, no pyserial).

Feed it a `.hex` file written by the capture flow (or any `showraw` dump pasted
into a text file) and it splits the recording into frames, reports how good the
resolution is and suggests which frame to convert.

Usage:
    python analyze_capture.py dump.hex [--step 10] [--buffer 1024]

Everything here just wraps parse.py, so the numbers match what the capture
flow would tell you.
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import parse  # noqa: E402


def load_hex(path: str) -> str:
    """Read a dump and keep only hex digits (comments, `showraw` noise, newlines)."""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    return "".join("".join(ln.split()) for ln in lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Analyse a raw CC1101 hex dump offline.")
    ap.add_argument("path", help="hex dump file")
    ap.add_argument("--step", type=float, default=10.0, help="sampling step in us (default 10)")
    ap.add_argument("--buffer", type=int, default=1024, help="RECORDINGBUFFERSIZE of your firmware")
    ap.add_argument("--min-gap", type=int, default=400, help="gap in samples that splits frames")
    args = ap.parse_args(argv)

    hex_text = load_hex(args.path)
    if not hex_text:
        print("No hex data in the file.")
        return 1

    runs = parse.hex_to_runs(hex_text)
    samples = sum(c for _, c in runs)
    report = parse.capture_report(runs, args.buffer)
    frames = parse.split_frames(runs, args.min_gap)

    print(f"File:    {args.path}")
    print(f"Samples: {samples} ({samples * args.step:.1f} ms)")
    print(f"Frames:  {len(frames)}")
    used = 100.0 * report["total_samples"] / report["max_samples"] if report["max_samples"] else 0
    print(f"Buffer:  {used:.0f} % of {report['max_samples']} samples")
    advice = parse.resolution_advice(report)
    if advice:
        print(f"Advice:  {advice}")

    for i, frame in enumerate(frames, 1):
        print(f"\nFrame {i}: {parse.describe_frame(frame, args.step)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
