"""A fake Beurer cloud behind a real ``aiohttp.ClientSession``.

The fake serves Beurer's central login (``sso.connect.beurer.com``, a
Duende IdentityServer ``/connect/token`` endpoint) and the CosyNight v2
device API (``cosynight.connect.beurer.com/api/v2/Device/*``) as the
decompiled app 1.8.0 describes them. Any other host, including the stopped
legacy backend ``cosynight.azurewebsites.net``, answers like the stopped
Azure web app: HTTP 403 with an HTML body.

The session is a real ``ClientSession`` whose ``_request`` is replaced, the
same seam Home Assistant's own ``AiohttpClientMocker`` uses, so the
integration's ``AiohttpClient`` runs unchanged on top of it. Every request
is recorded, including requests to hosts the fake does not serve.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json as jsonlib
from collections.abc import Callable, Mapping
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qsl

import aiohttp
from multidict import CIMultiDict, CIMultiDictProxy
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)
from yarl import URL

SSO_HOST = "sso.connect.beurer.com"
TOKEN_URL = f"https://{SSO_HOST}/connect/token"
API_HOST = "cosynight.connect.beurer.com"
DEVICE_API_ROOT = f"https://{API_HOST}/api/v2/Device"
DEVICE_LIST_URL = f"{DEVICE_API_ROOT}/List"
GET_STATUS_URL = f"{DEVICE_API_ROOT}/GetStatus"
QUICKSTART_URL = f"{DEVICE_API_ROOT}/Quickstart"
LEGACY_HOST = "cosynight.azurewebsites.net"

CLIENT_ID = "beurersso"
SCOPE = "sso offline_access cosynight"
TOKEN_VERSION = "2"

# Synthetic account values, outside every production set.
EMAIL = "sleeper@example.invalid"
PASSWORD = "synthetic-password-1"  # secrets-scan: allow (synthetic)
NEW_PASSWORD = "synthetic-password-2"  # secrets-scan: allow (synthetic)

_FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"
_REDIRECTS = frozenset({301, 302, 303, 307, 308})  # aiohttp follows these
_MAX_REDIRECTS = 10  # aiohttp's default


def app_client_secret() -> str | None:
    """Return the integration's ``CLIENT_SECRET`` constant, if it has one.

    Looked up lazily so that a missing constant fails a test at the
    behaviour, not at import.
    """
    from custom_components.beurer_cosynight import beurer_cosynight as api

    value = getattr(api, "CLIENT_SECRET", None)
    if isinstance(value, str) and value:
        return value
    return None


# ---------------------------------------------------------------------------
# Replies and recorded requests
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Reply:
    """One scripted answer: a status with a JSON or text body, or a raise."""

    status: int = 200
    json: Any = None
    text: str | None = None
    exc: BaseException | None = None
    headers: Mapping[str, str] | None = None


def oauth_error(status: int, error: str | None, description: str | None) -> Reply:
    """An IdentityServer error reply: ``{"error": ..., "error_description": ...}``."""
    if error is None:
        return Reply(status=status, text="", headers={"Content-Type": "text/plain"})
    body: dict[str, str] = {"error": error}
    if description is not None:
        body["error_description"] = description
    return Reply(status=status, json=body)


def connection_refused() -> Reply:
    return Reply(exc=aiohttp.ClientConnectionError("synthetic connection refused"))


def timed_out() -> Reply:
    return Reply(exc=TimeoutError())


def redirect(status: int, location: str) -> Reply:
    """A redirect to ``location``; aiohttp follows it unless told not to."""
    return Reply(status=status, text="", headers={"Location": location})


def server_error(status: int) -> Reply:
    return Reply(
        status=status,
        text="<html>synthetic upstream failure</html>",
        headers={"Content-Type": "text/html; charset=utf-8"},
    )


@dataclasses.dataclass(frozen=True)
class SentRequest:
    """One request the integration sent, as the server would see it."""

    method: str
    url: str
    host: str
    path: str
    form: dict[str, str] | None
    json: Any
    headers: Mapping[str, str]

    @property
    def grant_type(self) -> str | None:
        return (self.form or {}).get("grant_type")

    @property
    def authorization(self) -> str | None:
        return self.headers.get("Authorization")

    def describe(self) -> str:
        grant = f" grant_type={self.grant_type}" if self.grant_type else ""
        return f"{self.method} {self.url}{grant}"


class FakeResponse(AiohttpClientMockResponse):
    """HA's mock response plus the parts of ``ClientResponse`` it lacks."""

    @property
    def ok(self) -> bool:
        return self.status < 400

    @property
    def reason(self) -> str:
        try:
            return HTTPStatus(self.status).phrase
        except ValueError:
            return ""

    async def json(  # type: ignore[override]
        self,
        *,
        encoding: str | None = None,
        loads: Callable[[str], Any] = jsonlib.loads,
        content_type: str | None = "application/json",
    ) -> Any:
        """Decode like aiohttp: refuse a non-JSON mimetype, empty body is None."""
        mimetype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if content_type is not None and content_type not in mimetype.lower():
            raise aiohttp.ContentTypeError(
                aiohttp.RequestInfo(
                    self.url, self.method, CIMultiDictProxy(CIMultiDict()), self.url
                ),
                (),
                status=self.status,
                message=f"Attempt to decode JSON with unexpected mimetype: {mimetype}",
                headers=self.headers,
            )
        text = self._response.decode(encoding or "utf-8")
        if not text.strip():
            return None
        return loads(text)


