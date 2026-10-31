#!/usr/bin/env bash
# Deploy the four sample apps on the Kubernetes runtime. Usage: scripts/k8s-demo.sh [https://orbit.localhost]
set -euo pipefail
cd "$(dirname "$0")/.."
BASE=${1:-https://orbit.localhost}
T=$(grep '^ORBIT_API_TOKEN=' .env | cut -d= -f2)
api() { curl -fsSk -H "Authorization: Bearer $T" -H "Content-Type: application/json" "$@"; }
for spec in "hello-node /" "hello-python /healthz" "hello-static /" "hello-docker /"; do
  set -- $spec
  id=$(api "$BASE/api/v1/projects" | python3 -c "import json,sys;print(next((p['id'] for p in json.load(sys.stdin) if p['name']=='$1'),''))")
  [ -n "$id" ] || id=$(api "$BASE/api/v1/projects" -d "{\"name\":\"$1\",\"repo_url\":\"dir:/app/samples/$1\",\"health_path\":\"$2\"}" | python3 -c "import json,sys;print(json.load(sys.stdin)['id'])")
  dep=$(api -X POST "$BASE/api/v1/projects/$id/deployments" -d '{}' | python3 -c "import json,sys;print(json.load(sys.stdin)['id'])")
  echo "$1: deployment #$dep queued"
done
