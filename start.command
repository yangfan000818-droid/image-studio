#!/bin/zsh
set -eu
cd "${0:A:h}"
label=local.yfan.z-image-turbo
url=http://127.0.0.1:7860
log="$PWD/studio.log"

ready() {
  curl --noproxy '*' -fs --max-time 2 "$url/api/status" | grep -q '"model":"Z-Image-Turbo"'
}

if ! ready; then
  if launchctl list "$label" >/dev/null 2>&1; then
    launchctl start "$label"
  else
    launchctl submit -l "$label" -o "$log" -e "$log" -- "$PWD/.venv/bin/python" -B "$PWD/server.py"
  fi
  for attempt in {1..40}; do
    if ready; then
      break
    fi
    sleep 0.25
  done
fi
if ! ready; then
  print "启动失败，请检查 7860 端口和 $log"
  exit 1
fi
print "Z-Image-Turbo  $url"
if [[ "${1:-}" != --serve-only ]]; then
  open "$url"
fi
