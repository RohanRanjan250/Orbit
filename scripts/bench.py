"""Measure Orbit's headline numbers: queue-to-live time, rollback time, and failed requests while
deploying under constant load. Every number in the README comes from the file this writes.

Docker (compose):
    docker compose run --rm -v "$PWD:/app" -e ORBIT_API=http://api:8000/api/v1 api python scripts/bench.py --deploys 20

Kubernetes (on the server, inside the API pod; load goes through k3s Traefik like real traffic):
    k3s kubectl -n orbit-system exec deploy/api -- env ORBIT_API=http://localhost:8000/api/v1 \
      ORBIT_EDGE=http://traefik.kube-system.svc.cluster.local ORBIT_SAMPLES=/app/samples \
      python scripts/bench.py --deploys 20 --runtime k8s --out /tmp/bench-k8s.json
"""
import argparse
import json
import os
import pathlib
import statistics
import threading
import time

import httpx

API = os.environ.get("ORBIT_API", "http://localhost:8000/api/v1")
EDGE = os.environ.get("ORBIT_EDGE", "http://traefik:80")
SAMPLES = os.environ.get("ORBIT_SAMPLES", "/samples")
H = {"Authorization": f"Bearer {os.environ['ORBIT_API_TOKEN']}"}
c = httpx.Client(base_url=API, headers=H, timeout=30)


def project(name: str, src: str) -> dict:
    for p in c.get("/projects").json():
        if p["name"] == name:
            return p
    return c.post("/projects", json={"name": name, "repo_url": f"dir:{SAMPLES}/{src}"}).raise_for_status().json()


def wait(dep_id: int, timeout=300) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        d = c.get(f"/deployments/{dep_id}").json()
        if d["status"] in ("live", "failed", "superseded", "cancelled", "replaced"):
            return d
        time.sleep(0.25)
    raise TimeoutError(dep_id)


def secs(a, b):
    from datetime import datetime
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


class Load:
    """Constant request loop against the app through the edge router."""

    def __init__(self, host: str, rps: int = 50):
        self.host, self.interval, self.stop = host, 1 / rps, threading.Event()
        self.ok = self.fail = 0
        self.errors: list[str] = []
        self.bodies: set[str] = set()

    def run(self):
        with httpx.Client(timeout=5) as cl:
            while not self.stop.is_set():
                t = time.monotonic()
                try:
                    r = cl.get(EDGE + "/", headers={"Host": self.host})
                    if r.status_code == 200:
                        self.ok += 1
                        self.bodies.add(r.text.strip())
                    else:
                        self.fail += 1
                        self.errors.append(f"HTTP {r.status_code}")
                except httpx.HTTPError as e:
                    self.fail += 1
                    self.errors.append(type(e).__name__)
                time.sleep(max(0, self.interval - (time.monotonic() - t)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--deploys", type=int, default=10)
    ap.add_argument("--rps", type=int, default=50)
    ap.add_argument("--runtime", default="docker", help="label recorded in the result")
    ap.add_argument("--out", default="results/bench.json")
    ap.add_argument("--delete", action="store_true", help="delete the bench project afterwards")
    args = ap.parse_args()

    p = project("bench", "hello-node")
    host = f"bench.{os.environ.get('ORBIT_DOMAIN', 'localhost')}"
    print("cold deploy (fresh image tag, may hit layer cache from other projects)...")
    first = wait(c.post(f"/projects/{p['id']}/deployments", json={}).json()["id"])
    assert first["status"] == "live", first

    load = Load(host, args.rps)
    th = threading.Thread(target=load.run, daemon=True)
    th.start()
    time.sleep(2)

    builds, totals, live_ids = [], [], [first["id"]]
    for i in range(args.deploys):
        c.put(f"/projects/{p['id']}/env/APP_VERSION", json={"value": f"v{i + 2}"})
        d = wait(c.post(f"/projects/{p['id']}/deployments", json={}).json()["id"])
        assert d["status"] == "live", d
        live_ids.append(d["id"])
        builds.append(secs(d["build_started_at"], d["build_finished_at"]))
        totals.append(secs(d["queued_at"], d["live_at"]))
        print(f"  deploy {i + 1}: queued->live {totals[-1]:.2f}s (build {builds[-1]:.2f}s)")

    rollbacks = []
    for target in live_ids[-3:-1]:
        t0 = time.monotonic()
        d = wait(c.post(f"/deployments/{target}/rollback").json()["id"])
        assert d["status"] == "live", d
        rollbacks.append(time.monotonic() - t0)
        print(f"  rollback to #{target}: {rollbacks[-1]:.2f}s (click -> live)")

    time.sleep(3)
    load.stop.set()
    th.join()

    if args.delete:
        c.delete(f"/projects/{p['id']}")

    result = {
        "runtime": args.runtime,
        "load_target": f"{EDGE} with Host: {host}",
        "deploys_measured": args.deploys,
        "push_to_live_s": {"p50": round(statistics.median(totals), 2), "p95": round(pct(totals, 95), 2),
                           "max": round(max(totals), 2)},
        "warm_build_s": {"p50": round(statistics.median(builds), 2)},
        "cold_first_deploy_s": round(secs(first["queued_at"], first["live_at"]), 2),
        "rollback_s": {"runs": len(rollbacks), "median": round(statistics.median(rollbacks), 2),
                       "max": round(max(rollbacks), 2)},
        "zero_downtime": {"requests": load.ok + load.fail, "failed": load.fail, "rps_target": args.rps,
                          "errors": sorted(set(load.errors)), "distinct_versions_seen": len(load.bodies)},
    }
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
