"""Kubernetes backend.

Per project:     namespace app-<project> with ResourceQuota, LimitRange, default-deny NetworkPolicy
                 (ingress only from Traefik; egress only to DNS and the internet, never to other pods
                 or cluster services) and the "restricted" Pod Security Standard.
Per environment: Deployment + Service + IngressRoute named `web` (production) or `pv-<branch>` (preview).
Per deployment:  an immutable Secret with the env vars, and an image pinned by digest.

Rollouts are RollingUpdate with maxUnavailable 0 behind a readiness probe, so the old pod serves until
the new one is ready. Failures are detected early from pod state (CrashLoopBackOff, OOMKilled, config
errors) instead of waiting out the deadline, and the Deployment is put back to the previous version.
"""
import time

from kubernetes import client as k8s
from kubernetes import config as kcfg
from kubernetes.client.rest import ApiException
from kubernetes.dynamic import DynamicClient

from .. import builders, config
from ..util import slugify
from . import Backend, Rollout

FIELD_MANAGER = "orbit"
FATAL_WAITING = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName", "CreateContainerConfigError",
                 "CreateContainerError", "RunContainerError"}


def ns_name(project: str) -> str:
    return f"app-{project}"


def env_name(environment: str) -> str:
    if environment == "production":
        return "web"
    return "pv-" + slugify(environment.split(":", 1)[1], max_len=40)