def _respond(method: str, url: URL, reply: Reply) -> FakeResponse:
    if reply.exc is not None:
        raise reply.exc
    headers = dict(reply.headers or {})
    if reply.json is not None:
        # Encoded with the standard library, not HA's orjson, so that a reply
        # can carry the NaN and Infinity literals a server might send.
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
        return FakeResponse(
            method,
            url,
            status=reply.status,
            text=jsonlib.dumps(reply.json),
            headers=headers,
        )
    headers.setdefault("Content-Type", "text/plain; charset=utf-8")
    return FakeResponse(
        method, url, status=reply.status, text=reply.text or "", headers=headers
    )


def _form_fields(data: Any, headers: Mapping[str, str]) -> dict[str, str] | None:
    """Return the url-encoded form a request body would carry, if it is one."""
    if data is None:
        return None
    if isinstance(data, aiohttp.FormData):
        return {
            str(options["name"]): str(value)
            for options, _headers, value in data._fields  # noqa: SLF001
        }
    if isinstance(data, Mapping):
        return {str(key): str(value) for key, value in data.items()}
    if isinstance(data, (list, tuple)):
        return {str(key): str(value) for key, value in data}
    if isinstance(data, (str, bytes)):
        content_type = headers.get("Content-Type") or ""
        if _FORM_CONTENT_TYPE not in content_type.lower():
            return None
        text = data.decode() if isinstance(data, bytes) else data
        return dict(parse_qsl(text, keep_blank_values=True))
    return None


# ---------------------------------------------------------------------------
# Blankets
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class FakeBlanket:
    """One CosyNight underblanket as the v2 device API reports it."""

    id: str
    name: str
    body: int = 2
    feet: int = 4
    timer: int = 1500
    active: bool = True
    heartbeat: int = 4321

    def device_json(self, *, legacy_flag: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "active": self.active,
            "id": self.id,
            "name": self.name,
            "deviceFirmware": "9.9.1",
            "availableFirmware": "9.9.2",
        }
        if legacy_flag:
            body["requieresUpdate"] = False
        return body

    def status_json(self, *, legacy_flag: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "active": self.active,
            "bodySetting": self.body,
            "feetSetting": self.feet,
            "heartbeat": self.heartbeat,
            "id": self.id,
            "name": self.name,
            "timer": self.timer,
            "deviceFirmware": "9.9.1",
            "availableFirmware": "9.9.2",
            "syntheticUnknownField": {"nested": [1, 2, 3]},
        }
        if legacy_flag:
            body["requieresUpdate"] = False
        return body


def two_blankets() -> list[FakeBlanket]:
    return [
        FakeBlanket(id="SYNTHBEDA1", name="Bed Alpha", body=3, feet=5, timer=1800),
        FakeBlanket(id="SYNTHBEDB2", name="Bed Beta", body=1, feet=6, timer=900),
    ]


# ---------------------------------------------------------------------------
# The cloud
# ---------------------------------------------------------------------------


