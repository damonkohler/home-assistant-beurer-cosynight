"""The setup and re-auth forms against Beurer's new cloud (criterion 11).

The forms run through Home Assistant's flow manager in a real test
instance (``tests.ha_rig``) whose HTTP sessions reach ``FakeBeurerCloud``.

The error keys are not named by the criteria, so the tests pin their
relations instead: every failure of one class shows the same key as that
class's reference failure; the seven classes show seven different keys;
each key has a message in ``strings.json``.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.beurer_cosynight.const import DOMAIN
from tests.fake_beurer_cloud import (
    API_HOST,
    EMAIL,
    PASSWORD,
    SSO_HOST,
    FakeBeurerCloud,
    Reply,
    connection_refused,
    server_error,
    timed_out,
    two_blankets,
)
from tests.ha_rig import EntrySpec, home_assistant, reauth_flows

STRINGS = (
    Path(__file__).parent.parent
    / "custom_components"
    / "beurer_cosynight"
    / "strings.json"
)


@dataclasses.dataclass(frozen=True)
class Failure:
    """One way a login or the device check can fail, and its error class."""

    name: str
    error_class: str
    side: str  # "token" or "device": which server the failure is on
    arrange: Callable[[FakeBeurerCloud], None]


def _password(error: str | None, description: str | None, status: int = 400):
    return lambda cloud: cloud.reject_password(error, description, status=status)


def _token(reply: Reply):
    return lambda cloud: setattr(cloud, "token_outage", reply)


def _device_list(reply: Reply):
    return lambda cloud: cloud.device_outage.__setitem__("List", reply)


FAILURES: list[Failure] = [
    # An unconfirmed account.
    Failure(
        "unconfirmed",
        "unconfirmed",
        "token",
        _password("invalid_grant", "account not confirmed"),
    ),
    # A locked account.
    Failure("locked", "locked", "token", _password("invalid_grant", "account locked")),
    # An account or app pending deletion.
    Failure(
        "account-deletion",
        "deletion",
        "token",
        _password("invalid_grant", "account is waiting for deletion"),
    ),
    Failure(
        "app-deletion",
        "deletion",
        "token",
        _password("invalid_grant", "app is waiting for deletion"),
    ),
    # Any other invalid_grant: wrong credentials.
    Failure(
        "wrong-password",
        "credentials",
        "token",
        _password("invalid_grant", "invalid_username_or_password"),
    ),
    Failure(
        "invalid-credentials",
        "credentials",
        "token",
        _password("invalid_grant", "invalid credentials"),
    ),
    Failure(
        "unforeseen-description",
        "credentials",
        "token",
        _password("invalid_grant", "synthetic: other"),
    ),
    Failure("no-description", "credentials", "token", _password("invalid_grant", None)),
    # Login works, but the device list is refused or empty.
    Failure(
        "device-list-401",
        "no_device_access",
        "device",
        _device_list(Reply(status=401, text="")),
    ),
    Failure(
        "device-list-403",
        "no_device_access",
        "device",
        _device_list(Reply(status=403, text="")),
    ),
    Failure(
        "device-list-empty",
        "no_device_access",
        "device",
        _device_list(Reply(json={"devices": []})),
    ),
    # Unreachable, timed out or 5xx: cannot connect.
    Failure(
        "token-unreachable", "cannot_connect", "token", _token(connection_refused())
    ),
    Failure("token-timeout", "cannot_connect", "token", _token(timed_out())),
    Failure("token-500", "cannot_connect", "token", _token(server_error(500))),
    Failure("token-503", "cannot_connect", "token", _token(server_error(503))),
    Failure(
        "device-unreachable",
        "cannot_connect",
        "device",
        _device_list(connection_refused()),
    ),
    Failure("device-timeout", "cannot_connect", "device", _device_list(timed_out())),
    Failure("device-502", "cannot_connect", "device", _device_list(server_error(502))),
    # Any other login-server rejection or failure.
    Failure(
        "token-invalid-client",
        "other",
        "token",
        _password("invalid_client", "synthetic: client"),
    ),
    Failure(
        "token-invalid-scope",
        "other",
        "token",
        _password("invalid_scope", "synthetic: scope"),
    ),
    Failure(
        "token-401",
        "other",
        "token",
        _password("invalid_client", "synthetic: 401", status=401),
    ),
    Failure("token-429", "other", "token", _password(None, None, status=429)),
    Failure(
        "token-malformed",
        "other",
        "token",
        lambda cloud: setattr(
            cloud, "password_rejection", Reply(json={"unexpected": True})
        ),
    ),
    Failure(
        "device-list-400",
        "other",
        "device",
        _device_list(Reply(status=400, json={"title": "x"})),
    ),
    Failure(
        "device-list-404",
        "other",
        "device",
        _device_list(Reply(status=404, json={"title": "x"})),
    ),
    Failure(
        "device-list-429", "other", "device", _device_list(Reply(status=429, text=""))
    ),
    Failure(
        "device-list-not-json",
        "other",
        "device",
        _device_list(
            Reply(
                text="<html>synthetic</html>",
                headers={"Content-Type": "text/html; charset=utf-8"},
            )
        ),
    ),
]

REFERENCES: dict[str, Failure] = {}
for _failure in FAILURES:
    REFERENCES.setdefault(_failure.error_class, _failure)

STEPS = ["user", "reauth"]


# ---------------------------------------------------------------------------
# Form driving
# ---------------------------------------------------------------------------


class Forms:
    """Opens and submits the setup or re-auth form in one HA instance."""

    def __init__(self, hass: HomeAssistant, cloud: FakeBeurerCloud, step: str) -> None:
        self.hass = hass
        self.cloud = cloud
        self.step = step
        self.entry: MockConfigEntry | None = None
        if step == "reauth":
            spec = EntrySpec()
            self.entry = MockConfigEntry(
                domain=DOMAIN,
                entry_id=spec.entry_id,
                data=dict(spec.data),
                unique_id=spec.unique_id,
                title=spec.title,
            )
            self.entry.add_to_hass(hass)

    @property
    def step_id(self) -> str:
        return "user" if self.step == "user" else "reauth_confirm"

    async def open(self) -> str:
        if self.entry is None:
            result = await self.hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_USER}
            )
            return result["flow_id"]
        for flow in reauth_flows(self.hass, self.entry):
            self.hass.config_entries.flow.async_abort(flow["flow_id"])
        self.entry.async_start_reauth(self.hass)
        await self.hass.async_block_till_done()
        flows = reauth_flows(self.hass, self.entry)
        assert flows, "no re-auth flow could be started"
        return flows[0]["flow_id"]

    async def submit(
        self, flow_id: str, username: str = EMAIL, password: str = PASSWORD
    ) -> ConfigFlowResult:
        result = await self.hass.config_entries.flow.async_configure(
            flow_id, {"username": username, "password": password}
        )
        await self.hass.async_block_till_done()
        return result

    def close(self, flow_id: str) -> None:
        if any(
            f["flow_id"] == flow_id
            for f in self.hass.config_entries.flow.async_progress()
        ):
            self.hass.config_entries.flow.async_abort(flow_id)

    async def error_for(
        self, failure: Failure
    ) -> tuple[str | None, ConfigFlowResult, str]:
        """Submit once with ``failure`` arranged; return (error key, result, flow id)."""
        self.cloud.heal()
        failure.arrange(self.cloud)
        flow_id = await self.open()
        mark = len(self.cloud.requests)
        result = await self.submit(flow_id)
        sent = self.cloud.requests[mark:]
        host = SSO_HOST if failure.side == "token" else API_HOST
        assert any(r.host == host for r in sent), (
            f"{failure.name}: the submission never reached {host}; {self.cloud.describe()}"
        )
        assert result["type"] is FlowResultType.FORM, f"{failure.name}: {result}"
        assert result["step_id"] == self.step_id
        return (result.get("errors") or {}).get("base"), result, flow_id


def error_messages() -> dict[str, str]:
    return json.loads(STRINGS.read_text())["config"]["error"]


# ---------------------------------------------------------------------------
# Criterion 11
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("step", STEPS)
async def test_each_error_class_has_its_own_error_with_a_message(
    tmp_path, make_cloud, step
):
    """Criterion 11: the seven failure classes show seven distinct errors on
    the form, and each error has a message in strings.json."""
    cloud = make_cloud(blankets=two_blankets())
    keys: dict[str, str | None] = {}
    async with home_assistant(tmp_path, cloud) as hass:
        forms = Forms(hass, cloud, step)
        for error_class, failure in REFERENCES.items():
            key, _result, flow_id = await forms.error_for(failure)
            keys[error_class] = key
            forms.close(flow_id)

    assert len(keys) == 7
    assert None not in keys.values(), keys
    assert len(set(keys.values())) == 7, keys
    messages = error_messages()
    assert [k for k in keys.values() if not messages.get(k)] == [], keys


@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("failure", FAILURES, ids=[f.name for f in FAILURES])
async def test_failure_shows_its_class_error_and_the_form_can_be_resubmitted(
    tmp_path, make_cloud, step, failure
):
    """Criterion 11: a failure shows the same error as its class's reference
    failure; the form can then be resubmitted, and succeeds once the login
    works and the device list returns a blanket."""
    cloud = make_cloud(blankets=two_blankets())
    async with home_assistant(tmp_path, cloud) as hass:
        forms = Forms(hass, cloud, step)
        reference_key, _result, reference_flow = await forms.error_for(
            REFERENCES[failure.error_class]
        )
        forms.close(reference_flow)
        key, _result, flow_id = await forms.error_for(failure)
        cloud.heal()
        final = await forms.submit(flow_id)
        entries = hass.config_entries.async_entries(DOMAIN)
        states = [e.state for e in entries]

    assert key is not None
    assert key == reference_key, (
        f"{failure.name} shows {key!r}, its class shows {reference_key!r}"
    )
    if step == "user":
        assert final["type"] is FlowResultType.CREATE_ENTRY, final
        assert final["data"] == {"username": EMAIL, "password": PASSWORD}
    else:
        assert final["type"] is FlowResultType.ABORT, final
        assert final["reason"] == "reauth_successful"
    assert states == [ConfigEntryState.LOADED], states


@pytest.mark.parametrize("step", STEPS)
async def test_empty_device_list_never_lets_the_form_succeed(
    tmp_path, make_cloud, step
):
    """Criterion 11: only a device list with at least one blanket lets the
    form succeed; an empty one leaves no new entry and keeps the form."""
    cloud = make_cloud(blankets=[])
    async with home_assistant(tmp_path, cloud) as hass:
        forms = Forms(hass, cloud, step)
        flow_id = await forms.open()
        result = await forms.submit(flow_id)
        entries = hass.config_entries.async_entries(DOMAIN)
        data = [dict(e.data) for e in entries]

    assert cloud.device_requests("List"), cloud.describe()
    assert result["type"] is FlowResultType.FORM, result
    assert result["errors"].get("base"), result
    expected = [] if step == "user" else [EntrySpec().data]
    assert data == expected


async def test_reauth_with_a_different_account_aborts(tmp_path, make_cloud):
    """Criterion 11 (reading): a re-auth submitted with a different email
    that logs in aborts with unique_id_mismatch."""
    cloud = make_cloud(blankets=two_blankets(), email="other@example.invalid")
    async with home_assistant(tmp_path, cloud) as hass:
        forms = Forms(hass, cloud, "reauth")
        flow_id = await forms.open()
        result = await forms.submit(flow_id, username="other@example.invalid")

    assert cloud.password_grants, cloud.describe()
    assert result["type"] is FlowResultType.ABORT, result
    assert result["reason"] == "unique_id_mismatch"
