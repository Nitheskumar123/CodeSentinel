import logging

from app.agents.registry import AgentRegistry
from app.error_detector import ErrorDetector, merge_errors
from app.error_router import ErrorRouter
from app.k8s_logs import LogSource
from app.models import DetectedError, ErrorReport

log = logging.getLogger(__name__)


class LogMonitor:
    def __init__(self, source: LogSource, detector: ErrorDetector, router: ErrorRouter,
                 registry: AgentRegistry, window_minutes: int = 10, max_analyses: int = 5):
        self._source = source
        self._detector = detector
        self._router = router
        self._registry = registry
        self._window = window_minutes
        self._max = max_analyses

    def scan(self, minutes: int | None = None) -> list[DetectedError]:
        """Read logs and detect errors. No LLM, no tokens."""
        seconds = (minutes or self._window) * 60
        found: list[DetectedError] = []
        for pod_logs in self._source.read_logs(seconds):
            found.extend(self._detector.detect(pod_logs))
        return merge_errors(found)                                  # same error on 2 replicas -> one entry

    def investigate(self, minutes: int | None = None) -> list[ErrorReport]:
        """scan -> route -> sub agent analysis."""
        reports, analyses = [], 0
        for err in self.scan(minutes):
            repo, method = self._router.resolve(err, self._registry)
            if repo is None:
                reports.append(ErrorReport(err, route_method=method,
                                           failure="could not map this error to any repository"))
                continue
            report = ErrorReport(err, repo=repo, route_method=method)
            if analyses >= self._max:
                report.failure = f"skipped: analysis limit of {self._max} per run reached"
            else:
                try:
                    agent = self._registry.get(repo)
                    report.analysis = agent.analyze_error(err.text)
                    report.memory_commit = agent.status().get("commit") or ""
                    analyses += 1
                except Exception as exc:                            # one failure must not stop the rest
                    log.exception("Analysis failed for %s", err.fingerprint)
                    report.failure = str(exc)
            reports.append(report)
        return reports
