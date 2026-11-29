"""Multi-tenancy: users only see their own projects; tokens and sessions are hashed; installs link to users."""
import hashlib

import pytest
from fastapi.testclient import TestClient

from tests.test_api import H, signed


@pytest.fixture
def api(clean, monkeypatch):
    from orbit import api as api_mod, config
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    monkeypatch.setattr(config, "WEBHOOK_SECRET", "whsec")
    monkeypatch.setattr(config, "SECRET_KEY", "Zm9yLXRlc3RzLW9ubHktMzItYnl0ZXMtbG9uZy0xMjM=")
    monkeypatch.setattr(config, "COOKIE_SECURE", False)
    monkeypatch.setattr(config, "DEV_LOGIN", False)  # independent of the developer's .env
    with clean.pool().connection() as c:
        c.execute("DELETE FROM users WHERE login <> 'admin'")
        c.execute("TRUNCATE sessions, api_tokens, github_installations")
    return TestClient(api_mod.app)


def make_user(db, login: str) -> tuple[int, str]:
    from orbit.auth import create_api_token
    with db.pool().connection() as c:
        uid = c.execute("INSERT INTO users (login, github_id) VALUES (%s, %s) RETURNING id",
                        (login, abs(hash(login)) % 10**9)).fetchone()["id"]
    return uid, create_api_token(uid, "test")


def test_users_only_see_their_own_projects(api, clean):
    _, alice = make_user(clean, "alice")
    _, bob = make_user(clean, "bob")
    A, B = {"Authorization": f"Bearer {alice}"}, {"Authorization": f"Bearer {bob}"}
    r = api.post("/api/v1/projects", headers=A, json={"name": "alice-app", "repo_url": "https://github.com/a/b.git"})
    assert r.status_code == 201
    pid = r.json()["id"]
    assert [p["name"] for p in api.get("/api/v1/projects", headers=A).json()] == ["alice-app"]
    assert api.get("/api/v1/projects", headers=B).json() == []
    for method, path in [("get", f"/api/v1/projects/{pid}"), ("delete", f"/api/v1/projects/{pid}"),
                         ("get", f"/api/v1/projects/{pid}/env"), ("post", f"/api/v1/projects/{pid}/deployments")]:
        assert getattr(api, method)(path, headers=B).status_code == 404  # not even "forbidden": invisible
    dep = api.post(f"/api/v1/projects/{pid}/deployments", headers=A, json={}).json()
    assert api.get(f"/api/v1/deployments/{dep['id']}", headers=B).status_code == 404
    assert api.get(f"/api/v1/deployments/{dep['id']}/logs", headers=B).status_code == 404


def test_non_admins_cannot_use_local_dir_sources(api, clean):
    _, alice = make_user(clean, "alice")
    r = api.post("/api/v1/projects", headers={"Authorization": f"Bearer {alice}"},
                 json={"name": "sneaky", "repo_url": "dir:/etc"})
    assert r.status_code == 422


def test_api_tokens_are_hashed_and_revocable(api, clean):
    created = api.post("/api/v1/tokens", headers=H, json={"name": "ci"}).json()
    raw = created["token"]
    assert raw.startswith("orb_")
    with clean.pool().connection() as c:
        row = c.execute("SELECT token_hash FROM api_tokens WHERE name = 'ci'").fetchone()
    assert row["token_hash"] == hashlib.sha256(raw.encode()).hexdigest() and raw not in row["token_hash"]
    assert api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {raw}"}).json()["login"] == "admin"
    tid = api.get("/api/v1/tokens", headers=H).json()[0]["id"]
    api.delete(f"/api/v1/tokens/{tid}", headers=H)
    assert api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {raw}"}).status_code == 401


def test_dev_login_session_cookie(api, monkeypatch):
    from orbit import config
    assert api.post("/api/v1/auth/dev-login").status_code == 404  # off by default
    monkeypatch.setattr(config, "DEV_LOGIN", True)
    r = api.post("/api/v1/auth/dev-login")
    assert r.status_code == 204 and "httponly" in r.headers["set-cookie"].lower()
    assert api.get("/api/v1/auth/me").json()["login"] == "admin"  # cookie jar carries the session
    api.post("/api/v1/auth/logout")
    assert api.get("/api/v1/auth/me").status_code == 401


