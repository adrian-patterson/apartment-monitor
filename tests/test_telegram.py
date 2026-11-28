from __future__ import annotations

import httpx
import pytest

from apartment_monitor.telegram import PermanentError, RetryableError, TelegramClient

TOKEN = "123:SECRET"


def client_with(handler) -> TelegramClient:
    return TelegramClient(TOKEN, transport=httpx.MockTransport(handler))


def ok(result=None):
    return httpx.Response(200, json={"ok": True, "result": result or {}})


def fail(status, description, **extra):
    body = {"ok": False, "error_code": status, "description": description, **extra}
    return httpx.Response(status, json=body)


def test_send_message_posts_form():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = request.content.decode()
        return ok({"message_id": 1})

    assert client_with(handler).send_message(42, "hi") == {"message_id": 1}
    assert seen["url"].endswith(f"/bot{TOKEN}/sendMessage")
    assert "chat_id=42" in seen["body"] and "text=hi" in seen["body"]


def test_send_video_uploads_file(tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"\x00" * 100)
    seen = {}

    def handler(request):
        seen["body"] = request.read()
        return ok()

    client_with(handler).send_video(42, video, "cap")
    assert b'name="video"; filename="clip.mp4"' in seen["body"]
    assert b"supports_streaming" in seen["body"] and b"true" in seen["body"]


def test_rate_limit_is_retryable_with_delay():
    client = client_with(lambda r: fail(429, "Too Many Requests", parameters={"retry_after": 7}))
    with pytest.raises(RetryableError) as info:
        client.send_message(1, "x")
    assert info.value.retry_after == 7.0


@pytest.mark.parametrize("status", [500, 502])
def test_server_errors_are_retryable(status):
    with pytest.raises(RetryableError):
        client_with(lambda r: fail(status, "Bad Gateway")).send_message(1, "x")


def test_bad_token_retries_slowly_and_hides_token():
    def handler(request):
        return fail(401, f"Unauthorized for {TOKEN}")

    with pytest.raises(RetryableError) as info:
        client_with(handler).send_message(1, "x")
    assert info.value.retry_after == 300.0
    assert TOKEN not in str(info.value)


def test_network_error_is_retryable_and_hides_token():
    def handler(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")

    with pytest.raises(RetryableError) as info:
        client_with(handler).send_message(1, "x")
    assert TOKEN not in str(info.value)


def test_bad_request_is_permanent():
    with pytest.raises(PermanentError):
        client_with(lambda r: fail(400, "Bad Request: message is too long")).send_message(1, "x")


def test_missing_or_oversized_file_is_permanent(tmp_path):
    client = client_with(lambda r: ok())
    with pytest.raises(PermanentError, match="no longer exists"):
        client.send_photo(1, tmp_path / "gone.jpg")
    big = tmp_path / "big.jpg"
    with big.open("wb") as fh:
        fh.truncate(11 * 1024 * 1024)
    with pytest.raises(PermanentError, match="limit"):
        client.send_photo(1, big)


def test_set_my_commands_sends_json():
    seen = {}

    def handler(request):
        seen["body"] = request.content.decode()
        return ok(True)

    client_with(handler).set_my_commands([("status", "Health")])
    assert "commands=%5B%7B%22command%22%3A+%22status%22" in seen["body"]
