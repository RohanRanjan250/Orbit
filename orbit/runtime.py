"""App runtime on a single Docker host.

The Kubernetes ideas map directly:
  namespace per project      -> a Docker network per project (apps in different projects can't talk)
  Deployment + readiness     -> start new container, gate on health checks, only then switch traffic
  IngressRoute               -> a Traefik dynamic-config file the control plane writes atomically
  resource limits / PSP      -> mem/cpu/pids limits, cap_drop ALL, no-new-privileges
"""
import os
import pathlib
import socket
import subprocess
import tempfile
import time

import docker
import httpx
from docker.errors import NotFound

from . import config

_client = None


def client() -> docker.DockerClient:
    global _client
    if _client is None:
        _client = docker.from_env()
    return _client


def network_name(project: str) -> str:
    return f"orbit-app-{project}"


def env_key(project: str, environment: str) -> str:
    from .util import slugify
    env = "prod" if environment == "production" else "pv-" + slugify(environment.split(":", 1)[1], 40)
    return f"{project}__{env}"


def _connect(net, container_name: str) -> None:
    try:
        net.connect(container_name)
    except docker.errors.APIError as e:
        if "already exists" not in str(e) and "already attached" not in str(e):
            raise


def ensure_network(project: str):
    name = network_name(project)
    try:
        net = client().networks.get(name)
    except NotFound:
        net = client().networks.create(name, driver="bridge", labels={"orbit.project": project})
    # The edge router and the worker (for health checks) join every project network;
    # app containers only ever join their own.
    _connect(net, config.TRAEFIK_CONTAINER)
    _connect(net, socket.gethostname())
    return net


def remove_network(project: str) -> None:
    try:
        net = client().networks.get(network_name(project))
    except NotFound:
        return
    net.reload()
    for c in net.containers:
        try:
            net.disconnect(c, force=True)
        except docker.errors.APIError:
            pass
    net.remove()


# --- build ---------------------------------------------------------------------------------

def build(src: pathlib.Path, tag: str, log, should_cancel, timeout_s: int = config.BUILD_TIMEOUT_S):
    """docker build via BuildKit, streaming every line to `log`. Returns (image_id | None, error)."""
    iid = pathlib.Path(tempfile.mkdtemp()) / "iid"
    cmd = ["docker", "build", "--progress=plain", "--iidfile", str(iid), "-t", tag, str(src)]
    env = {**os.environ, "DOCKER_BUILDKIT": "1"}
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, bufsize=1)
    start = time.monotonic()
    last_check = start
    assert proc.stdout
    for line in proc.stdout:
        log(line)
        now = time.monotonic()
        if now - start > timeout_s:
            proc.kill()
            return None, f"build exceeded {timeout_s}s timeout"
        if now - last_check > 2:
            last_check = now
            if should_cancel():
                proc.kill()
                return None, "cancelled"
    code = proc.wait()
    if code != 0:
        return None, f"docker build exited with code {code}"
    return iid.read_text().strip(), None


# --- run & health-gate ---------------------------------------------------------------------

def run(name: str, image: str, project: str, environment: str, deployment_id: int,
        env: dict, cpu_milli: int, mem_mb: int):
    remove_container(name)
    return client().containers.run(
        image, name=name, detach=True, environment=env, network=network_name(project),
        labels={"orbit.project": project, "orbit.environment": environment,
                "orbit.deployment": str(deployment_id)},
        mem_limit=f"{mem_mb}m", memswap_limit=f"{mem_mb}m",
        nano_cpus=int(cpu_milli * 1_000_000), pids_limit=256,
        cap_drop=["ALL"], security_opt=["no-new-privileges:true"],
        log_config={"type": "json-file", "config": {"max-size": "10m"}},
    )


def container_ip(container, project: str) -> str | None:
    container.reload()
    nets = container.attrs["NetworkSettings"]["Networks"]
    return (nets.get(network_name(project)) or {}).get("IPAddress") or None


def wait_healthy(container, project: str, port: int, path: str, timeout_s: int, log):
    """Return (ok, failure_phase, detail). Needs 2 consecutive good responses (< 500)."""
    deadline = time.monotonic() + timeout_s
    good, last_err = 0, "no response yet"
    while time.monotonic() < deadline:
        container.reload()
        st = container.attrs["State"]
        if st["Status"] in ("exited", "dead"):
            reason = "OOMKilled" if st.get("OOMKilled") else f"exited with code {st.get('ExitCode')}"
            return False, "rollout", f"container {reason}"
        ip = container_ip(container, project)
        if ip:
            url = f"http://{ip}:{port}{path}"
            try:
                resp = httpx.get(url, timeout=2.0)
                if resp.status_code < 500 and resp.status_code != 404:
                    good += 1
                    if good >= 2:
                        log(f"[orbit] health check passed: GET {path} -> {resp.status_code}")
                        return True, None, None
                else:
                    good, last_err = 0, f"GET {path} returned HTTP {resp.status_code}"
            except httpx.HTTPError as e:
                good, last_err = 0, f"GET {path} on port {port} failed: {type(e).__name__}: {e}"
        time.sleep(0.5)
    return False, "healthcheck", f"not healthy after {timeout_s}s; last error: {last_err}"


def runtime_logs(container_or_name, tail: int = 100) -> str:
    try:
        c = container_or_name if not isinstance(container_or_name, str) else client().containers.get(container_or_name)
        return c.logs(tail=tail).decode(errors="replace")
    except NotFound:
        return ""


def container_state(name: str) -> dict:
    try:
        c = client().containers.get(name)
        return dict(c.attrs["State"])
    except NotFound:
        return {}


def remove_container(name: str, grace_s: int = 0) -> None:
    try:
        c = client().containers.get(name)
    except NotFound:
        return
    try:
        if grace_s:
            c.stop(timeout=grace_s)
        c.remove(force=True)
    except docker.errors.APIError:
        pass


def keep_running(container) -> None:
    container.update(restart_policy={"Name": "unless-stopped"})


def containers_for(project: str, environment: str | None = None):
    labels = [f"orbit.project={project}"]
    if environment:
        labels.append(f"orbit.environment={environment}")
    return client().containers.list(all=True, filters={"label": labels})


# --- routing (Traefik file provider) -------------------------------------------------------

def route_path(key: str) -> pathlib.Path:
    return pathlib.Path(config.ROUTES_DIR) / f"{key}.yml"


def write_route(key: str, host: str, upstream: str) -> None:
    body = (
        "http:\n"
        "  routers:\n"
        f"    r-{key}:\n"
        f"      rule: \"Host(`{host}`)\"\n"
        f"      service: s-{key}\n"
        "      entryPoints: [web]\n"
        "  services:\n"
        f"    s-{key}:\n"
        "      loadBalancer:\n"
        "        servers:\n"
        f"          - url: \"{upstream}\"\n"
    )
    p = route_path(key)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(body)
    tmp.replace(p)  # atomic rename: Traefik never reads a half-written file


def wait_route(key: str, upstream: str, timeout_s: float = 15) -> bool:
    """Block until Traefik has loaded the new upstream, so the old container can be retired safely."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{config.TRAEFIK_API}/api/http/services/s-{key}@file", timeout=2)
            if resp.status_code == 200:
                servers = resp.json().get("loadBalancer", {}).get("servers", [])
                if any(s.get("url") == upstream for s in servers):
                    return True
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    return False


def remove_route(key: str) -> None:
    route_path(key).unlink(missing_ok=True)
