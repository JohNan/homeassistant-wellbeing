"""Tests for polling with livestream enabled."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wellbeing import WellbeingDataUpdateCoordinator
from custom_components.wellbeing.api import Appliances, WellbeingApiClient
from custom_components.wellbeing.const import DOMAIN


class FakeAppliance:
    name = "Pure A9"
    type = "PUREA9"
    brand = "Electrolux"
    serial_number = "serial-number"
    device_type = "AIR_PURIFIER"
    initial_data = {"applianceType": type}
    capabilities_data = {"Fanspeed": {"access": "readwrite", "min": 1, "max": 9}}

    def __init__(self, appliance_id="appliance-id"):
        self.id = appliance_id
        self.next_speed = 2
        self.block_update = False
        self.update_started = asyncio.Event()
        self.continue_update = asyncio.Event()
        self.state_data = {
            "status": "enabled",
            "connectionState": "Connected",
            "properties": {"reported": {}},
        }

    @property
    def state(self):
        return self.state_data["properties"]["reported"]

    async def async_update(self):
        if self.block_update:
            self.update_started.set()
            await self.continue_update.wait()
        self.state_data = {
            "status": "enabled",
            "connectionState": "Connected",
            "properties": {
                "reported": {
                    "Workmode": "Manual",
                    "Fanspeed": self.next_speed,
                }
            },
        }


@pytest.mark.asyncio
async def test_polling_does_not_prefetch_livestream_configuration():
    appliance = FakeAppliance()
    hub = SimpleNamespace(
        async_get_appliances=AsyncMock(return_value=[appliance]),
        async_get_livestream_configurations=AsyncMock(),
    )
    client = WellbeingApiClient(hub)

    await client.async_get_appliances()

    hub.async_get_livestream_configurations.assert_not_awaited()


@pytest.mark.asyncio
async def test_polling_replaces_intermediate_livestream_value():
    appliance = FakeAppliance()
    hub = SimpleNamespace(async_get_appliances=AsyncMock(return_value=[appliance]))
    client = WellbeingApiClient(hub)

    appliances = await client.async_get_appliances()
    client.update_appliance_state(appliances, appliance.id, "Fanspeed", 8)
    assert (
        appliances.get_appliance(appliance.id)
        .get_entity(Platform.FAN, "Fanspeed")
        .state
        == 8
    )

    appliance.next_speed = 3
    appliances = await client.async_get_appliances()

    assert (
        appliances.get_appliance(appliance.id)
        .get_entity(Platform.FAN, "Fanspeed")
        .state
        == 3
    )


@pytest.mark.asyncio
async def test_livestream_update_during_poll_is_preserved():
    appliance = FakeAppliance()
    hub = SimpleNamespace(async_get_appliances=AsyncMock(return_value=[appliance]))
    client = WellbeingApiClient(hub)
    appliances = await client.async_get_appliances()

    appliance.next_speed = 3
    appliance.block_update = True
    polling = asyncio.create_task(client.async_get_appliances())
    await appliance.update_started.wait()

    client.update_appliance_state(appliances, appliance.id, "Fanspeed", 8)
    appliance.continue_update.set()
    appliances = await polling

    assert (
        appliances.get_appliance(appliance.id)
        .get_entity(Platform.FAN, "Fanspeed")
        .state
        == 8
    )


@pytest.mark.asyncio
async def test_connection_event_during_poll_is_preserved():
    appliance = FakeAppliance()
    hub = SimpleNamespace(async_get_appliances=AsyncMock(return_value=[appliance]))
    client = WellbeingApiClient(hub)
    appliances = await client.async_get_appliances()

    appliance.block_update = True
    polling = asyncio.create_task(client.async_get_appliances())
    await appliance.update_started.wait()

    client.update_appliance_state(
        appliances, appliance.id, "connectionState", "Disconnected"
    )
    appliance.continue_update.set()
    appliances = await polling

    assert (
        appliances.get_appliance(appliance.id)
        .get_entity(Platform.BINARY_SENSOR, "connectionState")
        .state
        is False
    )


@pytest.mark.asyncio
async def test_event_for_polled_appliance_survives_other_appliance_poll():
    first = FakeAppliance("first-id")
    second = FakeAppliance("second-id")
    hub = SimpleNamespace(async_get_appliances=AsyncMock(return_value=[first, second]))
    client = WellbeingApiClient(hub)
    appliances = await client.async_get_appliances()

    first.next_speed = 3
    second.block_update = True
    polling = asyncio.create_task(client.async_get_appliances())
    await second.update_started.wait()

    client.update_appliance_state(appliances, first.id, "Fanspeed", 8)
    second.continue_update.set()
    appliances = await polling

    assert (
        appliances.get_appliance(first.id).get_entity(Platform.FAN, "Fanspeed").state
        == 8
    )


@pytest.mark.asyncio
async def test_poll_supersedes_event_received_before_appliance_request():
    first = FakeAppliance("first-id")
    second = FakeAppliance("second-id")
    hub = SimpleNamespace(async_get_appliances=AsyncMock(return_value=[first, second]))
    client = WellbeingApiClient(hub)
    appliances = await client.async_get_appliances()

    first.block_update = True
    first.continue_update.clear()
    second.next_speed = 3
    polling = asyncio.create_task(client.async_get_appliances())
    await first.update_started.wait()

    client.update_appliance_state(appliances, second.id, "Fanspeed", 8)
    first.continue_update.set()
    appliances = await polling

    assert (
        appliances.get_appliance(second.id).get_entity(Platform.FAN, "Fanspeed").state
        == 3
    )


@pytest.mark.asyncio
async def test_setup_stream_dynamic_polling_interval(hass):
    """Test stream setup starts at base interval and scales dynamically."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "api_key": "test_api_key",
            "access_token": "test_access_token",
            "refresh_token": "test_refresh_token",
        },
        options={
            "stream": True,
            "scan_interval": 60,
        },
        entry_id="stream_dynamic_entry_id",
    )
    entry.add_to_hass(hass)

    allow_connect = asyncio.Event()
    connected = asyncio.Event()
    allow_disconnect = asyncio.Event()
    disconnected = asyncio.Event()
    allow_exit = asyncio.Event()

    async def fake_watch_appliances(*, on_state_change=None):
        await allow_connect.wait()
        if on_state_change is not None:
            on_state_change(True)
        connected.set()
        await allow_disconnect.wait()
        if on_state_change is not None:
            on_state_change(False)
        disconnected.set()
        await allow_exit.wait()
        if False:
            yield {}

    with (
        patch("custom_components.wellbeing.WellbeingHubAPI") as mock_hub_class,
        patch(
            "custom_components.wellbeing.WellbeingApiClient.async_get_appliances"
        ) as mock_get_appliances,
    ):
        mock_hub = AsyncMock()
        mock_hub.watch_appliances = Mock(side_effect=fake_watch_appliances)
        mock_hub_class.return_value = mock_hub
        mock_get_appliances.return_value = Appliances(appliances={})

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = hass.data[DOMAIN][entry.entry_id]
        assert coordinator.update_interval == timedelta(seconds=60)
        assert coordinator._stream_update_interval == timedelta(seconds=300)

        unsub = coordinator.async_add_listener(lambda: None)
        assert coordinator._unsub_refresh is not None

        with patch.object(
            coordinator, "_schedule_refresh", wraps=coordinator._schedule_refresh
        ) as schedule_refresh:
            allow_connect.set()
            await asyncio.wait_for(connected.wait(), timeout=2)
            assert coordinator.update_interval == timedelta(seconds=300)
            schedule_refresh.assert_not_called()

            allow_disconnect.set()
            await asyncio.wait_for(disconnected.wait(), timeout=2)
            assert coordinator.update_interval == timedelta(seconds=60)
            schedule_refresh.assert_called_once()

        unsub()
        allow_exit.set()
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_error", [None, RuntimeError("stream lost")])
async def test_listen_for_changes_restores_interval_on_exit_or_error(
    hass, stream_error
):
    """Test _listen_for_changes restores base interval when stream exits or errors."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "api_key": "test_api_key",
            "access_token": "test_access_token",
            "refresh_token": "test_refresh_token",
        },
        options={"stream": True, "scan_interval": 60},
    )
    entry.add_to_hass(hass)

    async def fake_watch_appliances(*, on_state_change=None):
        if on_state_change is not None:
            on_state_change(True)
        assert coordinator.update_interval == timedelta(seconds=300)
        if stream_error is not None:
            raise stream_error
        if False:
            yield {}

    hub = SimpleNamespace(
        watch_appliances=Mock(side_effect=fake_watch_appliances),
    )
    client = WellbeingApiClient(hub)
    coordinator = WellbeingDataUpdateCoordinator(
        hass,
        client,
        timedelta(seconds=60),
        entry,
        stream_update_interval=timedelta(seconds=300),
    )
    unsub = coordinator.async_add_listener(lambda: None)
    assert coordinator._unsub_refresh is not None

    with patch.object(
        coordinator, "_schedule_refresh", wraps=coordinator._schedule_refresh
    ) as schedule_refresh:
        if stream_error is not None:
            with pytest.raises(RuntimeError, match="stream lost"):
                await coordinator._listen_for_changes()
        else:
            await coordinator._listen_for_changes()

        assert coordinator.update_interval == timedelta(seconds=60)
        schedule_refresh.assert_called_once()

    unsub()


@pytest.mark.asyncio
async def test_listen_for_changes_skips_events_when_data_missing(hass):
    """Test _listen_for_changes guards against missing coordinator data."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "api_key": "test_api_key",
            "access_token": "test_access_token",
            "refresh_token": "test_refresh_token",
        },
    )
    entry.add_to_hass(hass)

    async def fake_watch_appliances(*, on_state_change=None):
        yield {"applianceId": "app-1", "property": "Fanspeed", "value": 5}

    hub = SimpleNamespace(watch_appliances=Mock(side_effect=fake_watch_appliances))
    client = WellbeingApiClient(hub)
    client.update_appliance_state = Mock()
    coordinator = WellbeingDataUpdateCoordinator(
        hass,
        client,
        timedelta(seconds=60),
        entry,
        stream_update_interval=timedelta(seconds=300),
    )

    coordinator.data = None
    await coordinator._listen_for_changes()
    client.update_appliance_state.assert_not_called()


@pytest.mark.asyncio
async def test_setup_stream_not_started_when_first_refresh_fails(hass):
    """Test stream background task is not created if initial refresh fails."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "api_key": "test_api_key",
            "access_token": "test_access_token",
            "refresh_token": "test_refresh_token",
        },
        options={"stream": True, "scan_interval": 60},
        entry_id="stream_fail_entry_id",
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.wellbeing.WellbeingHubAPI") as mock_hub_class,
        patch(
            "custom_components.wellbeing.WellbeingApiClient.async_get_appliances"
        ) as mock_get_appliances,
    ):
        mock_hub = AsyncMock()
        mock_hub.watch_appliances = Mock()
        mock_hub_class.return_value = mock_hub
        mock_get_appliances.side_effect = RuntimeError("API unavailable")

        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.SETUP_RETRY
        mock_hub.watch_appliances.assert_not_called()
