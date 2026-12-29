#!/bin/bash
set -e

SERVICE_NAME="shelly-wrapper"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

# --- Validate argument ---
if [ -z "$1" ]; then
    echo "Usage: $0 /path/to/your/script.py"
    exit 1
fi

SCRIPT_PATH=$(realpath "$1")

if [ ! -f "$SCRIPT_PATH" ]; then
    echo "Error: file not found: $SCRIPT_PATH"
    exit 1
fi

# --- Determine python3 path ---
PYTHON=$(which python3)
if [ -z "$PYTHON" ]; then
    echo "Error: python3 not found in PATH"
    exit 1
fi

# --- Determine the calling user (even when run with sudo) ---
RUN_AS="${SUDO_USER:-}"

USER_LINE=""
if [ -n "$RUN_AS" ]; then
    USER_LINE="User=${RUN_AS}"
fi

echo "Installing service '${SERVICE_NAME}'..."
echo "  Script : $SCRIPT_PATH"
echo "  Python : $PYTHON"
echo "  User   : ${RUN_AS:-root (no SUDO_USER set)}"

# --- Create the service file ---
cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=HTTP Proxy Wrapper
After=network.target netbird.service

[Service]
ExecStart=${PYTHON} ${SCRIPT_PATH}
Restart=on-failure
RestartSec=5
${USER_LINE}
[Install]
WantedBy=multi-user.target
EOF

echo "Service file written to $SERVICE_FILE"

# --- Enable and start ---
systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service"
systemctl start "${SERVICE_NAME}.service"

echo ""
echo "Done. Useful commands:"
echo "  sudo systemctl status  ${SERVICE_NAME}"
echo "  sudo journalctl -u ${SERVICE_NAME} -f"
echo "  sudo systemctl restart ${SERVICE_NAME}"
