from __future__ import annotations

import numpy as np
import pytest

from apartment_monitor.frames import Frame


def make_image(value: int = 100, w: int = 320, h: int = 240) -> np.ndarray:
    return np.full((h, w, 3), value, dtype=np.uint8)


def make_frame(t: float, value: int = 100, w: int = 320, h: int = 240) -> Frame:
    return Frame(image=make_image(value, w, h), mono=t, wall=1_764_000_000.0 + t)


class InlineExecutor:
    """Runs submitted work immediately so tests are deterministic."""

    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)

    def shutdown(self, wait=True):
        pass


@pytest.fixture
def inline_executor():
    return InlineExecutor()
