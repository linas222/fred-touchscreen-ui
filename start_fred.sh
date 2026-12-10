#!/bin/bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if [[ ! -x .venv/bin/python ]]; then
    printf 'Run bash setup_install.sh before launching FrED.\n' >&2
    exit 1
fi

exec .venv/bin/python main.py "$@"