def test_oauth_callback_rejects_bad_state(api):
    assert api.get("/api/v1/auth/github/callback?code=x&state=y").status_code == 400


def test_installation_webhook_links_to_user(api, clean):
    uid, _ = make_user(clean, "carol")
    body, headers = signed({"action": "created", "installation": {"id": 777, "account": {"login": "carol"}},
                            "sender": {"login": "carol"}}, event="installation")
    assert api.post("/api/v1/webhooks/github", content=body, headers=headers).status_code == 202
    with clean.pool().connection() as c:
        row = c.execute("SELECT * FROM github_installations WHERE installation_id = 777").fetchone()
    assert row["owner_user_id"] == uid


def test_write_rate_limit(api, monkeypatch):
    from orbit import ratelimit
    monkeypatch.setitem(ratelimit.LIMITS, "write", (3, 60))
    codes = [api.post("/api/v1/tokens", headers=H, json={"name": f"t{i}"}).status_code for i in range(5)]
    assert codes[:3] == [201, 201, 201] and codes[3:] == [429, 429]


def test_token_login_sets_session_cookie(api):
    from orbit import logs
    logs.r().flushdb()
    assert api.post("/api/v1/auth/token-login", json={"token": "wrong-token-123"}).status_code == 401
    r = api.post("/api/v1/auth/token-login", json={"token": "test-token"})
    assert r.status_code == 204 and "orbit_session" in r.cookies
    api.headers.pop("Authorization", None)
    assert api.get("/api/v1/auth/me").json()["login"] == "admin"


def test_oauth_callback_signs_in_allowed_admin(api, monkeypatch):
    from orbit import config, github
    monkeypatch.setattr(config, "GITHUB_CLIENT_ID", "cid")
    monkeypatch.setattr(config, "GITHUB_CLIENT_SECRET", "csecret")
    monkeypatch.setattr(config, "ALLOWED_USERS", {"octo"})
    monkeypatch.setattr(config, "ADMIN_USERS", {"octo"})
    monkeypatch.setattr(config, "PUBLIC_SCHEME", "https")
    monkeypatch.setattr(config, "DOMAIN", "orbit.example")
    monkeypatch.setattr(config, "PUBLIC_PORT_SUFFIX", "")
    seen = {}

    def fake_exchange(code, redirect_uri):
        seen["redirect_uri"] = redirect_uri
        return {"id": 4242, "login": "Octo", "avatar_url": None}
    monkeypatch.setattr(github, "exchange_code", fake_exchange)

    login = api.get("/api/v1/auth/github/login", follow_redirects=False)
    assert login.status_code in (302, 307)
    assert "redirect_uri=https%3A%2F%2Forbit.example%2Fapi%2Fv1%2Fauth%2Fgithub%2Fcallback" in login.headers["location"]
    state = login.cookies["orbit_oauth_state"]
    api.cookies.set("orbit_oauth_state", state)
    cb = api.get(f"/api/v1/auth/github/callback?code=abc&state={state}", follow_redirects=False)
    assert cb.status_code in (302, 307) and "orbit_session" in cb.cookies
    assert seen["redirect_uri"] == "https://orbit.example/api/v1/auth/github/callback"
    api.headers.pop("Authorization", None)
    me = api.get("/api/v1/auth/me").json()
    assert me["login"] == "Octo" and me["is_admin"] is True

    monkeypatch.setattr(config, "ALLOWED_USERS", set())
    monkeypatch.setattr(github, "exchange_code", lambda c, r: {"id": 99, "login": "stranger"})
    api.cookies.set("orbit_oauth_state", state)
    assert api.get(f"/api/v1/auth/github/callback?code=abc&state={state}", follow_redirects=False).status_code == 403