class K8sBackend(Backend):
    name = "k8s"

    def __init__(self):
        try:
            kcfg.load_incluster_config()
        except kcfg.ConfigException:
            kcfg.load_kube_config()
        self.api = k8s.ApiClient()
        self.core = k8s.CoreV1Api(self.api)
        self.apps = k8s.AppsV1Api(self.api)
        self.dyn = DynamicClient(self.api)

    # --- helpers -------------------------------------------------------------------------

    def apply(self, obj: dict) -> None:
        res = self.dyn.resources.get(api_version=obj["apiVersion"], kind=obj["kind"])
        md = obj["metadata"]
        self.dyn.server_side_apply(res, body=obj, name=md["name"], namespace=md.get("namespace"),
                                   field_manager=FIELD_MANAGER, force_conflicts=True)

    def delete(self, api_version: str, kind: str, name: str, namespace: str) -> None:
        res = self.dyn.resources.get(api_version=api_version, kind=kind)
        try:
            res.delete(name=name, namespace=namespace)
        except ApiException as e:
            if e.status != 404:
                raise

    # --- build ---------------------------------------------------------------------------

    def build(self, src, project, dep_id, log, should_cancel):
        return builders.buildkit_build(src, f"orbit/{project['name']}", f"d{dep_id}", log, should_cancel)

    # --- namespace guard rails -----------------------------------------------------------

    def ensure_namespace(self, project) -> str:
        name, ns = project["name"], ns_name(project["name"])
        cpu, mem = project["cpu_limit_milli"], project["mem_limit_mb"]
        labels = {"orbit.dev/project": name}
        self.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns, "labels": {
            **labels,
            "pod-security.kubernetes.io/enforce": "restricted",
            "pod-security.kubernetes.io/warn": "restricted"}}})
        # Room for production + 2 previews + 1 surge pod during a rollout.
        self.apply({"apiVersion": "v1", "kind": "ResourceQuota", "metadata": {"name": "orbit-quota", "namespace": ns},
                    "spec": {"hard": {"pods": "8", "limits.cpu": f"{cpu * 4}m", "limits.memory": f"{mem * 4}Mi",
                                      "requests.cpu": f"{cpu * 4}m", "requests.memory": f"{mem * 4}Mi"}}})
        self.apply({"apiVersion": "v1", "kind": "LimitRange", "metadata": {"name": "orbit-limits", "namespace": ns},
                    "spec": {"limits": [{"type": "Container",
                                         "default": {"cpu": f"{cpu}m", "memory": f"{mem}Mi"},
                                         "defaultRequest": {"cpu": f"{max(cpu // 4, 10)}m", "memory": f"{mem // 2}Mi"}}]}})
        self.apply({"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                    "metadata": {"name": "orbit-isolation", "namespace": ns},
                    "spec": {
                        "podSelector": {},
                        "policyTypes": ["Ingress", "Egress"],
                        "ingress": [{"from": [{
                            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": config.TRAEFIK_NAMESPACE}},
                            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "traefik"}}}]}],
                        "egress": [
                            {"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                                     "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
                             "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]},
                            {"to": [{"ipBlock": {"cidr": "0.0.0.0/0",
                                                 "except": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                                            "169.254.0.0/16", "100.64.0.0/10"]}}]},
                        ]}})
        return ns

    # --- rollout -------------------------------------------------------------------------

    def _objects(self, project, dep, image_ref, env: dict, host: str, secret: str):
        ns, en, port = ns_name(project["name"]), env_name(dep["environment"]), project["port"]
        labels = {"orbit.dev/project": project["name"], "orbit.dev/env": en}
        cpu, mem = project["cpu_limit_milli"], project["mem_limit_mb"]
        deployment = {
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": en, "namespace": ns, "labels": labels},
            "spec": {
                "replicas": 1,
                "revisionHistoryLimit": 3,
                "progressDeadlineSeconds": max(project["rollout_timeout_s"], 15),
                "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1}},
                "selector": {"matchLabels": labels},
                "template": {
                    "metadata": {"labels": {**labels, "orbit.dev/deployment": str(dep["id"])}},
                    "spec": {
                        "automountServiceAccountToken": False,
                        "enableServiceLinks": False,
                        "terminationGracePeriodSeconds": 15,
                        "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
                        "containers": [{
                            "name": "app",
                            "image": image_ref,
                            "envFrom": [{"secretRef": {"name": secret}}],
                            "ports": [{"name": "http", "containerPort": port}],
                            "readinessProbe": {"httpGet": {"path": project["health_path"], "port": port},
                                               "periodSeconds": 2, "timeoutSeconds": 2, "failureThreshold": 2},
                            # Let Traefik stop sending traffic before the process gets SIGTERM.
                            "lifecycle": {"preStop": {"sleep": {"seconds": 3}}},
                            "resources": {"limits": {"cpu": f"{cpu}m", "memory": f"{mem}Mi"},
                                          "requests": {"cpu": f"{max(cpu // 4, 10)}m", "memory": f"{mem // 2}Mi"}},
                            "securityContext": {"allowPrivilegeEscalation": False,
                                                "capabilities": {"drop": ["ALL"]}},
                        }],
                    },
                },
            },
        }
        service = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": en, "namespace": ns, "labels": labels},
                   "spec": {"selector": labels, "ports": [{"name": "http", "port": 80, "targetPort": port}]}}
        routes = [{"apiVersion": "traefik.io/v1alpha1", "kind": "IngressRoute",
                   "metadata": {"name": en, "namespace": ns, "labels": labels},
                   "spec": {"entryPoints": ["web"],
                            "routes": [{"kind": "Rule", "match": f"Host(`{host}`)",
                                        "services": [{"name": en, "port": 80}]}]}}]
        if config.ROUTE_TLS:
            routes.append({"apiVersion": "traefik.io/v1alpha1", "kind": "IngressRoute",
                           "metadata": {"name": f"{en}-tls", "namespace": ns, "labels": labels},
                           "spec": {"entryPoints": ["websecure"], "tls": {},
                                    "routes": [{"kind": "Rule", "match": f"Host(`{host}`)",
                                                "services": [{"name": en, "port": 80}]}]}})
        return deployment, service, routes

    def rollout(self, project, dep, image_ref, env, host, previous, log) -> Rollout:
        ns = self.ensure_namespace(project)
        en = env_name(dep["environment"])
        secret = f"{en}-env-d{dep['id']}"
        self.apply({"apiVersion": "v1", "kind": "Secret", "type": "Opaque", "immutable": True,
                    "metadata": {"name": secret, "namespace": ns,
                                 "labels": {"orbit.dev/env": en, "orbit.dev/deployment": str(dep["id"])}},
                    "stringData": {k: str(v) for k, v in env.items()}})
        deployment, service, routes = self._objects(project, dep, image_ref, env, host, secret)
        log(f"[orbit] applying {ns}/{en}: image {image_ref.split('@')[-1][:19]}, "
            f"cpu {project['cpu_limit_milli']}m, mem {project['mem_limit_mb']}Mi, maxUnavailable 0")
        try:
            self.apply(deployment)
            self.apply(service)
            for r in routes:
                self.apply(r)
        except ApiException as e:
            self._undo(project, dep, previous, secret, log)
            return Rollout(ok=False, handle=en, phase="rollout", detail=f"Kubernetes rejected the manifest: {e.reason}: {e.body[:500]}")

        log(f"[orbit] waiting for the readiness probe GET {project['health_path']} on port {project['port']} "
            f"(timeout {project['rollout_timeout_s']}s); the old version keeps serving until then")
        result = self._wait(project, dep, ns, en, log)
        if not result.ok:
            self._undo(project, dep, previous, secret, log)
        return result

    def _pods(self, ns: str, dep_id: int):
        return self.core.list_namespaced_pod(ns, label_selector=f"orbit.dev/deployment={dep_id}").items

    def _events(self, ns: str, pod_names: list[str], limit: int = 25) -> list[str]:
        evs = self.core.list_namespaced_event(ns).items
        evs = [e for e in evs if e.involved_object.name in pod_names or e.involved_object.kind in ("Deployment", "ReplicaSet")]
        evs.sort(key=lambda e: (e.last_timestamp or e.event_time or e.metadata.creation_timestamp))
        return [f"{e.type} {e.reason} {e.involved_object.kind}/{e.involved_object.name}: {e.message}" for e in evs[-limit:]]

    def _pod_logs(self, ns: str, pod: str) -> str:
        out = []
        for previous in (True, False):
            try:
                txt = self.core.read_namespaced_pod_log(pod, ns, container="app", previous=previous, tail_lines=100)
                if txt:
                    out.append(("[previous container]\n" if previous else "") + txt)
            except ApiException:
                pass
        return "\n".join(out)

    def _snapshot(self, ns: str, dep_id: int) -> tuple[dict, str]:
        pods = self._pods(ns, dep_id)
        states, logs = [], []
        for p in pods:
            cs = (p.status.container_statuses or [None])[0]
            st = {"pod": p.metadata.name, "phase": p.status.phase}
            if cs:
                st["ready"], st["restart_count"] = cs.ready, cs.restart_count
                if cs.state.waiting:
                    st["waiting"] = {"reason": cs.state.waiting.reason, "message": cs.state.waiting.message}
                if cs.state.terminated:
                    st["terminated"] = {"reason": cs.state.terminated.reason, "exit_code": cs.state.terminated.exit_code}
                if cs.last_state and cs.last_state.terminated:
                    t = cs.last_state.terminated
                    st["last_terminated"] = {"reason": t.reason, "exit_code": t.exit_code}
            states.append(st)
            logs.append(self._pod_logs(ns, p.metadata.name))
        ev = {"pods": states, "events": self._events(ns, [p.metadata.name for p in pods])}
        return ev, "\n".join(logs)

    def _wait(self, project, dep, ns, en, log) -> Rollout:
        deadline = time.monotonic() + project["rollout_timeout_s"]
        seen_events: set[str] = set()
        while time.monotonic() < deadline:
            d = self.apps.read_namespaced_deployment(en, ns)
            st, gen = d.status, d.metadata.generation
            done = (st.observed_generation or 0) >= gen and st.updated_replicas == 1 and \
                (st.replicas or 0) == 1 and (st.available_replicas or 0) >= 1
            pods = self._pods(ns, dep["id"])
            ready = any((p.status.container_statuses or [None])[0] and p.status.container_statuses[0].ready for p in pods)
            if done and ready:
                log("[orbit] new pod is ready and the rollout is complete")
                return Rollout(ok=True, handle=en)
            for e in self._events(ns, [p.metadata.name for p in pods], limit=10):
                if e not in seen_events and ("Warning" in e or "Pulled" in e or "Started" in e):
                    seen_events.add(e)
                    log(f"[k8s] {e}")
            fail = self._fatal(pods)
            if fail:
                phase, detail = fail
                ev, rt = self._snapshot(ns, dep["id"])
                return Rollout(ok=False, handle=en, phase=phase, detail=detail, runtime_log=rt, evidence=ev)
            time.sleep(1)
        ev, rt = self._snapshot(ns, dep["id"])
        probe = [e for e in ev["events"] if "Readiness probe failed" in e or "Unhealthy" in e]
        detail = f"not ready after {project['rollout_timeout_s']}s"
        if probe:
            detail += f"; last probe error: {probe[-1].split(': ', 1)[-1]}"
            if "statuscode: 404" in probe[-1]:
                detail += f" (GET {project['health_path']} returned HTTP 404)"
        return Rollout(ok=False, handle=en, phase="healthcheck", detail=detail, runtime_log=rt, evidence=ev)

    @staticmethod
    def _fatal(pods) -> tuple[str, str] | None:
        for p in pods:
            for cs in p.status.container_statuses or []:
                last = cs.last_state.terminated if cs.last_state else None
                if last and last.reason == "OOMKilled":
                    return "rollout", "container OOMKilled (exceeded its memory limit)"
                if cs.state.waiting and cs.state.waiting.reason in FATAL_WAITING:
                    return "rollout", f"{cs.state.waiting.reason}: {cs.state.waiting.message or ''}".strip()
                if cs.state.terminated and cs.state.terminated.reason == "OOMKilled":
                    return "rollout", "container OOMKilled (exceeded its memory limit)"
                if cs.restart_count >= 2 and last:
                    return "rollout", f"container exited with code {last.exit_code} ({cs.restart_count} restarts, CrashLoopBackOff)"
        return None

    def _undo(self, project, dep, previous, new_secret, log) -> None:
        """Like `kubectl rollout undo`: put back the exact pod template of the previous live ReplicaSet,
        so a settings change (port, probe path, limits) that broke the deploy is undone too."""
        ns, en = ns_name(project["name"]), env_name(dep["environment"])
        template = None
        if previous:
            rs = self.apps.list_namespaced_replica_set(ns, label_selector=f"orbit.dev/deployment={previous['id']}").items
            if rs:
                template = self.api.sanitize_for_serialization(rs[0].spec.template)
                template["metadata"]["labels"].pop("pod-template-hash", None)
        if template:
            log(f"[orbit] restoring {en} to deployment #{previous['id']}'s pod template (it never stopped serving)")
            try:
                self.apps.patch_namespaced_deployment(en, ns, {"spec": {"template": template}})
            except ApiException as e:
                log(f"[orbit] warning: could not restore the previous template: {e.reason}")
        else:
            log(f"[orbit] no earlier live version of {en}; removing it")
            self.delete("apps/v1", "Deployment", en, ns)
            self.delete("v1", "Service", en, ns)
            self.delete("traefik.io/v1alpha1", "IngressRoute", en, ns)
            self.delete("traefik.io/v1alpha1", "IngressRoute", f"{en}-tls", ns)
        self.delete("v1", "Secret", new_secret, ns)

    def after_live(self, project, dep, replaced):
        """Garbage-collect env Secrets of this environment that no live pod uses any more."""
        ns, en = ns_name(project["name"]), env_name(dep["environment"])
        keep = f"{en}-env-d{dep['id']}"
        for s in self.core.list_namespaced_secret(ns, label_selector=f"orbit.dev/env={en}").items:
            if s.metadata.name != keep:
                self.delete("v1", "Secret", s.metadata.name, ns)

    def teardown(self, project_name, environment):
        ns = ns_name(project_name)
        if environment is None:
            try:
                self.core.delete_namespace(ns)
            except ApiException as e:
                if e.status != 404:
                    raise
            return
        en = env_name(environment)
        for api_version, kind, name in [("apps/v1", "Deployment", en), ("v1", "Service", en),
                                        ("traefik.io/v1alpha1", "IngressRoute", en),
                                        ("traefik.io/v1alpha1", "IngressRoute", f"{en}-tls")]:
            self.delete(api_version, kind, name, ns)
        for s in self.core.list_namespaced_secret(ns, label_selector=f"orbit.dev/env={en}").items:
            self.delete("v1", "Secret", s.metadata.name, ns)

    def live_evidence(self, project, dep) -> dict:
        ns, en = ns_name(project["name"]), env_name(dep["environment"])
        try:
            ev, rt = self._snapshot(ns, dep["id"])
            ev["events"] = self._events(ns, [p["pod"] for p in ev["pods"]], limit=40)
            ev["runtime_logs"] = rt
            return ev
        except ApiException:
            return {}
