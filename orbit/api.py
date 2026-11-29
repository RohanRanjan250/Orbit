"""Control plane API."""
import json
import pathlib
import secrets
from contextlib import asynccontextmanager

import psycopg
import redis.asyncio as aioredis
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from . import appmetrics, config, db, github, jobqueue, logs, metrics, ratelimit, states
from .auth import SESSION_COOKIE, User, create_api_token, create_session, current_user, end_session, set_session_cookie
from .auth import resolve_token as auth_resolve_token
from .doctor import cost_usd
from .util import NAME_RE, encrypt, environment_for, verify_github_signature

STATIC = pathlib.Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_app):
    db.migrate()
    yield


app = FastAPI(title="Orbit", version="0.2.0", lifespan=lifespan)


def conn():
    return db.pool().connection()


def writes(request: Request, user: User = Depends(current_user)) -> User:
    """Authenticated + rate-limited, for endpoints that change things."""
    ratelimit.check(request, "write", key=f"u{user.id}")
    return user


# --- auth ----------------------------------------------------------------------------------

def _callback_url(request: Request) -> str:
    # Built from config, not the request: behind Cloudflare/nginx the API only sees plain http, and GitHub
    # rejects a redirect_uri that differs from the registered callback by even the scheme.
    return f"{config.PUBLIC_SCHEME}://{config.DOMAIN}{config.PUBLIC_PORT_SUFFIX}/api/v1/auth/github/callback"


@app.get("/api/v1/auth/config")
def auth_config():
    return {"github": github.oauth_enabled(), "dev_login": config.DEV_LOGIN, "ai_doctor": bool(config.ANTHROPIC_API_KEY),
            "github_app_install_url": github.install_url()}


@app.get("/api/v1/auth/github/login")
def github_login(request: Request):
    ratelimit.check(request, "auth")
    if not github.oauth_enabled():
        raise HTTPException(404, "GitHub sign-in is not configured")
    state = secrets.token_urlsafe(24)
    resp = RedirectResponse(github.authorize_url(state, _callback_url(request)))
    resp.set_cookie("orbit_oauth_state", state, max_age=600, httponly=True, secure=config.COOKIE_SECURE, samesite="lax")
    return resp


@app.get("/api/v1/auth/github/callback", name="github_callback")
def github_callback(request: Request, code: str = "", state: str = ""):
    ratelimit.check(request, "auth")
    expected = request.cookies.get("orbit_oauth_state", "")
    if not code or not state or not secrets.compare_digest(state, expected):
        raise HTTPException(400, "invalid OAuth state")
    profile = github.exchange_code(code, _callback_url(request))
    login = profile["login"]
    if login.lower() not in config.ALLOWED_USERS:
        raise HTTPException(403, f"{login} is not on this Orbit's allow-list")
    with conn() as c:
        user = c.execute(
            """INSERT INTO users (github_id, login, avatar_url, is_admin) VALUES (%s, %s, %s, %s)
               ON CONFLICT (github_id) DO UPDATE SET login = EXCLUDED.login, avatar_url = EXCLUDED.avatar_url,
                                                    is_admin = EXCLUDED.is_admin
               RETURNING id""", (profile["id"], login, profile.get("avatar_url"),
                                 login.lower() in config.ADMIN_USERS)).fetchone()
        # Link any app installation this person made before signing in.
        c.execute("UPDATE github_installations SET owner_user_id = %s WHERE lower(account_login) = lower(%s) "
                  "AND owner_user_id IS NULL", (user["id"], login))
    resp = RedirectResponse("/")
    set_session_cookie(resp, create_session(user["id"]))
    resp.delete_cookie("orbit_oauth_state")
    return resp


@app.post("/api/v1/auth/dev-login")
def dev_login(request: Request):
    """Local development only: sign in as the bootstrap admin without GitHub."""
    ratelimit.check(request, "auth")
    if not config.DEV_LOGIN:
        raise HTTPException(404, "not found")
    with conn() as c:
        uid = c.execute("SELECT id FROM users WHERE login = 'admin'").fetchone()["id"]
    resp = Response(status_code=204)
    set_session_cookie(resp, create_session(uid))
    return resp


