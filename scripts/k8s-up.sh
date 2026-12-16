#!/usr/bin/env bash
# Bring up Orbit on Kubernetes.
#   Local (k3d):   scripts/k8s-up.sh local
#   Existing k3s:  scripts/k8s-up.sh server   (run on the server; uses the current kubeconfig)
set -euo pipefail
cd "$(dirname "$0")/.."
MODE=${1:-local}
K=kubectl
[ -f .env ] || { echo "missing .env (copy .env.example)"; exit 1; }
set -a; . ./.env; set +a

if [ "$MODE" = local ]; then
  k3d cluster list orbit >/dev/null 2>&1 || k3d cluster create --config deploy/k3d/cluster.yaml
  export ORBIT_DOMAIN=${ORBIT_K8S_DOMAIN:-orbit.localhost} ORBIT_PUBLIC_SCHEME=https ORBIT_ROUTE_TLS=true
else
  K="k3s kubectl"
  export ORBIT_PUBLIC_SCHEME=${ORBIT_PUBLIC_SCHEME:-https} ORBIT_ROUTE_TLS=false
fi
: "${ORBIT_DOMAIN:?set ORBIT_DOMAIN}"
render() { python3 -c 'import os,sys,re;print(re.sub(r"\$\{(\w+)\}",lambda m:os.environ[m.group(1)],sys.stdin.read()))'; }

echo "==> namespaces, registry, rootless BuildKit"
$K apply -f deploy/k8s/system/namespaces.yaml -f deploy/k8s/system/registry.yaml -f deploy/k8s/builds/buildkitd.yaml

if [ "$MODE" = local ]; then
  echo "==> cert-manager + local CA wildcard for *.${ORBIT_DOMAIN}"
  helm repo add jetstack https://charts.jetstack.io >/dev/null 2>&1 || true
  helm upgrade --install cert-manager jetstack/cert-manager -n cert-manager --create-namespace \
    --set crds.enabled=true --wait --timeout 5m >/dev/null
  $K apply -f deploy/k8s/tls/local-ca.yaml
fi

echo "==> image"
# Tag by image content, so any code change gives a new tag and a real rollout.
# ORBIT_BUILDER names a buildx builder (on a shared server: one pinned to a single CPU).
if [ -n "${ORBIT_BUILDER:-}" ]; then
  docker buildx build --builder "$ORBIT_BUILDER" --load --iidfile /tmp/orbit.iid . >/dev/null
else
  docker build --iidfile /tmp/orbit.iid . >/dev/null
fi
IID=$(cat /tmp/orbit.iid)
export ORBIT_IMAGE=orbit:${IID#sha256:}
export ORBIT_IMAGE=${ORBIT_IMAGE:0:18}
docker tag "$IID" "$ORBIT_IMAGE"
if [ "$MODE" = local ]; then k3d image import "$ORBIT_IMAGE" -c orbit >/dev/null
else docker save "$ORBIT_IMAGE" | k3s ctr -n k8s.io images import - >/dev/null; fi

echo "==> secrets"
PGPASS=$($K -n orbit-system get secret orbit-env -o jsonpath='{.data.POSTGRES_PASSWORD}' 2>/dev/null | base64 -d || true)
PGPASS=${PGPASS:-$(openssl rand -hex 16)}
$K -n orbit-system create secret generic orbit-env --dry-run=client -o yaml \
  --from-literal=POSTGRES_PASSWORD="$PGPASS" \
  --from-literal=DATABASE_URL="postgresql://orbit:${PGPASS}@postgres.orbit-system.svc.cluster.local:5432/orbit" \
  --from-literal=ORBIT_API_TOKEN="$ORBIT_API_TOKEN" \
  --from-literal=ORBIT_SECRET_KEY="$ORBIT_SECRET_KEY" \
  --from-literal=GITHUB_WEBHOOK_SECRET="$GITHUB_WEBHOOK_SECRET" \
  --from-literal=ANTHROPIC_API_KEY="${ANTHROPIC_API_KEY:-}" \
  --from-literal=GITHUB_CLIENT_ID="${GITHUB_CLIENT_ID:-}" \
  --from-literal=GITHUB_CLIENT_SECRET="${GITHUB_CLIENT_SECRET:-}" \
  --from-literal=GITHUB_APP_ID="${GITHUB_APP_ID:-}" \
  --from-literal=GITHUB_APP_SLUG="${GITHUB_APP_SLUG:-}" \
  --from-literal=GITHUB_APP_PRIVATE_KEY="$( [ -n "${GITHUB_APP_PRIVATE_KEY_FILE:-}" ] && cat "$GITHUB_APP_PRIVATE_KEY_FILE" || true)" \
  --from-literal=ORBIT_ALLOWED_USERS="${ORBIT_ALLOWED_USERS:-}" \
  --from-literal=ORBIT_ADMIN_USERS="${ORBIT_ADMIN_USERS:-}" \
  --from-literal=ORBIT_DEV_LOGIN="${ORBIT_DEV_LOGIN:-}" \
  | $K apply -f - >/dev/null

echo "==> control plane"
$K apply -f deploy/k8s/system/data.yaml -f deploy/k8s/system/rbac.yaml -f deploy/k8s/system/netpol.yaml
render < deploy/k8s/system/orbit.yaml | $K apply -f -
$K -n orbit-system rollout status statefulset/postgres --timeout=180s
$K -n orbit-system rollout status deploy/api --timeout=180s
$K -n orbit-system rollout status deploy/worker --timeout=180s
$K -n orbit-builds rollout status deploy/buildkitd --timeout=180s

if [ "${ORBIT_MONITORING:-1}" = 1 ]; then
  echo "==> monitoring: Prometheus + Grafana"
  O=deploy/k8s/observability
  hash() { cat "$@" | python3 -c "import hashlib,sys;print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest()[:12])"; }
  export PROM_CONFIG_HASH=$(hash $O/prometheus.yaml)
  export GRAFANA_CONFIG_HASH=$(hash $O/grafana.yaml $O/orbit-dashboard.json)
  render < $O/prometheus.yaml | $K apply -f - >/dev/null
  # The admin password is generated once and kept in the cluster; it is never written to the repo.
  $K -n orbit-observability get secret grafana-admin >/dev/null 2>&1 || \
    $K -n orbit-observability create secret generic grafana-admin \
      --from-literal=password="$(openssl rand -base64 24 | tr -d '/+=')" >/dev/null
  $K -n orbit-observability create configmap grafana-dashboards --from-file=orbit.json=$O/orbit-dashboard.json \
    --dry-run=client -o yaml | $K apply -f - >/dev/null
  render < $O/grafana.yaml | $K apply -f - >/dev/null
  $K -n orbit-observability rollout status deploy/prometheus --timeout=180s
  $K -n orbit-observability rollout status deploy/grafana --timeout=180s
  echo "Grafana: ${ORBIT_PUBLIC_SCHEME}://grafana.${ORBIT_DOMAIN} (user admin; password:" \
       "$K -n orbit-observability get secret grafana-admin -o jsonpath='{.data.password}' | base64 -d)"
fi
echo "Orbit is up: ${ORBIT_PUBLIC_SCHEME}://${ORBIT_DOMAIN}"
