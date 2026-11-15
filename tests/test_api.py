import hashlib
import hmac
import json
import uuid

import pytest
from fastapi.testclient import TestClient

H = {"Authorization": "Bearer test-token"}


@pytest.fixture
def api(clean, monkeypatch):
    from orbit import api as api_mod, config
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    monkeypatch.setattr(config, "WEBHOOK_SECRET", "whsec")
    monkeypatch.setattr(config, "SECRET_KEY", "Zm9yLXRlc3RzLW9ubHktMzItYnl0ZXMtbG9uZy0xMjM=")
    return TestClient(api_mod.app)


def signed(payload: dict, event="push", delivery=None):
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(b"whsec", body, hashlib.sha256).hexdigest()
    return body, {"X-Hub-Signature-256": sig, "X-GitHub-Event": event,
                  "X-GitHub-Delivery": delivery or str(uuid.uuid4()), "Content-Type": "application/json"}


def push(sha, branch="main"):
    return {"ref": f"refs/heads/{branch}", "after": sha, "repository": {"full_name": "me/demo"},
            "head_commit": {"message": f"commit {sha[:6]}"}}


def test_auth_required(api):
    from orbit import logs
    logs.r().flushdb()  # rate-limit counters from earlier tests
    assert api.get("/api/v1/projects").status_code == 401
    assert api.get("/api/v1/projects", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_project_validation(api):
    bad = api.post("/api/v1/projects", headers=H, json={"name": "Bad_Name", "repo_url": "dir:/x"})
    assert bad.status_code == 422
    ok = api.post("/api/v1/projects", headers=H, json={"name": "demo", "repo_url": "dir:/samples/x"})
    assert api.post("/api/v1/projects", headers=H, json={"name": "big", "repo_url": "dir:/x", "mem_limit_mb": 99999}).status_code == 422
    assert ok.status_code == 201
    esc = api.post("/api/v1/projects", headers=H, json={"name": "x2", "repo_url": "dir:/x", "root_dir": "../etc"})
    assert esc.status_code == 422
    assert api.post("/api/v1/projects", headers=H, json={"name": "demo", "repo_url": "dir:/x"}).status_code == 409


def test_webhook_rejects_bad_signature(api, project):
    body, headers = signed(push("a" * 40))
    headers["X-Hub-Signature-256"] = "sha256=" + "0" * 64
    assert api.post("/api/v1/webhooks/github", content=body, headers=headers).status_code == 401


def test_webhook_dedupes_retries(api, project):
    body, headers = signed(push("a" * 40), delivery="d-1")
    first = api.post("/api/v1/webhooks/github", content=body, headers=headers).json()
    again = api.post("/api/v1/webhooks/github", content=body, headers=headers).json()
    assert len(first["actions"]) == 1 and again == {"duplicate": True}
    deps = api.get(f"/api/v1/projects/{project['id']}/deployments", headers=H).json()
    assert len(deps) == 1


def test_newer_push_supersedes_queued(api, project):
    for sha in ("a" * 40, "b" * 40):
        body, headers = signed(push(sha))
        api.post("/api/v1/webhooks/github", content=body, headers=headers)
    deps = api.get(f"/api/v1/projects/{project['id']}/deployments", headers=H).json()
    by_sha = {d["commit_sha"]: d["status"] for d in deps}
    assert by_sha == {"a" * 40: "superseded", "b" * 40: "queued"}


def test_branch_push_is_preview_and_delete_tears_down(api, project):
    body, headers = signed(push("c" * 40, branch="feature/login"))
    api.post("/api/v1/webhooks/github", content=body, headers=headers)
    dep = api.get(f"/api/v1/projects/{project['id']}/deployments", headers=H).json()[0]
    assert dep["environment"] == "preview:feature/login"
    body, headers = signed({"ref": "feature/login", "ref_type": "branch", "repository": {"full_name": "me/demo"}},
                           event="delete")
    out = api.post("/api/v1/webhooks/github", content=body, headers=headers).json()
    assert out["actions"] == [{"project": "demo", "teardown": "preview:feature/login"}]


def test_env_values_are_write_only_and_encrypted(api, project, clean):
    pid = project["id"]
    assert api.put(f"/api/v1/projects/{pid}/env/API_KEY", headers=H, json={"value": "s3cr3t"}).status_code == 204
    assert api.get(f"/api/v1/projects/{pid}/env", headers=H).json() == ["API_KEY"]
    with clean.pool().connection() as c:
        raw = bytes(c.execute("SELECT value_encrypted FROM env_vars").fetchone()["value_encrypted"])
    assert b"s3cr3t" not in raw


def test_rollback_requires_a_live_image(api, project):
    dep = api.post(f"/api/v1/projects/{project['id']}/deployments", headers=H, json={}).json()
    assert api.post(f"/api/v1/deployments/{dep['id']}/rollback", headers=H).status_code == 409


def test_cancel_queued(api, project):
    dep = api.post(f"/api/v1/projects/{project['id']}/deployments", headers=H, json={}).json()
    assert api.post(f"/api/v1/deployments/{dep['id']}/cancel", headers=H).json()["status"] == "cancelled"
    assert api.post(f"/api/v1/deployments/{dep['id']}/cancel", headers=H).status_code == 409


def test_reserved_project_names(api):
    for name in ("www", "grafana", "a--b"):
        r = api.post("/api/v1/projects", headers=H, json={"name": name, "repo_url": "https://example.com/x.git"})
        assert r.status_code == 422, name
