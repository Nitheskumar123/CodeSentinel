"""
Tree-sitter based fact extractor for Java source files.

Extracts:
  - Class/interface/enum hierarchies (TypeFact)
  - Method/constructor declarations (SymFact)
  - Direct method calls (CallFact)
  - Outbound HTTP calls via RestTemplate / WebClient / Feign (HttpFact)
  - Inbound HTTP routes via Spring @*Mapping annotations (RouteFact)
  - Kafka / RabbitMQ message publish/consume (MsgFact)
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from app.callgraph.models import (
    CallFact, FileFacts, HttpFact, MsgFact, RouteFact, SymFact, TypeFact,
)

log = logging.getLogger(__name__)

try:
    import tree_sitter_java
    from tree_sitter import Language, Parser

    _JAVA = Language(tree_sitter_java.language())
    _PARSER = Parser(_JAVA)
except Exception as _e:
    _JAVA = None  # type: ignore[assignment]
    _PARSER = None  # type: ignore[assignment]
    log.warning("tree-sitter-java unavailable for extractor: %s", _e)

# HTTP verbs found in annotation names
_HTTP_VERBS = {"Get", "Post", "Put", "Delete", "Patch", "Request"}
_REST_METHODS = {"getForObject", "getForEntity", "postForObject", "postForEntity",
                 "put", "delete", "exchange", "patchForObject"}
_WEBCLIENT_METHODS = {"get", "post", "put", "delete", "patch", "head", "options"}
_KAFKA_SEND = {"send", "sendDefault"}
_KAFKA_LISTEN = {"KafkaListener"}
_RABBIT_SEND = {"convertAndSend", "convertSendAndReceive"}
_RABBIT_LISTEN = {"RabbitListener"}

_TYPE_NODES = {"class_declaration", "interface_declaration",
               "enum_declaration", "record_declaration"}
_METHOD_NODES = {"method_declaration", "constructor_declaration"}


def _txt(node: Any) -> str:
    if node is None:
        return ""
    if hasattr(node, "text") and node.text is not None:
        return node.text.decode("utf-8", errors="replace")
    return ""


def _child_by_type(node: Any, *types: str) -> Any:
    for ch in node.children:
        if ch.type in types:
            return ch
    return None


def _annotation_name(ann: Any) -> str:
    """Return the bare name of a @Foo or @Foo(...) annotation."""
    for ch in ann.children:
        if ch.type == "identifier":
            return _txt(ch)
    return ""


def _annotation_value(ann: Any, key: str = "value") -> str:
    """Extract a string-literal attribute from an annotation."""
    src = _txt(ann)
    # @GetMapping("/path") or @GetMapping(value="/path") or @GetMapping(path="/path")
    m = re.search(rf'{key}\s*=\s*"([^"]*)"', src)
    if m:
        return m.group(1)
    m = re.search(r'"([^"]*)"', src)  # positional
    if m:
        return m.group(1)
    return ""


def _collect_annotations(node: Any) -> list[Any]:
    anns = []
    for ch in node.children:
        if ch.type == "marker_annotation" or ch.type == "annotation":
            anns.append(ch)
        elif ch.type in {"modifiers"}:
            for m in ch.children:
                if m.type in {"marker_annotation", "annotation"}:
                    anns.append(m)
    return anns


class JavaFactExtractor:
    """Extract structured facts from a single Java source file."""

    def __init__(self, repo: str):
        self._repo = repo

    def extract(self, path: str, source: str) -> FileFacts:
        facts = FileFacts(path=path, repo=self._repo)
        if _PARSER is None:
            return facts
        try:
            tree = _PARSER.parse(source.encode("utf-8"))
            self._visit(tree.root_node, facts, enclosing_class="")
        except Exception:
            log.exception("Extractor failed on %s", path)
        return facts

    # ------------------------------------------------------------------
    def _visit(self, node: Any, facts: FileFacts, enclosing_class: str) -> None:
        for child in node.children:
            if child.type in _TYPE_NODES:
                self._handle_type(child, facts, enclosing_class)
            else:
                self._visit(child, facts, enclosing_class)

    def _handle_type(self, node: Any, facts: FileFacts, prefix: str) -> None:
        name_node = node.child_by_field_name("name")
        cls_name = _txt(name_node) if name_node else "?"
        qualified = f"{prefix}.{cls_name}" if prefix else cls_name

        # supertypes
        supers: list[str] = []
        for ch in node.children:
            if ch.type in {"superclass", "super_interfaces", "extends_interfaces", "implements"}:
                # recurse into type_list or directly pick type_identifier
                for grandchild in ch.children:
                    if grandchild.type == "type_list":
                        for t in grandchild.children:
                            if t.type in {"type_identifier", "generic_type"}:
                                supers.append(_txt(t).split("<")[0])
                    elif grandchild.type in {"type_identifier", "generic_type"}:
                        supers.append(_txt(grandchild).split("<")[0])

        facts.types.append(TypeFact(
            repo=self._repo, file=facts.path,
            name=qualified, supertypes=supers,
        ))

        # body
        body = node.child_by_field_name("body")
        if body is None:
            return
        for member in body.children:
            if member.type in _METHOD_NODES:
                self._handle_method(member, facts, qualified)
            elif member.type in _TYPE_NODES:
                self._handle_type(member, facts, qualified)

    def _handle_method(self, node: Any, facts: FileFacts, owner: str) -> None:
        name_node = node.child_by_field_name("name")
        method_name = _txt(name_node) if name_node else "?"
        line = node.start_point[0] + 1

        # param count
        params_node = node.child_by_field_name("parameters")
        param_count = 0
        if params_node:
            param_count = sum(1 for c in params_node.children
                              if c.type in {"formal_parameter", "spread_parameter"})

        facts.symbols.append(SymFact(
            repo=self._repo, file=facts.path,
            owner=owner, name=method_name, params=param_count, line=line,
        ))

        # annotations on this method → routes & message listeners
        anns = _collect_annotations(node)
        self._handle_route_annotations(anns, facts, owner, method_name, line)
        self._handle_message_annotations(anns, facts, owner, method_name, line)

        # body → calls, outbound http, kafka/rabbit sends
        body = node.child_by_field_name("body")
        if body is not None:
            self._scan_body(body, facts, owner, method_name)

    def _handle_route_annotations(self, anns: list, facts: FileFacts,
                                   owner: str, method_name: str, line: int) -> None:
        for ann in anns:
            aname = _annotation_name(ann)
            verb = ""
            if aname == "RequestMapping":
                src = _txt(ann)
                m = re.search(r'method\s*=\s*RequestMethod\.(\w+)', src)
                verb = m.group(1) if m else "ANY"
            elif aname.endswith("Mapping"):
                for v in _HTTP_VERBS:
                    if aname.startswith(v):
                        verb = v.upper() if v != "Request" else "ANY"
                        break
            if not verb:
                continue
            path_val = _annotation_value(ann, "path") or _annotation_value(ann, "value")
            facts.routes.append(RouteFact(
                repo=self._repo, file=facts.path,
                owner=owner, name=method_name,
                http_method=verb, path=path_val, line=line,
            ))

    def _handle_message_annotations(self, anns: list, facts: FileFacts,
                                     owner: str, method_name: str, line: int) -> None:
        for ann in anns:
            aname = _annotation_name(ann)
            if aname in _KAFKA_LISTEN:
                topic = _annotation_value(ann, "topics") or _annotation_value(ann, "value")
                facts.messages.append(MsgFact(
                    repo=self._repo, file=facts.path, owner=owner,
                    method_name=method_name, direction="consume",
                    topic=topic, line=line,
                ))
            elif aname in _RABBIT_LISTEN:
                queue = _annotation_value(ann, "queues") or _annotation_value(ann, "value")
                facts.messages.append(MsgFact(
                    repo=self._repo, file=facts.path, owner=owner,
                    method_name=method_name, direction="consume",
                    topic=queue, line=line,
                ))

    def _scan_body(self, node: Any, facts: FileFacts,
                   caller_owner: str, caller_name: str) -> None:
        """Recursively walk a method body collecting call expressions."""
        # Pre-collect local String url = "/path" assignments so variable-based
        # HTTP calls like restTemplate.postForEntity(url, ...) can be resolved.
        url_vars = self._collect_url_vars(node)
        for child in node.children:
            if child.type == "method_invocation":
                self._handle_call(child, facts, caller_owner, caller_name, url_vars)
            self._scan_body_inner(child, facts, caller_owner, caller_name, url_vars)

    def _scan_body_inner(self, node: Any, facts: FileFacts,
                         caller_owner: str, caller_name: str,
                         url_vars: dict[str, str]) -> None:
        for child in node.children:
            if child.type == "method_invocation":
                self._handle_call(child, facts, caller_owner, caller_name, url_vars)
            self._scan_body_inner(child, facts, caller_owner, caller_name, url_vars)

    @staticmethod
    def _collect_url_vars(body_node: Any) -> dict[str, str]:
        """Walk the body AST looking for: String varName = "/some/path"; assignments."""
        import re
        url_vars: dict[str, str] = {}
        src = _txt(body_node)
        # Match: String <var> = "/path...";
        for m in re.finditer(r'String\s+(\w+)\s*=\s*"(/[^"]+)"', src):
            url_vars[m.group(1)] = m.group(2)
        return url_vars

    def _handle_call(self, node: Any, facts: FileFacts,
                     caller_owner: str, caller_name: str,
                     url_vars: dict[str, str] | None = None) -> None:
        line = node.start_point[0] + 1
        name_node = node.child_by_field_name("name")
        callee_name = _txt(name_node) if name_node else "?"
        obj_node = node.child_by_field_name("object")
        callee_owner = _txt(obj_node).split(".")[0] if obj_node else ""

        facts.calls.append(CallFact(
            repo=self._repo, file=facts.path,
            caller_owner=caller_owner, caller_name=caller_name,
            callee_owner=callee_owner, callee_name=callee_name, line=line,
        ))

        # outbound HTTP detection
        if callee_name in _REST_METHODS or "restTemplate" in callee_owner.lower():
            url_arg = self._first_string_arg(node)
            # If the first arg is a variable name, try to resolve it from url_vars
            if not url_arg and url_vars:
                args_node = node.child_by_field_name("arguments")
                if args_node:
                    for ch in args_node.children:
                        t = _txt(ch).strip()
                        if t and t[0].islower() and t in url_vars:
                            url_arg = url_vars[t]
                            break
            if url_arg or callee_name in _REST_METHODS:
                verb = self._infer_http_verb_rest(callee_name)
                facts.http.append(HttpFact(
                    repo=self._repo, file=facts.path,
                    caller_owner=caller_owner, caller_name=caller_name,
                    http_method=verb, url_template=url_arg or "?", line=line,
                ))

        # WebClient
        if callee_name in _WEBCLIENT_METHODS and "webClient" in callee_owner.lower():
            verb = callee_name.upper()
            url_arg = self._first_string_arg(node)
            facts.http.append(HttpFact(
                repo=self._repo, file=facts.path,
                caller_owner=caller_owner, caller_name=caller_name,
                http_method=verb, url_template=url_arg or "?", line=line,
            ))

        # Kafka sends
        if callee_name in _KAFKA_SEND:
            topic = self._first_string_arg(node)
            if topic:
                facts.messages.append(MsgFact(
                    repo=self._repo, file=facts.path,
                    owner=caller_owner, method_name=caller_name,
                    direction="publish", topic=topic, line=line,
                ))

        # RabbitMQ sends
        if callee_name in _RABBIT_SEND:
            exchange_or_queue = self._first_string_arg(node)
            if exchange_or_queue:
                facts.messages.append(MsgFact(
                    repo=self._repo, file=facts.path,
                    owner=caller_owner, method_name=caller_name,
                    direction="publish", topic=exchange_or_queue, line=line,
                ))

    @staticmethod
    def _first_string_arg(node: Any) -> str:
        args_node = node.child_by_field_name("arguments")
        if args_node is None:
            return ""
        for ch in args_node.children:
            t = _txt(ch)
            if t.startswith('"') and t.endswith('"'):
                return t[1:-1]
        return ""

    @staticmethod
    def _infer_http_verb_rest(method_name: str) -> str:
        m = method_name.lower()
        if m.startswith("get"):
            return "GET"
        if m.startswith("post"):
            return "POST"
        if m.startswith("put"):
            return "PUT"
        if m.startswith("delete"):
            return "DELETE"
        if m.startswith("patch"):
            return "PATCH"
        return "HTTP"
