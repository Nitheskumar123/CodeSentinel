import pytest

from app.agents.base import BaseAgent
from app.agents.registry import AgentRegistry
from app.llm import LLMClient
from app.master import MasterAgent
from app.models import ErrorAnalysis, SyncResult
from app.router import QuestionRouter

CATALOG = [("order-service", "Manages orders"), ("payment-service", "Manages payments")]


class FakeLLM(LLMClient):
    def __init__(self, reply: str = ""):
        self.reply, self.calls = reply, []

    def complete(self, system, user, **kwargs):
        self.calls.append(user)
        return self.reply


class FakeAgent(BaseAgent):
    def __init__(self, name, answer="", fail_refresh=False):
        self.name, self.description = name, f"{name} desc"
        self._answer, self._fail = answer, fail_refresh

    def sync(self): ...
    def sync_if_changed(self):
        if self._fail:
            raise RuntimeError("git down")
        return None
    def ask(self, question): return self._answer
    def analyze_error(self, error_log): return ErrorAnalysis(repo=self.name)
    def status(self): return {"name": self.name}


def make_master(router_reply, merge_reply="MERGED"):
    registry = AgentRegistry()
    registry.register(FakeAgent("order-service", "order answer"))
    registry.register(FakeAgent("payment-service", "payment answer"))
    merge_llm = FakeLLM(merge_reply)
    master = MasterAgent(registry, QuestionRouter(FakeLLM(router_reply)), merge_llm)
    return master, merge_llm


def test_name_in_question_skips_llm():
    llm = FakeLLM()
    d = QuestionRouter(llm).route("How does order-service compute totals?", CATALOG)
    assert d.repos == ["order-service"] and d.method == "name-match" and llm.calls == []


def test_llm_routing_drops_unknown_names():
    llm = FakeLLM('{"repos": ["payment-service", "ghost"], "reason": "installments"}')
    d = QuestionRouter(llm).route("How are installments split?", CATALOG)
    assert d.repos == ["payment-service"] and d.method == "llm"


def test_garbage_output_falls_back_to_all():
    d = QuestionRouter(FakeLLM("not json")).route("something", CATALOG)
    assert d.method == "fallback-all" and len(d.repos) == 2


def test_only_unknown_names_falls_back_to_all():
    d = QuestionRouter(FakeLLM('{"repos": ["ghost"], "reason": "x"}')).route("something", CATALOG)
    assert d.method == "fallback-all"


def test_unrelated_question_routes_to_none():
    d = QuestionRouter(FakeLLM('{"repos": [], "reason": "greeting"}')).route("hi", CATALOG)
    assert d.repos == [] and d.method == "none"


def test_registry_rejects_duplicate_names():
    registry = AgentRegistry()
    registry.register(FakeAgent("a"))
    with pytest.raises(ValueError):
        registry.register(FakeAgent("a"))


def test_single_agent_answer_needs_no_merge_call():
    master, merge_llm = make_master('{"repos": ["payment-service"], "reason": "r"}')
    resp = master.chat("How are installments split?")
    assert resp.answer == "payment answer" and merge_llm.calls == []


def test_two_agents_are_merged():
    master, merge_llm = make_master('{"repos": ["order-service", "payment-service"], "reason": "r"}')
    resp = master.chat("How does an order get paid?")
    assert resp.answer == "MERGED" and len(merge_llm.calls) == 1
    assert {r.repo for r in resp.replies} == {"order-service", "payment-service"}


def test_no_route_gives_fixed_reply_without_agents():
    master, merge_llm = make_master('{"repos": [], "reason": "greeting"}')
    resp = master.chat("hello")
    assert "order-service" in resp.answer and resp.replies == [] and merge_llm.calls == []


def test_refresh_isolates_failures():
    registry = AgentRegistry()
    registry.register(FakeAgent("a", fail_refresh=True))
    registry.register(FakeAgent("b"))
    outcomes = MasterAgent(registry, QuestionRouter(FakeLLM()), FakeLLM()).refresh_memory()
    assert [o.status for o in outcomes] == ["failed", "unchanged"]
