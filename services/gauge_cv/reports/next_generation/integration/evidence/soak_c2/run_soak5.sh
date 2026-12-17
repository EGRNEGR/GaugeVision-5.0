#!/bin/bash
cd "C:/Hakatons/GaugeVision AI/Research/ng-v4/_bench"
AW="C:\Users\Egoru\Documents\GaugeVision-3.1-Acceptance"
export PYTHONPATH="$AW\tools\patched-cpu;$AW\tools\patched-image"
export GAUGEVISION_DEVICE=cpu CUDA_VISIBLE_DEVICES=""
date -u +%FT%TZ > out/soak5c_start.txt
/c/C1/GaugeVS/.venv/Scripts/python.exe -B "C:/Users/Egoru/Documents/GaugeVision-3.1-Acceptance/tools/transport_soak.py" --repo "$PWD/candidate-soak" --evidence "$PWD/out/soak_5min_412_cmp" --protocols "C:/Users/Egoru/Documents/GaugeVision-3.1-Acceptance/tools/protocols" --minutes 5 > out/soak_5c.log 2>&1
echo "exit=$?" > out/soak5c_exit.txt
date -u +%FT%TZ > out/soak5c_end.txt
