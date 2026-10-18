import os

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://orbit:orbit@localhost:5432/orbit")
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
API_TOKEN = os.environ.get("ORBIT_API_TOKEN", "")
SECRET_KEY = os.environ.get("ORBIT_SECRET_KEY", "")
WEBHOOK_SECRET = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
DOMAIN = os.environ.get("ORBIT_DOMAIN", "localhost")
HTTP_PORT = int(os.environ.get("ORBIT_HTTP_PORT", "80"))
ROUTES_DIR = os.environ.get("ROUTES_DIR", "/routes")
TRAEFIK_API = os.environ.get("TRAEFIK_API", "http://traefik:8080")
TRAEFIK_CONTAINER = os.environ.get("TRAEFIK_CONTAINER", "orbit-traefik")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
DOCTOR_MODEL = os.environ.get("ORBIT_DOCTOR_MODEL", "claude-opus-5-5")
BUILD_TIMEOUT_S = int(os.environ.get("ORBIT_BUILD_TIMEOUT_S", "600"))
HEARTBEAT_S = 5
STALE_AFTER_S = 30
MAX_ATTEMPTS = 3

# --- runtime backend ---
RUNTIME = os.environ.get("ORBIT_RUNTIME", "docker")            # docker | k8s
PUBLIC_SCHEME = os.environ.get("ORBIT_PUBLIC_SCHEME", "http")   # scheme apps are reachable on
ROUTE_TLS = os.environ.get("ORBIT_ROUTE_TLS", "false") == "true"  # also create a TLS (websecure) route
REGISTRY_PUSH = os.environ.get("ORBIT_REGISTRY_PUSH", "registry.orbit-system.svc.cluster.local:5000")
REGISTRY_PULL = os.environ.get("ORBIT_REGISTRY_PULL", "localhost:30500")
BUILDKIT_ADDR = os.environ.get("ORBIT_BUILDKIT_ADDR", "tcp://buildkitd.orbit-builds.svc.cluster.local:1234")
TRAEFIK_NAMESPACE = os.environ.get("ORBIT_TRAEFIK_NAMESPACE", "kube-system")
PUBLIC_PORT_SUFFIX = os.environ.get("ORBIT_PUBLIC_PORT_SUFFIX", "" if HTTP_PORT == 80 else f":{HTTP_PORT}")
