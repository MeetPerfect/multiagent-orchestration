#!/usr/bin/env bash
# OTel Collector 一键联调：缺二进制就下、起进程、跑 demo、断言、收尾。
#
#   bash deploy/verify-otel.sh
#
# 退出码 0 = Collector 真收到并解析了整条链路（不是"HTTP 200"就算过）。
set -euo pipefail

cd "$(dirname "$0")/.."
VERSION="${OTELCOL_VERSION:-0.167.0}"
OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
ARCH="$(uname -m)"
case "$ARCH" in
  arm64|aarch64) ARCH=arm64 ;;
  x86_64|amd64)  ARCH=amd64 ;;
  *) echo "不支持的架构: $ARCH" >&2; exit 1 ;;
esac

BIN="../tools/otelcol/otelcol-contrib"
if [[ ! -x "$BIN" ]]; then
  echo "== 下载 otelcol-contrib ${VERSION} (${OS}/${ARCH}) =="
  mkdir -p ../tools/otelcol
  URL="https://github.com/open-telemetry/opentelemetry-collector-releases/releases/download/v${VERSION}/otelcol-contrib_${VERSION}_${OS}_${ARCH}.tar.gz"
  curl -fsSL "$URL" | tar -xz -C ../tools/otelcol otelcol-contrib
fi

LOG=/tmp/otelcol-verify.log
"$BIN" --config deploy/otelcol.yaml >"$LOG" 2>&1 &
PID=$!
trap 'kill $PID 2>/dev/null || true' EXIT

for _ in $(seq 1 50); do
  grep -q "Everything is ready" "$LOG" && break
  sleep 0.2
done
grep -q "Everything is ready" "$LOG" || { echo "Collector 起不来，日志 $LOG"; tail -20 "$LOG"; exit 1; }

PYTHONPATH=src python3 examples/otel_demo.py --endpoint http://127.0.0.1:4318 --file out/spans.json