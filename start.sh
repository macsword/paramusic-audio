#!/usr/bin/env bash
set -euo pipefail

mkdir -p "${CACHE_DIR:-/tmp/pm-cache}" "${XDG_CACHE_HOME:-/tmp/yt-dlp-cache}"

# Start bgutil PO Token server in background if installed
if [ -f /opt/bgutil/server/build/main.js ]; then
  node /opt/bgutil/server/build/main.js >/tmp/bgutil.log 2>&1 &
  sleep 1
fi

exec uvicorn app:app --host 0.0.0.0 --port "${PORT:-7860}" --workers 1 --proxy-headers
