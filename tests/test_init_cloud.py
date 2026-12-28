"""The config entry on Beurer's new cloud: setup, polling, re-auth, restarts.

Each test runs a real Home Assistant (``tests.ha_rig``) whose HTTP sessions
reach ``FakeBeurerCloud``. A restart stops one instance and starts another
on the same config directory with the entry as the first one left it.
Tests that need time to pass freeze the clock; they carry a timeout so that
a wait the frozen clock never ends fails instead of hanging.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.beurer_cosynight.const import DOMAIN
from tests.fake_beurer_cloud import (
    API_HOST,
    CLIENT_ID,
    EMAIL,
    NEW_PASSWORD,
    SCOPE,
    TOKEN_URL,
    TOKEN_VERSION,
    FakeBeurerCloud,
    Reply,
    SentRequest,
    app_client_secret,
    connection_refused,
    oauth_error,
    server_error,
    timed_out,
    two_blankets,
)
from tests.ha_rig import (
    ENTITY_KEYS,
    EntrySpec,
    advance,
    entity_id,
    home_assistant,
    log_lines,
    quickstart,
    reauth_flows,
    running_entry,
    set_up_entry,
    unique_id,
)

START = "2026-12-05T12:00:00+00:00"
EXPIRES_IN = 3600
REFRESH_POINT = EXPIRES_IN * 0.8
POLL = 31  # one coordinator interval (30 s) plus HA's spread


def assert_reached_sso(cloud: FakeBeurerCloud) -> None:
    assert cloud.token_requests, f"no request reached {TOKEN_URL}; {cloud.describe()}"


def assert_loaded(entry: ConfigEntry, cloud: FakeBeurerCloud) -> None:
    assert entry.state is ConfigEntryState.LOADED, (
        f"entry is {entry.state}; {cloud.describe()}"
    )


def password_grant_count(cloud: FakeBeurerCloud) -> int:
    return len(cloud.password_grants)


def state_of(
    hass: HomeAssistant, platform: str, device_id: str, key: str
) -> str | None:
    entity = entity_id(hass, platform, device_id, key)
    if entity is None:
        return None
    state = hass.states.get(entity)
    return None if state is None else state.state


def assert_client_fields(request: SentRequest) -> None:
    form = request.form or {}
    assert form.get("client_id") == CLIENT_ID, form
    assert app_client_secret() and form.get("client_secret") == app_client_secret()
    assert form.get("scope") == SCOPE
    assert form.get("version") == TOKEN_VERSION


# ---------------------------------------------------------------------------
# Criterion 3: the 80 % point across a restart
# ---------------------------------------------------------------------------


@pytest.mark.timeout(60)
async def test_restart_before_80_percent_sends_no_refresh(
    tmp_path, freezer, make_cloud
):
    """Criterion 3: after an HA restart with less than 80 % of expires_in
    elapsed since the token was received, setup's device calls are not
    preceded by a refresh grant."""
    freezer.move_to(START)
    cloud = make_cloud(expires_in=EXPIRES_IN)
    spec = EntrySpec(pref_disable_polling=True)
    async with running_entry(tmp_path, cloud, spec) as (_hass, entry):
        assert_loaded(entry, cloud)

    freezer.tick(timedelta(seconds=REFRESH_POINT - 60))
    mark = len(cloud.requests)
    async with running_entry(tmp_path, cloud, spec) as (_hass, entry):
        assert_loaded(entry, cloud)
    after_restart = cloud.requests[mark:]

    assert [r for r in after_restart if r.host == API_HOST], cloud.describe()
    refreshes = [r.describe() for r in after_restart if r.grant_type == "refresh_token"]
    assert refreshes == [], refreshes


@pytest.mark.timeout(60)
async def test_restart_after_80_percent_refreshes_before_first_device_call(
    tmp_path, freezer, make_cloud
):
    """Criterion 3: after an HA restart with 80 % of expires_in elapsed, the
    first device call is preceded by a refresh grant, with the client fields,
    carrying the refresh token received before the restart."""
    freezer.move_to(START)
    cloud = make_cloud(expires_in=EXPIRES_IN)
    spec = EntrySpec(pref_disable_polling=True)
    async with running_entry(tmp_path, cloud, spec) as (_hass, entry):
        assert_loaded(entry, cloud)
    before_restart = cloud.issued[-1]

    freezer.tick(timedelta(seconds=REFRESH_POINT + 60))
    mark = len(cloud.requests)
    async with running_entry(tmp_path, cloud, spec) as (_hass, entry):
        assert_loaded(entry, cloud)
    after_restart = cloud.requests[mark:]

    first_device = next((r for r in after_restart if r.host == API_HOST), None)
    assert first_device is not None, cloud.describe()
    grants_first = [
        r for r in after_restart[: after_restart.index(first_device)] if r.grant_type
    ]
    assert [r.grant_type for r in grants_first] == ["refresh_token"], cloud.describe()
    assert grants_first[0].form["refresh_token"] == before_restart["refresh_token"]
    assert_client_fields(grants_first[0])
    assert first_device.authorization == f"Bearer {cloud.issued[-1]['access_token']}"


# ---------------------------------------------------------------------------
# Criterion 4: rotated refresh token across a restart
# ---------------------------------------------------------------------------


@pytest.mark.timeout(60)
async def test_rotated_refresh_token_is_used_after_restart(
    tmp_path, freezer, make_cloud
):
    """Criterion 4: the refresh token returned by a refresh before an HA
    restart is the one the first refresh after the restart sends."""
    freezer.move_to(START)
    cloud = make_cloud(expires_in=EXPIRES_IN)
    spec = EntrySpec()
    async with running_entry(tmp_path, cloud, spec) as (hass, entry):
        assert_loaded(entry, cloud)
        await advance(hass, freezer, REFRESH_POINT + 1)
        assert len(cloud.refresh_grants) == 1, cloud.describe()
    rotated = cloud.issued[-1]["refresh_token"]

    freezer.tick(timedelta(seconds=REFRESH_POINT + 60))
    mark = len(cloud.refresh_grants)
    async with running_entry(tmp_path, cloud, spec) as (_hass, entry):
        assert_loaded(entry, cloud)
    after_restart = cloud.refresh_grants[mark:]

    assert after_restart, f"no refresh after the restart; {cloud.describe()}"
    assert after_restart[0].form["refresh_token"] == rotated
    assert cloud.password_grants[1:] == [], "fell back to a password grant"


# ---------------------------------------------------------------------------
# Criterion 5: one grant for concurrent callers
# ---------------------------------------------------------------------------


@pytest.mark.timeout(60)
async def test_two_blankets_polling_together_share_one_grant(
    tmp_path, freezer, make_cloud
):
    """Criterion 5: two blankets whose polls need a new token at the same
    moment send exactly one grant, and both polls use its token."""
    freezer.move_to(START)
    cloud = make_cloud(blankets=two_blankets(), expires_in=EXPIRES_IN, token_latency=20)
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert_loaded(entry, cloud)
        mark = len(cloud.requests)
        await advance(hass, freezer, REFRESH_POINT + 1)
        after = cloud.requests[mark:]

    grants = [r for r in after if r.grant_type]
    assert len(grants) == 1, cloud.describe()
    fresh = cloud.issued[-1]["access_token"]
    polled = {
        r.json["id"]: r.authorization for r in after if r.path.endswith("/GetStatus")
    }
    assert polled == {"SYNTHBEDA1": f"Bearer {fresh}", "SYNTHBEDB2": f"Bearer {fresh}"}


@pytest.mark.timeout(60)
async def test_poll_and_quickstart_together_share_one_grant(
    tmp_path, freezer, make_cloud
):
    """Criterion 5: a poll and a quickstart that need a new token at the same
    moment send exactly one grant, and both use its token."""
    freezer.move_to(START)
    cloud = make_cloud(expires_in=EXPIRES_IN, token_latency=20)
    device = cloud.blankets[0].id
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert_loaded(entry, cloud)
        mark = len(cloud.requests)
        freezer.tick(timedelta(seconds=REFRESH_POINT + 1))
        async_fire_time_changed(hass)  # the poll starts ...
        error = await quickstart(hass, device, body=3, feet=3)  # ... and the user acts
        await hass.async_block_till_done(wait_background_tasks=True)
        after = cloud.requests[mark:]

    assert error is None, f"quickstart failed: {error}; {cloud.describe()}"
    grants = [r for r in after if r.grant_type]
    assert len(grants) == 1, cloud.describe()
    fresh = cloud.issued[-1]["access_token"]
    used = [r.authorization for r in after if r.host == API_HOST]
    assert {r.path.rsplit("/", 1)[-1] for r in after if r.host == API_HOST} >= {
        "GetStatus",
        "Quickstart",
    }, cloud.describe()
    assert used == [f"Bearer {fresh}"] * len(used)


# ---------------------------------------------------------------------------
# Criterion 7: entities show the blanket's status from v2 shapes
# ---------------------------------------------------------------------------


async def test_entities_show_status_from_v2_responses(tmp_path, make_cloud):
    """Criterion 7: with list, status and quickstart responses that omit
    ``requieresUpdate`` and carry unknown fields, each blanket's entities show
    its status, before and after a quickstart."""
    cloud = make_cloud(blankets=two_blankets(), legacy_update_flag=False)
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert_loaded(entry, cloud)
        shown = {
            b.id: (
                state_of(hass, "sensor", b.id, "remaining_time"),
                state_of(hass, "select", b.id, "body_zone"),
                state_of(hass, "select", b.id, "feet_zone"),
            )
            for b in cloud.blankets
        }
        error = await quickstart(hass, "SYNTHBEDB2", body=6, feet=2, timer=45)
        after_quickstart = (
            state_of(hass, "sensor", "SYNTHBEDB2", "remaining_time"),
            state_of(hass, "select", "SYNTHBEDB2", "body_zone"),
            state_of(hass, "select", "SYNTHBEDB2", "feet_zone"),
        )

    assert shown == {"SYNTHBEDA1": ("1800", "3", "5"), "SYNTHBEDB2": ("900", "1", "6")}
    assert error is None, error
    assert after_quickstart == ("2700", "6", "2")


# ---------------------------------------------------------------------------
# Criterion 8: a rejected refresh, then a password login
# ---------------------------------------------------------------------------


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "rejection",
    [
        pytest.param(
            oauth_error(400, "invalid_grant", "synthetic: revoked"), id="invalid_grant"
        ),
        pytest.param(
            oauth_error(400, "invalid_request", "synthetic: malformed"),
            id="invalid_request",
        ),
    ],
)
async def test_rejected_refresh_then_password_login_keeps_polling(
    tmp_path, freezer, make_cloud, rejection
):
    """Criterion 8: when a refresh is rejected with HTTP 400 and a password
    login then succeeds, polling continues and no re-auth flow opens."""
    freezer.move_to(START)
    cloud = make_cloud(expires_in=EXPIRES_IN)
    device = cloud.blankets[0].id
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert_loaded(entry, cloud)
        cloud.refresh_rejection = rejection
        await advance(hass, freezer, REFRESH_POINT + 1)
        grants = [r.grant_type for r in cloud.token_requests[1:]]
        polls_before = len(cloud.device_requests("GetStatus"))
        await advance(hass, freezer, POLL)
        polls_after = len(cloud.device_requests("GetStatus"))
        flows = reauth_flows(hass, entry)
        state = entry.state
        sensor = state_of(hass, "sensor", device, "remaining_time")

    assert grants == ["refresh_token", "password"], cloud.describe()
    assert flows == []
    assert state is ConfigEntryState.LOADED
    assert polls_after > polls_before, "polling stopped"
    assert sensor not in (None, "unavailable")
    assert cloud.device_requests("GetStatus")[-1].authorization == (
        f"Bearer {cloud.issued[-1]['access_token']}"
    )


# ---------------------------------------------------------------------------
# Criterion 9: invalid_grant on a password grant opens re-auth and stops
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "description",
    [
        "invalid_username_or_password",
        "account locked",
        "synthetic: an unforeseen description",
        None,
    ],
)
async def test_invalid_grant_at_setup_opens_reauth_and_survives_restart(
    tmp_path, make_cloud, description
):
    """Criterion 9 (setup): a password grant answered 400 invalid_grant, with
    any description, opens re-auth; no further password grant is sent, also
    after an HA restart, until the user submits the re-auth form."""
    cloud = make_cloud()
    cloud.reject_password("invalid_grant", description)
    spec = EntrySpec()
    async with running_entry(tmp_path, cloud, spec) as (hass, entry):
        assert_reached_sso(cloud)
        first_run_flows = reauth_flows(hass, entry)
        first_run_state = entry.state
    async with running_entry(tmp_path, cloud, spec) as (hass, entry):
        restarted_flows = reauth_flows(hass, entry)

    assert password_grant_count(cloud) == 1, cloud.describe()
    assert first_run_flows, f"no re-auth flow; entry is {first_run_state}"
    assert first_run_state is not ConfigEntryState.LOADED
    assert restarted_flows, "no re-auth flow after the restart"


async def test_successful_reauth_submission_ends_the_stop(tmp_path, make_cloud):
    """Criterion 9: once the user submits the re-auth form with the new
    password, the entry logs in again and loads."""
    cloud = make_cloud(blankets=two_blankets())
    cloud.reject_password("invalid_grant", "invalid_username_or_password")
    spec = EntrySpec()
    async with running_entry(tmp_path, cloud, spec) as (hass, entry):
        assert_reached_sso(cloud)
    async with running_entry(tmp_path, cloud, spec) as (hass, entry):
        assert password_grant_count(cloud) == 1, cloud.describe()
        flows = reauth_flows(hass, entry)
        assert flows, f"no re-auth flow after the restart; entry is {entry.state}"
        cloud.heal()
        cloud.password = NEW_PASSWORD
        result = await hass.config_entries.flow.async_configure(
            flows[0]["flow_id"], {"username": EMAIL, "password": NEW_PASSWORD}
        )
        await hass.async_block_till_done()
        reason = result.get("reason")
        state = entry.state
        password = entry.data.get("password")
        polled = len(cloud.device_requests("GetStatus"))

    assert reason == "reauth_successful", result
    assert password == NEW_PASSWORD
    assert state is ConfigEntryState.LOADED, cloud.describe()
    assert polled >= 2


async def test_failed_reauth_submission_keeps_the_stop(tmp_path, make_cloud):
    """Criterion 9: a re-auth submission that is itself rejected does not end
    the stop: after a restart the entry still sends no password grant."""
    cloud = make_cloud()
    cloud.reject_password("invalid_grant", "invalid_username_or_password")
    spec = EntrySpec()
    async with running_entry(tmp_path, cloud, spec) as (hass, entry):
        assert_reached_sso(cloud)
        flows = reauth_flows(hass, entry)
        assert flows, f"no re-auth flow; entry is {entry.state}"
        before = password_grant_count(cloud)
        result = await hass.config_entries.flow.async_configure(
            flows[0]["flow_id"],
            {
                "username": EMAIL,
                "password": "synthetic-still-wrong",  # secrets-scan: allow (synthetic)
            },
        )
        await hass.async_block_till_done()
        after_submission = password_grant_count(cloud)
    async with running_entry(tmp_path, cloud, spec) as (hass, entry):
        restarted_flows = reauth_flows(hass, entry)

    assert result["type"] is FlowResultType.FORM, result
    assert after_submission == before + 1, "the submission itself sends one grant"
    assert password_grant_count(cloud) == after_submission, cloud.describe()
    assert restarted_flows, "no re-auth flow after the restart"


@pytest.mark.timeout(60)
@pytest.mark.parametrize("blanket_count", [1, 2], ids=["one-blanket", "two-blankets"])
async def test_invalid_grant_while_polling_opens_reauth_and_stops(
    tmp_path, freezer, make_cloud, blanket_count
):
    """Criterion 9 (polling): when the refresh is refused and the password
    grant is answered invalid_grant, re-auth opens and no further password
    grant is sent by any blanket's polls, also after an HA restart."""
    freezer.move_to(START)
    cloud = make_cloud(blankets=two_blankets()[:blanket_count], expires_in=EXPIRES_IN)
    spec = EntrySpec()
    async with running_entry(tmp_path, cloud, spec) as (hass, entry):
        assert_loaded(entry, cloud)
        cloud.reject_refresh("invalid_grant", "synthetic: revoked")
        cloud.reject_password("invalid_grant", "synthetic: password changed")
        await advance(hass, freezer, REFRESH_POINT + 1)
        after_first = password_grant_count(cloud)
        flows = reauth_flows(hass, entry)
        for _ in range(4):
            await advance(hass, freezer, POLL)
        after_polls = password_grant_count(cloud)
    freezer.tick(timedelta(seconds=60))
    async with running_entry(tmp_path, cloud, spec) as (hass, entry):
        restarted_flows = reauth_flows(hass, entry)

    assert after_first == 2, cloud.describe()
    assert flows, "no re-auth flow after invalid_grant while polling"
    assert after_polls == 2, cloud.describe()
    assert password_grant_count(cloud) == 2, cloud.describe()
    assert restarted_flows, "no re-auth flow after the restart"


