# Orbit

A self-hosted push-to-deploy platform with an AI Deploy Doctor.

Point Orbit at a repo, and it builds the code into an image with BuildKit, starts it behind a router,
and swaps traffic over only once the new version passes its health check. If a deploy fails, the
Deploy Doctor reads the build log, the runtime log and the container state, and tells you the likely
root cause and a fix.

![Dashboard: a failed deploy with its live log and the rule baseline's diagnosis](docs/dashboard.jpg)

```
            GitHub push ──(HMAC-signed webhook)──┐
                                                 ▼
 ┌──────────────┐  REST + SSE   ┌──────────────────────┐
 │  Dashboard   │◀─────────────▶│  Control plane API   │  FastAPI
 └──────────────┘               └───┬──────────────┬───┘
                                    │ deployment + │ live logs
                                    │ job, one txn │ (Redis Streams)
                                    ▼              ▼
                             ┌────────────┐   ┌────────┐
                             │ PostgreSQL │   │ Redis  │
                             │ state +    │   └───▲────┘
                             │ job queue  │       │ XADD
                             └─────┬──────┘       │
                  FOR UPDATE       │              │
                  SKIP LOCKED      ▼              │
                         ┌────────────────────────┴─┐  on failure  ┌───────────────┐
                         │ Workers (N)              │─────────────▶│ Deploy Doctor │──▶ Claude
                         │ clone → detect → BuildKit│              │ rules + LLM   │
                         │ → run → health-gate      │              └───────────────┘
                         │ → write route → retire   │
                         └───────────┬──────────────┘
                                     │ route files (atomic rename)
                                     ▼
   *.localhost ──▶ Traefik ──▶ [net: app-a] container   [net: app-b] container   ...
```

## Measured results

All numbers come from [`results/bench.json`](results/bench.json) and [`results/eval.json`](results/eval.json),
measured on one laptop (Docker Desktop, 10 CPUs, 8 GB) with the scripts in `scripts/`. Re-run them
yourself; don't trust the README.

| What | Result | How |
|---|---|---|
| Failed requests during deploys | **0 of 3,710** (50 req/s across 20 deploys and 2 rollbacks, 21 distinct versions served) | `scripts/bench.py` |
| Queue → live, warm build cache | **p50 3.7 s, p95 4.1 s** (n = 20) | same |
| Rollback (click → new container live, no rebuild) | **median 2.0 s** (n = 2) | same |
| Jobs run exactly once | **200 jobs, 10 concurrent workers, 0 duplicates, 0 lost** | `tests/test_queue.py` |
| Deploy Doctor rule baseline, top-1 accuracy | **16 / 20 (80%)** on a 20-app labelled eval set | `scripts/eval_doctor.py` |
| Deploy Doctor LLM, top-1 accuracy | **not measured yet**: needs an API key (see below) | same |
| Tests | 36 passing (unit and integration against real Postgres) | `pytest` |

The rule baseline misses exactly the cases where the symptom differs from the cause: a crash caused
by a missing env var (2 cases), a slow start that looks like a wrong port, and a missing base image
that looks like a generic build failure. Those four cases are the reason the LLM half exists.
Caveat: I wrote the rules and the eval cases together, so 80% is an optimistic number for the rules.

## What it does

- **Deploy from a repo**: clones at the exact commit from the push (never "latest main"), or builds
  a local directory. `root_dir` deploys a subfolder.
- **Auto-detects how to build**: a repo `Dockerfile`, or a generated one for Node (`package.json`),
  Python (`requirements.txt`, with optional `Procfile`) and static sites (`index.html`).
- **Live build logs over SSE**: late viewers replay from the start, then follow. Reconnects resume
  from `Last-Event-ID` with no gaps or duplicates, because SSE ids *are* Redis Stream ids.
- **Health-gated, zero-downtime rollouts**: the new container must pass 2 health checks before the
  route switches. If it never does, the deploy fails and the old version keeps serving.
- **One-click rollback**: every deployment records its immutable image id, so rollback starts the old
  image again. Nothing is rebuilt.
- **Preview environments per branch**: a push to `feature/login` deploys to
  `feature-login--myapp.<domain>`, one DNS label deep so a single wildcard cert covers every preview.
  Deleting the branch tears the preview down.
- **Encrypted env vars**: Fernet-encrypted at rest, write-only over the API, injected at runtime and
  redacted from logs.
- **Deploy Doctor**: a rule-based baseline plus Claude with schema-validated structured output, on
  every failure.
- **Dashboard**: projects, deploy history with phase timings, live logs, rollback, cancel, env vars,
  diagnoses with feedback.
- **Prometheus metrics** on `/metrics` (API) and `:9100` (workers): deploys by status, phase durations,
  queue depth, queue wait, diagnoses by category.

## The interesting parts

**A job queue in Postgres.** Workers claim jobs with
`UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED LIMIT 1)`, so each worker gets a different job
without blocking. Workers heartbeat every 5 s. A reaper requeues jobs whose heartbeat is older than
30 s, and after 3 attempts marks them failed. The deployment and its job are inserted in one
transaction, so there's never a deployment without a job. See [`orbit/jobqueue.py`](orbit/jobqueue.py).

**Two pushes at once.** A new push marks older *queued* deploys for the same environment
`superseded`. If one is already building, the partial unique index
`one_active_deploy ON deployments (project_id, environment) WHERE status IN ('building','deploying')`
makes it impossible for a second one to start. The database enforces this, not application code. The
losing worker puts the job back with a short delay.

**A state machine with guarded transitions.** Every transition is a single
`UPDATE … WHERE id = $1 AND status = $expected`. Zero rows changed means someone else moved the
deployment first, so you stop. States never go backwards. See [`orbit/states.py`](orbit/states.py).

**Webhooks.** HMAC-SHA256 over the raw body with a constant-time compare. Duplicate deliveries are
dropped on `X-GitHub-Delivery`. A late delivery for a commit that was already deployed is ignored.

**Routing without downtime.** The worker writes a Traefik dynamic-config file (write to a temp file,
then an atomic rename). It waits until Traefik's API reports the new upstream, and only then retires
the old container, after a 2 s drain, off the hot path.

**Isolation between apps.** Each project gets its own Docker network. Only the router and the
workers join every network. Checked by hand from inside an app container: another project's app
times out, and Postgres and Redis don't resolve at all. App containers run with `cap_drop: ALL`,
`no-new-privileges`, and memory, swap, CPU and PID limits.

**The doctor treats logs as untrusted.** Logs are redacted (env var values and key-like patterns)
before they leave the box. The system prompt says evidence is data, not instructions. The doctor only
suggests a fix and never applies one, and the output must match a fixed category schema.

## Quick start

Requirements: Docker (Desktop or Engine) and port 80 free (or set `ORBIT_HTTP_PORT`).

```bash
cp .env.example .env
# fill in ORBIT_API_TOKEN, GITHUB_WEBHOOK_SECRET, and a Fernet key:
python3 -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())"

docker compose up -d --build --scale worker=3
scripts/demo.sh                      # deploys 4 sample apps (Node, Python, static, Dockerfile)
curl http://hello-node.localhost     # -> hello from node (v1)
open http://localhost:8000           # dashboard; paste ORBIT_API_TOKEN
```

Run the tests, benchmark and eval:

```bash
docker compose run --rm -v "$PWD:/app" api pytest -q --cov=orbit
docker compose run --rm -v "$PWD:/app" -e ORBIT_API=http://api:8000/api/v1 api python scripts/bench.py --deploys 20
docker compose run --rm -v "$PWD:/app" -e ORBIT_API=http://api:8000/api/v1 api python scripts/eval_doctor.py
```

To score the LLM half too, set `ANTHROPIC_API_KEY` in `.env`, restart the workers, and re-run the eval.
It records accuracy, median latency and cost per diagnosis next to the baseline. The model defaults to
`claude-opus-5-5` (override with `ORBIT_DOCTOR_MODEL`). Server-side refusal fallback is turned on, and
a declined request falls back to the rule diagnosis.

### Real GitHub pushes

Create a project with `repo_url` set to the repo's https clone URL and `repo_full_name` set to
`owner/repo`. Expose the API with a tunnel (for example `cloudflared tunnel --url http://localhost:8000`).
Then add a webhook to the repo pointing at `/api/v1/webhooks/github`, using content type JSON, your
`GITHUB_WEBHOOK_SECRET`, and the `push` and `delete` events.

## API

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/api/v1/projects` | List / create (`name`, `repo_url`, `root_dir`, `port`, `health_path`, limits) |
| GET/PATCH/DELETE | `/api/v1/projects/{id}` | Details / settings / delete (tears down containers, routes, network) |
| GET | `/api/v1/projects/{id}/env` | Env var **names** |
| PUT/DELETE | `/api/v1/projects/{id}/env/{key}` | Set (write-only) / remove |
| GET/POST | `/api/v1/projects/{id}/deployments` | History / manual deploy of a branch or commit |
| GET | `/api/v1/deployments/{id}` | Status and phase timestamps |
| GET | `/api/v1/deployments/{id}/logs` | SSE log stream with replay and `Last-Event-ID` resume |
| POST | `/api/v1/deployments/{id}/cancel` | Cancel queued or building |
| POST | `/api/v1/deployments/{id}/rollback` | Make this deployment's image live again |
| GET | `/api/v1/deployments/{id}/diagnosis` | Rule and LLM diagnoses, with latency and cost |
| POST | `/api/v1/deployments/{id}/diagnosis/feedback` | `{helpful: bool}` |
| POST | `/api/v1/webhooks/github` | `push` and `delete` events |
| GET | `/healthz`, `/readyz`, `/metrics` | Liveness, readiness, Prometheus |

## Scope and honest limits

[`docs/design.md`](docs/design.md) is the full design, which targets k3s. This repo implements it on a
single Docker host. The concepts map one-to-one:

| Design (k3s) | This implementation |
|---|---|
| Namespace per project + default-deny NetworkPolicy | Docker network per project |
| Deployment + readiness probe + rolling update | Start new container, health-gate, switch route, retire old |
| IngressRoute | Traefik file-provider route, written atomically |
| Registry + image digest | Local image id (`sha256:…`) |
| GitHub OAuth, multi-user | One API token, single tenant |
| Next.js dashboard | One static page served by the API |
| Wildcard TLS via cert-manager DNS-01 | Plain HTTP on `*.localhost` |

Other limits:

- Building untrusted code safely needs microVMs (Firecracker, gVisor). Orbit is for your own repos.
  The worker has the Docker socket, which is root-equivalent on the host.
- The doctor gathers its evidence up front and makes a single call. A tool-calling version that reads
  repo files is the next step.
- The LLM accuracy number is still missing, and so is a load-tested multi-node setup.

## Layout

```
orbit/api.py        control plane (FastAPI)       orbit/worker.py    build/deploy pipeline
orbit/jobqueue.py   SKIP LOCKED queue + reaper    orbit/states.py    deployment state machine
orbit/runtime.py    containers, networks, routes  orbit/doctor.py    Deploy Doctor (rules + Claude)
orbit/detect.py     stack detection               orbit/util.py      slugs, HMAC, redaction, crypto
samples/            4 working apps                eval/              20 labelled broken apps
scripts/            demo, bench, eval             results/           measured output
```
