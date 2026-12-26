#!/usr/bin/env bash
# ParaMusic audio server - macOS installer (home Mac behind Cloudflare Tunnel)
#
# Serves paramusic-audio on http://127.0.0.1:8787 and publishes it at
# https://audio.chardivariyeman.ir through the Cloudflare Tunnel "paramusic-audio".
# Both run as LaunchAgents (start at login, restart automatically).
#
# Safe to re-run: every step checks the current state first.
# No secrets are stored in this script. The API secret is asked for once
# (hidden input) and saved to ~/.paramusic-audio/env (chmod 600).
#
# Usage:  bash install-macos.sh

set -euo pipefail

REPO_URL="https://github.com/macsword/paramusic-audio.git"
APP_DIR="$HOME/paramusic-audio"
CONF_DIR="$HOME/.paramusic-audio"
ENV_FILE="$CONF_DIR/env"
RUN_SCRIPT="$CONF_DIR/run-server.sh"
CACHE_DIR_DEFAULT="$HOME/Library/Caches/paramusic-audio"
CF_DIR="$HOME/.cloudflared"
TUNNEL_NAME="paramusic-audio"
TUNNEL_CONFIG="$CF_DIR/paramusic-audio.yml"
HOSTNAME_AUDIO="audio.chardivariyeman.ir"
PORT="8787"
LA_DIR="$HOME/Library/LaunchAgents"
SERVER_LABEL="com.macsword.paramusic-audio"
TUNNEL_LABEL="com.macsword.paramusic-tunnel"
SERVER_PLIST="$LA_DIR/$SERVER_LABEL.plist"
TUNNEL_PLIST="$LA_DIR/$TUNNEL_LABEL.plist"
LOG_DIR="$HOME/Library/Logs"
UID_NUM="$(id -u)"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
info() { printf '  • %s\n' "$*"; }
ok()   { printf '  ✓ %s\n' "$*"; }
warn() { printf '  ! %s\n' "$*"; }
die()  { printf '\n✗ %s\n' "$*" >&2; exit 1; }
step() { printf '\n'; bold "==> $*"; }

# ---------------------------------------------------------------- 1. macOS + Homebrew
step "Checking macOS and Homebrew"
[ "$(uname -s)" = "Darwin" ] || die "This installer only runs on macOS."
ok "macOS $(sw_vers -productVersion 2>/dev/null || true) ($(uname -m))"

if ! command -v brew >/dev/null 2>&1; then
  if [ -x /opt/homebrew/bin/brew ]; then
    eval "$(/opt/homebrew/bin/brew shellenv)"
  elif [ -x /usr/local/bin/brew ]; then
    eval "$(/usr/local/bin/brew shellenv)"
  fi
fi
if ! command -v brew >/dev/null 2>&1; then
  echo "Homebrew is not installed. Install it first with this command, then run this installer again:"
  echo
  echo '  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
  echo
  exit 1
fi
eval "$(brew shellenv)"
ok "Homebrew: $(brew --prefix)"

# ---------------------------------------------------------------- 2. Packages
step "Installing required packages (python, ffmpeg, node, cloudflared, git)"
brew_install_if_missing() { # $1 = command to look for, $2 = brew formula
  if command -v "$1" >/dev/null 2>&1; then
    ok "$2 already installed"
  else
    info "Installing $2 ..."
    brew install "$2"
    ok "$2 installed"
  fi
}

