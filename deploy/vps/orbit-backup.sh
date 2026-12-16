#!/usr/bin/env bash
# Nightly backup of Orbit's Postgres, run on the VPS by orbit-backup.timer.
#
# Writes /var/backups/orbit/orbit-<UTC time>.dump (pg_dump custom format) and keeps the newest 7.
# Each dump is proven restorable: it is restored into a scratch database and the row counts of the
# main tables must match the live database, or the dump is discarded and the unit fails.
#
# These copies live on the same disk as the database: they cover mistakes and corruption, not a dead
# disk. Copy them off the box with scripts/pull-backups.sh (run on your laptop).
# Restoring: deploy/vps/orbit-restore.sh <file>
set -euo pipefail
DIR=${ORBIT_BACKUP_DIR:-/var/backups/orbit}
KEEP=${ORBIT_BACKUP_KEEP:-7}
K="k3s kubectl -n orbit-system"
PSQL="$K exec -i postgres-0 -- psql -U orbit -v ON_ERROR_STOP=1 -tAq"
TABLES="projects deployments users env_vars diagnoses"
CHECK_DB=orbit_restore_check

umask 077
mkdir -p "$DIR"
ts=$(date -u +%Y%m%dT%H%M%SZ)
tmp="$DIR/.orbit-$ts.partial"
cleanup() { rm -f "$tmp"; $PSQL -d orbit -c "DROP DATABASE IF EXISTS $CHECK_DB" >/dev/null 2>&1 || true; }
trap cleanup EXIT

counts() { for t in $TABLES; do printf '%s=%s ' "$t" "$($PSQL -d "$1" -c "SELECT count(*) FROM $t")"; done; }

# Counts are taken in the same snapshot as the dump would be only if nothing writes in between, so
# take them just before and accept the dump if it matches either the before or the after counts.
before=$(counts orbit)
$K exec postgres-0 -- nice -n 19 pg_dump -U orbit -d orbit --format=custom --compress=6 > "$tmp"
after=$(counts orbit)

$PSQL -d orbit -c "DROP DATABASE IF EXISTS $CHECK_DB" >/dev/null
$PSQL -d orbit -c "CREATE DATABASE $CHECK_DB" >/dev/null
$K exec -i postgres-0 -- pg_restore -U orbit -d "$CHECK_DB" --no-owner --exit-on-error < "$tmp"
restored=$(counts "$CHECK_DB")
if [ "$restored" != "$before" ] && [ "$restored" != "$after" ]; then
  echo "BACKUP CHECK FAILED: live [$after] restored [$restored]"; exit 1
fi

final="$DIR/orbit-$ts.dump"
mv "$tmp" "$final"
ls -1t "$DIR"/orbit-*.dump | tail -n +$((KEEP + 1)) | xargs -r rm -f
echo "backup ok: $final ($(du -h "$final" | cut -f1)), restore check passed: $restored"
echo "kept: $(ls -1 "$DIR"/orbit-*.dump | wc -l) of $KEEP"