@pytest.mark.timeout(60)
async def test_invalid_grant_on_quickstart_opens_reauth_and_stops(
    tmp_path, freezer, make_cloud
):
    """Criterion 9 (user-triggered command): a quickstart whose password grant
    is answered invalid_grant opens re-auth, and the next quickstart sends no
    password grant."""
    freezer.move_to(START)
    cloud = make_cloud(expires_in=EXPIRES_IN)
    device = cloud.blankets[0].id
    async with running_entry(tmp_path, cloud, EntrySpec(pref_disable_polling=True)) as (
        hass,
        entry,
    ):
        assert_loaded(entry, cloud)
        cloud.reject_refresh("invalid_grant", "synthetic: revoked")
        cloud.reject_password("invalid_grant", "synthetic: password changed")
        freezer.tick(timedelta(seconds=REFRESH_POINT + 1))
        await quickstart(hass, device, body=2, feet=2)
        after_first = password_grant_count(cloud)
        flows = reauth_flows(hass, entry)
        await quickstart(hass, device, body=2, feet=2)
        after_second = password_grant_count(cloud)

    assert after_first == 2, cloud.describe()
    assert flows, "no re-auth flow after invalid_grant on a quickstart"
    assert after_second == 2, cloud.describe()


# ---------------------------------------------------------------------------
# Criterion 10: other login-server rejections retry without re-auth
# ---------------------------------------------------------------------------


