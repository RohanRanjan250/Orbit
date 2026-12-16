#!/usr/bin/env bash
# Restore Orbit's Postgres from a backup made by orbit-backup.sh. Run on the VPS.
#
#   deploy/vps/orbit-restore.sh /var/backups/orbit/orbit-<time>.dump
#
# Stops the API and workers, replaces the database contents with the dump, and starts them again.
# Running apps keep serving throughout: they don't depend on Orbit's database.
set -euo pipefail
f=${1:?usage: orbit-restore.sh <dump file>}
[ -s "$f" ] || { echo "no such dump: $f"; exit 1; }
K="k3s kubectl -n orbit-system"
read -r -p "Replace Orbit's database with $f? Type 'restore' to go on: " ok
[ "$ok" = restore ] || { echo "nothing changed"; exit 1; }

echo "==> safety copy of the current database first"
bash "$(dirname "$0")/orbit-backup.sh"

workers=$($K get deploy worker -o jsonpath='{.spec.replicas}')
$K scale deploy/api deploy/worker --replicas=0
$K wait --for=delete pod -l 'app in (orbit-api,orbit-worker)' --timeout=120s || true
echo "==> restoring"
$K exec -i postgres-0 -- pg_restore -U orbit -d orbit --clean --if-exists --no-owner --exit-on-error < "$f"
$K scale deploy/api --replicas=1
$K scale deploy/worker --replicas="${workers:-2}"
$K rollout status deploy/api --timeout=180s
$K rollout status deploy/worker --timeout=180s
echo "restored from $f"
