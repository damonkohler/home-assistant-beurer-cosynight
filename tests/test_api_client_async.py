"""Tests for the async BeurerCosyNight API client over the HttpClient seam.

``FakeHttpClient`` answers each request with the next queued body or error,
and a ``FakeClock`` stands in for the wall clock. A stored login state is
seeded as the JSON file the client writes, so every test drives the client
through its public methods.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from custom_components.beurer_cosynight.beurer_cosynight import (
    CLIENT_ID,
    CLIENT_SECRET,
    DEVICE_API_URL,
    SCOPE,
    TOKEN_REQUEST_VERSION,
    TOKEN_URL,
    ApiError,
    AuthError,
    BeurerCosyNight,
    BeurerCosyNightError,
    CannotConnectError,
    Device,
    HttpStatusError,
    LoginRejection,
    NoDeviceAccessError,
    Quickstart,
    Status,
    TokenRequestError,
    forget_login_state,
)
from tests.conftest import FakeHttpClient

NOW = 1_800_000_000.0

# Synthetic token values, outside every production set.
ACCESS_TOKEN = "test-access-token"  # secrets-scan: allow (synthetic)
REFRESH_TOKEN = "test-refresh-token"  # secrets-scan: allow (synthetic)
STORED_ACCESS_TOKEN = "stored-access-token"  # secrets-scan: allow (synthetic)
STORED_REFRESH_TOKEN = "stored-refresh-token"  # secrets-scan: allow (synthetic)

TOKEN_RESPONSE = {
    "access_token": ACCESS_TOKEN,
    "expires_in": 3600,
    "refresh_token": REFRESH_TOKEN,
    "token_type": "Bearer",
}

STATUS_RESPONSE = {
    "active": True,
    "bodySetting": 3,
    "feetSetting": 5,
    "heartbeat": 100,
    "id": "device-123",
    "name": "My Pad",
    "timer": 1800,
}

LIST_DEVICES_RESPONSE = {
    "devices": [{"active": True, "id": "device-123", "name": "My Pad"}]
}


class FakeClock:
    """A settable stand-in for ``time.time``."""

    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def invalid_grant(description: str | None = None) -> HttpStatusError:
    body: dict[str, str] = {"error": "invalid_grant"}
    if description is not None:
        body["error_description"] = description
    return HttpStatusError(400, body)


def stored_state(
    *,
    access_token: str = STORED_ACCESS_TOKEN,
    received_at: float = NOW,
    expires_in: float = 3600,
    login_rejected: str | None = None,
) -> dict[str, Any]:
    return {
        "version": 3,
        "token": {
            "access_token": access_token,
            "refresh_token": STORED_REFRESH_TOKEN,
            "token_type": "Bearer",
            "expires_in": expires_in,
            "received_at": received_at,
        },
        "login_rejected": login_rejected,
    }


def write_state(path: Path, state: Any) -> str:
    path.write_text(json.dumps(state))
    return str(path)


def make_hub(
    client: FakeHttpClient,
    token_path: str = os.devnull,
    *,
    clock: FakeClock | None = None,
    credentials: bool = True,
) -> BeurerCosyNight:
    return BeurerCosyNight(
        client,
        token_path=token_path,
        username="user@test.com" if credentials else None,
        password="pass123" if credentials else None,
        clock=clock or FakeClock(),
    )


def grants(client: FakeHttpClient) -> list[str]:
    return [
        kwargs["data"]["grant_type"]
        for method, url, kwargs in client.requests
        if method == "POST" and url == TOKEN_URL
    ]


class TestConstructor:
    def test_constructor_does_not_do_file_io(self, tmp_path):
        """Building a client reads nothing: no file is opened or created."""
        token_path = tmp_path / "token"
        make_hub(FakeHttpClient(), str(token_path))
        assert not token_path.exists()


class TestAuthenticate:
    async def test_authenticate_is_async(self):
        result = make_hub(FakeHttpClient([TOKEN_RESPONSE])).authenticate("u", "p")
        assert asyncio.iscoroutine(result)
        await result

    async def test_sends_one_password_grant_with_the_app_client_fields(self):
        client = FakeHttpClient([TOKEN_RESPONSE])
        await make_hub(client).authenticate("user@test.com", "pass123")

        assert len(client.requests) == 1
        method, url, kwargs = client.requests[0]
        assert (method, url) == ("POST", TOKEN_URL)
        assert kwargs["json"] is None
        assert kwargs["data"] == {
            "grant_type": "password",
            "username": "user@test.com",
            "password": "pass123",
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "scope": SCOPE,
            "version": TOKEN_REQUEST_VERSION,
        }

    async def test_authenticate_credentials_are_used_for_later_logins(self):
        """authenticate() stores the credentials it is given for later grants."""
        client = FakeHttpClient([TOKEN_RESPONSE])
        hub = make_hub(client, credentials=False)
        await hub.authenticate("later@test.com", "later-pass")
        assert client.requests[0][2]["data"]["username"] == "later@test.com"
        assert client.requests[0][2]["data"]["password"] == "later-pass"

    async def test_no_credentials_raises_auth_error_without_a_request(self):
        client = FakeHttpClient()
        hub = make_hub(client, credentials=False)
        with pytest.raises(AuthError):
            await hub.get_status("device-123")
        assert client.requests == []

    async def test_connection_failure_propagates(self):
        client = FakeHttpClient([CannotConnectError("cannot reach")])
        with pytest.raises(CannotConnectError):
            await make_hub(client).authenticate("u", "p")

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param({"unexpected": True}, id="no-token-fields"),
            pytest.param({**TOKEN_RESPONSE, "expires_in": "3600"}, id="string-expiry"),
            pytest.param({**TOKEN_RESPONSE, "expires_in": 0}, id="zero-expiry"),
            pytest.param({**TOKEN_RESPONSE, "expires_in": True}, id="bool-expiry"),
            pytest.param(None, id="empty-body"),
        ],
    )
    async def test_malformed_token_response_is_an_api_error(self, body):
        client = FakeHttpClient([body])
        with pytest.raises(ApiError) as caught:
            await make_hub(client).authenticate("u", "p")
        assert not isinstance(caught.value, AuthError)


class TestLoginRejection:
    @pytest.mark.parametrize(
        ("description", "reason"),
        [
            ("invalid_username_or_password", LoginRejection.INVALID_CREDENTIALS),
            (None, LoginRejection.INVALID_CREDENTIALS),
            ("account not confirmed", LoginRejection.ACCOUNT_NOT_CONFIRMED),
            ("Account Locked", LoginRejection.ACCOUNT_LOCKED),
            ("account is waiting for deletion", LoginRejection.PENDING_DELETION),
            ("app is waiting for deletion", LoginRejection.PENDING_DELETION),
        ],
    )
    async def test_invalid_grant_raises_auth_error_with_its_reason(
        self, description, reason
    ):
        client = FakeHttpClient([invalid_grant(description)])
        with pytest.raises(AuthError) as caught:
            await make_hub(client).authenticate("u", "p")
        assert caught.value.reason is reason

    @pytest.mark.parametrize(
        ("status", "body"),
        [
            pytest.param(400, {"error": "invalid_client"}, id="400-invalid_client"),
            pytest.param(401, {"error": "invalid_client"}, id="401"),
            pytest.param(429, None, id="429"),
        ],
    )
    async def test_other_rejections_are_token_request_errors(self, status, body):
        client = FakeHttpClient([HttpStatusError(status, body)])
        with pytest.raises(TokenRequestError) as caught:
            await make_hub(client).authenticate("u", "p")
        assert caught.value.status == status
        assert str(status) in str(caught.value)

    async def test_server_text_in_the_error_is_bounded_and_printable(self):
        body = {"error": "invalid_scope", "error_description": "x\n" + "y" * 500}
        client = FakeHttpClient([HttpStatusError(400, body)])
        with pytest.raises(TokenRequestError) as caught:
            await make_hub(client).authenticate("u", "p")
        assert "\n" not in str(caught.value)
        assert len(caught.value.description or "") == 200

    async def test_rejection_is_remembered_across_restarts(self, tmp_path):
        """After invalid_grant, a new client on the same file sends no grant."""
        token_path = str(tmp_path / "token")
        first = FakeHttpClient([invalid_grant("account locked")])
        with pytest.raises(AuthError):
            await make_hub(first, token_path).authenticate("u", "p")

        second = FakeHttpClient([TOKEN_RESPONSE])
        with pytest.raises(AuthError) as caught:
            await make_hub(second, token_path).authenticate("u", "p")
        assert second.requests == []
        assert caught.value.reason is LoginRejection.ACCOUNT_LOCKED

    async def test_forget_login_state_ends_the_stop(self, tmp_path):
        token_path = str(tmp_path / "token")
        first = FakeHttpClient([invalid_grant()])
        with pytest.raises(AuthError):
            await make_hub(first, token_path).authenticate("u", "p")

        forget_login_state(token_path)
        second = FakeHttpClient([TOKEN_RESPONSE])
        await make_hub(second, token_path).authenticate("u", "p")
        assert grants(second) == ["password"]

    def test_forget_login_state_without_a_file_does_nothing(self, tmp_path):
        forget_login_state(str(tmp_path / "absent"))


class TestTokenPersistence:
    async def test_stored_fresh_token_is_used_without_a_request(self, tmp_path):
        token_path = write_state(tmp_path / "token", stored_state())
        client = FakeHttpClient([STATUS_RESPONSE])
        hub = make_hub(client, token_path, clock=FakeClock(NOW + 60))
        await hub.authenticate("u", "p")
        await hub.get_status("device-123")

        assert grants(client) == []
        headers = client.requests[0][2]["headers"]
        assert headers == {"Authorization": f"Bearer {STORED_ACCESS_TOKEN}"}

    async def test_token_is_saved_with_its_receipt_time(self, tmp_path):
        token_path = tmp_path / "storage" / "token"
        client = FakeHttpClient([TOKEN_RESPONSE])
        await make_hub(client, str(token_path)).authenticate("u", "p")

        saved = json.loads(token_path.read_text())
        assert saved == {
            "version": 3,
            "token": {
                "access_token": ACCESS_TOKEN,
                "refresh_token": REFRESH_TOKEN,
                "token_type": "Bearer",
                "expires_in": 3600,
                "received_at": NOW,
            },
            "login_rejected": None,
        }

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param("not valid json {{{", id="corrupt"),
            pytest.param(json.dumps({"access_token": "only"}), id="missing-fields"),
            pytest.param(
                json.dumps(
                    {
                        "access_token": "legacy",
                        "expires": "Mon, 01 Jan 2099 00:00:00 GMT",
                        "issued": "Mon, 01 Jan 2024 00:00:00 GMT",
                        "expires_in": 86400,
                        "refresh_token": "legacy-refresh",
                        "token_type": "bearer",
                        "user_email": "u",
                        "user_id": "1",
                    }
                ),
                id="legacy-2x-shape",
            ),
            pytest.param(
                json.dumps({**stored_state(), "token": {"access_token": "x"}}),
                id="v3-malformed-token",
            ),
        ],
    )
    async def test_unusable_file_falls_back_to_a_password_grant(
        self, tmp_path, content
    ):
        token_path = tmp_path / "token"
        token_path.write_text(content)
        client = FakeHttpClient([TOKEN_RESPONSE])
        await make_hub(client, str(token_path)).authenticate("u", "p")
        assert grants(client) == ["password"]

    async def test_save_failure_does_not_raise(self, tmp_path):
        blocker = tmp_path / "file"
        blocker.write_text("")
        client = FakeHttpClient([TOKEN_RESPONSE, STATUS_RESPONSE])
        hub = make_hub(client, str(blocker / "token"))
        await hub.authenticate("u", "p")
        await hub.get_status("device-123")
        assert grants(client) == ["password"]

    async def test_devnull_keeps_nothing(self, tmp_path):
        client = FakeHttpClient([TOKEN_RESPONSE])
        await make_hub(client, os.devnull).authenticate("u", "p")
        assert grants(client) == ["password"]


class TestTokenRefresh:
    @pytest.mark.parametrize(
        ("elapsed", "expected"),
        [
            pytest.param(2879.0, [], id="before-80-percent"),
            pytest.param(2880.0, ["refresh_token"], id="at-80-percent"),
            pytest.param(4000.0, ["refresh_token"], id="expired"),
        ],
    )
    async def test_refresh_at_80_percent_of_expires_in(
        self, tmp_path, elapsed, expected
    ):
        token_path = write_state(tmp_path / "token", stored_state())
        client = FakeHttpClient([TOKEN_RESPONSE] * len(expected) + [STATUS_RESPONSE])
        hub = make_hub(client, token_path, clock=FakeClock(NOW + elapsed))
        await hub.get_status("device-123")
        assert grants(client) == expected

    async def test_refresh_sends_the_stored_refresh_token(self, tmp_path):
        token_path = write_state(tmp_path / "token", stored_state())
        client = FakeHttpClient([TOKEN_RESPONSE, STATUS_RESPONSE])
        hub = make_hub(client, token_path, clock=FakeClock(NOW + 4000))
        await hub.get_status("device-123")

        form = client.requests[0][2]["data"]
        assert form["grant_type"] == "refresh_token"
        assert form["refresh_token"] == STORED_REFRESH_TOKEN
        assert (form["client_id"], form["client_secret"], form["scope"]) == (
            CLIENT_ID,
            CLIENT_SECRET,
            SCOPE,
        )
        assert form["version"] == TOKEN_REQUEST_VERSION

    @pytest.mark.parametrize("error", ["invalid_grant", "invalid_request"])
    async def test_refresh_rejected_with_400_falls_back_to_password(
        self, tmp_path, error
    ):
        token_path = write_state(tmp_path / "token", stored_state())
        client = FakeHttpClient(
            [HttpStatusError(400, {"error": error}), TOKEN_RESPONSE, STATUS_RESPONSE]
        )
        hub = make_hub(client, token_path, clock=FakeClock(NOW + 4000))
        await hub.get_status("device-123")
        assert grants(client) == ["refresh_token", "password"]

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(HttpStatusError(401, {"error": "invalid_client"}), id="401"),
            pytest.param(HttpStatusError(429), id="429"),
            pytest.param(CannotConnectError("down"), id="unreachable"),
        ],
    )
    async def test_refresh_failing_otherwise_sends_no_password_grant(
        self, tmp_path, failure
    ):
        token_path = write_state(tmp_path / "token", stored_state())
        client = FakeHttpClient([failure])
        hub = make_hub(client, token_path, clock=FakeClock(NOW + 4000))
        with pytest.raises(ApiError):
            await hub.get_status("device-123")
        assert grants(client) == ["refresh_token"]

    async def test_concurrent_calls_share_one_refresh(self, tmp_path):
        token_path = write_state(tmp_path / "token", stored_state())
        client = FakeHttpClient([TOKEN_RESPONSE, STATUS_RESPONSE, STATUS_RESPONSE])
        hub = make_hub(client, token_path, clock=FakeClock(NOW + 4000))
        await asyncio.gather(hub.get_status("device-1"), hub.get_status("device-2"))
        assert grants(client) == ["refresh_token"]


class TestDeviceAccess:
    async def test_refused_stale_token_gets_one_new_grant_and_a_retry(self, tmp_path):
        """A 401 with a token from before the call refreshes once and retries."""
        token_path = write_state(tmp_path / "token", stored_state())
        client = FakeHttpClient([HttpStatusError(401), TOKEN_RESPONSE, STATUS_RESPONSE])
        hub = make_hub(client, token_path, clock=FakeClock(NOW + 60))
        status = await hub.get_status("device-123")

        assert grants(client) == ["refresh_token"]
        assert status.id == "device-123"
        retry_headers = client.requests[-1][2]["headers"]
        assert retry_headers == {"Authorization": f"Bearer {ACCESS_TOKEN}"}

    @pytest.mark.parametrize("status", [401, 403])
    async def test_refused_new_token_means_no_device_access(self, status):
        client = FakeHttpClient([TOKEN_RESPONSE, HttpStatusError(status)])
        with pytest.raises(NoDeviceAccessError, match="device access"):
            await make_hub(client).get_status("device-123")
        assert grants(client) == ["password"]

    async def test_refused_twice_means_no_device_access(self, tmp_path):
        token_path = write_state(tmp_path / "token", stored_state())
        client = FakeHttpClient(
            [HttpStatusError(403), TOKEN_RESPONSE, HttpStatusError(403)]
        )
        hub = make_hub(client, token_path, clock=FakeClock(NOW + 60))
        with pytest.raises(NoDeviceAccessError):
            await hub.get_status("device-123")

    @pytest.mark.parametrize("status", [400, 404, 429])
    async def test_other_client_errors_propagate_without_a_new_grant(self, status):
        client = FakeHttpClient([TOKEN_RESPONSE, HttpStatusError(status)])
        with pytest.raises(HttpStatusError):
            await make_hub(client).get_status("device-123")
        assert grants(client) == ["password"]


class TestGetStatus:
    async def test_posts_device_id_and_returns_status(self):
        client = FakeHttpClient([TOKEN_RESPONSE, STATUS_RESPONSE])
        status = await make_hub(client).get_status("device-123")

        method, url, kwargs = client.requests[1]
        assert (method, url) == ("POST", f"{DEVICE_API_URL}/GetStatus")
        assert kwargs["json"] == {"id": "device-123"}
        assert kwargs["headers"] == {"Authorization": f"Bearer {ACCESS_TOKEN}"}
        assert status == Status(
            active=True,
            bodySetting=3,
            feetSetting=5,
            heartbeat=100,
            id="device-123",
            name="My Pad",
            requiresUpdate=False,
            timer=1800,
        )

    async def test_maps_the_legacy_update_flag(self):
        body = {**STATUS_RESPONSE, "requieresUpdate": True}
        client = FakeHttpClient([TOKEN_RESPONSE, body])
        status = await make_hub(client).get_status("device-123")
        assert status.requiresUpdate is True

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param({**STATUS_RESPONSE, "timer": None}, id="null-timer"),
            pytest.param({**STATUS_RESPONSE, "bodySetting": "3"}, id="string-level"),
            pytest.param({**STATUS_RESPONSE, "active": 1}, id="number-active"),
            pytest.param([STATUS_RESPONSE], id="list"),
        ],
    )
    async def test_malformed_status_is_an_api_error(self, body):
        client = FakeHttpClient([TOKEN_RESPONSE, body])
        with pytest.raises(ApiError):
            await make_hub(client).get_status("device-123")

    async def test_api_error_propagates(self):
        client = FakeHttpClient([TOKEN_RESPONSE, CannotConnectError("down")])
        with pytest.raises(CannotConnectError):
            await make_hub(client).get_status("device-123")


class TestListDevices:
    async def test_gets_the_device_list(self):
        client = FakeHttpClient(
            [
                TOKEN_RESPONSE,
                {
                    "devices": [
                        {"active": True, "id": "d1", "name": "Pad 1"},
                        {
                            "active": False,
                            "id": "d2",
                            "name": "Pad 2",
                            "requieresUpdate": True,
                        },
                    ]
                },
            ]
        )
        devices = await make_hub(client).list_devices()

        method, url, kwargs = client.requests[1]
        assert (method, url) == ("GET", f"{DEVICE_API_URL}/List")
        assert devices == [
            Device(active=True, id="d1", name="Pad 1", requiresUpdate=False),
            Device(active=False, id="d2", name="Pad 2", requiresUpdate=True),
        ]

    async def test_empty_list_means_no_device_access(self):
        client = FakeHttpClient([TOKEN_RESPONSE, {"devices": []}])
        with pytest.raises(NoDeviceAccessError, match="device access"):
            await make_hub(client).list_devices()

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param({}, id="no-devices-key"),
            pytest.param({"devices": None}, id="null-devices"),
            pytest.param({"devices": [{"id": "d1"}]}, id="device-without-name"),
        ],
    )
    async def test_malformed_list_is_an_api_error(self, body):
        client = FakeHttpClient([TOKEN_RESPONSE, body])
        with pytest.raises(ApiError) as caught:
            await make_hub(client).list_devices()
        assert not isinstance(caught.value, NoDeviceAccessError)


class TestQuickstart:
    async def test_posts_every_field_and_returns_the_status(self):
        body = {**STATUS_RESPONSE, "bodySetting": 5, "feetSetting": 3, "timer": 3600}
        client = FakeHttpClient([TOKEN_RESPONSE, body])
        status = await make_hub(client).quickstart(
            Quickstart(bodySetting=5, feetSetting=3, id="device-123", timespan=3600)
        )

        method, url, kwargs = client.requests[1]
        assert (method, url) == ("POST", f"{DEVICE_API_URL}/Quickstart")
        assert kwargs["json"] == {
            "bodySetting": 5,
            "feetSetting": 3,
            "id": "device-123",
            "timespan": 3600,
        }
        assert (status.bodySetting, status.feetSetting, status.timer) == (5, 3, 3600)

    async def test_api_error_propagates(self):
        client = FakeHttpClient([TOKEN_RESPONSE, HttpStatusError(400)])
        with pytest.raises(ApiError):
            await make_hub(client).quickstart(
                Quickstart(bodySetting=0, feetSetting=0, id="device-123", timespan=60)
            )


class TestErrorHierarchy:
    @pytest.mark.parametrize(
        "error",
        [CannotConnectError, HttpStatusError, TokenRequestError, NoDeviceAccessError],
    )
    def test_retryable_errors_are_api_errors(self, error):
        assert issubclass(error, ApiError)
        assert not issubclass(error, AuthError)

    def test_auth_and_api_errors_are_separate_branches(self):
        assert issubclass(AuthError, BeurerCosyNightError)
        assert issubclass(ApiError, BeurerCosyNightError)
        assert not issubclass(AuthError, ApiError)
        assert not issubclass(ApiError, AuthError)
