#!/usr/bin/env bash
set -euo pipefail

if [[ "${FLOODMAN_LOCAL_LLM_ENABLED:-true}" == "true" ]]; then
  script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
  exec "${script_dir}/wait-for-ready.sh" http://127.0.0.1:8081/health 600 "$@"
fi
exec "$@"
