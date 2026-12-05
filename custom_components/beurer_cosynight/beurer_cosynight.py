"""Beurer CosyNight cloud API client.

The client talks to Beurer's central login (an OAuth 2 token endpoint at
``sso.connect.beurer.com``) and to the CosyNight device API
(``cosynight.connect.beurer.com/api/v2``) the way the CosyNight Android app
1.8.0 does. The legacy backend (``cosynight.azurewebsites.net``) was stopped
on 2026-12-01.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import email.utils
import enum
import json
import logging
import math
import os
import tempfile
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping
from http import HTTPStatus
from typing import Any, Protocol, runtime_checkable

import aiohttp

SSO_URL = "https://sso.connect.beurer.com"
BASE_URL = "https://cosynight.connect.beurer.com"
TOKEN_URL = f"{SSO_URL}/connect/token"
DEVICE_API_URL = f"{BASE_URL}/api/v2/Device"
CLIENT_ID = "beurersso"
# The public client secret shipped in every copy of the CosyNight Android app
# (de.beurer.ubconnect 1.8.0, BuildConfig.CLIENT_SECRET). It identifies the
# app to Beurer's login server, not the user, and is the same for everyone.
CLIENT_SECRET = "xm(n%TJe:~6s#5Sw"  # secrets-scan: allow (public app secret)
SCOPE = "sso offline_access cosynight"
TOKEN_REQUEST_VERSION = "2"

_REQUEST_TIMEOUT = 10  # Seconds
_REFRESH_FRACTION = 0.8  # Refresh once 80% of the token lifetime has elapsed
_STORE_VERSION = 3  # Shape of the login state file; 2.x files have no version
_DEVICE_ACCESS_REFUSED = frozenset({HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN})
_SERVER_TEXT_LIMIT = 200  # Characters of server-supplied text kept in messages
_RETRY_AFTER_LIMIT = 64  # Characters of a Retry-After header worth parsing
# Seconds no grant is sent after a failed one (an outage or an unexpected
# answer); a 429 waits longer, and a Retry-After header is honoured within
# [_GRANT_COOLDOWN, _MAX_GRANT_COOLDOWN].
_GRANT_COOLDOWN = 60.0
_RATE_LIMITED_COOLDOWN = 300.0
_MAX_GRANT_COOLDOWN = 3600.0

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Error hierarchy
# ---------------------------------------------------------------------------


class LoginRejection(enum.StrEnum):
    """Why Beurer's login server rejected the email and password."""

    INVALID_CREDENTIALS = "invalid_credentials"  # secrets-scan: allow (enum name)
    ACCOUNT_NOT_CONFIRMED = "account_not_confirmed"
    ACCOUNT_LOCKED = "account_locked"
    PENDING_DELETION = "pending_deletion"


class BeurerCosyNightError(Exception):
    """Base exception for Beurer CosyNight."""


class AuthError(BeurerCosyNightError):
    """The login server rejected the email and password (``invalid_grant``).

    Only a new email and password can fix this, so callers ask the user to
    re-authenticate. ``reason`` says what the server named as the cause.
    """

    def __init__(
        self,
        message: str,
        reason: LoginRejection = LoginRejection.INVALID_CREDENTIALS,
    ) -> None:
        super().__init__(message)
        self.reason = reason


class ApiError(BeurerCosyNightError):
    """Any other failure; retrying later may succeed."""


