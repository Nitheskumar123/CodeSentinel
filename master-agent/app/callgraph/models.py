"""
Data models for the call-graph layer (Phase 6).

Facts extracted from Java source files:
  TypeFact  – a class / interface / enum and its supertypes
  SymFact   – a method or constructor symbol (owner, name, params)
  CallFact  – a direct method call (caller → callee)
  HttpFact  – an outbound HTTP call with method + URL template
  RouteFact – an inbound HTTP route (@RequestMapping/@GetMapping/…)
  MsgFact   – a message published/consumed (Kafka topic, queue name…)
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Sym:
    """Fully qualified symbol: 'OwnerClass#methodName'."""
    owner: str
    name: str
    repo: str = ""

    def __str__(self) -> str:
        return f"{self.owner}#{self.name}"

    def __hash__(self) -> int:
        return hash((self.owner, self.name, self.repo))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Sym):
            return NotImplemented
        return self.owner == other.owner and self.name == other.name and self.repo == other.repo


@dataclass
class TypeFact:
    """A type (class/interface/enum) and its direct supertypes."""
    repo: str
    file: str
    name: str                          # simple or qualified class name
    supertypes: list[str] = field(default_factory=list)


@dataclass
class SymFact:
    """A method or constructor symbol defined in a file."""
    repo: str
    file: str
    owner: str                         # class name
    name: str                          # method name
    params: int = 0                    # parameter count (for overload disambiguation)
    line: int = 0


@dataclass
class CallFact:
    """A direct method-call edge: caller → callee."""
    repo: str
    file: str
    caller_owner: str
    caller_name: str
    callee_owner: str                  # may be empty if receiver type is unknown
    callee_name: str
    line: int = 0


@dataclass
class HttpFact:
    """An outbound HTTP call made by this code (RestTemplate, WebClient, Feign…)."""
    repo: str
    file: str
    caller_owner: str
    caller_name: str
    http_method: str                   # GET, POST, PUT, DELETE, …
    url_template: str                  # e.g. "/api/orders/{id}"
    line: int = 0


@dataclass
class RouteFact:
    """An inbound HTTP route declared in a controller."""
    repo: str
    file: str
    owner: str
    name: str                          # handler method name
    http_method: str
    path: str
    line: int = 0


@dataclass
class MsgFact:
    """A message published or consumed (Kafka, RabbitMQ, Spring Events…)."""
    repo: str
    file: str
    owner: str
    method_name: str
    direction: str                     # 'publish' | 'consume'
    topic: str
    line: int = 0


@dataclass
class FileFacts:
    """All facts extracted from a single Java file."""
    path: str
    repo: str
    types: list[TypeFact] = field(default_factory=list)
    symbols: list[SymFact] = field(default_factory=list)
    calls: list[CallFact] = field(default_factory=list)
    http: list[HttpFact] = field(default_factory=list)
    routes: list[RouteFact] = field(default_factory=list)
    messages: list[MsgFact] = field(default_factory=list)
