#!/usr/bin/env bash
# Ship the committed code to the VPS and roll Orbit out there.
#
#   export VPS=root@<your-vps-ip>      # once per terminal (keep the IP out of the repo)
#   scripts/deploy-vps.sh
#
# Order: tests -> Meraya health -> copy HEAD -> build on one pinned CPU -> rollout -> Meraya health.
# Only committed code is shipped (git archive HEAD), so half-finished edits never reach the server.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${VPS:?set VPS=root@<your-vps-ip>}"

if [ -n "$(git status --porcelain -- orbit scripts deploy Dockerfile requirements.txt)" ]; then
  echo "Uncommitted changes in shipped files. Commit them first (only HEAD is deployed)."; exit 1
fi

echo "==> tests"
docker compose run --rm -v "$PWD:/app" api pytest -q -p no:cacheprovider 2>&1 | tail -1

echo "==> Meraya before"
bash deploy/vps/meraya-health.sh | tail -1

echo "==> copy $(git rev-parse --short HEAD) to the VPS"
git archive --format=tar HEAD | ssh "$VPS" 'tar -x -C /opt/orbit'

echo "==> build + rollout on the VPS"
ssh "$VPS" 'cd /opt/orbit && ORBIT_BUILDER=orbit-lowprio bash scripts/k8s-up.sh server 2>&1 | tail -3'

echo "==> Meraya after"
bash deploy/vps/meraya-health.sh | tail -1

echo "==> Orbit"
curl -fsS https://ownorbit.tech/healthz && echo
