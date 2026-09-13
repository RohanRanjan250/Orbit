"""A job queue in Postgres using FOR UPDATE SKIP LOCKED, with heartbeats and a reaper."""
import json

from . import config

CLAIM_SQL = """
UPDATE build_jobs
SET    status = 'running', locked_by = %(worker)s, heartbeat_at = now(), attempts = attempts + 1
WHERE  id = (
  SELECT id FROM build_jobs
  WHERE  status = 'queued' AND run_after <= now()
  ORDER  BY run_after, id
  FOR UPDATE SKIP LOCKED
  LIMIT  1
)
RETURNING *
"""


def enqueue(conn, kind: str, deployment_id: int | None = None, payload: dict | None = None) -> int:
    return conn.execute(
        "INSERT INTO build_jobs (deployment_id, kind, payload) VALUES (%s, %s, %s) RETURNING id",
        (deployment_id, kind, json.dumps(payload or {})),
    ).fetchone()["id"]


def claim(conn, worker: str):
    return conn.execute(CLAIM_SQL, {"worker": worker}).fetchone()


def heartbeat(conn, job_id: int, worker: str) -> None:
    conn.execute("UPDATE build_jobs SET heartbeat_at = now() WHERE id = %s AND locked_by = %s",
                 (job_id, worker))


def finish(conn, job_id: int, status: str) -> None:
    conn.execute("UPDATE build_jobs SET status = %s, heartbeat_at = now() WHERE id = %s",
                 (status, job_id))


def requeue_later(conn, job_id: int, seconds: float) -> None:
    """Put a job back (e.g. another deploy for the same env is active). Doesn't burn an attempt."""
    conn.execute(
        """UPDATE build_jobs SET status = 'queued', locked_by = NULL, attempts = attempts - 1,
                  run_after = now() + make_interval(secs => %s) WHERE id = %s""",
        (seconds, job_id),
    )


def reap(conn, stale_after_s: int = config.STALE_AFTER_S, max_attempts: int = config.MAX_ATTEMPTS):
    """Requeue jobs whose worker stopped heartbeating; give up after max_attempts."""
    requeued = conn.execute(
        """UPDATE build_jobs SET status = 'queued', locked_by = NULL
           WHERE status = 'running' AND heartbeat_at < now() - make_interval(secs => %s)
             AND attempts < %s RETURNING id""",
        (stale_after_s, max_attempts),
    ).fetchall()
    dead = conn.execute(
        """UPDATE build_jobs SET status = 'failed'
           WHERE status = 'running' AND heartbeat_at < now() - make_interval(secs => %s)
             AND attempts >= %s RETURNING id, deployment_id""",
        (stale_after_s, max_attempts),
    ).fetchall()
    return [r["id"] for r in requeued], dead


def depth(conn) -> int:
    return conn.execute("SELECT count(*) AS n FROM build_jobs WHERE status = 'queued'").fetchone()["n"]
