from apartment_monitor.frames import FrameRingBuffer

from .conftest import make_frame


def test_ring_buffer_keeps_only_recent_seconds():
    ring = FrameRingBuffer(seconds=1.0)
    for i in range(12):
        ring.push(make_frame(i * 0.25))  # exact in binary floating point
    frames = ring.snapshot()
    assert [f.mono for f in frames] == [1.75, 2.0, 2.25, 2.5, 2.75]


def test_clear():
    ring = FrameRingBuffer(seconds=5)
    ring.push(make_frame(0))
    ring.clear()
    assert len(ring) == 0
