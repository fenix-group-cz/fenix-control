"""Tests for the Fenix TFT sensor platform."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import PropertyMock, patch

import pytest
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pyfenixcontrol import FenixControlConnectionError, FenixControlResponseError
from pytest_homeassistant.common import mock_restore_cache_with_extra_data

from custom_components.fenix_tft import sensor
from custom_components.fenix_tft.const import (
    DOMAIN,
    ENERGY_BUCKET_OFFSET,
    HOLIDAY_MODE_REDUCE,
    PRESET_MODE_DEFROST,
    PRESET_MODE_MANUAL,
    PRESET_MODE_OFF,
    WIFI_BOX_DEVICE_TYPE,
)
from custom_components.fenix_tft.statistics import complete_hourly_energy

from .conftest import (
    MOCK_DEVICE,
    MOCK_DEVICE_HOLIDAY,
    MOCK_DEVICE_ID,
    MOCK_DEVICE_ID_2,
    MOCK_ROOM_ID,
    energy_bucket,
)

if TYPE_CHECKING:
    from collections.abc import Generator

    from homeassistant.core import HomeAssistant

# Sensor key → unique_id suffix (the translation key)
ALL_SENSORS = (
    "daily_energy_consumption",
    "hvac_state",
    "preset_mode",
    "holiday_mode",
    "holiday_schedule_until",
    "holiday_target_temperature",
    "ambient_temperature",
    "target_temperature",
    "floor_temperature",
    "connectivity_status",
)

# Holiday dates from the API are naive local times, so the expected instants
# below depend on the time zone; it is set explicitly by `holiday_time_zone`.
TEST_TIME_ZONE = "Europe/Bratislava"
# MOCK_DEVICE_HOLIDAY ends 10/12/2025 12:00 local time
BEFORE_HOLIDAY_END = "2025-12-05 09:30:00+01:00"  # 5 days 2.5 h left
HOURS_BEFORE_HOLIDAY_END = "2025-12-10 09:30:00+01:00"  # 2.5 h left
MINUTES_BEFORE_HOLIDAY_END = "2025-12-10 11:45:00+01:00"  # 15 min left
AFTER_HOLIDAY_END = "2025-12-11 12:00:00+01:00"


@pytest.fixture(autouse=True)
def enable_all_entities() -> Generator[None]:
    """Enable the sensors that are disabled by default."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        new_callable=PropertyMock,
        return_value=True,
    ):
        yield


@pytest.fixture(autouse=True)
async def holiday_time_zone(hass: HomeAssistant) -> None:
    """Pin Home Assistant's time zone that the holiday expectations rely on."""
    await hass.config.async_set_time_zone(TEST_TIME_ZONE)


def _entity_id(hass: HomeAssistant, key: str, device_id: str = MOCK_DEVICE_ID) -> str:
    """Return the entity_id of a sensor by its unique_id."""
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{device_id}_{key}"
    )
    assert entity_id is not None, f"sensor {key} not registered"
    return entity_id


def _state(hass: HomeAssistant, key: str):
    """Return the state object of a sensor."""
    state = hass.states.get(_entity_id(hass, key))
    assert state is not None
    return state


async def _setup(hass, mock_config_entry, mock_client, *devices) -> None:
    """Set up the integration with the given device states."""
    mock_client.get_devices.return_value = list(devices)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def _refresh(hass, mock_config_entry, mock_client, *devices) -> None:
    """Return new device states on the next poll and refresh."""
    mock_client.get_devices.return_value = list(devices)
    await mock_config_entry.runtime_data["coordinator"].async_refresh()
    await hass.async_block_till_done()


async def test_all_sensors_created(hass, mock_config_entry, mock_client):
    """A device with complete data gets every sensor."""
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    for key in ALL_SENSORS:
        _entity_id(hass, key)


async def test_sensor_values(hass, mock_config_entry, mock_client):
    """Sensor states reflect the device data."""
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    assert float(_state(hass, "daily_energy_consumption").state) == pytest.approx(200.5)
    assert _state(hass, "hvac_state").state == "heating"
    assert _state(hass, "preset_mode").state == "manual"
    assert float(_state(hass, "ambient_temperature").state) == pytest.approx(19.2)
    assert float(_state(hass, "target_temperature").state) == pytest.approx(22.5)
    assert float(_state(hass, "floor_temperature").state) == pytest.approx(20.0)
    assert _state(hass, "connectivity_status").state == "connected"


