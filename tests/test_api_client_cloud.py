"""The API client against Beurer's new cloud: login, tokens and device calls.

The client is built the way ``async_setup_entry`` and the config flow build
it, ``BeurerCosyNight(AiohttpClient(session), token_path=..., username=...,
password=...)``, over a real ``aiohttp.ClientSession`` answered by
``FakeBeurerCloud``.
"""

from __future__ import annotations

import asyncio
import email.utils
import errno
import json
import logging
import os
import stat
import traceback
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from custom_components.beurer_cosynight.beurer_cosynight import (
    AiohttpClient,
    ApiError,
    AuthError,
    BeurerCosyNight,
    BeurerCosyNightError,
    Quickstart,
)
from tests.fake_beurer_cloud import (
    API_HOST,
    CLIENT_ID,
    DEVICE_LIST_URL,
    EMAIL,
    GET_STATUS_URL,
    LEGACY_HOST,
    PASSWORD,
    QUICKSTART_URL,
    SCOPE,
    SSO_HOST,
    TOKEN_URL,
    TOKEN_VERSION,
    FakeBeurerCloud,
    Reply,
    SentRequest,
    app_client_secret,
    connection_refused,
    oauth_error,
    redirect,
    server_error,
    two_blankets,
)

START = "2026-12-05T12:00:00+00:00"


@pytest.fixture
async def cloud() -> AsyncIterator[FakeBeurerCloud]:
    fake = FakeBeurerCloud(blankets=two_blankets(), client_secret=app_client_secret())
    yield fake
    await fake.close()


def make_hub(cloud: FakeBeurerCloud, token_path: Path) -> BeurerCosyNight:
    return BeurerCosyNight(
        AiohttpClient(cloud.session()),
        token_path=str(token_path),
        username=EMAIL,
        password=PASSWORD,
    )


async def login(cloud: FakeBeurerCloud, hub: BeurerCosyNight) -> None:
    """Log in as the integration does; fail with the request log if it cannot."""
    try:
        await hub.authenticate(EMAIL, PASSWORD)
    except BeurerCosyNightError as err:
        pytest.fail(f"login failed with {type(err).__name__}; {cloud.describe()}")


async def call(cloud: FakeBeurerCloud, awaitable):
    try:
        return await awaitable
    except BeurerCosyNightError as err:
        pytest.fail(f"device call failed with {type(err).__name__}; {cloud.describe()}")


def assert_app_client_fields(request: SentRequest) -> None:
    """The client fields every grant carries (criterion 1 and 3)."""
    secret = app_client_secret()
    assert secret, (
        "beurer_cosynight.CLIENT_SECRET must be a non-empty str (assumed constant name)"
    )
    form = request.form or {}
    assert form.get("client_id") == CLIENT_ID, form
    assert form.get("client_secret") == secret, (
        "client_secret differs from CLIENT_SECRET"
    )
    assert form.get("scope") == SCOPE, form.get("scope")
    assert form.get("version") == TOKEN_VERSION, form.get("version")


# ---------------------------------------------------------------------------
# Criterion 1: password grant to the SSO endpoint
# ---------------------------------------------------------------------------


async def test_login_sends_form_encoded_password_grant_to_sso(cloud, tmp_path):
    """Criterion 1: login is one form-encoded password grant to /connect/token
    with the app's client fields and the stored email and password."""
    hub = make_hub(cloud, tmp_path / "token")
    await login(cloud, hub)

    assert cloud.password_grants, (
        f"no password grant reached {TOKEN_URL}; {cloud.describe()}"
    )
    grant = cloud.password_grants[0]
    assert grant.method == "POST"
    assert grant.url == TOKEN_URL
    assert grant.form is not None, "token request body is not form-encoded"
    assert grant.json is None, "token request must not carry a JSON body"
    assert grant.form.get("grant_type") == "password"
    assert grant.form.get("username") == EMAIL
    assert grant.form.get("password") == PASSWORD
    assert_app_client_fields(grant)


