"""Build/deploy worker: claims jobs with SKIP LOCKED, heartbeats, and drives the state machine."""
import json
import os
import pathlib
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import traceback

import psycopg

from . import backends, cleanup, config, db, doctor, jobqueue, logs, metrics, states
from .detect import detect
from .util import decrypt, hostname_for, redact

WORKER_ID = f"{socket.gethostname()}-{os.getpid()}"


def conn():
    return db.pool().connection()


class Heartbeat:
    def __init__(self, job_id: int):
        self.job_id, self._stop = job_id, threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.wait(config.HEARTBEAT_S):
            try:
                with conn() as c:
                    jobqueue.heartbeat(c, self.job_id, WORKER_ID)
            except Exception:
                traceback.print_exc()

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()


# --- helpers -------------------------------------------------------------------------------

def load(deployment_id: int):
    with conn() as c:
        d = c.execute("SELECT * FROM deployments WHERE id = %s", (deployment_id,)).fetchone()
        p = c.execute("SELECT * FROM projects WHERE id = %s", (d["project_id"],)).fetchone() if d else None
        envs = {}
        if p:
            for row in c.execute("SELECT key, value_encrypted FROM env_vars WHERE project_id = %s", (p["id"],)):
                envs[row["key"]] = decrypt(row["value_encrypted"])
    return d, p, envs


def status_of(deployment_id: int) -> str:
    with conn() as c:
        return c.execute("SELECT status FROM deployments WHERE id = %s", (deployment_id,)).fetchone()["status"]


def clone(project, dep, dest: pathlib.Path, log) -> tuple[str, str]:
    """Fetch source at the exact commit. Returns (commit_sha, commit_message)."""
    url = project["repo_url"]
    if url.startswith("dir:"):
        src = pathlib.Path(url[4:])
        shutil.copytree(src, dest, dirs_exist_ok=True)
        sha = subprocess.run(f"cd {dest} && find . -type f | sort | xargs cat | sha1sum",
                             shell=True, capture_output=True, text=True).stdout.split()[0]
        log(f"[orbit] copied {src} (content sha {sha[:12]})")
        return sha, f"local source {src.name}"

    extra = []
    if project.get("installation_id"):
        from . import github
        # Private repos: a 1-hour installation token, sent as a header so it never appears in URLs or logs.
        extra = ["-c", f"http.extraHeader={github.git_auth_header(project['installation_id'])}"]

    def git(*args):
        res = subprocess.run(["git", *extra, "-C", str(dest), *args], capture_output=True, text=True, timeout=120)
        for line in (res.stdout + res.stderr).splitlines():
            log(line)
        if res.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed")
        return res.stdout.strip()

    dest.mkdir(parents=True, exist_ok=True)
    git("init", "-q")
    git("remote", "add", "origin", url)
    ref = dep["commit_sha"] or dep["branch"]
    log(f"[orbit] fetching {url} @ {ref}")
    git("fetch", "--depth", "1", "origin", ref)  # never "latest main": the exact commit from the push
    git("checkout", "-q", "FETCH_HEAD")
    return git("rev-parse", "HEAD"), git("log", "-1", "--format=%s")


def mark_failed(dep_id: int, src: str, phase: str, detail: str, log) -> None:
    log(f"[orbit] FAILED during {phase}: {detail}")
    with conn() as c:
        states.transition(c, dep_id, src, "failed", failure_phase=phase, failure_detail=detail[:2000])
        jobqueue.enqueue(c, "diagnose", dep_id)
    metrics.DEPLOYS.labels("failed").inc()



def archive_logs(dep_id: int, runtime_log: str | None = None) -> None:
    with conn() as c:
        c.execute(
            """INSERT INTO deployment_logs (deployment_id, build_log, runtime_log) VALUES (%s, %s, %s)
               ON CONFLICT (deployment_id) DO UPDATE SET build_log = EXCLUDED.build_log,
                 runtime_log = coalesce(EXCLUDED.runtime_log, deployment_logs.runtime_log)""",
            (dep_id, "\n".join(logs.read_all(dep_id)), runtime_log),
        )


# --- the deploy pipeline -------------------------------------------------------------------

