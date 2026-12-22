#!/usr/bin/env bash
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
export XIAOBAI_DATA="${XIAOBAI_DATA:-$root/.data}"
export XIAOBAI_SERVICE="$service"
umask 077
if [[ -r "$XIAOBAI_DATA/mysql.env" ]]; then
    source "$XIAOBAI_DATA/mysql.env"
    export XIAOBAI_DB_NAME="${XIAOBAI_DB_NAME:-$MYSQL_DATABASE}"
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
export PYTHONPATH="$root"
"$root/.venv/bin/python" -c "from shared.storage_budget import require_data_disk; require_data_disk()"
case "$service" in
    api|dsh-worker|media-worker|edit-worker|material-indexer)
        "$root/.venv/bin/python" -c "from shared.storage_budget import require_shared_object_store; require_shared_object_store()" || exit 1
        ;;
esac
mkdir -p "$XIAOBAI_DATA"/{tmp,logs}
export TMPDIR="$XIAOBAI_DATA/tmp"
export XDG_CACHE_HOME="$XIAOBAI_DATA/cache"
export XDG_STATE_HOME="$XIAOBAI_DATA/state"
export XDG_CONFIG_HOME="$XIAOBAI_DATA/config"
export PIP_CACHE_DIR="$XIAOBAI_DATA/cache/pip"
export npm_config_cache="$XIAOBAI_DATA/cache/npm"
export HF_HOME="$XIAOBAI_DATA/cache/huggingface"
export TORCH_HOME="$XIAOBAI_DATA/cache/torch"
mkdir -p "$TMPDIR" "$XDG_CACHE_HOME" "$XDG_STATE_HOME" "$XDG_CONFIG_HOME"
export PYTHONPATH="$root"
export PATH="$root/.venv/bin:$XIAOBAI_DATA/bin:$PATH"
