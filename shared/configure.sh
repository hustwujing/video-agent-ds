#!/usr/bin/env bash
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
export XIAOBAI_DATA="${XIAOBAI_DATA:-$root/.data}"
export XIAOBAI_SERVICE="$service"
umask 077
mkdir -p "$XIAOBAI_DATA"/{tmp,logs}
if [[ -r "$XIAOBAI_DATA/mysql.env" ]]; then
    source "$XIAOBAI_DATA/mysql.env"
    export XIAOBAI_DB_USER="${XIAOBAI_DB_USER:-$MYSQL_USER}"
    export XIAOBAI_DB_PASSWORD="${XIAOBAI_DB_PASSWORD:-$MYSQL_PASSWORD}"
    unset MYSQL_ROOT_PASSWORD MYSQL_PASSWORD
fi
if [[ -r "$XIAOBAI_DATA/runtime.env" ]]; then
    set -a
    source "$XIAOBAI_DATA/runtime.env"
    set +a
fi
if [[ -r "$XIAOBAI_DATA/sandbox-agent.env" ]]; then
    set -a
    source "$XIAOBAI_DATA/sandbox-agent.env"
    set +a
fi
if [[ -r "$XIAOBAI_DATA/${service}.env" ]]; then
    set -a
    source "$XIAOBAI_DATA/${service}.env"
    set +a
fi
if [[ -r "$XIAOBAI_DATA/storage.env" ]]; then
    set -a
    source "$XIAOBAI_DATA/storage.env"
    set +a
fi
export TMPDIR="$XIAOBAI_DATA/tmp"
export PYTHONPATH="$root"
export PATH="$root/.venv/bin:$XIAOBAI_DATA/bin:$PATH"