# Temperature sensors measured over time get long-term statistics
MEASUREMENT_SENSORS = (
    "ambient_temperature",
    "floor_temperature",
    "target_temperature",
    "holiday_target_temperature",
)


async def test_temperature_sensors_have_statistics(
    hass, mock_config_entry, mock_client
):
    """Temperature sensors have the measurement state class; others have none."""
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    registry = er.async_get(hass)

    for key in ALL_SENSORS:
        entry = registry.async_get(_entity_id(hass, key))
        assert entry is not None
        state_class = (entry.capabilities or {}).get("state_class")
        if key in MEASUREMENT_SENSORS:
            assert state_class == "measurement", key
        elif key != "daily_energy_consumption":
            assert state_class is None, key


@pytest.mark.parametrize(
    ("preset_mode", "hvac_state", "expected"),
    [
        (PRESET_MODE_MANUAL, 0, "idle"),
        (PRESET_MODE_MANUAL, 1, "heating"),
        (PRESET_MODE_MANUAL, 2, "idle"),
        (PRESET_MODE_MANUAL, 99, "idle"),
        (PRESET_MODE_OFF, 0, "off"),
        (PRESET_MODE_OFF, 2, "off"),
        (PRESET_MODE_OFF, 1, "off"),
    ],
)
async def test_hvac_state_values(  # noqa: PLR0913, PLR0917
    hass, mock_config_entry, mock_client, preset_mode, hvac_state, expected
):
    """Not heating is idle unless the thermostat is off (TFTs report 2, #184)."""
    await _setup(
        hass,
        mock_config_entry,
        mock_client,
        dataclasses.replace(
            MOCK_DEVICE, preset_mode=preset_mode, hvac_state=hvac_state
        ),
    )

    assert _state(hass, "hvac_state").state == expected


@pytest.mark.parametrize(
    ("preset_mode", "expected"),
    [(PRESET_MODE_OFF, "off"), (PRESET_MODE_DEFROST, "defrost"), (3, STATE_UNKNOWN)],
)
async def test_preset_mode_values(
    hass, mock_config_entry, mock_client, preset_mode, expected
):
    """The preset mode sensor maps known modes; unknown ones have no value."""
    await _setup(
        hass,
        mock_config_entry,
        mock_client,
        dataclasses.replace(MOCK_DEVICE, preset_mode=preset_mode),
    )

    assert _state(hass, "preset_mode").state == expected


async def test_sensors_not_created_without_data(hass, mock_config_entry, mock_client):
    """Sensors whose source value is missing at setup are not created."""
    device = dataclasses.replace(
        MOCK_DEVICE,
        hvac_state=None,
        preset_mode=None,
        room_temperature=None,
        target_temperature=None,
        floor_temperature=None,
    )
    await _setup(hass, mock_config_entry, mock_client, device)

    registry = er.async_get(hass)
    missing = {
        "hvac_state",
        "preset_mode",
        "ambient_temperature",
        "target_temperature",
        "floor_temperature",
    }
    for key in missing:
        assert (
            registry.async_get_entity_id("sensor", DOMAIN, f"{MOCK_DEVICE_ID}_{key}")
            is None
        ), key
    # Always created
    for key in set(ALL_SENSORS) - missing:
        _entity_id(hass, key)


async def test_sensors_unavailable_when_value_disappears(
    hass, mock_config_entry, mock_client
):
    """Sensors become unavailable when their source value is no longer reported."""
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    await _refresh(
        hass,
        mock_config_entry,
        mock_client,
        dataclasses.replace(
            MOCK_DEVICE,
            hvac_state=None,
            preset_mode=None,
            room_temperature=None,
            target_temperature=None,
            floor_temperature=None,
        ),
    )

    for key in (
        "hvac_state",
        "preset_mode",
        "target_temperature",
        "floor_temperature",
    ):
        assert _state(hass, key).state == STATE_UNAVAILABLE, key
    # The ambient sensor has no extra availability check; it just has no value
    assert _state(hass, "ambient_temperature").state == STATE_UNKNOWN
    assert _state(hass, "connectivity_status").state == "connected"


