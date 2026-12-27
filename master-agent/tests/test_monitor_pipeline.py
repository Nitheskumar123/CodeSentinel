from pathlib import Path
from unittest.mock import MagicMock

from app.agents.base import BaseAgent
from app.agents.registry import AgentRegistry
from app.error_detector import ErrorDetector
from app.error_router import ErrorRouter
from app.k8s_logs import LogSource
from app.llm import LLMClient
from app.models import ErrorAnalysis, PodLogs
from app.monitor_store import MonitorStore
from app.scheduler import MonitorScheduler


class FakeLogSource(LogSource):
    def __init__(self, logs: list[PodLogs]):
        self._logs = logs

    def read_logs(self, since_seconds: int) -> list[PodLogs]:
        return self._logs


class FakeLLM(LLMClient):
    def complete(self, system, user, **kwargs):
        return '{"repo": "payment-service"}'


class FakeAgent(BaseAgent):
    def __init__(self, name: str):
        self.name = name
        self.description = f"{name} desc"
        self.calls = 0

    def sync(self): ...
    def sync_if_changed(self): return None
    def ask(self, question): return ""
    def status(self): return {"commit": "abc1234", "chunks": 42}

    def analyze_error(self, error_log: str) -> ErrorAnalysis:
        self.calls += 1
        return ErrorAnalysis(
            repo=self.name,
            file="src/main/java/com/example/payment_service/service/PaymentService.java",
            line=45,
            root_cause="Division by zero when count=0",
            suggested_fix="Validate count > 0 before dividing",
            code_before="return amount / count;",
            code_after="if (count <= 0) throw new IllegalArgumentException(\"count must be > 0\");\nreturn amount / count;",
            confidence="high",
        )


def test_scheduler_parses_logs_routes_and_caches_analysis(tmp_path: Path):
    sample_log = (
        "2026-12-27T02:00:01Z INFO  PaymentController - Starting health check\n"
        "2026-12-27T02:00:05Z ERROR PaymentController - Failed request\n"
        "java.lang.ArithmeticException: / by zero\n"
        "\tat com.example.payment_service.service.PaymentService.calculateInstallment(PaymentService.java:45)\n"
    )
    pod_logs = PodLogs(
        pod="payment-service-7b9d-xyz",
        container="payment-service",
        repo_label="payment-service",
        image="payment-service:1.1",
        text=sample_log,
    )

    reg = AgentRegistry()
    pay_agent = FakeAgent("payment-service")
    reg.register(pay_agent)
    reg.register(FakeAgent("order-service"))

    store = MonitorStore(tmp_path / "monitor.db")
    sched = MonitorScheduler(
        source=FakeLogSource([pod_logs]),
        detector=ErrorDetector(),
        router=ErrorRouter(FakeLLM()),
        registry=reg,
        store=store,
        interval_seconds=120,
    )

    # First scan: should parse 4 lines, find 1 error, route via pod-label, and call sub-agent once
    res1 = sched.run_once(trigger_type="cron")
    assert res1["status"] == "ok"
    assert res1["pods_scanned"] == 1
    assert res1["log_lines_parsed"] == 4
    assert res1["errors_found"] == 1
    assert res1["analyses_completed"] == 1
    assert pay_agent.calls == 1

    # Second scan with same error: should increment count without re-calling LLM
    res2 = sched.run_once(trigger_type="cron")
    assert res2["errors_found"] == 1
    assert res2["analyses_completed"] == 0
    assert pay_agent.calls == 1

    incidents = store.list_incidents()
    assert len(incidents) == 1
    inc = incidents[0]
    assert inc["repo"] == "payment-service"
    assert inc["route_method"] == "pod-label"
    assert inc["count"] == 2
    assert inc["analysis"]["confidence"] == "high"
    assert "Division by zero" in inc["analysis"]["root_cause"]

    snaps = store.latest_pod_snapshots()
    assert len(snaps) == 1
    assert snaps[0]["line_count"] == 4
    assert snaps[0]["error_count"] == 1

    # Resolve incident
    assert store.resolve_incident(inc["id"]) is True
    assert store.list_incidents(status="open") == []
    assert len(store.list_incidents(status="resolved")) == 1
