#!/usr/bin/env bash
# Update the home macOS ParaMusic audio server to the latest main and restart it.
set -euo pipefail
cd "$HOME/paramusic-audio" && git pull --ff-only && "$HOME/paramusic-audio/.venv/bin/pip" install -q -U yt-dlp -r requirements.txt
launchctl kickstart -k "gui/$(id -u)/com.macsword.paramusic-audio"
sleep 3
HEALTH="$(curl -fsS --max-time 10 http://127.0.0.1:8787/health)"
echo "$HEALTH"
if printf '%s' "$HEALTH" | grep -q '"version":"2.2.2"\|"version": "2.2.2"'; then
  echo "paramusic-audio 2.2.2 is running."
else
  echo "WARNING: health did not report version 2.2.2" >&2
  exit 1
fi
