import logging
import re
from typing import Optional

from pydantic import ValidationError

from app import prompts
from app.agents.base import BaseAgent
from app.callgraph.service import TraceService
from app.ingestion import RepoIngestor
from app.llm import LLMClient, extract_json
from app.models import ErrorAnalysis, RepoConfig, SyncResult
from app.retriever import CodeRetriever

log = logging.getLogger(__name__)
MAX_ERROR_CHARS = 4000
MAX_HOPS = 2
_GAP_WORDS = re.compile(r"not found|not shown|not present|not defined|not available|cannot be|missing", re.I)


class RepoAgent(BaseAgent):
    def __init__(self, config: RepoConfig, ingestor: RepoIngestor, retriever: CodeRetriever,
                 llm: LLMClient, light_llm: LLMClient | None = None,
                 trace_service: TraceService | None = None):
        self.name = config.name
        self.description = config.description
        self._ingestor = ingestor
        self._retriever = retriever
        self._llm = llm
        self._light = light_llm or llm          # small model for decompose + gap checks
        self._trace = trace_service             # Phase 6: call-graph context injection

    def sync(self) -> SyncResult:
        return self._ingestor.sync()

    def sync_if_changed(self) -> Optional[SyncResult]:
        return self._ingestor.sync_if_changed()

    def reindex(self) -> SyncResult:
        return self._ingestor.rebuild()

    def relevance(self, question: str) -> float:
        return self._retriever.probe(question)

    # ---------- question pipeline ----------
    def _decompose(self, question: str) -> list[str]:
        try:
            raw = self._light.complete(
                prompts.DECOMPOSE_SYSTEM,
                prompts.decompose_user(question, self._retriever.compact_map()),
                json_mode=True, temperature=0.0, max_tokens=900)
            subs = [s.strip() for s in extract_json(raw)["sub_questions"]
                    if isinstance(s, str) and s.strip()]
            return subs[:4] or [question]
        except Exception as exc:
            log.warning("%s: decompose failed (%s), using the original question", self.name, exc)
            return [question]

    def _gather(self, question: str):
        r = self._retriever
        subs = self._decompose(question)
        log.info("%s sub-questions: %s", self.name, subs)
        chunks = r.for_question(question)
        for sq in subs:
            chunks = r.merge(chunks, r.for_question(sq))
        chunks = r.merge(chunks, r.dependencies(chunks, question))
        return subs, chunks

    def _answer(self, question: str, subs: list[str], chunks) -> str:
        context = self._retriever.build_context(chunks)
        # Phase 6: prepend call-graph relationship facts so the LLM can reason
        # about callers, callees, HTTP routes and messages while answering
        graph_ctx = ""
        if self._trace is not None:
            graph_ctx = self._trace.graph_context_for_question(question, self.name)
        full_context = (graph_ctx + "\n" + context) if graph_ctx else context
        return self._llm.complete(
            prompts.QA_SYSTEM,
            prompts.qa_user(self.name, self.description, question, full_context, subs),
            effort="medium", max_tokens=3000)

    def _find_gaps(self, question: str, answer: str, chunks) -> list[str]:
        if not _GAP_WORDS.search(answer):
            return []
        cands = self._retriever.candidates(chunks)
        if not cands:
            return []
        try:
            raw = self._light.complete(prompts.GAP_SYSTEM, prompts.gap_user(question, answer, cands),
                                       json_mode=True, temperature=0.0, max_tokens=600)
            missing = extract_json(raw).get("missing", [])
        except Exception:
            return []
        return [m for m in missing if isinstance(m, str) and m in cands][:4]

    def ask(self, question: str) -> str:
        self._ensure_ready()
        subs, chunks = self._gather(question)
        answer = self._answer(question, subs, chunks)
        for hop in range(MAX_HOPS):
            missing = self._find_gaps(question, answer, chunks)
            if not missing:
                break
            log.info("%s hop %d, loading: %s", self.name, hop + 1, missing)
            known = {c.id for c in chunks}
            fresh = [c for c in self._retriever.for_terms(missing, question) if c.id not in known]
            if not fresh:
                break
            chunks = self._retriever.merge(fresh, chunks)     # requested code goes first
            answer = self._answer(question, subs, chunks)
        return answer

    def debug_context(self, question: str) -> str:
        self._ensure_ready()
        subs, chunks = self._gather(question)
        context = self._retriever.build_context(chunks)
        return f"[{len(context)} chars] sub-questions: {subs}\n{context}"

    def analyze_error(self, error_log: str) -> ErrorAnalysis:
        self._ensure_ready()
        error_log = error_log[:MAX_ERROR_CHARS]
        context = self._retriever.build_context(self._retriever.for_error(error_log))
        raw = self._llm.complete(
            prompts.ANALYSIS_SYSTEM,
            prompts.analysis_user(self.name, self.description, error_log, context),
            json_mode=True)
        try:
            data = extract_json(raw)
            data.pop("repo", None)
            return ErrorAnalysis(repo=self.name, **data)
        except (ValueError, ValidationError, TypeError):
            log.warning("LLM returned unparseable analysis, using raw text")
            return ErrorAnalysis(repo=self.name, root_cause=raw, confidence="low")

    def status(self) -> dict:
        return {"name": self.name, "description": self.description, **self._ingestor.status()}

    def _ensure_ready(self) -> None:
        if not self._ingestor.is_initialized():
            log.info("Memory for %s is empty or outdated, building it", self.name)
            self._ingestor.sync()
    def routing_signals(self, question: str):
        return self._retriever.signals(question)

    def profile(self) -> str:
        return self._retriever.profile()
