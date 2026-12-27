import re
import threading
from abc import ABC, abstractmethod

from chromadb.api import ClientAPI
from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
from rank_bm25 import BM25Okapi

from app.models import CodeChunk, RetrievedChunk
from app.text_utils import query_tokens, tokenize


class VectorStore(ABC):
    @abstractmethod
    def upsert(self, chunks: list[CodeChunk]) -> None: ...

    @abstractmethod
    def delete_file(self, path: str) -> None: ...

    @abstractmethod
    def reset(self) -> None: ...

    @abstractmethod
    def search(self, query: str, k: int, kind: str = "code") -> list[RetrievedChunk]: ...

    @abstractmethod
    def keyword_search(self, query: str, k: int, kind: str = "code") -> list[RetrievedChunk]: ...

    @abstractmethod
    def search_cards(self, query: str, k: int) -> list[RetrievedChunk]: ...

    @abstractmethod
    def get_by_file_names(self, names: list[str]) -> list[RetrievedChunk]: ...

    @abstractmethod
    def get_by_keywords(self, terms: list[str], limit: int) -> list[RetrievedChunk]: ...

    @abstractmethod
    def get_unit(self, path: str, unit: str) -> list[RetrievedChunk]: ...

    @abstractmethod
    def get_cards(self) -> list[RetrievedChunk]: ...

    @abstractmethod
    def count(self) -> int: ...

    def vocabulary(self) -> set[str]:
        return set()


class ChromaVectorStore(VectorStore):
    def __init__(self, client: ClientAPI, repo_name: str, batch_size: int = 64):
        self._client = client
        self._col_name = re.sub(r"[^a-zA-Z0-9_-]", "_", f"repo_{repo_name}")
        self._batch = batch_size
        self._lock = threading.Lock()
        self._bm25: dict[str, tuple] = {}
        self._col = self._open()

    def _open(self):
        return self._client.get_or_create_collection(
            name=self._col_name,
            embedding_function=DefaultEmbeddingFunction(),  # local ONNX MiniLM, free
            metadata={"hnsw:space": "cosine"},
        )

    # ---------- writes ----------
    def upsert(self, chunks: list[CodeChunk]) -> None:
        for i in range(0, len(chunks), self._batch):
            batch = chunks[i:i + self._batch]
            self._col.upsert(
                ids=[c.id for c in batch],
                documents=[c.text for c in batch],
                metadatas=[
                    {
                        "path": c.path,
                        "file_name": c.file_name,
                        "start_line": c.start_line,
                        "end_line": c.end_line,
                        "kind": c.kind,
                        "unit": c.unit,
                    }
                    for c in batch
                ],
            )
        self._invalidate()

    def delete_file(self, path: str) -> None:
        self._col.delete(where={"path": path})
        self._invalidate()

    def reset(self) -> None:
        """Delete every old chunk of this repo and start with an empty collection."""
        self._client.delete_collection(self._col_name)
        self._col = self._open()
        self._invalidate()

    # ---------- semantic + keyword search ----------
    def search(self, query: str, k: int, kind: str = "code") -> list[RetrievedChunk]:
        total = self._col.count()
        if total == 0 or not query.strip():
            return []
        res = self._col.query(
            query_texts=[query],
            n_results=min(k, total),
            where={"kind": kind},
            include=["documents", "metadatas", "distances"],
        )
        return [
            self._to_chunk(i, d, m, dist=dist)
            for i, d, m, dist in zip(res["ids"][0], res["documents"][0], res["metadatas"][0], res["distances"][0])
        ]

    def search_cards(self, query: str, k: int) -> list[RetrievedChunk]:
        return self.search(query, k, kind="card")

    def keyword_search(self, query: str, k: int, kind: str = "code") -> list[RetrievedChunk]:
        """BM25 over the chunk text (code-aware tokens). Finds exact names and numbers."""
        tokens = query_tokens(query)
        if not tokens:
            return []
        index, ids, docs, metas = self._index(kind)
        if index is None:
            return []
        scores = index.get_scores(tokens)
        order = sorted(range(len(ids)), key=lambda i: -scores[i])[:k]
        return [self._to_chunk(ids[i], docs[i], metas[i], score=float(scores[i])) for i in order if scores[i] > 0]

    def _index(self, kind: str):
        with self._lock:
            if kind not in self._bm25:
                res = self._col.get(where={"kind": kind}, include=["documents", "metadatas"])
                docs = res["documents"]
                index = BM25Okapi([tokenize(d) for d in docs]) if docs else None
                self._bm25[kind] = (index, res["ids"], docs, res["metadatas"])
            return self._bm25[kind]

    def _invalidate(self) -> None:
        with self._lock:
            self._bm25.clear()

    # ---------- direct lookups ----------
    def get_by_file_names(self, names: list[str]) -> list[RetrievedChunk]:
        if not names:
            return []
        res = self._col.get(
            where={"$and": [{"file_name": {"$in": names}}, {"kind": "code"}]},
            include=["documents", "metadatas"],
        )
        return sorted(
            (self._to_chunk(i, d, m) for i, d, m in zip(res["ids"], res["documents"], res["metadatas"])),
            key=lambda c: (c.path, c.start_line),
        )

    def get_by_keywords(self, terms: list[str], limit: int) -> list[RetrievedChunk]:
        """Exact, case-sensitive text match (identifiers)."""
        found: dict[str, RetrievedChunk] = {}
        for term in terms:
            res = self._col.get(
                where={"kind": "code"},
                where_document={"$contains": term},
                limit=limit,
                include=["documents", "metadatas"],
            )
            for i, d, m in zip(res["ids"], res["documents"], res["metadatas"]):
                found.setdefault(i, self._to_chunk(i, d, m))
        return sorted(found.values(), key=lambda c: (c.path, c.start_line))

    def get_unit(self, path: str, unit: str) -> list[RetrievedChunk]:
        res = self._col.get(
            where={"$and": [{"path": path}, {"unit": unit}]},
            include=["documents", "metadatas"],
        )
        return sorted(
            (self._to_chunk(i, d, m) for i, d, m in zip(res["ids"], res["documents"], res["metadatas"])),
            key=lambda c: c.start_line,
        )

    def get_cards(self) -> list[RetrievedChunk]:
        res = self._col.get(where={"kind": "card"}, include=["documents", "metadatas"])
        return sorted(
            (self._to_chunk(i, d, m) for i, d, m in zip(res["ids"], res["documents"], res["metadatas"])),
            key=lambda c: c.path,
        )

    def count(self) -> int:
        return self._col.count()

    def vocabulary(self) -> set[str]:
        """Every token of this repo's code index (code-aware: calculateTotal -> calculate, total)."""
        index = self._index("code")[0]
        return set(index.idf) if index is not None else set()

    @staticmethod
    def _to_chunk(id_: str, doc: str, meta: dict, dist: float = 0.0, score: float = 0.0) -> RetrievedChunk:
        return RetrievedChunk(
            id=id_,
            text=doc,
            path=meta["path"],
            file_name=meta["file_name"],
            start_line=meta["start_line"],
            end_line=meta["end_line"],
            distance=dist,
            unit=meta.get("unit", ""),
            score=score,
        )