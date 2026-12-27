"""
SQLite-backed graph store for call-graph facts (Phase 6).

Schema (all auto-created):
  g_types   – TypeFact rows
  g_syms    – SymFact rows
  g_calls   – CallFact rows (direct calls)
  g_http    – HttpFact rows (outbound HTTP)
  g_routes  – RouteFact rows (inbound HTTP)
  g_msgs    – MsgFact rows  (Kafka / RabbitMQ)
  g_props   – Config key-value pairs (application.properties / .yml)
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterator

from app.callgraph.models import (
    CallFact, FileFacts, HttpFact, MsgFact, RouteFact, SymFact, TypeFact,
)

_DDL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS g_types (
    repo TEXT, file TEXT, name TEXT, supertypes TEXT,
    PRIMARY KEY (repo, name)
);
CREATE TABLE IF NOT EXISTS g_syms (
    repo TEXT, file TEXT, owner TEXT, name TEXT, params INTEGER, line INTEGER,
    PRIMARY KEY (repo, owner, name, params)
);
CREATE TABLE IF NOT EXISTS g_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT, file TEXT,
    caller_owner TEXT, caller_name TEXT,
    callee_owner TEXT, callee_name TEXT,
    line INTEGER
);
CREATE INDEX IF NOT EXISTS ix_calls_callee ON g_calls(callee_name, callee_owner);
CREATE INDEX IF NOT EXISTS ix_calls_caller ON g_calls(caller_owner, caller_name);

CREATE TABLE IF NOT EXISTS g_http (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT, file TEXT,
    caller_owner TEXT, caller_name TEXT,
    http_method TEXT, url_template TEXT, line INTEGER
);
CREATE TABLE IF NOT EXISTS g_routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT, file TEXT,
    owner TEXT, name TEXT,
    http_method TEXT, path TEXT, line INTEGER
);
CREATE TABLE IF NOT EXISTS g_msgs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT, file TEXT,
    owner TEXT, method_name TEXT,
    direction TEXT, topic TEXT, line INTEGER
);
CREATE TABLE IF NOT EXISTS g_props (
    repo TEXT, key TEXT, value TEXT,
    PRIMARY KEY (repo, key)
);
"""