async def test_sensors_unavailable_when_device_disappears(
    hass, mock_config_entry, mock_client
):
    """A device removed from the account makes all of its sensors unavailable."""
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    await _refresh(hass, mock_config_entry, mock_client)

    for key in ALL_SENSORS:
        assert _state(hass, key).state == STATE_UNAVAILABLE, key


async def test_sensors_unavailable_when_cloud_unreachable(
    hass, mock_config_entry, mock_client
):
    """A failed poll makes the sensors unavailable; the next success restores them."""
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    mock_client.get_installations.side_effect = FenixControlConnectionError("down")
    await mock_config_entry.runtime_data["coordinator"].async_refresh()
    await hass.async_block_till_done()

    for key in ALL_SENSORS:
        assert _state(hass, key).state == STATE_UNAVAILABLE, key

    mock_client.get_installations.side_effect = None
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    assert _state(hass, "connectivity_status").state == "connected"
    assert float(_state(hass, "floor_temperature").state) == pytest.approx(20.0)


async def test_daily_energy_none_when_fetch_fails(hass, mock_config_entry, mock_client):
    """A failed energy request leaves the sensor available without a value."""
    mock_client.get_room_energy.side_effect = FenixControlResponseError("boom", 500)
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    assert _state(hass, "daily_energy_consumption").state == STATE_UNKNOWN


async def test_daily_energy_zero_without_buckets(hass, mock_config_entry, mock_client):
    """No energy buckets yet today means 0 Wh."""
    mock_client.get_room_energy.side_effect = None
    mock_client.get_room_energy.return_value = []
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    assert float(_state(hass, "daily_energy_consumption").state) == 0.0


async def test_holiday_sensors_without_holiday(hass, mock_config_entry, mock_client):
    """With no active holiday the holiday sensors report nothing."""
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    holiday_mode = _state(hass, "holiday_mode")
    assert holiday_mode.state == "None"
    assert holiday_mode.attributes["is_active"] is False
    assert holiday_mode.attributes["time_remaining"] is None
    assert "target_temperature" not in holiday_mode.attributes

    until = _state(hass, "holiday_schedule_until")
    assert until.state == STATE_UNKNOWN
    assert "mode" not in until.attributes

    assert _state(hass, "holiday_target_temperature").state == STATE_UNKNOWN


@pytest.mark.parametrize(
    ("now", "time_remaining"),
    [
        (BEFORE_HOLIDAY_END, "5d 2h"),
        (HOURS_BEFORE_HOLIDAY_END, "2h 30m"),
        (MINUTES_BEFORE_HOLIDAY_END, "15m"),
    ],
)
async def test_holiday_sensors_active_holiday(  # noqa: PLR0913, PLR0917
    hass, mock_config_entry, mock_client, freezer, now, time_remaining
):
    """An active holiday shows its mode, end, remaining time and target."""
    freezer.move_to(now)
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE_HOLIDAY)

    holiday_mode = _state(hass, "holiday_mode")
    assert holiday_mode.state == "Reduce (Eco)"
    assert holiday_mode.attributes["is_active"] is True
    assert holiday_mode.attributes["time_remaining"] == time_remaining
    assert holiday_mode.attributes["target_temperature"] == pytest.approx(22.5)

    until = _state(hass, "holiday_schedule_until")
    assert until.state == "2025-12-10T11:00:00+00:00"
    assert until.attributes["mode"] == "Reduce (Eco)"

    assert float(_state(hass, "holiday_target_temperature").state) == pytest.approx(
        22.5
    )


async def test_holiday_sensors_expired_holiday(
    hass, mock_config_entry, mock_client, freezer
):
    """After the end date the holiday no longer counts as active."""
    freezer.move_to(AFTER_HOLIDAY_END)
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE_HOLIDAY)

    holiday_mode = _state(hass, "holiday_mode")
    assert holiday_mode.state == "None"
    assert holiday_mode.attributes["is_active"] is False
    assert holiday_mode.attributes["time_remaining"] is None

    until = _state(hass, "holiday_schedule_until")
    # The end date is still shown, but without an active mode
    assert until.state == "2025-12-10T11:00:00+00:00"
    assert "mode" not in until.attributes


