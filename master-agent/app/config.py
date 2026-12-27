from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="ignore")

    # Secrets / LLM
    groq_api_key: str
    groq_model: str = "openai/gpt-oss-120b"             # powerful model for Q&A and synthesis
    groq_router_model: str = "openai/gpt-oss-20b"       # small, fast model for routing only
    github_token: str = ""

    # Paths
    data_dir: Path = BASE_DIR / "data"
    repos_file: Path = BASE_DIR / "repos.yaml"

    # Chunking and retrieval tuning
    chunk_max_chars: int = 2000
    chunk_min_method_chars: int = 400
    chunk_overlap_lines: int = 3
    top_k: int = 8
    max_context_chars: int = 16000
    max_chunks_per_file: int = 6
    max_unit_chars: int = 9000      # a split method is returned whole up to this size
    max_file_bytes: int = 200_000
    embed_batch_size: int = 64

    # Kubernetes monitoring
    kube_namespace: str = "codesentinel"
    kube_context: str = ""              # empty = current kubectl context
    kube_tail_lines: int = 5000         # safety cap per container
    log_window_minutes: int = 10
    monitor_interval_seconds: int = 120 # 2-minute cron job interval
    max_analyses_per_run: int = 5       # Groq budget per scan
    max_error_chars: int = 3000         # per error sent to an agent

    # Call-graph tracing (Phase 6)
    trace_max_depth: int = 15
    trace_max_nodes: int = 300

    @property
    def repos_dir(self) -> Path:
        return self.data_dir / "repos"

    @property
    def chroma_dir(self) -> Path:
        return self.data_dir / "chroma"

    @property
    def state_db(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def graph_db(self) -> Path:
        return self.data_dir / "graph.db"


@lru_cache
def get_settings() -> Settings:
    return Settings()