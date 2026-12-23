"""The library's front door. Every CLI command is one method here, and every result is JSON-ready."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import httpx
from filelock import FileLock, Timeout

from . import credits, lockfile
from .catalog import Catalog, search
from .config import Settings
from .errors import ChecksumError, HubError, NotFoundError, SourceError, UsageError
from .http import PARALLEL_DOWNLOADS, Http
from .index import DamagedIndexError, Index
from .models import (
    ASSET_SCHEMA,
    TYPES,
    CatalogEntry,
    Download,
    FileSpec,
    License,
    Plan,
    Request,
    is_safe_path,
    parse_maps,
    parse_resolution,
    split_id,
)
from .providers.base import Provider, attribution
from .storage import AssetStore, digest, folder_size

GC_WARNING = (
    "Scenes that use these files will show missing textures until you run `asset3d-hub sync`. "
    "Projects it doesn't know about, such as those of other users or machines, can't be checked."
)
PathLike = str | os.PathLike[str]


class ReplacedError(ChecksumError):
    """The source has a different file now, so a version in a lockfile can't be restored."""


class DamagedArchiveError(ChecksumError):
    """What was downloaded isn't a readable zip. That says nothing about what the source offers."""


class Hub:
    """One library. Holds no global state, so a process can use several with different settings.

    ``app_name`` is your product's name, such as ``MyApp`` or ``MyApp/1.2``. It is added to the User-Agent
    that sources see. ``progress`` receives short messages while assets download.
    """

    def __init__(
        self,
        *,
        essentials: PathLike | None = None,
        assets: PathLike | None = None,
        blender: PathLike | None = None,
        app_name: str | None = None,
        progress: Callable[[str], None] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.settings = Settings(essentials=essentials, assets=assets, blender=blender, app_name=app_name)
        self._progress = progress or (lambda message: None)
        self._transport = transport
        self._providers: dict[str, Provider] = {}
        self._http: dict[str, Http] = {}
        self._catalogs: dict[str, Catalog] = {}
        self._opened: tuple[AssetStore, Index] | None = None
        self._load_warnings: list[str] = []
        cache = self.settings.essentials / "cache"
        for point in sorted(entry_points(group="asset3d_hub.providers"), key=lambda p: p.name):
            try:
                provider: Provider = point.load()(cache / point.name)
            except Exception as exc:  # a broken plugin must not break the others
                self._load_warnings.append(f"Could not load the source {point.name!r}: {exc}")
                continue
            self._providers[provider.name] = provider
            self._http[provider.name] = Http(provider.label, self.settings.app_name, transport)
            self._catalogs[provider.name] = Catalog(provider, self._http[provider.name], cache / point.name)

    def close(self) -> None:
        for http in self._http.values():
            http.close()
        self._close_library()

    def _close_library(self) -> None:
        if self._opened:
            self._opened[1].close()
            self._opened = None

    def __enter__(self) -> Hub:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # Shared helpers

    def _library(self) -> tuple[AssetStore, Index]:
        """Open the assets folder and index, or fail if the folder isn't available."""
        if self._opened is None:
            store = AssetStore(self.settings.assets, self.settings.assets_is_default)
            index = Index(self.settings.essentials / "index.sqlite3", store.root)
            try:
                store.open(index.count())
                if not index.count():  # perhaps a library from elsewhere, or one that wasn't mounted before
                    index.rebuild(store.scan())
            except BaseException:
                index.close()
                raise
            self._opened = (store, index)
        return self._opened

    @contextmanager
    def _pool(self, workers: int) -> Iterator[ThreadPoolExecutor]:
        """Threads that stop soon after Ctrl-C, instead of finishing their downloads first."""
        interrupted = False
        try:
            with ThreadPoolExecutor(workers) as pool:
                try:
                    yield pool
                except KeyboardInterrupt:
                    interrupted = True
                    for http in self._http.values():
                        http.cancel()
                    pool.shutdown(wait=False, cancel_futures=True)
                    raise
        finally:
            if interrupted:
                for http in self._http.values():
                    http.resume()

    def _provider(self, name: str) -> Provider:
        if name not in self._providers:
            raise UsageError(f"Unknown source {name!r}.", choices=sorted(self._providers))
        return self._providers[name]

    def _credited(self, asset_id: str, item: dict[str, Any]) -> dict[str, Any]:
        provider = self._providers.get(asset_id.partition(":")[0])
        return (
            {**item, "source_credit": provider.source_credit} if provider and provider.source_credit else item
        )

    def _entry(self, asset_id: str, warnings: list[str]) -> CatalogEntry:
        source, _ = split_id(asset_id)
        self._provider(source)
        entry = self._catalogs[source].entries(warnings).get(asset_id)
        if entry is None:
            raise NotFoundError(f"There is no asset {asset_id}. Use search to find ids.", id=asset_id)
        return entry

    def _page_url(self, asset_id: str) -> str | None:
        provider = self._providers.get(asset_id.partition(":")[0])
        return provider.page_url(asset_id) if provider else None

    def _file_lock(self, target: Path) -> FileLock:
        """A lock for a project or scene, kept in ``essentials`` so it doesn't clutter the project."""
        folder = self.settings.essentials / "locks"
        folder.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(os.path.normcase(target).encode()).hexdigest()[:24]
        return FileLock(folder / f"{key}.lock")

    @contextmanager
    def _asset_lock(self, asset_id: str, http: Http) -> Iterator[None]:
        """Wait for other commands to finish with an asset, in steps so that Ctrl-C works while waiting."""
        lock = self._library()[0].lock(asset_id)
        waiting = False
        while True:
            http.stop_if_cancelled()
            try:
                lock.acquire(timeout=0.5 if waiting else 0)
                break
            except Timeout:
                if not waiting:
                    self._progress(f"Waiting for another download of {asset_id}")
                waiting = True
        try:
            yield
        finally:
            lock.release()

    # Search

    def search(
        self,
        query: str = "",
        *,
        type: str | None = None,
        source: str | None = None,
        limit: int = 20,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Search every source's catalogue. A source that fails is reported as a warning if others work."""
        if type is not None and type not in TYPES:
            raise UsageError(f"Unknown type {type!r}.", choices=list(TYPES))
        if limit < 1:
            raise UsageError("The limit must be at least 1.")
        names = [self._provider(source).name] if source else list(self._providers)
        warnings = list(self._load_warnings)
        entries: list[CatalogEntry] = []
        failures: list[HubError] = []

        def load(name: str) -> tuple[list[CatalogEntry], list[str], HubError | None]:
            notes: list[str] = []
            try:
                return list(self._catalogs[name].entries(notes, refresh).values()), notes, None
            except HubError as exc:
                return [], notes, exc

        with self._pool(max(len(names), 1)) as pool:
            for found, notes, failure in pool.map(load, names):
                entries += found
                warnings += notes
                if failure:
                    failures.append(failure)
                    warnings.append(failure.message)
        if failures and not entries:
            raise SourceError(" ".join(f.message for f in failures))
        results = [
            self._credited(
                e.id,
                {
                    "id": e.id,
                    "type": e.type,
                    "name": e.name,
                    "license": e.license.spdx,
                    "resolutions": e.resolutions,
                    "size_m": e.size_m,
                    "tags": e.tags,
                    "page_url": e.page_url,
                    "thumbnail_url": e.thumbnail_url,
                },
            )
            for e in search(query, entries, type, limit)
        ]
        return {"query": query, "results": results, "warnings": warnings}

    # Download

    def get(
        self,
        ids: str | Iterable[str],
        *,
        res: str | None = None,
        format: str | None = None,
        maps: Iterable[str] | None = None,
        project: PathLike | None = None,
    ) -> dict[str, Any]:
        """Make sure assets are in the library. With ``project``, also update its lockfile and credits."""
        folder = self._writable_project(project) if project is not None else None
        ids = unique(ids)
        with self._library()[0].using(ids):
            fetched, warnings = self._fetch_all(ids, res, format, maps)
            out: dict[str, Any] = {
                "assets": [self._report(*item) for item in fetched],
                "downloaded_bytes": sum(item[3] for item in fetched),
            }
            if folder:
                out |= self._add_to_project(folder, fetched)
        return {**out, "warnings": warnings}

    def _fetch_all(
        self, ids: list[str], res: str | None, format: str | None, maps: Iterable[str] | None
    ) -> tuple[list[tuple[Path, dict[str, Any], list[dict[str, Any]], int]], list[str]]:
        if not ids:
            raise UsageError("No asset ids given.")
        maps = [maps] if isinstance(maps, str) else list(maps) if maps is not None else None
        request = Request(
            parse_resolution(res) if res else None,
            format.lower().lstrip(".") if format else None,
            parse_maps(maps) if maps is not None else None,
        )
        warnings = list(self._load_warnings)
        entries = [self._entry(asset_id, warnings) for asset_id in ids]

        def fetch(entry: CatalogEntry) -> tuple[Path, dict[str, Any], list[dict[str, Any]], int]:
            return self._fetch(entry, request, warnings)

        with self._pool(PARALLEL_DOWNLOADS) as pool:
            fetched = list(pool.map(fetch, entries))
        for _, manifest, used, _ in fetched:
            if missing := missing_maps(maps, used):
                warnings.append(
                    f"{manifest['id']} doesn't have these maps at this resolution and format: "
                    f"{', '.join(missing)}."
                )
        return fetched, warnings

    def _fetch(
        self, entry: CatalogEntry, request: Request, warnings: list[str]
    ) -> tuple[Path, dict[str, Any], list[dict[str, Any]], int]:
        """Returns the asset's folder, manifest, the files matching the request, and bytes downloaded."""
        provider = self._provider(split_id(entry.id)[0])
        http = self._http[provider.name]
        store, index = self._library()
        with self._asset_lock(entry.id, http):
            plan = provider.plan(http, entry, request)
            try:
                result = self._satisfy(provider, http, entry, request, plan)
            except ChecksumError:
                # Usually the asset was updated after its catalogue entry was cached. Look again, once.
                shutil.rmtree(store.temp_dir(entry.id), ignore_errors=True)
                plan = provider.plan(http, entry, request, fresh=True)
                result = self._satisfy(provider, http, entry, request, plan)
            warnings += plan.warnings
            folder, manifest, files, _ = result
            index.add(folder, manifest)
            index.touch(entry.id, manifest["revision"])
        return result

    def _satisfy(
        self, provider: Provider, http: Http, entry: CatalogEntry, request: Request, plan: Plan
    ) -> tuple[Path, dict[str, Any], list[dict[str, Any]], int]:
        store, _ = self._library()
        revision = plan.revision
        if revision is None:  # unknown until downloaded, unless we already have the same archive
            urls = {d.url for d in plan.downloads}
            for folder, existing in store.revisions(entry.id, entry.type):
                archives = existing.get("archives", {})
                # Only if it has every file: one from today's archive might not belong with the others.
                if urls <= set(archives) and all(
                    self._present(store, folder, existing, spec)
                    for url in urls
                    for spec in provider.members(entry, request, url, archives[url]["members"])
                ):
                    revision = existing["revision"]
                    break
        manifest = store.load(store.asset_dir(entry.id, entry.type, revision)) if revision else None

        wanted: list[FileSpec] = []
        todo: list[tuple[Download, list[FileSpec] | None]] = []
        for download in plan.downloads:
            if download.file:
                specs = [download.file]
            elif manifest and download.url in manifest.get("archives", {}):
                members = manifest["archives"][download.url]["members"]
                specs = provider.members(entry, request, download.url, members)
            else:
                todo.append((download, None))
                continue
            wanted += specs
            folder = store.asset_dir(entry.id, entry.type, revision or "")
            missing = [s for s in specs if not self._present(store, folder, manifest, s)]
            if missing:
                todo.append((download, missing))

        transferred = 0
        if todo:
            size = sum(d.bytes or 0 for d, _ in todo)
            self._progress(f"Downloading {entry.id} ({human_bytes(size)})")
            temp = store.temp_dir(entry.id)
            store.make_dir(temp)
            records: list[tuple[Path, dict[str, Any]]] = []
            unpacked: dict[str, Any] = {}

            def run(item: tuple[Download, list[FileSpec] | None]) -> Any:
                return self._download(provider, http, store, temp, entry, request, revision, *item)

            with self._pool(PARALLEL_DOWNLOADS) as pool:
                for count, found, specs, archive, final_revision in pool.map(run, todo):
                    transferred += count
                    records += found
                    unpacked |= archive
                    revision = revision or final_revision
                    wanted += [s for s in specs if s not in wanted]
            assert revision
            manifest = self._install(store, entry, provider, revision, records, unpacked)
            shutil.rmtree(temp, ignore_errors=True)
        assert manifest and revision
        by_path = {f["path"]: f for f in manifest["files"]}
        return (
            store.asset_dir(entry.id, entry.type, revision),
            manifest,
            [by_path[s.path] for s in wanted],
            transferred,
        )

    @staticmethod
    def _present(store: AssetStore, folder: Path, manifest: dict[str, Any] | None, spec: FileSpec) -> bool:
        if manifest is None:
            return False
        record = next((f for f in manifest["files"] if f["path"] == spec.path), None)
        return (
            record is not None
            and record["url"] == spec.url
            and (spec.bytes is None or spec.bytes == record["bytes"])
            and store.has_file(folder, record)
        )

    def _download(
        self,
        provider: Provider,
        http: Http,
        store: AssetStore,
        temp: Path,
        entry: CatalogEntry,
        request: Request,
        revision: str | None,
        download: Download,
        missing: list[FileSpec] | None,
    ) -> tuple[int, list[tuple[Path, dict[str, Any]]], list[FileSpec], dict[str, Any], str | None]:
        """Fetch and verify one URL. Returns bytes, verified files, their specs, archive info, revision."""
        part = temp / f"{hashlib.sha256(download.url.encode()).hexdigest()[:16]}.part"
        count, final_url = http.download(download.url, part, download.bytes)
        if download.file:
            sha256, md5 = digest(part, "sha256", "md5")
            if download.md5 and md5 != download.md5:
                part.unlink()
                raise ChecksumError(
                    f"{download.url} doesn't match the MD5 that {provider.label} lists.",
                    url=download.url,
                    expected_md5=download.md5,
                    actual_md5=md5,
                )
            record = download.file.to_manifest(part.stat().st_size, sha256)
            return count, [(part, record)], [download.file], {}, None

        actual = provider.revision_from(entry.id, final_url)
        if revision and actual and actual != revision:
            part.unlink()
            raise ChecksumError(f"{entry.id} changed at the source during the download.", id=entry.id)
        if revision is None:
            actual = actual or digest(part, "sha256")[0][:12]
        names = archive_members(part)
        specs = missing if missing is not None else provider.members(entry, request, download.url, names)
        files = extract(part, temp, specs)
        info = {download.url: {"bytes": part.stat().st_size, "members": names}}
        part.unlink()
        return count, files, specs, info, actual

    def _install(
        self,
        store: AssetStore,
        entry: CatalogEntry,
        provider: Provider,
        revision: str,
        records: list[tuple[Path, dict[str, Any]]],
        archives: dict[str, Any],
    ) -> dict[str, Any]:
        """Move verified files into place, then record them. The manifest is always written last."""
        folder = store.asset_dir(entry.id, entry.type, revision)
        manifest = store.load(folder) or new_manifest(entry, provider.label, revision)
        for temp, record in records:
            store.install(temp, store.file_path(folder, record["path"]))
        files = {f["path"]: f for f in manifest["files"] if store.has_file(folder, f)}
        files |= {record["path"]: record for _, record in records}
        manifest["files"] = [files[path] for path in sorted(files)]
        if archives:
            manifest["archives"] = {**manifest.get("archives", {}), **archives}
        store.save(folder, manifest)
        return manifest

    def _report(
        self, folder: Path, manifest: dict[str, Any], used: list[dict[str, Any]], downloaded: int
    ) -> dict[str, Any]:
        """The manifest plus absolute paths, and ``selected``: role to path for what this request matched."""
        store, _ = self._library()

        def absolute(file: dict[str, Any]) -> str:
            return str(store.file_path(folder, file["path"]))

        selected: dict[str, str] = {}
        for file in used:
            role = map_name(file)
            if role == "other":
                role = f"other:{file.get('source_key', file['path'])}"
            if role != "dependency":
                selected[role] = absolute(file)
        out = {k: v for k, v in manifest.items() if k != "archives"}
        out["files"] = [{**f, "absolute_path": absolute(f)} for f in manifest["files"]]
        out |= {"directory": str(folder), "selected": selected, "downloaded_bytes": downloaded}
        return self._credited(manifest["id"], out)

    # Projects

    @staticmethod
    def _project_dir(project: PathLike) -> Path:
        path = Path(os.path.abspath(Path(project).expanduser()))  # noqa: PTH100
        if not path.is_dir():
            raise UsageError(f"The project folder {path} does not exist.")
        return path

    def _writable_project(self, project: PathLike) -> Path:
        """The project folder, once it's clear that its files can be updated, so nothing is left half done."""
        folder = self._project_dir(project)
        check_writable(folder)
        lockfile.read(folder)
        credits.check(folder)
        return folder

    def _add_to_project(
        self, project: Path, fetched: list[tuple[Path, dict[str, Any], list[dict[str, Any]], int]]
    ) -> dict[str, Any]:
        with self._file_lock(project):
            entries = [lockfile.entry(manifest, used) for _, manifest, used, _ in fetched]
            data = lockfile.merge(lockfile.read(project), entries)
            lockfile.write(project, data)
            credits_file = credits.write(project, credits.rows(data, self._page_url))
        self._library()[1].record_project(project, [(a["id"], a["revision"]) for a in data["assets"]])
        return {
            "project": str(project),
            "lockfile": str(project / lockfile.FILENAME),
            "credits": str(credits_file),
        }

    def _read_project(self, project: PathLike) -> tuple[Path, dict[str, Any]]:
        folder = self._project_dir(project)
        data = lockfile.read(folder)
        if data is None:
            raise NotFoundError(f"There is no {lockfile.FILENAME} in {folder}.", project=str(folder))
        return folder, data

    def credits(self, project: PathLike = ".") -> dict[str, Any]:
        """Write ``CREDITS.md`` from the project's lockfile."""
        folder, data = self._read_project(project)
        with self._file_lock(folder):
            items = credits.rows(data, self._page_url)
            path = credits.write(folder, items)
        return {
            "project": str(folder),
            "credits": str(path),
            "assets": [self._credited(i["id"], i) for i in items],
            "warnings": list(self._load_warnings),
        }

    def sync(self, project: PathLike = ".", *, drop_replaced: bool = False) -> dict[str, Any]:
        """Restore every file in the project's lockfile that is missing or damaged, and check its checksum.

        If some assets can't be restored, the others still are, and then an error lists the failures. With
        ``drop_replaced``, versions that the source no longer has are removed from the lockfile instead.
        """
        folder, data = self._read_project(project)
        store, index = self._library()
        out: dict[str, Any] = {
            "project": str(folder),
            "checked_files": 0,
            "restored": [],
            "downloaded_bytes": 0,
            "dropped": [],
        }
        failures: list[tuple[dict[str, Any], HubError]] = []

        def restore(asset: dict[str, Any]) -> tuple[list[str], int] | HubError:
            if (source := split_id(asset["id"])[0]) not in self._providers:
                return UsageError(f"{asset['id']} can't be restored: the source {source!r} isn't installed.")
            try:
                return self._sync_asset(asset)
            except (ChecksumError, SourceError) as exc:
                return exc

        with store.using(a["id"] for a in data["assets"]):
            with self._pool(PARALLEL_DOWNLOADS) as pool:
                results = list(pool.map(restore, data["assets"]))
            for asset, result in zip(data["assets"], results, strict=True):
                if isinstance(result, HubError):
                    gone = isinstance(result, ReplacedError) or result.details.get("status") in (404, 410)
                    if gone and drop_replaced:
                        out["dropped"].append({"id": asset["id"], "revision": asset["revision"]})
                    else:
                        failures.append((asset, result))
                    continue
                restored, count = result
                out["checked_files"] += len(asset["files"])
                out["restored"] += [{"id": asset["id"], "path": path} for path in restored]
                out["downloaded_bytes"] += count
            warnings = list(self._load_warnings)
            if out["dropped"]:
                data = self._drop_from_project(folder, out["dropped"])
                warnings.append(
                    "Scenes that use the dropped versions may miss textures. Import those assets again."
                )
            index.record_project(folder, [(a["id"], a["revision"]) for a in data["assets"]])
        if failures:
            raise sync_error(failures, out)
        return {**out, "warnings": warnings}

    def _drop_from_project(self, folder: Path, dropped: list[dict[str, str]]) -> dict[str, Any]:
        with self._file_lock(folder):
            _, data = self._read_project(folder)  # another command may have added to it by now
            credits.check(folder)
            data = lockfile.without(data, {(d["id"], d["revision"]) for d in dropped})
            lockfile.write(folder, data)
            credits.write(folder, credits.rows(data, self._page_url))
        return data

    def _sync_asset(self, asset: dict[str, Any]) -> tuple[list[str], int]:
        store, index = self._library()
        asset_id, revision = asset["id"], asset["revision"]
        provider = self._provider(split_id(asset_id)[0])
        http = self._http[provider.name]
        folder = store.asset_dir(asset_id, asset["type"], revision)
        with self._asset_lock(asset_id, http):
            manifest = store.load(folder)
            recorded = {f["path"]: f["sha256"] for f in manifest["files"]} if manifest else {}
            by_url: dict[str, list[dict[str, Any]]] = {}
            for file in asset["files"]:
                if not provider.owns_file(asset_id, file):
                    raise UsageError(
                        f"The lockfile lists a file that isn't from {asset_id}: {file['url']}",
                        url=file["url"],
                    )
                path = store.file_path(folder, file["path"])
                actual = digest(path, "sha256")[0] if path.is_file() else None
                if actual == file["sha256"]:
                    continue
                if actual and actual == recorded.get(file["path"]):
                    # Our copy is intact, so the lockfile is what's wrong. Other projects rely on this file.
                    raise ChecksumError(
                        f"The lockfile's checksum for {file['path']} of {asset_id} doesn't match the "
                        "library's copy, which is undamaged. Nothing was changed.",
                        id=asset_id,
                        path=file["path"],
                        expected_sha256=file["sha256"],
                        actual_sha256=actual,
                    )
                by_url.setdefault(file["url"], []).append(file)
            transferred = 0
            restored = [f["path"] for files in by_url.values() for f in files]
            unlisted = [f for f in asset["files"] if f["path"] not in recorded and f["path"] not in restored]
            if by_url or unlisted:
                entry = self._entry_for_lock(asset, provider)
            if by_url:
                self._progress(f"Restoring {len(restored)} files of {asset_id}")
                temp = store.temp_dir(asset_id)
                store.make_dir(temp)
                records: list[tuple[Path, dict[str, Any]]] = []
                archives: dict[str, Any] = {}
                # One after the other, because the first may fetch and cache a list that the rest need.
                specs = {
                    url: [provider.describe(http, asset_id, asset["type"], f) for f in files]
                    for url, files in by_url.items()
                }

                def run(url: str) -> tuple[int, list[tuple[Path, dict[str, Any]]], dict[str, Any]]:
                    part = temp / f"{hashlib.sha256(url.encode()).hexdigest()[:16]}.part"
                    resumed = part.exists()
                    try:
                        return self._restore(http, part, asset, url, by_url[url], specs[url])
                    except ChecksumError:
                        part.unlink(missing_ok=True)
                        if not resumed:
                            raise
                        # What was resumed may have been from another version, so start again, once.
                        return self._restore(http, part, asset, url, by_url[url], specs[url])

                with self._pool(PARALLEL_DOWNLOADS) as pool:
                    for count, found, archive in pool.map(run, by_url):
                        transferred += count
                        records += found
                        archives |= archive
                manifest = self._install(store, entry, provider, revision, records, archives)
                shutil.rmtree(temp, ignore_errors=True)
            if unlisted:  # intact files whose manifest is gone, so write it again
                manifest = manifest or new_manifest(entry, provider.label, revision)
                for file in unlisted:
                    spec = provider.describe(http, asset_id, asset["type"], file)
                    size = store.file_path(folder, file["path"]).stat().st_size
                    manifest["files"].append(spec.to_manifest(size, file["sha256"]))
                manifest["files"].sort(key=lambda f: f["path"])
                store.save(folder, manifest)
            assert manifest
            index.add(folder, manifest)
            index.touch(asset_id, revision)
        return restored, transferred

    def _restore(
        self,
        http: Http,
        part: Path,
        asset: dict[str, Any],
        url: str,
        files: list[dict[str, Any]],
        specs: list[FileSpec],
    ) -> tuple[int, list[tuple[Path, dict[str, Any]]], dict[str, Any]]:
        """Download one lockfile URL and prove that the result is what the lockfile describes."""
        in_archive = any(f.get("archive_member") for f in files)
        replaced = f"The source has replaced {asset['id']}, so the version in the lockfile can't be restored."
        try:
            count, _ = http.download(url, part, None if in_archive else files[0]["bytes"])
            archive: dict[str, Any] = {}
            if in_archive:
                names = archive_members(part)
                archive = {url: {"bytes": part.stat().st_size, "members": names}}
                found = extract(part, part.parent, specs)
                part.unlink()
            else:
                found = [(part, specs[0].to_manifest(part.stat().st_size, digest(part, "sha256")[0]))]
        except DamagedArchiveError as exc:
            raise ChecksumError(f"{asset['id']} can't be restored. {exc.message}", id=asset["id"]) from exc
        except ChecksumError as exc:
            raise ReplacedError(f"{replaced} {exc.message}", id=asset["id"], **exc.details) from exc
        for (_, record), file in zip(found, files, strict=True):
            if record["sha256"] != file["sha256"]:
                raise ReplacedError(
                    f"{replaced} The checksum of {file['path']} doesn't match.",
                    id=asset["id"],
                    path=file["path"],
                    expected_sha256=file["sha256"],
                    actual_sha256=record["sha256"],
                )
        return count, found, archive

    def _entry_for_lock(self, asset: dict[str, Any], provider: Provider) -> CatalogEntry:
        """Details for a new manifest: from the catalogue, or else from what the lockfile says."""
        try:
            return self._entry(asset["id"], [])
        except (NotFoundError, SourceError):
            parsed = credits.parse_attribution(asset["attribution"])
            authors = [{"name": parsed["author"]}] if parsed["author"] not in ("", parsed["source"]) else []
            page = provider.page_url(asset["id"])
            return CatalogEntry(
                asset["id"],
                asset["type"],
                parsed["name"],
                page,
                License(asset["license"], page),
                authors=authors,
            )

    # Engines

    def import_assets(
        self,
        ids: str | Iterable[str],
        into: PathLike,
        *,
        res: str | None = None,
        object: str | None = None,
        project: PathLike | None = None,
        engine: str = "blender",
    ) -> dict[str, Any]:
        """Download assets and add them to a scene, its project's lockfile and its credits."""
        scene = Path(os.path.abspath(Path(into).expanduser()))  # noqa: PTH100
        if scene.suffix.lower() != ".blend":
            raise UsageError(f"The scene must be a .blend file, not {scene.name}.")
        if scene.is_dir() or not scene.parent.is_dir():
            raise UsageError(
                f"The folder {scene.parent} does not exist."
                if not scene.is_dir()
                else f"{scene} is a folder."
            )
        if scene.is_symlink():
            raise UsageError(f"{scene} is a link. Give the real file instead: {scene.resolve()}")
        check_writable(scene.parent)
        folder = self._writable_project(project if project is not None else scene.parent)
        point = next(iter(entry_points(group="asset3d_hub.engines", name=engine)), None)
        if point is None:
            raise UsageError(f"Unknown engine {engine!r}.")
        ids = unique(ids)
        warnings: list[str] = []
        if object:
            types = [self._entry(asset_id, warnings).type for asset_id in ids]
            if types.count("material") != 1:
                raise UsageError("--object needs exactly one material among the ids.")
        program = point.load()(self.settings.blender)
        program.check(scene, object)
        with self._library()[0].using(ids):
            fetched, more = self._fetch_all(ids, res, None, None)
            warnings = list(dict.fromkeys(warnings + more))
            store, _ = self._library()
            assets = [
                {
                    **{k: manifest[k] for k in ("id", "name", "type", "revision", "size_m")},
                    "files": [{**f, "path": str(store.file_path(where, f["path"]))} for f in used],
                }
                for where, manifest, used, _ in fetched
            ]
            self._progress(f"Importing into {scene.name}")
            with self._file_lock(scene):
                result = program.import_assets(scene, assets, object)
            imported = []
            for item, (_, manifest, _, count) in zip(result["imported"], fetched, strict=True):
                extra = {"name": manifest["name"], "size_m": manifest["size_m"], "downloaded_bytes": count}
                imported.append(self._credited(item["id"], {**item, **extra}))
            return {
                "scene": str(scene),
                "backup": result["backup"],
                "created": result["created"],
                "assets": imported,
                "downloaded_bytes": sum(item[3] for item in fetched),
                **self._add_to_project(folder, fetched),
                "warnings": warnings + result["warnings"],
            }

    # Library

    def list(self) -> dict[str, Any]:
        """What is in the library. Looks at the disk, because other users can change a shared library."""
        store, index = self._library()
        index.rebuild(store.scan())
        assets = []
        for row in index.assets():
            row["path"] = str(store.root / row["path"])
            row.pop("root")
            assets.append(self._credited(row["id"], row))
        total = sum(a["bytes"] for a in assets)
        return {"assets": assets, "bytes": total, "warnings": list(self._load_warnings)}

    def reindex(self) -> dict[str, Any]:
        """Rebuild the index from the manifests on disk. A damaged index file is set aside first."""
        warnings = []
        try:
            store, index = self._library()
            index.check()
        except DamagedIndexError as exc:
            self._close_library()
            aside = set_aside(self.settings.essentials / "index.sqlite3")
            warnings.append(
                f"{exc.message.partition(' Run ')[0]} It was moved to {aside}. The record of which projects "
                "use which assets is lost: run `asset3d-hub sync` in each project before using gc."
            )
            store, index = self._library()
        found = list(store.scan())
        known = {folder / "asset.json" for folder, _ in found}
        for file in sorted(set(store.manifest_files()) - known):
            warnings.append(f"Ignored {file}, which is damaged or in the wrong folder.")
        return {"assets": index.rebuild(found), "path": str(store.root), "warnings": warnings}

    def gc(
        self,
        *,
        unused_for: str | float | None = None,
        id: str | None = None,
        partial: bool = False,
        include_used: bool = False,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Plan a cleanup and, only with ``apply``, carry it out.

        ``partial`` cleans up unfinished downloads and nothing else. Otherwise the plan covers downloaded
        assets, narrowed by ``id`` and by ``unused_for`` (such as ``30d``, or seconds).
        """
        if partial and (id or unused_for is not None or include_used):
            raise UsageError("--partial can't be combined with the options that select assets.")
        store, index = self._library()
        out: dict[str, Any] = {"applied": apply, "delete": [], "skipped": [], "warnings": []}
        if partial:
            self._gc_partial(store, out, apply)
        else:
            self._gc_assets(store, index, out, unused_for, id, include_used, apply)
        out["freed_bytes"] = sum(item["bytes"] for item in out["delete"])
        if not partial:
            out["warnings"].append(GC_WARNING)
        return out

    def _gc_assets(
        self,
        store: AssetStore,
        index: Index,
        out: dict[str, Any],
        unused_for: str | float | None,
        asset_id: str | None,
        include_used: bool,
        apply: bool,
    ) -> None:
        if asset_id:
            split_id(asset_id)
        cutoff = time.time() - parse_age(unused_for) if unused_for is not None else None
        used_by = self._used_by(index)
        last_used = index.last_used()
        busy = store.in_use()
        found = [(d, m) for d, m in store.scan() if asset_id in (None, m["id"])]
        if asset_id and not found:
            raise NotFoundError(f"{asset_id} is not in the library.", id=asset_id)
        for folder, manifest in found:
            key = (manifest["id"], manifest["revision"])
            try:
                used_at = last_used.get(key) or (folder / "asset.json").stat().st_mtime
            except FileNotFoundError:
                continue  # another cleanup was faster
            size, count = folder_size(folder)
            item = {
                "id": key[0],
                "revision": key[1],
                "path": str(folder),
                "bytes": size,
                "files": count,
                "last_used": used_at,
                "used_by": used_by.get(key, []),
            }
            if item["id"] in busy:
                out["skipped"].append({**item, "reason": "in use by another process"})
            elif cutoff is not None and used_at > cutoff:
                out["skipped"].append({**item, "reason": "used recently"})
            elif item["used_by"] and not include_used:
                out["skipped"].append({**item, "reason": "used by a known project"})
            else:
                out["delete"].append(item)
        if not apply:
            return
        for item in list(out["delete"]):
            try:
                with store.lock(item["id"], timeout=0):
                    # Look again: a command may have started to use it since the plan was made.
                    key = (item["id"], item["revision"])
                    if key[0] in store.in_use() or index.last_used().get(key) != last_used.get(key):
                        raise Timeout(key[0])
                    if Path(item["path"]).is_dir():
                        store.remove(Path(item["path"]))
                    else:  # another cleanup was faster
                        out["delete"].remove(item)
            except Timeout:
                out["delete"].remove(item)
                out["skipped"].append({**item, "reason": "in use by another process"})
                continue
            index.remove(item["id"], item["revision"])

    @staticmethod
    def _gc_partial(store: AssetStore, out: dict[str, Any], apply: bool) -> None:
        for folder in store.partials():
            asset_id = folder.name.replace("__", ":", 1)
            size, count = folder_size(folder)
            item = {"path": str(folder), "bytes": size, "files": count}
            try:
                with store.lock(asset_id, timeout=0):
                    if apply:
                        shutil.rmtree(folder)
            except Timeout:
                out["skipped"].append({**item, "reason": "in use by another process"})
                continue
            out["delete"].append(item)

    @staticmethod
    def _used_by(index: Index) -> dict[tuple[str, str], list[str]]:
        """Which known projects use each asset. If a lockfile can't be read, trust what it said last time."""
        out: dict[tuple[str, str], list[str]] = {}
        for project, remembered in index.projects().items():
            try:
                data = lockfile.read(Path(project))
            except HubError:
                data = None
            used = {(a["id"], a["revision"]) for a in data["assets"]} if data else remembered
            for key in used:
                out.setdefault(key, []).append(project)
        return out

    # Settings and sources

    def config(self) -> dict[str, Any]:
        """Every setting with its value and where it came from."""
        return {
            "config_file": str(self.settings.config_file),
            "settings": self.settings.describe(),
            "warnings": [],
        }

    def config_set(self, key: str, value: str) -> dict[str, Any]:
        """Save a setting. An empty value restores the default. Paths apply to the next ``Hub``."""
        warnings = self.settings.set(key, value)
        self._close_library()
        out = self.config()
        out["warnings"] += warnings
        origin = out["settings"][key]["origin"]
        if value and origin in ("argument", "environment"):
            out["warnings"].append(f"The new value is saved, but the {origin} still overrides it.")
        return out

    def providers(self) -> dict[str, Any]:
        """The sources, and the state of each one's local catalogue."""
        items = []
        for name, provider in self._providers.items():
            catalog = self._catalogs[name]
            fetched = catalog.fetched_at()
            item = {"name": name, "label": provider.label, "catalog_fetched_at": fetched}
            if provider.source_credit:
                item["source_credit"] = provider.source_credit
            items.append(item)
        return {"providers": items, "warnings": list(self._load_warnings)}


def new_manifest(entry: CatalogEntry, label: str, revision: str) -> dict[str, Any]:
    return {
        "schema": ASSET_SCHEMA,
        "id": entry.id,
        "revision": revision,
        "type": entry.type,
        "name": entry.name,
        "tags": entry.tags,
        "source_url": entry.page_url,
        "license": {
            "spdx": entry.license.spdx,
            "url": entry.license.url,
            "attribution_required": entry.license.attribution_required,
            "attribution": attribution(entry.name, entry.authors, label, entry.license.spdx),
        },
        "authors": entry.authors,
        "size_m": entry.size_m,
        "files": [],
    }


def map_name(file: dict[str, Any]) -> str:
    """What ``maps`` calls this file's role."""
    directx = file["role"] == "normal" and file.get("normal_convention") == "directx"
    return "normal_dx" if directx else file["role"]


def missing_maps(asked: list[str] | None, used: list[dict[str, Any]]) -> list[str]:
    """Maps that were asked for by name but not found. ``default`` and ``all`` mean whatever there is."""
    found = {map_name(file) for file in used} | {"default", "all"}
    if "packed_arm" in found:
        found.add("roughness")  # fetched instead of a separate roughness map
    return [name for name in dict.fromkeys(m.strip().lower() for m in asked or []) if name not in found]


def sync_error(failures: list[tuple[dict[str, Any], HubError]], out: dict[str, Any]) -> HubError:
    """One error for every asset that couldn't be restored."""
    kinds = (ChecksumError, SourceError, UsageError)
    kind = next(k for k in kinds if any(isinstance(exc, k) for _, exc in failures))
    message = " ".join(exc.message for _, exc in failures)
    if any(isinstance(exc, ReplacedError) for _, exc in failures):
        message += " Import the asset again to get the new version, then run sync with --drop-replaced."
    details = dict(failures[0][1].details) if len(failures) == 1 else {}
    failed = [{"id": a["id"], "revision": a["revision"], "message": exc.message} for a, exc in failures]
    return kind(
        f"{message} Everything else in the lockfile is in place.",
        **{**details, "failed": failed, "restored": out["restored"], "dropped": out["dropped"]},
    )


def check_writable(folder: Path) -> None:
    if not os.access(folder, os.W_OK):
        raise UsageError(f"The folder {folder} is not writable.", path=str(folder))


def unique(ids: str | Iterable[str]) -> list[str]:
    return [ids] if isinstance(ids, str) else list(dict.fromkeys(ids))


def set_aside(database: Path) -> Path:
    """Rename a damaged SQLite file, and its journal files with it."""
    aside = database.with_name(f"{database.name}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
    for suffix in ("", "-wal", "-shm"):
        file = database.with_name(database.name + suffix)
        if file.exists():
            file.replace(aside.with_name(aside.name + suffix))
    return aside


def archive_members(archive: Path) -> list[str]:
    """Names of the files in a zip. One path that would escape the folder rejects the whole archive."""
    try:
        with zipfile.ZipFile(archive) as file:
            # orig_filename keeps what Python would quietly clean up, such as backslashes.
            names = [i.orig_filename for i in file.infolist() if not i.is_dir()]
    except (zipfile.BadZipFile, OSError) as exc:
        archive.unlink(missing_ok=True)
        raise DamagedArchiveError(f"The downloaded archive is damaged: {exc}") from exc
    for name in names:
        if not is_safe_path(name):
            archive.unlink(missing_ok=True)
            raise SourceError(f"The downloaded archive has an unsafe path: {name!r}.")
    return names


def check_unpacked_size(archive: Path, file: zipfile.ZipFile, members: list[str]) -> None:
    """Refuse a small zip that unpacks to something huge. zipfile stops at the sizes that are listed, but only
    with these two compression methods does it also limit how much it unpacks at a time."""
    for member in members:
        if file.getinfo(member).compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise SourceError(f"The downloaded archive uses an unsupported compression method for {member}.")
    size = sum(file.getinfo(member).file_size for member in members)
    if size > max(100 * archive.stat().st_size, 100 * 10**6):
        raise SourceError(f"The downloaded archive would unpack to {human_bytes(size)}, so it was refused.")


def extract(archive: Path, temp: Path, specs: list[FileSpec]) -> list[tuple[Path, dict[str, Any]]]:
    """Unpack only the given members. Reading a member to its end makes zipfile check its CRC."""
    out = []
    try:
        with zipfile.ZipFile(archive) as file:
            check_unpacked_size(archive, file, [spec.archive_member or spec.path for spec in specs])
            for number, spec in enumerate(specs):
                target = temp / f"{archive.stem}-{number}.member"
                sha256, size = hashlib.sha256(), 0
                target.unlink(missing_ok=True)
                with file.open(spec.archive_member or spec.path) as source, target.open("xb") as sink:
                    while chunk := source.read(1 << 20):
                        sha256.update(chunk)
                        size += len(chunk)
                        sink.write(chunk)
                out.append((target, spec.to_manifest(size, sha256.hexdigest())))
    except KeyError as exc:
        raise ChecksumError(f"The archive no longer has {exc}.") from exc
    except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
        archive.unlink(missing_ok=True)
        raise DamagedArchiveError(f"The downloaded archive is damaged: {exc}") from exc
    return out


def parse_age(value: str | float) -> float:
    """Seconds from ``30d``, ``12h``, ``2w`` or a number of seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    match = re.fullmatch(r"(\d+)([hdw])", value.strip().lower())
    if not match:
        raise UsageError(f"Invalid age {value!r}. Use a value such as 12h, 30d or 2w.")
    return int(match[1]) * {"h": 3600, "d": 86400, "w": 604800}[match[2]]


def human_bytes(size: float) -> str:
    for unit in ("B", "KB", "MB"):
        if size < 1000:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.1f} GB"
