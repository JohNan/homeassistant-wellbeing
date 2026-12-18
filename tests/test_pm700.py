"""Tests for Pure Multi 700 fan speed changes."""

from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from homeassistant.const import Platform
from homeassistant.exceptions import HomeAssistantError
from pyelectroluxgroup.appliance import Appliance as ApiAppliance

from custom_components.wellbeing.api import (
    Appliance,
    Appliances,
    Model,
    WellbeingApiClient,
    WorkMode,
)
from custom_components.wellbeing.fan import WellbeingFan


def _fan(hass, mode="Auto", model=Model.PM700):
    api_app = ApiAppliance({"applianceId": "pnc_fan"}, AsyncMock())
    api_app.state_data = {"properties": {"reported": {"Workmode": mode, "Fanspeed": 1}}}
    api_app.async_update = AsyncMock()
    api_app.send_command = AsyncMock()
    client = WellbeingApiClient(AsyncMock())
    client._api_appliances[api_app.id] = api_app

    app = Appliance("Purifier", api_app.id, model)
    app.setup(api_app.state, {})
    appliances = Appliances({api_app.id: app})
    coordinator = MagicMock(api=client, data={"appliances": appliances})
    fan = WellbeingFan(coordinator, MagicMock(), api_app.id, Platform.FAN, "Fanspeed")
    fan.hass = hass
    return fan, api_app


@pytest.mark.asyncio
async def test_pm700_already_manual(hass):
    fan, api_app = _fan(hass, mode="Manual")

    with patch("custom_components.wellbeing.api.asyncio.sleep") as sleep:
        await fan.async_set_percentage(40)

    sleep.assert_not_awaited()
    api_app.async_update.assert_not_awaited()
    api_app.send_command.assert_awaited_once_with({"Fanspeed": 2})


@pytest.mark.asyncio
async def test_pm700_livestream_confirms_manual_during_sleep(hass):
    fan, api_app = _fan(hass)

    def confirm_manual(delay):
        api_app.send_command.assert_awaited_once_with({"Workmode": "Manual"})
        fan.api.update_appliance_state(
            fan.coordinator.data["appliances"], api_app.id, "Workmode", "Manual"
        )

    with patch(
        "custom_components.wellbeing.api.asyncio.sleep", side_effect=confirm_manual
    ):
        await fan.async_set_percentage(40)

    api_app.async_update.assert_not_awaited()
    assert api_app.send_command.await_args_list == [
        call({"Workmode": "Manual"}),
        call({"Fanspeed": 2}),
    ]


@pytest.mark.asyncio
async def test_pm700_turn_on_shows_manual_before_waiting(hass):
    fan, api_app = _fan(hass, mode="PowerOff")

    def check_mode(delay):
        fan.coordinator.async_update_listeners.assert_called_once()
        assert fan.preset_mode == WorkMode.MANUAL

    def poll():
        api_app.send_command.assert_awaited_once_with({"Workmode": "Manual"})
        fan.api.update_appliance_state(
            fan.coordinator.data["appliances"], api_app.id, "PM2_5", 7
        )
        api_app.state_data = {
            "properties": {"reported": {"Workmode": "Manual", "PM2_5": 4}}
        }

    api_app.async_update.side_effect = poll
    with patch("custom_components.wellbeing.api.asyncio.sleep", side_effect=check_mode):
        await fan.async_turn_on(percentage=40)

    api_app.async_update.assert_awaited_once()
    assert api_app.state["PM2_5"] == 7
    api_app.send_command.assert_awaited_with({"Fanspeed": 2})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported", "event", "confirmed"),
    [("Auto", "Manual", True), ("Manual", "Auto", False)],
)
async def test_pm700_livestream_during_poll(hass, reported, event, confirmed):
    fan, api_app = _fan(hass)

    def poll():
        fan.api.update_appliance_state(
            fan.coordinator.data["appliances"], api_app.id, "Workmode", event
        )
        api_app.state_data = {"properties": {"reported": {"Workmode": reported}}}

    api_app.async_update.side_effect = poll
    with patch("custom_components.wellbeing.api.asyncio.sleep"):
        result = await fan.api.wait_for_work_mode(api_app.id, WorkMode.MANUAL, (1,))

    assert result is confirmed
    assert api_app.state["Workmode"] == event


@pytest.mark.asyncio
async def test_pm700_missing_reported_state(hass):
    fan, api_app = _fan(hass)
    api_app.state_data = {}

    def poll():
        api_app.state_data = {"properties": {"reported": {"Workmode": "Manual"}}}

    api_app.async_update.side_effect = poll
    with patch("custom_components.wellbeing.api.asyncio.sleep"):
        await fan.async_set_percentage(40)

    api_app.send_command.assert_awaited_with({"Fanspeed": 2})


@pytest.mark.asyncio
async def test_pm700_timeout_skips_fan_speed(hass):
    fan, api_app = _fan(hass)

    with patch("custom_components.wellbeing.api.asyncio.sleep") as sleep:
        with pytest.raises(HomeAssistantError, match="did not confirm Manual mode"):
            await fan.async_set_percentage(40)

    assert sleep.await_args_list == [call(4), call(5), call(6), call(7)]
    assert api_app.async_update.await_count == 4
    api_app.send_command.assert_awaited_once_with({"Workmode": "Manual"})


@pytest.mark.asyncio
async def test_other_fans_do_not_wait_for_manual(hass):
    fan, api_app = _fan(hass, model=Model.WELLA5)

    with patch.object(fan.api, "wait_for_work_mode") as wait:
        await fan.async_set_percentage(40)

    wait.assert_not_awaited()
    assert api_app.send_command.await_args_list == [
        call({"Workmode": "Manual"}),
        call({"Fanspeed": 2}),
    ]
