import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class MonitorStore:
    """SQLite persistence for 2-minute Kubernetes log scans, parsed pod logs, and AI error analyses."""

    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(str(db_path), check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._con:
            self._con.executescript("""
                CREATE TABLE IF NOT EXISTS scan_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    trigger_type TEXT NOT NULL,
                    namespace TEXT NOT NULL,
                    pods_scanned INTEGER DEFAULT 0,
                    log_lines_parsed INTEGER DEFAULT 0,
                    errors_found INTEGER DEFAULT 0,
                    analyses_completed INTEGER DEFAULT 0,
                    status TEXT NOT NULL,
                    error_message TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS pod_log_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    pod TEXT NOT NULL,
                    container TEXT NOT NULL,
                    repo_label TEXT DEFAULT '',
                    image TEXT DEFAULT '',
                    line_count INTEGER DEFAULT 0,
                    error_count INTEGER DEFAULT 0,
                    raw_text TEXT DEFAULT '',
                    captured_at TEXT NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES scan_runs(id)
                );

                CREATE TABLE IF NOT EXISTS error_incidents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    fingerprint TEXT NOT NULL,
                    repo TEXT DEFAULT '',
                    route_method TEXT DEFAULT '',
                    pod TEXT NOT NULL,
                    pods_json TEXT DEFAULT '[]',
                    container TEXT DEFAULT '',
                    image TEXT DEFAULT '',
                    exception TEXT DEFAULT '',
                    message TEXT DEFAULT '',
                    top_frame TEXT DEFAULT '',
                    classes_json TEXT DEFAULT '[]',
                    count INTEGER DEFAULT 1,
                    last_seen TEXT DEFAULT '',
                    compacted_text TEXT DEFAULT '',
                    analysis_json TEXT DEFAULT '',
                    memory_commit TEXT DEFAULT '',
                    failure TEXT DEFAULT '',
                    status TEXT DEFAULT 'open',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(fingerprint, repo)
                );
            """)

    def start_run(self, trigger_type: str, namespace: str) -> int:
        with self._lock, self._con:
            cur = self._con.execute(
                "INSERT INTO scan_runs (started_at, trigger_type, namespace, status) VALUES (?, ?, ?, 'running')",
                (_now_iso(), trigger_type, namespace),
            )
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, pods_scanned: int, log_lines_parsed: int,
                   errors_found: int, analyses_completed: int,
                   status: str = "ok", error_message: str = "") -> None:
        with self._lock, self._con:
            self._con.execute(
                """UPDATE scan_runs
                   SET finished_at=?, pods_scanned=?, log_lines_parsed=?, errors_found=?,
                       analyses_completed=?, status=?, error_message=?
                   WHERE id=?""",
                (_now_iso(), pods_scanned, log_lines_parsed, errors_found,
                 analyses_completed, status, error_message, run_id),
            )

    def save_pod_snapshot(self, run_id: int, pod: str, container: str, repo_label: str,
                          image: str, line_count: int, error_count: int, raw_text: str) -> None:
        # Keep the most recent 15,000 chars of logs per pod per snapshot
        capped = raw_text[-15000:] if len(raw_text) > 15000 else raw_text
        with self._lock, self._con:
            self._con.execute(
                """INSERT INTO pod_log_snapshots
                   (run_id, pod, container, repo_label, image, line_count, error_count, raw_text, captured_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, pod, container, repo_label, image, line_count, error_count, capped, _now_iso()),
            )

    def upsert_incident(self, run_id: int, err: Any, repo: str, route_method: str,
                        analysis: Any = None, memory_commit: str = "", failure: str = "") -> int:
        now = _now_iso()
        analysis_str = analysis.model_dump_json() if analysis is not None else ""
        pods_str = json.dumps(err.pods or [err.pod])
        classes_str = json.dumps(err.classes or [])
        with self._lock, self._con:
            existing = self._con.execute(
                "SELECT id, count, analysis_json FROM error_incidents WHERE fingerprint=? AND repo=?",
                (err.fingerprint, repo or ""),
            ).fetchone()
            if existing:
                # Preserve existing AI analysis if new run didn't produce one (e.g. budget cap)
                final_analysis = analysis_str or existing["analysis_json"]
                self._con.execute(
                    """UPDATE error_incidents
                       SET run_id=?, route_method=?, pod=?, pods_json=?, count=count+?,
                           last_seen=?, compacted_text=?, analysis_json=?, memory_commit=?,
                           failure=?, status='open', updated_at=?
                       WHERE id=?""",
                    (run_id, route_method, err.pod, pods_str, err.count,
                     err.last_seen, err.text, final_analysis, memory_commit, failure, now, existing["id"]),
                )
                return int(existing["id"])
            cur = self._con.execute(
                """INSERT INTO error_incidents
                   (run_id, fingerprint, repo, route_method, pod, pods_json, container, image,
                    exception, message, top_frame, classes_json, count, last_seen,
                    compacted_text, analysis_json, memory_commit, failure, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)""",
                (run_id, err.fingerprint, repo or "", route_method, err.pod, pods_str,
                 err.container, err.image, err.exception, err.message, err.top_frame,
                 classes_str, err.count, err.last_seen, err.text, analysis_str,
                 memory_commit, failure, now, now),
            )
            return int(cur.lastrowid)

    def resolve_incident(self, incident_id: int) -> bool:
        with self._lock, self._con:
            cur = self._con.execute(
                "UPDATE error_incidents SET status='resolved', updated_at=? WHERE id=?",
                (_now_iso(), incident_id),
            )
            return cur.rowcount > 0

    def list_runs(self, limit: int = 25) -> list[dict]:
        with self._lock:
            rows = self._con.execute(
                "SELECT * FROM scan_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def latest_pod_snapshots(self) -> list[dict]:
        """Return the most recent log snapshot for each (pod, container) pair."""
        with self._lock:
            rows = self._con.execute("""
                SELECT s.* FROM pod_log_snapshots s
                INNER JOIN (
                    SELECT pod, container, MAX(id) AS max_id
                    FROM pod_log_snapshots
                    GROUP BY pod, container
                ) latest ON s.id = latest.max_id
                ORDER BY s.pod, s.container
            """).fetchall()
            return [dict(r) for r in rows]

    def list_incidents(self, status: str | None = None, limit: int = 50) -> list[dict]:
        with self._lock:
            if status:
                rows = self._con.execute(
                    "SELECT * FROM error_incidents WHERE status=? ORDER BY updated_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = self._con.execute(
                    "SELECT * FROM error_incidents ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["pods"] = json.loads(d.pop("pods_json", "[]") or "[]")
                d["classes"] = json.loads(d.pop("classes_json", "[]") or "[]")
                raw_analysis = d.pop("analysis_json", "")
                d["analysis"] = json.loads(raw_analysis) if raw_analysis else None
                out.append(d)
            return out

    def has_analysis(self, fingerprint: str, repo: str) -> bool:
        with self._lock:
            row = self._con.execute(
                "SELECT analysis_json FROM error_incidents WHERE fingerprint=? AND repo=?",
                (fingerprint, repo or ""),
            ).fetchone()
            return bool(row and row["analysis_json"])
