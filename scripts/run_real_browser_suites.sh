#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
port=${XIAOBAI_TEST_FRONTEND_PORT:-$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')}
mkdir -p "$root/.data/browser-suite"
python3 -m http.server "$port" --bind 127.0.0.1 --directory "$root/frontend" >"$root/.data/browser-suite/server.log" 2>&1 &
server_pid=$!
trap 'kill "$server_pid" 2>/dev/null || true; wait "$server_pid" 2>/dev/null || true' EXIT
for _ in $(seq 1 50); do
  kill -0 "$server_pid" 2>/dev/null || { cat "$root/.data/browser-suite/server.log"; exit 1; }
  if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$port/',timeout=.2)" 2>/dev/null; then break; fi
  sleep .1
done
export TEST_BASE="http://127.0.0.1:$port/"
export NODE_PATH=${NODE_PATH:-/data3/wujing02/updream-video-agent-ds/.data/browser-test/node_modules}
export CHROME_PATH=${CHROME_PATH:-/data3/wujing02/sandbox-harness-platform-parallel-ali/.data/playwright-browsers/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell}
sample_source=${XIAOBAI_TEST_SAMPLE_MP4:-/data3/wujing02/updream-video-agent-ds/.data/sample.mp4}
sample_target="$root/.data/sample.mp4"
if [[ "$sample_source" != "$sample_target" ]]; then ln -sfn "$sample_source" "$sample_target"; fi
for test in check_pagination_client.cjs check_material_ui_info.cjs check_media_refresh.cjs check_waiting_client.cjs check_live_client.cjs check_activity_wait_client.cjs check_auth_notice_client.cjs check_sse_focus.cjs check_bootstrap_wait.cjs check_overload_client.cjs check_frontend_unavailable.cjs; do
  node "$root/tests/$test"
done
