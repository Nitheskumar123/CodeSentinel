from abc import ABC, abstractmethod

from typing import Optional

from app.models import ErrorAnalysis, RepoSignals, SyncResult


class BaseAgent(ABC):
    name: str
    description: str

    @abstractmethod
    def sync(self) -> SyncResult:
        """Bring the agent's memory up to date (full on first run, incremental later)."""

    @abstractmethod
    def sync_if_changed(self) -> Optional[SyncResult]:
        """Check remote commit and sync only if changed."""

    @abstractmethod
    def ask(self, question: str) -> str:
        """Answer a question using this agent's memory."""

    @abstractmethod
    def analyze_error(self, error_log: str) -> ErrorAnalysis:
        """Find the problematic code for an error and recommend a fix."""

    @abstractmethod
    def status(self) -> dict:
        """Memory status for dashboards."""

    def relevance(self, question: str) -> float:
        """0..1 evidence that this agent's code relates to the question."""
        return 0.0

    def reindex(self) -> SyncResult:
        """Delete this agent's memory and rebuild it with the current chunker."""
        raise NotImplementedError

    def debug_context(self, question: str) -> str:
        """The exact code context that would be sent to the LLM for this question."""
        raise NotImplementedError

    def routing_signals(self, question: str) -> RepoSignals:
        return RepoSignals()

    def profile(self) -> str:
        return ""
