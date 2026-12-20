"""Sensor platform for Wellbeing."""

import logging
import math

from aiohttp import ClientResponseError
from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.const import Platform
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.percentage import (
    percentage_to_ranged_value,
    ranged_value_to_percentage,
)

from . import WellbeingDataUpdateCoordinator
from .api import WORK_MODE_WAIT_DELAYS, Model, WorkMode
from .const import DOMAIN
from .entity import WellbeingEntity

_LOGGER: logging.Logger = logging.getLogger(__package__)

MODELS_WAIT_FOR_MANUAL = frozenset({Model.PM700, Model.WELLA7, Model.AX7})


async def async_setup_entry(hass, entry, async_add_devices):
    """Setup sensor platform."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    appliances = coordinator.data.get("appliances", None)

    if appliances is not None:
        for pnc_id, appliance in appliances.appliances.items():
            async_add_devices(
                [
                    WellbeingFan(
                        coordinator, entry, pnc_id, entity.entity_type, entity.attr
                    )
                    for entity in appliance.entities
                    if entity.entity_type == Platform.FAN
                ]
            )


class WellbeingFan(WellbeingEntity, FanEntity):
    """wellbeing Sensor class."""

    _attr_supported_features = (
        FanEntityFeature.SET_SPEED
        | FanEntityFeature.PRESET_MODE
        | FanEntityFeature.TURN_OFF
        | FanEntityFeature.TURN_ON
    )

    def __init__(
        self,
        coordinator: WellbeingDataUpdateCoordinator,
        config_entry,
        pnc_id,
        entity_type,
        entity_attr,
    ):
        super().__init__(coordinator, config_entry, pnc_id, entity_type, entity_attr)
        self._preset_mode = self.get_appliance.mode
        self._speed = self.get_entity.state

    @property
    def _speed_range(self) -> tuple[int, int]:
        return self.get_appliance.speed_range

    @property
    def speed_count(self) -> int:
        """Return the number of speeds the fan supports."""
        return self._speed_range[1]

    @property
    def percentage(self):
        """Return the current speed percentage."""
        if self.preset_mode == WorkMode.OFF:
            speed = 0
        else:
            speed = (
                self._speed if self.get_entity.state is None else self.get_entity.state
            )
        percentage = ranged_value_to_percentage(self._speed_range, speed)
        _LOGGER.debug(f"percentage - speed: {speed} percentage: {percentage}")
        return percentage

    def _notify_state_changed(self) -> None:
        if self.hass is not None:
            self.coordinator.async_update_listeners()
        else:
            self.async_write_ha_state()

    def _manual_mode_timeout_error(self) -> HomeAssistantError:
        return HomeAssistantError(
            f"{self.get_appliance.display_name} did not confirm Manual mode; "
            "fan speed was not sent"
        )

    def _fan_speed_extra_stale(self, *, mode_changed: bool) -> tuple[object, ...]:
        """Return transitional fan speeds to ignore until commanded speed settles."""
        extra: list[object] = []
        has_api_speed, api_speed = self.api.get_reported_property(
            self.pnc_id, self.entity_attr
        )
        if has_api_speed:
            extra.append(api_speed)
        if mode_changed:
            extra.append(0)
            extra.append(self._speed_range[0])
        return tuple(extra)

    async def _async_set_fan_speed(
        self,
        speed: int,
        *,
        mode_changed: bool = False,
        notify_before_wait: bool = False,
        apply_optimistic_before_wait: bool = False,
    ) -> bool:
        """Send fan speed with bounded Manual mode wait and HTTP 406 recovery.

        Return whether a mode transition was in progress so callers include
        startup speeds in the optimistic stale baseline.
        """
        remaining: tuple[int, ...] = WORK_MODE_WAIT_DELAYS
        proactive = self.get_appliance.model in MODELS_WAIT_FOR_MANUAL
        stale_manual = self.api.has_stale_work_mode(self.pnc_id, WorkMode.MANUAL)
        manual_confirmed = not stale_manual and self.api.is_work_mode_confirmed(
            self.pnc_id, WorkMode.MANUAL
        )
        can_retry_406 = mode_changed or stale_manual or not manual_confirmed
        notified = False
        fast_retry_used = False
        prev_speed = self._speed
        prev_optimistic = None
        pending_optimistic = None

        def _notify_pending() -> None:
            nonlocal notified, prev_optimistic, pending_optimistic
            if notified:
                return
            if apply_optimistic_before_wait:
                prev_optimistic = self.get_appliance.snapshot_optimistic(
                    self.entity_attr
                )
                self._speed = speed
                self.get_appliance.set_optimistic(
                    self.entity_attr,
                    speed,
                    extra_stale=self._fan_speed_extra_stale(mode_changed=can_retry_406),
                )
                pending_optimistic = self.get_appliance.snapshot_optimistic(
                    self.entity_attr
                )
            if notify_before_wait:
                self._notify_state_changed()
            notified = True

        try:
            if proactive:
                if not manual_confirmed:
                    _notify_pending()
                confirmed, remaining = await self.api.wait_for_work_mode_with_remaining(
                    self.pnc_id, WorkMode.MANUAL, remaining
                )
                if not confirmed:
                    raise self._manual_mode_timeout_error()

            while True:
                try:
                    await self.api.set_fan_speed(self.pnc_id, speed)
                    self.api.clear_stale_work_mode(self.pnc_id)
                    return can_retry_406
                except ClientResponseError as error:
                    if error.status != 406 or not can_retry_406:
                        raise
                    _LOGGER.debug(
                        "Fan speed command for %s (%s) returned HTTP 406 before Manual "
                        "mode settled; waiting for Manual mode and retrying",
                        self.pnc_id,
                        self.get_appliance.model.value,
                    )
                    _notify_pending()
                    if (
                        not proactive
                        and not fast_retry_used
                        and not manual_confirmed
                        and not self.api.has_stale_work_mode(
                            self.pnc_id, WorkMode.MANUAL
                        )
                        and self.api.is_work_mode_confirmed(
                            self.pnc_id, WorkMode.MANUAL
                        )
                    ):
                        fast_retry_used = True
                        continue
                    if not remaining:
                        raise self._manual_mode_timeout_error() from error
                    (
                        confirmed,
                        remaining,
                    ) = await self.api.wait_for_work_mode_with_remaining(
                        self.pnc_id,
                        WorkMode.MANUAL,
                        remaining,
                        skip_initial_check=True,
                    )
                    if not confirmed:
                        raise self._manual_mode_timeout_error() from error
        except Exception:
            if pending_optimistic is not None:
                if self.get_appliance.restore_optimistic(
                    self.entity_attr, prev_optimistic, expected=pending_optimistic
                ):
                    self._speed = prev_speed
                    if notify_before_wait:
                        self._notify_state_changed()
            raise

    def _is_manual_mode(self) -> bool:
        """Return whether the fan is currently controllable without switching modes."""
        if self.preset_mode == WorkMode.MANUAL:
            return True
        # Virtual Heat mode keeps the underlying Manual Workmode on models like Fuji.
        return (
            self.preset_mode == WorkMode.HEAT
            and self.get_appliance.is_manual_fan_control
            and not self.api.has_stale_work_mode(self.pnc_id, WorkMode.MANUAL)
        )

    async def async_set_percentage(self, percentage: int) -> None:
        """Set the speed percentage of the fan."""
        if percentage == 0:
            await self.async_turn_off()
            return

        speed = math.ceil(percentage_to_ranged_value(self._speed_range, percentage))
        _LOGGER.debug(f"async_set_percentage - speed: {speed} percentage: {percentage}")

        is_manual = self._is_manual_mode()
        # make sure manual is set before setting speed
        if not is_manual:
            await self._async_set_preset_mode(WorkMode.MANUAL, notify=False)

        prev_speed = self._speed
        prev_optimistic = self.get_appliance.snapshot_optimistic(self.entity_attr)
        pending_optimistic = None
        pre_notified = False
        if not is_manual:
            self._speed = speed
            self.get_appliance.set_optimistic(
                self.entity_attr,
                speed,
                extra_stale=self._fan_speed_extra_stale(mode_changed=True),
            )
            pending_optimistic = self.get_appliance.snapshot_optimistic(
                self.entity_attr
            )
            self._notify_state_changed()
            pre_notified = True

        try:
            mode_transition = await self._async_set_fan_speed(
                speed,
                mode_changed=not is_manual,
                notify_before_wait=not pre_notified,
                apply_optimistic_before_wait=not pre_notified,
            )
        except Exception:
            if pre_notified:
                if self.get_appliance.restore_optimistic(
                    self.entity_attr, prev_optimistic, expected=pending_optimistic
                ):
                    self._speed = prev_speed
                self._notify_state_changed()
                await self.async_refresh_later()
            raise

        self._speed = speed
        self.set_optimistic_state(
            Platform.FAN,
            self.entity_attr,
            speed,
            extra_stale=self._fan_speed_extra_stale(mode_changed=mode_transition),
        )
        if self.hass is None:
            self.async_write_ha_state()
        await self.async_refresh_later()

    @property
    def preset_mode(self):
        """Return the current preset mode, e.g., auto, smart, interval, favorite."""
        return (
            self._preset_mode.value
            if self.get_appliance.mode.value is WorkMode.UNDEFINED.value
            else self.get_appliance.mode.value
        )

    @property
    def preset_modes(self):
        """Return a list of available preset modes."""
        return self.get_appliance.preset_modes

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new preset mode."""
        await self._async_set_preset_mode(preset_mode, notify=True)

    async def _async_set_preset_mode(
        self, preset_mode: str, *, notify: bool = True
    ) -> None:
        self._valid_preset_mode_or_raise(preset_mode)
        mode = WorkMode(preset_mode)

        await self.api.set_work_mode(self.pnc_id, mode)
        self._preset_mode = mode
        self.get_appliance.set_mode(mode)
        self._set_optimistic_features(mode)
        if mode == WorkMode.OFF:
            self.get_appliance.clear_optimistic(self.entity_attr)
        if notify:
            self._notify_state_changed()
        await self.async_refresh_later()

    def _set_optimistic_features(self, mode: WorkMode) -> None:
        """Mirror the virtual Heat / Quiet presets onto their properties."""
        appliance = self.get_appliance
        if appliance.has_capability("Heating"):
            appliance.set_optimistic("Heating", mode == WorkMode.HEAT)
        if appliance.has_capability("QuietFan"):
            appliance.set_optimistic(
                "QuietFan", "on" if mode == WorkMode.QUITE else "off"
            )

    @property
    def is_on(self):
        return self.preset_mode != WorkMode.OFF

    async def async_turn_on(
        self, percentage: int | None = None, preset_mode: str | None = None, **kwargs
    ) -> None:
        # Handle incorrect percentage
        if percentage is not None and isinstance(percentage, str):
            try:
                percentage = int(percentage)
            except ValueError:
                _LOGGER.error(f"Invalid percentage value: {percentage}")
                return

        mode = (
            WorkMode.MANUAL
            if percentage is not None
            else self.get_appliance.work_mode_from_preset_mode(preset_mode)
        )

        # Proceed with the provided or default percentage
        speed = math.ceil(
            percentage_to_ranged_value(self._speed_range, percentage or 10)
        )

        was_manual = self._is_manual_mode()

        await self.api.set_work_mode(self.pnc_id, mode)
        self._preset_mode = mode
        self.get_appliance.set_mode(mode)
        self._set_optimistic_features(mode)

        if mode == WorkMode.MANUAL:
            try:
                mode_transition = await self._async_set_fan_speed(
                    speed,
                    mode_changed=not was_manual,
                    notify_before_wait=True,
                    apply_optimistic_before_wait=True,
                )
            except Exception:
                self._notify_state_changed()
                await self.async_refresh_later()
                raise
            self._speed = speed
            self.get_appliance.set_optimistic(
                self.entity_attr,
                speed,
                extra_stale=self._fan_speed_extra_stale(mode_changed=mode_transition),
            )

        self._notify_state_changed()
        await self.async_refresh_later()

    async def async_turn_off(self, **kwargs) -> None:
        """Turn off the entity."""
        await self.api.set_work_mode(self.pnc_id, WorkMode.OFF)
        self._preset_mode = WorkMode.OFF
        self._speed = 0
        self.get_appliance.set_mode(WorkMode.OFF)
        self.get_appliance.clear_optimistic(self.entity_attr)
        self._notify_state_changed()
        await self.async_refresh_later()
