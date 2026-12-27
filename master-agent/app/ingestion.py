import logging
from typing import Optional

from app.chunker import INDEX_VERSION
from app.git_repo import GitRepo
from app.models import SyncResult
from app.state_store import StateStore
from app.vector_store import VectorStore
from app.callgraph.indexer import GraphIndexer

log = logging.getLogger(__name__)


class RepoIngestor:
    def __init__(self, repo: GitRepo, store: VectorStore, state: StateStore,
                 chunker, graph_indexer: GraphIndexer | None = None):
        self._repo = repo
        self._store = store
        self._state = state
        self._chunker = chunker
        self._graph = graph_indexer
        self._name = repo.config.name

    # ---------- state ----------
    def _is_stale(self) -> bool:
        """Memory exists but was built by an older chunker version."""
        return (self._store.count() > 0 and
                self._state.get_meta(self._name, "index_version") != str(INDEX_VERSION))

    def is_initialized(self) -> bool:
        return (self._state.get_commit(self._name) is not None and
                self._store.count() > 0 and not self._is_stale())

    # ---------- full rebuild ----------
    def rebuild(self) -> SyncResult:
        """1) delete every old chunk 2) forget hashes and commit 3) re-read and re-index everything."""
        log.info("%s: rebuilding memory (index version %s)", self._name, INDEX_VERSION)
        self._store.reset()
        self._state.delete_repo(self._name)
        result = self._sync_core()
        # Full graph rebuild after vector rebuild
        if self._graph is not None:
            self._graph.index_repo(self._name, self._repo.local_path)
        return result

    # ---------- sync ----------
    def sync(self) -> SyncResult:
        if self._is_stale():
            return self.rebuild()
        return self._sync_core()

    def _sync_core(self) -> SyncResult:
        commit = self._repo.sync_to_latest()
        known = self._state.get_hashes(self._name) if self._store.count() > 0 else {}
        current = self._repo.scan_hashes()

        added = [p for p in current if p not in known]
        modified = [p for p in current if p in known and known[p] != current[p]]
        removed = [p for p in known if p not in current]
        unchanged = len(current) - len(added) - len(modified)

        written = self._apply(added + modified, removed)
        self._state.set_commit(self._name, commit)
        self._state.set_meta(self._name, "index_version", str(INDEX_VERSION))

        result = SyncResult(self._name, commit, full_ingest=not known, added=len(added),
                            modified=len(modified), removed=len(removed),
                            unchanged=unchanged, chunks_written=written)
        log.info("Sync %s: %s", self._name, result)
        return result

    def sync_if_changed(self) -> Optional[SyncResult]:
        if self._is_stale():
            return self.rebuild()
        if not self.is_initialized():
            return self._sync_core()  # first time: read the complete repo once

        old = self._state.get_commit(self._name)
        if self._repo.remote_head() == old:  # check 1: commit id
            log.info("%s: no new commits", self._name)
            return None

        new = self._repo.sync_to_latest()
        try:
            changed, removed = self._repo.changed_files(old, new)  # check 2: git diff --name-status
        except RuntimeError:
            log.warning("%s: diff failed (force push?), falling back to hash scan", self._name)
            return self._sync_core()

        written = self._apply(changed, removed)
        self._state.set_commit(self._name, new)
        # Incremental graph update for changed Java files
        if self._graph is not None:
            repo_dir = self._repo.local_path
            for p in changed:
                if p.endswith(".java"):
                    self._graph.index_file(self._name, repo_dir, p)
        return SyncResult(self._name, new, full_ingest=False, added=0,
                          modified=len(changed), removed=len(removed),
                          unchanged=0, chunks_written=written)

    def _apply(self, upsert_paths: list[str], removed_paths: list[str]) -> int:
        for path in removed_paths:
            self._store.delete_file(path)
        if removed_paths:
            self._state.delete_hashes(self._name, removed_paths)

        all_chunks, new_hashes = [], {}
        for path in upsert_paths:
            loaded = self._repo.read_file(path)
            if loaded is None:
                continue
            content, sha = loaded
            self._store.delete_file(path)  # drop stale chunks of a modified file
            all_chunks.extend(self._chunker.chunk(path, content))
            card = self._chunker.symbol_card(path, content)
            if card:
                all_chunks.append(card)
            new_hashes[path] = sha

        self._store.upsert(all_chunks)  # one batched embedding pass
        self._state.upsert_hashes(self._name, new_hashes)  # saved only after success
        return len(all_chunks)

    def status(self) -> dict:
        return {
            "commit": self._state.get_commit(self._name),
            "files_tracked": self._state.count_files(self._name),
            "chunks_in_memory": self._store.count(),
            "index_version": self._state.get_meta(self._name, "index_version"),
        }