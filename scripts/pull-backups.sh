#!/usr/bin/env bash
# Copy Orbit's database backups off the VPS, so a dead disk doesn't take them with it. Run on your laptop.
#
#   export VPS=root@<your-vps-ip>
#   scripts/pull-backups.sh [dest]      # default ~/orbit-backups
#
# Env var values in the dumps are encrypted with ORBIT_SECRET_KEY, which is only in /opt/orbit/.env on
# the VPS. Keep a copy of that key somewhere safe (a password manager), or they can't be decrypted.
set -euo pipefail
: "${VPS:?set VPS=root@<your-vps-ip>}"
dest=${1:-$HOME/orbit-backups}
mkdir -p "$dest" && chmod 700 "$dest"
rsync -av --chmod=F600 "$VPS:/var/backups/orbit/" "$dest/" --include='orbit-*.dump' --exclude='*'
ls -lh "$dest" | tail -n +2