OTHER_REJECTIONS = [
    pytest.param(
        400, "invalid_client", "synthetic-desc-client-q7", id="400-invalid_client"
    ),
    pytest.param(
        400, "invalid_scope", "synthetic-desc-scope-q8", id="400-invalid_scope"
    ),
    pytest.param(401, "invalid_client", "synthetic-desc-unauthorized-q9", id="401"),
    pytest.param(429, None, None, id="429-no-body"),
]


@pytest.mark.parametrize(("status", "error", "description"), OTHER_REJECTIONS)
async def test_other_token_rejection_at_setup_retries_and_logs(
    tmp_path, make_cloud, caplog, status, error, description
):
    """Criterion 10: a token-endpoint answer of HTTP 400 with an error other
    than invalid_grant, or HTTP 401 or 429, leaves the entry retrying with no
    re-auth flow, and a log line names the status, error and description."""
    cloud = make_cloud()
    cloud.reject_password(error, description, status=status)
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert_reached_sso(cloud)
        state = entry.state
        flows = reauth_flows(hass, entry)

    assert state is ConfigEntryState.SETUP_RETRY, f"entry is {state}"
    assert flows == []
    needles = [str(status)] + [n for n in (error, description) if n is not None]
    matching = [line for line in log_lines(caplog) if all(n in line for n in needles)]
    assert matching, f"no log line names {needles}"


