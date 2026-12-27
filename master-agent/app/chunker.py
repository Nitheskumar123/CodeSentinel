import logging
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from app.models import CodeChunk
from app.text_utils import split_identifier

log = logging.getLogger(__name__)

INDEX_VERSION = 4  # bump when chunking or metadata changes: memory is then rebuilt automatically

try:
    import tree_sitter_java
    from tree_sitter import Language, Parser

    _JAVA = Language(tree_sitter_java.language())
except Exception as exc:  # parser missing: Java falls back to line chunks
    _JAVA = None
    log.warning("tree-sitter-java unavailable (%s): using line-based chunks", exc)

TYPE_NODES = {
    "class_declaration",
    "interface_declaration",
    "enum_declaration",
    "record_declaration",
    "annotation_type_declaration",
}
METHOD_NODES = {"method_declaration", "constructor_declaration", "compact_constructor_declaration"}
_CLASS_DEF = re.compile(r"\b(?:class|interface|enum|record)\s+([A-Z]\w*)")
_METHOD_DEF = re.compile(
    r"^\s*(?:@\w+(?:\([^)]*\))?\s+)*(?:public|protected|private)\s+"
    r"(?:static\s+|final\s+|synchronized\s+|abstract\s+)*[\w<>\[\],.? ]+?\s+(\w+)\s*\(",
    re.M,
)


def _words(name: str) -> str:
    return " ".join(split_identifier(name))


# ---------------------------------------------------------------- line chunker (fallback, non-Java)
class LineChunker:
    def __init__(self, max_chars: int = 1500, overlap_lines: int = 3):
        self._max_chars = max_chars
        self._overlap = overlap_lines

    def chunk(self, path: str, content: str) -> list[CodeChunk]:
        lines = content.splitlines()
        n = len(lines)
        file_name = PurePosixPath(path).name
        chunks: list[CodeChunk] = []
        start = 0
        while start < n:
            size, end = 0, start
            while end < n:
                line_len = len(lines[end]) + 8
                if size + line_len > self._max_chars and end > start:
                    break
                size += line_len
                end += 1
            numbered = "\n".join(f"{i + 1}: {lines[i]}" for i in range(start, end))
            if numbered.strip():
                header = f"// File: {path} (lines {start + 1}-{end})"
                chunks.append(
                    CodeChunk(
                        id=f"{path}::{len(chunks)}",
                        text=f"{header}\n{numbered}",
                        path=path,
                        file_name=file_name,
                        start_line=start + 1,
                        end_line=end,
                    )
                )
            if end >= n:
                break
            start = max(end - self._overlap, start + 1)
        return chunks


# ---------------------------------------------------------------- AST chunker (cAST-style)
@dataclass
class _Atom:
    end: int
    name: str
    kind: str  # preamble | header | method | field | type | piece
    cls: str
    node: Any = None
    start: int = 0
    part: int = 0
    parts: int = 0
    key: str = ""


