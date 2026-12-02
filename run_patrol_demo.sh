#!/usr/bin/env bash
# /workspace 顶层入口：一键运行山区巡护离线额度演示工程。
# 实际工程位于 ./patrol-quota，完整说明见 patrol-quota/README.md。
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "${SCRIPT_DIR}/patrol-quota/run_demo.sh" "$@"
