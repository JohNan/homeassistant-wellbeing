"""
Custom integration to integrate Wellbeing with Home Assistant.

For more details about this integration, please refer to
https://github.com/JohNan/homeassistant-wellbeing
"""

import asyncio
import logging
from datetime import timedelta
from time import monotonic

from aiohttp import ClientResponseError
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_API_KEY, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pyelectroluxgroup.api import ElectroluxHubAPI
from pyelectroluxgroup.token_manager import TokenManager

from .api import WellbeingApiClient
from .const import (
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    CONF_STREAM,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STREAM,
    DOMAIN,
)

_LOGGER: logging.Logger = logging.getLogger(__package__)
AUTH_ERROR_STATUSES = {401, 403}
STATE_RETRY_COOLDOWN = 300
CONFIRMATION_FOLLOWUP_DELAYS: tuple[float, ...] = (30.0, 45.0)
PLATFORMS = [
    Platform.SENSOR,
    Platform.FAN,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.VACUUM,
    Platform.CLIMATE,
    Platform.HUMIDIFIER,
    Platform.SELECT,
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up this integration using UI."""
    if hass.data.get(DOMAIN) is None:
        hass.data.setdefault(DOMAIN, {})

    if entry.options.get(CONF_SCAN_INTERVAL):
        base_interval = entry.options[CONF_SCAN_INTERVAL]
    else:
        base_interval = DEFAULT_SCAN_INTERVAL

    use_stream = entry.options.get(CONF_STREAM, DEFAULT_STREAM)
    base_update_interval = timedelta(seconds=base_interval)
    stream_update_interval = (
        timedelta(seconds=base_interval * 5) if use_stream else None
    )

    token_manager = WellBeingTokenManager(hass, entry)
    try:
        hub = WellbeingHubAPI(
            session=async_get_clientsession(hass), token_manager=token_manager
        )
    except Exception as exception:
        raise ConfigEntryAuthFailed("Failed to setup API") from exception

    client = WellbeingApiClient(hub)

    coordinator = WellbeingDataUpdateCoordinator(
        hass,
        client=client,
        update_interval=base_update_interval,
        config_entry=entry,
        stream_update_interval=stream_update_interval,
    )

    await coordinator.async_config_entry_first_refresh()

    if not coordinator.last_update_success:
        raise ConfigEntryNotReady from coordinator.last_exception

    if use_stream:
        entry.async_create_background_task(
            hass, coordinator._listen_for_changes(), "wellbeing_stream"
        )

    hass.data[DOMAIN][entry.entry_id] = coordinator

    if (
        hasattr(hass, "http")
        and hass.http is not None
        and not hass.data[DOMAIN].get("_http_view_registered")
    ):
        hass.http.register_view(WellbeingMapDataView(hass))
        hass.data[DOMAIN]["_http_view_registered"] = True

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


class WellbeingMapDataView(HomeAssistantView):
    """Serve official interactive vector map geometry and telemetry for a vacuum PNC."""

    url = "/api/wellbeing/map_data/{pnc_id}"
    name = "api:wellbeing:map_data"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the view."""
        self.hass = hass

    async def get(self, request, pnc_id: str):
        """Return JSON vector map data for the requested PNC."""
        from .map_data import get_interactive_vector_map_data

        for coord in list(self.hass.data.get(DOMAIN, {}).values()):
            api = getattr(coord, "api", None)
            coord_data = getattr(coord, "data", None)
            if api is None or not isinstance(coord_data, dict):
                continue
            appliances = coord_data.get("appliances")
            if appliances is None:
                continue
            app = appliances.get_appliance(pnc_id)
            if app is None:
                continue
            data = get_interactive_vector_map_data(api, app, pnc_id)
            if data is not None:
                return self.json(data)

        return self.json_message("Map data not found", status_code=404)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        pending_task = getattr(coordinator, "_pending_refresh_task", None)
        if pending_task is not None and not pending_task.done():
            pending_task.cancel()

    return unload_ok


class WellbeingDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: WellbeingApiClient,
        update_interval: timedelta,
        config_entry: ConfigEntry,
        stream_update_interval: timedelta | None = None,
    ) -> None:
        """Initialize."""
        self.api = client
        self._next_state_retry = float("-inf")
        self._pending_refresh_task: asyncio.Task | None = None
        self._base_update_interval = update_interval
        self._stream_update_interval = stream_update_interval
        self._stream_active = False
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=update_interval,
            config_entry=config_entry,
        )

    def async_schedule_refresh_later(self, delay: float) -> None:
        """Schedule a debounced refresh and bounded follow-ups after a command."""
        if (
            self._pending_refresh_task is not None
            and not self._pending_refresh_task.done()
        ):
            self._pending_refresh_task.cancel()

        entry_id = self.config_entry.entry_id if self.config_entry else "coordinator"

        def _has_pending_optimistic() -> bool:
            appliances = (
                self.data.get("appliances") if isinstance(self.data, dict) else None
            )
            return appliances is not None and appliances.has_pending_optimistic()

        async def _refresh() -> None:
            try:
                await asyncio.sleep(delay)
                await self.async_request_refresh()
                for followup_delay in CONFIRMATION_FOLLOWUP_DELAYS:
                    if not _has_pending_optimistic():
                        break
                    await asyncio.sleep(followup_delay)
                    if not _has_pending_optimistic():
                        break
                    await self.async_request_refresh()
            finally:
                if self._pending_refresh_task is asyncio.current_task():
                    self._pending_refresh_task = None

        task = self.hass.async_create_background_task(
            _refresh(), f"wellbeing_refresh_{entry_id}"
        )
        self._pending_refresh_task = None if task.done() else task

    def set_stream_active(self, active: bool) -> None:
        """Adjust polling interval based on livestream connection state."""
        target = (
            self._stream_update_interval
            if active and self._stream_update_interval is not None
            else self._base_update_interval
        )
        self._stream_active = active
        if self.update_interval != target:
            shortening = (
                self.update_interval is not None and target < self.update_interval
            )
            self.update_interval = target
            if shortening and self._unsub_refresh is not None:
                self._schedule_refresh()
            if active and self._stream_update_interval is not None:
                _LOGGER.info(
                    "Livestream connected; setting poll interval to %ss",
                    int(target.total_seconds()),
                )
            else:
                _LOGGER.info(
                    "Livestream unavailable; restoring poll interval to %ss",
                    int(target.total_seconds()),
                )

    async def _async_update_data(self):
        """Update data via library."""
        try:
            try:
                appliances = await self.api.async_get_appliances()
            except ClientResponseError as error:
                authorization = error.request_info.headers.get("Authorization", "")
                now = monotonic()
                if (
                    not _is_state_forbidden(error)
                    or now < self._next_state_retry
                    or not authorization.startswith("Bearer ")
                ):
                    raise
                self._next_state_retry = now + STATE_RETRY_COOLDOWN
                await self.api._hub.async_get_access_token(
                    rejected_token=authorization.removeprefix("Bearer ")
                )
                appliances = await self.api.async_get_appliances()
        except Exception as exception:
            if _is_authentication_error(exception):
                raise ConfigEntryAuthFailed from exception
            raise UpdateFailed(exception) from exception
        return {"appliances": appliances}

    async def _listen_for_changes(self):
        """Listen to live stream for changes."""
        try:
            async for event in self.api._hub.watch_appliances(
                on_state_change=self.set_stream_active
            ):
                appliance_id = event.get("applianceId")
                property_name = event.get("property")
                value = event.get("value")

                if not appliance_id or not property_name:
                    continue

                if not self.data or "appliances" not in self.data:
                    continue

                if self.api.update_appliance_state(
                    self.data["appliances"], appliance_id, property_name, value
                ):
                    # Notify entities without async_set_updated_data: that would
                    # reset the polling schedule, and a steady trickle of stream
                    # events (e.g. battery updates) would then postpone polling
                    # indefinitely, freezing every property that only arrives via
                    # polling.
                    self.async_update_listeners()
        finally:
            self.set_stream_active(False)


