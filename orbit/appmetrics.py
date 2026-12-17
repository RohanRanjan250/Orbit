"""Per-app traffic and resource metrics, read from Prometheus (Traefik + cAdvisor series)."""
import os

import httpx

PROM = os.environ.get("ORBIT_PROMETHEUS_URL", "")


def _q(expr: str):
    r = httpx.get(f"{PROM}/api/v1/query", params={"query": expr}, timeout=5)
    r.raise_for_status()
    res = r.json()["data"]["result"]
    if not res:
        return None
    v = float(res[0]["value"][1])
    return None if v != v else v  # NaN -> None


def service_selector(project: str, environment: str) -> str:
    """Traefik names a CRD service <namespace>-<route>-<hash>@kubernetescrd (older versions used the port
    instead of a hash). PromQL regexes are anchored, and the hash or port is hex with no dash, so
    project "foo" never matches project "foo-web" or another environment's routes."""
    from .backends.k8s import env_name, ns_name
    return f'service=~"{ns_name(project)}-{env_name(environment)}-[0-9a-f]+@kubernetescrd"'


def summary(project: str, environment: str, window: str = "5m") -> dict:
    if not PROM:
        return {"available": False, "reason": "Prometheus not configured"}
    if window not in ("1m", "5m", "15m", "1h"):
        window = "5m"
    from .backends.k8s import env_name, ns_name
    ns, en = ns_name(project), env_name(environment)
    svc = service_selector(project, environment)
    try:
        rps = _q(f"sum(rate(traefik_service_requests_total{{{svc}}}[{window}]))")
        err = _q(f'sum(rate(traefik_service_requests_total{{{svc},code=~"5.."}}[{window}]))')
        p95 = _q(f"histogram_quantile(0.95, sum by (le) (rate(traefik_service_request_duration_seconds_bucket{{{svc}}}[{window}])))")
        cpu = _q(f'sum(rate(container_cpu_usage_seconds_total{{namespace="{ns}",container="app",pod=~"{en}-.*"}}[{window}]))')
        mem = _q(f'sum(container_memory_working_set_bytes{{namespace="{ns}",container="app",pod=~"{en}-.*"}})')
    except httpx.HTTPError as e:
        return {"available": False, "reason": f"Prometheus query failed: {e}"}
    return {
        "available": True, "window": window,
        "requests_per_second": round(rps, 3) if rps is not None else 0.0,
        "error_rate_5xx": round(err / rps, 4) if rps and err else 0.0,
        "p95_latency_ms": round(p95 * 1000, 1) if p95 is not None else None,
        "cpu_cores": round(cpu, 4) if cpu is not None else None,
        "memory_mb": round(mem / 1e6, 1) if mem is not None else None,
    }
