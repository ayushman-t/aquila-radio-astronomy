#!/bin/sh
# Runs an installed aquila-radio-astronomy snap with the simulated receiver: the tools it
# holds, a short observation and the window. Used by the release build.
set -e
APP=aquila-radio-astronomy
D="$HOME/snap/$APP/common/check"
mkdir -p "$D"

snap run --shell $APP.aquila -c '
for t in airspy_rx airspy_info rtl_sdr rtl_test rtl_biast hackrf_transfer hackrf_info; do
    out=$("$t" -h 2>&1 </dev/null)
    if [ -z "$out" ] || echo "$out" | grep -E "error while loading|not found|denied"; then
        echo "$t does not start: $out"; exit 1
    fi
    echo "$t starts"
done'

cat > "$D/c.json" <<CONF
{"sdr": "synthetic", "name": "check", "state_dir": "$D/state", "sample_rate": 1000000,
 "advanced": {"dwell_s": 20, "n_chan": 262144, "api_port": 18481},
 "app": {"observe_on_open": false}}
CONF
timeout 300 snap run $APP.aquila -c "$D/c.json" run --blocks 2
test -s "$D/state/blocks.csv"
test -s "$D/state/latest.png"

cat > "$D/gui.py" <<'PY'
import os
import sys
import time

from PySide6.QtWidgets import QApplication

from aquila import __version__, gui

app = QApplication([])
gui.Main.snap_usb_dialog = lambda self: print("USB permission message due", flush=True)
w = gui.Main(sys.argv[1])
w.resize(1400, 860)
w.show()
for k in range(w.tabs.count()):
    w.tabs.setCurrentIndex(k)
    end = time.time() + 3
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)
    w.grab().save(os.path.join(os.path.dirname(sys.argv[1]), f"tab{k}.png"))
print("window of", __version__, "opened with", w.tabs.count(), "tabs", flush=True)
os._exit(0)
PY
QT_QPA_PLATFORM=offscreen timeout 180 snap run --shell $APP -c "python3 $D/gui.py $D/c.json"
test -s "$D/tab1.png"
echo "snap check passed on $(uname -m)"
