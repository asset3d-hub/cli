"""ambientCG (https://ambientcg.com), API v3: https://docs.ambientcg.com/api/v3/assets/"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..errors import NotFoundError, SourceError, UsageError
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
    resolution_key,
    split_id,
)
from .base import read_items

API = "https://ambientcg.com/api/v3/assets"
_TYPES = {"material": "material", "hdri": "hdri", "3d-model": "model"}
_INCLUDE = (
    "type,title,url,tags,dimensions,downloadStatistics,downloads,thumbnails,shortDescription,longDescription"
)
_ROLES = {
    "Color": "base_color",
    "Roughness": "roughness",
    "Metalness": "metallic",
    "NormalGL": "normal",
    "NormalDX": "normal",
    "Displacement": "height",
    "AmbientOcclusion": "ambient_occlusion",
    "Opacity": "opacity",
    "Emission": "emission",
    "HDR": "environment",
}
_IMAGES = ("jpg", "png", "exr")
_QUALITIES = ("SQ", "LQ", "HQ")  # in order of preference
_VARIANT = re.compile(r"(?:(LQ|SQ|HQ)-)?(\d+)K(?:-(JPG|PNG))?")
_LICENSE = License("CC0-1.0", "https://docs.ambientcg.com/license/")


class AmbientCG:
    name = "ambientcg"
    label = "ambientCG"
    source_credit = None

    def __init__(self, cache: Path) -> None:
        self._cache = cache

    # Catalogue

    def fetch_catalog(self, http: Http) -> list[CatalogEntry]:
        out: dict[str, CatalogEntry] = {}
        offset, total = 0, 1
        while offset < total:
            params = {
                "type": ",".join(_TYPES),
                "sort": "alphabet",
                "limit": 500,
                "offset": offset,
                "include": _INCLUDE,
            }
            page = http.get_json(API, params)
            total = int(page["totalResults"])
            if not page["assets"]:
                break
            offset += len(page["assets"])
            out |= {entry.id: entry for entry in read_items(page["assets"], self._listed)}
        return list(out.values())

    def _listed(self, item: dict[str, Any]) -> CatalogEntry | None:
        if item.get("type") not in _TYPES or not is_safe_name(item["id"]):
            return None
        entry = self._entry(item)
        return entry if entry.extra["variants"] else None  # a few are listed with nothing to download

    def _entry(self, item: dict[str, Any]) -> CatalogEntry:
        variants = {}
        for download in item.get("downloads") or []:
            if download.get("extension") == "zip" and _VARIANT.fullmatch(download["attributes"]):
                variants[download["attributes"]] = {"url": download["url"], "size": download["size"]}
        resolutions = {f"{_VARIANT.fullmatch(v)[2]}k" for v in variants}  # type: ignore[index]
        dimensions = item.get("dimensions") or {}
        axes = [dimensions.get("width"), dimensions.get("height")]
        if item["type"] == "3d-model":
            axes.append(dimensions.get("depth"))
        thumbnails = item.get("thumbnails") or {}
        name = item["title"]
        return CatalogEntry(
            id=f"{self.name}:{item['id']}",
            type=_TYPES[item["type"]],
            name=name,
            page_url=item.get("url") or f"https://ambientcg.com/a/{item['id']}",
            license=_LICENSE,
            tags=list(item.get("prettyTags") or item.get("tags") or []),
            category=re.sub(r"\s*\d+\s*[A-Z]?$", "", name),
            description=" ".join(filter(None, [item.get("shortDescription"), item.get("longDescription")])),
            resolutions=sorted(resolutions, key=resolution_key),
            thumbnail_url=thumbnails.get("256-PNG"),
            popularity=int((item.get("downloadStatistics") or {}).get("total") or 0),
            size_m=[round(cm / 100, 6) for cm in axes] if all(axes) else None,  # 0 means unknown
            extra={"variants": variants},
        )

    # Files

    def plan(self, http: Http, entry: CatalogEntry, request: Request, fresh: bool = False) -> Plan:
        name = split_id(entry.id)[1]
        if fresh:
            found = http.get_json(API, {"id": name, "limit": 1, "include": _INCLUDE})["assets"]
            if not found:
                raise NotFoundError(f"{self.label} no longer has {name}.")
            entry = self._entry(found[0])
        if entry.type != "material" and request.maps is not None:
            raise UsageError(f"{entry.id} is not a material. --maps only applies to materials.")
        warnings = []
        variant, warning = self._variant(entry, request)
        if warning:
            warnings.append(warning)
        item = entry.extra["variants"][variant]
        try:
            revision = self.revision_from(entry.id, http.redirect_target(item["url"]) or "")
        except SourceError as exc:
            revision = None
            warnings.append(f"Could not check {entry.id} for updates: {exc.message}")
        return Plan(revision, [Download(item["url"], item["size"])], warnings)

    def _variant(self, entry: CatalogEntry, request: Request) -> tuple[str, str | None]:
        """Choose a zip such as ``2K-JPG``, ``2K`` or ``SQ-2K-JPG``."""
        fmt = request.format
        default, allowed = {"hdri": ("exr", ("exr",)), "material": ("jpg", ("jpg", "png"))}.get(
            entry.type, ("usdc", ("usdc", "jpg", "png"))
        )
        fmt = fmt or default
        if fmt not in allowed:
            raise UsageError(f"{entry.id} is not available as {fmt}.", available=list(allowed))
        suffix = {"exr": None, "usdc": "JPG"}.get(fmt, fmt.upper())
        found: dict[str | None, dict[str, str]] = {}
        for variant in entry.extra["variants"]:
            quality, size, images = _VARIANT.fullmatch(variant).groups()  # type: ignore[union-attr]
            if images == suffix:
                found.setdefault(quality, {})[f"{size}k"] = variant
        qualities = _QUALITIES if entry.type == "model" else (None,)
        quality = next((q for q in qualities if q in found), None)
        choices = found.get(quality, {})
        available = sorted(choices, key=resolution_key)
        resolution, warning = choose_resolution(entry.id, request.resolution, available)
        return choices[resolution], warning

    def members(self, entry: CatalogEntry, request: Request, url: str, names: list[str]) -> list[FileSpec]:
        specs = [spec for name in names if (spec := self._member(entry.id, entry.type, url, name))]
        if entry.type == "material":
            chosen = [
                s for s in specs if s.role != "dependency" and request.wants(s.role, s.normal_convention)
            ]
            if not chosen:
                roles = {"normal_dx" if s.normal_convention == "directx" else s.role for s in specs}
                raise UsageError(f"{entry.id} has none of the requested maps.", available=sorted(roles))
            return chosen
        needed = "environment" if entry.type == "hdri" else "scene"
        if not any(s.role == needed for s in specs):
            raise SourceError(f"The {self.label} download for {entry.id} has no {needed} file.", url=url)
        return specs

    def _member(self, asset_id: str, asset_type: str, url: str, member: str) -> FileSpec | None:
        """Describe an archive member, or return ``None`` for one that is never needed."""
        variant = _variant_of(url)
        match = _VARIANT.fullmatch(variant)
        stem, _, extension = member.rpartition("/")[2].rpartition(".")
        extension = extension.lower()
        prefix = f"{split_id(asset_id)[1]}_{variant}"
        key = stem[len(prefix) + 1 :] if stem.startswith(prefix + "_") else ""
        convention = None
        if extension in _IMAGES and key:
            role = _ROLES.get(key, "other")
            convention = {"NormalGL": "opengl", "NormalDX": "directx"}.get(key)
            if (
                (role == "environment") != (asset_type == "hdri")
                or convention == "directx"
                and asset_type == "model"
            ):
                return None
            if asset_type == "model":
                role = "dependency"
        elif extension == "usdc" and asset_type == "model":
            role = "scene"
        else:
            return None
        return FileSpec(
            path=member,
            url=url,
            role=role,
            format=extension,
            resolution=f"{match[2]}k" if match else None,
            color_space=color_space_for(role),
            normal_convention=convention if role == "normal" else None,
            variant=match[1] if match else None,
            source_key=key if role == "other" else None,
            archive_member=member,
        )

    def revision_from(self, asset_id: str, final_url: str) -> str | None:
        """``2Cvx59s7`` from ``.../download/Facade021A_2Cvx59s7/Facade021A_1K-JPG.zip``. Undocumented."""
        prefix = split_id(asset_id)[1] + "_"
        for folder in urlsplit(final_url).path.split("/")[:-1]:
            revision = folder.removeprefix(prefix)
            if revision != folder and re.fullmatch(r"[A-Za-z0-9]+", revision):
                return revision
        return None

    # Lockfiles and credits

    def describe(self, http: Http, asset_id: str, asset_type: str, file: dict[str, Any]) -> FileSpec:
        member = file.get("archive_member") or file["path"]
        spec = self._member(asset_id, asset_type, file["url"], member)
        if spec is None:
            spec = FileSpec(
                member, file["url"], "other", member.rpartition(".")[2].lower(), archive_member=member
            )
        spec.path = file["path"]
        return spec

    def owns_file(self, asset_id: str, file: dict[str, Any]) -> bool:
        parts = urlsplit(file["url"])
        query = parse_qs(parts.query, keep_blank_values=True)
        archive = query.get("file", [""])[0]
        return (
            parts.scheme == "https"
            and parts.netloc == "ambientcg.com"
            and parts.path == "/get"
            and not parts.fragment
            and list(query) == ["file"]
            and len(query["file"]) == 1
            and is_safe_name(archive)
            and archive.startswith(split_id(asset_id)[1] + "_")
            and file.get("archive_member") == file["path"]
        )

    def page_url(self, asset_id: str) -> str:
        return f"https://ambientcg.com/a/{split_id(asset_id)[1]}"


def _variant_of(url: str) -> str:
    """``2K-JPG`` from ``https://ambientcg.com/get?file=Facade021A_2K-JPG.zip``."""
    name = parse_qs(urlsplit(url).query).get("file", [""])[0]
    return name.removesuffix(".zip").rpartition("_")[2]
