"""``CREDITS.md``, generated from the lockfile."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .errors import UsageError
from .files import write_text
from .lockfile import refuse_symlink

FILENAME = "CREDITS.md"
_BEGIN = "<!-- asset3d-hub credits: begin (generated, edits here are lost) -->"
_END = "<!-- asset3d-hub credits: end -->"
_LINE = re.compile(r"(?P<name>.+?)(?: by (?P<author>.+))?, (?P<source>[^,]+) \((?P<license>[^()]+)\)")


def parse_attribution(text: str) -> dict[str, str]:
    """Read back the line written by ``providers.base.attribution``."""
    match = _LINE.fullmatch(text)
    if not match:
        return {"name": text, "author": "", "source": "", "license": ""}
    return {**match.groupdict(), "author": match["author"] or match["source"]}


def rows(lock: dict[str, Any], page_url: Callable[[str], str | None]) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for asset in lock["assets"]:
        parsed = parse_attribution(asset["attribution"])
        out[asset["id"]] = {
            "id": asset["id"],
            "name": parsed["name"],
            "author": parsed["author"],
            "source": parsed["source"] or asset["id"].partition(":")[0],
            "license": asset["license"],
            "url": page_url(asset["id"]),
        }
    return sorted(out.values(), key=lambda row: row["id"])


def _cell(text: str) -> str:
    return re.sub(r"([\\|\[\]<>*_`])", r"\\\1", " ".join(text.split()))


def render(items: list[dict[str, Any]]) -> str:
    lines = ["| Asset | Author | Source | Licence | Link |", "|---|---|---|---|---|"]
    for item in items:
        cells = [_cell(item[key]) for key in ("name", "author", "source", "license")]
        lines.append(f"| {' | '.join(cells)} | {'<' + item['url'] + '>' if item['url'] else ''} |")
    return "\n".join(lines)


def check(project: Path) -> str:
    """The text of ``CREDITS.md``, or an error if it isn't a file we can update."""
    path = project / FILENAME
    refuse_symlink(path)
    try:
        return path.read_text("utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as exc:
        raise UsageError(f"Cannot read {path}: {exc}") from exc


def write(project: Path, items: list[dict[str, Any]]) -> Path:
    """Write the generated section, keeping anything else people put in the file."""
    path = project / FILENAME
    old = check(project)
    block = f"{_BEGIN}\n{render(items)}\n{_END}"
    # The last begin marker: if someone deleted an end marker, what follows it may be their own text.
    start = old.rfind(_BEGIN)
    end = old.find(_END, start) if start >= 0 else -1
    if end >= 0:
        text = old[:start] + block + old[end + len(_END) :]
    elif old.strip():
        text = f"{old.rstrip()}\n\n## 3D assets\n\n{block}\n"
    else:
        text = f"# Credits\n\nThis project uses these 3D assets.\n\n{block}\n"
    if text != old:
        write_text(path, text)
    return path
