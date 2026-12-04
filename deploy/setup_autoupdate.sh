#!/usr/bin/env bash
# Run from your Mac: bash deploy/setup_autoupdate.sh
# Installs a 5-minute timer on sbm-1 that deploys new commits on main (read-only GitHub deploy key).
# Then add the printed key at https://github.com/benakoka/sports-betting-model/settings/keys/new (read-only).
ssh sbm-1 'bash -s' <<'EOF'
set -e
command -v git >/dev/null || apt-get install -y -q git
[ -f /root/.ssh/sbm_deploy ] || ssh-keygen -q -t ed25519 -N "" -C sbm-1-deploy -f /root/.ssh/sbm_deploy
grep -q "Host github-sbm" /root/.ssh/config 2>/dev/null || printf 'Host github-sbm\n  HostName github.com\n  User git\n  IdentityFile /root/.ssh/sbm_deploy\n  IdentitiesOnly yes\n  StrictHostKeyChecking accept-new\n' >> /root/.ssh/config
cat >/usr/local/bin/sbm-autoupdate <<'X'
#!/usr/bin/env bash
# Every 5 min: if main on GitHub has a new commit, install it and restart the services.
set -euo pipefail
exec 9>/run/sbm-autoupdate.lock; flock -n 9 || exit 0
SRC=/root/sbm-src
[ -d $SRC/.git ] || git clone -q git@github-sbm:benakoka/sports-betting-model.git $SRC
cd $SRC && git fetch -q origin main
new=$(git rev-parse origin/main); old=$(cat /root/.sbm-deployed 2>/dev/null || true)
[ "$new" = "$old" ] && exit 0
git cat-file -e "$new:src/sbm/dashboard/server.py" 2>/dev/null || { echo "main has no dashboard yet, skipping"; exit 0; }
git reset -q --hard "$new"
git archive --prefix=sports-betting-model/ -o /root/sbm.tar.gz "$new"
bash deploy/setup_server.sh /root/sbm.tar.gz
echo "$new" > /root/.sbm-deployed
echo "deployed $new"
X
chmod +x /usr/local/bin/sbm-autoupdate
printf '[Unit]\nDescription=Deploy new commits on main\nAfter=network-online.target\n[Service]\nType=oneshot\nEnvironment=HOME=/root\nExecStart=/usr/local/bin/sbm-autoupdate\n' >/etc/systemd/system/sbm-autoupdate.service
printf '[Unit]\nDescription=Check GitHub for updates every 5 min\n[Timer]\nOnBootSec=2min\nOnUnitActiveSec=5min\n[Install]\nWantedBy=timers.target\n' >/etc/systemd/system/sbm-autoupdate.timer
systemctl daemon-reload && systemctl enable --now sbm-autoupdate.timer
echo; echo "=== Copy the line below into GitHub ==="; cat /root/.ssh/sbm_deploy.pub
EOF
