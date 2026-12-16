#!/usr/bin/env bash
# Daily disk cleanup for Orbit on the VPS, run by orbit-gc.timer. Meraya shares this disk.
#
# The worker's cleanup job (orbit/cleanup.py) decides which registry images are no longer needed and
# deletes their manifests. This frees the actual space:
#   1. registry blobs no manifest uses any more (skipped while a deploy is in flight: GC can race a push)
#   2. images the node cached but no container uses (k3s containerd)
#   3. old Orbit control-plane images on the host Docker, and build cache older than 7 days
set -euo pipefail
K="k3s kubectl"
df_before=$(df --output=used -BM / | tail -1 | tr -dc 0-9)

busy=$($K -n orbit-system exec postgres-0 -- psql -U orbit -d orbit -tAc \
  "SELECT count(*) FROM deployments WHERE status IN ('building', 'deploying')")
if [ "$busy" = 0 ]; then
  echo "==> registry garbage-collect"
  $K -n orbit-system exec deploy/registry -- registry garbage-collect /etc/docker/registry/config.yml 2>&1 \
    | grep -E "blobs marked|eligible for deletion" | tail -2 || true
else
  echo "==> registry gc skipped: $busy deploy(s) in flight"
fi

echo "==> unused images on the node"
k3s crictl rmi --prune 2>&1 | grep -c '^Deleted' | sed 's/^/deleted: /' || true

echo "==> old orbit images on the host Docker (keeping the newest)"
docker images orbit --format '{{.CreatedAt}}|{{.Repository}}:{{.Tag}}' | sort -r | tail -n +2 | cut -d'|' -f2 \
  | xargs -r docker rmi 2>&1 | grep -c '^Untagged' | sed 's/^/removed: /' || true
docker buildx prune --builder orbit-lowprio --filter until=168h -f 2>&1 | tail -1 || true

df_after=$(df --output=used -BM / | tail -1 | tr -dc 0-9)
echo "disk used: ${df_before}M -> ${df_after}M ($(df -h --output=pcent / | tail -1 | tr -d ' ') of /)"
