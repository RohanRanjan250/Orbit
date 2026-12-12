import os

import psycopg
import pytest

BASE = os.environ.get("DATABASE_URL", "postgresql://orbit:orbit@localhost:5432/orbit")
TEST_URL = BASE.rsplit("/", 1)[0] + "/orbit_test"
os.environ["DATABASE_URL"] = TEST_URL
# Separate Redis DB so test log streams never mix with a running stack's streams.
os.environ["REDIS_URL"] = os.environ.get("REDIS_URL", "redis://localhost:6379/0").rsplit("/", 1)[0] + "/15"
os.environ["ORBIT_API_TOKEN"] = "test-token"
os.environ["GITHUB_WEBHOOK_SECRET"] = "whsec"
os.environ["ORBIT_SECRET_KEY"] = "Zm9yLXRlc3RzLW9ubHktMzItYnl0ZXMtbG9uZy0xMjM="
os.environ["ANTHROPIC_API_KEY"] = ""


def _pg_available() -> bool:
    try:
        psycopg.connect(BASE, connect_timeout=2).close()
        return True
    except Exception:
        return False


PG = _pg_available()


@pytest.fixture(scope="session")
def database():
    if not PG and os.environ.get("CI"):
        pytest.fail("Postgres not reachable in CI: integration tests must run, not skip")
    if not PG:
        pytest.skip("Postgres not reachable; run tests with `docker compose run --rm api pytest`")
    with psycopg.connect(BASE, autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = 'orbit_test'").fetchone():
            c.execute("CREATE DATABASE orbit_test")
    from orbit import db
    db.migrate()
    return db


@pytest.fixture
def clean(database):
    from orbit import logs
    logs.r().flushdb()  # test Redis DB 15: log streams and rate-limit counters
    with database.pool().connection() as c:
        c.execute("TRUNCATE projects, deployments, build_jobs, webhook_deliveries, job_runs, diagnoses, "
                  "deployment_logs, env_vars RESTART IDENTITY CASCADE")
    return database


@pytest.fixture
def project(clean):
    with clean.pool().connection() as c:
        return c.execute("""INSERT INTO projects (name, repo_url, repo_full_name)
                            VALUES ('demo', 'dir:/samples/hello-node', 'me/demo') RETURNING *""").fetchone()
