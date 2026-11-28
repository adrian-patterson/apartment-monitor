"""On-disk layout of recordings, atomic writes, and retention.

Layout::

    <root>/2026-12-03/14-22-07.mp4       clip (video + audio)
    <root>/2026-12-03/14-22-07.jpg       snapshot of the triggering frame
    <root>/2026-12-03/14-22-07.json      metadata (reasons, times, parts)
    <root>/2026-12-03/14-22-07_p2.mp4    continuation of a long event

Files being written carry a ``.partial`` suffix and are renamed when complete,
so anything without it is safe to read or upload.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

PARTIAL = ".partial"


@dataclass(frozen=True)
class ClipPaths:
    video: Path
    video_partial: Path
    audio_partial: Path
    snapshot: Path
    metadata: Path


class Storage:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def new_event_id(self, wall: float) -> str:
        """Event id from local time, made unique if a clip already exists."""
        base = datetime.fromtimestamp(wall).strftime("%Y-%m-%dT%H-%M-%S")
        event_id, n = base, 1
        while self.paths(event_id, 1).snapshot.exists():
            n += 1
            event_id = f"{base}-{n}"
        return event_id

    def paths(self, event_id: str, part: int) -> ClipPaths:
        day, _, clock = event_id.partition("T")
        stem = clock if part == 1 else f"{clock}_p{part}"
        d = self.root / day
        return ClipPaths(
            video=d / f"{stem}.mp4",
            video_partial=d / f"{stem}.mp4{PARTIAL}",
            audio_partial=d / f"{stem}.wav{PARTIAL}",
            snapshot=d / f"{stem}.jpg",
            metadata=d / f"{stem}.json",
        )


def write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + PARTIAL)
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def write_json_atomic(path: Path, obj: object) -> None:
    write_bytes_atomic(path, json.dumps(obj, indent=2, sort_keys=True).encode())


def enforce_retention(
    root: Path,
    max_age_days: float,
    max_used_fraction: float,
    now: float | None = None,
    disk_usage: Callable[[Path], tuple[int, int, int]] = shutil.disk_usage,
) -> list[Path]:
    """Delete old recordings; return the deleted files.

    Files are grouped by clip (same directory and stem) so a clip's video,
    snapshot and metadata go together. Groups older than ``max_age_days`` are
    removed, then the oldest groups until the disk is no fuller than
    ``max_used_fraction``. Groups still being written are never touched.
    """
    root = Path(root)
    if not root.exists():
        return []
    now = time.time() if now is None else now
    groups: dict[tuple[Path, str], list[Path]] = defaultdict(list)
    for path in root.rglob("*"):
        if path.is_file():
            groups[(path.parent, path.name.split(".", 1)[0])].append(path)

    def newest_mtime(files: list[Path]) -> float:
        return max(f.stat().st_mtime for f in files)

    ordered = sorted(
        (files for files in groups.values() if not any(f.name.endswith(PARTIAL) for f in files)),
        key=newest_mtime,
    )
    deleted: list[Path] = []

    def remove(files: list[Path]) -> None:
        for f in files:
            try:
                f.unlink()
                deleted.append(f)
            except FileNotFoundError:
                pass

    cutoff = now - max_age_days * 86400
    while ordered and newest_mtime(ordered[0]) < cutoff:
        remove(ordered.pop(0))

    def too_full() -> bool:
        total, used, _ = disk_usage(root)
        return total > 0 and used / total > max_used_fraction

    while ordered and too_full():
        remove(ordered.pop(0))
    if too_full():
        log.warning("disk still above %.0f%% after retention", max_used_fraction * 100)

    for d in sorted((p for p in root.iterdir() if p.is_dir()), reverse=True):
        try:
            d.rmdir()  # only succeeds when empty
        except OSError:
            pass
    if deleted:
        log.info("retention removed %d file(s)", len(deleted))
    return deleted
