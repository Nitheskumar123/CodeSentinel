import logging
import re

from app import prompts
from app.agents.registry import AgentRegistry
from app.callgraph.tracer import norm_route, route_match
from app.llm import LLMClient, extract_json
from app.models import RouteDecision
from app.session import Session, is_followup

log = logging.getLogger(__name__)

STRONG_IDENT = 1.0      # class/method exists in exactly one repo
SHARED_IDENT = 0.6      # exists in several repos
MIN_SCORE = 0.35        # below this the signals are too weak: ask the small LLM
MARGIN = 0.15           # repos within this distance of the best are searched too
FLOOR = 0.20            # below this nothing in the code resembles the question
_PATH_RE = re.compile(r"(?<![\w.:/])/[A-Za-z0-9_\-{}.]+(?:/[A-Za-z0-9_\-{}.]+)*")


class RepoSelector:
    """Which repo(s) should answer? Cheapest and most reliable evidence first."""

    def __init__(self, registry: AgentRegistry, llm: LLMClient, graph=None):
        self._registry = registry
        self._llm = llm
        self._graph = graph

    def select(self, question: str, session: Session | None = None) -> RouteDecision:
        names = self._registry.names()
        low = question.lower()

        # 1) local evidence from every repo
        sig = {a.name: a.routing_signals(question) for a in self._registry}
        hard, why = self._hard(names, sig, question)
        soft = self._soft(sig)

        # 2) repo named by the user (combined with any repo owning explicit classes mentioned)
        named = [n for n in names if n.lower() in low or n.lower().replace("-", " ") in low]
        strong_owners = [n for n in names if hard[n] >= STRONG_IDENT]
        if named:
            combined = list(dict.fromkeys(named + strong_owners))
            if len(combined) > 1:
                return RouteDecision(combined, f"cross-repo: named {', '.join(named)}, code in {', '.join(strong_owners)}", "code-evidence")
            return RouteDecision(named, "repo named in the question", "name-match")
        score = {n: max(hard[n], soft[n]) for n in names}
        ranked = sorted(score.items(), key=lambda kv: -kv[1])
        detail = ", ".join(f"{n} {v:.2f}" for n, v in ranked)
        top = ranked[0][1]

        # 3) follow-up of the previous question, when this one carries no evidence of its own
        if session and session.last_repos and max(hard.values()) == 0 and is_followup(question):
            return RouteDecision(list(session.last_repos),
                                 f"follow-up of the previous question ({detail})", "session")

        # 4) enough evidence: one repo, or every repo that is close to the best
        if top >= MIN_SCORE:
            chosen = [n for n, v in ranked if v >= top - MARGIN]
            method = "code-evidence" if max(hard.values()) >= SHARED_IDENT else "vocabulary"
            reason = f"{why or 'question terms match this repo'} ({detail})"
            if len(chosen) > 1:
                reason = "ambiguous, searching all close repos: " + reason
            return RouteDecision(chosen, reason, method)

        # 5) weak evidence: small LLM that sees descriptions plus key classes
        catalog = [(a.name, f"{a.description} {a.profile()}".strip()) for a in self._registry]
        try:
            raw = self._llm.complete(prompts.ROUTER_SYSTEM, prompts.router_user(question, catalog),
                                     json_mode=True, temperature=0.0, max_tokens=800)
            data = extract_json(raw)
            proposed = data["repos"]
            if not isinstance(proposed, list):
                raise TypeError("repos must be a list")
            reason = str(data.get("reason", ""))
        except Exception as exc:
            log.warning("Router LLM failed (%s)", exc)
            return self._by_score(names, ranked, detail, "router LLM failed")

        repos = list(dict.fromkeys(r for r in proposed if r in names))
        if proposed and not repos:
            return self._by_score(names, ranked, detail, "router returned unknown repo names")
        if not repos:
            if top >= FLOOR:
                return self._by_score(names, ranked, detail, "router said none, but code looks related")
            return RouteDecision([], reason or "not related to any repository", "none")
        return RouteDecision(repos, f"{reason} ({detail})", "llm")

    # ---------------------------------------------------------------- evidence
    def _hard(self, names, sig, question):
        hard = {n: 0.0 for n in names}
        why: list[str] = []
        idents = set().union(*(s.idents for s in sig.values()))
        for ident in sorted(idents):
            owners = [n for n in names if ident in sig[n].idents]
            weight = STRONG_IDENT if len(owners) == 1 else SHARED_IDENT
            for n in owners:
                hard[n] = max(hard[n], weight)
            if len(owners) == 1:
                why.append(f"{ident} exists only in {owners[0]}")
        for repo, weight in self._route_hits(question).items():
            hard[repo] = max(hard.get(repo, 0.0), weight)
            why.append(f"URL path matches a route of {repo}")
        return hard, "; ".join(why[:3])

    @staticmethod
    def _soft(sig) -> dict[str, float]:
        """Collection selection: a question term that only one repo contains is strong evidence."""
        repos_with: dict[str, int] = {}
        for s in sig.values():
            for t in s.tokens:
                repos_with[t] = repos_with.get(t, 0) + 1
        known = len(repos_with)
        out = {}
        for name, s in sig.items():
            coverage = sum(1.0 / repos_with[t] for t in s.tokens) / known if known else 0.0
            sim = min(1.0, max(0.0, (s.sim - 0.15) / 0.35))
            out[name] = 0.65 * coverage + 0.35 * sim
        return out

    def _route_hits(self, question: str) -> dict[str, float]:
        if self._graph is None:
            return {}
        paths = [p for p in _PATH_RE.findall(question) if len(p) > 3]
        if not paths:
            return {}
        routes = self._graph.routes_all() if hasattr(self._graph, "routes_all") else self._graph.routes()
        out = {}
        for p in paths:
            q = norm_route(p)
            qs = q.strip("/").split("/")
            for r in routes:
                r_path = r.get("path") if isinstance(r, dict) else getattr(r, "route", getattr(r, "path", ""))
                r_repo = r.get("repo") if isinstance(r, dict) else getattr(r, "repo", "")
                rn = norm_route(r_path)
                rs = rn.strip("/").split("/")
                if route_match(q, rn):
                    weight = 0.95
                elif len(qs) <= len(rs) and all(a == b or "{}" in a or "{}" in b for a, b in zip(qs, rs)):
                    weight = 0.80                                  # '/payments' is a prefix of a route
                else:
                    continue
                out[r_repo] = max(out.get(r_repo, 0.0), weight)
        return out

    @staticmethod
    def _by_score(names, ranked, detail, why) -> RouteDecision:
        top = ranked[0][1]
        if top < FLOOR:
            return RouteDecision(names, f"{why}; nothing matches clearly ({detail})", "fallback-all")
        return RouteDecision([n for n, v in ranked if v >= top - MARGIN], f"{why} ({detail})", "vocabulary")