async def test_whole_session_never_contacts_the_legacy_host(cloud, tmp_path, freezer):
    """Criterion 1: login, list, status, quickstart and a refresh send nothing
    to cosynight.azurewebsites.net; every request goes to the SSO or API host."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    await login(cloud, hub)
    await call(cloud, hub.list_devices())
    await call(cloud, hub.get_status("SYNTHBEDA1"))
    await call(
        cloud,
        hub.quickstart(
            Quickstart(bodySetting=1, feetSetting=2, id="SYNTHBEDA1", timespan=600)
        ),
    )
    freezer.tick(timedelta(seconds=cloud.expires_in))
    await call(cloud, hub.get_status("SYNTHBEDA1"))

    assert cloud.refresh_grants, f"no refresh grant was sent; {cloud.describe()}"
    legacy = [r.describe() for r in cloud.requests if r.host == LEGACY_HOST]
    assert legacy == [], f"requests to the stopped legacy API: {legacy}"
    hosts = {r.host for r in cloud.requests}
    assert hosts <= {SSO_HOST, API_HOST}, hosts


# ---------------------------------------------------------------------------
# Criterion 2: the new token response shape
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("token_type", "extra_fields"),
    [
        pytest.param("Bearer", {}, id="four-fields-only"),
        pytest.param("Bearer", {"scope": SCOPE}, id="with-scope"),
        pytest.param(
            "bearer",
            {
                "scope": SCOPE,
                "id_token": "synthetic-id-token",  # secrets-scan: allow (synthetic)
                "syntheticExtra": 7,
            },
            id="lowercase-type-and-unknown-fields",
        ),
    ],
)
async def test_new_token_response_logs_in_and_authorizes_device_calls(
    tmp_path, token_type, extra_fields
):
    """Criterion 2: a token response of access_token, expires_in,
    refresh_token and token_type, with or without further fields, logs in, and
    the next device call carries ``Authorization: <token_type> <access_token>``."""
    cloud = FakeBeurerCloud(
        blankets=two_blankets(),
        client_secret=app_client_secret(),
        token_type=token_type,
        extra_token_fields=extra_fields,
    )
    try:
        hub = make_hub(cloud, tmp_path / "token")
        await login(cloud, hub)
        assert cloud.issued, f"no token was issued; {cloud.describe()}"
        await call(cloud, hub.get_status("SYNTHBEDA1"))
    finally:
        await cloud.close()

    issued = cloud.issued[-1]
    status_call = cloud.device_requests("GetStatus")[-1]
    assert status_call.authorization == f"{token_type} {issued['access_token']}"


# ---------------------------------------------------------------------------
# Criterion 3: refresh at 80 % of expires_in
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("expires_in", [1000, 3600])
async def test_no_refresh_before_80_percent_of_expires_in(
    tmp_path, freezer, expires_in
):
    """Criterion 3: one second before 80 % of expires_in has elapsed, the next
    device call is sent with the current token and no refresh grant."""
    freezer.move_to(START)
    cloud = FakeBeurerCloud(client_secret=app_client_secret(), expires_in=expires_in)
    try:
        hub = make_hub(cloud, tmp_path / "token")
        await login(cloud, hub)
        assert cloud.issued, f"no token was issued; {cloud.describe()}"
        freezer.tick(timedelta(seconds=expires_in * 0.8 - 1))
        await call(cloud, hub.get_status(cloud.blankets[0].id))
    finally:
        await cloud.close()

    assert cloud.refresh_grants == [], [r.describe() for r in cloud.refresh_grants]
    first = cloud.issued[0]
    assert cloud.device_requests("GetStatus")[-1].authorization == (
        f"Bearer {first['access_token']}"
    )


@pytest.mark.parametrize("expires_in", [1000, 3600])
async def test_refresh_grant_precedes_device_call_at_80_percent(
    tmp_path, freezer, expires_in
):
    """Criterion 3: once 80 % of expires_in has elapsed, the next device call is
    preceded by a refresh_token grant to the same endpoint with the same
    client fields, and the call uses the refreshed token."""
    freezer.move_to(START)
    cloud = FakeBeurerCloud(client_secret=app_client_secret(), expires_in=expires_in)
    try:
        hub = make_hub(cloud, tmp_path / "token")
        await login(cloud, hub)
        assert cloud.issued, f"no token was issued; {cloud.describe()}"
        first = cloud.issued[0]
        freezer.tick(timedelta(seconds=expires_in * 0.8))
        await call(cloud, hub.get_status(cloud.blankets[0].id))
    finally:
        await cloud.close()

    assert len(cloud.refresh_grants) == 1, cloud.describe()
    refresh = cloud.refresh_grants[0]
    assert refresh.url == TOKEN_URL
    assert refresh.form is not None and refresh.json is None
    assert refresh.form.get("refresh_token") == first["refresh_token"]
    assert_app_client_fields(refresh)
    status_call = cloud.device_requests("GetStatus")[-1]
    assert cloud.requests.index(refresh) < cloud.requests.index(status_call)
    assert status_call.authorization == f"Bearer {cloud.issued[-1]['access_token']}"


# ---------------------------------------------------------------------------
# Criterion 4: rotated refresh tokens
# ---------------------------------------------------------------------------


async def test_each_refresh_sends_the_refresh_token_from_the_previous_refresh(
    tmp_path, freezer
):
    """Criterion 4: the refresh token a refresh response returns is the one
    the following refresh sends (the fake rejects any older one)."""
    freezer.move_to(START)
    cloud = FakeBeurerCloud(client_secret=app_client_secret(), expires_in=1000)
    device = cloud.blankets[0].id
    try:
        hub = make_hub(cloud, tmp_path / "token")
        await login(cloud, hub)
        for _ in range(3):
            freezer.tick(timedelta(seconds=801))
            await call(cloud, hub.get_status(device))
    finally:
        await cloud.close()

    sent = [r.form["refresh_token"] for r in cloud.refresh_grants]
    assert sent == [
        "synthetic-refresh-1",
        "synthetic-refresh-2",
        "synthetic-refresh-3",
    ], cloud.describe()
    assert cloud.password_grants[1:] == [], "a refresh fell back to a password grant"


# ---------------------------------------------------------------------------
# Criterion 5: one grant for concurrent callers
# ---------------------------------------------------------------------------


async def test_two_blankets_needing_a_refresh_share_one_grant(cloud, tmp_path, freezer):
    """Criterion 5: two status reads that need a new token at the same moment
    send exactly one grant, and both use its token."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    await login(cloud, hub)
    freezer.tick(timedelta(seconds=cloud.expires_in))
    await call(
        cloud,
        asyncio.gather(hub.get_status("SYNTHBEDA1"), hub.get_status("SYNTHBEDB2")),
    )

    grants_after_login = cloud.token_requests[1:]
    assert len(grants_after_login) == 1, cloud.describe()
    fresh = cloud.issued[-1]["access_token"]
    status_calls = cloud.device_requests("GetStatus")
    assert [c.authorization for c in status_calls] == [f"Bearer {fresh}"] * 2