class FakeBeurerCloud:
    """Beurer's SSO token endpoint and CosyNight v2 device API.

    Default behaviour is the healthy service: a password grant with the
    account's email and password issues a token; a refresh grant with the
    most recently issued refresh token issues a new one (refresh tokens
    rotate, so an older one is ``invalid_grant``); device calls need
    ``Authorization: <token_type> <access_token>`` for an issued token.

    Faults are set with the attributes below. Scripted lists are consumed
    one reply per request, before any standing fault.
    """

    def __init__(
        self,
        *,
        blankets: list[FakeBlanket] | None = None,
        email: str = EMAIL,
        password: str = PASSWORD,
        client_secret: str | None = None,
        expires_in: int = 3600,
        token_type: str = "Bearer",
        extra_token_fields: Mapping[str, Any] | None = None,
        legacy_update_flag: bool = False,
        token_latency: int = 5,
    ) -> None:
        self.blankets = list(blankets if blankets is not None else two_blankets()[:1])
        self.email = email
        self.password = password
        self.client_secret = client_secret
        self.expires_in = expires_in
        self.token_type = token_type
        self.extra_token_fields = dict(extra_token_fields or {})
        self.legacy_update_flag = legacy_update_flag
        self.token_latency = token_latency

        self.requests: list[SentRequest] = []
        self.issued: list[dict[str, Any]] = []
        self._live_access: set[str] = set()
        self._live_refresh: str | None = None
        self._sessions: list[aiohttp.ClientSession] = []

        # Faults.
        self.token_outage: Reply | None = None
        self.password_rejection: Reply | None = None
        self.refresh_rejection: Reply | None = None
        self.password_replies: list[Reply] = []
        self.refresh_replies: list[Reply] = []
        self.device_outage: dict[str, Reply] = {}  # "List"/"GetStatus"/"Quickstart"/"*"

    # -- sessions ----------------------------------------------------------

    def session(self) -> aiohttp.ClientSession:
        """A real ClientSession whose requests this fake answers."""
        session = aiohttp.ClientSession()
        object.__setattr__(session, "_request", self._request)
        self._sessions.append(session)
        return session

    async def close(self) -> None:
        for session in self._sessions:
            if not session.closed:
                await session.close()

    # -- fault helpers -----------------------------------------------------

    def reject_password(
        self,
        error: str | None = "invalid_grant",
        description: str | None = None,
        status: int = 400,
    ) -> None:
        self.password_rejection = oauth_error(status, error, description)

    def reject_refresh(
        self,
        error: str | None = "invalid_grant",
        description: str | None = None,
        status: int = 400,
    ) -> None:
        self.refresh_rejection = oauth_error(status, error, description)

    def heal(self) -> None:
        """Clear every standing and scripted fault."""
        self.token_outage = None
        self.password_rejection = None
        self.refresh_rejection = None
        self.password_replies.clear()
        self.refresh_replies.clear()
        self.device_outage.clear()

    # -- views -------------------------------------------------------------

    @property
    def token_requests(self) -> list[SentRequest]:
        return [r for r in self.requests if r.host == SSO_HOST]

    @property
    def password_grants(self) -> list[SentRequest]:
        return [r for r in self.token_requests if r.grant_type == "password"]

    @property
    def refresh_grants(self) -> list[SentRequest]:
        return [r for r in self.token_requests if r.grant_type == "refresh_token"]

    def device_requests(self, operation: str | None = None) -> list[SentRequest]:
        found = [r for r in self.requests if r.host == API_HOST]
        if operation is not None:
            found = [r for r in found if r.path.endswith("/" + operation)]
        return found

    def describe(self) -> str:
        if not self.requests:
            return "no requests were sent"
        return "requests sent: " + "; ".join(r.describe() for r in self.requests)

    def blanket(self, device_id: str) -> FakeBlanket | None:
        return next((b for b in self.blankets if b.id == device_id), None)

    # -- transport ---------------------------------------------------------

    async def _request(
        self,
        method: str,
        str_or_url: Any,
        *,
        data: Any = None,
        json: Any = None,
        headers: Any = None,
        params: Any = None,
        allow_redirects: bool = True,
        **_kwargs: Any,
    ) -> FakeResponse:
        """Answer one request; follow redirects as aiohttp does by default.

        With ``allow_redirects`` (aiohttp's default), a 307/308 is followed
        with the same method and body and a 301/302/303 with a bodyless GET
        (aiohttp keeps a HEAD), each hop recorded as a request of its own.
        """
        response = await self._answer(method, str_or_url, data, json, headers, params)
        hops = 0
        while (
            allow_redirects
            and response.status in _REDIRECTS
            and "Location" in response.headers
            and hops < _MAX_REDIRECTS
        ):
            hops += 1
            target = response.url.join(URL(response.headers["Location"]))
            if response.status not in (307, 308) and method.upper() != "HEAD":
                method, data, json = "GET", None, None
            header_map: CIMultiDict[str] = CIMultiDict(headers or {})
            if target.origin() != response.url.origin():
                header_map.popall("Authorization", None)
            response = await self._answer(method, target, data, json, header_map, None)
        return response

    async def _answer(
        self,
        method: str,
        str_or_url: Any,
        data: Any,
        json: Any,
        headers: Any,
        params: Any,
    ) -> FakeResponse:
        url = URL(str(str_or_url))
        if params:
            url = url.with_query(params)
        header_map: CIMultiDict[str] = CIMultiDict(headers or {})
        sent = SentRequest(
            method=method.upper(),
            url=str(url.with_query(None)),
            host=url.host or "",
            path=url.path,
            form=_form_fields(data, header_map),
            json=json,
            headers=CIMultiDictProxy(header_map),
        )
        self.requests.append(sent)
        if sent.host == SSO_HOST and sent.path == "/connect/token":
            reply = await self._token(sent)
        elif sent.host == API_HOST and sent.path.startswith("/api/v2/Device/"):
            reply = self._device(sent)
        elif sent.host == SSO_HOST or sent.host == API_HOST:
            reply = Reply(status=404, json={"title": "Not Found"})
        else:
            reply = Reply(
                status=403,
                text="Error 403 - This web app is stopped.",
                headers={"Content-Type": "text/html; charset=utf-8"},
            )
        return _respond(sent.method, url, reply)

    # -- token endpoint ----------------------------------------------------

    def _issue(self) -> Reply:
        serial = len(self.issued) + 1
        body: dict[str, Any] = {
            "access_token": f"synthetic-access-{serial}",
            "expires_in": self.expires_in,
            "refresh_token": f"synthetic-refresh-{serial}",
            "token_type": self.token_type,
        }
        body.update(self.extra_token_fields)
        self.issued.append(body)
        self._live_access.add(body["access_token"])
        self._live_refresh = body["refresh_token"]
        return Reply(status=200, json=body)

    async def _token(self, sent: SentRequest) -> Reply:
        # Yield a few times so that concurrent callers overlap in flight.
        for _ in range(self.token_latency):
            await asyncio.sleep(0)
        if self.token_outage is not None:
            return self.token_outage
        form = sent.form
        if sent.method != "POST" or form is None:
            return oauth_error(
                400, "invalid_request", "a form-encoded POST is required"
            )
        if form.get("client_id") != CLIENT_ID or (
            self.client_secret is None
            or form.get("client_secret") != self.client_secret
        ):
            return oauth_error(400, "invalid_client", "synthetic: unknown client")
        if form.get("scope") != SCOPE:
            return oauth_error(400, "invalid_scope", "synthetic: scope not allowed")
        grant_type = form.get("grant_type")
        if grant_type == "password":
            if self.password_replies:
                return self.password_replies.pop(0)
            if self.password_rejection is not None:
                return self.password_rejection
            if (
                form.get("username") == self.email
                and form.get("password") == self.password
            ):
                return self._issue()
            return oauth_error(400, "invalid_grant", "invalid_username_or_password")
        if grant_type == "refresh_token":
            if self.refresh_replies:
                return self.refresh_replies.pop(0)
            if self.refresh_rejection is not None:
                return self.refresh_rejection
            token = form.get("refresh_token")
            if token is not None and token == self._live_refresh:
                return self._issue()
            return oauth_error(
                400, "invalid_grant", "synthetic: refresh token not valid"
            )
        return oauth_error(400, "unsupported_grant_type", None)

    # -- device API --------------------------------------------------------

    def _device(self, sent: SentRequest) -> Reply:
        operation = sent.path.rsplit("/", 1)[-1]
        outage = self.device_outage.get(operation) or self.device_outage.get("*")
        if outage is not None:
            return outage
        authorization = sent.authorization or ""
        scheme, _, token = authorization.partition(" ")
        if scheme != self.token_type or token not in self._live_access:
            return Reply(status=401, text="", headers={"WWW-Authenticate": "Bearer"})
        flag = self.legacy_update_flag
        if operation == "List":
            if sent.method != "GET":
                return Reply(status=405, text="")
            return Reply(
                json={
                    "devices": [b.device_json(legacy_flag=flag) for b in self.blankets]
                }
            )
        if sent.method != "POST" or not isinstance(sent.json, Mapping):
            return Reply(status=400, json={"title": "synthetic: JSON body required"})
        blanket = self.blanket(str(sent.json.get("id")))
        if blanket is None:
            return Reply(status=404, json={"title": "synthetic: unknown device"})
        if operation == "GetStatus":
            return Reply(json=blanket.status_json(legacy_flag=flag))
        if operation == "Quickstart":
            blanket.body = int(sent.json["bodySetting"])
            blanket.feet = int(sent.json["feetSetting"])
            blanket.timer = int(sent.json["timespan"])
            blanket.active = bool(blanket.body or blanket.feet)
            return Reply(json=blanket.status_json(legacy_flag=flag))
        return Reply(status=404, json={"title": "Not Found"})
