"""API client for the Klafs sauna cloud.

Klafs reports most problems with HTTP 200: a rejected command is JSON with
``Success: false``, and an expired session is either ``LoginRequired: true`` or
the HTML login page. Three failed logins lock the account, so a rejected login
is never repeated until new credentials are supplied.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from typing import Any

import aiohttp

from .const import (
    API_BASE_URL,
    API_CHANGE_HUM_LEVEL_ENDPOINT,
    API_CHANGE_TEMPERATURE_ENDPOINT,
    API_GET_DATA_ENDPOINT,
    API_LOGIN_ENDPOINT,
    API_SAUNAS_ENDPOINT,
    API_SET_MODE_ENDPOINT,
    API_SET_SELECTED_TIME_ENDPOINT,
    API_START_CABIN_ENDPOINT,
    API_STOP_CABIN_ENDPOINT,
)

_LOGGER = logging.getLogger(__name__)

TIMEOUT = aiohttp.ClientTimeout(total=30)
# If a fresh login does not give a usable session, wait before the next one.
LOGIN_COOLDOWN = 600

_OPTION = re.compile(r'<option[^>]*value="([^"]+)"[^>]*>([^<]+)</option>')
_LOGIN_ERRORS = re.compile(
    r'<[^>]*class="[^"]*validation-summary-errors[^"]*"[^>]*>(.*?)</div>', re.S | re.I
)
# The field that the login itself sends. The PIN field may be masked too.
_PASSWORD_FIELD = re.compile(r'<input[^>]*\bname=["\']?Password\b', re.I)
_TAG = re.compile(r"<[^>]+>")


class KlafsError(Exception):
    """Klafs could not be reached or gave an answer that makes no sense."""


class KlafsAuthError(KlafsError):
    """Klafs rejected the user name or password."""


class KlafsSessionExpired(KlafsError):
    """The session is no longer valid."""


class KlafsCommandError(KlafsError):
    """Klafs refused a command and said why."""


def _field(data: dict[str, Any], name: str) -> Any:
    """Look up a field ignoring case; Klafs mixes PascalCase and camelCase."""
    name = name.lower()
    return next((v for k, v in data.items() if k.lower() == name), None)


def _text(value: Any) -> str:
    return " ".join(html.unescape(_TAG.sub(" ", str(value or ""))).split())


def _has_login_form(body: str) -> bool:
    return bool(_PASSWORD_FIELD.search(body))


def _is_login_page(path: str, body: str) -> bool:
    """Klafs redirects logged-out users to the login page.

    Pages for logged-in users can mention the login address too, for example in a
    script, so that alone proves nothing.
    """
    return path.lower().startswith(API_LOGIN_ENDPOINT.lower()) or _has_login_form(body)


class KlafsApiClient:
    """Klafs API client. Needs a session of its own, for its cookies."""

    def __init__(
        self, username: str, password: str, session: aiohttp.ClientSession
    ) -> None:
        """Initialize the API client."""
        self._username = username
        self._password = password
        self._session = session
        self._lock = asyncio.Lock()
        self._logins = 0
        self._last_login: float | None = None
        self._used_since_login = False
        self._useless_logins = 0
        self._rejected: str | None = None

    # ── requests ──
    async def _request(self, method: str, path: str, **kwargs: Any) -> tuple[int, str, str]:
        try:
            async with self._session.request(
                method, f"{API_BASE_URL}{path}", timeout=TIMEOUT, **kwargs
            ) as response:
                return response.status, response.url.path, await response.text()
        except (aiohttp.ClientError, TimeoutError, UnicodeDecodeError) as err:
            raise KlafsError(f"Klafs is not reachable: {type(err).__name__}") from err

    @staticmethod
    def _check(status: int, path: str, body: str) -> None:
        if status in (401, 403) or _is_login_page(path, body):
            raise KlafsSessionExpired("The Klafs session has expired")
        if status != 200:
            raise KlafsError(f"Klafs answered with HTTP {status}")

    async def _fetch(self, method: str, path: str, **kwargs: Any) -> str:
        """Send a request; if the session has expired, log in and send it once more.

        An expired session means Klafs did not carry the request out, so sending
        it again is safe, also for a start.
        """
        if not self._logins:
            await self._ensure_login(0)
        for last in (False, True):
            generation = self._logins
            status, final_path, body = await self._request(method, path, **kwargs)
            try:
                self._check(status, final_path, body)
                if (data := self._json(body)) and _field(data, "LoginRequired") is True:
                    raise KlafsSessionExpired("The Klafs session has expired")
            except KlafsSessionExpired:
                if last:
                    raise
                _LOGGER.debug("Klafs session expired, logging in again")
                await self._ensure_login(generation)
                continue
            self._used_since_login = True
            self._useless_logins = 0
            return body
        raise AssertionError  # unreachable

    @staticmethod
    def _json(body: str) -> dict[str, Any] | None:
        try:
            data = json.loads(body)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    # ── login ──
    async def _ensure_login(self, generation: int) -> None:
        """Log in unless another task has done so since ``generation``."""
        async with self._lock:
            if self._logins != generation:
                return
            await self._login()

    async def login(self) -> None:
        """Log in with the stored credentials."""
        async with self._lock:
            await self._login()

    async def _login(self) -> None:
        if self._rejected:
            raise KlafsAuthError(self._rejected)
        now = time.monotonic()
        if self._last_login is not None and not self._used_since_login:
            if now - self._last_login < LOGIN_COOLDOWN:
                raise KlafsError("Klafs ended the session right after login; waiting")
            if self._useless_logins:
                # Two in a row: stop before a third could lock the account
                self._rejected = "Klafs accepts the login but gives no session"
                raise KlafsAuthError(self._rejected)
            self._useless_logins += 1

        self._session.cookie_jar.clear()
        status, _, body = await self._request(
            "POST",
            API_LOGIN_ENDPOINT,
            data={"UserName": self._username, "Password": self._password},
        )
        if status >= 500:
            raise KlafsError(f"Klafs answered the login with HTTP {status}")
        if status != 200 or _has_login_form(body):
            match = _LOGIN_ERRORS.search(body)
            self._rejected = (match and _text(match.group(1))) or "Login rejected"
            raise KlafsAuthError(self._rejected)
        self._last_login = now
        self._used_since_login = False
        self._logins += 1
        _LOGGER.debug("Logged in to Klafs")

    # ── reading ──
    async def get_saunas(self) -> dict[str, Any]:
        """Get the saunas of the account from the app's start page."""
        body = await self._fetch("GET", API_SAUNAS_ENDPOINT)
        return {
            sauna_id: {"saunaId": sauna_id, "name": html.unescape(name).strip()}
            for sauna_id, name in _OPTION.findall(body)
            if len(sauna_id) > 10
        }

    async def get_sauna_status(self, sauna_id: str) -> dict[str, Any]:
        """Get the status of a sauna."""
        data = self._json(
            await self._fetch("GET", API_GET_DATA_ENDPOINT, params={"id": sauna_id})
        )
        if data is None or "isPoweredOn" not in data:
            reason = _text(_field(data or {}, "ErrorMessage"))
            raise KlafsError(reason or "Klafs did not send the status of the sauna")
        return data

    # ── commands ──
    async def _command(self, sauna_id: str, path: str, **values: Any) -> None:
        """Send a command. Raises unless Klafs confirms it. Values are never logged."""
        data = self._json(
            await self._fetch("POST", path, json={"id": sauna_id, **values})
        )
        if data is not None and _field(data, "Success") is True:
            return
        if data is not None and _field(data, "Success") is False:
            raise KlafsCommandError(
                _text(_field(data, "ErrorMessage")) or "Klafs refused without a reason"
            )
        raise KlafsError("Klafs did not confirm the command. Check the sauna itself")

    async def power_on(self, sauna_id: str, pin: str) -> None:
        """Start the sauna now."""
        await self._command(
            sauna_id,
            API_START_CABIN_ENDPOINT,
            pin=pin,
            time_selected=False,
            sel_hour=0,
            sel_min=0,
        )

    async def power_off(self, sauna_id: str) -> None:
        """Stop the sauna. Stopping twice is harmless, so one failure is retried."""
        try:
            await self._command(sauna_id, API_STOP_CABIN_ENDPOINT)
        except (KlafsAuthError, KlafsCommandError):
            raise
        except KlafsError:
            await self._command(sauna_id, API_STOP_CABIN_ENDPOINT)

    async def set_temperature(self, sauna_id: str, temperature: int) -> None:
        """Set the target temperature."""
        await self._command(
            sauna_id, API_CHANGE_TEMPERATURE_ENDPOINT, temperature=str(temperature)
        )

    async def set_humidity(self, sauna_id: str, level: int) -> None:
        """Set the humidity level (SANARIUM only)."""
        await self._command(sauna_id, API_CHANGE_HUM_LEVEL_ENDPOINT, level=level)

    async def set_mode(self, sauna_id: str, mode: int) -> None:
        """Set the mode (Sauna/SANARIUM/IR)."""
        await self._command(sauna_id, API_SET_MODE_ENDPOINT, selected_mode=mode)

    async def set_start_time(
        self, sauna_id: str, hour: int, minute: int, time_set: bool = True
    ) -> None:
        """Set the preset start time."""
        await self._command(
            sauna_id,
            API_SET_SELECTED_TIME_ENDPOINT,
            time_set=time_set,
            hours=hour,
            minutes=minute,
        )
