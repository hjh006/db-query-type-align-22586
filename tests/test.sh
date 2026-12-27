#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

CANDIDATE_DIR="${1:-${CANDIDATE_DIR:-/workspace}}"
if [ ! -f "${CANDIDATE_DIR}/engine.py" ]; then
  CANDIDATE_DIR="${REPO_ROOT}/solution"
fi

if [ -d "/logs/verifier" ]; then
  python3 "${SCRIPT_DIR}/runner.py" --candidate "${CANDIDATE_DIR}" --reward-file "/logs/verifier/reward.txt"
else
  python3 "${SCRIPT_DIR}/runner.py" --candidate "${CANDIDATE_DIR}"
fi
