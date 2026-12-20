"""Tests for fan speed changes during Workmode transitions."""

from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from aiohttp import ClientResponseError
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

PROACTIVE_WAIT_MODELS = (Model.PM700, Model.WELLA7, Model.AX7)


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


def _http_error(status: int, message: str = "Not Acceptable") -> ClientResponseError:
    return ClientResponseError(MagicMock(), (), status=status, message=message)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", PROACTIVE_WAIT_MODELS)
async def test_pm700_already_manual(hass, model):
    fan, api_app = _fan(hass, mode="Manual", model=model)

    with patch("custom_components.wellbeing.api.asyncio.sleep") as sleep:
        await fan.async_set_percentage(40)

    sleep.assert_not_awaited()
    api_app.async_update.assert_not_awaited()
    api_app.send_command.assert_awaited_once_with({"Fanspeed": 2})


@pytest.mark.asyncio
@pytest.mark.parametrize("model", PROACTIVE_WAIT_MODELS)
@pytest.mark.parametrize("initial_mode", ["Auto", "PowerOff"])
async def test_pm700_livestream_confirms_manual_during_sleep(hass, model, initial_mode):
    fan, api_app = _fan(hass, mode=initial_mode, model=model)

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
@pytest.mark.parametrize("model", PROACTIVE_WAIT_MODELS)
async def test_pm700_turn_on_shows_manual_before_waiting(hass, model):
    fan, api_app = _fan(hass, mode="PowerOff", model=model)

    def check_mode(delay):
        fan.coordinator.async_update_listeners.assert_called_once()
        assert fan.preset_mode == WorkMode.MANUAL
        assert fan.percentage == 40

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
@pytest.mark.parametrize("model", PROACTIVE_WAIT_MODELS)
async def test_pm700_timeout_skips_fan_speed(hass, model):
    fan, api_app = _fan(hass, model=model)

    with patch("custom_components.wellbeing.api.asyncio.sleep") as sleep:
        with pytest.raises(HomeAssistantError, match="did not confirm Manual mode"):
            await fan.async_set_percentage(40)

    assert sleep.await_args_list == [call(4), call(5), call(6), call(7)]
    assert api_app.async_update.await_count == 4
    api_app.send_command.assert_awaited_once_with({"Workmode": "Manual"})


@pytest.mark.asyncio
async def test_other_fans_do_not_wait_for_manual(hass):
    fan, api_app = _fan(hass, model=Model.WELLA5)

    with patch.object(fan.api, "wait_for_work_mode_with_remaining") as wait:
        await fan.async_set_percentage(40)

    wait.assert_not_awaited()
    assert api_app.send_command.await_args_list == [
        call({"Workmode": "Manual"}),
        call({"Fanspeed": 2}),
    ]


@pytest.mark.asyncio
async def test_other_fan_set_percentage_retries_after_406(hass):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA5)
    api_app.send_command.side_effect = [None, _http_error(406), None]

    def poll():
        api_app.state_data = {"properties": {"reported": {"Workmode": "Manual"}}}

    api_app.async_update.side_effect = poll
    with patch("custom_components.wellbeing.api.asyncio.sleep"):
        await fan.async_set_percentage(40)

    api_app.async_update.assert_awaited_once()
    assert api_app.send_command.await_args_list == [
        call({"Workmode": "Manual"}),
        call({"Fanspeed": 2}),
        call({"Fanspeed": 2}),
    ]


@pytest.mark.asyncio
async def test_other_fan_turn_on_retries_after_406_and_notifies_manual(hass):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.PUREA9)
    api_app.send_command.side_effect = [None, _http_error(406), None]

    def check_mode(delay):
        fan.coordinator.async_update_listeners.assert_called_once()
        assert fan.preset_mode == WorkMode.MANUAL
        assert fan.percentage == 44

    def poll():
        api_app.state_data = {"properties": {"reported": {"Workmode": "Manual"}}}

    api_app.async_update.side_effect = poll
    with patch("custom_components.wellbeing.api.asyncio.sleep", side_effect=check_mode):
        await fan.async_turn_on(percentage=40)

    api_app.async_update.assert_awaited_once()
    assert fan.percentage == 44
    assert api_app.send_command.await_args_list == [
        call({"Workmode": "Manual"}),
        call({"Fanspeed": 4}),
        call({"Fanspeed": 4}),
    ]


