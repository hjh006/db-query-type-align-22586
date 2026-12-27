#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${1:-/workspace}"

if [ -d "${TARGET_DIR}" ] && [ -f "${TARGET_DIR}/engine.py" ]; then
  cp "${SCRIPT_DIR}/engine.py" "${TARGET_DIR}/engine.py"
  python3 "${TARGET_DIR}/test_base.py" -v
else
  python3 "${SCRIPT_DIR}/test.py" -v
fi