@pytest.mark.timeout(60)
async def test_other_token_rejection_while_polling_does_not_open_reauth(
    tmp_path, freezer, make_cloud, caplog
):
    """Criterion 10 (polling): a password grant answered 400 invalid_scope
    after a refused refresh opens no re-auth flow, keeps the entry loaded,
    and is logged with status, error and description."""
    freezer.move_to(START)
    cloud = make_cloud(expires_in=EXPIRES_IN)
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert_loaded(entry, cloud)
        cloud.reject_refresh("invalid_grant", "synthetic: revoked")
        cloud.reject_password("invalid_scope", "synthetic-desc-scope-p3")
        await advance(hass, freezer, REFRESH_POINT + 1)
        flows = reauth_flows(hass, entry)
        state = entry.state

    assert len(cloud.password_grants) >= 2, cloud.describe()
    assert flows == []
    assert state is ConfigEntryState.LOADED
    assert [
        line
        for line in log_lines(caplog)
        if all(n in line for n in ("400", "invalid_scope", "synthetic-desc-scope-p3"))
    ], "no log line names the status, error and description"


# ---------------------------------------------------------------------------
# Criterion 12: logged in, but no CosyNight device access
# ---------------------------------------------------------------------------


NO_DEVICE_ACCESS = [
    pytest.param(
        Reply(status=401, text="", headers={"WWW-Authenticate": "Bearer"}),
        id="list-401",
    ),
    pytest.param(Reply(status=403, text=""), id="list-403"),
    pytest.param(Reply(json={"devices": []}), id="list-empty"),
]