async def test_holiday_sensors_active_without_end_date(
    hass, mock_config_entry, mock_client
):
    """An active holiday mode without a valid end date is not shown as active."""
    device = dataclasses.replace(MOCK_DEVICE_HOLIDAY, holiday_end="00/00/1970 00:00:00")
    await _setup(hass, mock_config_entry, mock_client, device)

    assert _state(hass, "holiday_mode").state == "None"
    assert _state(hass, "holiday_schedule_until").state == STATE_UNKNOWN
    assert "mode" not in _state(hass, "holiday_schedule_until").attributes
    # The holiday target follows the active mode (H4) only
    assert float(_state(hass, "holiday_target_temperature").state) == pytest.approx(
        22.5
    )


@pytest.mark.parametrize(
    ("holiday_mode", "name"),
    [
        (1, "Off"),
        (2, "Reduce (Eco)"),
        (5, "Defrost"),
        (8, "Sunday Schedule"),
    ],
)
async def test_holiday_mode_follows_configured_mode(  # noqa: PLR0913, PLR0917
    hass, mock_config_entry, mock_client, freezer, holiday_mode, name
):
    """The mode comes from H3; H4 reads 2 for every active holiday."""
    freezer.move_to(BEFORE_HOLIDAY_END)
    device = dataclasses.replace(
        MOCK_DEVICE_HOLIDAY, holiday_mode=holiday_mode, active_holiday_mode=2
    )
    await _setup(hass, mock_config_entry, mock_client, device)

    assert _state(hass, "holiday_mode").state == name
    assert _state(hass, "holiday_schedule_until").attributes["mode"] == name


async def test_holiday_mode_unknown_code(hass, mock_config_entry, mock_client, freezer):
    """An unknown holiday code is shown with its number."""
    freezer.move_to(BEFORE_HOLIDAY_END)
    device = dataclasses.replace(MOCK_DEVICE_HOLIDAY, holiday_mode=7)
    await _setup(hass, mock_config_entry, mock_client, device)

    assert _state(hass, "holiday_mode").state == "Unknown (7)"
    assert _state(hass, "holiday_schedule_until").attributes["mode"] == "Unknown (7)"


async def test_holiday_mode_without_holiday_target(
    hass, mock_config_entry, mock_client, freezer
):
    """An active holiday without a holiday target omits that attribute."""
    freezer.move_to(BEFORE_HOLIDAY_END)
    device = dataclasses.replace(
        MOCK_DEVICE_HOLIDAY,
        active_holiday_mode=HOLIDAY_MODE_REDUCE,
        holiday_target_temperature=None,
    )
    await _setup(hass, mock_config_entry, mock_client, device)

    attributes = _state(hass, "holiday_mode").attributes
    assert attributes["is_active"] is True
    assert "target_temperature" not in attributes


@pytest.mark.parametrize(
    "sensor_class",
    [
        sensor.FenixFloorTempSensor,
        sensor.FenixAmbientTempSensor,
        sensor.FenixTargetTempSensor,
        sensor.FenixHvacStateSensor,
        sensor.FenixPresetModeSensor,
        sensor.FenixEnergyConsumptionSensor,
        sensor.FenixHolidayUntilSensor,
        sensor.FenixHolidayTargetTempSensor,
    ],
)
async def test_sensor_without_device_has_no_value(
    hass, setup_integration, sensor_class
):
    """A sensor whose device is not in the coordinator data has no value."""
    coordinator = setup_integration.runtime_data["coordinator"]
    entity = sensor_class(coordinator, "UNKNOWN_DEVICE")

    assert entity.available is False
    assert entity.native_value is None


async def test_holiday_and_connectivity_without_device(hass, setup_integration):
    """Holiday and connectivity sensors fall back without a device."""
    coordinator = setup_integration.runtime_data["coordinator"]

    holiday_mode = sensor.FenixHolidayModeSensor(coordinator, "UNKNOWN_DEVICE")
    assert holiday_mode.available is False
    assert holiday_mode.native_value == "None"
    assert holiday_mode.extra_state_attributes == {}

    until = sensor.FenixHolidayUntilSensor(coordinator, "UNKNOWN_DEVICE")
    assert until.extra_state_attributes == {}

    connectivity = sensor.FenixConnectivitySensor(coordinator, "UNKNOWN_DEVICE")
    assert connectivity.available is False
    assert connectivity.native_value == "disconnected"