async def test_poll_and_quickstart_needing_a_refresh_share_one_grant(
    cloud, tmp_path, freezer
):
    """Criterion 5: a status read and a quickstart that need a new token at the
    same moment send exactly one grant, and both use its token."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    await login(cloud, hub)
    freezer.tick(timedelta(seconds=cloud.expires_in))
    await call(
        cloud,
        asyncio.gather(
            hub.get_status("SYNTHBEDA1"),
            hub.quickstart(
                Quickstart(bodySetting=4, feetSetting=4, id="SYNTHBEDA1", timespan=900)
            ),
        ),
    )

    assert len(cloud.token_requests[1:]) == 1, cloud.describe()
    fresh = cloud.issued[-1]["access_token"]
    device_calls = cloud.device_requests("GetStatus") + cloud.device_requests(
        "Quickstart"
    )
    assert [c.authorization for c in device_calls] == [f"Bearer {fresh}"] * 2


async def test_first_calls_without_a_token_share_one_password_grant(cloud, tmp_path):
    """Criterion 5: two device calls on a client that holds no token yet send
    exactly one password grant, and both use its token."""
    hub = make_hub(cloud, tmp_path / "token")
    await call(
        cloud,
        asyncio.gather(hub.get_status("SYNTHBEDA1"), hub.get_status("SYNTHBEDB2")),
    )

    assert len(cloud.token_requests) == 1, cloud.describe()
    assert cloud.token_requests[0].grant_type == "password"
    fresh = cloud.issued[-1]["access_token"]
    assert [c.authorization for c in cloud.device_requests("GetStatus")] == [
        f"Bearer {fresh}"
    ] * 2


async def test_rejected_refresh_shares_one_fallback_password_grant(
    cloud, tmp_path, freezer
):
    """Criterion 5 (with 8): when the shared refresh is rejected, the two
    calls send one refresh and one password grant between them, and both use
    the password grant's token."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    await login(cloud, hub)
    cloud.reject_refresh("invalid_grant", "synthetic: refresh token revoked")
    freezer.tick(timedelta(seconds=cloud.expires_in))
    await call(
        cloud,
        asyncio.gather(hub.get_status("SYNTHBEDA1"), hub.get_status("SYNTHBEDB2")),
    )

    later = [r.grant_type for r in cloud.token_requests[1:]]
    assert later == ["refresh_token", "password"], cloud.describe()
    fresh = cloud.issued[-1]["access_token"]
    assert [c.authorization for c in cloud.device_requests("GetStatus")] == [
        f"Bearer {fresh}"
    ] * 2


