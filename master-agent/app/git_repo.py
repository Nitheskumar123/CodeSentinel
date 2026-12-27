import base64
import hashlib
import logging
import os
import subprocess
from pathlib import Path, PurePosixPath
from typing import Iterator, Optional

from app.models import RepoConfig

log = logging.getLogger(__name__)

INCLUDE_EXT = {".java", ".kt", ".xml", ".properties", ".yml", ".yaml",
               ".md", ".sql", ".gradle", ".json"}
INCLUDE_NAMES = {"Dockerfile"}
EXCLUDE_DIRS = {".git", "target", "build", "node_modules", ".idea", ".vscode", ".mvn", ".gradle"}


def is_indexable(rel_path: str) -> bool:
    p = PurePosixPath(rel_path)
    if any(part in EXCLUDE_DIRS for part in p.parts[:-1]):
        return False
    return p.suffix in INCLUDE_EXT or p.name in INCLUDE_NAMES


class GitRepo:
    def __init__(self, config: RepoConfig, repos_dir: Path, token: str = "",
                 max_file_bytes: int = 200_000):
        self.config = config
        self.path = repos_dir / config.name
        self._token = token
        self._max_bytes = max_file_bytes

    @property
    def local_path(self) -> Path:
        """Absolute path to the local working directory of this repo."""
        return self.path

    # ---------- git operations ----------
    def _auth_args(self) -> list[str]:
        if not self._token:
            return []
        raw = f"x-access-token:{self._token}".encode()
        return ["-c", f"http.extraheader=Authorization: Basic {base64.b64encode(raw).decode()}"]

    def _git(self, *args: str, cwd: Optional[Path] = None, auth: bool = False) -> str:
        cmd = ["git", *(self._auth_args() if auth else []), *args]
        result = subprocess.run(cmd, cwd=cwd or self.path, capture_output=True, text=True)
        if result.returncode != 0:
            err = result.stderr.replace(self._token, "***") if self._token else result.stderr
            raise RuntimeError(f"git {args[0]} failed for {self.config.name}: {err.strip()}")
        return result.stdout.strip()

    def sync_to_latest(self) -> str:
        """Clone on first run, fetch and hard reset afterwards. Returns HEAD commit."""
        if not (self.path / ".git").exists():
            log.info("Cloning %s", self.config.url)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._git("clone", "--branch", self.config.branch, "--single-branch",
                      self.config.url, str(self.path), cwd=self.path.parent, auth=True)
        else:
            self._git("fetch", "origin", self.config.branch, auth=True)
            self._git("reset", "--hard", f"origin/{self.config.branch}")
        return self.head_commit()

    def head_commit(self) -> str:
        return self._git("rev-parse", "HEAD")

    def remote_head(self) -> str:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        out = self._git("ls-remote", self.config.url, f"refs/heads/{self.config.branch}",
                        cwd=self.path.parent, auth=True)
        return out.split()[0] if out else ""

    def changed_files(self, old: str, new: str) -> tuple[list[str], list[str]]:
        """(added_or_modified, deleted) between two commits."""
        out = self._git("-c", "core.quotepath=off", "diff", "--name-status",
                        "--no-renames", old, new)
        changed, removed = [], []
        for line in out.splitlines():
            status, path = line.split("\t", 1)
            if not is_indexable(path):
                continue
            (removed if status.startswith("D") else changed).append(path)
        return changed, removed

    # ---------- file access ----------
    def _iter_paths(self) -> Iterator[str]:
        for root, dirs, files in os.walk(self.path):
            dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
            for name in files:
                rel = Path(root, name).relative_to(self.path).as_posix()
                if is_indexable(rel):
                    yield rel

    def scan_hashes(self) -> dict[str, str]:
        """path -> sha256 for every indexable file (cheap: no embedding)."""
        hashes: dict[str, str] = {}
        for rel in self._iter_paths():
            data = (self.path / rel).read_bytes()
            if len(data) <= self._max_bytes:
                hashes[rel] = hashlib.sha256(data).hexdigest()
        return hashes

    def read_file(self, rel_path: str) -> Optional[tuple[str, str]]:
        """Returns (content, sha256) or None if missing, binary, too large or excluded."""
        if not is_indexable(rel_path):
            return None
        full = self.path / rel_path
        if not full.is_file():
            return None
        data = full.read_bytes()
        if len(data) > self._max_bytes:
            return None
        try:
            return data.decode("utf-8"), hashlib.sha256(data).hexdigest()
        except UnicodeDecodeError:
            return None