#!/usr/bin/env bash
# One-time (and re-runnable) setup for the sbm server. Run as root on the server:
#   bash setup_server.sh /root/sbm.tar.gz
# Idempotent: re-running with a new tarball updates the code and restarts only
# the services whose code changed (SBM_RESTART=all forces all), keeping data/ and .env.
set -euo pipefail
TARBALL="${1:-/root/sbm.tar.gz}"
APP=/opt/sports-betting-model
export DEBIAN_FRONTEND=noninteractive

echo "== packages"
apt-get update -q
apt-get install -y -q python3-venv python3-pip ufw fail2ban unattended-upgrades sqlite3 curl

echo "== ssh: keys only"
cat >/etc/ssh/sshd_config.d/00-sbm-hardening.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
EOF
sshd -t && (systemctl reload ssh || systemctl reload sshd)

echo "== firewall: only SSH in"
ufw default deny incoming
ufw default allow outgoing
ufw allow OpenSSH
ufw --force enable

echo "== automatic security updates"
dpkg-reconfigure -f noninteractive unattended-upgrades || true
systemctl enable --now fail2ban
# Security updates stay on, but must not restart our services whenever a shared library
# changes (on Dec 31 that stopped everything but the dashboard, the paper bot for ~80 s).
# They run at 2:30 AM Pacific: after the last game, before the nightly cleanup.
mkdir -p /etc/needrestart/conf.d /etc/systemd/system/apt-daily-upgrade.timer.d
cat >/etc/needrestart/conf.d/sbm.conf <<'EOF'
$nrconf{override_rc}{qr(^sbm-)} = 0;
EOF
cat >/etc/systemd/system/apt-daily-upgrade.timer.d/sbm.conf <<'EOF'
[Timer]
OnCalendar=
OnCalendar=*-*-* 02:30:00 America/Los_Angeles
RandomizedDelaySec=0
EOF
systemctl daemon-reload
systemctl restart apt-daily-upgrade.timer

echo "== swap (2 GB) for headroom"
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q /swapfile /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "== keep logs bounded"
mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=500M\n' >/etc/systemd/journald.conf.d/sbm.conf
systemctl restart systemd-journald

echo "== app user and code"
id sbm >/dev/null 2>&1 || useradd --system --create-home --home-dir /home/sbm --shell /usr/sbin/nologin sbm
mkdir -p "$APP"
tmp=$(mktemp -d)
tar -xzf "$TARBALL" -C "$tmp"
# Which files does this deploy change? Content only (-rlc, not -a): the app is chowned to sbm
# after every deploy, so comparing owner/group made every file look changed and restarted
# everything on each deploy. (The nightly archive runs as its own
# short-lived process, so changing it doesn't need the logger restarted.) Byte compare (git archive resets mtimes).
# A dashboard-only (or paper-trader-only) change must not restart the logger: every restart drops a
# few seconds of order book stream, which can't be fetched again later.
command -v rsync >/dev/null || apt-get install -y -q rsync
diff_ok=1
items=$(rsync -rlinc --delete --exclude data/ --exclude .env --exclude .venv/ "$tmp/sports-betting-model/" "$APP/") || diff_ok=0
changed=$(printf '%s\n' "$items" | awk 'NF {print $2}' | grep -Ev '/$|__pycache__|\.egg-info/|^build/' || true)
if [ "$diff_ok" = 0 ] || [ ! -d "$APP/src" ] || [ "${SBM_RESTART:-}" = all ]; then
  RESTART="sbm-logger sbm-news sbm-live sbm-dashboard sbm-paper"
elif [ -z "$changed" ]; then
  RESTART=""
else
  # Restart only the services that run the changed code. Anything not listed restarts all.
  RESTART=""
  need() { for s in "$@"; do case " $RESTART " in *" $s "*) ;; *) RESTART="$RESTART $s" ;; esac; done; }
  while IFS= read -r f; do
    case "$f" in
      src/sbm/dashboard/*|src/sbm/watch.py) need sbm-dashboard ;;
      # The paper trader's own code is only run by sbm-paper and the dashboard.
      src/sbm/paper/*) need sbm-paper sbm-dashboard ;;
      src/sbm/collector.py|src/sbm/venues/kalshi/ws.py) need sbm-logger ;;
      src/sbm/live/service.py|src/sbm/live/store.py) need sbm-live ;;
      src/sbm/news/watcher.py|src/sbm/news/store.py|src/sbm/news/sources/*) need sbm-news ;;
      src/sbm/keepalive.py|src/sbm/storage.py) need sbm-logger sbm-live sbm-news ;;
      src/sbm/archive.py|deploy/sbm-archive.*|deploy/sbm-watch.*|deploy/setup_server.sh|deploy/setup_autoupdate.sh) ;;
      tests/*|docs/*|.env.example) ;;
      */*) need sbm-logger sbm-news sbm-live sbm-dashboard sbm-paper ;;
      *.md) ;;
      *) need sbm-logger sbm-news sbm-live sbm-dashboard sbm-paper ;;
    esac
  done <<< "$changed"
