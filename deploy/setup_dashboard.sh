#!/usr/bin/env bash
# Install the phone dashboard and publish it privately with Tailscale.
# Run as root on the server AFTER setup_server.sh has installed the new code:
#   bash /opt/sports-betting-model/deploy/setup_dashboard.sh
# Re-runnable. The public firewall stays SSH-only: the dashboard listens on
# 127.0.0.1 and Tailscale serves it over HTTPS to your own devices only.
set -euo pipefail
APP=/opt/sports-betting-model

echo "== dashboard service"
cp "$APP/deploy/sbm-dashboard.service" /etc/systemd/system/sbm-dashboard.service
systemctl daemon-reload
systemctl enable sbm-dashboard
systemctl restart sbm-dashboard
sleep 2
curl -fsS -o /dev/null -w "local dashboard HTTP %{http_code}\n" http://127.0.0.1:8080/api/health

echo "== tailscale"
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
systemctl enable --now tailscaled
if ! tailscale status >/dev/null 2>&1; then
  echo ">>> Open the login link below and sign in with the SAME account you use on your phone."
  tailscale up --hostname=sbm-1
fi
# Traffic arriving over Tailscale only. Nothing new is opened to the internet.
ufw allow in on tailscale0 comment 'tailnet only' >/dev/null

echo "== publish over HTTPS on the tailnet"
# The first run may print a link to enable HTTPS certificates for your tailnet.
tailscale serve --bg 8080
tailscale serve status
echo
echo "Open this on your phone (Tailscale app connected):"
echo "  https://$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
echo "== done"
