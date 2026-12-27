#!/usr/bin/env bash
# Offline tests. The live benchmark suite requires an explicit --allow-switch.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
python=${PYTHON:-python3}
build=$(mktemp -d)
trap 'rm -rf -- "$build"' EXIT
make -s -C Agent/Collector test BUILD="$build"
for suite in unit model Bench/{Compile,Hackbench,Schbench,Mixbench}/tests; do
    echo "Tests/$suite"
    "$python" -m unittest discover -s "Tests/$suite"
done