class TokenLogin(BaseModel):
    token: str = Field(min_length=8, max_length=200)


@app.post("/api/v1/auth/token-login")
def token_login(body: TokenLogin, request: Request):
    """Trade an API token for a session cookie, so the browser never keeps the token itself."""
    ratelimit.check(request, "auth")
    user = auth_resolve_token(body.token)
    if not user:
        raise HTTPException(401, "invalid token")
    resp = Response(status_code=204)
    set_session_cookie(resp, create_session(user.id))
    return resp


@app.post("/api/v1/auth/logout", status_code=204)
def logout(request: Request):
    raw = request.cookies.get(SESSION_COOKIE)
    if raw:
        end_session(raw)
    resp = Response(status_code=204)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@app.get("/api/v1/auth/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "login": user.login, "avatar_url": user.avatar_url, "is_admin": user.is_admin}


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


@app.get("/api/v1/tokens")
def list_tokens(user: User = Depends(current_user)):
    with conn() as c:
        return c.execute("SELECT id, name, created_at, last_used_at FROM api_tokens WHERE user_id = %s ORDER BY id",
                         (user.id,)).fetchall()


@app.post("/api/v1/tokens", status_code=201)
def new_token(body: TokenIn, user: User = Depends(writes)):
    return {"name": body.name, "token": create_api_token(user.id, body.name),
            "note": "Shown once. Orbit stores only a hash."}


@app.delete("/api/v1/tokens/{tid}", status_code=204)
def delete_token(tid: int, user: User = Depends(writes)):
    with conn() as c:
        c.execute("DELETE FROM api_tokens WHERE id = %s AND user_id = %s", (tid, user.id))
    return Response(status_code=204)


# --- GitHub App: which repos can be connected -----------------------------------------------

@app.get("/api/v1/github/repos")
def github_repos(user: User = Depends(current_user)):
    if not github.app_enabled():
        return {"install_url": None, "installations": [], "note": "GitHub App not configured"}
    with conn() as c:
        insts = c.execute("SELECT * FROM github_installations WHERE owner_user_id = %s", (user.id,)).fetchall()
    out = []
    for i in insts:
        try:
            repos = github.list_repos(i["installation_id"])
        except Exception as e:  # installation removed or token failure: show it, don't 500
            repos, i["error"] = [], str(e)
        out.append({**i, "repos": repos})
    return {"install_url": github.install_url(), "installations": out}


# --- projects ------------------------------------------------------------------------------

# Project names become subdomains of ORBIT_DOMAIN; keep the platform's own hosts, and the
# "<branch>--<project>" preview pattern, out of reach.
RESERVED_NAMES = {"www", "api", "app", "admin", "dashboard", "auth", "login", "static", "status",
                  "grafana", "prometheus", "metrics", "registry", "mail", "smtp", "ns1", "ns2"}


class ProjectIn(BaseModel):
    name: str
    repo_url: str | None = Field(default=None, description="https git URL, or dir:/path for a local source")
    repo_full_name: str | None = None
    installation_id: int | None = None
    root_dir: str = ""
    production_branch: str = "main"
    port: int = Field(default=8080, ge=1, le=65535)
    health_path: str = "/"
    cpu_limit_milli: int = Field(default=500, ge=50, le=2000)
    mem_limit_mb: int = Field(default=256, ge=64, le=2048)
    rollout_timeout_s: int = Field(default=60, ge=10, le=600)


class ProjectPatch(BaseModel):
    port: int | None = Field(default=None, ge=1, le=65535)
    health_path: str | None = None
    cpu_limit_milli: int | None = Field(default=None, ge=50, le=2000)
    mem_limit_mb: int | None = Field(default=None, ge=64, le=2048)
    rollout_timeout_s: int | None = Field(default=None, ge=10, le=600)
    production_branch: str | None = None


def owned(c, pid: int, user: User):
    p = c.execute("SELECT * FROM projects WHERE id = %s AND (owner_id = %s OR %s)",
                  (pid, user.id, user.is_admin)).fetchone()
    if not p:
        raise HTTPException(404, "project not found")
    return p


def owned_deployment(c, did: int, user: User):
    d = c.execute("""SELECT d.* FROM deployments d JOIN projects p ON p.id = d.project_id
                     WHERE d.id = %s AND (p.owner_id = %s OR %s)""", (did, user.id, user.is_admin)).fetchone()
    if not d:
        raise HTTPException(404, "deployment not found")
    return d


@app.get("/api/v1/projects")
def list_projects(user: User = Depends(current_user)):
    with conn() as c:
        return c.execute(
            """SELECT p.*, (SELECT url FROM deployments d WHERE d.project_id = p.id AND d.status = 'live'
                            AND d.environment = 'production' ORDER BY id DESC LIMIT 1) AS live_url,
                      (SELECT status FROM deployments d WHERE d.project_id = p.id ORDER BY id DESC LIMIT 1) AS last_status
               FROM projects p WHERE p.owner_id = %s OR %s ORDER BY p.id""", (user.id, user.is_admin)).fetchall()


@app.post("/api/v1/projects", status_code=201)
def create_project(body: ProjectIn, user: User = Depends(writes)):
    if not NAME_RE.match(body.name):
        raise HTTPException(422, "name must be a lowercase DNS label (a-z, 0-9, -), max 32 chars")
    if body.name in RESERVED_NAMES or "--" in body.name:
        raise HTTPException(422, "that name is reserved")
    if body.installation_id:
        with conn() as c:
            inst = c.execute("SELECT 1 FROM github_installations WHERE installation_id = %s AND owner_user_id = %s",
                             (body.installation_id, user.id)).fetchone()
        if not inst or not body.repo_full_name:
            raise HTTPException(422, "unknown installation, or repo_full_name missing")
        body.repo_url = f"https://github.com/{body.repo_full_name}.git"
    if not body.repo_url or not (body.repo_url.startswith("https://") or
                                 (body.repo_url.startswith("dir:/") and user.is_admin)):
        raise HTTPException(422, "repo_url must be an https git URL (dir: sources are admin-only)")
    if ".." in body.root_dir.split("/") or body.root_dir.startswith("/"):
        raise HTTPException(422, "root_dir must be a relative path inside the repo")
    if not body.health_path.startswith("/"):
        raise HTTPException(422, "health_path must start with /")
    try:
        with conn() as c:
            return c.execute(
                """INSERT INTO projects (name, owner_id, repo_url, repo_full_name, installation_id, root_dir,
                                         production_branch, port, health_path, cpu_limit_milli, mem_limit_mb,
                                         rollout_timeout_s)
                   VALUES (%(name)s, %(owner_id)s, %(repo_url)s, %(repo_full_name)s, %(installation_id)s, %(root_dir)s,
                           %(production_branch)s, %(port)s, %(health_path)s, %(cpu_limit_milli)s, %(mem_limit_mb)s,
                           %(rollout_timeout_s)s)
                   RETURNING *""", {**body.model_dump(), "owner_id": user.id}).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "project name taken")


