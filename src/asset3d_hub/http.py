"""HTTP with retries, Retry-After, resumable downloads and a per-source download limit."""

from __future__ import annotations

import email.utils
import os
import random
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from . import __version__
from .errors import ChecksumError, SourceError
from .files import is_private, no_symlink

ATTEMPTS = 5
MAX_WAIT = 120.0
MAX_BYTES = 50 * 10**9  # for downloads whose size nobody announced
PARALLEL_DOWNLOADS = 4
_RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


class Http:
    """The HTTP client for one source."""

    def __init__(
        self,
        label: str,
        app_name: str | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], object] | None = None,
    ) -> None:
        agent = f"asset3d-hub/{__version__}" + (f" {app_name}" if app_name else "")
        self.label = label
        self._cancelled = threading.Event()
        self._attempts = ATTEMPTS
        self._unreachable = False
        self._sleep = sleep or self._cancelled.wait
        self._slots = threading.BoundedSemaphore(PARALLEL_DOWNLOADS)
        self._client = httpx.Client(
            headers={"User-Agent": agent},
            timeout=httpx.Timeout(60.0, connect=20.0),
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def cancel(self) -> None:
        """Make requests in other threads stop soon. ``resume`` allows new ones."""
        self._cancelled.set()

    def resume(self) -> None:
        self._cancelled.clear()

    @contextmanager
    def impatient(self) -> Iterator[None]:
        """Give up sooner, for requests that have a good fallback."""
        self._attempts = 2
        try:
            yield
        finally:
            self._attempts = ATTEMPTS

    def stop_if_cancelled(self, url: str | None = None) -> None:
        if self._cancelled.is_set():
            raise SourceError("Interrupted.", **({"url": url} if url else {}))

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        response = self._request("GET", url, params=params, follow_redirects=True)
        try:
            return response.json()
        except ValueError as exc:
            raise SourceError(f"{self.label} returned something that isn't JSON.", url=url) from exc

    def redirect_target(self, url: str) -> str | None:
        """Where ``url`` redirects to, without following it."""
        return self._request("HEAD", url, follow_redirects=False).headers.get("location")

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        for attempt in range(1, ATTEMPTS + 1):
            self.stop_if_cancelled(url)
            try:
                response = self._client.request(method, url, **kwargs)
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                self._retry_or_raise(attempt, url, exc)
                continue
            self._unreachable = False
            if response.status_code in _RETRY_STATUS:
                self._retry_or_raise(attempt, url, response)
                continue
            self._check(response, url)
            return response
        raise AssertionError("unreachable")

    def download(self, url: str, part: Path, expected: int | None) -> tuple[int, str]:
        """Fetch ``url`` into ``part``, resuming what is there. Returns bytes received and the final URL."""
        with self._slots:
            transferred = 0
            for attempt in range(1, ATTEMPTS + 1):
                self.stop_if_cancelled(url)
                if os.path.lexists(part) and not is_private(part.lstat()):
                    part.unlink()  # someone else who can write to a shared library put it there
                have = part.stat().st_size if part.exists() else 0
                if expected is not None and have > expected:
                    part.unlink()
                    have = 0
                headers = {"Accept-Encoding": "identity"}
                # Re-read the last byte so that a finished file still gets a normal answer from the server.
                start = max(have - 1, 0)
                if start:
                    headers["Range"] = f"bytes={start}-"
                try:
                    with self._client.stream("GET", url, headers=headers, follow_redirects=True) as response:
                        self._unreachable = False
                        if response.status_code in _RETRY_STATUS:
                            self._retry_or_raise(attempt, url, response)
                            continue
                        if response.status_code == 416:
                            part.unlink(missing_ok=True)
                            self._retry_or_raise(attempt, url, response)
                            continue
                        self._check(response, url)
                        resumed = start > 0 and response.status_code == 206
                        if resumed and not response.headers.get("content-range", "").startswith(
                            f"bytes {start}-"
                        ):
                            part.unlink(missing_ok=True)
                            self._retry_or_raise(attempt, url, response)
                            continue
                        total = _total_size(response, start if resumed else 0)
                        if expected is not None and total is not None and total != expected:
                            part.unlink(missing_ok=True)
                            raise ChecksumError(
                                f"{url} is {total} bytes, but {self.label} lists {expected}.",
                                url=url,
                                expected_bytes=expected,
                                actual_bytes=total,
                            )
                        want = expected if expected is not None else total
                        if not resumed:
                            part.unlink(missing_ok=True)
                        with open(part, "r+b" if resumed else "xb", opener=no_symlink) as out:  # noqa: PTH123
                            if not is_private(os.fstat(out.fileno())):  # swapped since the check above
                                raise SourceError(f"Another user is changing {part}.", path=str(part))
                            if resumed:
                                out.seek(start)
                            for chunk in response.iter_bytes():
                                out.write(chunk)
                                transferred += len(chunk)
                                if out.tell() > (MAX_BYTES if want is None else want):
                                    raise SourceError(f"{self.label} sent more data than expected.", url=url)
                                self.stop_if_cancelled(url)
                            out.truncate()
                        final = str(response.url)
                except (httpx.HTTPError, httpx.InvalidURL) as exc:
                    self._retry_or_raise(attempt, url, exc)
                    continue
                if want is None or part.stat().st_size == want:
                    return transferred, final
                self._retry_or_raise(attempt, url, SourceError("the connection closed early"))
            raise AssertionError("unreachable")

    def _check(self, response: httpx.Response, url: str) -> None:
        if response.status_code >= 400:
            raise SourceError(
                f"{self.label} answered {response.status_code} for {url}.",
                url=url,
                status=response.status_code,
            )

    def _retry_or_raise(self, attempt: int, url: str, problem: httpx.Response | Exception) -> None:
        wait = min(2.0 ** (attempt - 1), 30.0) * random.uniform(0.75, 1.25)
        reason: str
        if isinstance(problem, httpx.Response):
            reason = f"HTTP {problem.status_code}"
            asked = _retry_after(problem.headers.get("retry-after"))
            if asked is not None:
                if asked > MAX_WAIT:
                    raise SourceError(
                        f"{self.label} asks to wait {asked:.0f} seconds before trying again.",
                        url=url,
                        retry_after=asked,
                    )
                wait = max(wait, asked)
        else:
            reason = str(problem) or type(problem).__name__
        # Once a source can't be reached at all, don't make every later request wait to find that out again.
        if attempt >= self._attempts or self._unreachable:
            self._unreachable = isinstance(problem, httpx.ConnectError | httpx.ConnectTimeout)
            tries = "1 attempt" if attempt == 1 else f"{attempt} attempts"
            raise SourceError(f"{self.label} failed after {tries}: {reason}.", url=url)
        self._sleep(wait)


def _total_size(response: httpx.Response, start: int) -> int | None:
    length = response.headers.get("content-length")
    if (
        not length
        or not length.isdigit()
        or response.headers.get("content-encoding", "identity") != "identity"
    ):
        return None
    return start + int(length)


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    if value.strip().isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)
