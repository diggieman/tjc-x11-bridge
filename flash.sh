#!/usr/bin/env bash
# Flash a compiled .tft firmware file to the TJC4827X243 display using tools/Nexus.py.
# Usage: ./flash.sh <file.tft> [--port /dev/ttyS1] [--python PATH]
set -euo pipefail

DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
NEXUS="$DIR/tools/Nexus.py"
PORT=/dev/ttyS1
PY=""
TFT=""

usage() {
    echo "Usage: $0 <file.tft> [--port /dev/ttyS1] [--python PATH]"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --port) PORT=${2:?--port needs a device}; shift ;;
        --python) PY=${2:?--python needs a path}; shift ;;
        -h|--help) usage; exit 0 ;;
        -*) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
        *)
            if [ -n "$TFT" ]; then
                echo "Unexpected argument: $1" >&2; usage >&2; exit 2
            fi
            TFT=$1
            ;;
    esac
    shift
done

[ -n "$TFT" ] || { usage >&2; exit 2; }
[ -f "$TFT" ] || { echo "Error: file not found: $TFT" >&2; exit 1; }
[ -f "$NEXUS" ] || { echo "Error: Nexus.py not found at $NEXUS" >&2; exit 1; }

# Pick the first Python environment that has pyserial installed
pick_python() {
    local candidates=()
    [ -n "$PY" ] && candidates+=("$PY")
    candidates+=(
        "$DIR/venv/bin/python"
        "$HOME/n4ui/venv/bin/python"
        "$HOME/display_firmware/venv/bin/python"
        "python3"
    )
    for c in "${candidates[@]}"; do
        if command -v "$c" >/dev/null 2>&1 || [ -x "$c" ]; then
            if "$c" -c "import serial" 2>/dev/null; then
                echo "$c"
                return 0
            fi
        fi
    done
    return 1
}

PY=$(pick_python) || {
    echo "Error: no Python with pyserial found. Install pyserial or pass --python PATH." >&2
    exit 1
}
echo "Using Python: $PY"
echo "Target port:  $PORT"
echo "Firmware:     $TFT"

# Stop services that may hold the serial port
if command -v systemctl >/dev/null 2>&1; then
    for s in tjc-x11-bridge n4ui display; do
        if systemctl is-active --quiet "$s" 2>/dev/null; then
            echo "Stopping $s..."
            sudo systemctl stop "$s" || true
        fi
    done
    sleep 1
fi

# Reset panel back to its boot baud (115200)
"$PY" - "$PORT" <<'EOF'
import sys, serial
port = sys.argv[1]
for baud in (921600, 115200):
    try:
        s = serial.Serial(port, baud, timeout=0.5)
        s.write(b"\xff\xff\xffrest\xff\xff\xff")
        s.flush()
        s.close()
    except Exception:
        pass
EOF
sleep 2

for up in 921600 115200; do
    echo "Flashing at $up baud..."
    if "$PY" "$NEXUS" -i "$TFT" -p "$PORT" -c 115200 -u "$up"; then
        echo "Done."
        exit 0
    fi
    echo "Flash at $up baud failed, retrying..." >&2
done

echo "Error: flashing failed at both 921600 and 115200 baud." >&2
exit 1