@pytest.mark.asyncio
async def test_other_fan_406_with_inflight_livestream_confirmation_retries_immediately(
    hass,
):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA5)

    async def send_command(payload):
        if payload == {"Fanspeed": 2} and api_app.send_command.await_count == 2:
            fan.api.update_appliance_state(
                fan.coordinator.data["appliances"], api_app.id, "Workmode", "Manual"
            )
            raise _http_error(406)

    api_app.send_command.side_effect = send_command
    with patch("custom_components.wellbeing.api.asyncio.sleep") as sleep:
        await fan.async_set_percentage(40)

    sleep.assert_not_awaited()
    api_app.async_update.assert_not_awaited()
    assert api_app.send_command.await_args_list == [
        call({"Workmode": "Manual"}),
        call({"Fanspeed": 2}),
        call({"Fanspeed": 2}),
    ]


@pytest.mark.asyncio
async def test_other_fan_406_timeout_raises_chained_error_without_retry(hass):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA5)
    api_app.send_command.side_effect = [None, _http_error(406)]

    with patch("custom_components.wellbeing.api.asyncio.sleep") as sleep:
        with pytest.raises(
            HomeAssistantError, match="did not confirm Manual mode"
        ) as exc_info:
            await fan.async_set_percentage(40)

    assert isinstance(exc_info.value.__cause__, ClientResponseError)
    assert sleep.await_args_list == [call(4), call(5), call(6), call(7)]
    assert api_app.async_update.await_count == 4
    assert api_app.send_command.await_args_list == [
        call({"Workmode": "Manual"}),
        call({"Fanspeed": 2}),
    ]


@pytest.mark.asyncio
async def test_other_fan_406_when_manual_already_confirmed_reraises(hass):
    fan, api_app = _fan(hass, mode="Manual", model=Model.WELLA5)
    api_app.send_command.side_effect = _http_error(406)

    with patch.object(fan.api, "wait_for_work_mode_with_remaining") as wait:
        with pytest.raises(ClientResponseError) as exc_info:
            await fan.async_set_percentage(40)

    assert exc_info.value.status == 406
    wait.assert_not_awaited()
    api_app.send_command.assert_awaited_once_with({"Fanspeed": 2})


@pytest.mark.asyncio
async def test_other_fan_non_406_error_reraises_without_wait(hass):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA5)
    api_app.send_command.side_effect = [None, _http_error(500, "Server Error")]

    with patch.object(fan.api, "wait_for_work_mode_with_remaining") as wait:
        with pytest.raises(ClientResponseError) as exc_info:
            await fan.async_set_percentage(40)

    assert exc_info.value.status == 500
    wait.assert_not_awaited()
    assert api_app.send_command.await_args_list == [
        call({"Workmode": "Manual"}),
        call({"Fanspeed": 2}),
    ]


@pytest.mark.asyncio
async def test_is_work_mode_confirmed_rejects_appliance_state_off(hass):
    fan, api_app = _fan(hass, mode="Manual", model=Model.FUJI)
    api_app.state_data = {
        "properties": {"reported": {"Workmode": "Manual", "applianceState": "off"}}
    }

    assert fan.api.is_work_mode_confirmed(api_app.id, WorkMode.MANUAL) is False

    def poll():
        api_app.state_data = {
            "properties": {
                "reported": {"Workmode": "Manual", "applianceState": "running"}
            }
        }

    api_app.async_update.side_effect = poll
    with patch("custom_components.wellbeing.api.asyncio.sleep"):
        assert (
            await fan.api.wait_for_work_mode(api_app.id, WorkMode.MANUAL, (1,)) is True
        )
    assert fan.api.is_work_mode_confirmed(api_app.id, WorkMode.MANUAL) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("model", PROACTIVE_WAIT_MODELS)
async def test_rapid_off_then_on_does_not_trust_stale_manual(hass, model):
    fan, api_app = _fan(hass, mode="Manual", model=model)
    await fan.async_turn_off()
    assert fan.api.has_stale_work_mode(api_app.id, WorkMode.MANUAL) is True

    poll_states = [
        {"properties": {"reported": {"Workmode": "PowerOff", "Fanspeed": 0}}},
        {"properties": {"reported": {"Workmode": "Manual", "Fanspeed": 1}}},
    ]

    async def poll():
        api_app.state_data = poll_states.pop(0)

    api_app.async_update.side_effect = poll
    with patch("custom_components.wellbeing.api.asyncio.sleep") as sleep:
        await fan.async_set_percentage(80)

    assert sleep.await_args_list == [call(4), call(5)]
    assert api_app.async_update.await_count == 2
    assert fan.api.has_stale_work_mode(api_app.id, WorkMode.MANUAL) is False
    assert api_app.send_command.await_args_list == [
        call({"Workmode": "PowerOff"}),
        call({"Workmode": "Manual"}),
        call({"Fanspeed": 4}),
    ]


