#!/bin/bash
# Computes and stores the pose of the capture camera from reference lights.
# Usage: ./calibrate_probe.sh --position X Y Z --reference ID X Y Z --reference ID X Y Z

cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
exec docker compose exec -T node python3 src/calibrate_probe.py "$@"
