"""Tests for optimistic state persistence, reconciliation, and refresh debouncing."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.humidifier import HumidifierAction
from homeassistant.const import Platform
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wellbeing import (
    WellbeingDataUpdateCoordinator,
    api as wellbeing_api,
)
from custom_components.wellbeing.api import (
    OPTIMISTIC_TTL,
    Appliance,
    Appliances,
    WellbeingApiClient,
    WorkMode,
)
from custom_components.wellbeing.const import DOMAIN


class FakeMujuAppliance:
    """Fake pyelectroluxgroup Appliance for Pure 500 (Muju)."""

    name = "Pure 500"
    type = "Muju"
    brand = "Electrolux"
    serial_number = "sn_muju"
    device_type = "AIR_PURIFIER"
    initial_data = {"applianceType": "Muju"}
    capabilities_data = {
        "Workmode": {
            "access": "readwrite",
            "type": "string",
            "values": {"Auto": {}, "Manual": {}, "Quiet": {}, "PowerOff": {}},
        },
        "Fanspeed": {"access": "readwrite", "min": 1, "max": 3},
        "LouverSwing": {
            "access": "readwrite",
            "type": "string",
            "values": {"off": {}, "swing": {}, "front": {}},
        },
    }

    def __init__(self, appliance_id="pnc_muju"):
        self.id = appliance_id
        self.cloud_reported = {
            "Workmode": "Auto",
            "Fanspeed": 1,
            "LouverSwing": "off",
            "PM2_5": 4,
            "VmNo_NIU": "VM213_A_04.43.06_MUJU",
        }
        self.block_update = False
        self.update_started = asyncio.Event()
        self.continue_update = asyncio.Event()
        self.send_command = AsyncMock(return_value={})
        self.state_data = {
            "status": "enabled",
            "connectionState": "Connected",
            "properties": {"reported": dict(self.cloud_reported)},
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
            "properties": {"reported": dict(self.cloud_reported)},
        }


def _muju_client() -> tuple[FakeMujuAppliance, WellbeingApiClient]:
    api_appliance = FakeMujuAppliance()
    hub = SimpleNamespace(async_get_appliances=AsyncMock(return_value=[api_appliance]))
    return api_appliance, WellbeingApiClient(hub)


@pytest.mark.asyncio
async def test_pure500_optimistic_mode_survives_stale_poll_and_clears_on_stream(
    monkeypatch,
):
    """Issue #274: 15 s stale poll and stream noise must not revert optimistic mode."""
    now = 1000.0
    monkeypatch.setattr(wellbeing_api, "monotonic", lambda: now)

    api_app, client = _muju_client()
    appliances = await client.async_get_appliances()
    muju = appliances.get_appliance(api_app.id)
    assert muju.mode == WorkMode.AUTO

    # User commands PowerOff at t=0
    muju.set_mode(WorkMode.OFF)
    assert muju.mode == WorkMode.OFF

    # t=15 s: scheduled refresh returns stale cloud state ("Auto")
    now = 1015.0
    appliances = await client.async_get_appliances()
    muju = appliances.get_appliance(api_app.id)
    assert muju.mode == WorkMode.OFF

    # t=30 s: unrelated live stream property arrives while Workmode is still stale
    now = 1030.0
    assert client.update_appliance_state(appliances, api_app.id, "PM2_5", 7)
    assert muju.mode == WorkMode.OFF

    # t=80 s: live stream finally delivers Workmode = PowerOff -> confirmed & cleared
    now = 1080.0
    assert client.update_appliance_state(appliances, api_app.id, "Workmode", "PowerOff")
    assert muju.mode == WorkMode.OFF
    assert muju._optimistic_mode is None


@pytest.mark.asyncio
async def test_concurrent_command_during_inflight_poll_is_preserved(monkeypatch):
    """A command issued while async_update() is awaiting HTTP must survive poll completion."""
    now = 1000.0
    monkeypatch.setattr(wellbeing_api, "monotonic", lambda: now)

    api_app, client = _muju_client()
    appliances = await client.async_get_appliances()
    muju = appliances.get_appliance(api_app.id)

    api_app.block_update = True
    poll_task = asyncio.create_task(client.async_get_appliances())
    await api_app.update_started.wait()

    # Command occurs mid-poll before async_get_appliances instantiates new Appliance
    muju.set_mode(WorkMode.OFF)
    muju.set_optimistic("LouverSwing", "swing")

    api_app.continue_update.set()
    new_appliances = await poll_task
    new_muju = new_appliances.get_appliance(api_app.id)
    assert new_muju.mode == WorkMode.OFF
    assert new_muju.get_entity(Platform.SENSOR, "LouverSwing").state == "swing"


