"""Integration tests against a real Postgres (not SQLite: SKIP LOCKED and partial indexes matter)."""
import threading

import psycopg
import pytest

from orbit import jobqueue, states


def test_each_job_runs_exactly_once_under_concurrency(clean):
    pool = clean.pool()
    n_jobs, n_workers = 200, 10
    with pool.connection() as c:
        for _ in range(n_jobs):
            jobqueue.enqueue(c, "noop")

    def worker(name):
        while True:
            with pool.connection() as c:
                job = jobqueue.claim(c, name)
                if not job:
                    return
                c.execute("INSERT INTO job_runs (job_id, worker) VALUES (%s, %s)", (job["id"], name))
                jobqueue.finish(c, job["id"], "done")

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(n_workers)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    with pool.connection() as c:
        runs = c.execute("SELECT count(*) AS n, count(DISTINCT job_id) AS d, count(DISTINCT worker) AS w "
                         "FROM job_runs").fetchone()
    assert runs["n"] == n_jobs and runs["d"] == n_jobs  # 0 duplicates, 0 lost
    assert runs["w"] > 1  # work actually spread across workers


def _dep(c, project_id, env="production", status="queued"):
    return c.execute("INSERT INTO deployments (project_id, environment, branch, trigger, status) "
                     "VALUES (%s, %s, 'main', 'manual', %s) RETURNING id", (project_id, env, status)).fetchone()["id"]


def test_only_one_active_deploy_per_environment(project, clean):
    with clean.pool().connection() as c:
        a, b = _dep(c, project["id"]), _dep(c, project["id"])
        preview = _dep(c, project["id"], env="preview:feat")
        assert states.transition(c, a, "queued", "building")
        assert states.transition(c, preview, "queued", "building")  # other env is independent
    with pytest.raises(psycopg.errors.UniqueViolation):
        with clean.pool().connection() as c:
            states.transition(c, b, "queued", "building")
    with clean.pool().connection() as c:
        assert states.transition(c, a, "building", "deploying")
        assert states.transition(c, a, "deploying", "live")
        assert states.transition(c, b, "queued", "building")  # now allowed


def test_guarded_transition_loses_race(project, clean):
    with clean.pool().connection() as c:
        d = _dep(c, project["id"])
        assert states.transition(c, d, "queued", "building")
        assert not states.transition(c, d, "queued", "building")  # someone already moved it
        with pytest.raises(ValueError):
            states.transition(c, d, "building", "queued")  # never backwards


def test_reaper_requeues_then_gives_up(clean):
    with clean.pool().connection() as c:
        jid = jobqueue.enqueue(c, "noop")
    for attempt in range(1, 4):
        with clean.pool().connection() as c:
            job = jobqueue.claim(c, "dead-worker")
            assert job["id"] == jid and job["attempts"] == attempt
            c.execute("UPDATE build_jobs SET heartbeat_at = now() - interval '5 minutes' WHERE id = %s", (jid,))
            requeued, dead = jobqueue.reap(c, stale_after_s=30, max_attempts=3)
        if attempt < 3:
            assert requeued == [jid] and not dead
        else:
            assert not requeued and dead[0]["id"] == jid
