import re
from collections import Counter, OrderedDict
from pathlib import PurePosixPath

from app.models import RepoSignals, RetrievedChunk
from app.stack_trace import Frame, parse_stack_trace
from app.text_utils import query_tokens, split_identifier
from app.vector_store import VectorStore

_CAMEL_RE = re.compile(r"\b[a-z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b")
_PASCAL_RE = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b")
_CAP_WORD_RE = re.compile(r"\b[A-Z][a-zA-Z0-9]{2,}\b")
_MEMBERS_RE = re.compile(r"^// Members: (.*)$", re.M)
_CALL_RE = re.compile(r"\.([a-z]\w{3,})\(")
_TYPE_RE = re.compile(r"\b([A-Z][A-Za-z0-9]{2,})\b")
_GENERIC = {"service", "type", "impl", "repository", "controller", "dto", "model", "entity", "config"}

RRF_K = 60
W_DEFINITION, W_NAMED_FILE, W_EXACT, W_BM25, W_VECTOR, W_FILE_PRIOR = 3.0, 1.5, 1.0, 1.0, 1.0, 1.0


class CodeRetriever:
    def __init__(
        self,
        store: VectorStore,
        top_k: int = 8,
        max_context_chars: int = 24000,
        max_chunks_per_file: int = 6,
        max_unit_chars: int = 9000,
    ):
        self._store = store
        self._top_k = top_k
        self._max_chars = max_context_chars
        self._per_file = max_chunks_per_file
        self._max_unit = max_unit_chars
        self._sym_cache = None
        self._ri = None

    # ---------------- symbol index (built from the file cards) ----------------
    def _symbols(self):
        n = self._store.count()
        if self._sym_cache and self._sym_cache[0] == n:
            return self._sym_cache[1], self._sym_cache[2]
        classes: dict[str, str] = {}
        methods: dict[str, list[str]] = {}
        for card in self._store.get_cards():
            parts = card.text.split("\n", 1)[0].split(" | ")
            if len(parts) < 3:
                continue
            for cls in parts[1].removeprefix("classes: ").split(", "):
                if cls.strip():
                    classes.setdefault(cls.strip(), card.path)
            for m in parts[2].removeprefix("methods: ").split(", "):
                if m.strip():
                    methods.setdefault(m.strip(), []).append(card.path)
        self._sym_cache = (n, classes, methods)
        return classes, methods

    def compact_map(self, max_chars: int = 12000) -> str:
        """Every file as 'ClassName: method, method...' (the old map stopped after ~10 files)."""
        lines, used = [], 0
        for card in self._store.get_cards():
            parts = card.text.split("\n", 1)[0].split(" | ")
            if len(parts) < 3:
                continue
            methods = parts[2].removeprefix("methods: ").split(", ")[:12]
            line = f"{PurePosixPath(card.path).stem}: {', '.join(methods)}"
            if used + len(line) > max_chars:
                break
            lines.append(line)
            used += len(line)
        return "\n".join(lines)

    @staticmethod
    def _overlap(name: str, qtok: set[str]) -> int:
        parts = [p for p in split_identifier(name) if len(p) > 3 and p not in _GENERIC]
        return sum(any(q.startswith(p[:5]) for q in qtok) for p in parts)

    # ---------------- follow the footnotes ----------------
    def dependencies(self, chunks: list[RetrievedChunk], question: str,
                     max_files: int = 4, small_chars: int = 4500) -> list[RetrievedChunk]:
        """Load small types (enums, DTOs) that the retrieved code references but we did not fetch."""
        have = {c.path for c in chunks}
        classes, _ = self._symbols()
        qtok = set(query_tokens(question))
        text = "\n".join(c.text for c in chunks)
        freq = Counter(t for t in _TYPE_RE.findall(text) if t in classes and classes[t] not in have)
        overlapping = [t for t in freq if self._overlap(t, qtok) > 0]
        targets = sorted(overlapping, key=lambda t: (-self._overlap(t, qtok), -freq[t]))[:max_files]
        if not targets:
            targets = sorted(freq, key=lambda t: -freq[t])[:2]
        out, picked = [], set()
        for name in targets:
            path = classes[name]
            if path in picked:
                continue
            files = [c for c in self._store.get_by_file_names([PurePosixPath(path).name]) if c.path == path]
            size = sum(len(c.text) for c in files)
            limit = small_chars if self._overlap(name, qtok) else 1800   # unrelated types must be tiny
            if files and size <= limit:
                out.extend(files)
                picked.add(path)
            if len(picked) >= max_files:
                break
        return out

    def candidates(self, chunks: list[RetrievedChunk], limit: int = 25) -> list[str]:
        """Classes and Class.method names referenced by the retrieved code but not loaded yet."""
        have = {c.path for c in chunks}
        classes, methods = self._symbols()
        text = "\n".join(c.text for c in chunks)
        out = [t for t in dict.fromkeys(_TYPE_RE.findall(text)) if t in classes and classes[t] not in have]
        for m in dict.fromkeys(_CALL_RE.findall(text)):
            paths = [p for p in methods.get(m, []) if p not in have]
            if 0 < len(paths) <= 2:          # skip ubiquitous names like save/get
                out.extend(f"{PurePosixPath(p).stem}.{m}" for p in paths)
        return list(dict.fromkeys(out))[:limit]

    # ---------------- signals ----------------
    @staticmethod
    def _identifiers(text: str) -> list[str]:
        return list(dict.fromkeys(_CAMEL_RE.findall(text) + _PASCAL_RE.findall(text)))

    @staticmethod
    def _defines(chunk: RetrievedChunk, names: list[str]) -> bool:
        m = _MEMBERS_RE.search(chunk.text)
        members = m.group(1) if m else ""
        return any(re.search(rf"\.{re.escape(n)}(?![A-Za-z0-9_])", members) for n in names)

    def probe(self, question: str) -> float:
        """Cheap local evidence (0..1) that this repo relates to the question (used by the routers)."""
        ids = self._identifiers(question)
        classes = list(dict.fromkeys(_CAP_WORD_RE.findall(question)))
        if classes and self._store.get_by_file_names([f"{c}.java" for c in classes]):
            return 1.0
        if ids and self._store.get_by_keywords(ids, 1):
            return 0.95
        hits = self._store.search(question, 1)
        return max(0.0, 1.0 - hits[0].distance) if hits else 0.0

    def repo_map(self, max_chars: int = 3000) -> str:
        lines, used = [], 0
        for card in self._store.get_cards():
            line = card.text.split("\n", 1)[0]
            if used + len(line) > max_chars:
                break
            lines.append(line)
            used += len(line)
        return "\n".join(lines)

    # ---------------- helpers ----------------
    def _unit_siblings(self, c: RetrievedChunk) -> list[RetrievedChunk]:
        """A method that was split into pieces is returned whole (up to max_unit_chars)."""
        if not c.unit:
            return []
        pieces = self._store.get_unit(c.path, c.unit)
        if sum(len(p.text) for p in pieces) <= self._max_unit:
            return [p for p in pieces if p.id != c.id]
        pieces.sort(key=lambda p: abs(p.start_line - c.start_line))  # nearest pieces first
        out, used = [], len(c.text)
        for p in pieces:
            if p.id != c.id and used + len(p.text) <= self._max_unit:
                out.append(p)
                used += len(p.text)
        return out

    def _pick_file_chunks(self, chunks: list[RetrievedChunk], rank: dict[str, int]) -> list[RetrievedChunk]:
        """Small file: take all of it. Big file: take the chunks that match the question best."""
        by_path: dict[str, list[RetrievedChunk]] = OrderedDict()
        for c in chunks:
            by_path.setdefault(c.path, []).append(c)
        out: list[RetrievedChunk] = []
        for lst in by_path.values():
            lst.sort(key=lambda c: (rank.get(c.id, 10**6), c.start_line))
            total = sum(len(c.text) for c in lst)
            out.extend(lst if total <= self._max_unit else lst[: self._per_file])
        return out

    # ---------------- retrieval for questions ----------------
    def for_question(self, question: str) -> list[RetrievedChunk]:
        k = self._top_k
        ids = self._identifiers(question)
        caps = list(dict.fromkeys(_CAP_WORD_RE.findall(question)))
        bm25 = self._store.keyword_search(question, k * 4)
        bm25_rank = {c.id: i for i, c in enumerate(bm25)}
        vector = self._store.search(question, k * 3)
        exact = self._store.get_by_keywords(ids, k) if ids else []
        definitions = [c for c in exact if self._defines(c, ids)]
        named = self._pick_file_chunks(
            self._store.get_by_file_names([f"{n}.java" for n in caps]), bm25_rank
        )

        # file-level prior from the symbol cards (localize the file first, then the method)
        prior: dict[str, float] = {}
        for lst in (
            self._store.search_cards(question, 3),
            self._store.keyword_search(question, 3, kind="card"),
        ):
            for r, c in enumerate(lst):
                prior[c.path] = prior.get(c.path, 0.0) + 1.0 / (RRF_K + r)

        score: dict[str, float] = {}
        by_id: dict[str, RetrievedChunk] = {}

        def add(lst: list[RetrievedChunk], weight: float) -> None:
            for rank, c in enumerate(lst):
                by_id.setdefault(c.id, c)
                score[c.id] = score.get(c.id, 0.0) + weight / (RRF_K + rank)

        add(definitions, W_DEFINITION)
        add(named, W_NAMED_FILE)
        add(exact, W_EXACT)
        add(bm25, W_BM25)
        add(vector, W_VECTOR)
        for cid, c in by_id.items():
            score[cid] += W_FILE_PRIOR * prior.get(c.path, 0.0)

        seeds, per_file = [], {}
        for c in sorted(by_id.values(), key=lambda c: -score[c.id]):
            if per_file.get(c.path, 0) >= self._per_file:
                continue
            per_file[c.path] = per_file.get(c.path, 0) + 1
            seeds.append(c)
            if len(seeds) >= k:
                break

        out, seen = [], set()
        for c in seeds:  # seed first, then the rest of its method
            for x in [c, *self._unit_siblings(c)]:
                if x.id not in seen:
                    seen.add(x.id)
                    out.append(x)
        return out

    def for_terms(self, terms: list[str], question: str = "") -> list[RetrievedChunk]:
        """Second pass: the agent named classes or methods it needs.
        Request order is preserved and every term gets its own quota, so one big file cannot starve the others."""
        parts: list[str] = []
        for t in terms:
            for p in re.split(r"[.#]", t.strip().removesuffix(".java")):
                if p and p != "java" and p not in parts:
                    parts.append(p)
        rank = {c.id: i for i, c in enumerate(self._store.keyword_search(question, 200))} if question else {}
        out: list[RetrievedChunk] = []
        for p in parts[:6]:
            files = self._store.get_by_file_names([f"{p}.java"])
            if files:
                out.extend(self._pick_file_chunks(files, rank))
                continue
            hits = self._store.get_by_keywords([p], self._top_k)
            for c in ([h for h in hits if self._defines(h, [p])] or hits)[:3]:
                out.extend([c, *self._unit_siblings(c)])
        return self.merge(out, [])

    # ---------------- retrieval for errors ----------------
    def for_error(self, error_log: str) -> list[RetrievedChunk]:
        parsed = parse_stack_trace(error_log)
        chunks: list[RetrievedChunk] = []
        names = list(dict.fromkeys(f.file_name for f in parsed.frames))[:6]
        if names:
            for c in self._covering_chunks(self._store.get_by_file_names(names), parsed.frames):
                chunks.extend([c, *self._unit_siblings(c)])
        query = " ".join([parsed.exception, parsed.message, *[f.method for f in parsed.frames[:3]]]).strip() or error_log[:300]
        chunks.extend(self._store.search(query, self._top_k))
        return self.merge(chunks, [])

    # ---------------- packing the prompt ----------------
    def build_context(self, chunks: list[RetrievedChunk]) -> str:
        """Round-robin across files so no file starves the others.
        A chunk that does not fit is skipped (never a hard stop).
        Output: best file first, chunks in line order."""
        main_chunks = [c for c in chunks if "/test/" not in c.path]
        if main_chunks:
            chunks = main_chunks

        queues: dict[str, list[RetrievedChunk]] = OrderedDict()
        for c in chunks:
            queues.setdefault(c.path, []).append(c)
        file_rank = {p: i for i, p in enumerate(queues)}
        selected, used, progressed = [], 0, True
        while progressed:
            progressed = False
            for q in queues.values():
                while q:
                    c = q.pop(0)
                    if used + len(c.text) <= self._max_chars:
                        selected.append(c)
                        used += len(c.text)
                        progressed = True
                        break
        selected.sort(key=lambda c: (file_rank[c.path], c.start_line))
        return "\n\n".join(c.text for c in selected)

    @staticmethod
    def merge(first: list[RetrievedChunk], second: list[RetrievedChunk]) -> list[RetrievedChunk]:
        seen, out = set(), []
        for c in [*first, *second]:
            if c.id not in seen:
                seen.add(c.id)
                out.append(c)
        return out

    @staticmethod
    def _covering_chunks(candidates: list[RetrievedChunk], frames: list[Frame]) -> list[RetrievedChunk]:
        hits = []
        for c in candidates:
            for f in frames:
                if c.path.endswith(f.source_suffix) and c.start_line <= f.line <= c.end_line:
                    hits.append(c)
                    break
        return hits
    # ---------------- routing support ----------------
    def _route_index(self):
        """Class and method names of this repo, read from the file cards."""
        n = self._store.count()
        if self._ri and self._ri[0] == n:
            return self._ri[1], self._ri[2]
        classes: dict[str, None] = {}
        methods: set[str] = set()
        for card in self._store.get_cards():
            parts = card.text.split("\n", 1)[0].split(" | ")
            if len(parts) < 3:
                continue
            for c in parts[1].removeprefix("classes: ").split(", "):
                if c.strip():
                    classes[c.strip()] = None
            methods.update(m.strip() for m in parts[2].removeprefix("methods: ").split(", ") if m.strip())
        self._ri = (n, classes, methods)
        return classes, methods

    def signals(self, question: str) -> RepoSignals:
        classes, methods = self._route_index()
        words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", question))
        idents = {w for w in words if w in classes and len(w) > 4}
        idents |= {w for w in words if w in methods and _CAMEL_RE.fullmatch(w)}
        vocab = self._store.vocabulary()
        tokens = {t for t in query_tokens(question) if t in vocab}
        hits = self._store.search(question, 3)
        sim = sum(1.0 - h.distance for h in hits) / len(hits) if hits else 0.0
        return RepoSignals(idents=idents, tokens=tokens, sim=sim)

    def profile(self, max_classes: int = 25) -> str:
        classes, _ = self._route_index()
        return ("Key classes: " + ", ".join(list(classes)[:max_classes])) if classes else ""
