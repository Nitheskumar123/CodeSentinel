import logging
from concurrent.futures import ThreadPoolExecutor

from app import prompts
from app.agents.registry import AgentRegistry
from app.callgraph.service import TraceService
from app.llm import LLMClient
from app.models import AgentReply, ChatResponse, ErrorAnalysis, RefreshOutcome, RouteDecision
from app.monitor import LogMonitor
from app.router import QuestionRouter
from app.selector import RepoSelector
from app.session import Session, is_followup

log = logging.getLogger(__name__)

NO_MATCH_MESSAGE = (
    "I can only answer questions about these repositories: {repos}. "
    "Ask about the code, endpoints, behaviour or errors of one of them."
)


class MasterAgent:
    def __init__(self, registry: AgentRegistry, router: QuestionRouter, llm: LLMClient,
                 monitor: LogMonitor | None = None,
                 trace: TraceService | None = None,
                 trace_service: TraceService | None = None,
                 selector: RepoSelector | None = None):
        self._registry = registry
        self._router = router
        self._llm = llm
        self._monitor = monitor
        self._trace = trace or trace_service
        self._selector = selector
        self._sessions: dict[str, Session] = {}

    @property
    def registry(self) -> AgentRegistry:
        return self._registry

    def _session(self, session_id: str) -> Session:
        return self._sessions.setdefault(session_id, Session())

    def route(self, question: str, session: Session | None = None) -> RouteDecision:
        """Which repo(s) should answer? No LLM unless the free signals are weak."""
        if self._selector is not None:
            return self._selector.select(question, session)
        scores = {a.name: a.relevance(question) for a in self._registry}      # old behaviour
        return self._router.route(question, self._registry.catalog(), scores)

    # ---------- chat ----------
    def chat(self, question: str, session_id: str = "default") -> ChatResponse:
        question = question.strip()
        if not question:
            raise ValueError("Question is empty")
        session = self._session(session_id)
        follow = is_followup(question) and bool(session.last_repos)

        # --- call graph part: deterministic, no LLM tokens ---
        req, trace_text = None, ""
        if self._trace is not None:
            if hasattr(self._trace, "analyze"):
                req = self._trace.analyze(question)
                if req.trace and not req.targets and follow and session.last_targets:
                    req.targets, req.method_level = list(session.last_targets), True     # "who calls it?"
                if req.targets and (req.trace or req.enrich):
                    trace_text = self._trace.render(req, compact=not req.trace)
                    if req.trace and not req.explain:                      # the user only wants the trace
                        repos = sorted({t.repo for t in req.targets})
                        session.remember(repos, question, req.targets)
                        return ChatResponse(trace_text,
                                            RouteDecision(repos, "call-graph trace, no LLM tokens", "call-graph"), [])
            else:
                low_q = question.lower()
                if any(k in low_q for k in ("who calls", "caller trace", "trace callers")):
                    trace_result = self._trace.trace_question(question)
                    if "not found" not in trace_result and "Could not determine" not in trace_result:
                        trace_text = trace_result
                        if not any(k in low_q for k in ("why", "explain", "how does", "what does")):
                            session.remember(session.last_repos or [], question)
                            return ChatResponse(trace_text,
                                                RouteDecision([], "call-graph trace, no LLM tokens", "call-graph"), [])

        # --- which repo(s)? ---
        route = self.route(question, session)
        if not route.repos:
            if trace_text:
                return ChatResponse(trace_text, route, [])
            return ChatResponse(NO_MATCH_MESSAGE.format(repos=", ".join(self._registry.names())), route, [])

        effective = question
        if follow and session.last_question:
            effective = f"{question}\n(Earlier question, for context: {session.last_question[:300]})"
        replies = self._ask_agents(route.repos, effective)
        answer = self._compose(question, replies)
        if route.reason.startswith("ambiguous"):
            answer += ("\n\n_Note: the question matches several services, so I searched all of them. "
                       "Name the service to narrow it._")
        if self._trace is not None and not trace_text:
            answer = self._trace.enrich_answer(answer)
        elif trace_text:
            answer += "\n\n---\n" + trace_text
        session.remember(route.repos, question, req.targets if req and getattr(req, "targets", None) else None)
        return ChatResponse(answer, route, replies)

    def _ask_agents(self, names: list[str], question: str) -> list[AgentReply]:
        if len(names) == 1:
            return [self._ask_one(names[0], question)]
        with ThreadPoolExecutor(max_workers=len(names)) as pool:      # agents run in parallel
            return list(pool.map(lambda n: self._ask_one(n, question), names))

    def _ask_one(self, name: str, question: str) -> AgentReply:
        try:
            return AgentReply(name, answer=self._registry.get(name).ask(question))
        except Exception as exc:                                       # one failing agent must not kill the chat
            log.exception("Agent %s failed", name)
            return AgentReply(name, error=str(exc))

    def _compose(self, question: str, replies: list[AgentReply]) -> str:
        good = [r for r in replies if r.answer]
        failed = [r for r in replies if r.error]
        note = "".join(f"\n\n(Note: the {r.repo} agent failed: {r.error})" for r in failed)

        if not good:
            return "No agent could answer." + note
        if len(good) == 1:
            return good[0].answer + note                               # no extra LLM call

        parts = "\n\n".join(f"### Agent: {r.repo}\n{r.answer}" for r in good)
        merged = self._llm.complete(
            prompts.SYNTHESIS_SYSTEM,
            f"Question: {question}\n\nAgent answers:\n{parts}",
        )
        return merged + note

    # ---------- memory ----------
    def refresh_memory(self) -> list[RefreshOutcome]:
        """Cheap commit check per agent, re-embed only changed files if there is a new commit."""
        outcomes = []
        for agent in self._registry:
            try:
                result = agent.sync_if_changed()
                status = "unchanged" if result is None else "updated"
                outcomes.append(RefreshOutcome(agent.name, status, result))
            except Exception as exc:                                   # one broken repo must not stop the others
                log.exception("Refresh failed for %s", agent.name)
                outcomes.append(RefreshOutcome(agent.name, "failed", error=str(exc)))
        return outcomes

    def status(self) -> list[dict]:
        return [agent.status() for agent in self._registry]

    # ---------- used by Phase 5 ----------
    def analyze_error(self, repo: str, error_log: str) -> ErrorAnalysis:
        return self._registry.get(repo).analyze_error(error_log)

    # ---------- Kubernetes monitoring ----------
    def _need_monitor(self) -> LogMonitor:
        if self._monitor is None:
            raise RuntimeError("Log monitoring is not configured")
        return self._monitor

    def scan_logs(self, minutes: int | None = None):
        return self._need_monitor().scan(minutes)

    def check_logs(self, minutes: int | None = None):
        return self._need_monitor().investigate(minutes)

    # ---------- Phase 6: call-graph tracing ----------
    def _need_trace(self) -> TraceService:
        if self._trace is None:
            raise RuntimeError("Call-graph tracing is not configured")
        return self._trace

    def trace(self, owner: str, method: str, repo: str = "", fmt: str = "markdown") -> str:
        """Backward BFS caller trace for owner#method."""
        return self._need_trace().trace_direct(owner, method, repo, fmt)

    def trace_question(self, question: str, fmt: str = "markdown") -> str:
        """NL-question driven caller trace."""
        return self._need_trace().trace_question(question, fmt)

    def graph_overview(self) -> str:
        """Summary of the extracted call graph."""
        return self._need_trace().graph_overview()
