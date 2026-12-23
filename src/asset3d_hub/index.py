"""The SQLite index in ``essentials``: what is in the library, when it was used, and by which projects.

The asset rows can always be rebuilt from the manifests. Projects and last-used times can't, so ``reindex``
keeps them.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .errors import HubError

_SCHEMA = """
CREATE TABLE IF NOT EXISTS assets (
    root TEXT NOT NULL, id TEXT NOT NULL, revision TEXT NOT NULL, type TEXT NOT NULL, name TEXT NOT NULL,
    path TEXT NOT NULL, bytes INTEGER NOT NULL, files INTEGER NOT NULL, resolutions TEXT NOT NULL,
    PRIMARY KEY (root, id, revision)
);
CREATE TABLE IF NOT EXISTS usage (
    root TEXT NOT NULL, id TEXT NOT NULL, revision TEXT NOT NULL, last_used REAL NOT NULL,
    PRIMARY KEY (root, id, revision)
);
CREATE TABLE IF NOT EXISTS projects (path TEXT PRIMARY KEY, assets TEXT NOT NULL, last_seen REAL NOT NULL);
"""


class DamagedIndexError(HubError):
    def __init__(self, path: Path, reason: object) -> None:
        super().__init__(
            f"The index {path} is damaged ({reason}). Run `asset3d-hub reindex` to replace it.",
            path=str(path),
        )


class Index:
    def __init__(self, path: Path, root: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        self._root = str(root)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, timeout=30, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        try:
            self._prepare()
        except sqlite3.DatabaseError as exc:
            self._db.close()
            raise self._explain(exc) from exc

    def _prepare(self) -> None:
        """Set up the file. SQLite's timeout doesn't cover switching to WAL, so wait here for other processes
        that are opening a new index at the same moment."""
        deadline = time.monotonic() + 30
        while True:
            try:
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.executescript(_SCHEMA)
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or time.monotonic() > deadline:
                    raise
                time.sleep(0.02)

    def close(self) -> None:
        self._db.close()

    def _run(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            try:
                return self._db.execute(sql, tuple(args)).fetchall()
            except sqlite3.DatabaseError as exc:
                raise self._explain(exc) from exc

    def _explain(self, exc: sqlite3.DatabaseError) -> Exception:
        """Tell a damaged file from other problems, such as a lock or a full disk."""
        return DamagedIndexError(self._path, exc) if type(exc) is sqlite3.DatabaseError else exc

    def check(self) -> None:
        """Read the whole file, and fail if any of it is damaged."""
        if (result := self._run("PRAGMA quick_check")[0][0]) != "ok":
            raise DamagedIndexError(self._path, result)

    def carry_over(self, source: Path) -> None:
        """Take in another index, which has been in use more recently than this one."""
        self._run("ATTACH DATABASE ? AS old", [str(source)])
        with self._lock:
            self._run("BEGIN IMMEDIATE")
            try:
                self._run("DELETE FROM main.assets WHERE root IN (SELECT root FROM old.assets)")
                self._run("INSERT INTO main.assets SELECT * FROM old.assets")
                for table in ("usage", "projects"):
                    self._run(f"INSERT OR REPLACE INTO main.{table} SELECT * FROM old.{table}")
                self._run("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        self._run("DETACH DATABASE old")

    # Assets

    def count(self) -> int:
        return self._run("SELECT count(*) AS n FROM assets WHERE root = ?", [self._root])[0]["n"]

    def assets(self) -> list[dict[str, Any]]:
        rows = self._run(
            "SELECT a.*, u.last_used FROM assets a LEFT JOIN usage u USING (root, id, revision) "
            "WHERE root = ? ORDER BY id, revision",
            [self._root],
        )
        return [{**dict(row), "resolutions": json.loads(row["resolutions"])} for row in rows]

    def _insert(self, folder: Path, manifest: dict[str, Any]) -> None:
        files = manifest["files"]
        resolutions = sorted(
            {f["resolution"] for f in files if f.get("resolution")}, key=lambda r: int(r[:-1])
        )
        self._run(
            "INSERT OR REPLACE INTO assets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self._root,
                manifest["id"],
                manifest["revision"],
                manifest["type"],
                manifest["name"],
                folder.relative_to(self._root).as_posix(),
                sum(f["bytes"] for f in files),
                len(files),
                json.dumps(resolutions),
            ),
        )

    def add(self, folder: Path, manifest: dict[str, Any]) -> None:
        with self._lock:
            self._insert(folder, manifest)

    def remove(self, asset_id: str, revision: str) -> None:
        for table in ("assets", "usage"):
            self._run(
                f"DELETE FROM {table} WHERE root = ? AND id = ? AND revision = ?",
                [self._root, asset_id, revision],
            )

    def rebuild(self, found: Iterable[tuple[Path, dict[str, Any]]]) -> int:
        found = list(found)
        with self._lock:
            self._run("BEGIN IMMEDIATE")
            try:
                self._run("DELETE FROM assets WHERE root = ?", [self._root])
                for folder, manifest in found:
                    self._insert(folder, manifest)
                self._run("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return len(found)

    def touch(self, asset_id: str, revision: str) -> None:
        self._run(
            "INSERT OR REPLACE INTO usage VALUES (?, ?, ?, ?)", [self._root, asset_id, revision, time.time()]
        )

    def last_used(self) -> dict[tuple[str, str], float]:
        rows = self._run("SELECT id, revision, last_used FROM usage WHERE root = ?", [self._root])
        return {(row["id"], row["revision"]): row["last_used"] for row in rows}

    # Projects

    def record_project(self, project: Path, used: Iterable[tuple[str, str]]) -> None:
        self._run(
            "INSERT OR REPLACE INTO projects VALUES (?, ?, ?)",
            [str(project), json.dumps(sorted(set(used))), time.time()],
        )

    def projects(self) -> dict[str, set[tuple[str, str]]]:
        rows = self._run("SELECT path, assets FROM projects ORDER BY path")
        return {row["path"]: {(a, r) for a, r in json.loads(row["assets"])} for row in rows}
