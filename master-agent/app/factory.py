from pathlib import Path

import chromadb
import yaml
from chromadb.config import Settings as ChromaSettings

from app.agents.base import BaseAgent
from app.agents.registry import AgentRegistry
from app.agents.repo_agent import RepoAgent
from app.callgraph.indexer import GraphIndexer
from app.callgraph.service import TraceService
from app.callgraph.store import GraphStore
from app.chunker import AstChunker
from app.config import Settings, get_settings
from app.error_detector import ErrorDetector
from app.error_router import ErrorRouter
from app.git_repo import GitRepo
from app.ingestion import RepoIngestor
from app.k8s_logs import KubernetesLogSource
from app.llm import GroqLLM, LLMClient
from app.master import MasterAgent
from app.models import RepoConfig
from app.monitor import LogMonitor
from app.retriever import CodeRetriever
from app.router import QuestionRouter
from app.selector import RepoSelector
from app.state_store import StateStore
from app.vector_store import ChromaVectorStore


def load_repo_configs(path: Path) -> list[RepoConfig]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [RepoConfig(**r) for r in data["repos"]]


class AgentFactory:
    def __init__(self, settings: Settings | None = None):
        self._s = settings or get_settings()
        self._s.data_dir.mkdir(parents=True, exist_ok=True)
        # shared, expensive objects are created once
        self._chroma = chromadb.PersistentClient(
            path=str(self._s.chroma_dir),
            settings=ChromaSettings(anonymized_telemetry=False),
        )
        self._state = StateStore(self._s.state_db)
        self._llm: LLMClient = GroqLLM(self._s.groq_api_key, self._s.groq_model)
        self._router_llm: LLMClient = GroqLLM(self._s.groq_api_key, self._s.groq_router_model)
        # Phase 6: shared graph store
        self._graph_store = GraphStore(self._s.graph_db)
        self._graph_indexer = GraphIndexer(self._graph_store)

    def build(self, config: RepoConfig) -> BaseAgent:
        repo = GitRepo(config, self._s.repos_dir, self._s.github_token, self._s.max_file_bytes)
        store = ChromaVectorStore(self._chroma, config.name, self._s.embed_batch_size)
        chunker = AstChunker(self._s.chunk_max_chars, self._s.chunk_min_method_chars, self._s.chunk_overlap_lines)
        ingestor = RepoIngestor(repo, store, self._state, chunker, self._graph_indexer)
        retriever = CodeRetriever(store, self._s.top_k, self._s.max_context_chars,
                                  self._s.max_chunks_per_file, self._s.max_unit_chars)
        trace_svc = TraceService(self._graph_store, self._llm)
        return RepoAgent(config, ingestor, retriever, self._llm, self._router_llm, trace_svc)

    def build_registry(self) -> AgentRegistry:
        registry = AgentRegistry()
        for config in load_repo_configs(self._s.repos_file):
            registry.register(self.build(config))
        return registry

    def build_master(self) -> MasterAgent:
        registry = self.build_registry()
        monitor = LogMonitor(
            KubernetesLogSource(self._s.kube_namespace, self._s.kube_context or None,
                                self._s.kube_tail_lines),
            ErrorDetector(self._s.max_error_chars),
            ErrorRouter(self._router_llm),
            registry,
            self._s.log_window_minutes,
            self._s.max_analyses_per_run,
        )
        trace_service = TraceService(self._graph_store, self._llm)
        selector = RepoSelector(registry, self._router_llm, self._graph_store)
        return MasterAgent(registry, QuestionRouter(self._router_llm), self._llm,
                           monitor=monitor, trace=trace_service, selector=selector)
