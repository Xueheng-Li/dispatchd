#!/bin/sh
# Optional macOS launchd wrapper delegating 0600 env loading to dispatchd's
# pure-Python parser (never sources arbitrary shell code from env files).
set -eu

CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/dispatchd"
ENV_FILE="${DISPATCHD_ENV_FILE:-$CONFIG_DIR/env}"

DISPATCHD_BIN="${DISPATCHD_BIN:-$(command -v dispatchd || true)}"
if [ -z "$DISPATCHD_BIN" ]; then
  echo "dispatchd binary not found in PATH ($PATH); set DISPATCHD_BIN or update PATH." >&2
  exit 127
fi

if [ "$#" -gt 0 ]; then
  exec "$DISPATCHD_BIN" "$@"
fi

if [ -f "$ENV_FILE" ] && [ ! -L "$ENV_FILE" ]; then
  exec "$DISPATCHD_BIN" serve --env-file "$ENV_FILE"
fi
exec "$DISPATCHD_BIN" serve
