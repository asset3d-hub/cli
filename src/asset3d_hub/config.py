"""Settings: argument, then environment variable, then config file, then default."""

from __future__ import annotations

import json
import os
import re
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import platformdirs

from .errors import AssetsUnavailableError, HubError, UsageError
from .files import write_text
from .index import Index

APP = "asset3d-hub"
KEYS = ("essentials", "assets", "blender", "app_name")
_APP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9._-]+)?")


def _default_base() -> Path:
    return Path(platformdirs.user_data_dir(APP, appauthor=False))


def default_essentials() -> Path:
    return _default_base() / "essentials"


def default_assets() -> Path:
    return _default_base() / "assets"


def _read(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise HubError(f"Cannot read the config file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise HubError(f"The config file {path} must hold a JSON object.")
    return {k: v for k, v in data.items() if k in KEYS and isinstance(v, str) and v}


def _write(path: Path, data: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _absolute(value: str | os.PathLike[str]) -> Path:
    return Path(os.path.abspath(Path(value).expanduser()))  # noqa: PTH100 - keep symlinks as given


@dataclass
class Setting:
    value: str | None
    origin: str  # argument, environment, config or default


class Settings:
    """Resolved settings for one hub. Nothing here is global."""

    def __init__(self, **arguments: str | os.PathLike[str] | None) -> None:
        self._arguments = {k: os.fspath(v) for k, v in arguments.items() if v is not None and os.fspath(v)}
        unknown = set(self._arguments) - set(KEYS)
        if unknown:
            raise UsageError(f"Unknown setting: {', '.join(sorted(unknown))}.")
        self.reload()

    def reload(self) -> None:
        # The default location's config may point essentials somewhere else.
        self._pointer_file = default_essentials() / "config.json"
        self._essentials = self._resolve("essentials", _read(self._pointer_file), str(default_essentials()))
        self.essentials = _absolute(self._essentials.value or "")
        self.config_file = self.essentials / "config.json"
        self._config = _read(self.config_file)
        self._assets = self._resolve("assets", self._config, str(default_assets()))
        self.assets = _absolute(self._assets.value or "")
        self.assets_is_default = self._assets.origin == "default"
        self._blender = self._resolve("blender", self._config, None)
        self.blender = self._blender.value
        self._app_name = self._resolve("app_name", self._config, None)
        self.app_name = self._app_name.value
        if self.app_name and not _APP_NAME.fullmatch(self.app_name):
            raise UsageError(f"Invalid app_name {self.app_name!r}. Use a name such as MyApp or MyApp/1.2.")

    def _resolve(self, key: str, config: dict[str, str], default: str | None) -> Setting:
        if key in self._arguments:
            return Setting(self._arguments[key], "argument")
        env = os.environ.get(f"ASSET3D_HUB_{key.upper()}")
        if env:
            return Setting(env, "environment")
        if key in config:
            return Setting(config[key], "config")
        return Setting(default, "default")

    def describe(self) -> dict[str, dict[str, Any]]:
        paths = {"essentials": str(self.essentials), "assets": str(self.assets)}
        return {
            key: {"value": paths.get(key, s.value), "origin": s.origin}
            for key in KEYS
            for s in [getattr(self, f"_{key}")]
        }

    def set(self, key: str, value: str) -> list[str]:
        """Save a setting. An empty value restores the default. Returns warnings."""
        warnings: list[str] = []
        if key not in KEYS:
            raise UsageError(f"Unknown setting {key!r}.", choices=list(KEYS))
        if key == "app_name" and value and not _APP_NAME.fullmatch(value):
            raise UsageError(f"Invalid app_name {value!r}. Use a name such as MyApp or MyApp/1.2.")
        if key == "essentials":
            warnings = self._set_essentials(value)
        else:
            if key == "assets" and value:
                value = str(_absolute(value))
                if not Path(value).is_dir():
                    raise AssetsUnavailableError(
                        f"{value} does not exist. Create it, or mount its disk, then try again.", path=value
                    )
            if key == "blender" and value and os.sep in value:
                value = str(_absolute(value))
            config = {**self._config, key: value}
            _write(self.config_file, {k: v for k, v in config.items() if v})
        self.reload()
        return warnings

    def _set_essentials(self, value: str) -> list[str]:
        target = _absolute(value) if value else default_essentials()
        old_index, new_index = self.essentials / "index.sqlite3", target / "index.sqlite3"
        if old_index.exists() and new_index != old_index:
            # It knows which projects use which assets, and without that gc would delete assets in use.
            with closing(Index(old_index, self.assets)) as old, closing(Index(new_index, self.assets)) as new:
                old.check()
                new.carry_over(old_index)
        # Carry the other settings over too. The target may have old ones, from before an earlier move.
        warnings = []
        settings = {k: v for k, v in self._config.items() if k != "essentials"}
        replaced = {k: v for k, v in _read(target / "config.json").items() if k != "essentials"}
        if replaced and replaced != settings:
            values = ", ".join(f"{k}={v}" for k, v in replaced.items())
            warnings.append(f"{target} already had settings, which the current ones replaced: {values}.")
        _write(target / "config.json", settings)
        if target != default_essentials():
            _write(self._pointer_file, {**_read(self._pointer_file), "essentials": str(target)})
        return warnings