@app.get("/api/v1/projects/{pid}")
def get_project(pid: int, user: User = Depends(current_user)):
    with conn() as c:
        p = owned(c, pid, user)
        p["live"] = c.execute(
            "SELECT * FROM deployments WHERE project_id = %s AND status = 'live' ORDER BY id DESC", (pid,)).fetchall()
        return p


@app.patch("/api/v1/projects/{pid}")
def patch_project(pid: int, body: ProjectPatch, user: User = Depends(writes)):
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    if not fields:
        raise HTTPException(422, "nothing to update")
    if "health_path" in fields and not fields["health_path"].startswith("/"):
        raise HTTPException(422, "health_path must start with /")
    with conn() as c:
        owned(c, pid, user)
        sets = ", ".join(f"{k} = %({k})s" for k in fields)
        return c.execute(f"UPDATE projects SET {sets} WHERE id = %(id)s RETURNING *", {**fields, "id": pid}).fetchone()


@app.delete("/api/v1/projects/{pid}", status_code=202)
def delete_project(pid: int, user: User = Depends(writes)):
    with conn() as c:
        p = owned(c, pid, user)
        jobqueue.enqueue(c, "teardown", None, {"project": p["name"]})
        c.execute("DELETE FROM projects WHERE id = %s", (pid,))
    return {"deleted": p["name"]}


