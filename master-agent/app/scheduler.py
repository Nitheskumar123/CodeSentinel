import logging
import threading
import time
from typing import Optional

from app.agents.registry import AgentRegistry
from app.error_detector import ErrorDetector, merge_errors
from app.error_router import ErrorRouter
from app.k8s_logs import LogSource
from app.monitor_store import MonitorStore

log = logging.getLogger(__name__)


class MonitorScheduler:
    """Periodic 2-minute cron job that pulls K8s pod logs, parses errors,
    routes them via Master -> Sub-Agent, and persists results for the dashboard."""

    def __init__(
        self,
        source: LogSource,
        detector: ErrorDetector,
        router: ErrorRouter,
        registry: AgentRegistry,
        store: MonitorStore,
        namespace: str = "codesentinel",
        interval_seconds: int = 120,
        window_minutes: int = 10,
        max_analyses: int = 5,
    ):
        self._source = source
        self._detector = detector
        self._router = router
        self._registry = registry
        self._store = store
        self._namespace = namespace
        self._interval = max(15, interval_seconds)
        self._window = window_minutes
        self._max = max_analyses

        self._enabled = True
        self._stop_event = threading.Event()
        self._scan_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._next_run_ts: float = 0.0
        self._last_run_ts: float = 0.0
        self._is_scanning: bool = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._next_run_ts = time.time() + 3.0  # run first scan shortly after startup
        self._thread = threading.Thread(target=self._loop, name="k8s-monitor-cron", daemon=True)
        self._thread.start()
        log.info("Started Kubernetes 2-minute cron monitor (interval=%ds, namespace=%s)",
                 self._interval, self._namespace)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def set_enabled(self, enabled: bool) -> bool:
        self._enabled = enabled
        if enabled:
            self._next_run_ts = time.time() + self._interval
        return self._enabled

    def status(self) -> dict:
        now = time.time()
        return {
            "enabled": self._enabled,
            "is_scanning": self._is_scanning,
            "interval_seconds": self._interval,
            "window_minutes": self._window,
            "namespace": self._namespace,
            "last_run_epoch": self._last_run_ts,
            "next_run_in_seconds": max(0, int(self._next_run_ts - now)) if self._enabled else None,
        }

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            now = time.time()
            if self._enabled and now >= self._next_run_ts:
                try:
                    self.run_once(trigger_type="cron")
                except Exception:
                    log.exception("Scheduled K8s log scan failed")
                self._next_run_ts = time.time() + self._interval
            self._stop_event.wait(1.0)

    def run_once(self, trigger_type: str = "manual", minutes: int | None = None,
                 force_reanalyze: bool = False) -> dict:
        """Execute one full K8s log collection -> parse -> route -> sub-agent analysis cycle."""
        with self._scan_lock:
            self._is_scanning = True
            run_id = self._store.start_run(trigger_type, self._namespace)
            try:
                seconds = (minutes or self._window) * 60
                pod_logs_list = self._source.read_logs(seconds)

                total_lines = 0
                raw_errors = []
                for pod_logs in pod_logs_list:
                    lines_in_pod = len(pod_logs.text.splitlines())
                    total_lines += lines_in_pod
                    detected = self._detector.detect(pod_logs)
                    raw_errors.extend(detected)
                    self._store.save_pod_snapshot(
                        run_id=run_id,
                        pod=pod_logs.pod,
                        container=pod_logs.container,
                        repo_label=pod_logs.repo_label,
                        image=pod_logs.image,
                        line_count=lines_in_pod,
                        error_count=sum(e.count for e in detected),
                        raw_text=pod_logs.text,
                    )

                merged = merge_errors(raw_errors)
                analyses_done = 0

                for err in merged:
                    repo, method = self._router.resolve(err, self._registry)
                    if repo is None:
                        self._store.upsert_incident(
                            run_id, err, repo="", route_method=method,
                            failure="Could not map this error to any repository",
                        )
                        continue

                    already_analyzed = self._store.has_analysis(err.fingerprint, repo)
                    if already_analyzed and not force_reanalyze:
                        self._store.upsert_incident(run_id, err, repo=repo, route_method=method)
                        continue

                    if analyses_done >= self._max:
                        self._store.upsert_incident(
                            run_id, err, repo=repo, route_method=method,
                            failure=f"Skipped: analysis budget ({self._max} per run) reached",
                        )
                        continue

                    try:
                        agent = self._registry.get(repo)
                        analysis = agent.analyze_error(err.text)
                        commit = agent.status().get("commit") or ""
                        self._store.upsert_incident(
                            run_id, err, repo=repo, route_method=method,
                            analysis=analysis, memory_commit=commit,
                        )
                        analyses_done += 1
                    except Exception as exc:
                        log.exception("Sub-agent analysis failed for %s (%s)", repo, err.fingerprint)
                        self._store.upsert_incident(
                            run_id, err, repo=repo, route_method=method, failure=str(exc),
                        )

                self._store.finish_run(
                    run_id=run_id,
                    pods_scanned=len(pod_logs_list),
                    log_lines_parsed=total_lines,
                    errors_found=len(merged),
                    analyses_completed=analyses_done,
                    status="ok",
                )
                self._last_run_ts = time.time()
                return {
                    "run_id": run_id,
                    "status": "ok",
                    "pods_scanned": len(pod_logs_list),
                    "log_lines_parsed": total_lines,
                    "errors_found": len(merged),
                    "analyses_completed": analyses_done,
                }
            except Exception as exc:
                self._store.finish_run(run_id, 0, 0, 0, 0, status="error", error_message=str(exc))
                self._last_run_ts = time.time()
                log.exception("Monitor scan run %d failed", run_id)
                return {"run_id": run_id, "status": "error", "error": str(exc)}
            finally:
                self._is_scanning = False
