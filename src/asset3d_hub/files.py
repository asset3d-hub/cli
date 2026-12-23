"""Writing files safely in folders that other people or processes may also write to."""

from __future__ import annotations

import os
import secrets
import stat
import time
from pathlib import Path


def replace(source: Path, target: Path) -> None:
    """Rename over ``target``. Windows refuses for a moment while another process is doing the same."""
    for attempt in range(50):
        try:
            source.replace(target)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 49:
                raise
            time.sleep(0.02)


def write_text(path: Path, text: str) -> None:
    """Replace a file in one step, through a new file with an unpredictable name."""
    temp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        with temp.open("x", encoding="utf-8", newline="\n") as file:
            file.write(text)
        replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def is_private_file(path: Path) -> bool:
    """Whether this is our own regular file with no other name, so writing to it changes nothing else."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    mine = os.name != "posix" or info.st_uid == os.geteuid()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and mine


def no_symlink(path: str, flags: int) -> int:
    """For ``open(..., opener=no_symlink)``: fail on a symbolic link instead of writing to its target."""
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o666)
