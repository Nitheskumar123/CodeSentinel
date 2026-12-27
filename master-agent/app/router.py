import logging

from app import prompts
from app.llm import LLMClient, extract_json
from app.models import RouteDecision

log = logging.getLogger(__name__)

STRONG = 0.9          # a class/method from the question exists in this repo
MIN_RELEVANT = 0.25   # below this, nothing in the code resembles the question


class QuestionRouter:
    def __init__(self, llm: LLMClient):
        self._llm = llm

    def route(self, question: str, catalog: list[tuple[str, str]],
              scores: dict[str, float] | None = None) -> RouteDecision:
        scores = scores or {}
        names = [n for n, _ in catalog]

        # 1) repo named in the question
        lowered = question.lower()
        mentioned = [n for n in names
                     if n.lower() in lowered or n.lower().replace("-", " ") in lowered]
        if mentioned:
            return RouteDecision(mentioned, "repo named in the question", "name-match")

        # 2) evidence: a class or method from the question exists in the repo's memory (no LLM)
        strong = [n for n in names if scores.get(n, 0.0) >= STRONG]
        if strong:
            return RouteDecision(strong, "identifier from the question exists in this repo", "evidence")

        # 3) LLM, which must never crash the chat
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
            return self._by_scores(names, scores, "router LLM failed")

        repos = list(dict.fromkeys(r for r in proposed if r in names))
        if proposed and not repos:
            return self._by_scores(names, scores, "router returned unknown repo names")
        if not repos:
            # trust "none" only when the code really has nothing similar
            if max(scores.values(), default=0.0) >= MIN_RELEVANT:
                return self._by_scores(names, scores, "router said none, but code matches")
            return RouteDecision([], reason or "not related to any repository", "none")
        return RouteDecision(repos, reason, "llm")

    @staticmethod
    def _by_scores(names, scores, reason) -> RouteDecision:
        top = max(scores.values(), default=0.0)
        if top < MIN_RELEVANT:
            return RouteDecision(names, reason, "fallback-all")
        return RouteDecision([n for n in names if scores.get(n, 0.0) >= top - 0.08], reason, "evidence")