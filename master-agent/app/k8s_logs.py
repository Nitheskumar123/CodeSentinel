import logging
from abc import ABC, abstractmethod

from app.models import PodLogs

log = logging.getLogger(__name__)
REPO_LABEL = "repo"


class LogSource(ABC):
    """Where logs come from. Kubernetes today; files, Loki or CloudWatch could implement this later."""

    @abstractmethod
    def read_logs(self, since_seconds: int) -> list[PodLogs]: ...


class KubernetesLogSource(LogSource):
    def __init__(self, namespace: str, context: str | None = None, tail_lines: int = 5000):
        self._ns = namespace
        self._context = context
        self._tail = tail_lines
        self._v1 = None                       # connected lazily, so `chat` works with the cluster down

    def _api(self):
        if self._v1 is None:
            from kubernetes import client, config
            try:
                config.load_kube_config(context=self._context)      # laptop: ~/.kube/config
            except config.ConfigException:
                config.load_incluster_config()                      # when running inside the cluster
            self._v1 = client.CoreV1Api()
        return self._v1

    def read_logs(self, since_seconds: int) -> list[PodLogs]:
        from kubernetes.client.rest import ApiException
        v1 = self._api()
        try:
            pods = v1.list_namespaced_pod(self._ns, _request_timeout=30).items
        except ApiException as exc:
            raise RuntimeError(f"Cannot list pods in '{self._ns}': {exc.reason}") from exc

        out: list[PodLogs] = []
        for pod in pods:
            if pod.status.phase == "Pending":
                continue                                            # no logs yet
            labels = pod.metadata.labels or {}
            restarts = {s.name: s.restart_count for s in (pod.status.container_statuses or [])}
            for container in pod.spec.containers:
                parts = []
                if restarts.get(container.name, 0) > 0:             # crashed before: its last words matter
                    parts.append(self._read(v1, pod.metadata.name, container.name,
                                            since_seconds, previous=True))
                parts.append(self._read(v1, pod.metadata.name, container.name, since_seconds))
                text = "\n".join(p for p in parts if p)
                if text.strip():
                    out.append(PodLogs(pod=pod.metadata.name, container=container.name,
                                       repo_label=labels.get(REPO_LABEL, ""),
                                       image=container.image, text=text))
        return out

    def _read(self, v1, pod: str, container: str, since_seconds: int, previous: bool = False) -> str:
        from kubernetes.client.rest import ApiException
        try:
            return v1.read_namespaced_pod_log(
                pod, self._ns, container=container, since_seconds=since_seconds,
                tail_lines=self._tail, previous=previous, _request_timeout=30) or ""
        except ApiException as exc:
            if not previous:                                        # "no previous container" is normal
                log.warning("Cannot read logs of %s/%s: %s", pod, container, exc.reason)
            return ""