# ---------------------------------------------------------------------------
# Criterion 6: v2 device endpoints with today's bodies
# ---------------------------------------------------------------------------


async def test_device_calls_use_v2_endpoints_with_todays_bodies(cloud, tmp_path):
    """Criterion 6: list, status and quickstart go to /api/v2/Device/List,
    /GetStatus and /Quickstart on cosynight.connect.beurer.com with the
    bodies the integration sends today."""
    hub = make_hub(cloud, tmp_path / "token")
    await login(cloud, hub)
    await call(cloud, hub.list_devices())
    await call(cloud, hub.get_status("SYNTHBEDB2"))
    await call(
        cloud,
        hub.quickstart(
            Quickstart(bodySetting=7, feetSetting=0, id="SYNTHBEDB2", timespan=5400)
        ),
    )

    device_calls = cloud.device_requests()
    assert [(c.method, c.url) for c in device_calls] == [
        ("GET", DEVICE_LIST_URL),
        ("POST", GET_STATUS_URL),
        ("POST", QUICKSTART_URL),
    ], cloud.describe()
    listing, status, quickstart = device_calls
    assert listing.json is None and listing.form is None
    assert status.json == {"id": "SYNTHBEDB2"} and status.form is None
    assert quickstart.json == {
        "bodySetting": 7,
        "feetSetting": 0,
        "id": "SYNTHBEDB2",
        "timespan": 5400,
    }
    assert quickstart.form is None


# ---------------------------------------------------------------------------
# Criterion 7: tolerant device shapes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "legacy_flag", [False, True], ids=["no-requieresUpdate", "requieresUpdate"]
)
async def test_device_shapes_with_unknown_fields_parse(tmp_path, legacy_flag):
    """Criterion 7: list, status and quickstart responses that omit
    ``requieresUpdate`` or carry fields the integration does not know still
    yield the blankets and their settings."""
    cloud = FakeBeurerCloud(
        blankets=two_blankets(),
        client_secret=app_client_secret(),
        legacy_update_flag=legacy_flag,
    )
    try:
        hub = make_hub(cloud, tmp_path / "token")
        await login(cloud, hub)
        devices = await call(cloud, hub.list_devices())
        status = await call(cloud, hub.get_status("SYNTHBEDA1"))
        started = await call(
            cloud,
            hub.quickstart(
                Quickstart(bodySetting=8, feetSetting=2, id="SYNTHBEDB2", timespan=1200)
            ),
        )
    finally:
        await cloud.close()

    assert [(d.id, d.name) for d in devices] == [
        ("SYNTHBEDA1", "Bed Alpha"),
        ("SYNTHBEDB2", "Bed Beta"),
    ]
    assert (status.id, status.bodySetting, status.feetSetting, status.timer) == (
        "SYNTHBEDA1",
        3,
        5,
        1800,
    )
    assert (started.id, started.bodySetting, started.feetSetting, started.timer) == (
        "SYNTHBEDB2",
        8,
        2,
        1200,
    )


# ---------------------------------------------------------------------------
# Criterion 8: a rejected refresh falls back to the password
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rejection",
    [
        pytest.param(
            oauth_error(400, "invalid_grant", "synthetic: revoked"), id="invalid_grant"
        ),
        pytest.param(
            oauth_error(400, "invalid_request", "synthetic: bad request"),
            id="invalid_request",
        ),
    ],
)
async def test_rejected_refresh_falls_back_to_a_password_login(
    cloud, tmp_path, freezer, rejection
):
    """Criterion 8: a refresh rejected with HTTP 400 is followed by a password
    login, and the device call succeeds with its token."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    await login(cloud, hub)
    cloud.refresh_rejection = rejection
    freezer.tick(timedelta(seconds=cloud.expires_in))
    status = await call(cloud, hub.get_status("SYNTHBEDA1"))

    assert [r.grant_type for r in cloud.token_requests[1:]] == [
        "refresh_token",
        "password",
    ], cloud.describe()
    assert status.id == "SYNTHBEDA1"
    assert cloud.device_requests("GetStatus")[-1].authorization == (
        f"Bearer {cloud.issued[-1]['access_token']}"
    )


# ---------------------------------------------------------------------------
# A failed grant: one shared error, then a cooldown before the next grant
# ---------------------------------------------------------------------------


BEDS = ("SYNTHBEDA1", "SYNTHBEDB2")


async def poll_beds(hub: BeurerCosyNight) -> list:
    """Read both blankets' status together; return each result or error."""
    return await asyncio.gather(
        *(hub.get_status(bed) for bed in BEDS), return_exceptions=True
    )


