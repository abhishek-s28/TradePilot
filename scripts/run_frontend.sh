#!/bin/bash
# Launched by com.tradebot.frontend LaunchAgent. Serves the built dashboard.
# 127.0.0.1 only: the dashboard has no login and can place and close trades.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

cd "$ROOT/frontend"
exec "${NODE_BIN:-/usr/local/bin/node}" node_modules/next/dist/bin/next start -H 127.0.0.1 -p 3000
