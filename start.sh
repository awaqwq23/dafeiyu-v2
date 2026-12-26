#!/usr/bin/env bash
# Native Linux launcher for the 2-core / 12-GB deployment; dependencies must already exist.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
export DAFEIYU_DATA_DIR="${DAFEIYU_DATA_DIR:-$PWD/data}"
python_command="${PYTHON:-python3}"
if [[ ! -f core/app.py ]]; then
    printf '%s\n' 'Missing core/app.py; implement the Core HTTP entry point before starting.' >&2
    exit 1
fi
# Keep the supervisor in the foreground so systemd/container signals reach it.
exec "$python_command" supervisor.py "$@"
