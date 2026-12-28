"""Real Home Assistant instances for the integration, on a fake Beurer cloud.

Each instance is a test Home Assistant (``async_test_home_assistant``)
whose config directory is the test's ``tmp_path``, so every file the
integration or HA's ``Store`` writes stays there and survives a simulated
restart: the next instance opens the same directory, and the config entry
is re-created with the data and options the previous instance ended with.
Every ``async_get_clientsession`` session is a ``FakeBeurerCloud`` session.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from homeassistant import loader
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import EVENT_HOMEASSISTANT_CLOSE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import frame
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_test_home_assistant,
)

from custom_components.beurer_cosynight.const import DOMAIN
from tests.fake_beurer_cloud import EMAIL, PASSWORD, FakeBeurerCloud

ENTITY_KEYS: tuple[tuple[str, str], ...] = (
    ("sensor", "remaining_time"),
    ("button", "stop"),
    ("select", "body_zone"),
    ("select", "feet_zone"),
    ("number", "timer"),
)
"""(platform, unique-ID suffix) of every entity a blanket has in 2.x."""


def unique_id(device_id: str, key: str) -> str:
    """The 2.x entity unique ID, ``beurer_cosynight_<device id>_<key>``."""
    return f"beurer_cosynight_{device_id}_{key}"


@dataclasses.dataclass
class EntrySpec:
    """The config entry as it is persisted between restarts."""

    entry_id: str = "synthentry01"
    data: dict[str, Any] = dataclasses.field(
        default_factory=lambda: {"username": EMAIL, "password": PASSWORD}
    )
    options: dict[str, Any] = dataclasses.field(default_factory=dict)
    unique_id: str = EMAIL
    title: str = f"Beurer CosyNight ({EMAIL})"
    pref_disable_polling: bool = False

    def remember(self, entry: ConfigEntry) -> None:
        self.data = dict(entry.data)
        self.options = dict(entry.options)


@asynccontextmanager
async def home_assistant(
    config_dir: Path, cloud: FakeBeurerCloud
) -> AsyncIterator[HomeAssistant]:
    """A running test Home Assistant whose HTTP sessions reach ``cloud``."""

    def create_session(hass: HomeAssistant, *_args: Any, **_kwargs: Any):
        session = cloud.session()

        async def close_session(_event: Any) -> None:
            await session.close()

        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_CLOSE, close_session)
        return session

    with mock.patch(
        "homeassistant.helpers.aiohttp_client._async_create_clientsession",
        side_effect=create_session,
    ):
        async with async_test_home_assistant(config_dir=str(config_dir)) as hass:
            frame.async_setup(hass)  # as the ``hass`` fixture does
            hass.data.pop(loader.DATA_CUSTOM_COMPONENTS)
            assert await async_setup_component(hass, "homeassistant", {})
            try:
                yield hass
            finally:
                for entry in hass.config_entries.async_entries(DOMAIN):
                    if entry.state in (
                        ConfigEntryState.LOADED,
                        ConfigEntryState.SETUP_RETRY,
                    ):
                        await hass.config_entries.async_unload(entry.entry_id)
                await hass.async_block_till_done()
                await hass.async_stop(force=True)


async def set_up_entry(
    hass: HomeAssistant,
    spec: EntrySpec,
    seed: Callable[[HomeAssistant, ConfigEntry], None] | None = None,
) -> ConfigEntry:
    """Add the persisted entry to ``hass`` and set it up as HA start does."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id=spec.entry_id,
        data=dict(spec.data),
        options=dict(spec.options),
        unique_id=spec.unique_id,
        title=spec.title,
        pref_disable_polling=spec.pref_disable_polling,
    )
    entry.add_to_hass(hass)
    if seed is not None:
        seed(hass, entry)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@asynccontextmanager
async def running_entry(
    config_dir: Path,
    cloud: FakeBeurerCloud,
    spec: EntrySpec,
    seed: Callable[[HomeAssistant, ConfigEntry], None] | None = None,
) -> AsyncIterator[tuple[HomeAssistant, ConfigEntry]]:
    """One Home Assistant run with the entry set up; ends in a stop."""
    async with home_assistant(config_dir, cloud) as hass:
        entry = await set_up_entry(hass, spec, seed)
        try:
            yield hass, entry
        finally:
            spec.remember(entry)


def reauth_flows(hass: HomeAssistant, entry: ConfigEntry) -> list[ConfigFlowResult]:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"].get("source") == SOURCE_REAUTH
        and flow["context"].get("entry_id") == entry.entry_id
    ]


async def advance(hass: HomeAssistant, freezer: Any, seconds: float) -> None:
    """Move the frozen clock and run what came due, as HA's scheduler would."""
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    # Coordinator polls run as background tasks; wait for them too.
    await hass.async_block_till_done(wait_background_tasks=True)


def entity_id(
    hass: HomeAssistant, platform: str, device_id: str, key: str
) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, unique_id(device_id, key)
    )


def ha_device_id(hass: HomeAssistant, device_id: str) -> str:
    devices = dr.async_get(hass).async_get_devices(identifiers={(DOMAIN, device_id)})
    assert len(devices) == 1, f"{len(devices)} HA devices for blanket {device_id}"
    return devices[0].id


async def refresh_entity(hass: HomeAssistant, entity: str) -> None:
    """Ask HA to update an entity now (``homeassistant.update_entity``)."""
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": entity}, blocking=True
    )
    await hass.async_block_till_done()


async def quickstart(
    hass: HomeAssistant, device_id: str, *, body: int, feet: int, timer: int = 30
) -> HomeAssistantError | None:
    """Call ``beurer_cosynight.quickstart``; return the error it raised, if any."""
    try:
        await hass.services.async_call(
            DOMAIN,
            "quickstart",
            {
                "device_id": ha_device_id(hass, device_id),
                "body": body,
                "feet": feet,
                "timer": timer,
            },
            blocking=True,
        )
    except HomeAssistantError as err:
        return err
    finally:
        with suppress(Exception):
            await hass.async_block_till_done(wait_background_tasks=True)
    return None


def log_lines(caplog: Any, *, min_level: int = logging.INFO) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= min_level]
