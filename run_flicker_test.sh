#!/bin/bash
# Tests the lights for flicker and clipping at short exposures.
# Usage: ./run_flicker_test.sh [--frames 5] [--shutter 1/8000 --shutter 1/500]

cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
exec docker compose exec -T node python3 diagnostics/flicker_test.py "$@"
