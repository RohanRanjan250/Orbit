"""Single Docker host backend (compose mode)."""
import json
import threading
import time

from .. import builders, runtime
from . import Backend, Rollout


class DockerBackend(Backend):
    name = "docker"

    def build(self, src, project, dep_id, log, should_cancel):
        return builders.docker_build(src, f"orbit/{project['name']}:{dep_id}", log, should_cancel)

    def rollout(self, project, dep, image_ref, env, host, previous, log) -> Rollout:
        name, environment, dep_id = project["name"], dep["environment"], dep["id"]
        runtime.ensure_network(name)
        cname = f"orbit-{runtime.env_key(name, environment).replace('__', '-')}-d{dep_id}"
        log(f"[orbit] starting container {cname} (cpu {project['cpu_limit_milli']}m, mem {project['mem_limit_mb']}MB)")
        try:
            container = runtime.run(cname, image_ref, name, environment, dep_id, env,
                                    project["cpu_limit_milli"], project["mem_limit_mb"])
        except Exception as e:
            return Rollout(ok=False, phase="rollout", detail=f"container failed to start: {e}")
        log(f"[orbit] waiting for GET {project['health_path']} on port {project['port']} "
            f"(timeout {project['rollout_timeout_s']}s); traffic stays on the old version until then")
        ok, phase, detail = runtime.wait_healthy(container, name, project["port"], project["health_path"],
                                                 project["rollout_timeout_s"], log)
        if not ok:
            rt = runtime.runtime_logs(container)
            state = runtime.container_state(cname)
            runtime.remove_container(cname)
            ev = {"container_state": {k: state.get(k) for k in ("Status", "ExitCode", "OOMKilled", "Error")}}
            return Rollout(ok=False, handle=cname, phase=phase, detail=detail,
                           runtime_log=rt + f"\n[container state] {json.dumps(ev['container_state'])}", evidence=ev)
        key = runtime.env_key(name, environment)
        upstream = f"http://{runtime.container_ip(container, name)}:{project['port']}"
        runtime.write_route(key, host, upstream)
        if not runtime.wait_route(key, upstream):
            log("[orbit] warning: router did not confirm the new upstream within 15s")
        runtime.keep_running(container)
        return Rollout(ok=True, handle=cname)

    def after_live(self, project, dep, replaced):
        for r in replaced:
            if r.get("container_name") and r["container_name"] != dep.get("container_name"):
                _retire_later(r["container_name"])

    def teardown(self, project_name, environment):
        import pathlib
        from .. import config
        for c in runtime.containers_for(project_name, environment):
            runtime.remove_container(c.name)
        if environment:
            runtime.remove_route(runtime.env_key(project_name, environment))
        else:
            for f in pathlib.Path(config.ROUTES_DIR).glob(f"{project_name}__*.yml"):
                f.unlink(missing_ok=True)
            runtime.remove_network(project_name)


def _retire_later(container_name: str, drain_s: float = 2.0) -> None:
    """Retire a replaced container off the hot path: let in-flight requests drain, then SIGTERM + 10s grace."""
    def _go():
        time.sleep(drain_s)
        runtime.remove_container(container_name, grace_s=10)
    threading.Thread(target=_go, daemon=True).start()