@pytest.mark.asyncio
async def test_rapid_off_then_on_proactive_model_retries_406_within_budget(hass):
    fan, api_app = _fan(hass, mode="Manual", model=Model.WELLA7)
    await fan.async_turn_off()
    api_app.send_command.reset_mock()
    api_app.send_command.side_effect = [None, _http_error(406), None]

    # First poll still returns stale Manual; second poll observes genuine Manual.
    poll_states = [
        {"properties": {"reported": {"Workmode": "Manual", "Fanspeed": 1}}},
        {"properties": {"reported": {"Workmode": "Manual", "Fanspeed": 1}}},
    ]

    async def poll():
        api_app.state_data = poll_states.pop(0)

    api_app.async_update.side_effect = poll
    with patch("custom_components.wellbeing.api.asyncio.sleep") as sleep:
        await fan.async_turn_on(percentage=80)

    assert sleep.await_args_list == [call(4), call(5)]
    assert api_app.async_update.await_count == 2
    assert fan.api.has_stale_work_mode(api_app.id, WorkMode.MANUAL) is False
    assert api_app.send_command.await_args_list == [
        call({"Workmode": "Manual"}),
        call({"Fanspeed": 4}),
        call({"Fanspeed": 4}),
    ]


@pytest.mark.asyncio
async def test_rapid_off_then_on_406_budget_exhausted_raises_chained_error(hass):
    fan, api_app = _fan(hass, mode="Manual", model=Model.WELLA7)
    await fan.async_turn_off()
    api_app.send_command.reset_mock()
    api_app.send_command.side_effect = [
        None,
        _http_error(406),
        _http_error(406),
        _http_error(406),
        _http_error(406),
    ]

    with patch("custom_components.wellbeing.api.asyncio.sleep") as sleep:
        with pytest.raises(
            HomeAssistantError, match="did not confirm Manual mode"
        ) as exc_info:
            await fan.async_turn_on(percentage=80)

    assert isinstance(exc_info.value.__cause__, ClientResponseError)
    assert sleep.await_args_list == [call(4), call(5), call(6), call(7)]
    assert api_app.async_update.await_count == 4


@pytest.mark.asyncio
async def test_rapid_off_then_preset_manual_then_percentage_retries_406(hass):
    fan, api_app = _fan(hass, mode="Manual", model=Model.WELLA7)
    await fan.async_turn_off()
    await fan.async_set_preset_mode(WorkMode.MANUAL)
    api_app.send_command.reset_mock()
    api_app.send_command.side_effect = [_http_error(406), None]

    with patch("custom_components.wellbeing.api.asyncio.sleep") as sleep:
        await fan.async_set_percentage(80)

    assert sleep.await_args_list == [call(4), call(5)]
    assert api_app.send_command.await_args_list == [
        call({"Fanspeed": 4}),
        call({"Fanspeed": 4}),
    ]


@pytest.mark.asyncio
async def test_proactive_steady_state_manual_406_reraises_without_retry(hass):
    fan, api_app = _fan(hass, mode="Manual", model=Model.WELLA7)
    api_app.send_command.side_effect = _http_error(406)

    with patch("custom_components.wellbeing.api.asyncio.sleep") as sleep:
        with pytest.raises(ClientResponseError) as exc_info:
            await fan.async_set_percentage(80)

    assert exc_info.value.status == 406
    sleep.assert_not_awaited()
    api_app.send_command.assert_awaited_once_with({"Fanspeed": 4})


