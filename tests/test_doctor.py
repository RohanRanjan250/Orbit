"""The doctor's tools are read-only, path-safe, secret-safe, and the agent loop respects its budget."""
import types

import pytest

from orbit import doctor


def ev(**kw):
    base = {"failure_phase": "rollout", "failure_detail": "container exited with code 1", "trigger": "manual",
            "project_config": {"port_orbit_routes_to": 8080, "health_path": "/", "env_var_names": ["API_KEY"]},
            "runtime_state": {"pods": [{"phase": "Running", "restart_count": 2}]},
            "build_log_tail": "step 1\nstep 2", "runtime_log_tail": "Error: DATABASE_URL is required\nAPI_KEY=hunter2hunter2"}
    base.update(kw)
    return base


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "server.js").write_text("const db = process.env.DATABASE_URL;")
    (tmp_path / ".env").write_text("DATABASE_URL=postgres://u:pw@h/db")
    (tmp_path / "id_rsa").write_text("PRIVATE")
    return tmp_path


def test_tools_refuse_secrets_and_traversal(repo):
    tb = doctor.Toolbox(ev(), ["a", "b", "c"], repo, ["hunter2hunter2"])
    assert "process.env.DATABASE_URL" in tb.run("read_repo_file", {"path": "src/server.js"})
    assert tb.run("read_repo_file", {"path": ".env"}).startswith("error: refused")
    assert tb.run("read_repo_file", {"path": "id_rsa"}).startswith("error: refused")
    assert "outside" in tb.run("read_repo_file", {"path": "../../etc/passwd"})
    assert "outside" in tb.run("list_repo_files", {"dir": "/../.."})
    assert "src/server.js" in tb.run("list_repo_files", {"dir": ""})
    assert "hunter2hunter2" not in tb.run("get_runtime_logs", {})  # project secret values are redacted
    assert tb.run("get_build_log", {"start": -2, "end": 0}) == "b\nc"


def _fake_client(script):
    """A stand-in for anthropic.Anthropic whose responses follow `script` (one list of blocks per turn)."""
    calls = []

    def create(**kw):
        calls.append(kw)
        blocks = script[min(len(calls) - 1, len(script) - 1)]
        content = [types.SimpleNamespace(**b) for b in blocks]
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        usage = types.SimpleNamespace(input_tokens=100, output_tokens=20, cache_read_input_tokens=0,
                                      cache_creation_input_tokens=0)
        return types.SimpleNamespace(content=content, stop_reason=stop, usage=usage, model="claude-opus-5-5")

    client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=types.SimpleNamespace(create=create)))
    return client, calls


def tool(i, name, inp):
    return {"type": "tool_use", "id": f"t{i}", "name": name, "input": inp}


def test_agent_uses_tools_then_submits(monkeypatch, repo):
    final = {"category": "missing_env_var", "summary": "DATABASE_URL is not set", "evidence": ["log line"],
             "suggested_fix": "Set DATABASE_URL", "confidence": 0.9}
    client, calls = _fake_client([[tool(1, "get_runtime_logs", {})],
                                  [tool(2, "read_repo_file", {"path": "src/server.js"})],
                                  [tool(3, "submit_diagnosis", final)]])
    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", lambda: client)
    dg, meta = doctor.llm(ev(), doctor.Toolbox(ev(), [], repo, []))
    assert dg.category == "missing_env_var" and meta["tool_calls"] == 2 and len(calls) == 3
    # every request carries the untrusted-data instruction and the full read-only tool set
    assert "untrusted data" in calls[0]["system"]
    assert {t["name"] for t in calls[0]["tools"]} >= {"read_repo_file", "submit_diagnosis"}


def test_agent_budget_forces_submit(monkeypatch, repo):
    client, calls = _fake_client([[tool(i, "get_k8s_events", {})] for i in range(20)])
    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", lambda: client)
    dg, meta = doctor.llm(ev(), doctor.Toolbox(ev(), [], repo, []))
    assert dg is None  # never submitted: no diagnosis rather than a made-up one
    assert meta["tool_calls"] <= doctor.TOOL_BUDGET + 3
    assert [t["name"] for t in calls[-1]["tools"]] == ["submit_diagnosis"]  # tools taken away after the budget


def test_runs_as_root_rule():
    e = ev(failure_detail="CreateContainerConfigError: container has runAsNonRoot and image will run as root")
    assert doctor.rules(e).category == "runs_as_root"
