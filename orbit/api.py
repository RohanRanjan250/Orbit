"""Control plane API."""
import hmac
from contextlib import asynccontextmanager
import json
import pathlib

import psycopg
import redis.asyncio as aioredis
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from . import config, db, jobqueue, logs, metrics, states
from .doctor import cost_usd
from .util import NAME_RE, encrypt, environment_for, verify_github_signature

STATIC = pathlib.Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_app):
    db.migrate()
    yield


app = FastAPI(title="Orbit", version="0.1.0", lifespan=lifespan)


def auth(authorization: str | None = Header(default=None), token: str | None = None) -> None:
    """Single-tenant bearer token (EventSource can't set headers, so ?token= is accepted for SSE)."""
    supplied = (authorization or "").removeprefix("Bearer ").strip() or (token or "")
    if not config.API_TOKEN or not hmac.compare_digest(supplied, config.API_TOKEN):
        raise HTTPException(401, "invalid or missing token")


def conn():
    return db.pool().connection()


# --- projects ------------------------------------------------------------------------------

class ProjectIn(BaseModel):
    name: str
    repo_url: str = Field(description="https git URL, or dir:/samples/<name> for a local source")
    repo_full_name: str | None = None
    root_dir: str = ""
    production_branch: str = "main"
    port: int = 8080
    health_path: str = "/"
    cpu_limit_milli: int = 500
    mem_limit_mb: int = 256
    rollout_timeout_s: int = 60


class ProjectPatch(BaseModel):
    port: int | None = None
    health_path: str | None = None
    cpu_limit_milli: int | None = None
    mem_limit_mb: int | None = None
    rollout_timeout_s: int | None = None
    production_branch: str | None = None


@app.get("/api/v1/projects", dependencies=[Depends(auth)])
def list_projects():
    with conn() as c:
        return c.execute(
            """SELECT p.*, (SELECT url FROM deployments d WHERE d.project_id = p.id AND d.status = 'live'
                            AND d.environment = 'production' ORDER BY id DESC LIMIT 1) AS live_url,
                      (SELECT status FROM deployments d WHERE d.project_id = p.id ORDER BY id DESC LIMIT 1) AS last_status
               FROM projects p ORDER BY p.id""").fetchall()


@app.post("/api/v1/projects", status_code=201, dependencies=[Depends(auth)])
def create_project(body: ProjectIn):
    if not NAME_RE.match(body.name):
        raise HTTPException(422, "name must be a lowercase DNS label (a-z, 0-9, -), max 32 chars")
    if not (body.repo_url.startswith("https://") or body.repo_url.startswith("dir:/")):
        raise HTTPException(422, "repo_url must be an https git URL or dir:/path")
    if ".." in body.root_dir.split("/") or body.root_dir.startswith("/"):
        raise HTTPException(422, "root_dir must be a relative path inside the repo")
    if not body.health_path.startswith("/"):
        raise HTTPException(422, "health_path must start with /")
    try:
        with conn() as c:
            return c.execute(
                """INSERT INTO projects (name, repo_url, repo_full_name, root_dir, production_branch, port, health_path,
                                         cpu_limit_milli, mem_limit_mb, rollout_timeout_s)
                   VALUES (%(name)s, %(repo_url)s, %(repo_full_name)s, %(root_dir)s, %(production_branch)s, %(port)s,
                           %(health_path)s, %(cpu_limit_milli)s, %(mem_limit_mb)s, %(rollout_timeout_s)s)
                   RETURNING *""", body.model_dump()).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "project name taken")


def get_project_or_404(c, pid: int):
    p = c.execute("SELECT * FROM projects WHERE id = %s", (pid,)).fetchone()
    if not p:
        raise HTTPException(404, "project not found")
    return p


