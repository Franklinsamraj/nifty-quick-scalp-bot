#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run with sudo: sudo bash deployment/install_ubuntu.sh" >&2
  exit 1
fi

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_DIR="/opt/nifty-quick-scalp"
SERVICE_FILE="/etc/systemd/system/nifty-quick-scalp.service"
ENV_FILE="/etc/nifty-quick-scalp.env"

id ubuntu >/dev/null 2>&1 || {
  echo "Expected the standard Lightsail user 'ubuntu'." >&2
  exit 1
}

apt-get update
apt-get install -y python3 python3-venv rsync ca-certificates
install -d -o ubuntu -g ubuntu "${INSTALL_DIR}"
rsync -a --delete \
  --exclude '.env' --exclude '.venv' --exclude 'runtime' --exclude 'logs' \
  "${SOURCE_DIR}/" "${INSTALL_DIR}/"
install -d -o ubuntu -g ubuntu "${INSTALL_DIR}/runtime" "${INSTALL_DIR}/logs"
sudo -u ubuntu python3 -m venv "${INSTALL_DIR}/.venv"
sudo -u ubuntu "${INSTALL_DIR}/.venv/bin/python" -m pip install --upgrade pip
sudo -u ubuntu "${INSTALL_DIR}/.venv/bin/python" -m pip install -e "${INSTALL_DIR}"
install -m 0644 "${INSTALL_DIR}/deployment/nifty-quick-scalp.service" "${SERVICE_FILE}"
if [[ ! -f "${ENV_FILE}" ]]; then
  install -m 0600 "${INSTALL_DIR}/deployment/nifty-quick-scalp.env.example" "${ENV_FILE}"
  echo "Created ${ENV_FILE}. Add credentials and risk values before starting."
fi
systemctl daemon-reload
systemctl enable nifty-quick-scalp.service
install -m 0644 "${INSTALL_DIR}/deployment/nifty-quick-scalp-screener.service" /etc/systemd/system/nifty-quick-scalp-screener.service
systemctl daemon-reload
systemctl enable nifty-quick-scalp-screener.service
echo "Installed. Keep TRADING_MODE=paper until live-feed validation is complete."

