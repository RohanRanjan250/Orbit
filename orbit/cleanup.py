"""Housekeeping the worker runs on a timer.

1. Previews nobody pushed to for ORBIT_PREVIEW_TTL_DAYS (default 7) are torn down, like a deleted branch.
2. Registry images that nothing can roll back to any more are deleted. Kept: every live image, the
   newest ORBIT_KEEP_IMAGES (default 5) that went live per project and environment, and anything an
   unfinished deploy or rollback still needs. Deleting a manifest only unlinks it; the blobs are freed
   by `registry garbage-collect`, which deploy/vps/orbit-gc.sh runs on the host.

Only one worker runs a pass at a time (a transaction-scoped advisory lock), and every step is safe to
repeat, so a pass that dies halfway is simply finished by the next one.
"""
import os
import re

import httpx

from . import config, jobqueue, metrics, states

LOCK_KEY = 424243
PREVIEW_TTL_DAYS = int(os.environ.get("ORBIT_PREVIEW_TTL_DAYS", "7"))
KEEP_IMAGES = int(os.environ.get("ORBIT_KEEP_IMAGES", "5"))
INTERVAL_S = int(os.environ.get("ORBIT_CLEANUP_INTERVAL_S", "3600"))
ACTIVE = ("queued", "building", "deploying")
MANIFEST_TYPES = ", ".join([
    "application/vnd.oci.image.index.v1+json", "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json"])
TAG_RE = re.compile(r"^d(\d+)$")   # builders tag every image d<deployment id>


def retire_preview(c, project: dict, env: str) -> None:
    """Take a preview environment down: its live deploy becomes replaced and a teardown job is queued."""
    c.execute("""UPDATE deployments SET status = 'replaced', finished_at = now()
                 WHERE project_id = %s AND environment = %s AND status = 'live'""", (project["id"], env))
    jobqueue.enqueue(c, "teardown", None, {"project": project["name"], "environment": env})


def stale_previews(c, days: int = PREVIEW_TTL_DAYS) -> list[dict]:
    """Preview environments that are live but had no deploy queued for `days` days, and none in flight."""
    return c.execute(
        """SELECT p.id, p.name, d.environment, max(d.queued_at) AS last_deploy
           FROM deployments d JOIN projects p ON p.id = d.project_id
           WHERE d.environment LIKE 'preview:%%'
           GROUP BY p.id, p.name, d.environment
           HAVING max(d.queued_at) < now() - make_interval(days => %s)
              AND bool_or(d.status = 'live')
              AND NOT bool_or(d.status IN ('queued', 'building', 'deploying'))""", (days,)).fetchall()


def digest_of(image_ref: str | None) -> str | None:
    if not image_ref or "@" not in image_ref:
        return None
    return image_ref.rsplit("@", 1)[1]


def keep_digests(c, keep: int = KEEP_IMAGES) -> set[str]:
    rows = c.execute(
        """SELECT image_id FROM (
             SELECT image_id, status,
                    row_number() OVER (PARTITION BY project_id, environment ORDER BY id DESC) AS rn
             FROM deployments WHERE image_id IS NOT NULL AND status IN ('live', 'replaced')) x
           WHERE status = 'live' OR rn <= %s
           UNION
           SELECT image_id FROM deployments WHERE image_id IS NOT NULL AND status IN ('queued', 'building', 'deploying')
           UNION
           SELECT r.image_id FROM deployments d JOIN deployments r ON r.id = d.rollback_of
           WHERE d.status IN ('queued', 'building', 'deploying') AND r.image_id IS NOT NULL""",
        (keep,)).fetchall()
    return {d for d in (digest_of(r["image_id"]) for r in rows) if d}


def _paged(http: httpx.Client, url: str, key: str) -> list[str]:
    """Registry list endpoints return at most n items (the registry caps n at 1000) and a Link header."""
    out: list[str] = []
    while url:
        r = http.get(url).raise_for_status()
        out += r.json().get(key) or []
        url = r.links.get("next", {}).get("url")
    return out


def prune_registry(c, http: httpx.Client, keep: int = KEEP_IMAGES) -> list[str]:
    """Delete manifests of orbit/* images nothing needs. Returns the deleted '<repo>@<digest>' refs."""
    keep_set = keep_digests(c, keep)
    repos = _paged(http, "/v2/_catalog?n=1000", "repositories")
    deleted = []
    for repo in repos:
        if not repo.startswith("orbit/"):
            continue
        tags = _paged(http, f"/v2/{repo}/tags/list?n=1000", "tags")
        for tag in tags:
            m = TAG_RE.match(tag)
            if not m:
                continue   # not ours: leave it alone
            dep = c.execute("SELECT status FROM deployments WHERE id = %s", (int(m.group(1)),)).fetchone()
            if dep and dep["status"] not in states.TERMINAL:
                continue   # a build pushes before its deployment records the image
            r = http.head(f"/v2/{repo}/manifests/{tag}", headers={"Accept": MANIFEST_TYPES})
            digest = r.headers.get("Docker-Content-Digest")
            if r.status_code != 200 or not digest or digest in keep_set:
                continue
            res = http.delete(f"/v2/{repo}/manifests/{digest}")
            if res.status_code in (202, 404):
                deleted.append(f"{repo}@{digest}")
                keep_set.add(digest)   # other tags of the same digest are gone with it
    if deleted:
        digests = [d.split("@", 1)[1] for d in deleted]
        c.execute("""UPDATE deployments SET image_pruned_at = now()
                     WHERE image_pruned_at IS NULL AND split_part(image_id, '@', 2) = ANY(%s)""", (digests,))
    return deleted


def run_once(conn, registry: httpx.Client | None = None, log=print) -> dict | None:
    """One pass. Returns what it did, or None if another worker holds the lock."""
    with conn() as c:
        if not c.execute("SELECT pg_try_advisory_xact_lock(%s) AS ok", (LOCK_KEY,)).fetchone()["ok"]:
            return None
        previews = stale_previews(c)
        for p in previews:
            retire_preview(c, p, p["environment"])
            log(f"[cleanup] preview {p['environment']} of {p['name']}: no deploy since {p['last_deploy']:%Y-%m-%d}, tearing down")
        metrics.CLEANUP.labels("preview").inc(len(previews))

    deleted: list[str] = []
    if registry is not None:
        with conn() as c:
            if c.execute("SELECT pg_try_advisory_xact_lock(%s) AS ok", (LOCK_KEY,)).fetchone()["ok"]:
                deleted = prune_registry(c, registry)
        for ref in deleted:
            log(f"[cleanup] deleted image {ref}")
        metrics.CLEANUP.labels("image").inc(len(deleted))
    return {"previews": [f"{p['name']}/{p['environment']}" for p in previews], "images": deleted}


def registry_client() -> httpx.Client | None:
    if config.RUNTIME != "k8s":
        return None   # Docker mode keeps images in the local daemon; `docker image prune` covers it
    return httpx.Client(base_url=f"http://{config.REGISTRY_PUSH}", timeout=15)
