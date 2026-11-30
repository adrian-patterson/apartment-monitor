import logging

import httpx
import pytest

from apartment_monitor.cli import configure_logging

TOKEN = "123456:SECRET-token"


@pytest.mark.parametrize("level", ["DEBUG", "INFO"])
def test_http_request_logs_never_contain_the_bot_token(level, caplog):
    configure_logging(level)
    caplog.set_level(logging.DEBUG)  # root at DEBUG; library loggers keep their own level

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
    with httpx.Client(transport=transport) as client:
        client.post(f"https://api.telegram.org/bot{TOKEN}/getMe")

    assert TOKEN not in caplog.text
