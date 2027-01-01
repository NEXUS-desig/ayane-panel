#!/usr/bin/env bash
# Ayane Panel one-click installer / upgrader / uninstaller for Linux.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/NEXUS-desig/ayane-panel/main/install.sh | sudo bash
#   sudo bash install.sh [options]          # from a checkout: installs this copy
#   sudo bash install.sh --upgrade          # update code, keep config/data, restart service
#   sudo bash install.sh --uninstall [--purge]
#
# Options:
#   --prefix DIR        code directory            (default: /opt/ayane-panel)
#   --config-dir DIR    config/data directory     (default: /etc/ayane-panel)
#   --port PORT         listen port for a NEW config (default: 8098)
#   --host HOST         listen address for a NEW config (default: 0.0.0.0)
#   --password PW       admin password (new config: default random; existing config: reset password)
#   --user USER         account the systemd service runs as (default: root)
#   --no-service        do not create/start the systemd service
#   --tarball URL       source tarball URL (also env AYANE_PANEL_TARBALL)
#   --upgrade           keep existing config/data, update code and restart the service
#   --uninstall         stop/disable/remove the service and the code directory
#   --purge             with --uninstall: also delete the config/data directory
#   -h, --help          show this help
set -euo pipefail

DEFAULT_TARBALL="https://github.com/NEXUS-desig/ayane-panel/archive/refs/heads/main.tar.gz"
PREFIX="/opt/ayane-panel"
CONFIG_DIR="/etc/ayane-panel"
PORT=""
HOST=""
PASSWORD=""
RUN_USER="root"
SERVICE_NAME="ayane-panel"
NO_SERVICE=0
ACTION="install"
PURGE=0
TARBALL="${AYANE_PANEL_TARBALL:-$DEFAULT_TARBALL}"

usage() {
  sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX="${2:-}"; shift 2 ;;
    --prefix=*) PREFIX="${1#*=}"; shift ;;
    --config-dir) CONFIG_DIR="${2:-}"; shift 2 ;;
    --config-dir=*) CONFIG_DIR="${1#*=}"; shift ;;
    --port) PORT="${2:-}"; shift 2 ;;
    --port=*) PORT="${1#*=}"; shift ;;
    --host) HOST="${2:-}"; shift 2 ;;
    --host=*) HOST="${1#*=}"; shift ;;
    --password) PASSWORD="${2:-}"; shift 2 ;;
    --password=*) PASSWORD="${1#*=}"; shift ;;
    --user) RUN_USER="${2:-}"; shift 2 ;;
    --user=*) RUN_USER="${1#*=}"; shift ;;
    --no-service) NO_SERVICE=1; shift ;;
    --tarball) TARBALL="${2:-}"; shift 2 ;;
    --tarball=*) TARBALL="${1#*=}"; shift ;;
    --upgrade) ACTION="upgrade"; shift ;;
    --uninstall) ACTION="uninstall"; shift ;;
    --purge) PURGE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1 (use --help)" >&2; exit 2 ;;
  esac
done

