"""
Graph indexer – walks every Java file in a repo's working directory and
feeds the JavaFactExtractor → GraphStore pipeline.

Also parses application.properties / application.yml for service-URL
constants that let the tracer resolve host-name patterns to repo names.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from app.callgraph.extractor import JavaFactExtractor
from app.callgraph.store import GraphStore

log = logging.getLogger(__name__)

_PROP_URL_RE = re.compile(r"([\w.\-]+\.url)\s*=\s*(.+)", re.I)
_YML_URL_RE  = re.compile(r"(url|base-url|baseUrl)\s*:\s*(.+)", re.I)


class GraphIndexer:
    """Parse a local repository directory and fill the GraphStore."""

    def __init__(self, store: GraphStore):
        self._store = store

    # ------------------------------------------------------------------
    def index_repo(self, repo_name: str, repo_dir: Path) -> int:
        """Full (re-)index of every .java file under repo_dir.
        Returns the number of files indexed."""
        log.info("GraphIndexer: full index of %s in %s", repo_name, repo_dir)
        self._store.delete_repo(repo_name)
        extractor = JavaFactExtractor(repo_name)
        count = 0
        for java_file in sorted(repo_dir.rglob("*.java")):
            try:
                source = java_file.read_text(encoding="utf-8", errors="replace")
                rel = java_file.relative_to(repo_dir).as_posix()
                facts = extractor.extract(rel, source)
                self._store.upsert_facts(facts)
                count += 1
            except Exception:
                log.exception("GraphIndexer: failed on %s", java_file)
        # config files
        self._index_config(repo_name, repo_dir)
        log.info("GraphIndexer: %s → %d files indexed", repo_name, count)
        return count

    def index_file(self, repo_name: str, repo_dir: Path, rel_path: str) -> None:
        """Incremental update: re-index a single file."""
        abs_path = repo_dir / rel_path
        if not abs_path.exists():
            self._store.delete_file(repo_name, rel_path)
            return
        source = abs_path.read_text(encoding="utf-8", errors="replace")
        extractor = JavaFactExtractor(repo_name)
        facts = extractor.extract(rel_path, source)
        self._store.upsert_facts(facts)

    # ------------------------------------------------------------------
    def _index_config(self, repo_name: str, repo_dir: Path) -> None:
        for cfg in repo_dir.rglob("application.properties"):
            try:
                self._parse_properties(repo_name, cfg.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                log.exception("Config parse failed: %s", cfg)
        for cfg in repo_dir.rglob("application.yml"):
            try:
                self._parse_yaml(repo_name, cfg.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                log.exception("Config parse failed: %s", cfg)

    def _parse_properties(self, repo: str, text: str) -> None:
        for line in text.splitlines():
            m = _PROP_URL_RE.match(line.strip())
            if m:
                self._store.upsert_prop(repo, m.group(1).strip(), m.group(2).strip())

    def _parse_yaml(self, repo: str, text: str) -> None:
        for line in text.splitlines():
            m = _YML_URL_RE.search(line)
            if m:
                self._store.upsert_prop(repo, m.group(1).strip(), m.group(2).strip())