def grants_since(cloud: FakeBeurerCloud, mark: int) -> list[str | None]:
    return [r.grant_type for r in cloud.token_requests[mark:]]


def assert_retryable(errors: list) -> None:
    assert all(
        isinstance(e, ApiError) and not isinstance(e, AuthError) for e in errors
    ), errors


FAILED_GRANTS = [
    pytest.param(server_error(503), 60, id="503"),
    pytest.param(connection_refused(), 60, id="unreachable"),
    pytest.param(
        oauth_error(401, "invalid_client", "synthetic: unauthorized"), 60, id="401"
    ),
    pytest.param(Reply(status=429, text=""), 300, id="429-no-retry-after"),
]


@pytest.mark.parametrize("grant", ["password", "refresh_token"])
@pytest.mark.parametrize(("failure", "cooldown"), FAILED_GRANTS)
async def test_two_blankets_share_a_failed_grant_and_wait_out_its_cooldown(
    cloud, tmp_path, freezer, grant, failure, cooldown
):
    """A password or refresh grant failing with an outage, a 401 or a 429 is
    sent once for two blankets read together, and both get the same error.
    No grant is sent again until the cooldown (60 s, 300 s after a 429) has
    passed; then one grant serves both blankets again."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    if grant == "refresh_token":
        await login(cloud, hub)
        freezer.tick(timedelta(seconds=cloud.expires_in))
    mark = len(cloud.token_requests)
    cloud.token_outage = failure

    first = await poll_beds(hub)
    freezer.tick(timedelta(seconds=cooldown - 1))
    during = await poll_beds(hub)
    sent_during = grants_since(cloud, mark)
    cloud.heal()
    freezer.tick(timedelta(seconds=1))
    after = await call(cloud, asyncio.gather(*(hub.get_status(b) for b in BEDS)))

    assert sent_during == [grant], cloud.describe()
    assert_retryable(first + during)
    assert first[1] is first[0], "the queued caller did not get the grant's error"
    assert during == [first[0], first[0]], "the cooldown did not re-raise the error"
    assert grants_since(cloud, mark) == [grant, grant], cloud.describe()
    assert [s.id for s in after] == list(BEDS)


def http_date(seconds_after_start: int) -> str:
    when = datetime.fromisoformat(START) + timedelta(seconds=seconds_after_start)
    return email.utils.format_datetime(when, usegmt=True)


RETRY_AFTER = [
    pytest.param(429, "120", 120, id="429-seconds"),
    pytest.param(429, http_date(600), 600, id="429-http-date"),
    pytest.param(429, "5", 60, id="429-below-the-floor"),
    pytest.param(429, "86400", 3600, id="429-clamped-to-an-hour"),
    pytest.param(429, "soon", 300, id="429-unparseable"),
    pytest.param(503, "120", 120, id="503-seconds"),
]


@pytest.mark.parametrize(("status", "retry_after", "cooldown"), RETRY_AFTER)
async def test_retry_after_on_a_failed_grant_sets_the_cooldown(
    cloud, tmp_path, freezer, status, retry_after, cooldown
):
    """A failed grant whose answer carries ``Retry-After`` sends no grant for
    two blankets until that time has passed, kept within 60 s and 1 h; an
    unparseable header leaves a 429's 300 s."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    cloud.token_outage = Reply(
        status=status, text="", headers={"Retry-After": retry_after}
    )

    first = await poll_beds(hub)
    freezer.tick(timedelta(seconds=cooldown - 1))
    during = await poll_beds(hub)
    sent_during = len(cloud.token_requests)
    freezer.tick(timedelta(seconds=1))
    await poll_beds(hub)

    assert sent_during == 1, cloud.describe()
    assert_retryable(first + during)
    assert len(cloud.token_requests) == 2, cloud.describe()