class GraphStore:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(str(db_path), check_same_thread=False)
        self._con.executescript(_DDL)
        self._con.commit()

    def close(self) -> None:
        self._con.close()

    # ------------------------------------------------------------------  write
    def delete_file(self, repo: str, file_path: str) -> None:
        c = self._con
        for tbl in ("g_types", "g_syms", "g_calls", "g_http", "g_routes", "g_msgs"):
            c.execute(f"DELETE FROM {tbl} WHERE repo=? AND file=?", (repo, file_path))
        c.commit()

    def upsert_facts(self, facts: FileFacts) -> None:
        c = self._con
        # clean old facts for this file first
        self.delete_file(facts.repo, facts.path)

        for t in facts.types:
            c.execute(
                "INSERT OR REPLACE INTO g_types VALUES (?,?,?,?)",
                (t.repo, t.file, t.name, ",".join(t.supertypes)),
            )
        for s in facts.symbols:
            c.execute(
                "INSERT OR REPLACE INTO g_syms VALUES (?,?,?,?,?,?)",
                (s.repo, s.file, s.owner, s.name, s.params, s.line),
            )
        for ca in facts.calls:
            c.execute(
                "INSERT INTO g_calls(repo,file,caller_owner,caller_name,callee_owner,callee_name,line)"
                " VALUES (?,?,?,?,?,?,?)",
                (ca.repo, ca.file, ca.caller_owner, ca.caller_name,
                 ca.callee_owner, ca.callee_name, ca.line),
            )
        for h in facts.http:
            c.execute(
                "INSERT INTO g_http(repo,file,caller_owner,caller_name,http_method,url_template,line)"
                " VALUES (?,?,?,?,?,?,?)",
                (h.repo, h.file, h.caller_owner, h.caller_name,
                 h.http_method, h.url_template, h.line),
            )
        for r in facts.routes:
            c.execute(
                "INSERT INTO g_routes(repo,file,owner,name,http_method,path,line)"
                " VALUES (?,?,?,?,?,?,?)",
                (r.repo, r.file, r.owner, r.name, r.http_method, r.path, r.line),
            )
        for m in facts.messages:
            c.execute(
                "INSERT INTO g_msgs(repo,file,owner,method_name,direction,topic,line)"
                " VALUES (?,?,?,?,?,?,?)",
                (m.repo, m.file, m.owner, m.method_name, m.direction, m.topic, m.line),
            )
        c.commit()

    def upsert_prop(self, repo: str, key: str, value: str) -> None:
        self._con.execute(
            "INSERT OR REPLACE INTO g_props VALUES (?,?,?)", (repo, key, value)
        )
        self._con.commit()

    def delete_repo(self, repo: str) -> None:
        c = self._con
        for tbl in ("g_types", "g_syms", "g_calls", "g_http", "g_routes", "g_msgs", "g_props"):
            c.execute(f"DELETE FROM {tbl} WHERE repo=?", (repo,))
        c.commit()

    # ------------------------------------------------------------------  read
    def callers_of(self, callee_name: str, callee_owner: str = "") -> list[dict]:
        if callee_owner:
            rows = self._con.execute(
                "SELECT repo,file,caller_owner,caller_name,line FROM g_calls"
                " WHERE callee_name=? AND (callee_owner=? OR callee_owner='')",
                (callee_name, callee_owner),
            ).fetchall()
        else:
            rows = self._con.execute(
                "SELECT repo,file,caller_owner,caller_name,line FROM g_calls"
                " WHERE callee_name=?",
                (callee_name,),
            ).fetchall()
        return [{"repo": r[0], "file": r[1], "caller_owner": r[2],
                 "caller_name": r[3], "line": r[4]} for r in rows]

    def callees_of(self, caller_owner: str, caller_name: str, repo: str = "") -> list[dict]:
        if repo:
            rows = self._con.execute(
                "SELECT callee_owner,callee_name,file,line FROM g_calls"
                " WHERE caller_owner=? AND caller_name=? AND repo=?",
                (caller_owner, caller_name, repo),
            ).fetchall()
        else:
            rows = self._con.execute(
                "SELECT callee_owner,callee_name,file,line FROM g_calls"
                " WHERE caller_owner=? AND caller_name=?",
                (caller_owner, caller_name),
            ).fetchall()
        return [{"callee_owner": r[0], "callee_name": r[1], "file": r[2], "line": r[3]}
                for r in rows]

    def routes(self, repo: str = "") -> list[dict]:
        if repo:
            rows = self._con.execute(
                "SELECT repo,owner,name,http_method,path,file,line FROM g_routes WHERE repo=?",
                (repo,),
            ).fetchall()
        else:
            rows = self._con.execute(
                "SELECT repo,owner,name,http_method,path,file,line FROM g_routes"
            ).fetchall()
        return [{"repo": r[0], "owner": r[1], "name": r[2], "http_method": r[3],
                 "path": r[4], "file": r[5], "line": r[6]} for r in rows]

    def routes_all(self) -> list[dict]:
        return self.routes()

    def http_calls(self, repo: str = "") -> list[dict]:
        if repo:
            rows = self._con.execute(
                "SELECT repo,caller_owner,caller_name,http_method,url_template,file,line"
                " FROM g_http WHERE repo=?", (repo,),
            ).fetchall()
        else:
            rows = self._con.execute(
                "SELECT repo,caller_owner,caller_name,http_method,url_template,file,line FROM g_http"
            ).fetchall()
        return [{"repo": r[0], "caller_owner": r[1], "caller_name": r[2],
                 "http_method": r[3], "url_template": r[4], "file": r[5], "line": r[6]}
                for r in rows]

    def messages(self, repo: str = "", direction: str = "") -> list[dict]:
        q = "SELECT repo,owner,method_name,direction,topic,file,line FROM g_msgs WHERE 1=1"
        params: list = []
        if repo:
            q += " AND repo=?"; params.append(repo)
        if direction:
            q += " AND direction=?"; params.append(direction)
        rows = self._con.execute(q, params).fetchall()
        return [{"repo": r[0], "owner": r[1], "method_name": r[2], "direction": r[3],
                 "topic": r[4], "file": r[5], "line": r[6]} for r in rows]

    def symbols(self, name: str, repo: str = "") -> list[dict]:
        if repo:
            rows = self._con.execute(
                "SELECT repo,file,owner,name,params,line FROM g_syms WHERE name=? AND repo=?",
                (name, repo),
            ).fetchall()
        else:
            rows = self._con.execute(
                "SELECT repo,file,owner,name,params,line FROM g_syms WHERE name=?",
                (name,),
            ).fetchall()
        return [{"repo": r[0], "file": r[1], "owner": r[2], "name": r[3],
                 "params": r[4], "line": r[5]} for r in rows]

    def supertypes_of(self, name: str, repo: str = "") -> list[str]:
        if repo:
            row = self._con.execute(
                "SELECT supertypes FROM g_types WHERE name=? AND repo=?", (name, repo)
            ).fetchone()
        else:
            row = self._con.execute(
                "SELECT supertypes FROM g_types WHERE name=?", (name,)
            ).fetchone()
        if row and row[0]:
            return [s for s in row[0].split(",") if s]
        return []

    def subtypes_of(self, name: str) -> list[dict]:
        rows = self._con.execute(
            "SELECT repo, name FROM g_types WHERE ',' || supertypes || ',' LIKE ?",
            (f"%,{name},%",),
        ).fetchall()
        return [{"repo": r[0], "name": r[1]} for r in rows]

    def stats(self) -> dict:
        c = self._con
        return {
            "types": c.execute("SELECT COUNT(*) FROM g_types").fetchone()[0],
            "symbols": c.execute("SELECT COUNT(*) FROM g_syms").fetchone()[0],
            "calls": c.execute("SELECT COUNT(*) FROM g_calls").fetchone()[0],
            "http_calls": c.execute("SELECT COUNT(*) FROM g_http").fetchone()[0],
            "routes": c.execute("SELECT COUNT(*) FROM g_routes").fetchone()[0],
            "messages": c.execute("SELECT COUNT(*) FROM g_msgs").fetchone()[0],
            "properties": c.execute("SELECT COUNT(*) FROM g_props").fetchone()[0],
        }
