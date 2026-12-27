from dataclasses import dataclass, field
from typing import Optional

from pydantic import BaseModel


@dataclass(frozen=True)
class RepoConfig:
    name: str
    url: str
    branch: str = "main"
    description: str = ""


@dataclass
class CodeChunk:
    id: str
    text: str
    path: str
    file_name: str
    start_line: int
    end_line: int
    kind: str = "code"      # "code" or "card"
    unit: str = ""          # set only for pieces of a split method; used to fetch the whole method


@dataclass
class RetrievedChunk:
    id: str
    text: str
    path: str
    file_name: str
    start_line: int
    end_line: int
    distance: float = 0.0
    unit: str = ""
    score: float = 0.0


@dataclass
class SyncResult:
    repo: str
    commit: str
    full_ingest: bool
    added: int
    modified: int
    removed: int
    unchanged: int
    chunks_written: int


class ErrorAnalysis(BaseModel):
    repo: str = ""
    file: str = ""
    line: Optional[int] = None
    root_cause: str = ""
    suggested_fix: str = ""
    code_before: str = ""
    code_after: str = ""
    confidence: str = "low"


@dataclass
class RouteDecision:
    repos: list[str]
    reason: str
    method: str            # "name-match" | "llm" | "fallback-all" | "none"


@dataclass
class AgentReply:
    repo: str
    answer: str = ""
    error: str = ""


@dataclass
class ChatResponse:
    answer: str
    route: RouteDecision
    replies: list[AgentReply]


@dataclass
class RefreshOutcome:
    repo: str
    status: str            # "unchanged" | "updated" | "failed"
    result: Optional[SyncResult] = None
    error: str = ""


@dataclass
class PodLogs:
    pod: str
    container: str
    repo_label: str
    image: str
    text: str


@dataclass
class DetectedError:
    pod: str
    container: str
    repo_label: str
    image: str
    last_seen: str
    exception: str
    message: str
    top_frame: str              # first frame in YOUR code, e.g. com.x.OrderService.calculateTotal
    classes: list[str]          # simple class names from your frames, used for routing
    fingerprint: str
    text: str                   # compacted error text sent to the sub agent
    count: int = 1
    pods: list[str] = field(default_factory=list)


@dataclass
class ErrorReport:
    error: DetectedError
    repo: str = ""
    route_method: str = ""      # "pod-label" | "code-evidence" | "llm" | "unresolved"
    analysis: Optional[ErrorAnalysis] = None
    memory_commit: str = ""
    failure: str = ""


@dataclass
class RepoSignals:
    """Local evidence that a repo relates to a question (used by the selector)."""
    idents: set = field(default_factory=set)    # classes/methods named in the question that exist in this repo
    tokens: set = field(default_factory=set)    # question terms found in this repo's vocabulary
    sim: float = 0.0                            # mean cosine similarity of the 3 closest chunks