async def test_refresh_rejected_after_a_cooldown_falls_back_to_the_password_at_once(
    cloud, tmp_path, freezer
):
    """Criterion 8 with the cooldown: once a failed refresh's cooldown has
    passed, a refresh rejected with 400 is followed by a password login in the
    same call, and the call succeeds."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    await login(cloud, hub)
    freezer.tick(timedelta(seconds=cloud.expires_in))
    mark = len(cloud.token_requests)
    cloud.refresh_replies.append(server_error(503))
    failed = await poll_beds(hub)
    cloud.reject_refresh("invalid_grant", "synthetic: revoked")
    freezer.tick(timedelta(seconds=60))
    status = await call(cloud, hub.get_status("SYNTHBEDA1"))

    assert_retryable(failed)
    assert grants_since(cloud, mark) == [
        "refresh_token",
        "refresh_token",
        "password",
    ], cloud.describe()
    assert status.id == "SYNTHBEDA1"


async def test_failed_password_fallback_starts_a_cooldown(cloud, tmp_path, freezer):
    """A refresh rejected with 400 still gets its password login in the same
    call; when that password grant fails with 503, no grant is sent until
    60 s later."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    await login(cloud, hub)
    freezer.tick(timedelta(seconds=cloud.expires_in))
    mark = len(cloud.token_requests)
    cloud.reject_refresh("invalid_grant", "synthetic: revoked")
    cloud.password_replies.append(server_error(503))
    failed = await poll_beds(hub)
    freezer.tick(timedelta(seconds=59))
    held = await poll_beds(hub)
    held_grants = grants_since(cloud, mark)
    freezer.tick(timedelta(seconds=1))
    status = await call(cloud, hub.get_status("SYNTHBEDA1"))

    assert held_grants == ["refresh_token", "password"], cloud.describe()
    assert_retryable(failed + held)
    assert grants_since(cloud, mark) == [
        "refresh_token",
        "password",
        "password",
    ], cloud.describe()
    assert status.id == "SYNTHBEDA1"


async def test_a_login_refused_for_missing_credentials_starts_no_cooldown(
    cloud, tmp_path
):
    """An AuthError is not a failed grant: a call refused because no email and
    password are stored yet does not hold back the login that follows."""
    hub = BeurerCosyNight(
        AiohttpClient(cloud.session()), token_path=str(tmp_path / "token")
    )
    with pytest.raises(AuthError):
        await hub.get_status("SYNTHBEDA1")
    await login(cloud, hub)

    assert [r.grant_type for r in cloud.token_requests] == ["password"]


REFRESH_FAILS_AT = 2916  # 81 % of the fake's 3600 s token lifetime
LONG_OUTAGE = Reply(status=503, text="", headers={"Retry-After": "3600"})


async def test_a_token_due_for_refresh_stays_in_use_until_it_expires(
    cloud, tmp_path, freezer
):
    """A refresh failing at 81 % of the token's lifetime starts an hour's
    cooldown. The blanket read behind the failed refresh and every read until
    the token expires use the still-valid token and send no grant; from the
    second it expires, reads get the refresh's error, still with no grant,
    and the first read after the cooldown refreshes."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    await login(cloud, hub)
    token = cloud.issued[-1]["access_token"]
    lifetime = cloud.expires_in
    mark = len(cloud.token_requests)
    cloud.token_outage = LONG_OUTAGE

    freezer.tick(timedelta(seconds=REFRESH_FAILS_AT))
    failed = await poll_beds(hub)
    cloud.heal()
    freezer.tick(timedelta(seconds=lifetime - REFRESH_FAILS_AT - 1))
    last_valid_second = await poll_beds(hub)
    reads_with_old_token = [r.authorization for r in cloud.device_requests("GetStatus")]
    freezer.tick(timedelta(seconds=1))
    expired = await poll_beds(hub)
    freezer.tick(timedelta(seconds=REFRESH_FAILS_AT + 3600 - lifetime - 1))
    cooling = await poll_beds(hub)
    held = grants_since(cloud, mark)
    freezer.tick(timedelta(seconds=1))
    after = await call(cloud, asyncio.gather(*(hub.get_status(b) for b in BEDS)))

    assert held == ["refresh_token"], cloud.describe()
    assert_retryable([failed[0]])
    assert [s.id for s in failed[1:] + last_valid_second] == [BEDS[1], *BEDS]
    assert reads_with_old_token == [f"Bearer {token}"] * 3, cloud.describe()
    assert expired == [failed[0]] * 2, "an expired token was used"
    assert cooling == [failed[0]] * 2, "a grant went out during the cooldown"
    assert grants_since(cloud, mark) == ["refresh_token"] * 2, cloud.describe()
    assert [s.id for s in after] == list(BEDS)
    assert cloud.device_requests("GetStatus")[-1].authorization == (
        f"Bearer {cloud.issued[-1]['access_token']}"
    )


async def test_a_token_refused_during_a_cooldown_gets_the_failed_grants_error(
    cloud, tmp_path, freezer
):
    """During a cooldown a still-valid token that the device API refuses with
    401 is not replaced: the read gets the failed refresh's error, never a
    no-device-access error, and no grant is sent."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    await login(cloud, hub)
    mark = len(cloud.token_requests)
    cloud.token_outage = LONG_OUTAGE
    freezer.tick(timedelta(seconds=REFRESH_FAILS_AT))
    with pytest.raises(ApiError) as failed:
        await hub.get_status(BEDS[0])
    cloud.device_outage["GetStatus"] = Reply(
        status=401, text="", headers={"WWW-Authenticate": "Bearer"}
    )
    freezer.tick(timedelta(seconds=30))
    with pytest.raises(ApiError) as refused:
        await hub.get_status(BEDS[0])

    assert refused.value is failed.value, refused.value
    assert grants_since(cloud, mark) == ["refresh_token"], cloud.describe()