python_ok() { # true if $1 is python >= 3.10
  "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

PYTHON_BIN=""
for cand in "$(brew --prefix python@3.12 2>/dev/null)/bin/python3.12" python3.12 python3; do
  if command -v "$cand" >/dev/null 2>&1 && python_ok "$cand"; then
    PYTHON_BIN="$(command -v "$cand")"
    break
  fi
done
if [ -z "$PYTHON_BIN" ]; then
  info "Installing python@3.12 ..."
  brew install python@3.12
  PYTHON_BIN="$(brew --prefix python@3.12)/bin/python3.12"
fi
python_ok "$PYTHON_BIN" || die "Could not find Python 3.10 or newer."
ok "Python: $PYTHON_BIN ($("$PYTHON_BIN" -c 'import platform; print(platform.python_version())'))"

brew_install_if_missing ffmpeg ffmpeg
brew_install_if_missing node node
brew_install_if_missing git git
brew_install_if_missing cloudflared cloudflared
command -v ffprobe >/dev/null 2>&1 || warn "ffprobe not found (normally part of ffmpeg); duration checks may be skipped."

CLOUDFLARED_BIN="$(command -v cloudflared)"

# ---------------------------------------------------------------- 3. Source code
step "Getting paramusic-audio source"
if [ -d "$APP_DIR/.git" ]; then
  info "Updating existing checkout in $APP_DIR"
  git -C "$APP_DIR" fetch --quiet origin main
  git -C "$APP_DIR" checkout --quiet main 2>/dev/null || git -C "$APP_DIR" checkout --quiet -b main origin/main
  git -C "$APP_DIR" pull --ff-only --quiet origin main || warn "Could not fast-forward; keeping the current checkout."
  ok "Source updated ($(git -C "$APP_DIR" rev-parse --short HEAD))"
elif [ -e "$APP_DIR" ]; then
  die "$APP_DIR exists but is not a git checkout. Move it away and run the installer again."
else
  git clone --quiet "$REPO_URL" "$APP_DIR"
  ok "Cloned into $APP_DIR"
fi

# ---------------------------------------------------------------- 4. Virtualenv
step "Setting up Python environment"
if [ -x "$APP_DIR/.venv/bin/python" ] && python_ok "$APP_DIR/.venv/bin/python"; then
  ok "venv already exists"
else
  rm -rf "$APP_DIR/.venv"
  "$PYTHON_BIN" -m venv "$APP_DIR/.venv"
  ok "venv created"
fi
"$APP_DIR/.venv/bin/python" -m pip install --quiet --upgrade pip
"$APP_DIR/.venv/bin/python" -m pip install --quiet -r "$APP_DIR/requirements.txt"
ok "Python packages installed"

# ---------------------------------------------------------------- 5. Config dirs
step "Preparing configuration and cache folders"
mkdir -p "$CONF_DIR"
chmod 700 "$CONF_DIR"
mkdir -p "$CACHE_DIR_DEFAULT" "$LOG_DIR" "$LA_DIR"
ok "$CONF_DIR and $CACHE_DIR_DEFAULT ready"

env_has_secret() {
  [ -f "$ENV_FILE" ] && grep -Eq '^[[:space:]]*(export[[:space:]]+)?AUDIO_API_SECRET=.+' "$ENV_FILE"
}

if env_has_secret; then
  ok "AUDIO_API_SECRET already saved in $ENV_FILE (kept)"
else
  echo
  echo "Paste the audio API secret (PARAMUSIC_AUDIO_API_SECRET from your Grok Bot Vault) and press Enter."
  echo "The input is hidden."
  SECRET=""
  while [ -z "$SECRET" ]; do
    printf 'AUDIO_API_SECRET: '
    if ! IFS= read -r -s SECRET </dev/tty; then
      printf '\n'
      die "Could not read the secret."
    fi
    printf '\n'
    # trim surrounding whitespace
    SECRET="$(printf '%s' "$SECRET" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
    [ -z "$SECRET" ] && warn "Empty secret, please try again."
  done
  # single-quote for safe shell sourcing
  SECRET_Q="'$(printf '%s' "$SECRET" | sed "s/'/'\\\\''/g")'"
  umask 077
  if [ -f "$ENV_FILE" ]; then
    # keep other settings, replace any empty secret line
    grep -Ev '^[[:space:]]*(export[[:space:]]+)?AUDIO_API_SECRET=' "$ENV_FILE" > "$ENV_FILE.tmp" || true
    printf 'AUDIO_API_SECRET=%s\n' "$SECRET_Q" >> "$ENV_FILE.tmp"
    mv "$ENV_FILE.tmp" "$ENV_FILE"
  else
    cat > "$ENV_FILE" <<EOF
# ParaMusic audio server settings (sourced by run-server.sh)
AUDIO_API_SECRET=$SECRET_Q
CACHE_DIR="$CACHE_DIR_DEFAULT"
CACHE_MAX_MB=5120
DOWNLOAD_CONCURRENCY=3
PORT=$PORT
EOF
  fi
  unset SECRET SECRET_Q
  chmod 600 "$ENV_FILE"
  ok "Saved $ENV_FILE (chmod 600)"
fi
chmod 600 "$ENV_FILE"

# Make sure the non-secret defaults exist (do not override user edits).
ensure_env_key() { # $1 key, $2 value
  if ! grep -Eq "^[[:space:]]*(export[[:space:]]+)?$1=" "$ENV_FILE"; then
    printf '%s=%s\n' "$1" "$2" >> "$ENV_FILE"
  fi
}
ensure_env_key CACHE_DIR "\"$CACHE_DIR_DEFAULT\""
ensure_env_key CACHE_MAX_MB 5120
ensure_env_key DOWNLOAD_CONCURRENCY 3
ensure_env_key PORT "$PORT"
chmod 600 "$ENV_FILE"

# Optional cookies: if ~/.paramusic-audio/cookies.txt exists, use it automatically.
if [ -s "$CONF_DIR/cookies.txt" ] && ! grep -Eq '^[[:space:]]*(export[[:space:]]+)?YTDLP_COOKIES_(FILE|B64)=' "$ENV_FILE"; then
  printf 'YTDLP_COOKIES_FILE="%s"\n' "$CONF_DIR/cookies.txt" >> "$ENV_FILE"
  chmod 600 "$CONF_DIR/cookies.txt"
  ok "Found cookies.txt; yt-dlp will use it"
fi

# ---------------------------------------------------------------- 6. Wrapper
step "Writing server launcher"
cat > "$RUN_SCRIPT" <<EOF
#!/usr/bin/env bash
# Starts the ParaMusic audio server (used by the LaunchAgent $SERVER_LABEL).
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:\$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin:\$PATH"
set -a
. "$ENV_FILE"
set +a
cd "$APP_DIR"
exec "$APP_DIR/.venv/bin/uvicorn" app:app --host 127.0.0.1 --port "\${PORT:-$PORT}" --workers 1 --proxy-headers
EOF
chmod 700 "$RUN_SCRIPT"
ok "$RUN_SCRIPT"

# ---------------------------------------------------------------- 7. Cloudflare Tunnel
step "Setting up Cloudflare Tunnel"
mkdir -p "$CF_DIR"
if [ -f "$CF_DIR/cert.pem" ]; then
  ok "cloudflared is already logged in"
else
  echo "A Safari window will open. Log in to Cloudflare and click the zone: chardivariyeman.ir"
  cloudflared tunnel login
  [ -f "$CF_DIR/cert.pem" ] || die "cloudflared login did not finish (cert.pem missing)."
  ok "cloudflared login complete"
fi

tunnel_uuid() {
  # prints the UUID of the tunnel named $TUNNEL_NAME, if it exists
  cloudflared tunnel list --output json 2>/dev/null | "$PYTHON_BIN" -c '
import json, sys
name = sys.argv[1]
try:
    data = json.load(sys.stdin) or []
except Exception:
    data = []
for t in data:
    deleted = str(t.get("deleted_at") or "")
    if t.get("name") == name and not deleted.startswith("2"):
        print(t.get("id", ""))
        break
' "$TUNNEL_NAME" 2>/dev/null || true
}

TUNNEL_UUID="$(tunnel_uuid)"
if [ -z "$TUNNEL_UUID" ]; then
  # fall back to text output
  TUNNEL_UUID="$(cloudflared tunnel list 2>/dev/null | awk -v n="$TUNNEL_NAME" '$2 == n { print $1; exit }' || true)"
fi
if [ -n "$TUNNEL_UUID" ]; then
  ok "Tunnel '$TUNNEL_NAME' already exists ($TUNNEL_UUID)"
else
  info "Creating tunnel '$TUNNEL_NAME' ..."
  cloudflared tunnel create "$TUNNEL_NAME"
  TUNNEL_UUID="$(tunnel_uuid)"
  [ -z "$TUNNEL_UUID" ] && TUNNEL_UUID="$(cloudflared tunnel list 2>/dev/null | awk -v n="$TUNNEL_NAME" '$2 == n { print $1; exit }' || true)"
  [ -n "$TUNNEL_UUID" ] || die "Tunnel was created but its ID could not be found."
  ok "Tunnel created ($TUNNEL_UUID)"
fi

CRED_FILE="$CF_DIR/$TUNNEL_UUID.json"
if [ ! -f "$CRED_FILE" ]; then
  die "Tunnel credentials file not found: $CRED_FILE
If the tunnel was created on another machine, copy that file here, or delete the tunnel (cloudflared tunnel delete $TUNNEL_NAME) and re-run."
fi

cat > "$TUNNEL_CONFIG" <<EOF
# ParaMusic audio tunnel (generated by install-macos.sh)
tunnel: $TUNNEL_UUID
credentials-file: $CRED_FILE

ingress:
  - hostname: $HOSTNAME_AUDIO
    service: http://127.0.0.1:$PORT
  - service: http_status:404
EOF
chmod 600 "$TUNNEL_CONFIG"
ok "Wrote $TUNNEL_CONFIG"

if cloudflared tunnel route dns -f "$TUNNEL_NAME" "$HOSTNAME_AUDIO" >/dev/null 2>&1; then
  ok "DNS route: $HOSTNAME_AUDIO -> tunnel $TUNNEL_NAME"
else
  warn "Could not create/overwrite the DNS route for $HOSTNAME_AUDIO automatically."
  warn "If $HOSTNAME_AUDIO already points somewhere else, check the DNS record in the Cloudflare dashboard."
fi

# ---------------------------------------------------------------- 8. LaunchAgents
step "Installing LaunchAgents (start at login, auto-restart)"
launchctl_unload() { # $1 label, $2 plist
  launchctl bootout "gui/$UID_NUM/$1" >/dev/null 2>&1 || launchctl unload "$2" >/dev/null 2>&1 || true
}
launchctl_load() { # $1 plist
  launchctl bootstrap "gui/$UID_NUM" "$1" >/dev/null 2>&1 || launchctl load -w "$1"
}

launchctl_unload "$SERVER_LABEL" "$SERVER_PLIST"
launchctl_unload "$TUNNEL_LABEL" "$TUNNEL_PLIST"

cat > "$SERVER_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$SERVER_LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$RUN_SCRIPT</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$APP_DIR</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>StandardOutPath</key>
  <string>$LOG_DIR/paramusic-audio.log</string>
  <key>StandardErrorPath</key>
  <string>$LOG_DIR/paramusic-audio.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
</dict>
</plist>
EOF

cat > "$TUNNEL_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$TUNNEL_LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$CLOUDFLARED_BIN</string>
    <string>tunnel</string>
    <string>--config</string>
    <string>$TUNNEL_CONFIG</string>
    <string>run</string>
    <string>$TUNNEL_NAME</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>StandardOutPath</key>
  <string>$LOG_DIR/paramusic-tunnel.log</string>
  <key>StandardErrorPath</key>
  <string>$LOG_DIR/paramusic-tunnel.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
</dict>
</plist>
EOF
chmod 644 "$SERVER_PLIST" "$TUNNEL_PLIST"

launchctl_load "$SERVER_PLIST"
ok "Loaded $SERVER_LABEL"
launchctl_load "$TUNNEL_PLIST"
ok "Loaded $TUNNEL_LABEL"

# ---------------------------------------------------------------- 9. Health checks
step "Checking that everything is running"
sleep 4

LOCAL_OK=0
for i in 1 2 3 4 5; do
  if curl -fsS --max-time 5 "http://127.0.0.1:$PORT/health" >/tmp/paramusic-local-health.json 2>/dev/null; then
    LOCAL_OK=1
    break
  fi
  sleep 2
done

PUBLIC_OK=0
for i in 1 2 3 4 5 6; do
  if curl -fsS --max-time 8 "https://$HOSTNAME_AUDIO/health" >/tmp/paramusic-public-health.json 2>/dev/null; then
    PUBLIC_OK=1
    break
  fi
  sleep 3
done

echo
bold "================ ParaMusic audio server ================"
if [ "$LOCAL_OK" = 1 ]; then
  ok "Local server  http://127.0.0.1:$PORT/health"
  sed 's/^/      /' /tmp/paramusic-local-health.json; echo
else
  warn "Local server is NOT responding on http://127.0.0.1:$PORT/health"
  warn "See log: $LOG_DIR/paramusic-audio.log"
  tail -n 15 "$LOG_DIR/paramusic-audio.log" 2>/dev/null | sed 's/^/      /' || true
fi
if [ "$PUBLIC_OK" = 1 ]; then
  ok "Public tunnel https://$HOSTNAME_AUDIO/health"
  sed 's/^/      /' /tmp/paramusic-public-health.json; echo
else
  warn "https://$HOSTNAME_AUDIO/health is not responding yet."
  warn "DNS can take a minute; try again:  curl https://$HOSTNAME_AUDIO/health"
  warn "Tunnel log: $LOG_DIR/paramusic-tunnel.log"
  tail -n 15 "$LOG_DIR/paramusic-tunnel.log" 2>/dev/null | sed 's/^/      /' || true
fi
echo
echo "Logs:      $LOG_DIR/paramusic-audio.log"
echo "           $LOG_DIR/paramusic-tunnel.log"
echo "Settings:  $ENV_FILE"
echo "Cache:     $CACHE_DIR_DEFAULT"
echo "Uninstall: bash $APP_DIR/scripts/uninstall-macos.sh"
rm -f /tmp/paramusic-local-health.json /tmp/paramusic-public-health.json
if [ "$LOCAL_OK" = 1 ] && [ "$PUBLIC_OK" = 1 ]; then
  bold "Done. The home audio server is online."
else
  bold "Finished with warnings (see above)."
fi