log() { printf '\033[1;38;5;208m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }
die() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Please run as root (sudo bash install.sh)"

PREFIX="${PREFIX%/}"
CONFIG_DIR="${CONFIG_DIR%/}"
[ -n "$PREFIX" ] && [ "$PREFIX" != "/" ] || die "invalid --prefix: '$PREFIX'"
[ -n "$CONFIG_DIR" ] && [ "$CONFIG_DIR" != "/" ] || die "invalid --config-dir: '$CONFIG_DIR'"

has_systemd=0
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  has_systemd=1
fi
UNIT_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------
if [ "$ACTION" = "uninstall" ]; then
  if [ "$has_systemd" = 1 ]; then
    log "Stopping and disabling ${SERVICE_NAME}.service"
    systemctl disable --now "$SERVICE_NAME" >/dev/null 2>&1 || true
    rm -f "$UNIT_FILE"
    systemctl daemon-reload >/dev/null 2>&1 || true
  fi
  if [ -d "$PREFIX" ]; then
    log "Removing code directory $PREFIX"
    rm -rf "$PREFIX"
  fi
  if [ "$PURGE" = 1 ] && [ -d "$CONFIG_DIR" ]; then
    log "Removing config/data directory $CONFIG_DIR"
    rm -rf "$CONFIG_DIR"
  fi
  echo "Ayane Panel uninstalled."
  [ "$PURGE" = 1 ] || echo "(Config/data kept in $CONFIG_DIR — add --purge to remove it.)"
  exit 0
fi

# ---------------------------------------------------------------------------
# Python check
# ---------------------------------------------------------------------------
PYBIN="$(command -v python3 2>/dev/null || true)"
[ -n "$PYBIN" ] || die "python3 not found. Please install Python 3.9+ first (apt install python3)."
"$PYBIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || die "Python 3.9+ is required (found: $("$PYBIN" -V 2>&1))"

# ---------------------------------------------------------------------------
# Fetch source (local checkout if this script sits next to panel.py, else tarball)
# ---------------------------------------------------------------------------
SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/panel.py" ] && [ -d "$SCRIPT_DIR/ayane_panel" ]; then
  SRC_MODE="local"
  log "Installing from local checkout: $SCRIPT_DIR"
else
  SRC_MODE="download"
  log "Downloading Ayane Panel: $TARBALL"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$TARBALL" -o "$TMP/src.tar.gz" || die "download failed: $TARBALL"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$TMP/src.tar.gz" "$TARBALL" || die "download failed: $TARBALL"
  else
    die "curl or wget is required to download the source"
  fi
  tar -xzf "$TMP/src.tar.gz" -C "$TMP" || die "failed to extract tarball"
  SRCDIR="$(find "$TMP" -maxdepth 2 -name panel.py -printf '%h\n' 2>/dev/null | head -n 1 || true)"
  [ -n "$SRCDIR" ] || die "panel.py not found in downloaded archive"
  log "Installing into $PREFIX"
fi

mkdir -p "$PREFIX"
if [ "$SRC_MODE" = "local" ]; then
  tar -C "$SCRIPT_DIR" \
    --exclude=.git --exclude=.superpowers --exclude=data --exclude=config.json \
    --exclude=__pycache__ --exclude='*.pyc' -cf - . | tar -C "$PREFIX" -xf -
else
  cp -a "$SRCDIR/." "$PREFIX/"
fi

# ---------------------------------------------------------------------------
# Configuration (/etc/ayane-panel/config.json by default)
# ---------------------------------------------------------------------------
mkdir -p "$CONFIG_DIR"
CONFIG_FILE="$CONFIG_DIR/config.json"
NEW_CONFIG=0
SHOW_PASSWORD=""

gen_password() {
  "$PYBIN" -c 'import secrets, string; a = string.ascii_letters + string.digits; print("".join(secrets.choice(a) for _ in range(16)))'
}

patch_config() {
  # patch_config <host> <port>
  "$PYBIN" - "$CONFIG_FILE" "$1" "$2" <<'PYEOF'
import json, sys
path, host, port = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, encoding="utf-8") as f:
    data = json.load(f)
if host:
    data["host"] = host
if port:
    data["port"] = int(port)
with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
    f.write("\n")
PYEOF
}

if [ ! -f "$CONFIG_FILE" ]; then
  if [ -z "$PASSWORD" ]; then
    PASSWORD="$(gen_password)"
  fi
  "$PYBIN" "$PREFIX/panel.py" --config "$CONFIG_FILE" --set-password admin --password "$PASSWORD" >/dev/null \
    || die "failed to create config: $CONFIG_FILE"
  NEW_CONFIG=1
  SHOW_PASSWORD="$PASSWORD"
  if [ -n "$HOST" ] || [ -n "$PORT" ]; then
    patch_config "$HOST" "$PORT"
  fi
  log "Created config: $CONFIG_FILE"
else
  log "Existing config found: $CONFIG_FILE (kept)"
  if [ -n "$PASSWORD" ]; then
    "$PYBIN" "$PREFIX/panel.py" --config "$CONFIG_FILE" --set-password admin --password "$PASSWORD" >/dev/null \
      || die "failed to update password"
    SHOW_PASSWORD="$PASSWORD"
  fi
  if [ -n "$HOST" ] || [ -n "$PORT" ]; then
    patch_config "$HOST" "$PORT"
  fi
fi