async def test_removed_difference_sensors_are_cleaned_up(
    hass, mock_config_entry, mock_client
):
    """Difference sensors left in the registry by older versions are removed."""
    mock_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for key in ("temperature_difference", "floor_air_difference"):
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{MOCK_DEVICE_ID}_{key}",
            config_entry=mock_config_entry,
        )

    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    for key in ("temperature_difference", "floor_air_difference"):
        assert (
            registry.async_get_entity_id("sensor", DOMAIN, f"{MOCK_DEVICE_ID}_{key}")
            is None
        ), key
    # The other sensors stay
    _entity_id(hass, "ambient_temperature")


ROOM_ENERGY_ENTITY = "sensor.home_living_room_energy"


def _hours_ago(hours: int):
    """Return the stamp of the TFT bucket covering the hour ``hours`` ago."""
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    # TFT buckets are stamped with the end of the hour they cover
    return hour - timedelta(hours=hours - 1)


def _room_energy(hass: HomeAssistant) -> float:
    """Return the room energy sensor's state in kWh."""
    state = hass.states.get(ROOM_ENERGY_ENTITY)
    assert state is not None
    return float(state.state)


def _energy_bucket(hours: int, value: float):
    """Return the TFT bucket covering the hour ``hours`` ago."""
    return energy_bucket(_hours_ago(hours), value)


def _return_buckets(mock_client, buckets) -> None:
    """Return these buckets on the next energy fetch."""
    mock_client.get_room_energy.side_effect = None
    mock_client.get_room_energy.return_value = buckets


def _buckets(mock_client, *hours_and_values: tuple[int, float]) -> None:
    """Return these buckets (hours ago, Wh) on the next energy fetch."""
    _return_buckets(
        mock_client,
        [_energy_bucket(hours, value) for hours, value in hours_and_values],
    )


async def test_room_energy_sensor(hass, mock_config_entry, mock_client):
    """A room gets an energy total in kWh for the Energy Dashboard."""
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{MOCK_ROOM_ID}_energy"
    )
    assert entity_id == ROOM_ENERGY_ENTITY
    state = hass.states.get(entity_id)
    assert state.attributes["unit_of_measurement"] == "kWh"
    assert state.attributes["device_class"] == "energy"
    assert state.attributes["state_class"] == "total_increasing"
    entry = er.async_get(hass).async_get(entity_id)
    assert entry.device_id is not None


async def test_room_energy_starts_at_zero(hass, mock_config_entry, mock_client):
    """Buckets published before the sensor existed are not counted."""
    _buckets(mock_client, (3, 500.0), (2, 400.0))
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    assert _room_energy(hass) == 0.0


async def test_room_energy_counts_new_buckets(hass, mock_config_entry, mock_client):
    """New hours are added, a grown bucket adds what it grew by."""
    _buckets(mock_client, (3, 500.0))
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    _buckets(mock_client, (3, 600.0), (2, 400.0))
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == pytest.approx(0.5)

    # The same buckets again change nothing
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == pytest.approx(0.5)


async def test_room_energy_never_decreases(hass, mock_config_entry, mock_client):
    """A bucket that comes back lower doesn't lower the total."""
    _buckets(mock_client, (3, 500.0))
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    _buckets(mock_client, (3, 500.0), (2, 400.0))
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    _buckets(mock_client, (3, 100.0), (2, 300.0))
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == pytest.approx(0.4)

    # Growing back to the value counted before adds nothing
    _buckets(mock_client, (3, 500.0), (2, 400.0))
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == pytest.approx(0.4)


async def test_room_energy_keeps_oldest_hour(hass, mock_config_entry, mock_client):
    """The oldest hour of the 48 h window is not counted again at the next poll."""
    _buckets(mock_client, (49, 200.0), (2, 400.0))
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    for _ in range(3):
        await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == 0.0