def assert_logged_no_device_access(caplog) -> None:
    lines = [line for line in log_lines(caplog) if "device access" in line.lower()]
    assert lines, "no log line says the account has no CosyNight device access"


@pytest.mark.parametrize("refusal", NO_DEVICE_ACCESS)
async def test_device_list_refused_after_login_retries_without_reauth(
    tmp_path, make_cloud, caplog, refusal
):
    """Criterion 12 (setup): after a successful login, a device list refused
    with 401/403 or empty leaves the entry retrying with no re-auth flow and
    logs that the account has no CosyNight device access."""
    cloud = make_cloud()
    cloud.device_outage["List"] = refusal
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert cloud.issued, f"login did not succeed; {cloud.describe()}"
        assert cloud.device_requests("List"), cloud.describe()
        state = entry.state
        flows = reauth_flows(hass, entry)

    assert state is ConfigEntryState.SETUP_RETRY, f"entry is {state}"
    assert flows == []
    assert_logged_no_device_access(caplog)


@pytest.mark.timeout(60)
@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("after", ["login", "refresh"])
async def test_status_refused_while_polling_retries_without_reauth(
    tmp_path, freezer, make_cloud, caplog, status, after
):
    """Criterion 12 (polling): after a successful login or refresh, status
    reads refused with 401/403 open no re-auth flow, the entry stays loaded
    and keeps polling, and the missing device access is logged."""
    freezer.move_to(START)
    cloud = make_cloud(expires_in=EXPIRES_IN)
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert_loaded(entry, cloud)
        cloud.device_outage["GetStatus"] = Reply(status=status, text="")
        await advance(hass, freezer, REFRESH_POINT + 1 if after == "refresh" else POLL)
        refreshed = len(cloud.refresh_grants)
        attempts = len(cloud.device_requests("GetStatus"))
        await advance(hass, freezer, POLL)
        retried = len(cloud.device_requests("GetStatus")) > attempts
        flows = reauth_flows(hass, entry)
        state = entry.state

    if after == "refresh":
        assert refreshed >= 1, cloud.describe()
    assert flows == []
    assert state is ConfigEntryState.LOADED
    assert retried, "the entry stopped polling"
    assert_logged_no_device_access(caplog)


