"""The project's ``asset3d-hub.lock.json``. It has no absolute paths, so it can be committed."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .errors import UsageError
from .files import write_text
from .models import LOCK_SCHEMA, TYPES, is_safe_name, is_safe_path, split_id

FILENAME = "asset3d-hub.lock.json"


def read(project: Path) -> dict[str, Any] | None:
    """Read and check a lockfile. Other people may have written it, so nothing in it is trusted."""
    path = project / FILENAME
    refuse_symlink(path)
    try:
        data = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise UsageError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != LOCK_SCHEMA:
        raise UsageError(f"{path} is not a {LOCK_SCHEMA} file. A newer asset3d-hub may have written it.")
    try:
        for asset in data["assets"]:
            split_id(asset["id"])
            if asset["type"] not in TYPES or not is_safe_name(asset["revision"]):
                raise ValueError(f"bad type or revision for {asset['id']}")
            if not isinstance(asset["license"], str) or not isinstance(asset["attribution"], str):
                raise ValueError(f"bad licence or attribution for {asset['id']}")
            if not asset["files"]:
                raise ValueError(f"no files for {asset['id']}")
            for file in asset["files"]:
                if not is_safe_path(file["path"]) or not is_safe_path(file.get("archive_member", "x")):
                    raise ValueError(f"unsafe file path {file['path']!r}")
                if not isinstance(file["bytes"], int) or not isinstance(file["url"], str):
                    raise ValueError(f"bad size or URL for {file['path']}")
                if len(file["sha256"]) != 64:
                    raise ValueError(f"bad checksum for {file['path']}")
    except (KeyError, TypeError, AttributeError, ValueError, UsageError) as exc:
        reason = f"missing {exc}" if isinstance(exc, KeyError) else str(exc)
        raise UsageError(f"{path} is damaged: {reason}.") from exc
    return data


def entry(manifest: dict[str, Any], files: list[dict[str, Any]]) -> dict[str, Any]:
    """The lockfile entry for the files of an asset that a project uses."""
    keys = ("path", "url", "archive_member", "bytes", "sha256")
    return {
        "id": manifest["id"],
        "revision": manifest["revision"],
        "type": manifest["type"],
        "license": manifest["license"]["spdx"],
        "attribution": manifest["license"]["attribution"],
        "files": [{k: f[k] for k in keys if k in f} for f in files],
    }


def merge(data: dict[str, Any] | None, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Add entries. Two revisions of one asset stay separate, because older scenes still use the old one."""
    assets = {(a["id"], a["revision"]): a for a in (data or {}).get("assets", [])}
    for new in entries:
        key = (new["id"], new["revision"])
        files = {f["path"]: f for f in assets.get(key, {}).get("files", [])}
        files |= {f["path"]: f for f in new["files"]}
        assets[key] = {**new, "files": [files[p] for p in sorted(files)]}
    return {"schema": LOCK_SCHEMA, "assets": [assets[k] for k in sorted(assets)]}


def without(data: dict[str, Any], dropped: set[tuple[str, str]]) -> dict[str, Any]:
    return {**data, "assets": [a for a in data["assets"] if (a["id"], a["revision"]) not in dropped]}


def refuse_symlink(path: Path) -> None:
    """A project from someone else could link these files to private ones, to get them copied."""
    if path.is_symlink():
        raise UsageError(f"{path} is a symbolic link. Replace it with a regular file.")


def write(project: Path, data: dict[str, Any]) -> None:
    write_text(project / FILENAME, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
