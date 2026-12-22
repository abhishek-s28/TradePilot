#!/usr/bin/env bash
# Builds the dashboard and starts it at every login. Run again after changing
# frontend code. Never touches the trading backend's service.
set -euo pipefail

LABEL="com.tradebot.frontend"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_DIR="$HOME/Library/Logs/tradebot"
UID_NUM="$(id -u)"
NODE_BIN="$(command -v node)"
LAUNCH_SCRIPT="$ROOT/scripts/run_frontend.sh"

mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"
chmod +x "$LAUNCH_SCRIPT"

cd "$ROOT/frontend"
[ -d node_modules ] || npm install
[ -f .env.local ] || cp .env.example .env.local

# Stop the old copy before rebuilding the files it is serving.
if launchctl print "gui/$UID_NUM/$LABEL" >/dev/null 2>&1; then
  launchctl bootout "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
fi
npm run build

cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$LAUNCH_SCRIPT</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>NODE_BIN</key>
    <string>$NODE_BIN</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$LOG_DIR/frontend.launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>$LOG_DIR/frontend.launchd.err.log</string>
</dict>
</plist>
PLIST

launchctl enable "gui/$UID_NUM/$LABEL"
launchctl bootstrap "gui/$UID_NUM" "$PLIST"

echo "Installed and started $LABEL"
echo "Dashboard: http://localhost:3000"
echo "Logs: $LOG_DIR/frontend.launchd.err.log"
