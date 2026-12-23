"""The local copy of each source's catalogue, and search over it."""

from __future__ import annotations

import json
import re
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from .errors import HubError, SourceError
from .files import write_text
from .http import Http
from .models import CatalogEntry
from .providers.base import Provider

MAX_AGE = 24 * 3600
RETRY_AFTER = 300  # seconds to keep using an old copy after a refresh failed
_FORMAT = 1


class Catalog:
    """One source's catalogue, cached in ``essentials``."""

    def __init__(self, provider: Provider, http: Http, folder: Path) -> None:
        self._provider = provider
        self._http = http
        self._file = folder / "catalog.json"
        self._entries: dict[str, CatalogEntry] | None = None
        self._fetched = 0.0
        self._lock = threading.Lock()  # so that threads don't all refresh it
        self._failed: tuple[float, str] | None = None  # when a refresh last failed, and the warning about it

    def fetched_at(self) -> float | None:
        """When the copy on disk was fetched, or ``None`` if there isn't one."""
        self._read()
        return self._fetched or None

    def entries(self, warnings: list[str], refresh: bool = False) -> dict[str, CatalogEntry]:
        with self._lock:
            return self._current(warnings, refresh)

    def _current(self, warnings: list[str], refresh: bool) -> dict[str, CatalogEntry]:
        self._read()
        age = time.time() - self._fetched  # negative if the clock was wrong when it was fetched
        if self._entries is not None and not refresh and 0 <= age < MAX_AGE:
            return self._entries
        if self._entries is not None and not refresh and self._failed:
            when, warning = self._failed
            if time.monotonic() - when < RETRY_AFTER:
                if warning not in warnings:
                    warnings.append(warning)
                return self._entries
        try:
            with self._http.impatient() if self._entries is not None else nullcontext():
                fresh = self._provider.fetch_catalog(self._http)
            if not fresh:
                raise SourceError(f"{self._provider.label} returned an empty catalogue.")
        except (HubError, KeyError, TypeError, ValueError, AttributeError) as exc:
            problem = exc if isinstance(exc, HubError) else None
            message = (
                problem.message
                if problem
                else f"{self._provider.label} changed its catalogue format ({exc!r})."
            )
            if self._entries is None:
                raise SourceError(message, source=self._provider.name) from exc
            days = max(age, 0) / 86400
            warning = f"Using a {days:.1f}-day-old {self._provider.label} catalogue: {message}"
            self._failed = (time.monotonic(), warning)
            warnings.append(warning)
            return self._entries
        self._entries = {entry.id: entry for entry in fresh}
        self._fetched = time.time()
        self._failed = None
        self._file.parent.mkdir(parents=True, exist_ok=True)
        data = {"format": _FORMAT, "fetched_at": self._fetched, "entries": [e.to_dict() for e in fresh]}
        write_json(self._file, data)
        return self._entries

    def _read(self) -> None:
        if self._entries is not None:
            return
        try:
            data = json.loads(self._file.read_text("utf-8"))
            if data["format"] == _FORMAT:
                entries = [CatalogEntry.from_dict(e) for e in data["entries"]]
                self._entries = {e.id: e for e in entries}
                self._fetched = float(data["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError):
            return  # missing or damaged: fetch it again


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text(path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))


# Search

_WORD = re.compile(r"[a-z]+|\d+")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])")
_FIELDS = (("name", 4.0), ("tags", 3.0), ("category", 2.0), ("description", 1.0))


def _words(text: str) -> list[str]:
    return _WORD.findall(_CAMEL.sub(" ", text).lower())


def _stem(word: str) -> str:
    """Reduce a word so that rock, rocks and rocky (or moss and mossy) meet."""
    if word.endswith("ies") and len(word) > 4:
        word = word[:-3]
    elif word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        word = word[:-1]
    for ending in ("ing", "ed", "en", "y", "e"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            return word[: -len(ending)]
    return word


def _text_score(terms: list[tuple[str, str]], entry: CatalogEntry) -> float:
    fields = []
    for name, weight in _FIELDS:
        value = getattr(entry, name)
        words = set(_words(" ".join(value) if isinstance(value, list) else value))
        if name == "name":
            words |= set(_words(entry.id.partition(":")[2]))
        fields.append((weight, words, {_stem(w) for w in words}))
    score, matched = 0.0, 0
    for term, stem in terms:
        best = 0.0
        for weight, words, stems in fields:
            if term in words:
                best = max(best, weight)
            elif stem in stems:
                best = max(best, weight * 0.9)
            elif len(term) >= 3 and any(w.startswith(term) for w in words):
                best = max(best, weight * 0.5)
        score += best
        matched += best > 0
    # An asset matching every word always beats one matching only some of them.
    return round(10.0 * matched / len(terms) + score / len(terms), 2) if matched else 0.0


def search(query: str, entries: list[CatalogEntry], asset_type: str | None, limit: int) -> list[CatalogEntry]:
    """Rank by text match, then by popularity within the source.

    Download counts can't be compared between sources, so equally good matches take turns: each source's most
    popular one, then each source's second, and so on.
    """
    terms = [(word, _stem(word)) for word in dict.fromkeys(_words(query))]
    if query.strip() and not terms:
        return []
    groups: dict[tuple[float, str], list[CatalogEntry]] = {}
    for entry in entries:
        if asset_type and entry.type != asset_type:
            continue
        score = _text_score(terms, entry) if terms else 1.0
        if score:
            groups.setdefault((score, entry.id.partition(":")[0]), []).append(entry)
    ranked = []
    for (score, source), group in groups.items():
        group.sort(key=lambda e: (-e.popularity, e.id))
        ranked += [(-score, position, source, entry) for position, entry in enumerate(group)]
    ranked.sort(key=lambda item: item[:3])
    return [item[3] for item in ranked[:limit]]
