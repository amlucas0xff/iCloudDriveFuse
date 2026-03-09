#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MOUNTPOINT="${1:-$HOME/iCloud}"

if [ ! -d "$MOUNTPOINT" ]; then
    echo "Mountpoint $MOUNTPOINT does not exist. Create it first."
    exit 1
fi

exec "$SCRIPT_DIR/venv/bin/python" "$SCRIPT_DIR/iCloudDriveFuse.py" "$MOUNTPOINT"