@app.get("/api/v1/projects/{pid}/metrics")
def project_metrics(pid: int, environment: str = "production", window: str = "5m", user: User = Depends(current_user)):
    with conn() as c:
        p = owned(c, pid, user)
    return appmetrics.summary(p["name"], environment, window)


# --- env vars (write-only values) ----------------------------------------------------------

class EnvValue(BaseModel):
    value: str = Field(max_length=32768)


@app.get("/api/v1/projects/{pid}/env")
def list_env(pid: int, user: User = Depends(current_user)):
    with conn() as c:
        owned(c, pid, user)
        return [r["key"] for r in c.execute("SELECT key FROM env_vars WHERE project_id = %s ORDER BY key", (pid,))]


@app.put("/api/v1/projects/{pid}/env/{key}", status_code=204)
def put_env(pid: int, key: str, body: EnvValue, user: User = Depends(writes)):
    if not key.replace("_", "").isalnum() or not key[0].isalpha() or key == "PORT" or len(key) > 128:
        raise HTTPException(422, "invalid env var name")
    with conn() as c:
        owned(c, pid, user)
        c.execute("""INSERT INTO env_vars (project_id, key, value_encrypted) VALUES (%s, %s, %s)
                     ON CONFLICT (project_id, key) DO UPDATE SET value_encrypted = EXCLUDED.value_encrypted""",
                  (pid, key, encrypt(body.value)))
    return Response(status_code=204)


@app.delete("/api/v1/projects/{pid}/env/{key}", status_code=204)
def delete_env(pid: int, key: str, user: User = Depends(writes)):
    with conn() as c:
        owned(c, pid, user)
        c.execute("DELETE FROM env_vars WHERE project_id = %s AND key = %s", (pid, key))
    return Response(status_code=204)


# --- deployments ---------------------------------------------------------------------------

def create_deployment(c, project, branch: str, trigger: str, commit_sha: str | None = None,
                      commit_message: str | None = None, rollback_of: int | None = None) -> dict:
    """Supersede older queued deploys for the env, then create deployment + job in ONE transaction."""
    env = environment_for(branch, project["production_branch"])
    superseded = c.execute(
        """UPDATE deployments SET status = 'superseded', finished_at = now()
           WHERE project_id = %s AND environment = %s AND status = 'queued' RETURNING id""",
        (project["id"], env)).fetchall()
    for s in superseded:
        c.execute("UPDATE build_jobs SET status = 'cancelled' WHERE deployment_id = %s AND status = 'queued'", (s["id"],))
        logs.close(s["id"], "superseded")
    dep = c.execute(
        """INSERT INTO deployments (project_id, environment, branch, commit_sha, commit_message, trigger, rollback_of)
           VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *""",
        (project["id"], env, branch, commit_sha, commit_message, trigger, rollback_of)).fetchone()
    jobqueue.enqueue(c, "deploy", dep["id"])
    dep["superseded"] = [s["id"] for s in superseded]
    return dep


class DeployIn(BaseModel):
    branch: str | None = None
    commit_sha: str | None = None


@app.get("/api/v1/projects/{pid}/deployments")
def list_deployments(pid: int, limit: int = 20, before: int | None = None, user: User = Depends(current_user)):
    with conn() as c:
        owned(c, pid, user)
        return c.execute(
            """SELECT id, project_id, environment, branch, commit_sha, commit_message, trigger, status, image_id,
                      rollback_of, url, failure_phase, failure_detail, queued_at, build_started_at,
                      build_finished_at, live_at, finished_at
               FROM deployments WHERE project_id = %s AND (%s::bigint IS NULL OR id < %s)
               ORDER BY id DESC LIMIT %s""", (pid, before, before, min(limit, 100))).fetchall()


