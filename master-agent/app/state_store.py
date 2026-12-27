import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS file_hashes (
    repo   TEXT NOT NULL,
    path   TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    PRIMARY KEY (repo, path)
);
CREATE TABLE IF NOT EXISTS repo_state (
    repo           TEXT PRIMARY KEY,
    last_commit    TEXT NOT NULL,
    last_synced_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS repo_meta (
    repo  TEXT NOT NULL,
    key   TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (repo, key)
);
"""


class StateStore:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = str(db_path)
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _conn(self):
        # new connection per operation: safe to use later from Celery/FastAPI threads
        conn = sqlite3.connect(self._db, timeout=30)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def get_hashes(self, repo: str) -> dict[str, str]:
        with self._conn() as c:
            rows = c.execute("SELECT path, sha256 FROM file_hashes WHERE repo=?", (repo,)).fetchall()
        return dict(rows)

    def upsert_hashes(self, repo: str, hashes: dict[str, str]) -> None:
        if not hashes:
            return
        with self._conn() as c:
            c.executemany(
                "INSERT INTO file_hashes (repo, path, sha256) VALUES (?, ?, ?) "
                "ON CONFLICT(repo, path) DO UPDATE SET sha256=excluded.sha256",
                [(repo, p, h) for p, h in hashes.items()],
            )

    def delete_hashes(self, repo: str, paths: Iterable[str]) -> None:
        with self._conn() as c:
            c.executemany("DELETE FROM file_hashes WHERE repo=? AND path=?",
                          [(repo, p) for p in paths])

    def get_commit(self, repo: str) -> Optional[str]:
        with self._conn() as c:
            row = c.execute("SELECT last_commit FROM repo_state WHERE repo=?", (repo,)).fetchone()
        return row[0] if row else None

    def set_commit(self, repo: str, commit: str) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._conn() as c:
            c.execute(
                "INSERT INTO repo_state (repo, last_commit, last_synced_at) VALUES (?, ?, ?) "
                "ON CONFLICT(repo) DO UPDATE SET last_commit=excluded.last_commit, "
                "last_synced_at=excluded.last_synced_at",
                (repo, commit, now),
            )

    def count_files(self, repo: str) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM file_hashes WHERE repo=?", (repo,)).fetchone()[0]

    def get_meta(self, repo: str, key: str) -> Optional[str]:
        with self._conn() as c:
            row = c.execute("SELECT value FROM repo_meta WHERE repo=? AND key=?", (repo, key)).fetchone()
            return row[0] if row else None

    def set_meta(self, repo: str, key: str, value: str) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO repo_meta (repo, key, value) VALUES (?, ?, ?) "
                      "ON CONFLICT(repo, key) DO UPDATE SET value=excluded.value",
                      (repo, key, value))

    def delete_repo(self, repo: str) -> None:
        """Forget hashes, commit and meta of a repo (used before a full rebuild)."""
        with self._conn() as c:
            for table in ("file_hashes", "repo_state", "repo_meta"):
                c.execute(f"DELETE FROM {table} WHERE repo=?", (repo,))