"""Deployment state machine.

 queued -> building -> deploying -> live -> replaced
   |          |            |
   |          +-> failed   +-> failed   (old version keeps serving)
   +-> superseded | cancelled

Every transition is a single UPDATE guarded by the expected current status, so two actors
can never both move the same deployment: the loser sees 0 rows and stops.
"""
TERMINAL = {"live", "failed", "superseded", "cancelled", "replaced"}

ALLOWED = {
    "queued": {"building", "superseded", "cancelled", "failed"},
    "building": {"deploying", "failed", "cancelled"},
    "deploying": {"live", "failed"},
    "live": {"replaced"},
}

_TIMESTAMP = {"building": "build_started_at", "deploying": "build_finished_at", "live": "live_at"}


def can_transition(src: str, dst: str) -> bool:
    return dst in ALLOWED.get(src, set())


def transition(conn, deployment_id: int, src: str, dst: str, **fields) -> bool:
    if not can_transition(src, dst):
        raise ValueError(f"illegal transition {src} -> {dst}")
    sets = ["status = %(dst)s"]
    if dst in _TIMESTAMP:
        sets.append(f"{_TIMESTAMP[dst]} = now()")
    if dst in TERMINAL and dst != "live":
        sets.append("finished_at = coalesce(finished_at, now())")
    for k in fields:
        sets.append(f"{k} = %({k})s")
    row = conn.execute(
        f"UPDATE deployments SET {', '.join(sets)} WHERE id = %(id)s AND status = %(src)s RETURNING id",
        {"id": deployment_id, "src": src, "dst": dst, **fields},
    ).fetchone()
    return row is not None
