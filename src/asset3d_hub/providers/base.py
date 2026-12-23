"""What a source has to implement. Register it under the ``asset3d_hub.providers`` entry point."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Protocol, TypeVar

from ..http import Http
from ..models import CatalogEntry, FileSpec, Plan, Request

T = TypeVar("T")


class Provider(Protocol):
    name: str
    """Prefix of this source's asset ids, for example ``polyhaven``."""
    label: str
    """Name shown to people, for example ``Poly Haven``."""
    source_credit: str | None
    """Text that products showing this source's content must display, if any."""

    def __init__(self, cache: Path) -> None:
        """``cache`` is a private folder in ``essentials``. It may not exist yet."""

    def fetch_catalog(self, http: Http) -> list[CatalogEntry]:
        """Download the whole catalogue."""

    def plan(self, http: Http, entry: CatalogEntry, request: Request, fresh: bool = False) -> Plan:
        """Decide what to download. ``fresh`` means cached information proved wrong and must not be used."""

    def members(self, entry: CatalogEntry, request: Request, url: str, names: list[str]) -> list[FileSpec]:
        """Choose files from an archive, given the names of its members."""

    def revision_from(self, asset_id: str, final_url: str) -> str | None:
        """The revision a finished download came from, if its final URL shows it."""

    def describe(self, http: Http, asset_id: str, asset_type: str, file: dict[str, Any]) -> FileSpec:
        """Rebuild a file's details from its lockfile entry."""

    def owns_file(self, asset_id: str, file: dict[str, Any]) -> bool:
        """Whether a lockfile entry's URL and path could really be this asset's. Lockfiles aren't trusted."""

    def page_url(self, asset_id: str) -> str:
        """The asset's web page."""


def read_items(items: Iterable[T], read: Callable[[T], CatalogEntry | None]) -> list[CatalogEntry]:
    """Read a catalogue's items, leaving out the odd broken one. Many broken ones mean the format changed."""
    out, total, broken = [], 0, 0
    problem: Exception | None = None
    for item in items:
        total += 1
        try:
            entry = read(item)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            broken, problem = broken + 1, exc
            continue
        if entry:
            out.append(entry)
    if problem and broken > max(1, total // 10):
        raise problem
    return out


def attribution(name: str, authors: list[dict[str, str]], label: str, spdx: str) -> str:
    """One line of credit. ``credits.parse_attribution`` reads this format back."""
    by = f" by {', '.join(a['name'] for a in authors)}" if authors else ""
    return f"{name}{by}, {label} ({'CC0' if spdx == 'CC0-1.0' else spdx})"
