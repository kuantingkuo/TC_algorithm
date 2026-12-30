#!/bin/bash
# Portable launcher for tcflow. Isolates Python from inherited HPC module stacks
# and supports conda, mamba, micromamba, or an explicit Python executable.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
unset PYTHONHOME
export PYTHONNOUSERSITE=1
export PYTHONPATH="${SCRIPT_DIR}"
export TC_PROG="${TC_PROG:-$0}"
case "${1:-}" in
  -h|--help) ;;
  help) shift; set -- "$@" --help ;;
  doctor|inspect-input|prepare|run|execute|clean) ;;
  *) set -- prepare "$@" ;;
esac

if [ -n "${TC_PYTHON:-}" ]; then
  exec "${TC_PYTHON}" -m tcflow "$@"
fi

if [ -n "${TC_ENV_MANAGER:-}" ]; then
  case "${TC_ENV_MANAGER}" in
    conda|mamba)
      EXE="${TC_ENV_EXE:-${TC_ENV_MANAGER}}"
      if [ -n "${TC_ENV_PREFIX:-}" ]; then
        exec "${EXE}" run --no-capture-output -p "${TC_ENV_PREFIX}" python -m tcflow "$@"
      fi
      exec "${EXE}" run --no-capture-output -n "${TC_ENV_NAME:-forge}" python -m tcflow "$@"
      ;;
    micromamba)
      EXE="${TC_ENV_EXE:-micromamba}"
      if [ -n "${TC_ENV_PREFIX:-}" ]; then
        exec "${EXE}" run -p "${TC_ENV_PREFIX}" python -m tcflow "$@"
      fi
      exec "${EXE}" run -n "${TC_ENV_NAME:-base}" python -m tcflow "$@"
      ;;
    none)
      if command -v python3 >/dev/null 2>&1; then
        exec python3 -m tcflow "$@"
      fi
      exec python -m tcflow "$@"
      ;;
    *)
      echo "ERROR: unsupported TC_ENV_MANAGER=${TC_ENV_MANAGER}" >&2
      exit 2
      ;;
  esac
fi

if command -v conda >/dev/null 2>&1; then
  if [ -n "${TC_ENV_PREFIX:-}" ]; then
    exec conda run --no-capture-output -p "${TC_ENV_PREFIX}" python -m tcflow "$@"
  fi
  exec conda run --no-capture-output -n "${TC_ENV_NAME:-forge}" python -m tcflow "$@"
elif command -v mamba >/dev/null 2>&1; then
  if [ -n "${TC_ENV_PREFIX:-}" ]; then
    exec mamba run --no-capture-output -p "${TC_ENV_PREFIX}" python -m tcflow "$@"
  fi
  exec mamba run --no-capture-output -n "${TC_ENV_NAME:-forge}" python -m tcflow "$@"
elif command -v micromamba >/dev/null 2>&1; then
  if [ -n "${TC_ENV_PREFIX:-}" ]; then
    exec micromamba run -p "${TC_ENV_PREFIX}" python -m tcflow "$@"
  fi
  exec micromamba run -n "${TC_ENV_NAME:-base}" python -m tcflow "$@"
elif command -v python3 >/dev/null 2>&1; then
  exec python3 -m tcflow "$@"
elif command -v python >/dev/null 2>&1; then
  exec python -m tcflow "$@"
else
  echo "ERROR: no Python/conda/mamba/micromamba found; set TC_PYTHON or TC_ENV_MANAGER" >&2
  exit 127
fi
