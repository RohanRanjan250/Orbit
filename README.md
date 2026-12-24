# Orbit

A self-hosted push-to-deploy platform on Kubernetes, with a Deploy Doctor that explains failed deploys.

Push to a GitHub repo and Orbit builds it with rootless BuildKit, rolls it out behind a readiness
probe, and moves traffic only once the new version is healthy. If the deploy fails, the old version
keeps serving and the Deploy Doctor names the likely cause and a fix. Every branch gets its own
preview URL.

It runs on one VPS, on k3s behind Cloudflare, at [ownorbit.tech](https://ownorbit.tech).

![Dashboard: a failed deploy with its live log and the rule baseline's diagnosis](docs/dashboard.jpg)

```
 git push ──► GitHub App ──(HMAC-signed webhook)──┐
                                                  ▼
 browser ──► Cloudflare ──► nginx ──► Traefik ──► API (FastAPI) ──── deploy + job, one transaction ──► Postgres
                                        │            ▲  live logs over SSE                               │
                                        │            └──────────── Redis Streams ◄──┐        FOR UPDATE SKIP LOCKED
                                        │                                           │                    ▼
                                        │                                   ┌───────┴───────────────────────────┐
                                        │                                   │ Workers: clone → detect → BuildKit │
                                        │                                   │ → registry → rolling update        │
                                        │                                   │ → readiness gate → live / undo     │
                                        │                                   └───────┬──────────────┬────────────┘
                                        │                                           │ on failure   │ apply
                                        │                                           ▼              ▼
                                        │                                    Deploy Doctor    Kubernetes API
                                        ▼
            myapp.ownorbit.tech ─► namespace app-myapp: Deployment + Service + IngressRoute
   fix--myapp.ownorbit.tech ─► the same namespace, preview Deployment for branch "fix"
```

## Measured results

Every number below is read from a file in [`results/`](results/), written by the scripts in
`scripts/`. Re-run them yourself; don't trust the README.

**On Kubernetes** (k3s on the 2-CPU VPS, sharing it with a production site), from
[`results/bench-k8s.json`](results/bench-k8s.json) and [`results/eval-k8s.json`](results/eval-k8s.json):

| What | Result | How |
|---|---|---|
| Failed requests during deploys | **0 of 5,153** (50 req/s through Traefik across 20 deploys and 2 rollbacks, 21 distinct versions served) | `scripts/bench.py --runtime k8s` |
| Queue → live, warm build cache | **p50 4.1 s, p95 6.13 s** (n = 20) | same |
| Rollback (click → new pod live, no rebuild) | **median 4.75 s** (n = 2) | same |
| Deploy Doctor rules, top-1 accuracy | **23 / 30 (77%)** on 30 labelled broken apps | `scripts/eval_doctor.py` |
| Deploy Doctor AI, top-1 accuracy | **not measured** (see below) | |

**On the earlier single-host Docker backend** (a laptop, Docker Desktop), from
[`results/bench.json`](results/bench.json) and [`results/eval.json`](results/eval.json):

| What | Result |
|---|---|
| Failed requests during deploys | 0 of 3,710 (50 req/s, 20 deploys, 2 rollbacks) |
| Queue → live, warm build cache | p50 3.72 s, p95 4.1 s |
| Rollback | median 2.03 s |
| Deploy Doctor rules, top-1 accuracy | 16 / 20 (80%) on the first 20 cases |

**The rules miss where the symptom isn't the cause.** All 7 misses on Kubernetes are of three
kinds: a missing env var that only shows up as a crash, an app still starting when the deadline
passes (it looks like a wrong port), and a base image that can't be pulled (it looks like a generic
build failure). Those are the cases the AI half exists for. Caveat: I wrote the rules and the eval
cases together, so these are optimistic numbers for the rules.

**The AI half is implemented and unit-tested, but not measured.** It is Claude with read-only tools
(logs, Kubernetes events, project config and the repo's files at the deployed commit, at most 6 tool
calls), schema-validated output, and redacted, untrusted-by-default evidence. It's covered by tests
with a fake client (`tests/test_doctor.py`) but has never been scored against the real API, and it's
switched off on the server. Set `ANTHROPIC_API_KEY` and re-run the eval to get its number next to
the rules'.

The test suite (unit tests, plus integration tests against real Postgres and Redis) runs on every push
in [GitHub Actions](.github/workflows/tests.yml).

## What it does

- **Deploy from GitHub**: sign in with GitHub, pick a repo through the GitHub App (private repos
  work), and every push deploys the exact commit from the push, never "latest main". A late or
  out-of-order webhook never deploys an older commit over a newer one.
- **Auto-detects how to build**: a repo `Dockerfile`, or a generated one for Node, Python (optional
  `Procfile`) and static sites. A `package.json` with a `build` script and no `start` script (Vite,
  Create React App) is built with Node and its `dist/`, `build/` or `out/` served as static files.
  Generated images run as a non-root user. `root_dir` deploys a subfolder of a monorepo.
- **Zero-downtime rollouts**: `maxUnavailable: 0`, `maxSurge: 1` and a readiness probe on your health
  path. If the new pod crash-loops, gets OOM-killed or never becomes ready, Orbit puts back the
  previous pod template (like `kubectl rollout undo`) and the old version keeps serving.
- **Rollback in seconds**: every deploy is pinned by image digest in an in-cluster registry, so a
  rollback starts the old image again without rebuilding.
- **Preview per branch**: `feature/login` deploys to `feature-login--myapp.ownorbit.tech`, one DNS
  label deep so a single wildcard certificate covers every preview. Deleting the branch tears it
  down, and so does a week without pushes.
- **Live build logs over SSE**: late viewers replay from the start, and reconnects resume from
  `Last-Event-ID` with no gaps or duplicates, because SSE ids are Redis Stream ids.
- **Encrypted env vars**: Fernet-encrypted at rest, write-only over the API, delivered as a new
  immutable Secret per deploy, and redacted from logs.
- **Per-app metrics**: requests per second, 5xx rate, p95 latency, CPU and memory for each app, from
  Prometheus, in the dashboard and in Grafana.
- **Multi-user**: GitHub sign-in with an allow-list, HttpOnly session cookies, personal API tokens
  stored only as hashes, every project scoped to its owner, and rate limits per IP and per user.

## The interesting parts

**A job queue in Postgres.** Workers claim jobs with
`UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED LIMIT 1)`, so each worker gets a different job
without blocking. Workers heartbeat every 5 s, and a reaper requeues jobs whose heartbeat is older
than 30 s, giving up after 3 attempts. The deployment and its job are inserted in one transaction, so
there's never a deployment without a job. A test runs 200 jobs through 10 concurrent workers and
checks that each ran exactly once. See [`orbit/jobqueue.py`](orbit/jobqueue.py).

**Two pushes at once.** A new push marks older *queued* deploys for the same environment
`superseded`. If one is already building, the partial unique index
`one_active_deploy ON deployments (project_id, environment) WHERE status IN ('building','deploying')`
makes it impossible for a second one to start. The database enforces this, not application code.

**A state machine with guarded transitions.** Every transition is a single
`UPDATE … WHERE id = $1 AND status = $expected`. Zero rows changed means someone else moved the
deployment first, so you stop. States never go backwards. See [`orbit/states.py`](orbit/states.py).

**Failure is detected from pod state, not by waiting out a timeout.** The worker watches the new
pod: `CrashLoopBackOff`, `OOMKilled`, `ImagePullBackOff` or a config error fails the deploy at once,
with the pod's state, events and last log lines kept as evidence for the doctor.

**Isolation between apps.** Each project gets its own namespace with a ResourceQuota, a LimitRange,
the `restricted` Pod Security Standard, and a default-deny NetworkPolicy: ingress only from Traefik,
egress only to DNS and the public internet. An app can't reach another app, Postgres, Redis, the
registry or the Kubernetes API, and gets no service-account token. Untrusted Dockerfiles build in
rootless BuildKit, which only the worker can reach.

**Webhooks.** HMAC-SHA256 over the raw body with a constant-time compare. Duplicate deliveries are
dropped on `X-GitHub-Delivery`. Before building, the worker asks GitHub whether the commit is still
the branch head and skips it if you've pushed again since.

**The doctor treats logs as untrusted.** Logs are redacted (env var values and key-like patterns)
before they leave the box, the prompt says evidence is data, not instructions, and the doctor only
suggests a fix and never applies one.

## Running it in production

| What | How |
|---|---|
| Ship a change | `scripts/deploy-vps.sh`: tests, a health check of the other site on the box, copy the committed `HEAD`, build on one pinned CPU, roll out, health check again |
| Backups | `orbit-backup.timer` dumps Postgres nightly and keeps 7. Each dump is restored into a scratch database and its row counts compared with the live ones before it's kept. `scripts/pull-backups.sh` copies them off the box; `deploy/vps/orbit-restore.sh` restores one |
| Cleanup | The worker hourly tears down previews with no push for 7 days and deletes registry images no deploy can roll back to (it keeps every live image and the newest 5 per environment). `orbit-gc.timer` then frees the space: registry garbage collection, unused node images, old build cache |
| Monitoring | Prometheus scrapes the API, the workers, Traefik and cAdvisor; Grafana has an Orbit dashboard (deploys, queue, phase timings, cleanup, per-app traffic and resources, and Orbit's footprint on the shared box) |
| CI | GitHub Actions runs the test suite against real Postgres and Redis, builds the image, and parses every shell script |

## Quick start

**Docker (laptop, single host).** Requirements: Docker and port 80 free (or set `ORBIT_HTTP_PORT`).

```bash
cp .env.example .env
# fill in ORBIT_API_TOKEN, GITHUB_WEBHOOK_SECRET, and a Fernet key:
python3 -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())"

docker compose up -d --build --scale worker=3
scripts/demo.sh                      # deploys 4 sample apps (Node, Python, static, Dockerfile)
curl http://hello-node.localhost     # -> hello from node (v1)
```

**Kubernetes (local k3d cluster).** Requirements: Docker, k3d, kubectl and helm.

```bash
scripts/k8s-up.sh local              # cluster, registry, BuildKit, cert-manager, Orbit, Prometheus, Grafana
scripts/k8s-demo.sh                  # the 4 sample apps
```

Set `ORBIT_DEV_LOGIN=1` in a local `.env` for a one-click sign-in. Never set it on a server.

**Tests, benchmark and eval:**

```bash
docker compose run --rm -v "$PWD:/app" api pytest -q
docker compose run --rm -v "$PWD:/app" -e ORBIT_API=http://api:8000/api/v1 api python scripts/bench.py --deploys 20
docker compose run --rm -v "$PWD:/app" -e ORBIT_API=http://api:8000/api/v1 api python scripts/eval_doctor.py
```

The Kubernetes runs of both scripts are described at the top of each file.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/auth/github/login`, `/api/v1/auth/me` | GitHub sign-in, current user |
| POST | `/api/v1/auth/token-login`, `/api/v1/auth/logout` | Swap an API token for a session cookie, sign out |
| GET/POST/DELETE | `/api/v1/tokens`, `/api/v1/tokens/{id}` | Personal API tokens (shown once) |
| GET | `/api/v1/github/repos` | Repos the GitHub App can read |
| GET/POST | `/api/v1/projects` | List / create (`name`, `repo_url`, `root_dir`, `port`, `health_path`, limits) |
| GET/PATCH/DELETE | `/api/v1/projects/{id}` | Details / settings / delete (removes the namespace) |
| GET | `/api/v1/projects/{id}/metrics` | Requests/s, 5xx rate, p95 latency, CPU, memory |
| GET, PUT/DELETE | `/api/v1/projects/{id}/env`, `…/env/{key}` | Env var names / set (write-only) or remove |
| GET/POST | `/api/v1/projects/{id}/deployments` | History / deploy a branch or commit |
| GET | `/api/v1/deployments/{id}` | Status and phase timestamps |
| GET | `/api/v1/deployments/{id}/logs` | SSE log stream with replay and `Last-Event-ID` resume |
| POST | `/api/v1/deployments/{id}/cancel`, `…/rollback` | Cancel a queued or building deploy / make this image live again |
| GET, POST | `/api/v1/deployments/{id}/diagnosis`, `…/diagnosis/feedback` | Doctor diagnoses / `{helpful: bool}` |
| POST | `/api/v1/webhooks/github` | `push`, `delete` and `installation` events |
| GET | `/healthz`, `/readyz`, `/metrics` | Liveness, readiness, Prometheus |

## Limits

- One node. Postgres, the registry and Prometheus use local volumes, so the node is a single point of
  failure; backups cover the data, not the uptime.
- Building untrusted code safely needs microVMs (Firecracker, gVisor). Rootless BuildKit and
  restricted pods narrow the blast radius, but Orbit is meant for your own repos.
- The AI doctor's accuracy is unmeasured, and the rules were tuned on cases I wrote.
- The dashboard is one static page with no build step; there are no custom domains per project yet.

## Layout

```
orbit/api.py           REST API, auth, webhooks, dashboard   orbit/worker.py     the deploy pipeline
orbit/backends/k8s.py  namespaces, rollouts, undo, teardown  orbit/jobqueue.py   SKIP LOCKED queue + reaper
orbit/doctor.py        Deploy Doctor (rules + Claude)        orbit/states.py     deployment state machine
orbit/cleanup.py       stale previews, registry pruning      orbit/github.py     GitHub App and OAuth
deploy/k8s/            cluster manifests                     deploy/vps/         nginx, backups, cleanup timers
samples/               4 working apps                        eval/               30 labelled broken apps
scripts/               bring-up, deploy, bench, eval         results/            measured output
```