@pytest.mark.asyncio
async def test_third_value_external_change_reconciles_immediately(monkeypatch):
    """If cloud/stream reports neither old nor commanded value, adopt it immediately."""
    now = 1000.0
    monkeypatch.setattr(wellbeing_api, "monotonic", lambda: now)

    api_app, client = _muju_client()
    appliances = await client.async_get_appliances()
    muju = appliances.get_appliance(api_app.id)

    # Mode: Auto -> PowerOff, then external change on device sets Manual
    muju.set_mode(WorkMode.OFF)
    muju.set_optimistic("LouverSwing", "swing")
    muju.set_optimistic("Fanspeed", 3)

    now = 1015.0
    api_app.cloud_reported["Workmode"] = "Manual"
    api_app.cloud_reported["LouverSwing"] = "front"
    api_app.cloud_reported["Fanspeed"] = 2

    appliances = await client.async_get_appliances()
    muju = appliances.get_appliance(api_app.id)
    assert muju.mode == WorkMode.MANUAL
    assert muju._optimistic_mode is None
    assert muju.get_entity(Platform.SENSOR, "LouverSwing").state == "front"
    assert muju.get_entity(Platform.FAN, "Fanspeed").state == 2
    assert muju._optimistic == {}


@pytest.mark.asyncio
async def test_back_to_back_commands_ignore_both_prior_values_but_accept_external(
    monkeypatch,
):
    """Rapid Auto -> PowerOff -> Quiet ignores stale Auto & delayed PowerOff, accepts Manual."""
    now = 1000.0
    monkeypatch.setattr(wellbeing_api, "monotonic", lambda: now)

    api_app, client = _muju_client()
    appliances = await client.async_get_appliances()
    muju = appliances.get_appliance(api_app.id)

    muju.set_mode(WorkMode.OFF)
    now = 1002.0
    muju.set_mode(WorkMode.QUITE)
    assert muju.mode == WorkMode.QUITE

    # Poll still reports original "Auto" -> ignored
    now = 1015.0
    appliances = await client.async_get_appliances()
    muju = appliances.get_appliance(api_app.id)
    assert muju.mode == WorkMode.QUITE

    # Delayed stream delivers intermediate "PowerOff" -> still ignored
    now = 1040.0
    client.update_appliance_state(appliances, api_app.id, "Workmode", "PowerOff")
    assert muju.mode == WorkMode.QUITE

    # External "Manual" -> accepted immediately
    now = 1045.0
    client.update_appliance_state(appliances, api_app.id, "Workmode", "Manual")
    assert muju.mode == WorkMode.MANUAL
    assert muju._optimistic_mode is None

    # Repeat back-to-back and confirm target "Quiet" clears optimistic
    api_app.cloud_reported["Workmode"] = "Auto"
    appliances = await client.async_get_appliances()
    muju = appliances.get_appliance(api_app.id)
    muju.set_mode(WorkMode.OFF)
    muju.set_mode(WorkMode.QUITE)
    client.update_appliance_state(appliances, api_app.id, "Workmode", "Quiet")
    assert muju.mode == WorkMode.QUITE
    assert muju._optimistic_mode is None


@pytest.mark.asyncio
async def test_repeated_identical_set_optimistic_preserves_original_baseline(
    monkeypatch,
):
    """Repeated set_optimistic(attr, value) calls must not overwrite stale baseline."""
    now = 1000.0
    monkeypatch.setattr(wellbeing_api, "monotonic", lambda: now)

    api_app, client = _muju_client()
    appliances = await client.async_get_appliances()
    muju = appliances.get_appliance(api_app.id)

    muju.set_optimistic("LouverSwing", "swing")
    muju.set_optimistic("LouverSwing", "swing")

    # Original baseline "off" is still ignored
    now = 1015.0
    appliances = await client.async_get_appliances()
    assert (
        appliances.get_appliance(api_app.id)
        .get_entity(Platform.SENSOR, "LouverSwing")
        .state
        == "swing"
    )

    # Third value "front" is still accepted
    now = 1020.0
    client.update_appliance_state(appliances, api_app.id, "LouverSwing", "front")
    assert (
        appliances.get_appliance(api_app.id)
        .get_entity(Platform.SENSOR, "LouverSwing")
        .state
        == "front"
    )


