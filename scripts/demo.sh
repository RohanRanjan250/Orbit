#!/usr/bin/env bash
# Create the four sample projects and deploy them. Usage: scripts/demo.sh
set -euo pipefail
cd "$(dirname "$0")/.."
T=$(grep '^ORBIT_API_TOKEN=' .env | cut -d= -f2)
api() { curl -fsS -H "Authorization: Bearer $T" -H "Content-Type: application/json" "$@"; }
for spec in "hello-node /" "hello-python /healthz" "hello-static /" "hello-docker /"; do
  set -- $spec
  id=$(api localhost:8000/api/v1/projects | python3 -c "import json,sys;print(next((p['id'] for p in json.load(sys.stdin) if p['name']=='$1'),''))")
  if [ -z "$id" ]; then
    id=$(api localhost:8000/api/v1/projects -d "{\"name\":\"$1\",\"repo_url\":\"dir:/samples/$1\",\"health_path\":\"$2\"}" \
         | python3 -c "import json,sys;print(json.load(sys.stdin)['id'])")
  fi
  dep=$(api -X POST localhost:8000/api/v1/projects/$id/deployments -d '{}' | python3 -c "import json,sys;print(json.load(sys.stdin)['id'])")
  echo "$1: deployment #$dep queued -> http://$1.localhost"
done
echo "Dashboard: http://localhost:8000 (paste the ORBIT_API_TOKEN from .env)"
