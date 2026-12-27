from app.agents.registry import AgentRegistry
from app.error_router import ErrorRouter
from app.llm import LLMClient
from app.models import DetectedError


class StubAgent:
    def __init__(self, name, known_classes=()):
        self.name, self.description, self._known = name, f"{name} desc", known_classes

    def relevance(self, text):
        return 1.0 if any(c in text for c in self._known) else 0.0


class FakeLLM(LLMClient):
    def __init__(self, reply=""):
        self.reply, self.calls = reply, 0

    def complete(self, system, user, **kwargs):
        self.calls += 1
        return self.reply


def err(label="", classes=()):
    return DetectedError(pod="p", container="c", repo_label=label, image="i", last_seen="",
                         exception="E", message="", top_frame="", classes=list(classes),
                         fingerprint="f", text="boom")


def registry():
    r = AgentRegistry()
    r.register(StubAgent("order-service", ["OrderService"]))
    r.register(StubAgent("payment-service", ["PaymentService"]))
    return r


def test_pod_label_wins_without_llm():
    llm = FakeLLM()
    assert ErrorRouter(llm).resolve(err(label="payment-service"), registry()) == ("payment-service", "pod-label")
    assert llm.calls == 0


def test_code_evidence_when_label_missing():
    llm = FakeLLM()
    assert ErrorRouter(llm).resolve(err(classes=["OrderService"]), registry()) == ("order-service", "code-evidence")
    assert llm.calls == 0


def test_llm_fallback_and_unknown_repo_is_unresolved():
    ok = ErrorRouter(FakeLLM('{"repo": "order-service", "reason": "x"}')).resolve(err(), registry())
    bad = ErrorRouter(FakeLLM('{"repo": "ghost", "reason": "x"}')).resolve(err(), registry())
    assert ok == ("order-service", "llm") and bad == (None, "unresolved")