@app.post("/api/v1/projects/{pid}/deployments", status_code=202)
def manual_deploy(pid: int, body: DeployIn | None = None, user: User = Depends(writes)):
    body = body or DeployIn()
    with conn() as c:
        p = owned(c, pid, user)
        return create_deployment(c, p, body.branch or p["production_branch"], "manual", body.commit_sha)


@app.get("/api/v1/deployments/{did}")
def get_deployment(did: int, user: User = Depends(current_user)):
    with conn() as c:
        return owned_deployment(c, did, user)


@app.post("/api/v1/deployments/{did}/cancel")
def cancel(did: int, user: User = Depends(writes)):
    with conn() as c:
        d = owned_deployment(c, did, user)
        if d["status"] not in ("queued", "building") or not states.transition(c, did, d["status"], "cancelled"):
            raise HTTPException(409, f"cannot cancel a deployment that is {d['status']}")
        c.execute("UPDATE build_jobs SET status = 'cancelled' WHERE deployment_id = %s AND status = 'queued'", (did,))
    if d["status"] == "queued":
        logs.close(did, "cancelled")
    return {"id": did, "status": "cancelled"}


@app.post("/api/v1/deployments/{did}/rollback", status_code=202)
def rollback(did: int, user: User = Depends(writes)):
    with conn() as c:
        d = owned_deployment(c, did, user)
        if not d["image_id"] or d["status"] not in ("live", "replaced"):
            raise HTTPException(409, "can only roll back to a deployment that went live")
        p = owned(c, d["project_id"], user)
        return create_deployment(c, p, d["branch"], "rollback", d["commit_sha"],
                                 f"rollback to #{did}: {d['commit_message'] or ''}", rollback_of=did)


@app.get("/api/v1/deployments/{did}/logs")
async def stream_logs(did: int, request: Request, last_event_id: str | None = Header(default=None)):
    """SSE: replay the stream from the start (or from Last-Event-ID), then follow live."""
    user = current_user(request)
    with conn() as c:
        owned_deployment(c, did, user)
    r = aioredis.from_url(config.REDIS_URL, decode_responses=True)
    key = logs.key(did)

    async def gen():
        last = last_event_id or "0"
        try:
            while not await request.is_disconnected():
                res = await r.xread({key: last}, block=15000, count=500)
                if not res:
                    yield ": keepalive\n\n"
                    continue
                for entry_id, fields in res[0][1]:
                    last = entry_id
                    payload = json.dumps({"line": fields.get("line", ""), "kind": fields.get("kind", "log")})
                    yield f"id: {entry_id}\ndata: {payload}\n\n"
                    if fields.get("kind") == "end":
                        yield "event: end\ndata: {}\n\n"
                        return
        finally:
            await r.aclose()

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/v1/deployments/{did}/diagnosis")
def get_diagnosis(did: int, user: User = Depends(current_user)):
    with conn() as c:
        owned_deployment(c, did, user)
        rows = c.execute("SELECT * FROM diagnoses WHERE deployment_id = %s ORDER BY id", (did,)).fetchall()
    for row in rows:
        if row["input_tokens"]:
            row["cost_usd"] = round(cost_usd(row["model"] or "", row["input_tokens"], row["output_tokens"]), 5)
    return rows


class Feedback(BaseModel):
    helpful: bool


@app.post("/api/v1/deployments/{did}/diagnosis/feedback")
def diagnosis_feedback(did: int, body: Feedback, user: User = Depends(writes)):
    with conn() as c:
        owned_deployment(c, did, user)
        c.execute("UPDATE diagnoses SET user_feedback = %s WHERE deployment_id = %s",
                  ("helpful" if body.helpful else "wrong", did))
    return {"ok": True}