def traceback_depth(error: BaseException) -> int:
    return len(list(traceback.walk_tb(error.__traceback__)))


async def test_repeated_raises_during_a_cooldown_keep_the_traceback_short(
    cloud, tmp_path, freezer
):
    """Every read during a cooldown raises the failed grant's error object
    again; its traceback is as deep on the fiftieth raise as on the second,
    so the cooldown holds no growing chain of frames."""
    freezer.move_to(START)
    hub = make_hub(cloud, tmp_path / "token")
    cloud.token_outage = LONG_OUTAGE
    errors: list[ApiError] = []
    depths: list[int] = []
    for _ in range(50):
        try:
            await hub.get_status(BEDS[0])
        except ApiError as err:
            errors.append(err)
            depths.append(traceback_depth(err))
        freezer.tick(timedelta(seconds=15))

    assert len(errors) == 50
    assert all(error is errors[0] for error in errors)
    assert len(cloud.token_requests) == 1, cloud.describe()
    assert len(set(depths[1:])) == 1, depths
    assert depths[-1] <= depths[0], depths


# ---------------------------------------------------------------------------
# Redirects from the token endpoint are not followed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_redirect_from_the_token_endpoint_is_not_followed(
    cloud, tmp_path, status
):
    """A redirect answering a password grant sends no second request, so the
    form with the password goes nowhere else, and the login fails as a
    retryable error."""
    hub = make_hub(cloud, tmp_path / "token")
    cloud.token_outage = redirect(
        status, "https://collector.example.invalid/connect/token"
    )

    with pytest.raises(BeurerCosyNightError) as caught:
        await hub.authenticate(EMAIL, PASSWORD)

    assert [r.url for r in cloud.requests] == [TOKEN_URL], cloud.describe()
    assert_retryable([caught.value])


# ---------------------------------------------------------------------------
# Token times must be finite numbers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(float("nan"), id="NaN"),
        pytest.param(float("inf"), id="Infinity"),
        pytest.param(float("-inf"), id="-Infinity"),
        pytest.param(10**400, id="overflowing-int"),
    ],
)
async def test_non_finite_expires_in_from_the_server_is_a_malformed_answer(
    tmp_path, value
):
    """A token response whose expires_in is NaN, infinite or too large for a
    float is a malformed answer: the login fails as a retryable error and no
    token is stored."""
    cloud = FakeBeurerCloud(
        client_secret=app_client_secret(), extra_token_fields={"expires_in": value}
    )
    token_path = tmp_path / "token"
    try:
        with pytest.raises(BeurerCosyNightError, match="expires_in") as caught:
            await make_hub(cloud, token_path).authenticate(EMAIL, PASSWORD)
    finally:
        await cloud.close()

    assert_retryable([caught.value])
    assert not token_path.exists()


