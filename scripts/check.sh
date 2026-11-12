#!/bin/sh
# 仅运行隔离合约检查，不执行真实模型或电源操作。
set -eu
SPARK_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$SPARK_ROOT"
python3 -m unittest discover -s tests -v
swift run --package-path macos/SparkManager --build-system native SparkCoreChecks