def run_deploy(job) -> str:
    dep_id = job["deployment_id"]
    dep, project, envs = load(dep_id)
    if dep is None or dep["status"] != "queued":
        return "done"  # superseded / cancelled while waiting

    secrets = list(envs.values())

    def log(line: str):
        logs.append(dep_id, redact(line, secrets))

    # queued -> building. The partial unique index rejects this if the env already has an active deploy.
    try:
        with conn() as c:
            if not states.transition(c, dep_id, "queued", "building"):
                return "done"
    except psycopg.errors.UniqueViolation:
        with conn() as c:
            jobqueue.requeue_later(c, job["id"], 2)
        return "requeued"

    metrics.QUEUE_WAIT.observe(time.time() - dep["queued_at"].timestamp())

    # A late or out-of-order push: if the branch has moved on, don't deploy an older commit over a newer one.
    if dep["trigger"] == "push" and project.get("installation_id") and dep["commit_sha"]:
        try:
            from . import github
            head = github.branch_head(project["installation_id"], project["repo_full_name"], dep["branch"])
        except Exception:
            head = None
        if head and head != dep["commit_sha"]:
            logs.append(dep_id, f"[orbit] {dep['branch']} is now at {head[:7]}; skipping stale commit {dep['commit_sha'][:7]}")
            with conn() as c:
                c.execute("UPDATE deployments SET status = 'superseded', finished_at = now() WHERE id = %s", (dep_id,))
            logs.close(dep_id, "superseded")
            return "done"
    name, env = project["name"], dep["environment"]
    host = hostname_for(name, env)
    backend = backends.get()
    log(f"[orbit] deployment #{dep_id} of {name} ({env}) picked up by {WORKER_ID}")

    work = pathlib.Path(tempfile.mkdtemp(prefix=f"orbit-{dep_id}-"))
    try:
        # ---- build (skipped entirely for rollbacks: the old image is reused by id) ----
        t0 = time.monotonic()
        if dep["trigger"] == "rollback":
            with conn() as c:
                image_id = c.execute("SELECT image_id FROM deployments WHERE id = %s",
                                     (dep["rollback_of"],)).fetchone()["image_id"]
            log(f"[orbit] rollback: reusing image {image_id[:19]} from deployment #{dep['rollback_of']}, no rebuild")
        else:
            src = work / "src"
            try:
                sha, msg = clone(project, dep, src, log)
            except Exception as e:
                mark_failed(dep_id, "building", "clone", str(e), log)
                return "done"
            with conn() as c:
                c.execute("UPDATE deployments SET commit_sha = %s, commit_message = coalesce(commit_message, %s) WHERE id = %s",
                          (sha, msg, dep_id))
            metrics.PHASE.labels("clone").observe(time.monotonic() - t0)

            if project["root_dir"]:
                src = src / project["root_dir"]
                if not src.is_dir():
                    mark_failed(dep_id, "building", "clone", f"root_dir {project['root_dir']!r} not found in repo", log)
                    return "done"
                log(f"[orbit] building from subdirectory {project['root_dir']}")
            stack, dockerfile = detect(src)
            log(f"[orbit] detected stack: {stack}")
            if stack == "unknown":
                mark_failed(dep_id, "building", "build",
                            "could not detect how to build: no Dockerfile, package.json, requirements.txt or index.html", log)
                return "done"
            if dockerfile:
                (src / "Dockerfile").write_text(dockerfile)
                log("[orbit] generated Dockerfile:")
                for line in dockerfile.splitlines():
                    log("    " + line)

            t1 = time.monotonic()
            image_id, err = backend.build(src, project, dep_id, log,
                                          should_cancel=lambda: status_of(dep_id) == "cancelled")
            metrics.PHASE.labels("build").observe(time.monotonic() - t1)
            if err == "cancelled":
                log("[orbit] build cancelled by user")
                return "done"
            if not image_id:
                mark_failed(dep_id, "building", "build", err, log)
                return "done"
            log(f"[orbit] built image {image_id}")

        with conn() as c:
            if not states.transition(c, dep_id, "building", "deploying", image_id=image_id):
                log("[orbit] deployment was cancelled before rollout")
                return "done"

        # ---- rollout: start the new version, gate on health, then switch traffic ----
        t2 = time.monotonic()
        with conn() as c:
            previous = c.execute(
                """SELECT * FROM deployments WHERE project_id = %s AND environment = %s AND status = 'live'
                   ORDER BY id DESC LIMIT 1""", (project["id"], env)).fetchone()
        run_env = {**envs, "PORT": str(project["port"])}
        try:
            result = backend.rollout(project, dep, image_id, run_env, host, previous, log)
        except Exception as e:
            traceback.print_exc()
            mark_failed(dep_id, "deploying", "rollout", f"{type(e).__name__}: {e}", log)
            return "done"
        if not result.ok:
            rt = redact(result.runtime_log, secrets)
            for line in rt.splitlines()[-40:]:
                log("  | " + line)
            with conn() as c:
                c.execute("UPDATE deployments SET container_name = %s, evidence = %s WHERE id = %s",
                          (result.handle, json.dumps(result.evidence), dep_id))
            archive_logs(dep_id, rt)
            mark_failed(dep_id, "deploying", result.phase, result.detail, log)
            return "done"
        metrics.PHASE.labels("rollout").observe(time.monotonic() - t2)

        url = f"{config.PUBLIC_SCHEME}://{host}{config.PUBLIC_PORT_SUFFIX}"
        with conn() as c:
            c.execute("UPDATE deployments SET container_name = %s WHERE id = %s", (result.handle, dep_id))
            replaced = c.execute(
                """UPDATE deployments SET status = 'replaced', finished_at = now()
                   WHERE project_id = %s AND environment = %s AND status = 'live' AND id <> %s
                   RETURNING id, container_name""",
                (project["id"], env, dep_id)).fetchall()
            states.transition(c, dep_id, "deploying", "live", url=url)
        try:
            backend.after_live(project, {**dep, "container_name": result.handle}, replaced)
        except Exception:
            traceback.print_exc()
        total = time.time() - dep["queued_at"].timestamp()
        metrics.DEPLOYS.labels("live").inc()
        metrics.PUSH_TO_LIVE.labels(dep["trigger"]).observe(total)
        log(f"[orbit] LIVE at {url} ({total:.1f}s after queueing)")
        return "done"
    finally:
        shutil.rmtree(work, ignore_errors=True)
        final = status_of(dep_id)
        if final in states.TERMINAL:
            archive_logs(dep_id)
            logs.close(dep_id, final)