fi
echo "changed files: $(printf '%s\n' "$changed" | grep -c . || true); restarting: ${RESTART:-nothing}"
# Replace code, keep data/ , .env and .venv
rsync -a --delete --exclude data/ --exclude .env --exclude .venv/ "$tmp/sports-betting-model/" "$APP/" 2>/dev/null || {
  apt-get install -y -q rsync
  rsync -a --delete --exclude data/ --exclude .env --exclude .venv/ "$tmp/sports-betting-model/" "$APP/"
}
rm -rf "$tmp"
mkdir -p "$APP/data"
[ -f "$APP/.env" ] || cp "$APP/.env.example" "$APP/.env"
chmod 600 "$APP/.env"
# Which commit is running (git archive stores it in the tarball), for /api/ping.
{ gzip -dc "$TARBALL" 2>/dev/null | git get-tar-commit-id >"$APP/data/deployed_rev" 2>/dev/null; } || true
chown -R sbm:sbm "$APP"

echo "== python env"
sudo -u sbm python3 -m venv "$APP/.venv"
sudo -u sbm "$APP/.venv/bin/pip" install -q --upgrade pip
# [model] adds numpy/pandas/scikit-learn for the prediction models the paper trader runs.
sudo -u sbm "$APP/.venv/bin/pip" install -q "$APP[model]"

echo "== systemd services"
cp "$APP/deploy/sbm-logger.service" /etc/systemd/system/sbm-logger.service
cp "$APP/deploy/sbm-news.service" /etc/systemd/system/sbm-news.service
cp "$APP/deploy/sbm-dashboard.service" /etc/systemd/system/sbm-dashboard.service
cp "$APP/deploy/sbm-live.service" /etc/systemd/system/sbm-live.service
cp "$APP/deploy/sbm-paper.service" /etc/systemd/system/sbm-paper.service
cp "$APP/deploy/sbm-archive.service" /etc/systemd/system/sbm-archive.service
cp "$APP/deploy/sbm-archive.timer" /etc/systemd/system/sbm-archive.timer
cp "$APP/deploy/sbm-watch.service" /etc/systemd/system/sbm-watch.service
cp "$APP/deploy/sbm-watch.timer" /etc/systemd/system/sbm-watch.timer
install -m 755 "$APP/deploy/sbm-watch.sh" /usr/local/bin/sbm-watch
systemctl daemon-reload
# Who gets the CPU when there isn't enough (the server is one small shared core): prices,
# scores and news before the prediction models, which can run a bit longer instead.
systemctl set-property sbm-logger.service CPUWeight=1000
systemctl set-property sbm-live.service CPUWeight=500
systemctl set-property sbm-news.service CPUWeight=300
systemctl set-property sbm-dashboard.service CPUWeight=300
systemctl set-property sbm-paper.service CPUWeight=100
systemctl enable sbm-logger sbm-news sbm-live sbm-dashboard sbm-paper
# Touch /etc/sbm-archive-timer-off to keep the nightly cleanup off across deploys.
# One time: the Dec 31 marker was set while the archive had no safety stops. Now
# it stops itself (WAL, free space, noon PT), so clear that marker once.
if [ -e /etc/sbm-archive-timer-off ] && [ ! -e /etc/sbm-archive-guarded ]; then
  rm -f /etc/sbm-archive-timer-off
fi
touch /etc/sbm-archive-guarded
# No cleanup from 10 AM PT on (betting opens ~11 AM for afternoon games); runs that started before the
# 10 AM safety stop existed are stopped here. Stopping mid-run is safe: it resumes.
if [ "$(TZ=America/Los_Angeles date +%-H)" -ge 10 ] && systemctl is-active sbm-archive 2>/dev/null | grep -qE "^(active|activating)$"; then
  systemctl stop sbm-archive || true
fi
if [ -e /etc/sbm-archive-timer-off ]; then
  systemctl disable --now sbm-archive.timer 2>/dev/null || true
else
  systemctl enable --now sbm-archive.timer
fi
[ -n "$RESTART" ] && systemctl restart $RESTART
systemctl enable --now sbm-watch.timer

echo "== Kalshi reachability from this server"
curl -s -o /dev/null -w "exchange/status HTTP %{http_code}\n" https://external-api.kalshi.com/trade-api/v2/exchange/status || true

# The code is in and running from here on. What follows only prints a report: a busy
# database must not make the whole deploy count as failed and start over.
set +e
sleep 20
systemctl --no-pager status sbm-logger | head -15
journalctl -u sbm-logger --no-pager -n 30
systemctl --no-pager status sbm-news | head -10
sudo -u sbm bash -c "cd $APP && .venv/bin/sbm news status"
systemctl --no-pager status sbm-live | head -10
echo "== ESPN game summary reachability (live feed cross-check)"
curl -s -o /dev/null -w "espn scoreboard HTTP %{http_code}\n" https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard || true
sudo -u sbm bash -c "cd $APP && .venv/bin/sbm live status"
systemctl --no-pager status sbm-paper | head -10
sudo -u sbm bash -c "cd $APP && .venv/bin/sbm paper status | head -30" || true
systemctl list-timers sbm-archive.timer --no-pager | head -3 || true
sudo -u sbm bash -c "cd $APP && .venv/bin/sbm archive status" || true
curl -s -o /dev/null -w "dashboard HTTP %{http_code}\n" http://127.0.0.1:8080/api/health || true
echo "== done"