@pytest.mark.asyncio
async def test_start_from_off_preserves_optimistic_speed_over_polled_startup_speed(
    hass,
):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA7)
    api_app.state_data = {
        "properties": {"reported": {"Workmode": "PowerOff", "Fanspeed": 0}}
    }
    fan.get_appliance.setup(api_app.state, {})

    async def poll():
        api_app.state_data = {
            "properties": {"reported": {"Workmode": "Manual", "Fanspeed": 1}}
        }

    api_app.async_update.side_effect = poll
    with patch("custom_components.wellbeing.api.asyncio.sleep"):
        await fan.async_set_percentage(80)

    assert fan.percentage == 80
    # Unrelated SSE tick pushes api_app.state (which has Fanspeed: 1) into setup()
    fan.api.update_appliance_state(
        fan.coordinator.data["appliances"], api_app.id, "PM2_5", 7
    )
    assert fan.percentage == 80
    # Subsequent poll still reporting startup speed 1 must keep speed 4
    fan.get_appliance.setup({"Workmode": "Manual", "Fanspeed": 1}, {})
    assert fan.percentage == 80
    # Cloud finally confirming speed 4 clears optimistic entry
    fan.get_appliance.setup({"Workmode": "Manual", "Fanspeed": 4}, {})
    assert fan.percentage == 80
    assert "Fanspeed" not in fan.get_appliance._optimistic


@pytest.mark.asyncio
async def test_start_from_off_preserves_optimistic_speed_over_delayed_sse_startup_speed(
    hass,
):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA7)
    api_app.state_data = {
        "properties": {"reported": {"Workmode": "PowerOff", "Fanspeed": 0}}
    }
    fan.get_appliance.setup(api_app.state, {})

    def sse_confirm_manual(delay):
        fan.api.update_appliance_state(
            fan.coordinator.data["appliances"], api_app.id, "Workmode", "Manual"
        )

    with patch(
        "custom_components.wellbeing.api.asyncio.sleep", side_effect=sse_confirm_manual
    ):
        await fan.async_turn_on(percentage=80)

    assert fan.percentage == 80
    fan.api.update_appliance_state(
        fan.coordinator.data["appliances"], api_app.id, "Fanspeed", 1
    )
    assert fan.percentage == 80
    assert "Fanspeed" in fan.get_appliance._optimistic


@pytest.mark.asyncio
async def test_start_from_off_requesting_speed_1_confirms_immediately(hass):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA7)
    api_app.state_data = {
        "properties": {"reported": {"Workmode": "PowerOff", "Fanspeed": 0}}
    }
    fan.get_appliance.setup(api_app.state, {})

    async def poll():
        api_app.state_data = {
            "properties": {"reported": {"Workmode": "Manual", "Fanspeed": 0}}
        }

    api_app.async_update.side_effect = poll
    with patch("custom_components.wellbeing.api.asyncio.sleep"):
        await fan.async_set_percentage(20)

    assert fan.percentage == 20
    fan.api.update_appliance_state(
        fan.coordinator.data["appliances"], api_app.id, "Fanspeed", 1
    )
    assert fan.percentage == 20
    assert "Fanspeed" not in fan.get_appliance._optimistic


@pytest.mark.asyncio
async def test_already_manual_speed_change_adopts_external_speed_1(hass):
    fan, api_app = _fan(hass, mode="Manual", model=Model.WELLA7)
    api_app.state_data = {
        "properties": {"reported": {"Workmode": "Manual", "Fanspeed": 4}}
    }
    fan.get_appliance.setup(api_app.state, {})

    await fan.async_set_percentage(60)
    assert fan.percentage == 60

    fan.api.update_appliance_state(
        fan.coordinator.data["appliances"], api_app.id, "Fanspeed", 1
    )
    assert fan.percentage == 20
    assert "Fanspeed" not in fan.get_appliance._optimistic


@pytest.mark.asyncio
async def test_preset_manual_then_percentage_preserves_optimistic_speed_over_startup_speed(
    hass,
):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA7)
    api_app.state_data = {
        "properties": {"reported": {"Workmode": "PowerOff", "Fanspeed": 0}}
    }
    fan.get_appliance.setup(api_app.state, {})

    await fan.async_set_preset_mode(WorkMode.MANUAL)

    def sse_confirm_manual(delay):
        fan.api.update_appliance_state(
            fan.coordinator.data["appliances"], api_app.id, "Workmode", "Manual"
        )

    with patch(
        "custom_components.wellbeing.api.asyncio.sleep", side_effect=sse_confirm_manual
    ):
        await fan.async_set_percentage(80)

    assert fan.percentage == 80
    # Delayed startup speed 1 must not clear the optimistic target speed 4.
    fan.api.update_appliance_state(
        fan.coordinator.data["appliances"], api_app.id, "Fanspeed", 1
    )
    assert fan.percentage == 80
    assert "Fanspeed" in fan.get_appliance._optimistic


