#!/bin/bash
# usage: run_series.sh <profile> <tag> <order...>
cd "C:/Hakatons/GaugeVision AI/Research/ng-v4/_bench"
PP=/c/C1/GaugeVS/.venv/Scripts/python.exe
PROFILE=$1; TAG=$2; shift 2
for v in "$@"; do
  $PP -B c2_bench_harness.py --repo "$PWD/$v" --label $v --profile $PROFILE --cams 1,4,8,16,32 --out out/${TAG}_$v.json > out/${TAG}_$v.log 2>&1
done
echo ALLDONE > out/${TAG}_finished.txt
