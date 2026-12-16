"""Cleanup job: stale previews and registry pruning, against real Postgres and a fake registry."""
import httpx

from orbit import cleanup, jobqueue

REG = "localhost:30500/orbit/demo"


def dep(c, project_id, env="production", status="replaced", image=None, days_ago=0, rollback_of=None):
    return c.execute(
        """INSERT INTO deployments (project_id, environment, branch, trigger, status, image_id, rollback_of, queued_at)
           VALUES (%s, %s, %s, 'push', %s, %s, %s, now() - make_interval(days => %s)) RETURNING id""",
        (project_id, env, env.split(":")[-1], status, image, rollback_of, days_ago)).fetchone()["id"]


def test_only_stale_live_previews_are_retired(project, clean):
    pid = project["id"]
    with clean.pool().connection() as c:
        old = dep(c, pid, "preview:old", "live", days_ago=8)
        dep(c, pid, "preview:fresh", "live", days_ago=8)
        dep(c, pid, "preview:fresh", "failed", days_ago=1)   # a recent push counts, even a failed one
        dep(c, pid, "preview:dead", "failed", days_ago=30)   # nothing live: nothing to tear down
        dep(c, pid, "preview:busy", "live", days_ago=9)
        dep(c, pid, "preview:busy", "building", days_ago=9)  # in flight: leave it alone
        dep(c, pid, "production", "live", days_ago=100)      # production is never a preview

    assert cleanup.run_once(clean.pool().connection) == {"previews": ["demo/preview:old"], "images": []}
    with clean.pool().connection() as c:
        assert c.execute("SELECT status FROM deployments WHERE id = %s", (old,)).fetchone()["status"] == "replaced"
        job = jobqueue.claim(c, "t")
        assert job["kind"] == "teardown" and job["payload"] == {"project": "demo", "environment": "preview:old"}
        assert jobqueue.claim(c, "t") is None
    assert cleanup.run_once(clean.pool().connection)["previews"] == []   # second pass: nothing left


def test_another_worker_holding_the_lock_skips_the_pass(clean):
    with clean.pool().connection() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (cleanup.LOCK_KEY,))
        assert cleanup.run_once(clean.pool().connection) is None


class FakeRegistry:
    def __init__(self, tags: dict[str, str]):
        self.tags, self.deleted = dict(tags), []

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/v2/_catalog":   # two pages, like a registry with more repos than n
            assert int(req.url.params["n"]) <= 1000, "registry rejects n > 1000"
            if req.url.params.get("last") == "orbit/demo":
                return httpx.Response(200, json={"repositories": ["other/thing"]})
            return httpx.Response(200, json={"repositories": ["orbit/demo"]},
                                  headers={"Link": '</v2/_catalog?last=orbit/demo&n=1>; rel="next"'})
        if path == "/v2/orbit/demo/tags/list":
            return httpx.Response(200, json={"name": "orbit/demo", "tags": list(self.tags)})
        ref = path.rsplit("/", 1)[1]
        if req.method == "HEAD":
            assert "oci.image.index" in req.headers["Accept"]
            return httpx.Response(200, headers={"Docker-Content-Digest": self.tags[ref]}) if ref in self.tags else httpx.Response(404)
        if req.method == "DELETE":
            self.deleted.append(ref)
            self.tags = {t: d for t, d in self.tags.items() if d != ref}
            return httpx.Response(202)
        raise AssertionError(f"unexpected {req.method} {path}")


def test_registry_keeps_what_can_still_be_rolled_back_to(project, clean):
    pid = project["id"]
    with clean.pool().connection() as c:
        ids = [dep(c, pid, image=f"{REG}@sha256:{i}") for i in range(8)]          # 0 oldest .. 7 newest
        c.execute("UPDATE deployments SET status = 'live' WHERE id = %s", (ids[7],))
        rb = dep(c, pid, status="queued", rollback_of=ids[0])                     # a queued rollback needs #0
        building = dep(c, pid, status="building")                                 # pushed, image not recorded yet
        failed = dep(c, pid, status="failed", image=f"{REG}@sha256:f")
    tags = {f"d{i}": f"sha256:{n}" for n, i in enumerate(ids)}
    tags |= {f"d{rb}": "sha256:0", f"d{building}": "sha256:new", f"d{failed}": "sha256:f",
             "d999999": "sha256:gone", "latest": "sha256:1"}
    reg = FakeRegistry(tags)
    http = httpx.Client(base_url="http://registry", transport=httpx.MockTransport(reg.handler))

    out = cleanup.run_once(clean.pool().connection, http)
    # keep 5 newest that went live (3..7), #0 for the rollback, and the in-flight build;
    # delete #1 and #2, the failed deploy's image, and an image whose deployment no longer exists.
    # #1 is also tagged "latest", which is not ours to judge, but it shares the digest, so it goes too.
    assert sorted(reg.deleted) == ["sha256:1", "sha256:2", "sha256:f", "sha256:gone"]
    assert len(out["images"]) == 4
    with clean.pool().connection() as c:
        pruned = {r["id"] for r in c.execute("SELECT id FROM deployments WHERE image_pruned_at IS NOT NULL")}
    assert pruned == {ids[1], ids[2], failed}


def test_rollback_to_pruned_image_is_refused(project, clean, monkeypatch):
    from fastapi.testclient import TestClient
    from orbit import api as api_mod, config
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    with clean.pool().connection() as c:
        d = dep(c, project["id"], image=f"{REG}@sha256:1")
        c.execute("UPDATE deployments SET image_pruned_at = now() WHERE id = %s", (d,))
    r = TestClient(api_mod.app).post(f"/api/v1/deployments/{d}/rollback", headers={"Authorization": "Bearer test-token"})
    assert r.status_code == 409 and "cleaned up" in r.json()["detail"]