@pytest.mark.asyncio
async def test_optimistic_expires_after_120s_ttl(monkeypatch):
    """After OPTIMISTIC_TTL (120 s), stale cloud state takes over."""
    now = 1000.0
    monkeypatch.setattr(wellbeing_api, "monotonic", lambda: now)

    assert OPTIMISTIC_TTL == 120
    api_app, client = _muju_client()
    appliances = await client.async_get_appliances()
    muju = appliances.get_appliance(api_app.id)

    muju.set_mode(WorkMode.OFF)
    muju.set_optimistic("Fanspeed", 3)

    now = 1000.0 + OPTIMISTIC_TTL
    appliances = await client.async_get_appliances()
    assert appliances.get_appliance(api_app.id).mode == WorkMode.OFF
    assert (
        appliances.get_appliance(api_app.id).get_entity(Platform.FAN, "Fanspeed").state
        == 3
    )

    now = 1000.0 + OPTIMISTIC_TTL + 1
    appliances = await client.async_get_appliances()
    muju = appliances.get_appliance(api_app.id)
    assert muju.mode == WorkMode.AUTO
    assert muju.get_entity(Platform.FAN, "Fanspeed").state == 1
    assert muju._optimistic_mode is None
    assert muju._optimistic == {}


@pytest.mark.asyncio
async def test_fan_set_percentage_and_error_handling_and_debounce(hass, monkeypatch):
    """Fan percentage persists across polls, failed commands stay clean, refreshes debounce."""
    now = 1000.0
    monkeypatch.setattr(wellbeing_api, "monotonic", lambda: now)

    api_app = FakeMujuAppliance()
    hub = SimpleNamespace(async_get_appliances=AsyncMock(return_value=[api_app]))

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "api_key": "k",
            "access_token": "a",
            "refresh_token": "r",
        },
        options={"stream": False},
        entry_id="opt_test_entry",
    )
    entry.add_to_hass(hass)

    with patch("custom_components.wellbeing.WellbeingHubAPI", return_value=hub):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][entry.entry_id]

    fan_id = "fan.wellbeing_pure_500_fanspeed"
    assert hass.states.get(fan_id).state == "on"
    assert hass.states.get(fan_id).attributes["preset_mode"] == "Auto"

    # Verify compound command schedules twice while keeping a single pending task.
    scheduled_delays = []
    orig_schedule = coordinator.async_schedule_refresh_later

    def track_schedule(delay):
        scheduled_delays.append(delay)
        orig_schedule(delay)

    monkeypatch.setattr(coordinator, "async_schedule_refresh_later", track_schedule)

    # set_percentage(100) switches Auto -> Manual and sets Fanspeed = 3
    await hass.services.async_call(
        "fan",
        "set_percentage",
        {"entity_id": fan_id, "percentage": 100},
        blocking=True,
    )
    # Compound command triggers async_set_preset_mode + async_set_percentage -> only 1 pending task
    assert len(scheduled_delays) == 2
    assert coordinator._pending_refresh_task is not None
    assert not coordinator._pending_refresh_task.done()

    state = hass.states.get(fan_id)
    assert state.attributes["preset_mode"] == "Manual"
    assert state.attributes["percentage"] == 100

    # Stale 15 s poll must preserve Manual + 100%
    now = 1015.0
    await coordinator.async_refresh()
    state = hass.states.get(fan_id)
    assert state.attributes["preset_mode"] == "Manual"
    assert state.attributes["percentage"] == 100

    # Failed command must NOT stick optimistic state
    api_app.send_command.side_effect = RuntimeError("cloud 500")
    with pytest.raises(RuntimeError, match="cloud 500"):
        await hass.services.async_call(
            "fan",
            "set_preset_mode",
            {"entity_id": fan_id, "preset_mode": "PowerOff"},
            blocking=True,
        )
    assert hass.states.get(fan_id).attributes["preset_mode"] == "Manual"

    with pytest.raises(RuntimeError, match="cloud 500"):
        await hass.services.async_call(
            "fan",
            "turn_off",
            {"entity_id": fan_id},
            blocking=True,
        )
    assert hass.states.get(fan_id).attributes["preset_mode"] == "Manual"

    with pytest.raises(RuntimeError, match="cloud 500"):
        await hass.services.async_call(
            "fan",
            "turn_on",
            {"entity_id": fan_id, "preset_mode": "Auto"},
            blocking=True,
        )
    assert hass.states.get(fan_id).attributes["preset_mode"] == "Manual"

    with pytest.raises(RuntimeError, match="cloud 500"):
        await hass.services.async_call(
            "fan",
            "set_percentage",
            {"entity_id": fan_id, "percentage": 33},
            blocking=True,
        )
    assert hass.states.get(fan_id).attributes["percentage"] == 100

    # Restore command success and verify percentage == 0 turns off and clears Fanspeed
    api_app.send_command.side_effect = None
    await hass.services.async_call(
        "fan",
        "set_percentage",
        {"entity_id": fan_id, "percentage": 0},
        blocking=True,
    )
    state = hass.states.get(fan_id)
    assert state.state == "off"
    assert state.attributes["preset_mode"] == "PowerOff"
    assert (
        "Fanspeed"
        not in coordinator.data["appliances"].get_appliance(api_app.id)._optimistic
    )

    # Partial failure in turn_on from PowerOff (Workmode succeeds, Fanspeed fails):
    # mode transitions to Manual, speed is not set optimistically, refresh still scheduled
    scheduled_delays.clear()
    api_app.send_command.side_effect = [{}, RuntimeError("speed rejected")]
    with pytest.raises(RuntimeError, match="speed rejected"):
        await hass.services.async_call(
            "fan",
            "turn_on",
            {"entity_id": fan_id, "percentage": 33},
            blocking=True,
        )
    assert hass.states.get(fan_id).attributes["preset_mode"] == "Manual"
    assert (
        "Fanspeed"
        not in coordinator.data["appliances"].get_appliance(api_app.id)._optimistic
    )
    assert len(scheduled_delays) == 1

    # Clean unload cancels pending refresh task
    pending = coordinator._pending_refresh_task
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert pending.cancelled() or pending.done()


