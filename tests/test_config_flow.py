"""Tests for the Beurer CosyNight config flow.

The forms run through Home Assistant's flow manager in a real test instance
(``tests.ha_rig``) whose HTTP sessions reach ``FakeBeurerCloud``. The error
class of every login failure is pinned in ``test_config_flow_cloud.py``;
this file covers the forms themselves and what a successful re-auth does to
the entry's stored login state.
"""

from __future__ import annotations

import json
from pathlib import Path

from homeassistant.config_entries import (
    HANDLERS,
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.beurer_cosynight.config_flow import BeurerCosyNightConfigFlow
from custom_components.beurer_cosynight.const import DOMAIN
from tests.fake_beurer_cloud import EMAIL, PASSWORD, FakeBeurerCloud, Reply
from tests.ha_rig import EntrySpec, home_assistant, reauth_flows

LOCKED_STATE = {"version": 3, "token": None, "login_rejected": "account_locked"}


def add_entry(hass: HomeAssistant) -> MockConfigEntry:
    spec = EntrySpec()
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id=spec.entry_id,
        data=dict(spec.data),
        unique_id=spec.unique_id,
        title=spec.title,
    )
    entry.add_to_hass(hass)
    return entry


def login_state_path(config_dir: Path, entry_id: str) -> Path:
    return config_dir / ".storage" / f"beurer_cosynight_{entry_id}"


async def open_reauth(hass: HomeAssistant, entry: MockConfigEntry) -> ConfigFlowResult:
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    flows = reauth_flows(hass, entry)
    assert flows, "no re-auth flow could be started"
    return await hass.config_entries.flow.async_configure(flows[0]["flow_id"])


async def submit(
    hass: HomeAssistant, flow_id: str, username: str = EMAIL, password: str = PASSWORD
) -> ConfigFlowResult:
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"username": username, "password": password}
    )
    await hass.async_block_till_done()
    return result


class TestFlowMetadata:
    def test_domain(self):
        assert DOMAIN in HANDLERS

    def test_version(self):
        assert BeurerCosyNightConfigFlow.VERSION == 1

    def test_english_translation_matches_strings(self):
        """Custom integrations read translations/en.json, not strings.json."""
        package = Path(__file__).parent.parent / "custom_components" / DOMAIN
        strings = json.loads((package / "strings.json").read_text())
        english = json.loads((package / "translations" / "en.json").read_text())
        assert english == strings


class TestUserStep:
    async def test_show_form_when_no_input(self, tmp_path, make_cloud):
        cloud = make_cloud()
        async with home_assistant(tmp_path, cloud) as hass:
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_USER}
            )

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"
        assert result["errors"] == {}
        assert cloud.requests == []

    async def test_successful_login_creates_an_entry_titled_with_the_email(
        self, tmp_path, make_cloud
    ):
        cloud = make_cloud()
        async with home_assistant(tmp_path, cloud) as hass:
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_USER}
            )
            result = await submit(hass, result["flow_id"])

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == f"Beurer CosyNight ({EMAIL})"
        assert result["data"] == {"username": EMAIL, "password": PASSWORD}

    async def test_same_account_twice_aborts(self, tmp_path, make_cloud):
        cloud = make_cloud()
        async with home_assistant(tmp_path, cloud) as hass:
            add_entry(hass)
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_USER}
            )
            result = await submit(hass, result["flow_id"])

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "already_configured"

    async def test_unexpected_exception_maps_to_unknown(self, tmp_path, make_cloud):
        cloud: FakeBeurerCloud = make_cloud()
        cloud.token_outage = Reply(exc=RuntimeError("synthetic surprise"))
        async with home_assistant(tmp_path, cloud) as hass:
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_USER}
            )
            result = await submit(hass, result["flow_id"])

        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "unknown"}


class TestReauth:
    async def test_reauth_form_prefills_the_email_and_names_the_entry(
        self, tmp_path, make_cloud
    ):
        cloud = make_cloud()
        async with home_assistant(tmp_path, cloud) as hass:
            result = await open_reauth(hass, add_entry(hass))

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reauth_confirm"
        assert result["errors"] == {}
        assert result["description_placeholders"] == {"name": EntrySpec().title}
        defaults = {
            str(key): key.default()
            for key in result["data_schema"].schema
            if str(key) == "username"
        }
        assert defaults == {"username": EMAIL}

    async def test_successful_reauth_clears_the_remembered_rejection(
        self, tmp_path, make_cloud
    ):
        """The entry sends no password grant while a rejection is stored; a
        successful re-auth clears it, so the reloaded entry logs in."""
        cloud = make_cloud()
        state_file = login_state_path(tmp_path, EntrySpec().entry_id)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(LOCKED_STATE))
        async with home_assistant(tmp_path, cloud) as hass:
            entry = add_entry(hass)
            flow = await open_reauth(hass, entry)
            result = await submit(hass, flow["flow_id"])
            state = entry.state
            stored = json.loads(state_file.read_text())

        assert result["reason"] == "reauth_successful"
        assert state is ConfigEntryState.LOADED, cloud.describe()
        assert stored["login_rejected"] is None
        assert len(cloud.password_grants) == 2, "one for the form, one for setup"

    async def test_reauth_with_a_different_account_keeps_the_stored_state(
        self, tmp_path, make_cloud
    ):
        cloud = make_cloud(email="other@example.invalid")
        state_file = login_state_path(tmp_path, EntrySpec().entry_id)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(LOCKED_STATE))
        async with home_assistant(tmp_path, cloud) as hass:
            entry = add_entry(hass)
            flow = await open_reauth(hass, entry)
            result = await submit(
                hass, flow["flow_id"], username="other@example.invalid"
            )
            data = dict(entry.data)

        assert result["reason"] == "unique_id_mismatch"
        assert json.loads(state_file.read_text()) == LOCKED_STATE
        assert data == EntrySpec().data

    async def test_failed_reauth_keeps_the_stored_state(self, tmp_path, make_cloud):
        cloud = make_cloud()
        cloud.reject_password("invalid_grant", "invalid_username_or_password")
        state_file = login_state_path(tmp_path, EntrySpec().entry_id)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(LOCKED_STATE))
        async with home_assistant(tmp_path, cloud) as hass:
            flow = await open_reauth(hass, add_entry(hass))
            result = await submit(hass, flow["flow_id"])

        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "invalid_auth"}
        assert json.loads(state_file.read_text()) == LOCKED_STATE