# ---------------------------------------------------------------------------
# Criterion 13: unreachable or failing servers retry without re-auth
# ---------------------------------------------------------------------------


OUTAGES = [
    pytest.param("token", connection_refused(), id="token-unreachable"),
    pytest.param("token", timed_out(), id="token-timeout"),
    pytest.param("token", server_error(500), id="token-500"),
    pytest.param("token", server_error(503), id="token-503"),
    pytest.param("device", connection_refused(), id="device-unreachable"),
    pytest.param("device", timed_out(), id="device-timeout"),
    pytest.param("device", server_error(502), id="device-502"),
]


@pytest.mark.parametrize(("side", "outage"), OUTAGES)
async def test_outage_at_setup_retries_without_reauth(
    tmp_path, make_cloud, side, outage
):
    """Criterion 13 (setup): an unreachable, timed-out or 5xx token endpoint
    or device API leaves the entry retrying with no re-auth flow."""
    cloud = make_cloud()
    if side == "token":
        cloud.token_outage = outage
    else:
        cloud.device_outage["*"] = outage
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        if side == "token":
            assert_reached_sso(cloud)
        else:
            assert cloud.device_requests(), cloud.describe()
        state = entry.state
        flows = reauth_flows(hass, entry)

    assert state is ConfigEntryState.SETUP_RETRY, f"entry is {state}"
    assert flows == []


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "outage",
    [
        pytest.param(connection_refused(), id="unreachable"),
        pytest.param(timed_out(), id="timeout"),
        pytest.param(server_error(500), id="500"),
    ],
)
async def test_device_outage_while_polling_retries_without_reauth(
    tmp_path, freezer, make_cloud, outage
):
    """Criterion 13 (polling): status reads that fail on an unreachable,
    timed-out or 5xx device API open no re-auth flow, and polling goes on."""
    freezer.move_to(START)
    cloud = make_cloud(expires_in=EXPIRES_IN)
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert_loaded(entry, cloud)
        cloud.device_outage["GetStatus"] = outage
        await advance(hass, freezer, POLL)
        attempts = len(cloud.device_requests("GetStatus"))
        await advance(hass, freezer, POLL)
        retried = len(cloud.device_requests("GetStatus")) > attempts
        flows = reauth_flows(hass, entry)
        state = entry.state

    assert flows == []
    assert state is ConfigEntryState.LOADED
    assert retried, "the entry stopped polling"


@pytest.mark.timeout(60)
async def test_token_outage_at_refresh_time_does_not_open_reauth(
    tmp_path, freezer, make_cloud
):
    """Criterion 13 (polling): a token endpoint answering 503 when a refresh
    is due opens no re-auth flow and leaves the entry loaded."""
    freezer.move_to(START)
    cloud = make_cloud(expires_in=EXPIRES_IN)
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert_loaded(entry, cloud)
        cloud.token_outage = server_error(503)
        await advance(hass, freezer, REFRESH_POINT + 1)
        refreshes = len(cloud.refresh_grants)
        flows = reauth_flows(hass, entry)
        state = entry.state

    assert refreshes >= 1, cloud.describe()
    assert flows == []
    assert state is ConfigEntryState.LOADED


# ---------------------------------------------------------------------------
# Criterion 14: upgrading a 2.x install
# ---------------------------------------------------------------------------


LEGACY_TOKEN = {
    "access_token": "synthetic-legacy-access",  # secrets-scan: allow (synthetic)
    "expires": "Mon, 30 Nov 2026 12:00:00 GMT",
    "expires_in": 86400,
    "issued": "Sun, 29 Nov 2026 12:00:00 GMT",
    "refresh_token": "synthetic-legacy-refresh",  # secrets-scan: allow (synthetic)
    "token_type": "bearer",
    "user_email": EMAIL,
    "user_id": "synthetic-legacy-user",
}
"""A token file as 2.x wrote it (``dataclasses.asdict`` of its ``_Token``)."""


