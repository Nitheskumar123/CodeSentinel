import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.config import get_settings
from app.error_detector import ErrorDetector
from app.error_router import ErrorRouter
from app.factory import AgentFactory
from app.k8s_logs import KubernetesLogSource
from app.monitor_store import MonitorStore
from app.scheduler import MonitorScheduler

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


class ChatRequest(BaseModel):
    question: str
    session_id: str = "dashboard"


class ScanRequest(BaseModel):
    minutes: Optional[int] = None
    force_reanalyze: bool = False


class ToggleRequest(BaseModel):
    enabled: bool


def _fetch_k8s_pods(namespace: str, context: str | None = None) -> tuple[list[dict], str]:
    """Return (pods_list, error_string) from Kubernetes API."""
    try:
        from kubernetes import client, config
        try:
            config.load_kube_config(context=context or None)
        except config.ConfigException:
            config.load_incluster_config()
        v1 = client.CoreV1Api()
        items = v1.list_namespaced_pod(namespace, _request_timeout=10).items
        pods = []
        for p in items:
            labels = p.metadata.labels or {}
            c_statuses = p.status.container_statuses or []
            restarts = sum(s.restart_count for s in c_statuses)
            ready = all(s.ready for s in c_statuses) if c_statuses else False
            images = [c.image for c in p.spec.containers]
            pods.append({
                "name": p.metadata.name,
                "namespace": p.metadata.namespace,
                "phase": p.status.phase or "Unknown",
                "ready": ready,
                "restarts": restarts,
                "pod_ip": p.status.pod_ip or "-",
                "node": p.spec.node_name or "-",
                "repo_label": labels.get("repo", ""),
                "app": labels.get("app", ""),
                "images": images,
                "started_at": p.status.start_time.isoformat() if p.status.start_time else "",
            })
        return pods, ""
    except Exception as exc:
        return [], str(exc)


def create_app() -> FastAPI:
    settings = get_settings()
    factory = AgentFactory(settings)
    master = factory.build_master()
    store = MonitorStore(settings.data_dir / "monitor.db")

    source = KubernetesLogSource(
        settings.kube_namespace,
        settings.kube_context or None,
        settings.kube_tail_lines,
    )
    scheduler = MonitorScheduler(
        source=source,
        detector=ErrorDetector(settings.max_error_chars),
        router=ErrorRouter(factory._router_llm),
        registry=master.registry,
        store=store,
        namespace=settings.kube_namespace,
        interval_seconds=settings.monitor_interval_seconds,
        window_minutes=settings.log_window_minutes,
        max_analyses=settings.max_analyses_per_run,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        scheduler.start()
        yield
        scheduler.stop()

    app = FastAPI(title="CodeSentinel AI Kubernetes Monitor", lifespan=lifespan)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    def index():
        return FileResponse(str(STATIC_DIR / "index.html"))

    @app.get("/api/overview")
    def overview():
        pods, k8s_err = _fetch_k8s_pods(settings.kube_namespace, settings.kube_context)
        runs = store.list_runs(limit=1)
        incidents = store.list_incidents(limit=200)
        open_count = sum(1 for i in incidents if i["status"] == "open")
        resolved_count = sum(1 for i in incidents if i["status"] == "resolved")
        return {
            "scheduler": scheduler.status(),
            "k8s": {
                "connected": k8s_err == "",
                "error": k8s_err,
                "namespace": settings.kube_namespace,
                "pod_count": len(pods),
                "ready_pods": sum(1 for p in pods if p["ready"]),
            },
            "counts": {
                "open_incidents": open_count,
                "resolved_incidents": resolved_count,
                "total_incidents": len(incidents),
                "last_run": runs[0] if runs else None,
            },
            "agents": master.status(),
        }

    @app.get("/api/pods")
    def get_pods():
        pods, err = _fetch_k8s_pods(settings.kube_namespace, settings.kube_context)
        return {"pods": pods, "error": err}

    @app.get("/api/logs")
    def get_logs(pod: Optional[str] = None, repo: Optional[str] = None):
        snapshots = store.latest_pod_snapshots()
        if pod:
            snapshots = [s for s in snapshots if s["pod"] == pod]
        if repo:
            snapshots = [s for s in snapshots if s["repo_label"] == repo]
        return {"snapshots": snapshots}

    @app.get("/api/incidents")
    def get_incidents(status: Optional[str] = None):
        return {"incidents": store.list_incidents(status=status)}

    @app.get("/api/runs")
    def get_runs():
        return {"runs": store.list_runs(limit=30)}

    @app.post("/api/scan")
    def trigger_scan(req: ScanRequest | None = None):
        req = req or ScanRequest()
        return scheduler.run_once(
            trigger_type="manual",
            minutes=req.minutes,
            force_reanalyze=req.force_reanalyze,
        )

    @app.post("/api/scheduler/toggle")
    def toggle_scheduler(req: ToggleRequest):
        enabled = scheduler.set_enabled(req.enabled)
        return {"enabled": enabled, "scheduler": scheduler.status()}

    @app.post("/api/incidents/{incident_id}/resolve")
    def resolve_incident(incident_id: int):
        ok = store.resolve_incident(incident_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Incident not found")
        return {"ok": True, "id": incident_id}

    @app.post("/api/chat")
    def chat(req: ChatRequest):
        resp = master.chat(req.question, session_id=req.session_id)
        return {
            "answer": resp.answer,
            "route": {
                "repos": resp.route.repos,
                "method": resp.route.method,
                "reason": resp.route.reason,
            },
        }

    return app
