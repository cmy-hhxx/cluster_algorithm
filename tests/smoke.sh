#!/usr/bin/env bash
# 仓库回归冒烟测试：问财原位流水线 + AIME PG/HTTP + 归类/重问/探活 + cluster_pkg
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(dirname "$HERE")
cd "$ROOT"

python3 -m unittest discover -s "$HERE" -p "test_*.py" -v
if [[ -d "$ROOT/cluster_pkg/tests" ]]; then
  python3 -m unittest discover -s "$ROOT/cluster_pkg/tests" -p "test_*.py" -v
fi
echo "SMOKE OK"
