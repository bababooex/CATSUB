#!/usr/bin/env bash
# Spouštěč CATSUB menu. Funguje na PC i v Termuxu.
set -e
cd "$(dirname "$0")/.."   # do nadřazené složky, ať je balíček catsub na cestě
PY="$(command -v python3 || command -v python || true)"
if [ -z "$PY" ]; then
    echo "Nenašel jsem python3 ani python." >&2
    exit 1
fi
exec "$PY" -m catsub.cli "$@"