EFF_PORT="$("$PYBIN" -c 'import json,sys; d=json.load(open(sys.argv[1],encoding="utf-8")); print(d.get("port") or 8098)' "$CONFIG_FILE")"
EFF_HOST="$("$PYBIN" -c 'import json,sys; d=json.load(open(sys.argv[1],encoding="utf-8")); print(d.get("host") or "0.0.0.0")' "$CONFIG_FILE")"

# ---------------------------------------------------------------------------
# systemd service
# ---------------------------------------------------------------------------
STARTED=0
if [ "$NO_SERVICE" = 1 ]; then
  :
elif [ "$has_systemd" = 1 ]; then
  log "Installing systemd unit: $UNIT_FILE"
  cat > "$UNIT_FILE" <<EOF
[Unit]
Description=Ayane Panel - cross-platform (Linux/Windows) ops web panel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${PREFIX}
ExecStart=${PYBIN} ${PREFIX}/panel.py --config ${CONFIG_FILE}
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
  if [ "$RUN_USER" != "root" ]; then
    chown -R "$RUN_USER" "$CONFIG_DIR" 2>/dev/null || true
  fi
  systemctl daemon-reload
  systemctl enable "$SERVICE_NAME" >/dev/null 2>&1 || true
  systemctl restart "$SERVICE_NAME" || die "failed to start $SERVICE_NAME (see: journalctl -u $SERVICE_NAME -n 50)"
  STARTED=1
else
  warn "systemd is not running; skipping service setup. Start manually: $PYBIN $PREFIX/panel.py --config $CONFIG_FILE"
fi

health_check() {
  local url="http://127.0.0.1:${EFF_PORT}/api/health"
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 2 "$url" >/dev/null 2>&1
  elif command -v wget >/dev/null 2>&1; then
    wget -q -T 2 -O /dev/null "$url" >/dev/null 2>&1
  else
    "$PYBIN" - "$url" >/dev/null 2>&1 <<'PYEOF'
import sys, urllib.request
urllib.request.urlopen(sys.argv[1], timeout=2).read()
PYEOF
  fi
}

if [ "$STARTED" = 1 ]; then
  log "Waiting for the panel to become ready ..."
  READY=0
  for _ in $(seq 1 20); do
    if health_check; then READY=1; break; fi
    sleep 1
  done
  if [ "$READY" != 1 ]; then
    warn "Panel did not answer on http://127.0.0.1:${EFF_PORT}/api/health — check: journalctl -u ${SERVICE_NAME} -n 50"
  fi
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
echo
echo "============================================================"
if [ "$ACTION" = "upgrade" ]; then
  echo " Ayane Panel upgraded"
else
  echo " Ayane Panel installed and started"
fi
echo "============================================================"
IPS="$(hostname -I 2>/dev/null | tr '\n' ' ' || true)"
if [ -n "${IPS// /}" ]; then
  for ip in $IPS; do
    case "$ip" in
      *:*) echo "  URL:      http://[${ip}]:${EFF_PORT}/" ;;
      *)   echo "  URL:      http://${ip}:${EFF_PORT}/" ;;
    esac
  done
fi
echo "  URL:      http://127.0.0.1:${EFF_PORT}/  (listen ${EFF_HOST}:${EFF_PORT})"
echo "  Username: admin"
if [ -n "$SHOW_PASSWORD" ]; then
  echo "  Password: ${SHOW_PASSWORD}   (shown once — save it now)"
elif [ "$NEW_CONFIG" = 1 ]; then
  echo "  Password: (set by you)"
else
  echo "  Password: (unchanged — existing config)"
fi
echo "  Code:     ${PREFIX}"
echo "  Config:   ${CONFIG_FILE}  (data in ${CONFIG_DIR}/data)"
if [ "$STARTED" = 1 ]; then
  echo "  Service:  systemctl status ${SERVICE_NAME}   logs: journalctl -u ${SERVICE_NAME} -f"
else
  echo "  Start:    ${PYBIN} ${PREFIX}/panel.py --config ${CONFIG_FILE}"
fi
echo "  Upgrade:  sudo bash install.sh --upgrade"
echo "  Uninstall: sudo bash install.sh --uninstall [--purge]"
echo
