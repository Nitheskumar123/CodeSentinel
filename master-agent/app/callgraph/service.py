"""
TraceService – orchestrates intent parsing, graph lookup, and rendering (Phase 6).
"""
from __future__ import annotations

import logging
import re
from typing import Any

from app.callgraph.render import render_markdown, render_mermaid
from app.callgraph.store import GraphStore
from app.callgraph.tracer import Tracer
from app.llm import LLMClient

log = logging.getLogger(__name__)

_SYSTEM = """You are a call-graph analyst for a microservice codebase.
Given a natural-language question, extract:
  owner: the Java class name (or empty string if unknown)
  method: the method name
  repo: the repo/service name (or empty string if unknown)

Reply ONLY with a JSON object, no prose.
Example:  {"owner": "OrderService", "method": "createOrder", "repo": "order-service"}
"""

# Patterns to extract code symbols from free-text text (answers and questions)
_QUALIFIED_PAT = re.compile(r'\b([A-Z]\w+)[#.]([a-z]\w+)\b')   # ClassName#method
_METHOD_PAT    = re.compile(r'`([a-z][A-Za-z0-9_]+)\(\)`')         # `methodName()`
_ROUTE_PAT     = re.compile(r'`?(GET|POST|PUT|DELETE|PATCH)\s+(/[\w/{}\-.]+)`?', re.I)
# Additional patterns used when scanning a user QUESTION
_Q_WORD_PAT    = re.compile(r'\b([a-z][A-Za-z0-9_]{3,})\b')         # plain camelCase words
_MAX_SYMBOLS   = 6   # cap to keep the section concise
_MAX_Q_SYMS    = 8   # slightly higher cap when scanning questions


