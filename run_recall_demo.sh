#!/usr/bin/env bash
# /workspace 顶层入口：一键运行山区巡护电池批次召回/封包分装例子。
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "${SCRIPT_DIR}/patrol-quota/run_recall_demo.sh" "$@"