def _strip_if_str(value: str | None) -> str | None:
    """Return trimmed string when present."""
    return value.strip() if isinstance(value, str) else value


class WellBeingTokenManager(TokenManager):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        self._hass = hass
        self._entry = entry
        api_key = _strip_if_str(entry.data.get(CONF_API_KEY))
        refresh_token = _strip_if_str(entry.data.get(CONF_REFRESH_TOKEN))
        access_token = _strip_if_str(entry.data.get(CONF_ACCESS_TOKEN))
        super().__init__(access_token, refresh_token, api_key)

    def update(self, access_token: str, refresh_token: str, api_key: str | None = None):
        access_token = (
            access_token.strip() if isinstance(access_token, str) else access_token
        )
        refresh_token = (
            refresh_token.strip() if isinstance(refresh_token, str) else refresh_token
        )
        api_key = _strip_if_str(api_key)
        super().update(access_token, refresh_token, api_key)
        _LOGGER.debug("Tokens updated")
        _LOGGER.debug(f"Api key: {self._mask_access_token(self.api_key)}")
        _LOGGER.debug(f"Access token: {self._mask_access_token(access_token)}")
        _LOGGER.debug(f"Refresh token: {self._mask_access_token(refresh_token)}")

        data = {
            **self._entry.data,
            CONF_API_KEY: self.api_key,
            CONF_REFRESH_TOKEN: refresh_token,
            CONF_ACCESS_TOKEN: access_token,
        }
        if data != self._entry.data:
            self._hass.config_entries.async_update_entry(self._entry, data=data)

    @staticmethod
    def _mask_access_token(token: str):
        if len(token) == 1:
            return "*"
        elif len(token) < 4:
            return token[:2] + "*" * (len(token) - 2)
        elif len(token) < 10:
            return token[:2] + "*****" + token[-2:]
        else:
            return token[:5] + "*****" + token[-5:]


class WellbeingHubAPI(ElectroluxHubAPI):
    """Hub API client for the Wellbeing integration."""

    async def async_get_access_token(self, *, rejected_token: str | None = None) -> str:
        """Return a valid access token, refreshing if the rejected one is still current."""
        return await super().async_get_access_token(rejected_token=rejected_token)


def _is_state_forbidden(error: ClientResponseError) -> bool:
    return error.status == 403 and error.request_info.real_url.path.endswith("/state")


def _is_authentication_error(exception: BaseException) -> bool:
    """Return whether an exception chain contains an HTTP auth failure."""
    seen: set[int] = set()
    current: BaseException | None = exception

    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if (
            isinstance(current, ClientResponseError)
            and current.status in AUTH_ERROR_STATUSES
            and not _is_state_forbidden(current)
        ):
            return True
        current = current.__cause__ or current.__context__

    return False