async def test_room_energy_skips_current_hour(hass, mock_config_entry, mock_client):
    """The bucket of the hour that is still running is counted once complete."""
    _buckets(mock_client)
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    _buckets(mock_client, (0, 250.0))
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == 0.0


async def test_room_energy_keeps_total_when_fetch_fails(
    hass, mock_config_entry, mock_client
):
    """A failed energy request keeps the total; the next one continues."""
    _buckets(mock_client)
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    _buckets(mock_client, (2, 400.0))
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    mock_client.get_room_energy.side_effect = FenixControlResponseError("boom", 500)
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == pytest.approx(0.4)

    _buckets(mock_client, (2, 400.0), (1, 100.0))
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == pytest.approx(0.5)


async def test_room_energy_first_fetch_fails(
    hass, mock_config_entry, mock_client, freezer
):
    """If the first fetch fails, the hours after the sensor was added still count."""
    freezer.move_to("2026-12-01 10:20:00+00:00")
    mock_client.get_room_energy.side_effect = FenixControlResponseError("boom", 500)
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == 0.0

    freezer.move_to("2026-12-01 13:20:00+00:00")
    # 09:00-10:00 was complete when the sensor was added, 10:00-12:00 not
    _buckets(mock_client, (4, 300.0), (3, 200.0), (2, 100.0))
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == pytest.approx(0.3)


async def test_room_energy_restored(hass, mock_config_entry, mock_client):
    """After a restart the total continues and missed buckets are counted."""
    counted = _hours_ago(3) - timedelta(hours=1)
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(ROOM_ENERGY_ENTITY, "5.0"),
                {"total": 5000.0, "counted": {counted.isoformat(): 500.0}},
            )
        ],
    )
    # One hour was published while Home Assistant was off
    _buckets(mock_client, (3, 500.0), (2, 400.0))
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    assert _room_energy(hass) == pytest.approx(5.4)


async def test_room_energy_bucket_offset_changes(hass, mock_config_entry, mock_client):
    """A room changing between WiFi Box only and mixed counts no bucket twice."""
    _buckets(mock_client, (3, 500.0))
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    _buckets(mock_client, (3, 500.0), (2, 400.0))
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == pytest.approx(0.4)

    # Only WiFi Boxes left in the room: its buckets are booked 1 h later
    wifi_box = dataclasses.replace(MOCK_DEVICE, model=WIFI_BOX_DEVICE_TYPE)
    await _refresh(hass, mock_config_entry, mock_client, wifi_box)
    assert _room_energy(hass) == pytest.approx(0.4)

    # And back
    await _refresh(hass, mock_config_entry, mock_client, MOCK_DEVICE)
    assert _room_energy(hass) == pytest.approx(0.4)


# (bucket offset when the first version stored its data, model of the room now)
OFFSET_HISTORY = [
    (ENERGY_BUCKET_OFFSET, MOCK_DEVICE.model),
    (timedelta(0), WIFI_BOX_DEVICE_TYPE),
    # The room changed between WiFi Box only and mixed during the update
    (timedelta(0), MOCK_DEVICE.model),
    (ENERGY_BUCKET_OFFSET, WIFI_BOX_DEVICE_TYPE),
]


def _first_version_restore(hass, total: float, buckets, bucket_offset) -> None:
    """Store restore data as the first version did: keyed by the hour's start."""
    counted = complete_hourly_energy(buckets, bucket_offset)
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(ROOM_ENERGY_ENTITY, str(total / 1000)),
                {
                    "total": total,
                    "counted": {
                        start.isoformat(): value for start, value in counted.items()
                    },
                },
            )
        ],
    )


@pytest.mark.parametrize(("stored_offset", "model"), OFFSET_HISTORY)
async def test_room_energy_restores_first_version(
    hass, mock_config_entry, mock_client, stored_offset, model
):
    """Data stored by the first version is not counted again after an update."""
    buckets = [_energy_bucket(hours, 100.0 + hours) for hours in range(2, 50)]
    _first_version_restore(hass, 5000.0, buckets, stored_offset)
    _return_buckets(mock_client, buckets)
    device = dataclasses.replace(MOCK_DEVICE, model=model)
    await _setup(hass, mock_config_entry, mock_client, device)
    assert _room_energy(hass) == pytest.approx(5.0)

    for _ in range(2):
        await _refresh(hass, mock_config_entry, mock_client, device)
    assert _room_energy(hass) == pytest.approx(5.0)


