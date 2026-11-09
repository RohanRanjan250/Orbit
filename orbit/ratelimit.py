"""Fixed-window rate limits in Redis, keyed by the real client IP (Cloudflare / proxy aware)."""
import time

from fastapi import HTTPException, Request

from . import logs

LIMITS = {"auth": (20, 60), "write": (120, 60), "webhook": (600, 60)}


def client_ip(request: Request) -> str:
    # Behind Cloudflare -> nginx -> Traefik. Traefik only trusts forwarded headers from the proxy hops,
    # so X-Forwarded-For's first entry is the real client; CF-Connecting-IP wins when present.
    cf = request.headers.get("cf-connecting-ip")
    if cf:
        return cf.strip()
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check(request: Request, bucket: str, key: str | None = None) -> None:
    limit, window = LIMITS[bucket]
    ident = key or client_ip(request)
    k = f"rl:{bucket}:{ident}:{int(time.time() // window)}"
    try:
        n = logs.r().incr(k)
        if n == 1:
            logs.r().expire(k, window)
    except Exception:
        return  # never take the API down because Redis is unhappy
    if n > limit:
        raise HTTPException(429, "rate limit exceeded", headers={"Retry-After": str(window)})