# --- GitHub webhooks -----------------------------------------------------------------------

@app.post("/api/v1/webhooks/github", status_code=202)
async def github_webhook(request: Request,
                         x_hub_signature_256: str | None = Header(default=None),
                         x_github_event: str | None = Header(default=None),
                         x_github_delivery: str | None = Header(default=None)):
    ratelimit.check(request, "webhook")
    body = await request.body()  # verify the RAW body, before any JSON parsing
    if not verify_github_signature(config.WEBHOOK_SECRET, body, x_hub_signature_256):
        metrics.WEBHOOKS.labels("bad_signature").inc()
        raise HTTPException(401, "bad signature")
    if not x_github_delivery:
        raise HTTPException(400, "missing X-GitHub-Delivery")
    event = x_github_event or "unknown"
    payload = json.loads(body)
    with conn() as c:
        fresh = c.execute("INSERT INTO webhook_deliveries (delivery_id, event) VALUES (%s, %s) "
                          "ON CONFLICT DO NOTHING RETURNING delivery_id", (x_github_delivery, event)).fetchone()
        if not fresh:
            metrics.WEBHOOKS.labels("duplicate").inc()
            return {"duplicate": True}
        out = handle_event(c, event, payload)
    metrics.WEBHOOKS.labels("accepted").inc()
    return {"event": event, "actions": out}


def handle_event(c, event: str, payload: dict) -> list:
    out = []
    if event == "installation":
        inst = payload["installation"]
        if payload.get("action") == "deleted":
            c.execute("DELETE FROM github_installations WHERE installation_id = %s", (inst["id"],))
        else:
            sender = (payload.get("sender") or {}).get("login", "")
            c.execute("""INSERT INTO github_installations (installation_id, account_login, owner_user_id)
                         VALUES (%s, %s, (SELECT id FROM users WHERE lower(login) = lower(%s)))
                         ON CONFLICT (installation_id) DO UPDATE SET account_login = EXCLUDED.account_login""",
                      (inst["id"], inst["account"]["login"], sender))
        return [{"installation": inst["id"], "action": payload.get("action")}]

    repo = (payload.get("repository") or {}).get("full_name")
    projects = c.execute("SELECT * FROM projects WHERE repo_full_name = %s", (repo,)).fetchall()
    if event == "push" and payload.get("ref", "").startswith("refs/heads/"):
        branch = payload["ref"].removeprefix("refs/heads/")
        if payload.get("deleted"):
            for p in projects:
                out.append(teardown_preview(c, p, branch))
        else:
            head = payload.get("head_commit") or {}
            for p in projects:
                # Out-of-order delivery: never deploy a commit we've already deployed.
                dup = c.execute("SELECT id FROM deployments WHERE project_id = %s AND commit_sha = %s",
                                (p["id"], payload["after"])).fetchone()
                if dup:
                    continue
                d = create_deployment(c, p, branch, "push", payload["after"], head.get("message"))
                out.append({"project": p["name"], "deployment": d["id"]})
    elif event == "delete" and payload.get("ref_type") == "branch":
        for p in projects:
            out.append(teardown_preview(c, p, payload["ref"]))
    return out


def teardown_preview(c, project, branch: str):
    env = environment_for(branch, project["production_branch"])
    if env == "production":
        return {"project": project["name"], "skipped": "production branch"}
    c.execute("""UPDATE deployments SET status = 'replaced', finished_at = now()
                 WHERE project_id = %s AND environment = %s AND status = 'live'""", (project["id"], env))
    jobqueue.enqueue(c, "teardown", None, {"project": project["name"], "environment": env})
    return {"project": project["name"], "teardown": env}


# --- ops -----------------------------------------------------------------------------------

@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/readyz")
def readyz():
    with conn() as c:
        c.execute("SELECT 1")
    return {"ok": True}


@app.get("/metrics")
def prom():
    with conn() as c:
        metrics.QUEUE_DEPTH.set(jobqueue.depth(c))
    return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/")
def dashboard():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})
