#!/usr/bin/env bash
# Stops and removes the ParaMusic audio LaunchAgents on macOS.
# Keeps the source (~/paramusic-audio), settings (~/.paramusic-audio), cache and the Cloudflare tunnel.
set -uo pipefail

LA_DIR="$HOME/Library/LaunchAgents"
UID_NUM="$(id -u)"

remove_agent() { # $1 label
  local label="$1"
  local plist="$LA_DIR/$label.plist"
  if launchctl bootout "gui/$UID_NUM/$label" >/dev/null 2>&1; then
    echo "  ✓ Stopped $label"
  elif [ -f "$plist" ] && launchctl unload "$plist" >/dev/null 2>&1; then
    echo "  ✓ Stopped $label"
  else
    echo "  • $label was not running"
  fi
  if [ -f "$plist" ]; then
    rm -f "$plist"
    echo "  ✓ Removed $plist"
  else
    echo "  • $plist not found"
  fi
}

echo "Removing ParaMusic audio LaunchAgents..."
remove_agent "com.macsword.paramusic-audio"
remove_agent "com.macsword.paramusic-tunnel"
echo
echo "Done. Settings (~/.paramusic-audio), cache and the Cloudflare tunnel were kept."
echo "To install again: bash ~/paramusic-audio/scripts/install-macos.sh"
