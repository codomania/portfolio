#!/usr/bin/env bash
# Portfolio dashboard – Ubuntu/Debian VM installer.
# Run from the folder that holds app.py:   ./install.sh
# Safe to re-run (updates the service, keeps your data).
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
RUN_USER="${SUDO_USER:-$USER}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
[ "$(id -u)" -eq 0 ] && [ -z "${SUDO_USER:-}" ] && { echo "Run as your normal user (the script uses sudo where needed)."; exit 1; }
PORT="${PORTFOLIO_PORT:-8765}"
TZ_NAME="${PORTFOLIO_TZ:-}"   # optional, e.g. PORTFOLIO_TZ=America/New_York ./install.sh
say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

[ -f "$APP_DIR/app.py" ] || { echo "Run this from the portfolio folder (app.py not found)."; exit 1; }

say "Installing system packages (python3-venv, curl)"
sudo apt-get update -qq
sudo apt-get install -y -qq python3 python3-venv python3-pip curl ca-certificates >/dev/null

if [ -n "$TZ_NAME" ]; then
  say "Setting time zone to $TZ_NAME"
  sudo timedatectl set-timezone "$TZ_NAME" || echo "  (couldn't set time zone – set it manually)"
fi

say "Creating Python environment and installing yfinance"
cd "$APP_DIR"
[ -d .venv ] || python3 -m venv .venv
./.venv/bin/pip install -q --upgrade pip && ./.venv/bin/pip install -q -r requirements.txt

say "Installing Tailscale (private access from your Mac and phone)"
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
if ! tailscale ip -4 >/dev/null 2>&1; then
  echo "  Sign this VM in to your Tailscale account – open the link that appears:"
  sudo tailscale up
fi
TS_IP="$(tailscale ip -4 2>/dev/null | head -1 || true)"

if [ "${HARDEN:-1}" = "1" ]; then
  say "Hardening: firewall (Tailscale-only access) + automatic security updates  [skip with HARDEN=0]"
  sudo apt-get install -y -qq ufw unattended-upgrades >/dev/null
  sudo ufw --force reset >/dev/null
  sudo ufw default deny incoming >/dev/null
  sudo ufw default allow outgoing >/dev/null
  sudo ufw allow in on tailscale0 to any port "$PORT" proto tcp >/dev/null   # dashboard, Tailscale only
  sudo ufw allow in on tailscale0 to any port 22 proto tcp >/dev/null        # ssh over Tailscale
  # keep ssh working from the libvirt host (ssh -J) – the host's NAT network(s)
  for net in $(ip -4 -o addr show | awk '{print $4}' | grep -E '^192\.168\.122\.' | sed 's/\.[0-9]*\/[0-9]*$/.0\/24/' | sort -u); do
    sudo ufw allow from "$net" to any port 22 proto tcp >/dev/null
  done
  SSH_FROM="$(echo "${SSH_CONNECTION:-}" | awk '{print $1}')"
  [ -n "$SSH_FROM" ] && sudo ufw allow from "$SSH_FROM" to any port 22 proto tcp >/dev/null   # don't cut off this session
  sudo ufw --force enable >/dev/null
  sudo dpkg-reconfigure -f noninteractive unattended-upgrades >/dev/null 2>&1 || true
  echo "  Firewall on: only Tailscale devices can reach port $PORT; ssh via Tailscale or from the VM host."
fi

say "Creating the systemd service (starts on boot, restarts if it stops)"
sudo tee /etc/systemd/system/portfolio.service >/dev/null <<EOF
[Unit]
Description=Portfolio dashboard
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$APP_DIR
Environment=PORTFOLIO_REMOTE=1
Environment=PORTFOLIO_PORT=$PORT
Environment=PORTFOLIO_WATCH=$APP_DIR/inbox
ExecStart=$APP_DIR/.venv/bin/python $APP_DIR/app.py --no-browser
Restart=always
RestartSec=5
# --- sandboxing: even if the app were exploited it can't gain root or touch the rest of the system
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$APP_DIR $RUN_HOME/.cache
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
LockPersonality=yes
RestrictRealtime=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
SystemCallArchitectures=native
CapabilityBoundingSet=
UMask=0077

[Install]
WantedBy=multi-user.target
EOF
mkdir -p "$APP_DIR/inbox" "$APP_DIR/data/realized" "$RUN_HOME/portfolio-backups" "$RUN_HOME/.cache"
sudo systemctl daemon-reload
sudo systemctl enable --now portfolio.service
sudo systemctl restart portfolio.service

say "Nightly backup of portfolio.db (keeps 30 days in ~/portfolio-backups)"
BACKUP_CMD="15 2 * * * $APP_DIR/.venv/bin/python $APP_DIR/backup.py >/dev/null 2>&1  # portfolio-backups"
{ crontab -l 2>/dev/null | grep -v "portfolio-backups" || true; echo "$BACKUP_CMD"; } | crontab -

sleep 3
if systemctl is-active --quiet portfolio.service; then
  say "Done – the dashboard is running"
  echo "  Open from your Mac or phone (Tailscale on):"
  [ -n "$TS_IP" ] && echo "     http://$TS_IP:$PORT"
  echo "     http://$(hostname):$PORT"
  echo "  Status: sudo systemctl status portfolio    Logs: journalctl -u portfolio -f"
else
  echo "The service didn't start – see: journalctl -u portfolio -n 50"
  exit 1
fi