@app.get("/api/v1/projects/{pid}", dependencies=[Depends(auth)])
def get_project(pid: int):
    with conn() as c:
        p = get_project_or_404(c, pid)
        p["live"] = c.execute(
            "SELECT * FROM deployments WHERE project_id = %s AND status = 'live' ORDER BY id DESC", (pid,)).fetchall()
        return p


@app.patch("/api/v1/projects/{pid}", dependencies=[Depends(auth)])
def patch_project(pid: int, body: ProjectPatch):
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    if not fields:
        raise HTTPException(422, "nothing to update")
    with conn() as c:
        get_project_or_404(c, pid)
        sets = ", ".join(f"{k} = %({k})s" for k in fields)
        return c.execute(f"UPDATE projects SET {sets} WHERE id = %(id)s RETURNING *", {**fields, "id": pid}).fetchone()


@app.delete("/api/v1/projects/{pid}", status_code=202, dependencies=[Depends(auth)])
def delete_project(pid: int):
    with conn() as c:
        p = get_project_or_404(c, pid)
        jobqueue.enqueue(c, "teardown", None, {"project": p["name"]})
        c.execute("DELETE FROM projects WHERE id = %s", (pid,))
    return {"deleted": p["name"]}


# --- env vars (write-only values) ----------------------------------------------------------

class EnvValue(BaseModel):
    value: str


@app.get("/api/v1/projects/{pid}/env", dependencies=[Depends(auth)])
def list_env(pid: int):
    with conn() as c:
        get_project_or_404(c, pid)
        return [r["key"] for r in c.execute("SELECT key FROM env_vars WHERE project_id = %s ORDER BY key", (pid,))]


@app.put("/api/v1/projects/{pid}/env/{key}", status_code=204, dependencies=[Depends(auth)])
def put_env(pid: int, key: str, body: EnvValue):
    if not key.replace("_", "").isalnum() or not key[0].isalpha():
        raise HTTPException(422, "invalid env var name")
    with conn() as c:
        get_project_or_404(c, pid)
        c.execute("""INSERT INTO env_vars (project_id, key, value_encrypted) VALUES (%s, %s, %s)
                     ON CONFLICT (project_id, key) DO UPDATE SET value_encrypted = EXCLUDED.value_encrypted""",
                  (pid, key, encrypt(body.value)))
    return Response(status_code=204)


@app.delete("/api/v1/projects/{pid}/env/{key}", status_code=204, dependencies=[Depends(auth)])
def delete_env(pid: int, key: str):
    with conn() as c:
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


@app.get("/api/v1/projects/{pid}/deployments", dependencies=[Depends(auth)])
def list_deployments(pid: int, limit: int = 20, before: int | None = None):
    with conn() as c:
        return c.execute(
            """SELECT * FROM deployments WHERE project_id = %s AND (%s::bigint IS NULL OR id < %s)
               ORDER BY id DESC LIMIT %s""", (pid, before, before, min(limit, 100))).fetchall()


@app.post("/api/v1/projects/{pid}/deployments", status_code=202, dependencies=[Depends(auth)])
def manual_deploy(pid: int, body: DeployIn | None = None):
    body = body or DeployIn()
    with conn() as c:
        p = get_project_or_404(c, pid)
        return create_deployment(c, p, body.branch or p["production_branch"], "manual", body.commit_sha)


@app.get("/api/v1/deployments/{did}", dependencies=[Depends(auth)])
def get_deployment(did: int):
    with conn() as c:
        d = c.execute("SELECT * FROM deployments WHERE id = %s", (did,)).fetchone()
        if not d:
            raise HTTPException(404, "deployment not found")
        return d


@app.post("/api/v1/deployments/{did}/cancel", dependencies=[Depends(auth)])
def cancel(did: int):
    with conn() as c:
        d = c.execute("SELECT status FROM deployments WHERE id = %s", (did,)).fetchone()
        if not d:
            raise HTTPException(404, "deployment not found")
        if d["status"] not in ("queued", "building") or not states.transition(c, did, d["status"], "cancelled"):
            raise HTTPException(409, f"cannot cancel a deployment that is {d['status']}")
        c.execute("UPDATE build_jobs SET status = 'cancelled' WHERE deployment_id = %s AND status = 'queued'", (did,))
    if d["status"] == "queued":
        logs.close(did, "cancelled")
    return {"id": did, "status": "cancelled"}


