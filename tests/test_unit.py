import hashlib
import hmac
import pathlib

import pytest

from orbit import detect, doctor, states, util


def test_slugify_basic():
    assert util.slugify("Feature/Login_Page") == "feature-login-page"
    assert util.slugify("--weird!!name--") == "weird-name"


def test_slugify_truncates_with_hash():
    long = "feature/" + "x" * 100
    s = util.slugify(long)
    assert len(s) <= 63
    assert s != util.slugify("feature/" + "x" * 99)  # different inputs stay distinct


def test_hostnames_one_label_deep():
    assert util.hostname_for("myapp", "production", "orbit.dev") == "myapp.orbit.dev"
    h = util.hostname_for("myapp", "preview:feature/login", "orbit.dev")
    assert h == "feature-login--myapp.orbit.dev"
    long = util.hostname_for("myapp", "preview:" + "b" * 200, "orbit.dev")
    assert len(long.split(".")[0]) <= 63


def test_environment_mapping():
    assert util.environment_for("main", "main") == "production"
    assert util.environment_for("feat", "main") == "preview:feat"


def test_github_signature():
    body = b'{"x":1}'
    sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert util.verify_github_signature("s3cret", body, sig)
    assert not util.verify_github_signature("s3cret", body + b" ", sig)
    assert not util.verify_github_signature("s3cret", body, None)
    assert not util.verify_github_signature("", body, sig)


def test_redaction():
    text = ("DATABASE_URL=postgres://admin:hunter22@db:5432/x token=abc123 "
            "key sk-ant-api03-abcdefghijklmnop and value my-secret-value")
    out = util.redact(text, ["my-secret-value"])
    for leaked in ("hunter22", "abc123", "sk-ant-api03", "my-secret-value"):
        assert leaked not in out
    assert "[REDACTED]" in out


def test_encrypt_roundtrip(monkeypatch):
    from orbit import config
    monkeypatch.setattr(config, "SECRET_KEY", "Zm9yLXRlc3RzLW9ubHktMzItYnl0ZXMtbG9uZy0xMjM=")
    tok = util.encrypt("p@ss")
    assert b"p@ss" not in tok and util.decrypt(tok) == "p@ss"


@pytest.mark.parametrize("src,dst,ok", [
    ("queued", "building", True), ("building", "deploying", True), ("deploying", "live", True),
    ("live", "replaced", True), ("queued", "superseded", True), ("building", "cancelled", True),
    ("failed", "building", False), ("live", "building", False), ("deploying", "queued", False),
])
def test_state_machine(src, dst, ok):
    assert states.can_transition(src, dst) is ok


def _write(tmp: pathlib.Path, files: dict):
    for name, body in files.items():
        (tmp / name).write_text(body)


def test_detect_stacks(tmp_path):
    a = tmp_path / "a"; a.mkdir(); _write(a, {"Dockerfile": "FROM scratch"})
    assert detect.detect(a) == ("dockerfile", None)
    b = tmp_path / "b"; b.mkdir(); _write(b, {"package.json": '{"scripts":{"build":"x","start":"y"}}'})
    stack, df = detect.detect(b)
    assert stack == "node" and "npm run build" in df and "npm install" in df
    _write(b, {"package-lock.json": "{}"})
    assert "npm ci" in detect.detect(b)[1]
    c = tmp_path / "c"; c.mkdir(); _write(c, {"requirements.txt": "flask", "main.py": ""})
    stack, df = detect.detect(c)
    assert stack == "python" and '"main.py"' in df
    d = tmp_path / "d"; d.mkdir(); _write(d, {"index.html": "<h1>hi</h1>"})
    assert detect.detect(d)[0] == "static"
    e = tmp_path / "e"; e.mkdir()
    assert detect.detect(e) == ("unknown", None)


def test_detect_build_only_package_is_static(tmp_path):
    _write(tmp_path, {"package.json": '{"scripts":{"dev":"vite","build":"vite build"}}', "package-lock.json": "{}"})
    stack, df = detect.detect(tmp_path)
    assert stack == "node-static"
    assert "RUN npm ci" in df and "npm start" not in df          # devDependencies (vite) are installed
    assert "COPY --from=build /site /www" in df and df.rstrip().endswith('-c /etc/httpd.conf"]')
    assert ".js:text/javascript" in df and "${PORT:-8080}" in df  # module scripts need a JS MIME type
    _write(tmp_path, {"package.json": '{"scripts":{"build":"vite build","start":"node server.js"}}'})
    assert detect.detect(tmp_path)[0] == "node"                   # a start script still means a server


def _ev(phase, detail, build="", rt=""):
    return {"failure_phase": phase, "failure_detail": detail, "build_log_tail": build, "runtime_log_tail": rt,
            "project_config": {"mem_limit_mb": 128}}


@pytest.mark.parametrize("ev,cat", [
    (_ev("rollout", "container OOMKilled"), "oom_killed"),
    (_ev("healthcheck", "not healthy; last error: GET /health returned HTTP 404"), "healthcheck_path_wrong"),
    (_ev("healthcheck", "GET / on port 8080 failed: ConnectError: refused"), "wrong_port"),
    (_ev("build", "docker build exited with code 1", build="dockerfile parse error on line 3"), "dockerfile_syntax"),
    (_ev("rollout", "container exited with code 1", rt="Error: Cannot find module 'express'"), "missing_dependency"),
    (_ev("rollout", "container exited with code 1", rt="boom"), "crash_on_start"),
])
def test_rule_baseline(ev, cat):
    assert doctor.rules(ev).category == cat


def test_missing_start_script_rule():
    rt = 'npm error Missing script: "start"\nnpm error Did you mean one of these?'
    dg = doctor.rules(_ev("rollout", "container exited with code 1 (2 restarts, CrashLoopBackOff)", rt=rt))
    assert dg.category == "crash_on_start" and dg.confidence == 0.9 and "start script" in dg.summary


def test_traefik_service_selector_matches_only_its_own_app():
    import re
    from orbit.appmetrics import service_selector

    def matches(project, env, service):
        pattern = re.search(r'=~"(.+)"', service_selector(project, env)).group(1)
        return re.fullmatch(pattern, service) is not None   # PromQL regexes are anchored too

    svc = "app-foo-web-3001966fc9b7f90c5d68@kubernetescrd"
    assert matches("foo", "production", svc) and not matches("foo", "preview:x", svc)
    assert matches("foo", "production", "app-foo-web-80@kubernetescrd")   # older Traefik: port, not hash
    other = "app-foo-web-web-a9b7beef4fde39913b28@kubernetescrd"         # project "foo-web"
    assert matches("foo-web", "production", other) and not matches("foo", "production", other)
    branch = "app-foo-pv-a-bead-a9b7beef4fde39913b28@kubernetescrd"      # branch "a-bead"
    assert matches("foo", "preview:a-bead", branch) and not matches("foo", "preview:a", branch)
