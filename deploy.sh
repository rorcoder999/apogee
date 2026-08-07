#!/usr/bin/env bash
#
# APOGEE deployment for the Arduino UNO Q.
#
# Installs the Python dependencies, registers a systemd unit that restarts on
# failure, and publishes apogee.local over Avahi.
#
#   ./deploy.sh install     first run: deps, service, mDNS
#   ./deploy.sh update      pull code changes and restart
#   ./deploy.sh sketch      compile and upload the MCU sketch
#   ./deploy.sh logs        follow the service log
#   ./deploy.sh status      health and catalogue freshness
#   ./deploy.sh uninstall   remove the service, keep the data
#
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_NAME="apogee"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
RUN_USER="${APOGEE_USER:-$(id -un)}"
PORT="${APOGEE_PORT:-8090}"
DATA_DIR="${APOGEE_DATA_DIR:-$HOME/.apogee}"
VENV="$HERE/.venv"

log()  { printf '\033[36m[apogee]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[apogee]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31m[apogee]\033[0m %s\n' "$*" >&2; exit 1; }

need_sudo() {
  if [[ $EUID -ne 0 ]] && ! sudo -n true 2>/dev/null; then
    warn "this step needs sudo; you may be prompted"
  fi
}

install_deps() {
  log "creating virtualenv at $VENV"
  python3 -m venv "$VENV" 2>/dev/null || die "python3-venv missing: apt install python3-venv"
  "$VENV/bin/pip" install --quiet --upgrade pip
  log "installing dependencies (numpy and sgp4 have aarch64 wheels, so this is quick)"
  "$VENV/bin/pip" install --quiet -r "$HERE/requirements-standalone.txt"
  mkdir -p "$DATA_DIR"
  log "data directory: $DATA_DIR"
}

install_service() {
  need_sudo
  log "writing $SERVICE_FILE"
  sudo tee "$SERVICE_FILE" >/dev/null <<UNIT
[Unit]
Description=APOGEE satellite tracking station
Documentation=file://$HERE/NOTES.md
# Want, not Require: the tracker must still come up with no network and serve
# the cached catalogue. Refusing to start offline would be exactly wrong for a
# device that gets carried into a field.
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$HERE/python
Environment=APOGEE_PORT=$PORT
Environment=APOGEE_DATA_DIR=$DATA_DIR
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV/bin/python $HERE/python/main.py

Restart=always
RestartSec=10
# Do not give up: a board that has been power cycled repeatedly, or that spent
# the night failing to reach CelesTrak, must still be running in the morning.
StartLimitIntervalSec=0

# A full-catalogue pass sweep is the memory high-water mark. 900M leaves room
# on a 2 GB board while still catching a genuine leak.
MemoryMax=900M
# The catalogue and cache live in DATA_DIR; nothing else needs writing.
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT

  sudo systemctl daemon-reload
  sudo systemctl enable "$SERVICE_NAME"
  sudo systemctl restart "$SERVICE_NAME"
  log "service enabled and started"
}

install_mdns() {
  if ! command -v avahi-daemon >/dev/null 2>&1; then
    warn "avahi-daemon not installed; apogee.local will not resolve"
    warn "  sudo apt install avahi-daemon avahi-utils"
    return
  fi
  need_sudo
  log "publishing apogee.local"
  sudo hostnamectl set-hostname apogee 2>/dev/null || \
    warn "could not set hostname; apogee.local may not resolve"
  sudo tee /etc/avahi/services/apogee.service >/dev/null <<SVC
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">APOGEE on %h</name>
  <service>
    <type>_http._tcp</type>
    <port>$PORT</port>
    <txt-record>path=/</txt-record>
  </service>
</service-group>
SVC
  sudo systemctl restart avahi-daemon || warn "could not restart avahi-daemon"
}

cmd_install() {
  install_deps
  install_service
  install_mdns
  echo
  log "APOGEE is up:  http://apogee.local:$PORT"
  log "               http://$(hostname -I 2>/dev/null | awk '{print $1}'):$PORT"
  log "First run fetches ~30 CelesTrak groups with 2.5 s spacing, then computes"
  log "passes in the background. The UI is usable throughout."
}

cmd_update() {
  log "updating"
  git -C "$HERE" pull --ff-only || warn "git pull skipped"
  "$VENV/bin/pip" install --quiet -r "$HERE/requirements-standalone.txt"
  sudo systemctl restart "$SERVICE_NAME"
  log "restarted"
}

cmd_sketch() {
  command -v arduino-cli >/dev/null 2>&1 || die "arduino-cli not found"
  log "compiling sketch"
  arduino-cli compile --profile default "$HERE/sketch"
  log "uploading"
  arduino-cli upload --profile default "$HERE/sketch"
  log "done; restart the service so it reconnects to the Bridge"
  sudo systemctl restart "$SERVICE_NAME" 2>/dev/null || true
}

cmd_logs()   { journalctl -u "$SERVICE_NAME" -f -n 100; }

cmd_status() {
  systemctl status "$SERVICE_NAME" --no-pager || true
  echo
  log "health:"
  curl -fsS "http://127.0.0.1:$PORT/healthz" 2>/dev/null | python3 -m json.tool \
    || warn "not responding on port $PORT"
}

cmd_uninstall() {
  need_sudo
  sudo systemctl disable --now "$SERVICE_NAME" 2>/dev/null || true
  sudo rm -f "$SERVICE_FILE" /etc/avahi/services/apogee.service
  sudo systemctl daemon-reload
  log "service removed. Catalogue kept at $DATA_DIR"
}

case "${1:-install}" in
  install)   cmd_install ;;
  update)    cmd_update ;;
  sketch)    cmd_sketch ;;
  logs)      cmd_logs ;;
  status)    cmd_status ;;
  uninstall) cmd_uninstall ;;
  *)         die "usage: $0 {install|update|sketch|logs|status|uninstall}" ;;
esac
