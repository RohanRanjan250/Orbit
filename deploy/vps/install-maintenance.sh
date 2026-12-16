#!/usr/bin/env bash
# Run on the VPS. Installs Orbit's nightly backup and daily disk cleanup as systemd timers.
# Touches nothing of Meraya's: four orbit-* unit files and /var/backups/orbit.
set -euo pipefail
cd "$(dirname "$0")"
chmod 755 orbit-backup.sh orbit-restore.sh orbit-gc.sh
install -m 644 systemd/orbit-backup.service systemd/orbit-backup.timer \
               systemd/orbit-gc.service systemd/orbit-gc.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now orbit-backup.timer orbit-gc.timer
systemctl list-timers 'orbit-*' --no-pager