@app.post("/api/v1/deployments/{did}/rollback", status_code=202, dependencies=[Depends(auth)])
def rollback(did: int):
    with conn() as c:
        d = c.execute("SELECT * FROM deployments WHERE id = %s", (did,)).fetchone()
        if not d:
            raise HTTPException(404, "deployment not found")
        if not d["image_id"] or d["status"] not in ("live", "replaced"):
            raise HTTPException(409, "can only roll back to a deployment that went live")
        p = get_project_or_404(c, d["project_id"])
        return create_deployment(c, p, d["branch"], "rollback", d["commit_sha"],
                                 f"rollback to #{did}: {d['commit_message'] or ''}", rollback_of=did)


@app.get("/api/v1/deployments/{did}/logs")
async def stream_logs(did: int, request: Request, token: str | None = None,
                      authorization: str | None = Header(default=None),
                      last_event_id: str | None = Header(default=None)):
    """SSE: replay the stream from the start (or from Last-Event-ID), then follow live."""
    auth(authorization, token)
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


@app.get("/api/v1/deployments/{did}/diagnosis", dependencies=[Depends(auth)])
def get_diagnosis(did: int):
    with conn() as c:
        rows = c.execute("SELECT * FROM diagnoses WHERE deployment_id = %s ORDER BY id", (did,)).fetchall()
    for row in rows:
        if row["input_tokens"]:
            row["cost_usd"] = round(cost_usd(row["model"] or "", row["input_tokens"], row["output_tokens"]), 5)
    return rows


class Feedback(BaseModel):
    helpful: bool


@app.post("/api/v1/deployments/{did}/diagnosis/feedback", dependencies=[Depends(auth)])
def diagnosis_feedback(did: int, body: Feedback):
    with conn() as c:
        c.execute("UPDATE diagnoses SET user_feedback = %s WHERE deployment_id = %s",
                  ("helpful" if body.helpful else "wrong", did))
    return {"ok": True}


# --- GitHub webhooks -----------------------------------------------------------------------

@app.post("/api/v1/webhooks/github", status_code=202)
async def github_webhook(request: Request,
                         x_hub_signature_256: str | None = Header(default=None),
                         x_github_event: str | None = Header(default=None),
                         x_github_delivery: str | None = Header(default=None)):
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
        repo = (payload.get("repository") or {}).get("full_name")
        projects = c.execute("SELECT * FROM projects WHERE repo_full_name = %s", (repo,)).fetchall()
        out = []
        if event == "push" and payload.get("ref", "").startswith("refs/heads/"):
            branch = payload["ref"].removeprefix("refs/heads/")
            if payload.get("deleted"):
                for p in projects:
                    out.append(teardown_preview(c, p, branch))
            else:
                head = payload.get("head_commit") or {}
                for p in projects:
                    # Out-of-order delivery: never deploy a commit older than one we already have.
                    dup = c.execute("SELECT id FROM deployments WHERE project_id = %s AND commit_sha = %s",
                                    (p["id"], payload["after"])).fetchone()
                    if dup:
                        continue
                    d = create_deployment(c, p, branch, "push", payload["after"], head.get("message"))
                    out.append({"project": p["name"], "deployment": d["id"]})
        elif event == "delete" and payload.get("ref_type") == "branch":
            for p in projects:
                out.append(teardown_preview(c, p, payload["ref"]))
    metrics.WEBHOOKS.labels("accepted").inc()
    return {"event": event, "actions": out}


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
    return FileResponse(STATIC / "index.html")
