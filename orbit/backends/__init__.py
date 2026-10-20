"""Runtime backends. The worker's pipeline (claim, clone, detect, build, roll out, go live) is the same for
both; only how images are built and where containers run differs.

  docker: one Docker host, Traefik file-provider routes, a network per project (laptop / compose mode)
  k8s:    Kubernetes, rootless BuildKit + in-cluster registry, a namespace per project (the real thing)
"""
from dataclasses import dataclass, field


@dataclass
class Rollout:
    ok: bool
    handle: str | None = None          # container name (docker) or Deployment name (k8s)
    phase: str | None = None           # rollout | healthcheck
    detail: str | None = None
    runtime_log: str = ""
    evidence: dict = field(default_factory=dict)   # pod/container state and events, for the doctor


class Backend:
    name = "base"

    def build(self, src, project, dep_id, log, should_cancel):  # -> (image_ref | None, error | None)
        raise NotImplementedError

    def rollout(self, project, dep, image_ref, env: dict, host: str, previous: dict | None, log) -> Rollout:
        """Start the new version and switch traffic only once it is healthy. On failure, leave the
        previous version serving and clean up the new one."""
        raise NotImplementedError

    def after_live(self, project, dep, replaced: list[dict]) -> None:
        raise NotImplementedError

    def teardown(self, project_name: str, environment: str | None) -> None:
        raise NotImplementedError

    def live_evidence(self, project, dep) -> dict:
        """Fresh state for the doctor's tools (events, logs) if the deployment is still around."""
        return {}


_backend: Backend | None = None


def get() -> Backend:
    global _backend
    if _backend is None:
        from .. import config
        if config.RUNTIME == "k8s":
            from .k8s import K8sBackend
            _backend = K8sBackend()
        else:
            from .docker import DockerBackend
            _backend = DockerBackend()
    return _backend
