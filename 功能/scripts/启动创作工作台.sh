#!/bin/bash
set -u

project_dir="$(cd "$(dirname "$0")/.." && pwd -P)"
url="http://127.0.0.1:8780/"
python="/opt/homebrew/bin/python3"
log_file="$project_dir/data/workbench-launch.log"

workbench_ready() {
  /usr/bin/curl --noproxy '*' -fsS --max-time 2 "${url}api/health" 2>/dev/null |
    "$python" -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("ok") is True else 1)' 2>/dev/null
}

if ! workbench_ready; then
  cd "$project_dir" || exit 1
  /bin/mkdir -p "$project_dir/data" || exit 1
  /usr/bin/nohup "$python" -B "$project_dir/start.py" --skip-import --no-open >> "$log_file" 2>&1 </dev/null &
  for ((attempt = 0; attempt < 40; attempt++)); do
    workbench_ready && break
    /bin/sleep 0.25
  done
fi

if workbench_ready; then
  /usr/bin/open "$url"
else
  printf '工作台未能启动，请检查日志：%s\n' "$log_file" >&2
  exit 1
fi
