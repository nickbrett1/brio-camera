#!/usr/bin/env bash
# Re-apply the focus/exposure lock without restarting the container.
#
# The container applies this at start (`python -m brio_camera` calls the same
# module), so this script exists for the two cases where that is not enough:
# re-tuning after the camera has been re-aimed, and running it by hand inside
# `docker exec` to see the output. It is deliberately a thin wrapper - one
# implementation, in brio_camera.tune, so the paths cannot drift apart.
#
#   docker exec brio-camera /app/scripts/brio-tune.sh
#   docker exec -e BRIO_FOCUS=25 brio-camera /app/scripts/brio-tune.sh
set -euo pipefail

exec python -m brio_camera.tune "$@"