class AstChunker:
    """One chunk per method. Big methods are split at statement boundaries,
    small members (fields, getters, imports, class header) are merged.
    Chunks are contiguous line ranges that cover the whole file, so no line is ever lost."""

    def __init__(self, max_chars: int = 2000, min_method_chars: int = 400, overlap_lines: int = 3):
        self._max = max_chars
        self._min = min_method_chars
        self._fallback = LineChunker(max_chars, overlap_lines)
        self._parser = Parser(_JAVA) if _JAVA is not None else None
        self._cum: list[int] = []

    # ---- public API
    def chunk(self, path: str, content: str) -> list[CodeChunk]:
        if self._parser is not None and path.endswith(".java"):
            try:
                chunks = self._chunk_java(path, content)
                if chunks:
                    return chunks
            except Exception:
                log.exception("AST chunking failed for %s, using line chunks", path)
        return self._fallback.chunk(path, content)

    def symbol_card(self, path: str, content: str):
        """One small searchable summary per source file (file-level localization)."""
        if not path.endswith((".java", ".kt")):
            return None
        classes = list(dict.fromkeys(_CLASS_DEF.findall(content)))
        methods = list(dict.fromkeys(_METHOD_DEF.findall(content)))
        if not classes:
            return None
        path_words = " ".join(_words(p) for p in PurePosixPath(path).parts[-4:])
        keywords = " ".join(_words(n) for n in classes + methods)
        consts = " ".join(list(dict.fromkeys(re.findall(r"\b[A-Z][A-Z0-9_]{3,}\b", content)))[:60])
        text = (
            f"{path} | classes: {', '.join(classes)} | methods: {', '.join(methods[:80])}\n"
            f"keywords: {path_words} {keywords} {consts}"
        )
        return CodeChunk(
            id=f"{path}::card",
            text=text,
            path=path,
            file_name=PurePosixPath(path).name,
            start_line=0,
            end_line=0,
            kind="card",
        )

    # ---- internals
    @staticmethod
    def _text(node) -> str:
        return node.text.decode("utf-8") if node is not None and node.text else ""

    def _rows(self, s: int, e: int) -> int:
        return self._cum[e + 1] - self._cum[s]

    def _chunk_java(self, path: str, content: str) -> list[CodeChunk]:
        lines = content.split("\n")
        self._cum = [0]
        for line in lines:
            self._cum.append(self._cum[-1] + len(line) + 8)

        root = self._parser.parse(content.encode("utf-8")).root_node
        atoms: list[_Atom] = []
        last_import = None
        for node in root.children:
            if node.type in ("package_declaration", "import_declaration"):
                last_import = node.end_point[0]
            elif node.type in TYPE_NODES:
                if last_import is not None and not atoms:
                    atoms.append(_Atom(last_import, "<imports>", "preamble", ""))
                self._collect(node, "", atoms)

        if not atoms:
            return []

        atoms[-1].end = len(lines) - 1

        # contiguous spans: every atom starts right after the previous one ends
        prev, spans = -1, []
        for a in atoms:
            a.end = max(a.end, prev)
            a.start = prev + 1
            prev = a.end
            if a.start <= a.end:
                spans.append(a)

        # split oversized atoms (methods at statement boundaries, others by lines)
        expanded: list[_Atom] = []
        for a in spans:
            if self._rows(a.start, a.end) <= self._max:
                expanded.append(a)
                continue
            cuts = [a.end]
            if a.kind == "method" and a.node is not None:
                body = a.node.child_by_field_name("body")
                if body is not None:
                    cuts += [
                        c.end_point[0]
                        for c in body.children
                        if c.type not in ("{", "}") and a.start <= c.end_point[0] <= a.end
                    ]
            parts = self._split_span(a.start, a.end, sorted(set(cuts)))
            key = f"{a.name}@{a.start + 1}"
            for i, (s, e) in enumerate(parts, 1):
                expanded.append(
                    _Atom(e, a.name, "piece", a.cls, start=s, part=i, parts=len(parts), key=key)
                )

        # pack: substantial methods stand alone, small members are merged up to max_chars
        chunks: list[CodeChunk] = []
        group: list[_Atom] = []
        gsize = 0
        for a in expanded:
            size = self._rows(a.start, a.end)
            standalone = a.kind in ("method", "piece") and size >= self._min
            if group and (standalone or gsize + size > self._max):
                chunks.append(self._make(path, lines, group, len(chunks)))
                group, gsize = [], 0
            if standalone:
                chunks.append(self._make(path, lines, [a], len(chunks)))
            else:
                group.append(a)
                gsize += size
        if group:
            chunks.append(self._make(path, lines, group, len(chunks)))
        return chunks

    def _collect(self, node, prefix: str, atoms: list[_Atom]) -> None:
        name = self._text(node.child_by_field_name("name")) or "?"
        qual = f"{prefix}.{name}" if prefix else name
        body = node.child_by_field_name("body")
        if body is None:
            atoms.append(_Atom(node.end_point[0], qual, "type", qual))
            return
        atoms.append(_Atom(body.start_point[0], qual, "header", qual))
        members = []
        for child in body.children:
            members.extend(child.children if child.type == "enum_body_declarations" else [child])
        for m in members:
            t = m.type
            if t in TYPE_NODES:
                self._collect(m, qual, atoms)
            elif t in METHOD_NODES:
                mname = self._text(m.child_by_field_name("name")) or "?"
                atoms.append(_Atom(m.end_point[0], f"{qual}.{mname}", "method", qual, node=m))
            elif t == "field_declaration":
                names = [
                    self._text(d.child_by_field_name("name"))
                    for d in m.children
                    if d.type == "variable_declarator"
                ]
                atoms.append(
                    _Atom(m.end_point[0], f"{qual}.{','.join(n for n in names if n) or 'field'}", "field", qual)
                )
            elif t == "enum_constant":
                atoms.append(
                    _Atom(m.end_point[0], f"{qual}.{self._text(m.child_by_field_name('name'))}", "field", qual)
                )
        atoms[-1].end = max(atoms[-1].end, node.end_point[0])  # closing brace

    def _split_span(self, start: int, end: int, cuts: list[int]) -> list[tuple[int, int]]:
        spans, s = [], start
        while s <= end:
            best = None
            for c in cuts:
                if c < s:
                    continue
                if self._rows(s, c) <= self._max:
                    best = c
                else:
                    break
            if best is None:  # no statement boundary fits: cut by lines
                best = s
                while best < end and self._rows(s, best + 1) <= self._max:
                    best += 1
            spans.append((s, best))
            s = best + 1
        return spans

    def _make(self, path: str, lines: list[str], atoms: list[_Atom], index: int) -> CodeChunk:
        s, e = atoms[0].start, atoms[-1].end
        classes = list(dict.fromkeys(a.cls for a in atoms if a.cls))
        names = [
            a.name + (f" (part {a.part}/{a.parts})" if a.kind == "piece" else "")
            for a in atoms
            if a.kind in ("method", "piece", "field")
        ]
        header = [f"// File: {path} (lines {s + 1}-{e + 1})"]
        if classes:
            header.append(f"// Class: {', '.join(classes)}")
        if names:
            header.append(f"// Members: {', '.join(names[:14])}")
        body = "\n".join(f"{i + 1}: {lines[i].rstrip()}" for i in range(s, e + 1))
        piece = next((a for a in atoms if a.kind == "piece"), None)
        return CodeChunk(
            id=f"{path}::{index}",
            text="\n".join(header) + "\n" + body,
            path=path,
            file_name=PurePosixPath(path).name,
            start_line=s + 1,
            end_line=e + 1,
            unit=piece.key if piece else "",
        )