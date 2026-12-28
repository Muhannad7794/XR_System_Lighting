#!/bin/bash
# Requests a depth scan of the stage from the camera rig.
#
#   ./setup_scan.sh          New scan. All stored light positions are discarded.
#   ./setup_scan.sh --add    Adds a second view, for example after turning the
#                            camera rig towards a light it did not see.
#
# Keep the camera rig still during the scan, and light the backs of the fixtures.

exec python3 "$(dirname "${BASH_SOURCE[0]}")/src/node_client.py" scan "$@"
