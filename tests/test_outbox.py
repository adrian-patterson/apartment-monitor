from __future__ import annotations

from pathlib import Path

from apartment_monitor.outbox import Outbox


def test_priority_then_fifo(tmp_path):
    box = Outbox(tmp_path / "o.db")
    v = box.enqueue("video", "clip", Path("a.mp4"))
    p1 = box.enqueue("photo", "p1", Path("a.jpg"))
    t = box.enqueue("text", "hello")
    p2 = box.enqueue("photo", "p2", Path("b.jpg"))
    order = []
    while (msg := box.next_pending()) is not None:
        order.append(msg.id)
        box.mark_sent(msg.id)
    assert order == [t, p1, p2, v]


def test_failure_keeps_pending_and_dead_does_not(tmp_path):
    box = Outbox(tmp_path / "o.db")
    a = box.enqueue("text", "a")
    box.record_failure(a, "offline")
    msg = box.next_pending()
    assert msg.id == a and msg.attempts == 1
    box.mark_dead(a, "too big")
    assert box.next_pending() is None
    assert box.pending_count() == 0


def test_survives_reopen(tmp_path):
    path = tmp_path / "state" / "o.db"
    box = Outbox(path)
    box.enqueue("photo", "cap", Path("/x/y.jpg"), created_at=123.0)
    box.close()
    msg = Outbox(path).next_pending()
    assert (msg.kind, msg.text, msg.created_at) == ("photo", "cap", 123.0)
    assert msg.path == Path("/x/y.jpg")


def test_prune_keeps_pending(tmp_path):
    box = Outbox(tmp_path / "o.db")
    old_sent = box.enqueue("text", "old", created_at=0.0)
    box.mark_sent(old_sent, 1.0)
    old_pending = box.enqueue("text", "still waiting", created_at=0.0)
    recent = box.enqueue("text", "recent", created_at=10 * 86400)
    box.mark_sent(recent)
    assert box.prune(keep_sent_days=5, now=11 * 86400) == 1
    assert box.next_pending().id == old_pending
