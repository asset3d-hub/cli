"""What an engine has to implement. Register it under the ``asset3d_hub.engines`` entry point."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol


class Engine(Protocol):
    name: str

    def __init__(self, executable: str | None) -> None:
        """``executable`` is the configured program, or ``None`` to look for it."""

    def check(self, scene: Path, target: str | None) -> None:
        """Raise an error if an import couldn't work, before anything is downloaded for it."""

    def import_assets(self, scene: Path, assets: list[dict[str, Any]], target: str | None) -> dict[str, Any]:
        """Add assets to a scene, creating it if needed. Raise ``EngineError`` and change nothing on failure.

        Each asset has ``id``, ``name``, ``type``, ``revision``, ``size_m`` and ``files``. Each file has an
        absolute ``path``, a ``role`` and, where they apply, ``color_space`` and ``normal_convention``.
        """
