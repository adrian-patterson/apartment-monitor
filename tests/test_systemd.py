from __future__ import annotations

import os
import socket
import tempfile

import pytest

from apartment_monitor.systemd import Watchdog, notify


@pytest.fixture
def notify_socket():
    # AF_UNIX paths are limited to ~104 bytes, so avoid pytest's long tmp_path.
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        path = os.path.join(d, "notify")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.bind(path)
        sock.settimeout(1)
        yield path, sock
        sock.close()


def test_notify_sends_datagram(notify_socket):
    path, sock = notify_socket
    assert notify("READY=1\nSTATUS=monitoring", {"NOTIFY_SOCKET": path})
    assert sock.recv(1024) == b"READY=1\nSTATUS=monitoring"


def test_notify_outside_systemd_is_a_no_op():
    assert notify("READY=1", {}) is False


def test_notify_survives_missing_socket():
    assert notify("READY=1", {"NOTIFY_SOCKET": "/tmp/does-not-exist/notify"}) is False


def test_watchdog_disabled_without_systemd():
    sent = []
    wd = Watchdog(env={}, send=sent.append)
    wd.ping()
    assert not wd.enabled and sent == []


def test_watchdog_pings_at_half_interval_capped_at_10s():
    now = [0.0]
    sent = []
    wd = Watchdog(env={"WATCHDOG_USEC": "120000000"}, clock=lambda: now[0], send=sent.append)
    assert wd.interval_s == 10.0
    for t in (0, 3, 9.9, 10, 15, 20.5):
        now[0] = t
        wd.ping()
    assert sent == ["WATCHDOG=1"] * 3  # at 0, 10, 20.5

    short = Watchdog(env={"WATCHDOG_USEC": "4000000"}, send=sent.append)
    assert short.interval_s == 2.0


def test_watchdog_meant_for_another_process_is_ignored():
    wd = Watchdog(env={"WATCHDOG_USEC": "120000000", "WATCHDOG_PID": "1"}, send=print)
    assert not wd.enabled