async def test_room_energy_first_version_then_new_bucket(
    hass, mock_config_entry, mock_client
):
    """After an update, a bucket published since is counted in full."""
    buckets = [_energy_bucket(hours, 100.0 + hours) for hours in range(3, 50)]
    _first_version_restore(hass, 5000.0, buckets, ENERGY_BUCKET_OFFSET)
    _return_buckets(mock_client, [_energy_bucket(2, 400.0), *buckets])
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    assert _room_energy(hass) == pytest.approx(5.4)


async def test_room_energy_unreadable_restore(hass, mock_config_entry, mock_client):
    """Stored data that can't be read starts the total again at 0."""
    mock_restore_cache_with_extra_data(
        hass, [(State(ROOM_ENERGY_ENTITY, "5.0"), {"total": "lots"})]
    )
    _buckets(mock_client, (2, 400.0))
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE)

    assert _room_energy(hass) == 0.0


async def test_room_energy_one_sensor_per_room(hass, mock_config_entry, mock_client):
    """A room with two thermostats has one total, on the lowest device ID."""
    second = dataclasses.replace(MOCK_DEVICE, id=MOCK_DEVICE_ID_2, name="Second")
    await _setup(hass, mock_config_entry, mock_client, second, MOCK_DEVICE)

    registry = er.async_get(hass)
    energy = [
        entry
        for entry in er.async_entries_for_config_entry(
            registry, mock_config_entry.entry_id
        )
        if entry.unique_id.endswith("_energy")
    ]
    assert len(energy) == 1
    device = dr.async_get(hass).async_get(energy[0].device_id)
    assert (DOMAIN, MOCK_DEVICE_ID) in device.identifiers


async def test_room_energy_follows_the_room(hass, mock_config_entry, mock_client):
    """The total stays available while a thermostat is left in the room."""
    second = dataclasses.replace(MOCK_DEVICE, id=MOCK_DEVICE_ID_2, name="Second")
    _buckets(mock_client, (3, 500.0))
    await _setup(hass, mock_config_entry, mock_client, MOCK_DEVICE, second)

    # The thermostat the sensor belongs to leaves, the room keeps the other
    _buckets(mock_client, (3, 500.0), (2, 400.0))
    await _refresh(hass, mock_config_entry, mock_client, second)
    assert _room_energy(hass) == pytest.approx(0.4)

    # After a reload it belongs to the thermostat left and keeps its total
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert _room_energy(hass) == pytest.approx(0.4)
    entry = er.async_get(hass).async_get(ROOM_ENERGY_ENTITY)
    device = dr.async_get(hass).async_get(entry.device_id)
    assert (DOMAIN, MOCK_DEVICE_ID_2) in device.identifiers

    # No thermostat left in the room
    elsewhere = dataclasses.replace(second, room_id="another-room")
    await _refresh(hass, mock_config_entry, mock_client, elsewhere)
    assert hass.states.get(ROOM_ENERGY_ENTITY).state == STATE_UNAVAILABLE


def test_room_energy_forgets_old_hours():
    """Hours that left the polled window are no longer remembered."""
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    old = now - timedelta(days=5)
    data = sensor.RoomEnergyData(total=100.0, counted={old: 100.0})

    data.count({now - timedelta(hours=2): 50.0}, ENERGY_BUCKET_OFFSET)

    assert data.total == pytest.approx(150.0)
    assert list(data.counted) == [now - timedelta(hours=2)]
    assert sensor.RoomEnergyData.from_dict(data.as_dict()) == data


def test_room_energy_keeps_added_until_first_buckets():
    """A restart before the first fetch succeeds keeps when the sensor was added."""
    added = dt_util.utcnow() - timedelta(hours=5)
    data = sensor.RoomEnergyData(added=added)
    assert sensor.RoomEnergyData.from_dict(data.as_dict()) == data

    # The hour that ended before it was added is remembered, the next counted
    data.count({added: 300.0, added + timedelta(hours=1): 200.0}, ENERGY_BUCKET_OFFSET)
    assert data.total == pytest.approx(200.0)
    assert data.added is None