class CannotConnectError(ApiError):
    """A server was unreachable, timed out or answered with HTTP 5xx.

    ``retry_after`` is the response's ``Retry-After`` header, if any.
    """

    def __init__(self, message: str, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class HttpStatusError(ApiError):
    """A server answered with HTTP 4xx; ``body`` is its JSON object, if any.

    ``retry_after`` is the response's ``Retry-After`` header, if any.
    """

    def __init__(
        self,
        status: int,
        body: Mapping[str, Any] | None = None,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.body = body
        self.retry_after = retry_after


class TokenRequestError(ApiError):
    """The login server refused a grant for a reason other than bad credentials."""

    def __init__(
        self,
        status: int,
        error: str | None,
        description: str | None,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(
            f"Beurer login server answered HTTP {status} "
            f"(error={error}, error_description={description})"
        )
        self.status = status
        self.error = error
        self.description = description
        self.retry_after = retry_after


class NoDeviceAccessError(ApiError):
    """The login works, but the account cannot reach any CosyNight device."""


# ---------------------------------------------------------------------------
# HTTP client protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class HttpClient(Protocol):
    """Abstract HTTP client for loose coupling and testability.

    Both methods return the decoded JSON body. They raise
    ``CannotConnectError`` when the server cannot be reached or answers
    HTTP 5xx, ``HttpStatusError`` for HTTP 4xx, and ``ApiError`` for a
    redirect (redirects are not followed) or a body that is not JSON.
    """

    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any: ...

    async def post(
        self,
        url: str,
        *,
        data: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any: ...

    async def close(self) -> None: ...


# ---------------------------------------------------------------------------
# AiohttpClient — production implementation
# ---------------------------------------------------------------------------


class AiohttpClient:
    """HttpClient implementation backed by aiohttp.ClientSession.

    Redirects are not followed: a 307/308 would re-send a token request's
    form, password or refresh token included, to wherever it points.
    """

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        return await self._request("GET", url, headers=headers, timeout=timeout)

    async def post(
        self,
        url: str,
        *,
        data: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        return await self._request(
            "POST", url, data=data, json=json, headers=headers, timeout=timeout
        )

    async def _request(
        self, method: str, url: str, *, timeout: float | None, **kwargs: Any
    ) -> Any:
        host = urllib.parse.urlsplit(url).hostname
        client_timeout = aiohttp.ClientTimeout(total=timeout) if timeout else None
        try:
            async with self._session.request(
                method, url, timeout=client_timeout, allow_redirects=False, **kwargs
            ) as resp:
                retry_after = resp.headers.get("Retry-After")
                if resp.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
                    raise CannotConnectError(
                        f"{host} answered HTTP {resp.status}", retry_after
                    )
                if resp.status >= HTTPStatus.BAD_REQUEST:
                    raise HttpStatusError(
                        resp.status, await _error_body(resp), retry_after
                    )
                if resp.status >= HTTPStatus.MULTIPLE_CHOICES:
                    raise ApiError(
                        f"{host} answered HTTP {resp.status}, a redirect, which "
                        "is not followed"
                    )
                return await resp.json()
        except BeurerCosyNightError:
            raise
        except (aiohttp.ClientConnectionError, TimeoutError) as err:
            raise CannotConnectError(
                f"cannot reach {host} ({type(err).__name__})"
            ) from err
        except (aiohttp.ClientError, ValueError) as err:
            raise ApiError(
                f"unreadable answer from {host} ({type(err).__name__})"
            ) from err

    async def close(self) -> None:
        """No-op — HA's shared session is managed by async_get_clientsession."""


async def _error_body(resp: aiohttp.ClientResponse) -> Mapping[str, Any] | None:
    """Return an error response's JSON object, or None when it has none."""
    try:
        body = await resp.json(content_type=None)
    except (aiohttp.ClientError, ValueError):
        return None
    return body if isinstance(body, Mapping) else None


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class Device:
    active: bool
    id: str
    name: str
    requiresUpdate: bool = False


@dataclasses.dataclass
class Quickstart:
    bodySetting: int
    feetSetting: int
    id: str
    timespan: int  # Seconds


@dataclasses.dataclass
class Status:
    active: bool
    bodySetting: int
    feetSetting: int
    heartbeat: int
    id: str
    name: str
    requiresUpdate: bool
    timer: int


@dataclasses.dataclass(frozen=True)
class _Token:
    access_token: str
    refresh_token: str
    token_type: str
    expires_in: float  # Seconds the access token is valid
    received_at: float  # Unix time the token arrived


def _expired(token: _Token, now: float) -> bool:
    return now - token.received_at >= token.expires_in


_NUMBER = (int, float)


def _field(
    body: Mapping[str, Any], key: str, kind: type | tuple[type, ...], what: str
) -> Any:
    """Return ``body[key]`` when it has type ``kind``; raise ApiError otherwise.

    ``bool`` is not accepted where a number is expected.
    """
    value = body.get(key)
    if not isinstance(value, kind) or (kind is not bool and isinstance(value, bool)):
        raise ApiError(f"malformed {what}: {key} is missing or has the wrong type")
    return value


def _finite_number(body: Mapping[str, Any], key: str, what: str) -> float:
    """Return ``body[key]`` as a finite float; raise ApiError otherwise.

    JSON decoders accept ``NaN`` and ``Infinity``, and an integer too large
    for a float overflows, so neither passes as a time.
    """
    value = _field(body, key, _NUMBER, what)
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise ApiError(f"malformed {what}: {key} is not a finite number")
    return number


def _parse_token(body: Any, received_at: float) -> _Token:
    """Build a token from a token response; unknown fields are ignored."""
    if not isinstance(body, Mapping):
        raise ApiError("malformed token response: not a JSON object")
    expires_in = _finite_number(body, "expires_in", "token response")
    if expires_in <= 0:
        raise ApiError("malformed token response: expires_in is not positive")
    return _Token(
        access_token=_field(body, "access_token", str, "token response"),
        refresh_token=_field(body, "refresh_token", str, "token response"),
        token_type=_field(body, "token_type", str, "token response"),
        expires_in=expires_in,
        received_at=received_at,
    )


def _parse_device(body: Any) -> Device:
    """Build a Device; ``requieresUpdate`` is optional, unknown fields ignored."""
    if not isinstance(body, Mapping):
        raise ApiError("malformed device: not a JSON object")
    return Device(
        active=_field(body, "active", bool, "device"),
        id=_field(body, "id", str, "device"),
        name=_field(body, "name", str, "device"),
        requiresUpdate=body.get("requieresUpdate") is True,
    )


def _parse_status(body: Any) -> Status:
    """Build a Status; ``requieresUpdate`` is optional, unknown fields ignored."""
    if not isinstance(body, Mapping):
        raise ApiError("malformed status: not a JSON object")
    return Status(
        active=_field(body, "active", bool, "status"),
        bodySetting=_field(body, "bodySetting", int, "status"),
        feetSetting=_field(body, "feetSetting", int, "status"),
        heartbeat=_field(body, "heartbeat", int, "status"),
        id=_field(body, "id", str, "status"),
        name=_field(body, "name", str, "status"),
        requiresUpdate=body.get("requieresUpdate") is True,
        timer=_field(body, "timer", int, "status"),
    )


def _server_text(value: Any) -> str | None:
    """Return server-supplied text fit for a log line, or None if absent."""
    if value is None:
        return None
    text = str(value)[:_SERVER_TEXT_LIMIT]
    return "".join(c if c.isprintable() else "?" for c in text)


def _token_request_error(err: HttpStatusError) -> TokenRequestError:
    body = err.body or {}
    return TokenRequestError(
        err.status,
        _server_text(body.get("error")),
        _server_text(body.get("error_description")),
        err.retry_after,
    )


def _retry_after_seconds(value: str | None, now: float) -> float | None:
    """Return the seconds a ``Retry-After`` header asks for, or None.

    The header is delay-seconds or an HTTP date; anything else is ignored.
    """
    if value is None or len(value) > _RETRY_AFTER_LIMIT:
        return None
    text = value.strip()
    if text.isascii() and text.isdecimal():
        return float(text)
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        return None
    return max(0.0, when.timestamp() - now)


def _grant_cooldown(err: BeurerCosyNightError, now: float) -> float:
    """Return how long no grant may be sent after ``err`` failed one."""
    status: int | None = None
    retry_after: str | None = None
    if isinstance(err, TokenRequestError):
        status, retry_after = err.status, err.retry_after
    elif isinstance(err, CannotConnectError):
        retry_after = err.retry_after
    asked = _retry_after_seconds(retry_after, now)
    if asked is not None:
        return min(max(asked, _GRANT_COOLDOWN), _MAX_GRANT_COOLDOWN)
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return _RATE_LIMITED_COOLDOWN
    return _GRANT_COOLDOWN


def _classify_rejection(description: str | None) -> LoginRejection:
    """Map an ``invalid_grant`` description to its cause.

    The app 1.8.0 shows dedicated messages for ``account not confirmed``,
    ``account locked``, ``account is waiting for deletion`` and ``app is
    waiting for deletion``; any other description means wrong credentials.
    """
    text = (description or "").casefold()
    if "not confirmed" in text:
        return LoginRejection.ACCOUNT_NOT_CONFIRMED
    if "locked" in text:
        return LoginRejection.ACCOUNT_LOCKED
    if "deletion" in text:
        return LoginRejection.PENDING_DELETION
    return LoginRejection.INVALID_CREDENTIALS


def _no_device_access(operation: str, status: int) -> NoDeviceAccessError:
    return NoDeviceAccessError(
        f"The Beurer account has no CosyNight device access (device {operation} "
        f"answered HTTP {status}); sign in to the CosyNight app 1.8 once with "
        "this account"
    )


def _wall_clock() -> float:
    return time.time()


def forget_login_state(token_path: str) -> None:
    """Delete a stored token and any remembered login rejection.

    Synchronous; run it in an executor. Called after the user re-authenticates
    so that the next setup logs in with the new email and password.
    """
    try:
        os.remove(token_path)
    except FileNotFoundError:
        return
    except OSError as err:
        _LOGGER.warning(
            "Could not delete the stored Beurer login state (%s)", type(err).__name__
        )


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _GrantFailure:
    error: BeurerCosyNightError
    failed_at: float  # Clock time the grant failed
    cooldown: float  # Seconds no grant is sent after it

    def active(self, now: float) -> bool:
        return self.failed_at <= now < self.failed_at + self.cooldown


class BeurerCosyNight:
    """Beurer login and CosyNight device API for one account.

    The token and any login rejection are kept in a JSON file at
    ``token_path`` (``os.devnull`` keeps nothing), written atomically and
    readable by the owner only. A rejected email and password
    (``invalid_grant``) are remembered there, and no further password grant
    is sent until the file is cleared with ``forget_login_state``, so that
    repeated attempts cannot lock the account.

    Any other failed grant (an outage, a rate limit, an unexpected answer)
    starts a cooldown held in memory, during which no grant is sent. It lasts
    60 s, 300 s after a 429, or what a ``Retry-After`` header asks for,
    clamped to [60 s, 1 h]. Meanwhile a token that is due for refresh but not
    yet expired stays in use; a caller with no token, an expired one or one
    the device API refused gets the failed grant's error. Once the cooldown
    ends, the next call that needs a new token sends a grant again.
    """

    def __init__(
        self,
        client: HttpClient,
        *,
        token_path: str,
        username: str | None = None,
        password: str | None = None,
        clock: Callable[[], float] = _wall_clock,
    ) -> None:
        self._client = client
        self._token_path = token_path
        self._username = username
        self._password = password
        self._clock = clock
        self._token: _Token | None = None
        self._rejection: LoginRejection | None = None
        self._grant_failure: _GrantFailure | None = None
        self._loaded = False
        # One lock for every grant, so concurrent callers share one grant.
        self._token_lock = asyncio.Lock()

    # -- stored login state ------------------------------------------------

    def _read_state(self) -> None:
        """Load the token and any login rejection (sync — via to_thread)."""
        if self._token_path == os.devnull:
            return
        try:
            with open(self._token_path, encoding="utf-8") as file:
                stored = json.load(file)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as err:
            _LOGGER.warning(
                "Ignoring the unreadable Beurer login state (%s)", type(err).__name__
            )
            return
        if not isinstance(stored, dict) or stored.get("version") != _STORE_VERSION:
            _LOGGER.info("Ignoring a Beurer login state from an older version")
            return
        rejection = stored.get("login_rejected")
        if rejection is not None:
            try:
                self._rejection = LoginRejection(rejection)
            except ValueError:
                self._rejection = LoginRejection.INVALID_CREDENTIALS
        token = stored.get("token")
        if isinstance(token, dict):
            try:
                self._token = _parse_token(
                    token, _finite_number(token, "received_at", "stored token")
                )
            except ApiError:
                _LOGGER.warning("Ignoring a malformed stored Beurer token")

    def _write_state(self, state: dict[str, Any]) -> bool:
        """Persist the login state (sync — via to_thread); return success.

        The state goes to a temporary file in the same directory (created
        0600), is synced, and then replaces ``token_path``. A failed or
        interrupted write leaves the previous file whole, and a symlink at
        ``token_path`` is replaced, not followed.
        """
        if self._token_path == os.devnull:
            return True
        directory = os.path.dirname(self._token_path) or "."
        temporary: str | None = None
        try:
            os.makedirs(directory, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=directory,
                prefix=f".{os.path.basename(self._token_path)}.",
                suffix=".tmp",
                delete=False,
            ) as file:
                temporary = file.name
                json.dump(state, file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self._token_path)
        except OSError as err:
            _LOGGER.warning(
                "Could not save the Beurer login state (%s)", type(err).__name__
            )
            if temporary is not None:
                with contextlib.suppress(OSError):
                    os.remove(temporary)
            return False
        return True

    async def _save_state(self) -> bool:
        state = {
            "version": _STORE_VERSION,
            "token": None if self._token is None else dataclasses.asdict(self._token),
            "login_rejected": None if self._rejection is None else str(self._rejection),
        }
        return await asyncio.to_thread(self._write_state, state)

    # -- tokens --------------------------------------------------------------

    def _refresh_due(self, token: _Token) -> bool:
        elapsed = self._clock() - token.received_at
        return elapsed >= token.expires_in * _REFRESH_FRACTION

    async def _valid_token(
        self, *, refused: _Token | None = None
    ) -> tuple[_Token, bool]:
        """Return a usable token and whether this call obtained it.

        ``refused`` is a token the device API refused; it is replaced unless
        another caller has replaced it already.

        During a grant cooldown, a token past its refresh point but not yet
        expired is returned as it is: its refresh was sent and failed, and
        the first call after the cooldown sends it again. Any other caller
        gets the failed grant's error, raised with its traceback cleared so
        that repeated raises do not grow it.
        """
        async with self._token_lock:
            if not self._loaded:
                await asyncio.to_thread(self._read_state)
                self._loaded = True
            token = self._token
            if (
                token is not None
                and token is not refused
                and not self._refresh_due(token)
            ):
                return token, False
            now = self._clock()
            failure = self._grant_failure
            if failure is not None and failure.active(now):
                _LOGGER.debug(
                    "Not sending a Beurer grant for another %.0f s after a failed one",
                    failure.failed_at + failure.cooldown - now,
                )
                if (
                    token is not None
                    and token is not refused
                    and not _expired(token, now)
                ):
                    return token, False
                raise failure.error.with_traceback(None)
            self._grant_failure = None
            try:
                return await self._new_token(token), True
            except AuthError:
                raise
            except BeurerCosyNightError as err:
                now = self._clock()
                self._grant_failure = _GrantFailure(err, now, _grant_cooldown(err, now))
                raise

    async def _new_token(self, current: _Token | None) -> _Token:
        """Refresh ``current``; fall back to the password if the refresh is refused."""
        if current is not None:
            try:
                return await self._request_token(
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": current.refresh_token,
                    }
                )
            except TokenRequestError as err:
                if err.status != HTTPStatus.BAD_REQUEST:
                    raise
                _LOGGER.info(
                    "Beurer refused the token refresh, logging in again: %s", err
                )
                self._token = None
        return await self._password_login()

    async def _password_login(self) -> _Token:
        if self._rejection is not None:
            raise AuthError(
                "Beurer rejected the stored email and password earlier "
                f"({self._rejection}); waiting for re-authentication",
                self._rejection,
            )
        if not self._username or not self._password:
            raise AuthError("No Beurer email and password are stored")
        try:
            return await self._request_token(
                {
                    "grant_type": "password",
                    "username": self._username,
                    "password": self._password,
                }
            )
        except TokenRequestError as err:
            if err.status != HTTPStatus.BAD_REQUEST or err.error != "invalid_grant":
                raise
            self._rejection = _classify_rejection(err.description)
            self._token = None
            if not await self._save_state():
                _LOGGER.error(
                    "Could not save that Beurer rejected the email and password; "
                    "the stop on login attempts will not survive a Home "
                    "Assistant restart"
                )
            raise AuthError(
                f"Beurer rejected the email and password ({self._rejection}, "
                f"error_description={err.description})",
                self._rejection,
            ) from err

    async def _request_token(self, grant: dict[str, str]) -> _Token:
        form = {
            **grant,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "scope": SCOPE,
            "version": TOKEN_REQUEST_VERSION,
        }
        try:
            body = await self._client.post(
                TOKEN_URL, data=form, timeout=_REQUEST_TIMEOUT
            )
        except HttpStatusError as err:
            raise _token_request_error(err) from err
        self._token = _parse_token(body, received_at=self._clock())
        self._rejection = None
        await self._save_state()
        _LOGGER.debug("Obtained a Beurer token with a %s grant", grant["grant_type"])
        return self._token

    async def authenticate(self, username: str, password: str) -> None:
        """Log in, reusing a stored token when it is still fresh."""
        self._username = username
        self._password = password
        await self._valid_token()

    # -- device API ----------------------------------------------------------

    async def _authorized(
        self, operation: str, send: Callable[[dict[str, str]], Awaitable[Any]]
    ) -> Any:
        """Send a device request with a valid token.

        A 401/403 with a token obtained before this call gets one more try
        with a new token; a 401/403 with a new token means the account has no
        CosyNight device access.
        """
        token, obtained = await self._valid_token()
        try:
            return await send(_authorization(token))
        except HttpStatusError as err:
            if err.status not in _DEVICE_ACCESS_REFUSED:
                raise
            if obtained:
                raise _no_device_access(operation, err.status) from err
        token, _obtained = await self._valid_token(refused=token)
        try:
            return await send(_authorization(token))
        except HttpStatusError as err:
            if err.status in _DEVICE_ACCESS_REFUSED:
                raise _no_device_access(operation, err.status) from err
            raise

    async def list_devices(self) -> list[Device]:
        """List the account's blankets.

        Raises NoDeviceAccessError when the list is empty: the account has not
        been linked to CosyNight by signing into the app.
        """
        url = f"{DEVICE_API_URL}/List"
        body = await self._authorized(
            "List",
            lambda headers: self._client.get(
                url, headers=headers, timeout=_REQUEST_TIMEOUT
            ),
        )
        if not isinstance(body, Mapping) or not isinstance(body.get("devices"), list):
            raise ApiError("malformed device list: devices missing or not a list")
        devices = [_parse_device(device) for device in body["devices"]]
        if not devices:
            raise NoDeviceAccessError(
                "The Beurer account has no CosyNight device access (the device "
                "list is empty); sign in to the CosyNight app 1.8 once with this "
                "account"
            )
        return devices

    async def get_status(self, device_id: str) -> Status:
        url = f"{DEVICE_API_URL}/GetStatus"
        body = await self._authorized(
            "GetStatus",
            lambda headers: self._client.post(
                url, json={"id": device_id}, headers=headers, timeout=_REQUEST_TIMEOUT
            ),
        )
        return _parse_status(body)

    async def quickstart(self, quickstart: Quickstart) -> Status:
        url = f"{DEVICE_API_URL}/Quickstart"
        body = await self._authorized(
            "Quickstart",
            lambda headers: self._client.post(
                url,
                json=dataclasses.asdict(quickstart),
                headers=headers,
                timeout=_REQUEST_TIMEOUT,
            ),
        )
        return _parse_status(body)


def _authorization(token: _Token) -> dict[str, str]:
    return {"Authorization": f"{token.token_type} {token.access_token}"}
