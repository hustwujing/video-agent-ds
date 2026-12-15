#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
port=${XIAOBAI_TEST_FRONTEND_PORT:-$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')}
umask 077
mkdir -p "$root/.data/browser-suite"
run_dir=$(mktemp -d "$root/.data/browser-suite/run-XXXXXXXX")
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
sample_source=${XIAOBAI_TEST_SAMPLE_MP4:-/data3/wujing02/updream-video-agent-ds/.data/sample.mp4}
# Existing tests read these relative paths. Only this new fixture directory changes.
mkdir "$run_dir/.data"
ln -s "$root/frontend" "$run_dir/frontend"
ln -s "$(realpath -e -- "$sample_source")" "$run_dir/.data/sample.mp4"
for test in check_pagination_client.cjs check_material_ui_info.cjs check_media_refresh.cjs check_waiting_client.cjs check_live_client.cjs check_activity_wait_client.cjs check_auth_notice_client.cjs check_sse_focus.cjs check_bootstrap_wait.cjs check_overload_client.cjs check_frontend_unavailable.cjs; do
  if (cd -- "$run_dir" && node "$root/tests/$test"); then
    printf '{"case":"%s","passed":true,"business_evidence":"actual_named_browser_process_exit"}\n' "$test"
  else
    result=$?
    printf '{"case":"%s","passed":false,"business_evidence":"actual_named_browser_process_exit"}\n' "$test"
    exit "$result"
  fi
done
