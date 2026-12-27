"""
Backward BFS tracer – finds every caller of a target method across ALL repos.

Resolution order:
1. Direct calls   (g_calls where callee_name = target and callee_owner matches)
2. Interface/abstract dispatch: if callee_owner is an interface, expand to
   all known implementors and trace those too.
3. HTTP cross-service links: if a caller makes an outbound HTTP call that
   matches an inbound route of the target method, add that link.
4. Message links: publish → consume edges via matching topic names.

The tracer returns a TraceTree whose nodes are TraceNode objects.
"""
from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field

from app.callgraph.store import GraphStore

log = logging.getLogger(__name__)

_MAX_DEPTH = 15
_MAX_NODES = 300


@dataclass
class TraceNode:
    repo: str
    owner: str
    method: str
    file: str = ""
    line: int = 0
    link_type: str = "call"         # 'call' | 'http' | 'message' | 'root'
    depth: int = 0
    children: list["TraceNode"] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.repo}::{self.owner}#{self.method}"


@dataclass
class TraceTree:
    root: TraceNode
    truncated: bool = False
    total_nodes: int = 0


class Tracer:
    def __init__(self, store: GraphStore):
        self._store = store

    # ------------------------------------------------------------------  public
    def trace(self, target_owner: str, target_method: str,
              repo_hint: str = "") -> TraceTree:
        """Return the full backward call tree for target_owner#target_method."""
        root = TraceNode(
            repo=repo_hint, owner=target_owner, method=target_method,
            link_type="root", depth=0,
        )
        # BFS
        visited: set[str] = {root.key}
        queue: deque[TraceNode] = deque([root])
        total = 1
        truncated = False

        while queue:
            node = queue.popleft()
            if node.depth >= _MAX_DEPTH:
                truncated = True
                continue
            if total >= _MAX_NODES:
                truncated = True
                break

            callers = self._find_callers(node.owner, node.method, node.repo)
            for c in callers:
                child = TraceNode(
                    repo=c["repo"], owner=c["owner"], method=c["method"],
                    file=c.get("file", ""), line=c.get("line", 0),
                    link_type=c.get("link_type", "call"),
                    depth=node.depth + 1,
                )
                if child.key not in visited:
                    visited.add(child.key)
                    node.children.append(child)
                    queue.append(child)
                    total += 1

        return TraceTree(root=root, truncated=truncated, total_nodes=total)

    # ------------------------------------------------------------------  private
    def _find_callers(self, owner: str, method: str, repo: str) -> list[dict]:
        results: list[dict] = []
        seen: set[tuple] = set()

        # 1) Direct call edges
        for row in self._store.callers_of(method, owner):
            k = (row["repo"], row["caller_owner"], row["caller_name"])
            if k not in seen:
                seen.add(k)
                results.append({"repo": row["repo"], "owner": row["caller_owner"],
                                 "method": row["caller_name"],
                                 "file": row["file"], "line": row["line"],
                                 "link_type": "call"})

        # Also match untyped callee_owner (stored as '')
        for row in self._store.callers_of(method, ""):
            k = (row["repo"], row["caller_owner"], row["caller_name"])
            if k not in seen:
                seen.add(k)
                results.append({"repo": row["repo"], "owner": row["caller_owner"],
                                 "method": row["caller_name"],
                                 "file": row["file"], "line": row["line"],
                                 "link_type": "call"})

        # 2) Interface / supertype dispatch
        for sub in self._store.subtypes_of(owner):
            for row in self._store.callers_of(method, sub["name"]):
                k = (row["repo"], row["caller_owner"], row["caller_name"])
                if k not in seen:
                    seen.add(k)
                    results.append({"repo": row["repo"], "owner": row["caller_owner"],
                                     "method": row["caller_name"],
                                     "file": row["file"], "line": row["line"],
                                     "link_type": "call"})

        # 3) HTTP cross-service links
        # Find all routes declared by this method
        for rt in self._store.routes(repo):
            if rt["owner"] == owner and rt["name"] == method:
                # Find any HTTP caller in any repo that calls this path/verb
                for hc in self._store.http_calls():
                    if (hc["http_method"] == rt["http_method"] and
                            self._path_match(hc["url_template"], rt["path"])):
                        k = (hc["repo"], hc["caller_owner"], hc["caller_name"])
                        if k not in seen:
                            seen.add(k)
                            results.append({
                                "repo": hc["repo"], "owner": hc["caller_owner"],
                                "method": hc["caller_name"],
                                "file": hc["file"], "line": hc["line"],
                                "link_type": "http",
                            })

        # 4) Message links  (publish → method that consumes same topic)
        for msg in self._store.messages(direction="consume"):
            if msg["owner"] == owner and msg["method_name"] == method:
                for pub in self._store.messages(direction="publish"):
                    if pub["topic"] == msg["topic"]:
                        k = (pub["repo"], pub["owner"], pub["method_name"])
                        if k not in seen:
                            seen.add(k)
                            results.append({
                                "repo": pub["repo"], "owner": pub["owner"],
                                "method": pub["method_name"],
                                "file": pub["file"], "line": pub["line"],
                                "link_type": "message",
                            })

        return results

    @staticmethod
    def _path_match(called_url: str, route_path: str) -> bool:
        """Rough match: strip path variables and compare suffixes."""
        def norm(p: str) -> str:
            p = p.split("?")[0].rstrip("/")
            p = re.sub(r"\{[^}]+\}", "{}", p) if "{" in p else p
            return p.lower()

        import re
        nc = norm(called_url)
        nr = norm(route_path)
        return nc == nr or nc.endswith(nr) or nr.endswith(nc)


def norm_route(p: str) -> str:
    import re
    p = p.split('?')[0].rstrip('/')
    p = re.sub(r'\{[^}]+\}', '{}', p) if '{' in p else p
    return p.lower()


def route_match(q: str, rn: str) -> bool:
    if q == rn or q.endswith(rn) or rn.endswith(q):
        return True
    qs = q.strip("/").split("/")
    rs = rn.strip("/").split("/")
    if len(qs) == len(rs) and all(a == b or "{}" in a or "{}" in b for a, b in zip(qs, rs)):
        return True
    return False
