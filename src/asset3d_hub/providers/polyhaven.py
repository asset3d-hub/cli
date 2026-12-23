"""Poly Haven (https://polyhaven.com). API terms: https://github.com/Poly-Haven/Public-API"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from ..errors import SourceError, UsageError
from ..files import write_text
from ..http import Http
from ..models import (
    CatalogEntry,
    Download,
    FileSpec,
    License,
    Plan,
    Request,
    choose_resolution,
    color_space_for,
    is_safe_name,
    is_safe_path,
    resolution_key,
    split_id,
)
from .base import read_items

API = "https://api.polyhaven.com"
_TYPES = {"hdris": "hdri", "textures": "material", "models": "model"}
_ROLES = {
    "Diffuse": "base_color",
    "Rough": "roughness",
    "Metal": "metallic",
    "nor_gl": "normal",
    "nor_dx": "normal",
    "Displacement": "height",
    "AO": "ambient_occlusion",
    "arm": "packed_arm",
    "Opacity": "opacity",
    "opacity": "opacity",
    "alpha": "opacity",
    "Emission": "emission",
    "emission": "emission",
}
#: Ready-made scene files, which aren't maps.
_SCENES = ("blend", "gltf", "usd", "fbx", "mtlx")
#: Colour maps of materials without a "Diffuse", such as col1, col_01, coll1 and diff_png.
_COLOR = re.compile(r"(?:coll?_?(\d+)|diff_png)")
_LICENSE = License("CC0-1.0", "https://polyhaven.com/license")


class PolyHaven:
    name = "polyhaven"
    label = "Poly Haven"
    source_credit = "Powered by Poly Haven"

    def __init__(self, cache: Path) -> None:
        self._cache = cache

    # Catalogue

    def fetch_catalog(self, http: Http) -> list[CatalogEntry]:
        out = []
        for query, asset_type in _TYPES.items():
            items = http.get_json(f"{API}/assets", {"t": query}).items()
            out += read_items(
                [(name, asset_type, item) for name, item in items if is_safe_name(name)],
                lambda args: self._entry(*args),
            )
        return out

    def _entry(self, name: str, asset_type: str, item: dict[str, Any]) -> CatalogEntry:
        dimensions = item.get("dimensions") or []
        size = [round(float(mm) / 1000, 6) for mm in dimensions] if any(dimensions) else None
        return CatalogEntry(
            id=f"{self.name}:{name}",
            type=asset_type,
            name=item["name"],
            page_url=f"https://polyhaven.com/a/{name}",
            license=_LICENSE,
            tags=list(item.get("tags") or []),
            category=" ".join([item.get("category") or "", *(item.get("categories") or [])]).strip(),
            description=item.get("description") or "",
            resolutions=_resolutions(max(item.get("max_resolution") or [0]), asset_type),
            thumbnail_url=item.get("thumbnail_url"),
            popularity=int(item.get("download_count") or 0),
            authors=[{"name": who, "role": role} for who, role in (item.get("authors") or {}).items()],
            size_m=size,
            revision=item["files_hash"][:12],
        )

    # Files

    def _files(self, http: Http, name: str, revision: str | None) -> tuple[str, dict[str, Any]]:
        """The file list for an asset, cached per revision because a revision never changes."""
        if revision:
            try:
                return revision, json.loads(self._cache_file(name, revision).read_text("utf-8"))
            except (OSError, ValueError):
                pass
        # The catalogue can be a day old, so ask for the revision these files belong to.
        revision = str(http.get_json(f"{API}/info/{quote(name)}")["files_hash"])[:12]
        files = http.get_json(f"{API}/files/{quote(name)}")
        if not isinstance(files, dict) or not is_safe_name(revision):
            raise SourceError(f"{self.label} returned an unexpected file list for {name}.")
        path = self._cache_file(name, revision)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text(path, json.dumps(files, separators=(",", ":")))
        return revision, files

    def _cache_file(self, name: str, revision: str) -> Path:
        return self._cache / "files" / f"{name}-{revision}.json"

    def plan(self, http: Http, entry: CatalogEntry, request: Request, fresh: bool = False) -> Plan:
        name = split_id(entry.id)[1]
        revision, files = self._files(http, name, None if fresh else entry.revision)
        if entry.type == "hdri":
            specs, warning = self._hdri(entry.id, files, request)
        elif entry.type == "model":
            specs, warning = self._model(entry.id, files, request)
        else:
            specs, warning = self._material(entry.id, files, request)
        downloads = [Download(s.url, s.bytes, s.md5, s) for s in specs]
        return Plan(revision, downloads, [warning] if warning else [])

    def _hdri(
        self, asset_id: str, files: dict[str, Any], request: Request
    ) -> tuple[list[FileSpec], str | None]:
        if request.maps is not None:
            raise UsageError(f"{asset_id} is an HDRI. --maps only applies to materials.")
        fmt = request.format or "exr"
        tree = files.get("hdri") or {}
        _check_format(asset_id, fmt, {f for formats in tree.values() for f in formats})
        available = _sorted(r for r, formats in tree.items() if fmt in formats)
        resolution, warning = choose_resolution(asset_id, request.resolution, available)
        return [
            _spec(_basename(tree[resolution][fmt]), tree[resolution][fmt], "environment", resolution)
        ], warning

    def _material(
        self, asset_id: str, files: dict[str, Any], request: Request
    ) -> tuple[list[FileSpec], str | None]:
        fmt = request.format or "jpg"
        maps = {k: v for k, v in files.items() if k not in _SCENES and isinstance(v, dict)}
        roles = _roles(maps)
        wanted = {k: v for k, v in maps.items() if request.wants(*roles[k])}
        # If roughness is only in the packed map, use that.
        has_roughness = any(role == "roughness" for role, _ in roles.values())
        if request.wants("roughness") and not has_roughness and "arm" in maps:
            wanted["arm"] = maps["arm"]
        if not wanted:
            raise UsageError(f"{asset_id} has none of the requested maps.", available=_available_maps(maps))
        _check_format(
            asset_id, fmt, {f for tree in wanted.values() for formats in tree.values() for f in formats}
        )
        available = _sorted({r for tree in wanted.values() for r, formats in tree.items() if fmt in formats})
        resolution, warning = choose_resolution(asset_id, request.resolution, available)
        specs = []
        for key, tree in wanted.items():
            if item := tree.get(resolution, {}).get(fmt):
                specs.append(_map_spec(key, item, resolution, roles[key]))
        if request.wants("base_color"):
            notes = [warning, _color_note(asset_id, roles)]
            warning = " ".join(filter(None, notes)) or None
        return specs, warning

    def _model(
        self, asset_id: str, files: dict[str, Any], request: Request
    ) -> tuple[list[FileSpec], str | None]:
        if request.maps is not None:
            raise UsageError(f"{asset_id} is a model. --maps only applies to materials.")
        _check_format(asset_id, request.format or "gltf", {"gltf"} & set(files))
        tree = files["gltf"]
        resolution, warning = choose_resolution(asset_id, request.resolution, _sorted(tree))
        return list(_scene_specs(tree[resolution]["gltf"], resolution)), warning

    def members(self, entry: CatalogEntry, request: Request, url: str, names: list[str]) -> list[FileSpec]:
        raise NotImplementedError("Poly Haven has no archives")

    def revision_from(self, asset_id: str, final_url: str) -> str | None:
        return None

    # Lockfiles and credits

    def describe(self, http: Http, asset_id: str, asset_type: str, file: dict[str, Any]) -> FileSpec:
        name = split_id(asset_id)[1]
        path, url = file["path"], file["url"]
        for cached in sorted((self._cache / "files").glob(f"{name}-*.json")):
            try:
                specs = _all_specs(json.loads(cached.read_text("utf-8")), asset_type)
                match = next((s for s in specs if s.url == url and s.path == path), None)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            if match:
                match.bytes = match.md5 = None
                return match
        try:
            specs = _all_specs(self._files(http, name, None)[1], asset_type)
            match = next((s for s in specs if s.url == url and s.path == path), None)
        except (SourceError, KeyError, TypeError, AttributeError):
            match = None
        if match:
            match.bytes = match.md5 = None
            return match
        fmt = path.rpartition(".")[2].lower()
        found = re.search(r"_(\d+k)\.\w+$", path)
        role = {"hdri": "environment", "material": "other"}.get(asset_type, "dependency")
        if asset_type == "model" and fmt == "gltf":
            role = "scene"
        return FileSpec(
            path, url, role, fmt, resolution=found[1] if found else None, color_space=color_space_for(role)
        )

    def owns_file(self, asset_id: str, file: dict[str, Any]) -> bool:
        parts = urlsplit(file["url"])
        name = split_id(asset_id)[1]
        *folders, filename = unquote(parts.path).removeprefix("/").split("/")
        return (
            parts.scheme == "https"
            and parts.netloc == "dl.polyhaven.org"
            and not (parts.query or parts.fragment)
            and is_safe_path("/".join([*folders, filename]))
            and (name in folders or filename.startswith(name + "_"))
            and file["path"].rpartition("/")[2] == filename
        )

    def page_url(self, asset_id: str) -> str:
        return f"https://polyhaven.com/a/{split_id(asset_id)[1]}"


def _resolutions(pixels: int, asset_type: str) -> list[str]:
    """Estimate from the catalogue, which only gives the largest size. ``get`` uses the real file list."""
    steps = [k for k in (1, 2, 4, 8, 16) if k * 1024 <= pixels * 1.05]
    if asset_type == "hdri" and pixels // 1024 > 16:
        steps.append(pixels // 1024)
    return [f"{k}k" for k in steps]


def _sorted(resolutions: Any) -> list[str]:
    return sorted(resolutions, key=resolution_key)


def _check_format(asset_id: str, fmt: str, available: set[str]) -> None:
    if fmt not in available:
        raise UsageError(f"{asset_id} is not available as {fmt}.", available=sorted(available))


def _roles(keys: Iterable[str]) -> dict[str, tuple[str, str | None]]:
    """The role and normal convention of each map. Without a "Diffuse", the first colour version is used."""
    conventions = {"nor_gl": "opengl", "nor_dx": "directx"}
    roles = {key: (_ROLES.get(key, "other"), conventions.get(key)) for key in keys}
    if not any(role == "base_color" for role, _ in roles.values()) and (colors := _colors(roles)):
        roles[colors[0]] = ("base_color", None)
    return roles


def _colors(keys: Iterable[str]) -> list[str]:
    found = [(int(match[1] or 0), key) for key in keys if (match := _COLOR.fullmatch(key))]
    return [key for _, key in sorted(found)]


def _color_note(asset_id: str, roles: dict[str, tuple[str, str | None]]) -> str | None:
    used = next((key for key, (role, _) in roles.items() if role == "base_color"), None)
    if used is None:
        return f"{asset_id} has no colour map that asset3d-hub recognises."
    others = [key for key in _colors(roles) if key != used]
    if used in _colors(roles) and others:
        return (
            f"{asset_id} comes in several colours; using {used}. --maps other also gets {', '.join(others)}."
        )
    return None


def _available_maps(maps: dict[str, Any]) -> list[str]:
    return sorted({"normal_dx" if c == "directx" else r for r, c in _roles(maps).values()})


def _basename(item: dict[str, Any]) -> str:
    return unquote(urlsplit(item["url"]).path.rpartition("/")[2])


def _spec(path: str, item: dict[str, Any], role: str, resolution: str | None) -> FileSpec:
    if not is_safe_path(path):
        raise SourceError(f"Poly Haven listed an unsafe file path: {path!r}.")
    return FileSpec(
        path=path,
        url=item["url"],
        role=role,
        format=path.rpartition(".")[2].lower(),
        bytes=item["size"],
        resolution=resolution,
        color_space=color_space_for(role),
        md5=item.get("md5"),
    )


def _map_spec(
    key: str, item: dict[str, Any], resolution: str, role_and_convention: tuple[str, str | None]
) -> FileSpec:
    role, convention = role_and_convention
    spec = _spec(f"textures/{_basename(item)}", item, role, resolution)
    spec.normal_convention = convention
    spec.source_key = key if role == "other" else None
    return spec


def _scene_specs(item: dict[str, Any], resolution: str) -> Iterator[FileSpec]:
    yield _spec(_basename(item), item, "scene", resolution)
    for path, dependency in (item.get("include") or {}).items():
        # Geometry (.bin) is shared by every resolution.
        yield _spec(path, dependency, "dependency", resolution if f"_{resolution}." in path else None)


def _all_specs(files: dict[str, Any], asset_type: str) -> Iterator[FileSpec]:
    if asset_type == "hdri":
        for resolution, formats in (files.get("hdri") or {}).items():
            for item in formats.values():
                yield _spec(_basename(item), item, "environment", resolution)
    elif asset_type == "model":
        for resolution, formats in (files.get("gltf") or {}).items():
            yield from _scene_specs(formats["gltf"], resolution)
    else:
        maps = {k: v for k, v in files.items() if k not in _SCENES and isinstance(v, dict)}
        roles = _roles(maps)
        for key, tree in maps.items():
            for resolution, formats in tree.items():
                for item in formats.values():
                    yield _map_spec(key, item, resolution, roles[key])
