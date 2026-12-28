#!/bin/bash
# Processes a stored capture again with the current configuration.
# Usage: ./reprocess.sh [capture] [--studio NAME]     (default: the latest capture)

cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
exec docker compose exec -T node python3 src/pipeline.py "$@"
