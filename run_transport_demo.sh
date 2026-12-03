#!/usr/bin/env bash
# /workspace 顶层入口：一键运行山区巡护接力运输/交接凭据例子。
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "${SCRIPT_DIR}/patrol-quota/run_transport_demo.sh" "$@"
