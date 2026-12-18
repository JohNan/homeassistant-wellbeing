"""Tests for the platforms of the Wellbeing integration."""

import logging
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wellbeing import PLATFORMS
from custom_components.wellbeing.api import Appliance, Appliances
from custom_components.wellbeing.const import DOMAIN
from custom_components.wellbeing.switch import WellbeingSwitch


class DummyMap:
    """Dummy map object to bypass Mock name property issues."""

    def __init__(self, name, map_id, zones=None):
        self.name = name
        self.id = map_id
        self.zones = zones or []


class DummyZone:
    """Dummy zone object for dummy map."""

    def __init__(self, name, zone_id, power_mode=2, zone_type="clean"):
        self.name = name
        self.id = zone_id
        self.power_mode = power_mode
        self.type = zone_type


class DummyMemoryMap:
    """Dummy memory map object for Gordias vacuum."""

    def __init__(self, map_id, name, rooms):
        self.id = map_id
        self.data = {"name": name, "rooms": rooms}


@pytest.mark.asyncio
async def test_platforms(hass):
    """Test all platforms (vacuum, climate, fan, sensor, binary_sensor, switch) setup and operations."""

    # Define a mock PUREi9 vacuum
    vacuum_app = Appliance("Vacuum Cleaner", "pnc_vac1", "PUREi9")
    vacuum_app.brand = "Electrolux"
    vacuum_app.serialNumber = "sn_vac1"
    vacuum_app.device = "ROBOTIC_VACUUM_CLEANER"
    vacuum_data = {
        "batteryStatus": 90,
        "robotStatus": 9,
        "powerMode": 3,
        "ecoMode": "off",
        "vacuumMode": "eco",
        "FrmVer_NIU": "v1.0",
        "status": "Running",
        "connectionState": "Connected",
    }
    vacuum_app.setup(vacuum_data, {})

    # Define a mock Gordias vacuum (VacuumHygienic700)
    gordias_app = Appliance("Robot Gordias", "pnc_vac2", "Gordias")
    gordias_app.brand = "Electrolux"
    gordias_app.serialNumber = "sn_vac2"
    gordias_app.device = "ROBOTIC_VACUUM_CLEANER"
    gordias_data = {
        "batteryStatus": 80,
        "robotStatus": 9,
        "vacuumMode": "standard",
        "FrmVer_NIU": "v1.1",
        "status": "Running",
        "connectionState": "Connected",
    }
    gordias_app.setup(gordias_data, {})

    # Define a mock Muju fan/purifier
    purifier_app = Appliance("Air Purifier", "pnc_pur1", "Muju")
    purifier_app.brand = "AEG"
    purifier_app.serialNumber = "sn_pur1"
    purifier_app.device = "AIR_PURIFIER"
    purifier_data = {
        "Workmode": "Manual",
        "LouverSwing": "off",
        "FrmVer_NIU": "v2.0",
        "connectionState": "Connected",
        "status": "unknown",
        "FilterLife": 90,
        "SafetyLock": True,
        "UILight": False,
        "Fanspeed": 2,
    }
    purifier_app.setup(purifier_data, {"UILight": {}, "SafetyLock": {}})

    # Define a mock Climate (AC)
    climate_app = Appliance("Climate AC", "pnc_ac1", "COMFORT600")
    climate_app.brand = "Electrolux"
    climate_app.serialNumber = "sn_ac1"
    climate_app.device = "PORTABLE_AIR_CONDITIONER"
    climate_data = {
        "mode": "cool",
        "targetTemperatureC": 22.0,
        "sleepMode": False,
        "compressorState": True,
        "FrmVer_NIU": "v3.0",
        "connectionState": "Connected",
        "status": "unknown",
        "applianceState": True,
        "ambientTemperatureC": 22.0,
        "fanSpeedSetting": "low",
        "verticalSwing": False,
    }
    climate_app.setup(climate_data, {})

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "api_key": "test_api_key",
            "access_token": "test_access_token",
            "refresh_token": "test_refresh_token",
        },
        options={
            "stream": False,
        },
        entry_id="test_entry_id",
    )
    entry.add_to_hass(hass)

    # Mock the API client and update coordinator requests
    with (
        patch("custom_components.wellbeing.WellbeingHubAPI") as mock_hub_class,
        patch(
            "custom_components.wellbeing.WellbeingApiClient.async_get_appliances"
        ) as mock_get_appliances,
    ):
        mock_hub = AsyncMock()
        mock_hub_class.return_value = mock_hub

        # Setup mock Appliances dictionary
        mock_get_appliances.return_value = Appliances(
            {
                "pnc_vac1": vacuum_app,
                "pnc_vac2": gordias_app,
                "pnc_pur1": purifier_app,
                "pnc_ac1": climate_app,
            }
        )

        # Load entry
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = hass.data[DOMAIN][entry.entry_id]

        # Retrieve the API Client from the coordinator
        client = coordinator.api

        # Mock raw ApiAppliance objects in client._api_appliances
        mock_api_vac = AsyncMock()
        mock_api_vac.type = "PUREi9"
        mock_api_vac.brand = "Electrolux"
        mock_api_vac.serial_number = "sn_vac1"
        mock_api_vac.device_type = "ROBOTIC_VACUUM_CLEANER"

        # Setup dummy interactive map for PUREi9 clean_zones
        dummy_zone = DummyZone("Kitchen", "zone_123", 2)
        dummy_map = DummyMap("Downstairs", "map_123", [dummy_zone])
        dummy_zone2 = DummyZone("Bedroom", "zone_456", 2)
        dummy_map2 = DummyMap("Upstairs", "map_456", [dummy_zone2])
        mock_api_vac.async_get_interactive_maps = AsyncMock(
            return_value=[dummy_map, dummy_map2]
        )

        # Setup dummy memory map for Gordias clean_room
        dummy_mem_map = DummyMemoryMap(
            "mem_map_123", "Downstairs", [{"id": 1, "name": "Kitchen"}]
        )
        dummy_mem_map2 = DummyMemoryMap(
            "mem_map_456", "Upstairs", [{"id": 2, "name": "Bedroom"}]
        )

        mock_api_gordias = AsyncMock()
        mock_api_gordias.type = "Gordias"
        mock_api_gordias.brand = "Electrolux"
        mock_api_gordias.serial_number = "sn_vac2"
        mock_api_gordias.device_type = "ROBOTIC_VACUUM_CLEANER"
        mock_api_gordias.async_get_memory_maps = AsyncMock(
            return_value=[dummy_mem_map, dummy_mem_map2]
        )

        mock_api_pur = AsyncMock()
        mock_api_pur.type = "Muju"
        mock_api_pur.brand = "AEG"
        mock_api_pur.serial_number = "sn_pur1"
        mock_api_pur.device_type = "AIR_PURIFIER"

        mock_api_ac = AsyncMock()
        mock_api_ac.type = "COMFORT600"
        mock_api_ac.brand = "Electrolux"
        mock_api_ac.serial_number = "sn_ac1"
        mock_api_ac.device_type = "PORTABLE_AIR_CONDITIONER"

        client._api_appliances = {
            "pnc_vac1": mock_api_vac,
            "pnc_vac2": mock_api_gordias,
            "pnc_pur1": mock_api_pur,
            "pnc_ac1": mock_api_ac,
        }

        # Update coordinator so map select entities discover available maps
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        # Verify entity setups in HASS state
        vacuum_entity_id = "vacuum.wellbeing_vacuum_cleaner_robotstatus"
        gordias_entity_id = "vacuum.wellbeing_robot_gordias_robotstatus"
        vacuum_map_select_id = "select.wellbeing_vacuum_cleaner_active_map"
        gordias_map_select_id = "select.wellbeing_robot_gordias_active_map"
        purifier_fan_entity_id = "fan.wellbeing_air_purifier_fanspeed"
        climate_entity_id = "climate.wellbeing_climate_ac_mode"
        sensor_entity_id = "sensor.wellbeing_air_purifier_filterlife"
        binary_entity_id = "binary_sensor.wellbeing_air_purifier_safetylock"

        assert hass.states.get(vacuum_entity_id) is not None
        assert hass.states.get(gordias_entity_id) is not None
        assert hass.states.get(vacuum_map_select_id) is not None
        assert hass.states.get(gordias_map_select_id) is not None
        assert hass.states.get(purifier_fan_entity_id) is not None
        assert hass.states.get(climate_entity_id) is not None
        assert hass.states.get(sensor_entity_id) is not None
        assert hass.states.get(binary_entity_id) is not None

        # 1. Test Vacuum Operations
        # Start
        await hass.services.async_call(
            "vacuum", "start", {"entity_id": vacuum_entity_id}, blocking=True
        )
        mock_api_vac.send_command.assert_any_call({"CleaningCommand": "play"})

        # Stop
        await hass.services.async_call(
            "vacuum", "stop", {"entity_id": vacuum_entity_id}, blocking=True
        )
        mock_api_vac.send_command.assert_any_call({"CleaningCommand": "stop"})

        # Pause
        await hass.services.async_call(
            "vacuum", "pause", {"entity_id": vacuum_entity_id}, blocking=True
        )
        mock_api_vac.send_command.assert_any_call({"CleaningCommand": "pause"})

        # Return to base
        await hass.services.async_call(
            "vacuum", "return_to_base", {"entity_id": vacuum_entity_id}, blocking=True
        )
        mock_api_vac.send_command.assert_any_call({"CleaningCommand": "home"})

        # Set fan speed
        await hass.services.async_call(
            "vacuum",
            "set_fan_speed",
            {"entity_id": vacuum_entity_id, "fan_speed": "eco"},
            blocking=True,
        )
        mock_api_vac.send_command.assert_any_call({"ecoMode": True})

        # Clean segments / clean zones (PUREi9)
        await hass.services.async_call(
            "vacuum",
            "send_command",
            {
                "entity_id": vacuum_entity_id,
                "command": "clean_zones",
                "params": {"map": "Downstairs", "zones": [{"zone": "Kitchen"}]},
            },
            blocking=True,
        )
        mock_api_vac.send_command.assert_any_call(
            {
                "CustomPlay": {
                    "persistentMapId": "map_123",
                    "zones": [{"zoneId": "zone_123", "powerMode": 2}],
                }
            }
        )

        # Clean rooms (Gordias/Hygienic700)
        await hass.services.async_call(
            "vacuum",
            "send_command",
            {
                "entity_id": gordias_entity_id,
                "command": "clean_room",
                "params": {
                    "map_name": "Downstairs",
                    "room_info": [
                        {
                            "room_name": "Kitchen",
                            "sweep_mode": 1,
                            "vacuum_mode": "standard",
                            "water_pump_rate": "low",
                            "repetitions": 1,
                        }
                    ],
                },
            },
            blocking=True,
        )
        mock_api_gordias.send_command.assert_any_call(
            {
                "mapCommand": "selectRoomsClean",
                "mapId": "mem_map_123",
                "type": 1,
                "roomInfo": [
                    {
                        "roomId": 1,
                        "sweepMode": 1,
                        "vacuumMode": "standard",
                        "waterPumpRate": "low",
                        "numberOfCleaningRepetitions": 1,
                    }
                ],
            }
        )

        # Test vacuum map selection and segment resolution across maps
        map_select_state = hass.states.get(vacuum_map_select_id)
        assert map_select_state.state == "Downstairs"
        assert map_select_state.attributes["options"] == ["Downstairs", "Upstairs"]

        # Segments initially reflect the first/default map
        segments = await client.vacuum_get_segments("pnc_vac1")
        assert len(segments) == 1
        assert segments[0].name == "Kitchen"

        # Change active map to Upstairs
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": vacuum_map_select_id, "option": "Upstairs"},
            blocking=True,
        )
        assert hass.states.get(vacuum_map_select_id).state == "Upstairs"
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        vac_state = hass.states.get(vacuum_entity_id)
        assert vac_state.attributes["active_map"] == "Upstairs"
        assert vac_state.attributes["available_maps"] == ["Downstairs", "Upstairs"]
        assert vac_state.attributes["available_zones"] == ["Bedroom"]
        assert vac_state.attributes["avoid_zones"] == []

        # Segments now reflect Upstairs
        segments = await client.vacuum_get_segments("pnc_vac1")
        assert len(segments) == 1
        assert segments[0].name == "Bedroom"

        # Clean segment on Upstairs map uses persistentMapId map_456
        await client.vacuum_clean_segments("pnc_vac1", ["zone_456"])
        mock_api_vac.send_command.assert_any_call(
            {
                "CustomPlay": {
                    "persistentMapId": "map_456",
                    "zones": [{"zoneId": "zone_456", "powerMode": 2}],
                }
            }
        )

        # 2. Test Climate Operations
        # Set Temperature
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": climate_entity_id, "temperature": 24.0},
            blocking=True,
        )
        mock_api_ac.send_command.assert_any_call({"targetTemperatureC": 24.0})

        # Set Mode
        await hass.services.async_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": climate_entity_id, "hvac_mode": "cool"},
            blocking=True,
        )

        # Set climate fan mode
        await hass.services.async_call(
            "climate",
            "set_fan_mode",
            {"entity_id": climate_entity_id, "fan_mode": "low"},
            blocking=True,
        )
        mock_api_ac.send_command.assert_any_call({"fanSpeedSetting": "LOW"})

        # Set climate swing mode
        await hass.services.async_call(
            "climate",
            "set_swing_mode",
            {"entity_id": climate_entity_id, "swing_mode": "on"},
            blocking=True,
        )
        mock_api_ac.send_command.assert_any_call({"verticalSwing": "ON"})

        # Turn Climate off and on
        await hass.services.async_call(
            "climate", "turn_off", {"entity_id": climate_entity_id}, blocking=True
        )
        mock_api_ac.send_command.assert_any_call({"executeCommand": "OFF"})

        await hass.services.async_call(
            "climate", "turn_on", {"entity_id": climate_entity_id}, blocking=True
        )
        mock_api_ac.send_command.assert_any_call({"executeCommand": "ON"})

        # 3. Test Fan Operations
        # Preset Mode
        await hass.services.async_call(
            "fan",
            "set_preset_mode",
            {"entity_id": purifier_fan_entity_id, "preset_mode": "Manual"},
            blocking=True,
        )

        # Fan speed percentage
        await hass.services.async_call(
            "fan",
            "set_percentage",
            {"entity_id": purifier_fan_entity_id, "percentage": 50},
            blocking=True,
        )
        mock_api_pur.send_command.assert_any_call({"Fanspeed": 2})

        await hass.services.async_call(
            "fan",
            "turn_on",
            {"entity_id": purifier_fan_entity_id, "percentage": 100},
            blocking=True,
        )
        mock_api_pur.send_command.assert_any_call({"Fanspeed": 3})

        # Turn Off
        await hass.services.async_call(
            "fan", "turn_off", {"entity_id": purifier_fan_entity_id}, blocking=True
        )
        mock_api_pur.send_command.assert_any_call({"Workmode": "PowerOff"})

        # Turn On
        await hass.services.async_call(
            "fan", "turn_on", {"entity_id": purifier_fan_entity_id}, blocking=True
        )

        # 4. Test Switch Operations (via WellbeingSwitch unit test to bypass unique_id conflict)
        sw = WellbeingSwitch(coordinator, entry, "pnc_pur1", "UILight")
        assert sw.is_on is False

        with patch.object(client, "set_feature_state", AsyncMock()) as mock_set_feature:
            await sw.async_turn_on()
            mock_set_feature.assert_called_with("pnc_pur1", "UILight", True)

            await sw.async_turn_off()
            mock_set_feature.assert_called_with("pnc_pur1", "UILight", False)

        # Clean unload
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_entity_id_domains_match_platforms(hass, caplog):
    """Ensure all entity IDs use their platform domain without HA frame warnings."""
    purifier_app = Appliance("Luchtreiniger", "pnc_pur1", "Fuji")
    purifier_app.brand = "AEG"
    purifier_app.serialNumber = "sn_pur1"
    purifier_app.device = "MULTI_AIR_PURIFIER"
    purifier_app.setup(
        {
            "Workmode": "Auto",
            "Fanspeed": 2,
            "FilterLife_1": 80,
            "status": "enabled",
            "connectionState": "Connected",
            "SafetyLock": True,
            "Ionizer": True,
            "UILight": False,
            "UVWaterState": "on",
            "QuietFan": "off",
            "Heating": False,
            "Humidification": False,
            "HumidityTarget": 50,
            "Humidity": 45,
            "Temp": 22.0,
            "TemperatureTarget": 22,
            "LouverSwing": "off",
            "applianceState": "running",
        },
        {
            "Ionizer": {"access": "readwrite"},
            "UILight": {"access": "readwrite"},
            "SafetyLock": {"access": "readwrite"},
            "UVWaterState": {"access": "readwrite"},
            "QuietFan": {"access": "readwrite"},
            "Heating": {"access": "readwrite"},
            "Humidification": {"access": "readwrite"},
            "LouverSwing": {"access": "readwrite"},
        },
    )

    vacuum_app = Appliance("Vacuum Cleaner", "pnc_vac1", "PUREi9")
    vacuum_app.brand = "Electrolux"
    vacuum_app.serialNumber = "sn_vac1"
    vacuum_app.device = "ROBOTIC_VACUUM_CLEANER"
    vacuum_app.setup(
        {
            "batteryStatus": 90,
            "robotStatus": 9,
            "powerMode": 3,
            "vacuumMode": "eco",
            "FrmVer_NIU": "v1.0",
            "status": "Running",
            "connectionState": "Connected",
        },
        {},
    )

    climate_app = Appliance("Climate AC", "pnc_ac1", "COMFORT600")
    climate_app.brand = "Electrolux"
    climate_app.serialNumber = "sn_ac1"
    climate_app.device = "PORTABLE_AIR_CONDITIONER"
    climate_app.setup(
        {
            "mode": "cool",
            "targetTemperatureC": 22.0,
            "sleepMode": False,
            "compressorState": True,
            "FrmVer_NIU": "v3.0",
            "connectionState": "Connected",
            "status": "unknown",
            "applianceState": True,
            "ambientTemperatureC": 22.0,
            "fanSpeedSetting": "low",
            "verticalSwing": False,
        },
        {},
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "api_key": "test_api_key",
            "access_token": "test_access_token",
            "refresh_token": "test_refresh_token",
        },
        options={"stream": False},
        entry_id="test_domain_entry_id",
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.wellbeing.WellbeingHubAPI") as mock_hub_class,
        patch(
            "custom_components.wellbeing.WellbeingApiClient.async_get_appliances"
        ) as mock_get_appliances,
    ):
        mock_hub_class.return_value = AsyncMock()
        mock_get_appliances.return_value = Appliances(
            {
                "pnc_pur1": purifier_app,
                "pnc_vac1": vacuum_app,
                "pnc_ac1": climate_app,
            }
        )

        with caplog.at_level(logging.WARNING, logger="homeassistant.helpers.frame"):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        frame_records = [
            r
            for r in caplog.records
            if r.name == "homeassistant.helpers.frame" and r.levelno >= logging.WARNING
        ]
        assert frame_records == []

        entity_registry = er.async_get(hass)
        entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)

        assert {e.domain for e in entries} == {p.value for p in PLATFORMS}
        for entity_entry in entries:
            assert entity_entry.entity_id.split(".", 1)[0] == entity_entry.domain

        registered_entity_ids = {e.entity_id for e in entries}
        expected_issue_230_ids = {
            "binary_sensor.wellbeing_luchtreiniger_status",
            "binary_sensor.wellbeing_luchtreiniger_safetylock",
            "switch.wellbeing_luchtreiniger_ionizer",
            "switch.wellbeing_luchtreiniger_uilight",
            "switch.wellbeing_luchtreiniger_safetylock",
        }
        assert expected_issue_230_ids.issubset(registered_entity_ids)

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