def legacy_token_path(config_dir: Path, entry_id: str) -> Path:
    """Where 2.x kept the token: ``.storage/beurer_cosynight_<entry_id>``."""
    return config_dir / ".storage" / f"beurer_cosynight_{entry_id}"


async def test_upgrade_from_2x_keeps_entities_and_devices(tmp_path, make_cloud):
    """Criterion 14: a 2.x install with a legacy token file and valid
    credentials sets up without user action, and every existing entity keeps
    its entity ID and every blanket its HA device ID."""
    cloud = make_cloud(blankets=two_blankets())
    spec = EntrySpec()
    token_file = legacy_token_path(tmp_path, spec.entry_id)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(json.dumps(LEGACY_TOKEN))

    seeded_entities: dict[tuple[str, str], str] = {}
    seeded_devices: dict[str, str] = {}

    def seed_2x_registries(hass: HomeAssistant, entry: ConfigEntry) -> None:
        devices = dr.async_get(hass)
        entities = er.async_get(hass)
        for blanket in cloud.blankets:
            device = devices.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, blanket.id)},
                manufacturer="Beurer",
                model="CosyNight",
                name=blanket.name,
            )
            seeded_devices[blanket.id] = device.id
            slug = blanket.name.lower().replace(" ", "_")
            for platform, key in ENTITY_KEYS:
                registered = entities.async_get_or_create(
                    platform,
                    DOMAIN,
                    unique_id(blanket.id, key),
                    config_entry=entry,
                    device_id=device.id,
                    suggested_object_id=f"synth_{slug}_underblanket_{key}",
                )
                seeded_entities[(platform, unique_id(blanket.id, key))] = (
                    registered.entity_id
                )

    async with running_entry(tmp_path, cloud, spec, seed=seed_2x_registries) as (
        hass,
        entry,
    ):
        state = entry.state
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        now_entities = {
            key: er.async_get(hass).async_get_entity_id(key[0], DOMAIN, key[1])
            for key in seeded_entities
        }
        registered_count = len(
            er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        )
        shown = {
            entity: getattr(hass.states.get(entity), "state", None)
            for entity in seeded_entities.values()
        }
        now_devices = {
            blanket_id: getattr(
                dr.async_get(hass).async_get_device_by_identifier(
                    (DOMAIN, blanket_id), entry.entry_id
                ),
                "id",
                None,
            )
            for blanket_id in seeded_devices
        }
        device_count = len(
            dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        )

    assert state is ConfigEntryState.LOADED, f"entry is {state}; {cloud.describe()}"
    assert flows == [], "setup asked the user for something"
    assert now_entities == seeded_entities
    assert registered_count == len(seeded_entities), "new entities were registered"
    unavailable = [e for e, s in shown.items() if s in (None, "unavailable")]
    assert unavailable == [], unavailable
    assert now_devices == seeded_devices
    assert device_count == len(seeded_devices)


async def test_fresh_entry_needs_no_legacy_file(tmp_path, make_cloud):
    """Criterion 14 (control): the same setup without a legacy token file
    loads too, so the upgrade test's legacy file is what it exercises."""
    cloud = make_cloud(blankets=two_blankets())
    async with home_assistant(tmp_path, cloud) as hass:
        entry = await set_up_entry(hass, EntrySpec())
        state = entry.state

    assert state is ConfigEntryState.LOADED, f"entry is {state}; {cloud.describe()}"


# ---------------------------------------------------------------------------
# A failing token endpoint: one grant per cooldown for all blankets
# ---------------------------------------------------------------------------


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("outage", "grants_after_each_poll"),
    [
        pytest.param(server_error(503), [1, 1, 2, 2, 3], id="503"),
        pytest.param(
            Reply(status=429, text="", headers={"Retry-After": "120"}),
            [1, 1, 1, 1, 2],
            id="429-retry-after-120",
        ),
    ],
)
async def test_two_blankets_polling_through_a_failing_token_endpoint_wait_it_out(
    tmp_path, freezer, make_cloud, outage, grants_after_each_poll
):
    """Two blankets polling every 31 s while the token endpoint fails send one
    grant between them, then none until the cooldown has passed (60 s, or the
    120 s a 429's Retry-After asks for); the entry stays loaded and opens no
    re-auth flow."""
    freezer.move_to(START)
    cloud = make_cloud(blankets=two_blankets(), expires_in=EXPIRES_IN, token_latency=20)
    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert_loaded(entry, cloud)
        mark = len(cloud.token_requests)
        cloud.token_outage = outage
        await advance(hass, freezer, REFRESH_POINT + 1)
        counts = [len(cloud.token_requests) - mark]
        for _ in range(4):
            await advance(hass, freezer, POLL)
            counts.append(len(cloud.token_requests) - mark)
        flows = reauth_flows(hass, entry)
        state = entry.state

    assert counts == grants_after_each_poll, cloud.describe()
    assert flows == []
    assert state is ConfigEntryState.LOADED