def run_teardown(job) -> str:
    p = job["payload"]
    project, env = p["project"], p.get("environment")
    backends.get().teardown(project, env)
    print(f"[worker] teardown {project} {env or '(all)'}")
    return "done"


def run_diagnose(job) -> str:
    doctor.diagnose(job["deployment_id"])
    return "done"


HANDLERS = {"deploy": run_deploy, "teardown": run_teardown, "diagnose": run_diagnose}


def reap_once() -> None:
    with conn() as c:
        requeued, dead = jobqueue.reap(c)
        for d in dead:
            if d["deployment_id"]:
                for src in ("building", "deploying"):
                    states.transition(c, d["deployment_id"], src, "failed",
                                      failure_phase="worker_lost",
                                      failure_detail="worker stopped heartbeating; max attempts reached")
    if requeued:
        print(f"[worker] reaper requeued jobs {requeued}")


def recover_orphans() -> None:
    """A requeued deploy job whose deployment is mid-flight from a dead worker restarts from queued."""
    with conn() as c:
        c.execute(
            """UPDATE deployments d SET status = 'queued'
               FROM build_jobs j
               WHERE j.deployment_id = d.id AND j.kind = 'deploy' AND j.status = 'queued'
                 AND d.status IN ('building', 'deploying')""")


def main() -> None:
    db.migrate()
    metrics.serve_worker_metrics()
    print(f"[worker] {WORKER_ID} started")
    last_reap = 0.0
    next_cleanup = time.monotonic() + 60   # first pass a minute after start, then every INTERVAL_S
    registry = cleanup.registry_client()
    while True:
        if time.monotonic() - last_reap > 10:
            last_reap = time.monotonic()
            try:
                reap_once()
                recover_orphans()
            except Exception:
                traceback.print_exc()
        if time.monotonic() > next_cleanup:
            next_cleanup = time.monotonic() + cleanup.INTERVAL_S
            try:
                cleanup.run_once(conn, registry)
            except Exception:
                traceback.print_exc()
        with conn() as c:
            job = jobqueue.claim(c, WORKER_ID)
            metrics.QUEUE_DEPTH.set(jobqueue.depth(c))
        if not job:
            time.sleep(0.5)
            continue
        status = "failed"
        try:
            with Heartbeat(job["id"]):
                status = HANDLERS[job["kind"]](job)
        except Exception:
            traceback.print_exc()
            if job["deployment_id"]:
                try:
                    cur = status_of(job["deployment_id"])
                    if cur in ("building", "deploying"):
                        mark_failed(job["deployment_id"], cur, "internal", traceback.format_exc()[-1500:],
                                    lambda l: logs.append(job["deployment_id"], l))
                        logs.close(job["deployment_id"], "failed")
                except Exception:
                    traceback.print_exc()
        if status != "requeued":
            with conn() as c:
                jobqueue.finish(c, job["id"], "done" if status == "done" else "failed")


if __name__ == "__main__":
    main()