@pytest.mark.asyncio
@pytest.mark.parametrize("model", PROACTIVE_WAIT_MODELS)
async def test_set_percentage_from_off_shows_requested_speed_before_waiting(
    hass, model
):
    fan, api_app = _fan(hass, mode="PowerOff", model=model)
    api_app.state_data = {
        "properties": {"reported": {"Workmode": "PowerOff", "Fanspeed": 0}}
    }
    fan.get_appliance.setup(api_app.state, {})

    def check_pending(delay):
        fan.coordinator.async_update_listeners.assert_called_once()
        assert fan.preset_mode == WorkMode.MANUAL
        assert fan.percentage == 40

    def poll():
        api_app.state_data = {
            "properties": {"reported": {"Workmode": "Manual", "Fanspeed": 1}}
        }

    api_app.async_update.side_effect = poll
    with patch(
        "custom_components.wellbeing.api.asyncio.sleep", side_effect=check_pending
    ):
        await fan.async_set_percentage(40)

    assert fan.percentage == 40


@pytest.mark.asyncio
async def test_set_percentage_from_off_rolls_back_optimistic_speed_on_timeout(hass):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA7)
    api_app.state_data = {
        "properties": {"reported": {"Workmode": "PowerOff", "Fanspeed": 0}}
    }
    fan.get_appliance.setup(api_app.state, {})

    with patch("custom_components.wellbeing.api.asyncio.sleep"):
        with pytest.raises(HomeAssistantError, match="did not confirm Manual mode"):
            await fan.async_set_percentage(40)

    assert "Fanspeed" not in fan.get_appliance._optimistic
    assert fan.percentage == 0
    assert fan.preset_mode == WorkMode.MANUAL


@pytest.mark.asyncio
async def test_turn_on_from_off_rolls_back_optimistic_speed_on_timeout(hass):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA7)
    api_app.state_data = {
        "properties": {"reported": {"Workmode": "PowerOff", "Fanspeed": 0}}
    }
    fan.get_appliance.setup(api_app.state, {})

    with patch("custom_components.wellbeing.api.asyncio.sleep"):
        with pytest.raises(HomeAssistantError, match="did not confirm Manual mode"):
            await fan.async_turn_on(percentage=40)

    assert "Fanspeed" not in fan.get_appliance._optimistic
    assert fan.percentage == 0
    assert fan.preset_mode == WorkMode.MANUAL


@pytest.mark.asyncio
async def test_set_percentage_from_preset_manual_rolls_back_prior_optimistic_on_timeout(
    hass,
):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA7)
    api_app.state_data = {
        "properties": {"reported": {"Workmode": "PowerOff", "Fanspeed": 0}}
    }
    fan.get_appliance.setup(api_app.state, {})

    await fan.async_set_preset_mode(WorkMode.MANUAL)
    fan.get_appliance.set_optimistic("Fanspeed", 3, extra_stale=(0, 1))
    prior = fan.get_appliance.snapshot_optimistic("Fanspeed")

    with patch("custom_components.wellbeing.api.asyncio.sleep"):
        with pytest.raises(HomeAssistantError, match="did not confirm Manual mode"):
            await fan.async_set_percentage(80)

    assert fan.get_appliance.snapshot_optimistic("Fanspeed") is prior
    assert fan.percentage == 60


@pytest.mark.asyncio
async def test_timeout_rollback_does_not_overwrite_newer_optimistic_speed(hass):
    fan, api_app = _fan(hass, mode="PowerOff", model=Model.WELLA7)
    api_app.state_data = {
        "properties": {"reported": {"Workmode": "PowerOff", "Fanspeed": 0}}
    }
    fan.get_appliance.setup(api_app.state, {})

    def newer_command_sets_speed_5(delay):
        if delay == 4:
            fan._speed = 5
            fan.get_appliance.set_optimistic("Fanspeed", 5, extra_stale=(0, 1))

    with patch(
        "custom_components.wellbeing.api.asyncio.sleep",
        side_effect=newer_command_sets_speed_5,
    ):
        with pytest.raises(HomeAssistantError, match="did not confirm Manual mode"):
            await fan.async_set_percentage(40)

    assert fan.percentage == 100
    assert fan.get_appliance.snapshot_optimistic("Fanspeed").value == 5