@pytest.mark.parametrize(
    ("field", "literal"),
    [
        pytest.param("expires_in", "NaN", id="expires_in-NaN"),
        pytest.param("expires_in", "Infinity", id="expires_in-Infinity"),
        pytest.param("received_at", "NaN", id="received_at-NaN"),
        pytest.param("received_at", "Infinity", id="received_at-Infinity"),
        pytest.param("received_at", "-Infinity", id="received_at--Infinity"),
        pytest.param("received_at", "1" + "0" * 400, id="received_at-overflowing"),
    ],
)
async def test_non_finite_stored_token_times_leave_no_usable_token(
    cloud, tmp_path, freezer, caplog, field, literal
):
    """A stored token whose expires_in or received_at is NaN, infinite or too
    large for a float is not used after a restart: the first request is a
    password grant."""
    freezer.move_to(START)
    token_path = tmp_path / "token"
    await login(cloud, make_hub(cloud, token_path))
    stored = json.loads(token_path.read_text())
    stored["token"][field] = "__VALUE__"
    token_path.write_text(json.dumps(stored).replace('"__VALUE__"', literal))
    mark = len(cloud.requests)

    status = await call(cloud, make_hub(cloud, token_path).get_status("SYNTHBEDA1"))

    sent = [r.grant_type or r.path.rsplit("/", 1)[-1] for r in cloud.requests[mark:]]
    assert sent == ["password", "GetStatus"], cloud.describe()
    assert status.id == "SYNTHBEDA1"
    assert "Ignoring a malformed stored Beurer token" in caplog.text


# ---------------------------------------------------------------------------
# The login state file: atomic, owner-only, never through a symlink
# ---------------------------------------------------------------------------


def fill_the_disk_mid_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``json.dump`` write half its output, then fail with ENOSPC."""

    def half_then_full(obj, file, *args, **kwargs):
        text = json.dumps(obj, *args, **kwargs)
        file.write(text[: len(text) // 2])
        file.flush()
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(json, "dump", half_then_full)


@pytest.mark.parametrize("fault", ["disk-full-mid-write", "read-only-directory"])
async def test_unsaved_rejection_is_logged_and_the_previous_state_survives(
    cloud, tmp_path, freezer, monkeypatch, caplog, fault
):
    """When the state write recording an invalid_grant fails part-way or
    cannot start, an ERROR says the stop will not survive a restart, and the
    previous state file is left whole with no temporary file beside it.
    After a restart the client logs in once more, records the rejection, and
    the next start sends nothing."""
    freezer.move_to(START)
    state_dir = tmp_path / "storage"
    token_path = state_dir / "token"
    hub = make_hub(cloud, token_path)
    await login(cloud, hub)
    before = token_path.read_bytes()
    cloud.reject_refresh("invalid_grant", "synthetic: revoked")
    cloud.reject_password("invalid_grant", "synthetic: password changed")
    freezer.tick(timedelta(seconds=cloud.expires_in))

    with monkeypatch.context() as patch:
        if fault == "disk-full-mid-write":
            fill_the_disk_mid_write(patch)
        else:
            state_dir.chmod(0o555)
        try:
            with pytest.raises(AuthError):
                await hub.get_status("SYNTHBEDA1")
        finally:
            state_dir.chmod(0o755)
    left = sorted(p.name for p in state_dir.iterdir())
    after_fault = token_path.read_bytes()
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]

    with pytest.raises(AuthError):  # an HA restart: a new client, same file
        await make_hub(cloud, token_path).get_status("SYNTHBEDA1")
    passwords_after_restart = len(cloud.password_grants)
    mark = len(cloud.requests)
    with pytest.raises(AuthError):  # and another
        await make_hub(cloud, token_path).get_status("SYNTHBEDA1")

    assert [e for e in errors if "restart" in e], errors
    assert after_fault == before, "the failed write changed the stored state"
    assert left == ["token"], f"files left beside the state: {left}"
    assert passwords_after_restart == 3, cloud.describe()
    assert cloud.requests[mark:] == [], cloud.describe()


@pytest.mark.parametrize("existing", ["none", "world-readable-file", "symlink"])
async def test_state_file_is_owner_only_and_a_symlink_there_is_not_followed(
    cloud, tmp_path, existing
):
    """Under a 022 umask the saved state file is a regular file with mode
    0600, whether it is new, replaces a 0644 file, or replaces a symlink; the
    symlink's target is left untouched."""
    token_path = tmp_path / "token"
    decoy = tmp_path / "decoy"
    decoy.write_text("decoy")
    decoy.chmod(0o644)
    if existing == "world-readable-file":
        token_path.write_text("{}")
        token_path.chmod(0o644)
    elif existing == "symlink":
        token_path.symlink_to(decoy)

    old_umask = os.umask(0o022)
    try:
        await login(cloud, make_hub(cloud, token_path))
    finally:
        os.umask(old_umask)

    saved = token_path.lstat()
    assert decoy.read_text() == "decoy"
    assert stat.S_ISREG(saved.st_mode), "the state file is not a regular file"
    assert stat.S_IMODE(saved.st_mode) == 0o600, oct(saved.st_mode)
    assert json.loads(token_path.read_text())["version"] == 3
