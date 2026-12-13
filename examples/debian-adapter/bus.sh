#!/usr/bin/env bash
# bus.sh - Debian launcher: same command surface as the legacy bus.sh, storage is CurrierForge.
set -euo pipefail
umask 077  # H6: store, wakes.log and positions are private (0600 files, 0700 dirs)
here="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
exec python3 -I -B "$here/cf_bus.py" "$@"
