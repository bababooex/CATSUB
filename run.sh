#!/usr/bin/env bash
# CATSUB menu launcher. Works on a PC and in Termux.
set -e
cd "$(dirname "$0")"
PY="$(command -v python3 || command -v python || true)"
if [ -z "$PY" ]; then
    echo "Neither python3 nor python found." >&2
    exit 1
fi
exec "$PY" cli.py "$@"