REFRESH_FAILS_AT = 2916  # 81 % of EXPIRES_IN
COOLDOWN = 3600  # what the failed refresh's Retry-After asks for


@pytest.mark.timeout(60)
async def test_polling_keeps_the_still_valid_token_through_a_long_cooldown(
    tmp_path, freezer, make_cloud
):
    """A refresh answered 503 with ``Retry-After: 3600`` at 81 % of the
    token's lifetime fails that poll and starts an hour's cooldown; the token
    endpoint recovers before the next poll. Every poll until the token
    expires reads the status with it and sends no grant. Once it has expired,
    polls fail and still send no grant until the cooldown ends, and the poll
    after that refreshes. The entry stays loaded with no re-auth flow."""
    freezer.move_to(START)
    cloud = make_cloud(expires_in=EXPIRES_IN)
    device = cloud.blankets[0].id
    polls: list[tuple[int, int, str | None, str | None]] = []

    def record() -> None:
        reads = cloud.device_requests("GetStatus")
        polls.append(
            (
                len(cloud.token_requests) - mark,
                len(reads),
                reads[-1].authorization if reads else None,
                state_of(hass, "sensor", device, "remaining_time"),
            )
        )

    async with running_entry(tmp_path, cloud, EntrySpec()) as (hass, entry):
        assert_loaded(entry, cloud)
        old_token = f"Bearer {cloud.issued[-1]['access_token']}"
        mark = len(cloud.token_requests)
        cloud.token_outage = Reply(
            status=503, text="", headers={"Retry-After": str(COOLDOWN)}
        )
        await advance(hass, freezer, REFRESH_FAILS_AT)
        record()
        failed_reads = polls[0][1]
        cloud.heal()
        valid_polls = (EXPIRES_IN - REFRESH_FAILS_AT) // POLL  # 22, the last at 682 s
        for _ in range(valid_polls):
            await advance(hass, freezer, POLL)
            record()
        for _ in range(2):  # 713 s and 744 s: the token has expired
            await advance(hass, freezer, POLL)
            record()
        await advance(hass, freezer, COOLDOWN - 1 - (valid_polls + 2) * POLL)
        record()  # 3599 s after the failure: still cooling down
        await advance(hass, freezer, POLL)
        record()
        new_token = f"Bearer {cloud.issued[-1]['access_token']}"
        flows = reauth_flows(hass, entry)
        state = entry.state

    assert polls[0][0] == 1, cloud.describe()
    assert polls[0][3] == "unavailable", polls[0]
    valid = polls[1 : 1 + valid_polls]
    assert [p[:3] for p in valid] == [
        (1, failed_reads + n, old_token) for n in range(1, 1 + valid_polls)
    ], cloud.describe()
    assert all(p[3] not in (None, "unavailable") for p in valid), valid
    expired = polls[1 + valid_polls :]
    assert [p[0] for p in expired] == [1, 1, 1, 2], cloud.describe()
    assert [p[3] for p in expired[:3]] == ["unavailable"] * 3, expired
    assert [p[1] for p in expired[:3]] == [failed_reads + valid_polls] * 3, expired
    assert [r.grant_type for r in cloud.token_requests[mark:]] == [
        "refresh_token",
        "refresh_token",
    ], cloud.describe()
    assert new_token != old_token
    assert expired[3][2] == new_token, expired[3]
    assert expired[3][3] not in (None, "unavailable"), expired[3]
    assert flows == []
    assert state is ConfigEntryState.LOADED


# ---------------------------------------------------------------------------
# Removing the entry deletes its login state
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stored", ["token", "rejection"])
async def test_removing_the_entry_deletes_its_login_state(tmp_path, make_cloud, stored):
    """Removing the config entry deletes its login state file, whether it
    holds a token or a remembered invalid_grant."""
    cloud = make_cloud()
    if stored == "rejection":
        cloud.reject_password("invalid_grant", "invalid_username_or_password")
    spec = EntrySpec()
    state_file = legacy_token_path(tmp_path, spec.entry_id)  # 3.x keeps this path
    async with running_entry(tmp_path, cloud, spec) as (hass, entry):
        saved = json.loads(state_file.read_text())
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        remaining = state_file.exists()

    if stored == "token":
        assert saved["token"] is not None, saved
    else:
        assert saved["login_rejected"] is not None, saved
    assert not remaining, "the login state file is still in .storage"
