import os
from datetime import datetime

from apartment_monitor.storage import Storage, enforce_retention, write_json_atomic


def test_paths_layout(tmp_path):
    s = Storage(tmp_path)
    p1 = s.paths("2026-12-03T14-22-07", 1)
    p2 = s.paths("2026-12-03T14-22-07", 2)
    assert p1.video == tmp_path / "2026-12-03" / "14-22-07.mp4"
    assert p1.video_partial.name == "14-22-07.mp4.partial"
    assert p2.snapshot == tmp_path / "2026-12-03" / "14-22-07_p2.jpg"


def test_event_id_unique_within_same_second(tmp_path):
    s = Storage(tmp_path)
    wall = datetime(2026, 12, 3, 14, 22, 7).timestamp()
    first = s.new_event_id(wall)
    snap = s.paths(first, 1).snapshot
    snap.parent.mkdir(parents=True)
    snap.write_bytes(b"x")
    second = s.new_event_id(wall)
    assert first == "2026-12-03T14-22-07"
    assert second == "2026-12-03T14-22-07-2"


def _clip(root, day, stem, mtime, partial=False):
    d = root / day
    d.mkdir(parents=True, exist_ok=True)
    names = [f"{stem}.mp4.partial"] if partial else [f"{stem}.mp4", f"{stem}.jpg", f"{stem}.json"]
    for n in names:
        f = d / n
        f.write_bytes(b"x" * 10)
        os.utime(f, (mtime, mtime))


def test_retention_by_age_removes_whole_clips_and_empty_dirs(tmp_path):
    now = 1_000_000_000.0
    _clip(tmp_path, "old-day", "01-00-00", now - 50 * 86400)
    _clip(tmp_path, "new-day", "02-00-00", now - 1 * 86400)
    deleted = enforce_retention(tmp_path, 45, 0.99, now=now, disk_usage=lambda _: (100, 1, 99))
    assert len(deleted) == 3
    assert not (tmp_path / "old-day").exists()
    assert (tmp_path / "new-day" / "02-00-00.mp4").exists()


def test_retention_by_disk_usage_deletes_oldest_first(tmp_path):
    now = 1_000_000_000.0
    for i in range(5):
        _clip(tmp_path, "day", f"0{i}-00-00", now - (10 - i) * 3600)

    def usage(_):
        clips = len(list((tmp_path / "day").glob("*.mp4")))
        return (100, 50 + clips * 10, 0)  # each clip uses 10% of the disk

    enforce_retention(tmp_path, 45, 0.75, now=now, disk_usage=usage)
    left = sorted(p.name for p in (tmp_path / "day").glob("*.mp4"))
    assert left == ["03-00-00.mp4", "04-00-00.mp4"]


def test_retention_never_touches_partial_files(tmp_path):
    now = 1_000_000_000.0
    _clip(tmp_path, "day", "01-00-00", now - 90 * 86400, partial=True)
    enforce_retention(tmp_path, 45, 0.0, now=now, disk_usage=lambda _: (100, 100, 0))
    assert (tmp_path / "day" / "01-00-00.mp4.partial").exists()


def test_write_json_atomic(tmp_path):
    p = tmp_path / "sub" / "m.json"
    write_json_atomic(p, {"a": 1})
    assert p.read_text().strip().startswith("{")
    assert not list(tmp_path.rglob("*.partial"))