class TraceService:
    def __init__(self, store: GraphStore, llm: LLMClient):
        self._store = store
        self._tracer = Tracer(store)
        self._llm = llm

    # ------------------------------------------------------------------
    def trace_question(self, question: str, fmt: str = "markdown") -> str:
        """Parse a NL question, run backward BFS, return formatted result."""
        owner, method, repo = self._parse_intent(question)
        if not method:
            return "Could not determine which method to trace from your question."

        if not owner:
            syms = self._store.symbols(method, repo)
            if syms:
                owner = syms[0]["owner"]
                if not repo:
                    repo = syms[0]["repo"]
            else:
                return f"Method {method!r} not found in the graph. Run 'python cli.py reindex' first."

        tree = self._tracer.trace(owner, method, repo)
        if fmt == "mermaid":
            return render_mermaid(tree)
        return render_markdown(tree)

    def trace_direct(self, owner: str, method: str,
                     repo: str = "", fmt: str = "markdown") -> str:
        """Direct trace without LLM intent parsing."""
        if not owner:
            syms = self._store.symbols(method, repo)
            if syms:
                owner = syms[0]["owner"]
                if not repo:
                    repo = syms[0]["repo"]
            else:
                return f"Method {method!r} not found in call graph."
        tree = self._tracer.trace(owner, method, repo)
        if fmt == "mermaid":
            return render_mermaid(tree)
        return render_markdown(tree)

    def graph_overview(self) -> str:
        stats = self._store.stats()
        lines = ["## Call-Graph Overview", ""]
        lines.append("| Fact table | Count |")
        lines.append("|------------|-------|")
        for k, v in stats.items():
            lines.append(f"| {k} | {v} |")
        lines.append("")

        routes = self._store.routes()
        if routes:
            lines.append("### Inbound HTTP Routes")
            for r in routes:
                lines.append(f"- {r['http_method']} {r['path']} -> "
                              f"{r['owner']}#{r['name']} [{r['repo']}]")
            lines.append("")

        hcalls = self._store.http_calls()
        if hcalls:
            lines.append("### Outbound HTTP Calls")
            for h in hcalls:
                lines.append(f"- {h['http_method']} {h['url_template']} <- "
                              f"{h['caller_owner']}#{h['caller_name']} [{h['repo']}]")
            lines.append("")

        msgs = self._store.messages()
        if msgs:
            lines.append("### Messages (Kafka / RabbitMQ)")
            for m in msgs:
                arrow = "publishes to" if m["direction"] == "publish" else "consumes from"
                lines.append(f"- {m['owner']}#{m['method_name']} [{m['repo']}] "
                              f"{arrow} topic {m['topic']}")

        return "\n".join(lines)

    # ------------------------------------------------------------------  context for LLM
    def graph_context_for_question(self, question: str, repo: str = "") -> str:
        """Return a compact call-graph context block to inject into the LLM prompt.

        Scans the question for:
          - ClassName#method / ClassName.method
          - plain camelCase method-like words matched against the symbol DB
          - HTTP verb + path

        For each hit, emits caller/callee/route/message facts so the LLM can
        reason about call relationships while answering the question.

        Returns an empty string if no graph facts are found (safe to append blindly).
        """
        sections: list[str] = []
        seen_keys: set[str] = set()

        def _add(sym_lines: list[str], key: str) -> None:
            if key not in seen_keys and sym_lines:
                seen_keys.add(key)
                sections.extend(sym_lines)

        # 1) Qualified: ClassName#method or ClassName.method
        for m in _QUALIFIED_PAT.finditer(question):
            if len(seen_keys) >= _MAX_Q_SYMS:
                break
            owner, method = m.group(1), m.group(2)
            _add(self._sym_block(owner, method, repo), f"{owner}#{method}")

        # 2) Plain words that are known method names in the graph
        for m in _Q_WORD_PAT.finditer(question):
            if len(seen_keys) >= _MAX_Q_SYMS:
                break
            word = m.group(1)
            syms = self._store.symbols(word, repo)
            for s in syms[:1]:
                _add(self._sym_block(s["owner"], word, s["repo"]),
                     f"{s['owner']}#{word}")

        # 3) HTTP routes mentioned in the question
        for m in _ROUTE_PAT.finditer(question):
            if len(seen_keys) >= _MAX_Q_SYMS:
                break
            verb, path = m.group(1).upper(), m.group(2)
            _add(self._route_block(verb, path), f"ROUTE:{verb}:{path}")

        if not sections:
            return ""

        header = "\n=== Call-Graph Relationships (from static analysis) ===\n"
        footer = "\n=== end of call-graph context ===\n"
        return header + "\n".join(sections) + footer

    # ------------------------------------------------------------------  auto-enrich (post-answer)
    def enrich_answer(self, answer: str) -> str:
        """Scan an LLM answer for code symbols and append call-graph relationships.

        Recognises:
          - ClassName#method / ClassName.method  (e.g. OrderService#createOrder)
          - methodName()  (backtick-wrapped method calls)
          - HTTP verbs + paths  (e.g.  POST /orders)

        For each symbol found in the graph, appends a compact 'Code Relationships'
        block showing callers, callees, HTTP routes, outbound calls, and messages.
        No extra LLM call is made.
        """
        sections: list[str] = []
        seen_keys: set[str] = set()

        def _add(sym_lines: list[str], key: str) -> None:
            if key not in seen_keys and sym_lines:
                seen_keys.add(key)
                sections.extend(sym_lines)

        # 1) Qualified: ClassName#method or ClassName.method
        for m in _QUALIFIED_PAT.finditer(answer):
            if len(seen_keys) >= _MAX_SYMBOLS:
                break
            owner, method = m.group(1), m.group(2)
            _add(self._sym_block(owner, method), f"{owner}#{method}")

        # 2) Backtick methods: methodName()
        for m in _METHOD_PAT.finditer(answer):
            if len(seen_keys) >= _MAX_SYMBOLS:
                break
            method = m.group(1)
            syms = self._store.symbols(method)
            for s in syms[:1]:
                _add(self._sym_block(s["owner"], method, s["repo"]),
                     f"{s['owner']}#{method}")

        # 3) HTTP routes: GET /path or POST /path
        for m in _ROUTE_PAT.finditer(answer):
            if len(seen_keys) >= _MAX_SYMBOLS:
                break
            verb, path = m.group(1).upper(), m.group(2)
            _add(self._route_block(verb, path), f"ROUTE:{verb}:{path}")

        if not sections:
            return answer

        header = "\n\n---\n### Code Relationships\n"
        return answer + header + "\n".join(sections)

    # ------------------------------------------------------------------  helpers
    def _sym_block(self, owner: str, method: str, repo: str = "") -> list[str]:
        """Build relationship lines for a single owner#method symbol."""
        lines: list[str] = []
        tag = f"{owner}#{method}" + (f" [{repo}]" if repo else "")

        callers   = self._store.callers_of(method, owner)
        if not callers:
            callers = self._store.callers_of(method, "")   # untyped fallback

        callees   = self._store.callees_of(owner, method, repo)
        route_rows = [r for r in self._store.routes(repo)
                      if r["owner"] == owner and r["name"] == method]
        hcall_rows = [h for h in self._store.http_calls(repo)
                      if h["caller_owner"] == owner and h["caller_name"] == method]
        msg_rows   = [msg for msg in self._store.messages(repo)
                      if msg["owner"] == owner and msg["method_name"] == method]

        if not (callers or callees or route_rows or hcall_rows or msg_rows):
            return []

        lines.append(f"\n**{tag}**")

        if route_rows:
            for r in route_rows:
                lines.append(f"  - Exposes: {r['http_method']} {r['path']}")

        if callers:
            shown = callers[:5]
            extra = len(callers) - len(shown)
            caller_strs = [
                f"{c['caller_owner']}#{c['caller_name']}"
                + (f" [{c['repo']}]" if c.get("repo") else "")
                for c in shown
            ]
            suffix = f" (+{extra} more)" if extra else ""
            lines.append(f"  - Called by: {', '.join(caller_strs)}{suffix}")

        if callees:
            shown = callees[:5]
            extra = len(callees) - len(shown)
            callee_strs = [
                f"{c['callee_owner']}#{c['callee_name']}"
                if c.get("callee_owner") else f"{c['callee_name']}()"
                for c in shown
            ]
            suffix = f" (+{extra} more)" if extra else ""
            lines.append(f"  - Calls: {', '.join(callee_strs)}{suffix}")

        if hcall_rows:
            for h in hcall_rows[:3]:
                lines.append(f"  - HTTP out: {h['http_method']} {h['url_template']}")

        if msg_rows:
            for msg in msg_rows:
                arrow = "publishes ->" if msg["direction"] == "publish" else "consumes <-"
                lines.append(f"  - Message: {arrow} topic {msg['topic']}")

        return lines

    def _route_block(self, verb: str, path: str) -> list[str]:
        """Build relationship lines for an HTTP route mentioned in the answer."""
        lines: list[str] = []
        matched = [r for r in self._store.routes()
                   if r["http_method"].upper() == verb
                   and self._path_similar(r["path"], path)]
        if not matched:
            return []
        for r in matched[:3]:
            handler = f"{r['owner']}#{r['name']}"
            lines.append(f"\n**{verb} {r['path']}** -> handled by {handler} [{r['repo']}]")
            callers = self._store.callers_of(r["name"], r["owner"])
            if callers:
                shown = callers[:4]
                caller_strs = [f"{c['caller_owner']}#{c['caller_name']}" for c in shown]
                lines.append(f"  - Called by: {', '.join(caller_strs)}")
            http_senders = [
                h for h in self._store.http_calls()
                if h["http_method"].upper() == verb
                and self._path_similar(h["url_template"], path)
            ]
            if http_senders:
                shown = http_senders[:4]
                sender_strs = [f"{h['caller_owner']}#{h['caller_name']} [{h['repo']}]"
                               for h in shown]
                lines.append(f"  - HTTP callers: {', '.join(sender_strs)}")
        return lines

    @staticmethod
    def _path_similar(a: str, b: str) -> bool:
        def norm(p: str) -> str:
            return re.sub(r'\{[^}]+\}', '{}', p.lower().rstrip('/'))
        na, nb = norm(a), norm(b)
        return na == nb or na.endswith(nb) or nb.endswith(na)

    # ------------------------------------------------------------------
    def _parse_intent(self, question: str) -> tuple[str, str, str]:
        """Use LLM to extract owner/method/repo from a NL question."""
        try:
            raw = self._llm.complete(_SYSTEM, question)
            m = re.search(r'\{.*?\}', raw, re.S)
            if m:
                import json
                d = json.loads(m.group())
                return d.get("owner", ""), d.get("method", ""), d.get("repo", "")
        except Exception:
            log.exception("Intent parse failed for: %s", question)
        pat = re.search(r'(\w+)[#.](\w+)\s*\(', question)
        if pat:
            return pat.group(1), pat.group(2), ""
        return "", "", ""
