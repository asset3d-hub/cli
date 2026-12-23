"""Blender 5.x, driven headlessly through ``blender_adapter.py``."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ..errors import EngineError, UsageError

_ADAPTER = Path(__file__).with_name("blender_adapter.py")


class Blender:
    name = "blender"

    def __init__(self, executable: str | None) -> None:
        self._executable = executable

    def _find(self) -> str:
        name = os.path.expanduser(self._executable or "blender")  # noqa: PTH111
        if Path(name).name != name:
            found = shutil.which(os.path.abspath(name))  # noqa: PTH100
        else:
            # Not plain which(): on Windows that also looks in the current folder, which may be untrusted.
            folders = [Path(p) for p in os.environ.get("PATH", "").split(os.pathsep) if Path(p).is_absolute()]
            found = next((hit for folder in folders if (hit := shutil.which(str(folder / name)))), None)
        if not found:
            where = f"at {self._executable}" if self._executable else "on PATH"
            raise EngineError(
                f"Blender was not found {where}. Install Blender 5 or newer, or run: "
                "asset3d-hub config set blender /path/to/blender"
            )
        return found

    def check(self, scene: Path, target: str | None) -> None:
        self._find()
        if target:
            self._run(scene, [], target, check=True)

    def import_assets(self, scene: Path, assets: list[dict[str, Any]], target: str | None) -> dict[str, Any]:
        return self._run(scene, assets, target)

    def _run(
        self, scene: Path, assets: list[dict[str, Any]], target: str | None, check: bool = False
    ) -> dict[str, Any]:
        executable = self._find()
        exists = scene.exists()
        backup = scene.with_name(scene.name + ".bak") if exists else None
        with tempfile.TemporaryDirectory(prefix="asset3d-hub-") as folder:
            job, result = Path(folder, "job.json"), Path(folder, "result.json")
            job.write_text(
                json.dumps(
                    {
                        "scene": str(scene),
                        "exists": exists,
                        "backup": str(backup) if backup else None,
                        "assets": assets,
                        "object": target,
                        "check": check,
                        "result": str(result),
                    }
                ),
                "utf-8",
            )
            command = [executable, "-b", "--factory-startup", "--disable-autoexec"]
            command += ["--python-exit-code", "1", "--python", str(_ADAPTER), "--", str(job)]
            try:
                run = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    cwd=folder,
                    env=_environment(),
                )
            except OSError as exc:
                raise EngineError(f"Could not start Blender: {exc}") from exc
            try:
                data = json.loads(result.read_text("utf-8"))
            except (OSError, ValueError):
                log = (run.stdout + run.stderr).strip().splitlines()[-20:]
                raise EngineError(f"Blender stopped with exit code {run.returncode}.", log=log) from None
        if error := data.get("error"):
            kind = UsageError if data.get("bad_usage") else EngineError
            raise kind(error, **data.get("details", {}))
        return {**data, "backup": str(backup) if backup else None}


def _environment() -> dict[str, str]:
    """The environment without any Python virtual environment.

    A Blender that uses the system's Python would otherwise adopt an active one of the same version, and lose
    the packages it needs, such as numpy.
    """
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV")}
    folders = env.get("PATH", "").split(os.pathsep)
    env["PATH"] = os.pathsep.join(f for f in folders if not Path(f).parent.joinpath("pyvenv.cfg").is_file())
    return env
