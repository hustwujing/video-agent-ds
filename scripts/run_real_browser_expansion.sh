#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
port=${XIAOBAI_TEST_FRONTEND_PORT:-$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')}
umask 077
mkdir -p "$root/.data/browser-expansion"
run_dir=$(mktemp -d "$root/.data/browser-expansion/run-XXXXXXXX")
printf 'BROWSER_FIXTURE_DIRECTORY %s\n' "$run_dir"
python3 -m http.server "$port" --bind 127.0.0.1 --directory "$root/frontend" >"$run_dir/server.log" 2>&1 &
server_pid=$!
trap 'kill "$server_pid" 2>/dev/null || true; wait "$server_pid" 2>/dev/null || true' EXIT
ready=0
for _ in $(seq 1 50); do
  kill -0 "$server_pid" 2>/dev/null || { cat "$run_dir/server.log"; exit 1; }
  if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$port/',timeout=.2)" 2>/dev/null; then ready=1; break; fi
  sleep .1
done
[[ "$ready" == 1 ]] || { cat "$run_dir/server.log"; exit 1; }
export TEST_BASE="http://127.0.0.1:$port/"
export NODE_PATH=${NODE_PATH:-/data3/wujing02/updream-video-agent-ds/.data/browser-test/node_modules}
export CHROME_PATH=${CHROME_PATH:-/data3/wujing02/sandbox-harness-platform-parallel-ali/.data/playwright-browsers/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell}
# Only the original browser emits acceptance, after executing the assertions.
node "$root/tests/run_real_machine_browser_cases.cjs"
