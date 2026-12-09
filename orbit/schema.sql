-- Idempotent schema; applied on API/worker start.
CREATE TABLE IF NOT EXISTS projects (
  id                BIGSERIAL PRIMARY KEY,
  name              TEXT NOT NULL UNIQUE,              -- DNS-safe slug
  repo_url          TEXT NOT NULL,                     -- https git URL, or dir:/samples/<x>
  repo_full_name    TEXT,                              -- "owner/repo", used to match webhooks
  production_branch TEXT NOT NULL DEFAULT 'main',
  port              INT  NOT NULL DEFAULT 8080,
  health_path       TEXT NOT NULL DEFAULT '/',
  cpu_limit_milli   INT  NOT NULL DEFAULT 500,
  mem_limit_mb      INT  NOT NULL DEFAULT 256,
  rollout_timeout_s INT  NOT NULL DEFAULT 60,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE projects ADD COLUMN IF NOT EXISTS root_dir TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS env_vars (
  id              BIGSERIAL PRIMARY KEY,
  project_id      BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  key             TEXT NOT NULL,
  value_encrypted BYTEA NOT NULL,
  UNIQUE (project_id, key)
);

CREATE TABLE IF NOT EXISTS deployments (
  id                BIGSERIAL PRIMARY KEY,
  project_id        BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  environment       TEXT NOT NULL,                     -- production | preview:<branch>
  branch            TEXT NOT NULL,
  commit_sha        TEXT,
  commit_message    TEXT,
  trigger           TEXT NOT NULL,                     -- push | manual | rollback
  status            TEXT NOT NULL DEFAULT 'queued',
  image_id          TEXT,                              -- sha256:... immutable image id
  rollback_of       BIGINT REFERENCES deployments(id),
  container_name    TEXT,
  url               TEXT,
  failure_phase     TEXT,                              -- clone | build | rollout | healthcheck
  failure_detail    TEXT,
  queued_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  build_started_at  TIMESTAMPTZ,
  build_finished_at TIMESTAMPTZ,
  live_at           TIMESTAMPTZ,
  finished_at       TIMESTAMPTZ
);
ALTER TABLE deployments ADD COLUMN IF NOT EXISTS evidence JSONB;
CREATE INDEX IF NOT EXISTS deployments_project ON deployments (project_id, id DESC);

-- The database, not app code, guarantees one active deploy per project+environment.
CREATE UNIQUE INDEX IF NOT EXISTS one_active_deploy
  ON deployments (project_id, environment)
  WHERE status IN ('building', 'deploying');

CREATE TABLE IF NOT EXISTS build_jobs (
  id            BIGSERIAL PRIMARY KEY,
  deployment_id BIGINT REFERENCES deployments(id) ON DELETE CASCADE,
  kind          TEXT NOT NULL DEFAULT 'deploy',        -- deploy | teardown | diagnose
  payload       JSONB NOT NULL DEFAULT '{}',
  status        TEXT NOT NULL DEFAULT 'queued',        -- queued | running | done | failed | cancelled
  attempts      INT  NOT NULL DEFAULT 0,
  run_after     TIMESTAMPTZ NOT NULL DEFAULT now(),
  locked_by     TEXT,
  heartbeat_at  TIMESTAMPTZ,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS build_jobs_queued ON build_jobs (run_after) WHERE status = 'queued';

-- Test-only side table: proves each job body ran exactly once.
CREATE TABLE IF NOT EXISTS job_runs (job_id BIGINT NOT NULL, worker TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
  delivery_id TEXT PRIMARY KEY,
  event       TEXT NOT NULL,
  received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS deployment_logs (
  deployment_id BIGINT PRIMARY KEY REFERENCES deployments(id) ON DELETE CASCADE,
  build_log     TEXT NOT NULL,
  runtime_log   TEXT
);

CREATE TABLE IF NOT EXISTS diagnoses (
  id            BIGSERIAL PRIMARY KEY,
  deployment_id BIGINT NOT NULL REFERENCES deployments(id) ON DELETE CASCADE,
  source        TEXT NOT NULL,                         -- rules | llm
  category      TEXT NOT NULL,
  summary       TEXT NOT NULL,
  evidence      JSONB NOT NULL,
  suggested_fix TEXT,
  confidence    REAL,
  model         TEXT,
  latency_ms    INT,
  input_tokens  INT,
  output_tokens INT,
  user_feedback TEXT,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Users, sessions and personal API tokens (multi-tenant control plane)
CREATE TABLE IF NOT EXISTS users (
  id           BIGSERIAL PRIMARY KEY,
  github_id    BIGINT UNIQUE,
  login        TEXT NOT NULL UNIQUE,
  avatar_url   TEXT,
  is_admin     BOOLEAN NOT NULL DEFAULT false,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO users (login, is_admin) VALUES ('admin', true) ON CONFLICT (login) DO NOTHING;

CREATE TABLE IF NOT EXISTS sessions (
  id_hash     TEXT PRIMARY KEY,                      -- sha256 of the cookie value; the raw value is never stored
  user_id     BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires_at  TIMESTAMPTZ NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_tokens (
  id           BIGSERIAL PRIMARY KEY,
  user_id      BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name         TEXT NOT NULL,
  token_hash   TEXT NOT NULL UNIQUE,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_used_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS github_installations (
  installation_id BIGINT PRIMARY KEY,
  account_login   TEXT NOT NULL,
  owner_user_id   BIGINT REFERENCES users(id) ON DELETE SET NULL,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE projects ADD COLUMN IF NOT EXISTS owner_id BIGINT REFERENCES users(id);
ALTER TABLE projects ADD COLUMN IF NOT EXISTS installation_id BIGINT;
UPDATE projects SET owner_id = (SELECT id FROM users WHERE login = 'admin') WHERE owner_id IS NULL;
CREATE INDEX IF NOT EXISTS projects_owner ON projects (owner_id);
CREATE INDEX IF NOT EXISTS projects_repo ON projects (repo_full_name);

ALTER TABLE diagnoses ADD COLUMN IF NOT EXISTS tool_calls INT;

-- Set when the cleanup job deleted the image from the registry: such a deploy can't be rolled back to.
ALTER TABLE deployments ADD COLUMN IF NOT EXISTS image_pruned_at TIMESTAMPTZ;
