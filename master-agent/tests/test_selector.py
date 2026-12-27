from app.agents.base import BaseAgent
from app.agents.registry import AgentRegistry
from app.llm import LLMClient
from app.models import ErrorAnalysis, RepoSignals
from app.selector import RepoSelector
from app.session import Session


class FakeLLM(LLMClient):
    def __init__(self, reply=""):
        self.reply, self.calls = reply, 0

    def complete(self, system, user, **kwargs):
        self.calls += 1
        return self.reply


class FakeAgent(BaseAgent):
    def __init__(self, name, sig):
        self.name, self.description, self._sig = name, f"{name} desc", sig

    def sync(self): ...
    def sync_if_changed(self): return None
    def ask(self, question): return ""
    def analyze_error(self, error_log): return ErrorAnalysis(repo=self.name)
    def status(self): return {}
    def routing_signals(self, question): return self._sig


def make(order_sig, pay_sig, llm_reply=""):
    reg = AgentRegistry()
    reg.register(FakeAgent("order-service", order_sig))
    reg.register(FakeAgent("payment-service", pay_sig))
    llm = FakeLLM(llm_reply)
    return RepoSelector(reg, llm), llm


def test_named_repo_wins():
    sel, llm = make(RepoSignals(), RepoSignals())
    d = sel.select("payment-service: how are fees booked?")
    assert d.repos == ["payment-service"] and d.method == "name-match" and llm.calls == 0


def test_class_that_exists_in_one_repo_decides_without_llm():
    sel, llm = make(RepoSignals(), RepoSignals(idents={"FraudEngineService"}, tokens={"fraud"}, sim=0.5))
    d = sel.select("how does FraudEngineService score risk?")
    assert d.repos == ["payment-service"] and d.method == "code-evidence" and llm.calls == 0


def test_distinctive_vocabulary_decides_without_llm():
    sel, llm = make(RepoSignals(tokens={"shipping", "carrier", "cost"}, sim=0.5),
                    RepoSignals(tokens={"cost"}, sim=0.2))
    d = sel.select("how is the shipping cost for a carrier worked out?")
    assert d.repos == ["order-service"] and d.method == "vocabulary" and llm.calls == 0


def test_shared_vocabulary_searches_both():
    sig = dict(tokens={"ledger", "hash"}, sim=0.5)
    sel, llm = make(RepoSignals(**sig), RepoSignals(**sig))
    d = sel.select("how does the ledger hash chain detect tampering?")
    assert set(d.repos) == {"order-service", "payment-service"} and d.reason.startswith("ambiguous")


def test_weak_signals_fall_back_to_the_small_llm():
    sel, llm = make(RepoSignals(), RepoSignals(), '{"repos": ["payment-service"], "reason": "cards"}')
    d = sel.select("something vague")
    assert d.repos == ["payment-service"] and d.method == "llm" and llm.calls == 1


def test_unrelated_question_is_out_of_scope():
    sel, _ = make(RepoSignals(), RepoSignals(), '{"repos": [], "reason": "greeting"}')
    d = sel.select("hello there")
    assert d.repos == [] and d.method == "none"


def test_follow_up_reuses_the_previous_repo():
    sel, llm = make(RepoSignals(), RepoSignals())
    d = sel.select("and who calls it?", Session(last_repos=["order-service"]))
    assert d.repos == ["order-service"] and d.method == "session" and llm.calls == 0

