"""The ``assets`` area: folder layout, manifests, locks and safe installation of files."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import stat
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from .errors import AssetsUnavailableError, HubError, UsageError
from .files import is_private, replace, write_text
from .models import TYPES, is_manifest, is_safe_name, is_safe_path, split_id

WORK_DIR = ".asset3d-hub"


class AssetStore:
    """Files under one ``assets`` folder.

    ``.asset3d-hub`` inside it holds locks and partial downloads. It also shows that the folder is really the
    library and not, say, the empty mount point of a disk that isn't mounted.
    """

    def __init__(self, root: Path, is_default: bool) -> None:
        self.root = root
        self.is_default = is_default

    def open(self, known_assets: int = 0) -> None:
        """Check the folder is usable. Only the default location is ever created."""
        if not self.root.is_dir():
            if not self.is_default or known_assets:
                raise AssetsUnavailableError(
                    f"The assets folder {self.root} is not available. If it is on another disk, mount it. "
                    "Otherwise create the folder or change the 'assets' setting.",
                    path=str(self.root),
                )
            self.root.mkdir(parents=True, exist_ok=True)
        work = self.root / WORK_DIR
        if not work.is_dir():
            if known_assets:
                raise AssetsUnavailableError(
                    f"The assets folder {self.root} should hold {known_assets} assets but has no library "
                    f"in it. Its disk may not be mounted. If you emptied it on purpose, create {work}.",
                    path=str(self.root),
                )
            try:
                self.make_dir(work)
            except OSError as exc:
                raise AssetsUnavailableError(
                    f"Cannot write to the assets folder {self.root}: {exc.strerror}.", path=str(self.root)
                ) from exc

    # Paths

    def asset_dir(self, asset_id: str, asset_type: str, revision: str) -> Path:
        source, name = split_id(asset_id)
        if asset_type not in TYPES or not is_safe_name(revision):
            raise ValueError(f"unsafe asset location: {asset_type!r}/{revision!r}")
        return self.root / source / asset_type / name / revision

    def file_path(self, asset_dir: Path, path: str) -> Path:
        if not is_safe_path(path):
            raise ValueError(f"unsafe file path: {path!r}")
        return asset_dir.joinpath("files", *path.split("/"))

    def temp_dir(self, asset_id: str) -> Path:
        """The folder for partial downloads of an asset. The name is stable so a later run can resume."""
        return self.root / WORK_DIR / "tmp" / asset_id.replace(":", "__")

    def lock(self, asset_id: str, timeout: float = -1) -> FileLock:
        return self._lock(self.root / WORK_DIR / "locks" / f"{asset_id.replace(':', '__')}.lock", timeout)

    def _lock(self, path: Path, timeout: float) -> FileLock:
        self.make_dir(path.parent)
        mode = 0o644 | (stat.S_IMODE(self.root.stat().st_mode) & 0o020)
        return FileLock(path, timeout=timeout, mode=mode)

    @contextmanager
    def using(self, asset_ids: Iterable[str]) -> Iterator[None]:
        """Keep ``gc`` in every process away from these assets, from before they are downloaded until the
        project's lockfile lists them.

        The list counts only while its lock is held, so one left by a crash has no effect.
        """
        record = self.root / WORK_DIR / "in-use" / f"{secrets.token_hex(8)}.json"
        lock_file, draft = record.with_suffix(".lock"), record.with_suffix(".tmp")
        try:
            with self._lock(lock_file, -1):
                try:
                    # Appears complete and readable, because another process may be looking right now.
                    draft.write_text(json.dumps(list(asset_ids)), "utf-8")
                    self.install(draft, record)
                    yield
                finally:
                    draft.unlink(missing_ok=True)
                    record.unlink(missing_ok=True)
        finally:
            lock_file.unlink(missing_ok=True)

    def in_use(self) -> set[str]:
        """Assets that a running command is working with."""
        found: set[str] = set()
        for record in (self.root / WORK_DIR / "in-use").glob("*.json"):
            lock_file = record.with_suffix(".lock")
            try:
                with self._lock(lock_file, 0):
                    record.unlink(missing_ok=True)  # left by a crash
                lock_file.unlink(missing_ok=True)
            except (Timeout, PermissionError):
                try:
                    found.update(json.loads(record.read_text("utf-8")))
                except FileNotFoundError:
                    continue  # finished just now
        return found

    # Permissions

    def make_dir(self, path: Path) -> None:
        """Create a folder and its parents below the root, sharing each with the root's group."""
        missing = []
        while path != self.root and not path.is_dir():
            missing.append(path)
            path = path.parent
        for folder in reversed(missing):
            try:
                folder.mkdir()
            except FileExistsError:
                continue
            self.share(folder)

    def share(self, path: Path) -> None:
        """Give the root's group the access it has on the root. Never takes access away."""
        if os.name != "posix":
            return
        root = self.root.stat()
        group = stat.S_IMODE(root.st_mode) & 0o070
        # Through a descriptor, so that nobody can swap in a link between the check and the change.
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(handle)
            mode, folder = stat.S_IMODE(info.st_mode), stat.S_ISDIR(info.st_mode)
            wanted = mode | (group if folder else group & 0o060)
            other_group = info.st_gid != root.st_gid
            if other_group and folder:
                wanted |= stat.S_ISGID  # what is created inside then gets the right group by itself
            if wanted == mode and not other_group:
                return
            if not folder and not is_private(info):
                raise HubError(f"Another user is changing {path}, so it was left alone.", path=str(path))
            if other_group:
                try:
                    os.fchown(handle, -1, root.st_gid)
                except OSError:
                    return  # we aren't in that group, and must not give access to a different one
            os.fchmod(handle, wanted)
        finally:
            os.close(handle)

    def install(self, temp: Path, final: Path) -> None:
        self.make_dir(final.parent)
        self.share(temp)
        replace(temp, final)

    # Manifests

    def load(self, asset_dir: Path) -> dict[str, Any] | None:
        try:
            data = json.loads((asset_dir / "asset.json").read_text("utf-8"))
        except (FileNotFoundError, NotADirectoryError, ValueError):
            return None
        return data if is_manifest(data) else None

    def save(self, asset_dir: Path, manifest: dict[str, Any]) -> None:
        self.make_dir(asset_dir)
        file = asset_dir / "asset.json"
        write_text(file, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
        self.share(file)

    def has_file(self, asset_dir: Path, record: dict[str, Any]) -> bool:
        try:
            return self.file_path(asset_dir, record["path"]).stat().st_size == record["bytes"]
        except (OSError, ValueError):
            return False

    def revisions(self, asset_id: str, asset_type: str) -> list[tuple[Path, dict[str, Any]]]:
        """Every revision of an asset on disk, newest first."""
        source, name = split_id(asset_id)
        parent = self.root / source / asset_type / name
        if not parent.is_dir():
            return []
        found = [(d, m) for d in parent.iterdir() if (m := self.load(d))]
        return sorted(found, key=lambda pair: (pair[0] / "asset.json").stat().st_mtime, reverse=True)

    def manifest_files(self) -> list[Path]:
        """Every ``asset.json``. Not a glob, which in some Python versions fails if a folder disappears."""
        folders = [self.root]
        for _ in range(4):  # source, type, name, revision
            folders = [child for folder in folders for child in _subfolders(folder)]
        return sorted(file for folder in folders if (file := folder / "asset.json").is_file())

    def scan(self) -> Iterator[tuple[Path, dict[str, Any]]]:
        """Every asset on disk whose manifest agrees with where it is."""
        for file in self.manifest_files():
            folder = file.parent
            manifest = self.load(folder)
            try:
                if manifest and folder == self.asset_dir(
                    manifest["id"], manifest["type"], manifest["revision"]
                ):
                    yield folder, manifest
            except (KeyError, ValueError, TypeError, AttributeError, UsageError):
                continue  # damaged, or moved here by hand

    # Removal

    def remove(self, asset_dir: Path) -> None:
        """Delete one revision folder, and its asset folder if nothing else is in it."""
        trash = self.root / WORK_DIR / "tmp" / f"trash-{os.getpid()}-{asset_dir.parent.name}-{asset_dir.name}"
        self.make_dir(trash.parent)
        asset_dir.replace(trash)
        shutil.rmtree(trash)
        try:
            asset_dir.parent.rmdir()
        except OSError:
            return

    def partials(self) -> list[Path]:
        folder = self.root / WORK_DIR / "tmp"
        return sorted(p for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []


def digest(path: Path, *names: str) -> list[str]:
    hashes = [hashlib.new(name, usedforsecurity=False) for name in names]
    with path.open("rb") as file:
        while chunk := file.read(1 << 20):
            for item in hashes:
                item.update(chunk)
    return [item.hexdigest() for item in hashes]


def folder_size(path: Path) -> tuple[int, int]:
    """Total bytes and number of files below a folder."""
    sizes = []
    for folder, _, names in os.walk(path):
        for name in names:
            with suppress(FileNotFoundError):  # another process may be cleaning up
                sizes.append(Path(folder, name).stat().st_size)
    return sum(sizes), len(sizes)


def _subfolders(folder: Path) -> list[Path]:
    """Skips hidden folders, such as our own, where things come and go while other commands run."""
    try:
        with os.scandir(folder) as entries:
            return [Path(e.path) for e in entries if not e.name.startswith(".") and e.is_dir()]
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return []
