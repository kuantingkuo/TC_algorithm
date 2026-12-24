#!/bin/bash
# Compatibility entry point; prefer the frozen workflow's track stage.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
unset PYTHONHOME
export PYTHONNOUSERSITE=1
export PYTHONPATH="${SCRIPT_DIR}"
CASE_ARGS=()
[ -z "${1:-}" ] || CASE_ARGS=(--case "$1")
CFG_PATH="${TC_CONFIG:-${CONFIG_FILE:-${SCRIPT_DIR}/config.yaml}}"
if [ -n "${TC_PYTHON:-}" ]; then
  exec "${TC_PYTHON}" -m tcflow.stages track --config "${CFG_PATH}" "${CASE_ARGS[@]}"
elif command -v conda >/dev/null 2>&1; then
  exec conda run --no-capture-output -n "${TC_ENV_NAME:-forge}" python -m tcflow.stages track --config "${CFG_PATH}" "${CASE_ARGS[@]}"
elif command -v mamba >/dev/null 2>&1; then
  exec mamba run --no-capture-output -n "${TC_ENV_NAME:-forge}" python -m tcflow.stages track --config "${CFG_PATH}" "${CASE_ARGS[@]}"
elif command -v micromamba >/dev/null 2>&1; then
  exec micromamba run -n "${TC_ENV_NAME:-base}" python -m tcflow.stages track --config "${CFG_PATH}" "${CASE_ARGS[@]}"
elif command -v python3 >/dev/null 2>&1; then
  exec python3 -m tcflow.stages track --config "${CFG_PATH}" "${CASE_ARGS[@]}"
else
  exec python -m tcflow.stages track --config "${CFG_PATH}" "${CASE_ARGS[@]}"
fi
