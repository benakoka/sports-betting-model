#!/usr/bin/env bash
# Run as root by sbm-watch.timer. The check itself runs as sbm; root only restarts
# the one service it names, and only from this list.
#   touch /etc/sbm-watch-no-restart    check and record, but never restart (maintenance)
set -euo pipefail
cd /opt/sports-betting-model
svc=$(runuser -u sbm -- nice -n 5 .venv/bin/python -m sbm.watch)
case "$svc" in
  "") exit 0 ;;
  sbm-logger|sbm-news|sbm-live|sbm-paper|sbm-dashboard) ;;
  *) echo "unexpected output: $svc" >&2; exit 1 ;;
esac
if [ -e /etc/sbm-watch-no-restart ]; then echo "$svc is stale; restarts are switched off"; exit 0; fi
systemctl is-enabled --quiet "$svc" || { echo "$svc is stale but disabled; leaving it"; exit 0; }
echo "$svc is stale: restarting it"
systemctl restart "$svc"
