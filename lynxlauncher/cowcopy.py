"""Copy files so that no two profiles ever share one file on disk.

Gale hard-links mod files into profiles, so rewriting one rewrites them all. The manager
copies instead. On btrfs and XFS (CachyOS defaults to btrfs) the copy is a reflink: it
shares the data blocks until either side changes, so it is instant and takes no extra
space, but a write to one copy never reaches the other. Elsewhere it's a normal copy.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

FICLONE = 0x40049409  # Linux ioctl: make dst a copy-on-write clone of src

_reflink_ok: bool | None = None  # cleared to False after the first "not supported"


def _try_reflink(src: Path, dst: Path) -> bool:
    global _reflink_ok
    if _reflink_ok is False or not sys.platform.startswith("linux"):
        return False
    import fcntl

    try:
        with open(src, "rb") as s, open(dst, "wb") as d:
            fcntl.ioctl(d.fileno(), FICLONE, s.fileno())
    except OSError:
        try:
            dst.unlink()
        except OSError:
            pass
        _reflink_ok = False if _reflink_ok is None else _reflink_ok
        return False
    _reflink_ok = True
    shutil.copystat(src, dst)
    return True


def copy_file(src: Path, dst: Path) -> bool:
    """Copy src to dst as an independent file. True if it was a copy-on-write clone."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if _try_reflink(src, dst):
        return True
    shutil.copy2(src, dst)  # follows symlinks: the copy is always a real file
    return False


@dataclass
class CopyStats:
    files: int = 0
    bytes: int = 0
    cloned: int = 0


def scan(src: Path) -> tuple[int, int]:
    files = size = 0
    for root, _dirs, names in os.walk(src):
        for n in names:
            try:
                size += os.stat(os.path.join(root, n)).st_size
            except OSError:
                continue
            files += 1
    return files, size


def copy_tree(src: Path, dst: Path, progress: Callable[[int, int], None] | None = None,
              skip: Callable[[str], bool] | None = None) -> CopyStats:
    """Copy the folder src to dst (which must not exist), each file independent.

    Copies into a temporary sibling first and renames it at the end, so a failed or
    interrupted copy never leaves a half-made dst behind.
    """
    src, dst = Path(src), Path(dst)
    if dst.exists():
        raise FileExistsError(dst)
    total_files, total_bytes = scan(src)
    tmp = dst.with_name(dst.name + ".lynx-copying")
    if tmp.exists():
        shutil.rmtree(tmp)
    stats = CopyStats()
    try:
        for root, dirs, names in os.walk(src):
            rel_root = os.path.relpath(root, src)
            dirs.sort()
            for n in sorted(names):
                rel = n if rel_root == "." else f"{rel_root}/{n}".replace(os.sep, "/")
                if skip and skip(rel):
                    continue
                s = Path(root) / n
                if copy_file(s, tmp / rel):
                    stats.cloned += 1
                stats.files += 1
                stats.bytes += s.stat().st_size
                if progress:
                    progress(stats.bytes, total_bytes)
            for d in dirs:  # keep empty folders too
                (tmp / os.path.relpath(Path(root) / d, src)).mkdir(parents=True, exist_ok=True)
        os.replace(tmp, dst)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return stats
