#!/bin/bash
# Requests a depth scan of the stage from the camera rig.
#
#   ./setup_scan.sh          New scan of one view. Keep the camera rig still.
#   ./setup_scan.sh --sweep  New scan while the camera rig moves. Move it slowly
#                            past all lights and walls, then press Enter.
#   ./setup_scan.sh --add    Adds a view to the last scan, for example after
#                            turning the rig towards a light it did not see. Can
#                            be combined with --sweep.
#
# Without --add, all stored light positions are discarded. Use a work light, so
# that the fixtures are visible.

exec python3 "$(dirname "${BASH_SOURCE[0]}")/src/node_client.py" scan "$@"
