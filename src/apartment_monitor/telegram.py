"""Minimal Telegram Bot API client.

Errors are split by what the caller should do about them:

- ``RetryableError``: try again later (network down, Telegram overloaded or
  rate limiting, or a configuration problem the owner can fix remotely, such as
  a revoked token). Nothing is lost.
- ``PermanentError``: this particular message can never be delivered (e.g. the
  file is too large). Drop it and move on.

The bot token is part of every request URL, so it is scrubbed from all error
messages before they can reach a log.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

API_URL = "https://api.telegram.org"
# Bot API upload limits.
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024

# How long to wait before retrying after a configuration error (bad token,
# wrong chat id, bot blocked). Long, since a person has to fix it.
CONFIG_ERROR_RETRY_S = 300.0


class TelegramError(Exception):
    pass


class RetryableError(TelegramError):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PermanentError(TelegramError):
    pass


class TelegramClient:
    def __init__(
        self,
        token: str,
        base_url: str = API_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._token = token
        self._http = httpx.Client(
            base_url=f"{base_url}/bot{token}/",
            transport=transport,
            timeout=httpx.Timeout(connect=15.0, read=60.0, write=300.0, pool=15.0),
        )

    def close(self) -> None:
        self._http.close()

    def get_me(self) -> dict:
        return self._call("getMe")

    def get_updates(
        self,
        offset: int | None = None,
        timeout: int = 0,
        allowed_updates: list[str] | None = None,
    ) -> list[dict]:
        data: dict[str, Any] = {"timeout": timeout}
        if offset is not None:
            data["offset"] = offset
        if allowed_updates is not None:
            data["allowed_updates"] = allowed_updates
        return self._call("getUpdates", data, read_timeout=timeout + 30)

    def set_my_commands(self, commands: list[tuple[str, str]]) -> None:
        """Register the command menu shown in the Telegram app."""
        items = [{"command": name, "description": desc} for name, desc in commands]
        self._call("setMyCommands", {"commands": items})

    def send_message(self, chat_id: int | str, text: str) -> dict:
        return self._call("sendMessage", {"chat_id": chat_id, "text": text})

    def send_photo(self, chat_id: int | str, path: Path, caption: str = "") -> dict:
        self._check_size(path, MAX_PHOTO_BYTES)
        return self._upload("sendPhoto", "photo", chat_id, path, caption, "image/jpeg")

    def send_video(self, chat_id: int | str, path: Path, caption: str = "") -> dict:
        self._check_size(path, MAX_FILE_BYTES)
        return self._upload(
            "sendVideo", "video", chat_id, path, caption, "video/mp4", supports_streaming=True
        )

    def _upload(self, method, field, chat_id, path: Path, caption, mime, **extra) -> dict:
        data = {"chat_id": chat_id, "caption": caption, **extra}
        try:
            fh = path.open("rb")
        except FileNotFoundError:
            raise PermanentError(f"file no longer exists: {path}") from None
        with fh:
            return self._call(method, data, files={field: (path.name, fh, mime)})

    def _check_size(self, path: Path, limit: int) -> None:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            raise PermanentError(f"file no longer exists: {path}") from None
        if size > limit:
            raise PermanentError(
                f"{path.name} is {size / 1e6:.1f} MB; limit is {limit / 1e6:.0f} MB"
            )

    def _call(
        self,
        method: str,
        data: dict | None = None,
        files: dict | None = None,
        read_timeout: float | None = None,
    ) -> Any:
        data = {k: _form_value(v) for k, v in (data or {}).items()}
        timeout = None
        if read_timeout is not None:
            timeout = httpx.Timeout(connect=15.0, read=read_timeout, write=300.0, pool=15.0)
        try:
            kwargs: dict[str, Any] = {"data": data, "files": files}
            if timeout is not None:
                kwargs["timeout"] = timeout
            response = self._http.post(method, **kwargs)
        except httpx.HTTPError as exc:
            raise RetryableError(self._scrub(f"{type(exc).__name__}: {exc}")) from None

        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.is_success and body.get("ok"):
            return body.get("result")
        raise self._error(response.status_code, body)

    def _error(self, status: int, body: dict) -> TelegramError:
        code = body.get("error_code", status)
        description = self._scrub(str(body.get("description", f"HTTP {status}")))
        message = f"Telegram {code}: {description}"
        lowered = description.lower()
        if code == 429:
            retry_after = (body.get("parameters") or {}).get("retry_after")
            return RetryableError(message, float(retry_after) if retry_after else None)
        if code >= 500:
            return RetryableError(message)
        if code in (401, 403, 404) or "chat not found" in lowered:
            return RetryableError(f"{message} (check bot token / chat id)", CONFIG_ERROR_RETRY_S)
        return PermanentError(message)

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "<token>") if self._token else text


def _form_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list | dict):
        return json.dumps(value)
    return str(value)
