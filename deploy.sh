#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="/opt/margarine7"
SERVICE="margarine7.service"
VENV_PIP="$APP_DIR/venv/bin/pip"

cd "$APP_DIR"

if [[ ! -d .git ]]; then
  echo "Error: $APP_DIR is not a Git checkout; deploy aborted." >&2
  exit 1
fi
if [[ ! -x "$VENV_PIP" ]]; then
  echo "Error: virtualenv pip not found at $VENV_PIP; deploy aborted." >&2
  exit 1
fi
if [[ ! -f requirements.txt ]]; then
  echo "Error: requirements.txt is missing; deploy aborted." >&2
  exit 1
fi

echo "Updating source..."
git pull --ff-only origin main

echo "Installing Python dependencies..."
"$VENV_PIP" install -r requirements.txt

echo "Restarting $SERVICE..."
if [[ "$(id -u)" -eq 0 ]]; then
  systemctl restart "$SERVICE"
else
  sudo -n systemctl restart "$SERVICE"
fi

systemctl --no-pager --full status "$SERVICE"
