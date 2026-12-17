#!/bin/sh
set -eu
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PROJECT=${GV_PROJECT_ROOT:-"$HERE/../../../../../.."}
PYTHON=${GV_PYTHON:-/c/C1/GaugeVS/.venv/Scripts/python.exe}
exec "$PYTHON" -B "$PROJECT/Shared/Tools/cv_validation.py" --validation "$HERE/../.." crop "$@"