@pytest.mark.asyncio
async def test_coordinator_schedule_refresh_debounces_execution(hass):
    """Multiple rapid async_schedule_refresh_later calls execute only one refresh."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="debounce_entry")
    entry.add_to_hass(hass)
    client = SimpleNamespace(
        async_get_appliances=AsyncMock(return_value=Appliances({}))
    )
    coordinator = WellbeingDataUpdateCoordinator(
        hass, client, timedelta(seconds=60), entry
    )
    coordinator.async_request_refresh = AsyncMock()

    coordinator.async_schedule_refresh_later(0.05)
    first_task = coordinator._pending_refresh_task
    coordinator.async_schedule_refresh_later(0.05)
    second_task = coordinator._pending_refresh_task

    assert first_task is not second_task
    await asyncio.sleep(0.08)
    await hass.async_block_till_done()

    assert first_task.cancelled()
    coordinator.async_request_refresh.assert_awaited_once()
    assert coordinator._pending_refresh_task is None


@pytest.mark.asyncio
async def test_humidifier_turn_on_from_off_sets_optimistic_mode(hass):
    """Humidifier turn_on from OFF sets optimistic appliance mode so action isn't off."""
    from tests.test_fuji import FUJI_STATE, HUMIDIFIER_CAPABILITIES

    off_state = {**FUJI_STATE, "applianceState": "off", "Humidification": False}
    app = Appliance("Fuji Humid", "pnc_humid", "Fuji")
    app.brand = "Electrolux"
    app.serialNumber = "sn_h"
    app.device = "MULTI_AIR_PURIFIER"
    app.setup(off_state, HUMIDIFIER_CAPABILITIES)

    mock_api_app = AsyncMock()
    mock_api_app.id = "pnc_humid"
    mock_api_app.type = "Fuji"
    mock_api_app.brand = "Electrolux"
    mock_api_app.serial_number = "sn_h"
    mock_api_app.device_type = "MULTI_AIR_PURIFIER"
    mock_api_app.state = dict(off_state)
    mock_api_app.capabilities_data = dict(HUMIDIFIER_CAPABILITIES)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"api_key": "k", "access_token": "a", "refresh_token": "r"},
        options={"stream": False},
        entry_id="humid_opt_entry",
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.wellbeing.WellbeingHubAPI", return_value=AsyncMock()),
        patch(
            "custom_components.wellbeing.WellbeingApiClient.async_get_appliances",
            return_value=Appliances({"pnc_humid": app}),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator.api._api_appliances = {"pnc_humid": mock_api_app}

        humid_id = "humidifier.wellbeing_fuji_humid_humidification"
        assert hass.states.get(humid_id).attributes["action"] == HumidifierAction.OFF

        await hass.services.async_call(
            "humidifier", "turn_on", {"entity_id": humid_id}, blocking=True
        )
        state = hass.states.get(humid_id)
        assert state.state == "on"
        assert state.attributes["action"] == HumidifierAction.HUMIDIFYING

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_coordinator_followup_refresh_polls_until_optimistic_confirmed(hass):
    """Follow-up polls run while optimistic state is pending and stop once confirmed."""
    from custom_components.wellbeing import CONFIRMATION_FOLLOWUP_DELAYS

    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="followup_entry")
    entry.add_to_hass(hass)
    app = Appliance("Well A7", "pnc_a7", "WELLA7")
    app.setup({"Workmode": "Manual", "Fanspeed": 1}, {})
    appliances = Appliances({"pnc_a7": app})
    client = SimpleNamespace(async_get_appliances=AsyncMock(return_value=appliances))
    coordinator = WellbeingDataUpdateCoordinator(
        hass, client, timedelta(seconds=300), entry
    )
    coordinator.data = {"appliances": appliances}

    # Case 1: initial refresh leaves optimistic pending -> first follow-up confirms -> stop.
    app.set_optimistic("Fanspeed", 4)
    refresh_calls = 0

    async def refresh_confirms_on_second():
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls == 2:
            app.setup({"Workmode": "Manual", "Fanspeed": 4}, {})

    coordinator.async_request_refresh = AsyncMock(
        side_effect=refresh_confirms_on_second
    )
    with patch("custom_components.wellbeing.asyncio.sleep") as sleep:
        coordinator.async_schedule_refresh_later(15)
        if coordinator._pending_refresh_task is not None:
            await coordinator._pending_refresh_task

    assert refresh_calls == 2
    assert [c.args[0] for c in sleep.await_args_list] == [
        15,
        CONFIRMATION_FOLLOWUP_DELAYS[0],
    ]
    assert coordinator._pending_refresh_task is None

    # Case 2: initial refresh confirms immediately -> 0 follow-up polls.
    app.set_optimistic("Fanspeed", 3)
    refresh_calls = 0

    async def refresh_confirms_immediately():
        nonlocal refresh_calls
        refresh_calls += 1
        app.setup({"Workmode": "Manual", "Fanspeed": 3}, {})

    coordinator.async_request_refresh = AsyncMock(
        side_effect=refresh_confirms_immediately
    )
    with patch("custom_components.wellbeing.asyncio.sleep") as sleep:
        coordinator.async_schedule_refresh_later(15)
        if coordinator._pending_refresh_task is not None:
            await coordinator._pending_refresh_task

    assert refresh_calls == 1
    assert [c.args[0] for c in sleep.await_args_list] == [15]

    # Case 3: SSE confirms during follow-up sleep -> breaks without polling.
    app.set_optimistic("Fanspeed", 2)
    refresh_calls = 0

    async def refresh_stale():
        nonlocal refresh_calls
        refresh_calls += 1

    def sse_confirms_during_sleep(delay):
        if delay == CONFIRMATION_FOLLOWUP_DELAYS[0]:
            app.setup({"Workmode": "Manual", "Fanspeed": 2}, {})

    coordinator.async_request_refresh = AsyncMock(side_effect=refresh_stale)
    with patch(
        "custom_components.wellbeing.asyncio.sleep",
        side_effect=sse_confirms_during_sleep,
    ) as sleep:
        coordinator.async_schedule_refresh_later(15)
        if coordinator._pending_refresh_task is not None:
            await coordinator._pending_refresh_task

    assert refresh_calls == 1
    assert [c.args[0] for c in sleep.await_args_list] == [
        15,
        CONFIRMATION_FOLLOWUP_DELAYS[0],
    ]
