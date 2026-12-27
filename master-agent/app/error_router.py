import logging

from app import prompts
from app.agents.registry import AgentRegistry
from app.llm import LLMClient, extract_json
from app.models import DetectedError

log = logging.getLogger(__name__)
STRONG = 0.9


class ErrorRouter:
    """Which repo owns this error? Cheapest and most reliable evidence first."""

    def __init__(self, llm: LLMClient):
        self._llm = llm

    def resolve(self, err: DetectedError, registry: AgentRegistry) -> tuple[str | None, str]:
        names = registry.names()

        # 1) the pod label (0 tokens, exact)
        if err.repo_label in names:
            return err.repo_label, "pod-label"
        if err.repo_label:
            log.warning("Pod %s has repo label '%s' which is not in repos.yaml", err.pod, err.repo_label)

        # 2) your class names from the stack trace exist in exactly one repo's memory (0 tokens)
        probe = " ".join(err.classes)
        if probe:
            strong = [a.name for a in registry if a.relevance(probe) >= STRONG]
            if len(strong) == 1:
                return strong[0], "code-evidence"

        # 3) Groq, only as the last resort
        try:
            raw = self._llm.complete(
                prompts.ERROR_ROUTER_SYSTEM,
                prompts.error_router_user(err.text[:1500], registry.catalog()),
                json_mode=True, temperature=0.0, max_tokens=800)
            repo = extract_json(raw).get("repo")
        except Exception as exc:
            log.warning("Error routing LLM failed: %s", exc)
            return None, "unresolved"
        return (repo, "llm") if repo in names else (None, "unresolved")
