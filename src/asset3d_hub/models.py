"""Data passed between providers and the hub, and the rules for safe names."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

from .errors import UsageError

ASSET_SCHEMA = "asset3d-hub/asset@1"
LOCK_SCHEMA = "asset3d-hub/lock@1"

TYPES = ("hdri", "material", "model")
DEFAULT_RESOLUTION = "2k"

#: Maps downloaded for a material unless ``maps`` says otherwise.
DEFAULT_MAPS = ("base_color", "roughness", "metallic", "normal", "opacity", "emission")
#: Every value accepted in ``maps``. ``normal`` is the OpenGL map.
MAP_CHOICES = (*DEFAULT_MAPS, "normal_dx", "height", "ambient_occlusion", "packed_arm", "other")

SRGB_ROLES = frozenset({"base_color", "emission"})

_SOURCE = re.compile(r"[a-z0-9][a-z0-9_-]*")
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
#: What Windows reads as something else: device names, and endings and characters that it drops or refuses.
_NOT_ON_WINDOWS = re.compile(r"(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?|.*[. ]|.*[\x00-\x1f].*", re.I | re.S)


@dataclass
class License:
    spdx: str
    url: str
    attribution_required: bool = False


@dataclass
class CatalogEntry:
    """One asset as a source's catalogue describes it. ``extra`` belongs to the provider."""

    id: str
    type: str
    name: str
    page_url: str
    license: License
    tags: list[str] = field(default_factory=list)
    category: str = ""
    description: str = ""
    resolutions: list[str] = field(default_factory=list)
    thumbnail_url: str | None = None
    popularity: int = 0
    authors: list[dict[str, str]] = field(default_factory=list)
    size_m: list[float] | None = None
    revision: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CatalogEntry:
        return cls(**{**data, "license": License(**data["license"])})


@dataclass
class Request:
    """What the caller wants from an asset. ``None`` means the default."""

    resolution: str | None = None
    format: str | None = None
    maps: list[str] | None = None

    def wants(self, role: str, normal_convention: str | None = None) -> bool:
        name = "normal_dx" if role == "normal" and normal_convention == "directx" else role
        return name in (self.maps if self.maps is not None else DEFAULT_MAPS)


@dataclass
class FileSpec:
    """One file inside an asset's ``files`` folder."""

    path: str
    url: str
    role: str
    format: str
    bytes: int | None = None
    resolution: str | None = None
    color_space: str | None = None
    normal_convention: str | None = None
    variant: str | None = None
    source_key: str | None = None
    archive_member: str | None = None
    md5: str | None = None

    def to_manifest(self, size: int, sha256: str) -> dict[str, Any]:
        out: dict[str, Any] = {"path": self.path, "url": self.url}
        if self.archive_member:
            out["archive_member"] = self.archive_member
        out |= {"bytes": size, "sha256": sha256, "role": self.role}
        for key in ("normal_convention", "color_space", "resolution", "variant"):
            if getattr(self, key):
                out[key] = getattr(self, key)
        out["format"] = self.format
        if self.source_key:
            out["source_key"] = self.source_key
        return out


@dataclass
class Download:
    """One URL to fetch: either a single file, or an archive whose members are chosen once it is here."""

    url: str
    bytes: int | None = None
    md5: str | None = None
    file: FileSpec | None = None


@dataclass
class Plan:
    """How to satisfy a request. ``revision`` is ``None`` when the source didn't reveal one."""

    revision: str | None
    downloads: list[Download]
    warnings: list[str] = field(default_factory=list)


def color_space_for(role: str) -> str | None:
    if role in ("scene", "dependency"):
        return None
    return "srgb" if role in SRGB_ROLES else "linear"


def split_id(asset_id: str) -> tuple[str, str]:
    """Split ``source:name``, refusing anything that could not be a safe folder name."""
    source, sep, name = asset_id.partition(":")
    if not sep or not _SOURCE.fullmatch(source) or not is_safe_name(name):
        raise UsageError(
            f"Invalid asset id {asset_id!r}. Use SOURCE:NAME, for example polyhaven:brick_wall_001."
        )
    return source, name


def is_safe_name(name: str) -> bool:
    return bool(_NAME.fullmatch(name)) and not _NOT_ON_WINDOWS.fullmatch(name)


def is_safe_path(path: str) -> bool:
    """True if a relative POSIX path stays inside its folder on every operating system."""
    if "\\" in path or ":" in path:
        return False
    return all(part and not _NOT_ON_WINDOWS.fullmatch(part) for part in path.split("/"))


def is_manifest(data: Any) -> bool:
    """Whether data from an ``asset.json`` has the shape we rely on. Others may have written it."""
    try:
        license, archives = data["license"], data.get("archives", {})
        return (
            data["schema"] == ASSET_SCHEMA
            and all(isinstance(data[key], str) for key in ("id", "revision", "type", "name"))
            and all(isinstance(license[key], str) for key in ("spdx", "attribution"))
            and "size_m" in data
            and isinstance(data["files"], list)
            and all(_is_file_record(file) for file in data["files"])
            and all(is_safe_path(name) for item in archives.values() for name in item["members"])
        )
    except (KeyError, TypeError, AttributeError):
        return False


def _is_file_record(file: dict[str, Any]) -> bool:
    return (
        all(isinstance(file[key], str) for key in ("path", "url", "sha256", "role"))
        and is_safe_path(file["path"])
        and type(file["bytes"]) is int
        and (file.get("resolution") is None or resolution_key(file["resolution"]) > 0)
    )


def resolution_key(resolution: str) -> int:
    match = re.fullmatch(r"(\d+)k", resolution)
    return int(match[1]) if match else 0


def parse_resolution(value: str) -> str:
    text = value.strip().lower()
    if not re.fullmatch(r"[1-9]\d*k", text):
        raise UsageError(f"Invalid resolution {value!r}. Use a value such as 1k, 2k or 4k.")
    return text


def parse_maps(values: list[str]) -> list[str]:
    out: list[str] = []
    for value in values:
        name = value.strip().lower()
        if name == "default":
            out += DEFAULT_MAPS
        elif name == "all":
            out += MAP_CHOICES
        elif name in MAP_CHOICES:
            out.append(name)
        else:
            raise UsageError(f"Unknown map {value!r}.", choices=["default", "all", *MAP_CHOICES])
    if not out:
        raise UsageError("No maps given.", choices=["default", "all", *MAP_CHOICES])
    return list(dict.fromkeys(out))


def choose_resolution(asset_id: str, requested: str | None, available: list[str]) -> tuple[str, str | None]:
    """Pick a resolution; a missing default falls back to the closest one, a missing request is an error."""
    if not available:
        raise UsageError(f"{asset_id} has no files in that format.")
    if requested:
        if requested not in available:
            raise UsageError(f"{asset_id} is not available at {requested}.", available=available)
        return requested, None
    if DEFAULT_RESOLUTION in available:
        return DEFAULT_RESOLUTION, None
    target = resolution_key(DEFAULT_RESOLUTION)
    best = min(available, key=lambda r: (abs(resolution_key(r) - target), resolution_key(r)))
    return best, f"{asset_id} has no {DEFAULT_RESOLUTION} version; using {best}."
