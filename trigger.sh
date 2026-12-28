#!/bin/bash
# Starts a light capture and waits for the result.
#
# On the lighting computer:   ./trigger.sh
# From the workstation:       ssh <user>@<address> XR_System_Lighting/trigger.sh

exec python3 "$(dirname "${BASH_SOURCE[0]}")/src/node_client.py" capture "$@"
