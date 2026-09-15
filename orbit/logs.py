"""Build/deploy logs as Redis Streams: replayable from 0, then followed live."""
import redis

from . import config

_r = None
TTL_S = 7 * 24 * 3600


def r() -> redis.Redis:
    global _r
    if _r is None:
        _r = redis.Redis.from_url(config.REDIS_URL, decode_responses=True)
    return _r


def key(deployment_id: int) -> str:
    return f"logs:{deployment_id}"


def append(deployment_id: int, line: str, kind: str = "log") -> None:
    r().xadd(key(deployment_id), {"line": line.rstrip("\n"), "kind": kind}, maxlen=20000, approximate=True)


def close(deployment_id: int, status: str) -> None:
    """Sentinel entry tells SSE readers the stream is complete."""
    r().xadd(key(deployment_id), {"line": f"[orbit] deployment finished: {status}", "kind": "end"})
    r().expire(key(deployment_id), TTL_S)


def read_all(deployment_id: int) -> list[str]:
    return [f["line"] for _id, f in r().xrange(key(deployment_id)) if f.get("kind") != "end"]
