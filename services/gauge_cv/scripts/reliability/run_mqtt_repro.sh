#!/bin/bash
# Короткие воспроизведения MQTT (перезапуск брокера) на трёх коммитах, режимы без шлюза и со шлюзом.
# Запускать под замком cpu-heavy. Worktree коммитов: <runs>/wt-<sha> (git worktree add --detach).
# Использование: run_mqtt_repro.sh <runs-dir> [доп. аргументы mqtt_restart_repro.py]
set -u
RUNS="$1"; shift
HERE="$(cd "$(dirname "$0")" && pwd)"
T="C:/Hakatons/GaugeVision AI/Research/ng-v4/_venvs/clean-c2/Scripts/python.exe"
P="C:/Users/Egoru/Documents/GaugeVision-3.1-Acceptance/tools/protocols/Scripts"
OUT="$RUNS/out"
mkdir -p "$OUT"
for gate in none subscriber; do
  for c in 142f540 412dc2f 72b64e6; do
    "$T" -B "$HERE/mqtt_restart_repro.py" --repo "$RUNS/wt-$c" --amqtt "$P/amqtt.exe" --tools-python "$P/python.exe" \
      --out "$OUT/repro_${gate}_$c" --gate $gate "$@" > "$OUT/repro_${gate}_$c.log" 2>&1
    echo "$gate $c exit=$?"
  done
done
