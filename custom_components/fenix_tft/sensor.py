"""Platform for Fenix TFT sensor entities."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any, ClassVar, Self

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfTemperature
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    ENERGY_BUCKET_OFFSET,
    ENERGY_WINDOW,
    HOLIDAY_MODE_DISPLAY_NAMES,
    HOLIDAY_MODE_NONE,
    HVAC_ACTION_HEATING,
    PRESET_MODE_DISPLAY_NAMES,
    PRESET_MODE_OFF,
)
from .entity import FenixTFTEntity
from .helpers import parse_holiday_end
from .statistics import complete_energy_buckets

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback
    from pyfenixcontrol import Device

    from . import FenixTFTConfigEntry
    from .coordinator import FenixTFTCoordinator

_LOGGER = logging.getLogger(__name__)

# Format of the room energy sensor's restore data; the first version had none
ROOM_ENERGY_RESTORE_VERSION = 2

# Sensors dropped in 1.9.0; template helpers can compute them
REMOVED_SENSOR_KEYS = ("_temperature_difference", "_floor_air_difference")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FenixTFTConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Fenix TFT sensor entities from a config entry."""
    _remove_dropped_sensors(hass, entry)
    data = entry.runtime_data
    coordinator = data["coordinator"]

    entities = []

    # One energy total per room, on the room's thermostat with the lowest ID
    room_devices: dict[str, str] = {}
    for device_id, dev in coordinator.data.devices.items():
        if dev.room_id is not None and dev.installation_id is not None:
            room_devices[dev.room_id] = min(
                room_devices.get(dev.room_id, device_id), device_id
            )
    entities.extend(
        FenixRoomEnergySensor(coordinator, device_id, room_id)
        for room_id, device_id in room_devices.items()
    )

    # Create sensors for each device in specific order
    for device_id, dev in coordinator.data.devices.items():
        # Regular sensors (in display order)
        # 1. Daily Energy Consumption (Enabled)
        if dev.room_id is not None and dev.installation_id is not None:
            entities.append(FenixEnergyConsumptionSensor(coordinator, device_id))

        # 2. HVAC state (Enabled)
        if dev.hvac_state is not None:
            entities.append(FenixHvacStateSensor(coordinator, device_id))

        # 3. Preset mode (Enabled)
        if dev.preset_mode is not None:
            entities.append(FenixPresetModeSensor(coordinator, device_id))

        # 4-6. Holiday sensors (Disabled)
        entities.extend(
            (
                FenixHolidayModeSensor(coordinator, device_id),
                FenixHolidayUntilSensor(coordinator, device_id),
                FenixHolidayTargetTempSensor(coordinator, device_id),
            )
        )

        # 7. Ambient temperature (Disabled)
        if dev.room_temperature is not None:
            entities.append(FenixAmbientTempSensor(coordinator, device_id))

        # 8. Target temperature (Disabled)
        if dev.target_temperature is not None:
            entities.append(FenixTargetTempSensor(coordinator, device_id))

        # 9. Floor temperature (Disabled)
        if dev.floor_temperature is not None:
            entities.append(FenixFloorTempSensor(coordinator, device_id))

        # Diagnostic sensors
        entities.append(FenixConnectivitySensor(coordinator, device_id))

    if entities:
        async_add_entities(entities)


def _remove_dropped_sensors(hass: HomeAssistant, entry: FenixTFTConfigEntry) -> None:
    """Remove sensors that are no longer provided from the entity registry."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.domain == "sensor" and entity.unique_id.endswith(REMOVED_SENSOR_KEYS):
            registry.async_remove(entity.entity_id)


class FenixFloorTempSensor(FenixTFTEntity, SensorEntity):
    """Representation of a Fenix TFT floor temperature sensor."""

    _attr_translation_key = "floor_temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: FenixTFTCoordinator, device_id: str) -> None:
        """Initialize a Fenix TFT floor temperature sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_floor_temperature"

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        # Requires coordinator connection and device data with floor_temp
        dev = self._device
        return (
            super().available and dev is not None and dev.floor_temperature is not None
        )

    @property
    def native_value(self) -> float | None:
        """Return the current floor temperature."""
        dev = self._device
        return dev.floor_temperature if dev else None


class FenixAmbientTempSensor(FenixTFTEntity, SensorEntity):
    """Representation of a Fenix TFT ambient/air temperature sensor."""

    _attr_translation_key = "ambient_temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: FenixTFTCoordinator, device_id: str) -> None:
        """Initialize a Fenix TFT ambient temperature sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_ambient_temperature"

    @property
    def native_value(self) -> float | None:
        """Return the current ambient/air temperature."""
        dev = self._device
        return dev.room_temperature if dev else None


class FenixTargetTempSensor(FenixTFTEntity, SensorEntity):
    """Representation of a Fenix TFT target temperature sensor."""

    _attr_translation_key = "target_temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: FenixTFTCoordinator, device_id: str) -> None:
        """Initialize a Fenix TFT target temperature sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_target_temperature"

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        dev = self._device
        return (
            super().available and dev is not None and dev.target_temperature is not None
        )

    @property
    def native_value(self) -> float | None:
        """Return the target temperature."""
        dev = self._device
        return dev.target_temperature if dev else None


class FenixHvacStateSensor(FenixTFTEntity, SensorEntity):
    """Representation of a Fenix TFT HVAC state sensor."""

    _attr_translation_key = "hvac_state"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options: ClassVar[list[str]] = ["idle", "heating", "off"]

    def __init__(self, coordinator: FenixTFTCoordinator, device_id: str) -> None:
        """Initialize a Fenix TFT HVAC state sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_hvac_state"

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        dev = self._device
        return super().available and dev is not None and dev.hvac_state is not None

    @property
    def native_value(self) -> str | None:
        """Return the HVAC state."""
        dev = self._device
        if not dev:
            return None

        hvac_action = dev.hvac_state

        # Not heating is reported as 2 by TFT thermostats (also when the target is
        # reached) and as 0 by the WiFi Box; only the off mode means "off".
        if dev.preset_mode == PRESET_MODE_OFF:
            return "off"
        return "heating" if hvac_action == HVAC_ACTION_HEATING else "idle"


class FenixPresetModeSensor(FenixTFTEntity, SensorEntity):
    """Representation of a Fenix TFT preset mode sensor."""

    _attr_translation_key = "preset_mode"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options: ClassVar[list[str]] = [
        "off",
        "holidays",
        "program",
        "defrost",
        "boost",
        "manual",
    ]

    def __init__(self, coordinator: FenixTFTCoordinator, device_id: str) -> None:
        """Initialize a Fenix TFT preset mode sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_preset_mode"

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        dev = self._device
        return super().available and dev is not None and dev.preset_mode is not None

    @property
    def native_value(self) -> str | None:
        """Return the preset mode."""
        dev = self._device
        if not dev:
            return None

        preset_mode = dev.preset_mode

        # Map numeric preset mode to display name, then to lowercase for enum
        display_name = PRESET_MODE_DISPLAY_NAMES.get(preset_mode)
        return display_name.lower() if display_name else None


class FenixConnectivitySensor(FenixTFTEntity, SensorEntity):
    """Representation of a Fenix TFT connectivity sensor."""

    _attr_translation_key = "connectivity_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: FenixTFTCoordinator, device_id: str) -> None:
        """Initialize a Fenix TFT connectivity sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_connectivity_status"

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return super().available

    @property
    def native_value(self) -> str:
        """Return the connectivity status."""
        dev = self._device

        # If device data is present and coordinator is available, device is connected
        return "connected" if dev is not None and super().available else "disconnected"


class FenixEnergyConsumptionSensor(FenixTFTEntity, SensorEntity):
    """Representation of a Fenix TFT daily energy consumption sensor."""

    _attr_translation_key = "daily_energy_consumption"
    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: FenixTFTCoordinator, device_id: str) -> None:
        """Initialize a Fenix TFT energy consumption sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_daily_energy_consumption"

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        dev = self._device
        return (
            super().available
            and dev is not None
            and dev.room_id is not None
            and dev.installation_id is not None
        )

    @property
    def native_value(self) -> float | None:
        """Return the daily energy consumption."""
        if self._device is None:
            return None
        return self.coordinator.data.daily_energy.get(self._device_id)


@dataclass(slots=True)
class RoomEnergyData(ExtraStoredData):
    """What the room energy sensor has counted, kept over restarts."""

    # Energy counted since the sensor was added (Wh)
    total: float = 0.0
    # Energy counted per bucket still in the polled window, keyed by the
    # bucket's stamp: unlike the hour it covers, the stamp doesn't change when
    # the room's bucket offset does
    counted: dict[datetime, float] = field(default_factory=dict)
    # When the sensor was added, until its first buckets were fetched
    added: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the data as a JSON-serializable dict."""
        return {
            "version": ROOM_ENERGY_RESTORE_VERSION,
            "total": self.total,
            "counted": {
                stamp.isoformat(): value for stamp, value in self.counted.items()
            },
            "added": self.added.isoformat() if self.added is not None else None,
        }

    @classmethod
    def from_dict(cls, restored: dict[str, Any]) -> Self | None:
        """Return the data stored by as_dict, or None if it can't be read."""
        try:
            counted: dict[datetime, float] = {}
            for key, value in restored["counted"].items():
                if (parsed := dt_util.parse_datetime(key)) is None:
                    return None
                if restored.get("version") == ROOM_ENERGY_RESTORE_VERSION:
                    counted[parsed] = float(value)
                    continue
                # The first version keyed by the hour a bucket covers. Its stamp
                # is that hour's start (WiFi Box) or end (TFT), and the room's
                # offset may have changed since: remember it under both, so no
                # bucket is counted twice.
                for stamp in (parsed, parsed + ENERGY_BUCKET_OFFSET):
                    counted[stamp] = max(counted.get(stamp, 0.0), float(value))
            added = None
            if (stored_added := restored.get("added")) is not None and (
                added := dt_util.parse_datetime(stored_added)
            ) is None:
                return None
            return cls(total=float(restored["total"]), counted=counted, added=added)
        except KeyError, TypeError, ValueError, AttributeError:
            return None

    def count(self, buckets: dict[datetime, float], bucket_offset: timedelta) -> None:
        """
        Add the energy of new buckets and what known buckets grew by.

        The first buckets of hours that were complete when the sensor was added
        are only remembered: they were used before the sensor existed. A bucket
        that comes back lower is ignored, so the total never decreases. Buckets
        are forgotten once they lie a full window behind the polled one: the
        oldest bucket of a poll must still be known at the next poll, or it
        would be counted again.
        """
        if self.added is not None:
            self.counted.update(
                (stamp, value)
                for stamp, value in buckets.items()
                if stamp - bucket_offset + timedelta(hours=1) <= self.added
            )
            self.added = None
        for stamp, value in buckets.items():
            previous = self.counted.get(stamp, 0.0)
            if value > previous:
                self.total += value - previous
                self.counted[stamp] = value
        oldest = dt_util.utcnow() - 2 * ENERGY_WINDOW
        self.counted = {
            stamp: value for stamp, value in self.counted.items() if stamp >= oldest
        }


class FenixRoomEnergySensor(FenixTFTEntity, SensorEntity, RestoreEntity):
    """
    Energy used by a room's heating, as a total for the Energy Dashboard.

    Adds each hourly bucket once, when the cloud publishes it. The buckets of
    hours complete when it was added are only remembered, not counted, so the
    total starts at 0 instead of jumping by the energy of the last 48 hours.
    """

    _attr_translation_key = "energy"
    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _attr_suggested_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(
        self, coordinator: FenixTFTCoordinator, device_id: str, room_id: str
    ) -> None:
        """Initialize the energy sensor of a room."""
        super().__init__(coordinator, device_id)
        self._room_id = room_id
        self._attr_unique_id = f"{room_id}_energy"
        self._data = RoomEnergyData()

    async def async_added_to_hass(self) -> None:
        """Restore what was counted, then count the buckets fetched since."""
        await super().async_added_to_hass()
        data = None
        if (restored := await self.async_get_last_extra_data()) is not None:
            data = RoomEnergyData.from_dict(restored.as_dict())
        # A new sensor starts at 0, even if its first fetch fails
        self._data = (
            data if data is not None else RoomEnergyData(added=dt_util.utcnow())
        )
        self._count_buckets()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Count new buckets when the coordinator has fetched them."""
        self._count_buckets()
        super()._handle_coordinator_update()

    def _count_buckets(self) -> None:
        """Count the buckets of the room's latest fetch."""
        room = self.coordinator.data.room_energy.get(self._room_id)
        if room is None or room.buckets is None:
            return  # keep the total until the energy can be fetched again
        self._data.count(
            complete_energy_buckets(room.buckets, room.bucket_offset),
            room.bucket_offset,
        )

    @property
    def available(self) -> bool:
        """Return if the room still has a thermostat, not only this device."""
        return (
            self.coordinator.last_update_success
            and self._room_id in self.coordinator.data.room_energy
        )

    @property
    def extra_restore_state_data(self) -> RoomEnergyData:
        """Return what was counted, to continue from after a restart."""
        return self._data

    @property
    def native_value(self) -> float:
        """Return the energy counted since the sensor was added (Wh)."""
        return self._data.total


def _holiday_mode_name(dev: Device) -> str:
    """
    Return the display name of what an active holiday does.

    H4 only tells that a holiday is active (it reads 2 for every holiday); what
    the holiday does is its configured mode, H3[0]. H4 is the fallback for a
    device that doesn't report H3.
    """
    mode = dev.holiday_mode or dev.active_holiday_mode
    return HOLIDAY_MODE_DISPLAY_NAMES.get(mode, f"Unknown ({mode})")


class FenixHolidayModeSensor(FenixTFTEntity, SensorEntity):
    """Representation of a Fenix TFT holiday mode sensor."""

    _attr_translation_key = "holiday_mode"
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: FenixTFTCoordinator, device_id: str) -> None:
        """Initialize a Fenix TFT holiday mode sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_holiday_mode"

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return super().available and self._device is not None

    @property
    def native_value(self) -> str:
        """
        Return the currently active holiday mode.

        H4 (active_holiday_mode) tells whether a holiday is being applied to
        the device; the mode itself is the configured one, H3[0] (holiday_mode).
        """
        dev = self._device
        none_display = HOLIDAY_MODE_DISPLAY_NAMES.get(HOLIDAY_MODE_NONE, "None")

        if not dev:
            return none_display

        # API field mapping:
        # active_holiday_mode = H4 field: 0 = no holiday, otherwise a holiday is
        #   active (reads 2 for every holiday mode)
        # holiday_mode = H3[0] field: what the holiday does
        #   (0=None, 1=Off, 2=Reduce/Eco, 5=Defrost, 8=Sunday)
        # preset_mode = Cm field
        #   (0=Off, 1=Holidays, 2=Program, 4=Defrost, 5=Boost, 6=Manual)
        # Note: H1 (holiday_start) is unreliable - updated dynamically by API
        active_holiday_mode = dev.active_holiday_mode
        holiday_end = dev.holiday_end
        preset_mode = dev.preset_mode

        _LOGGER.debug(
            "Holiday mode sensor %s: active_holiday_mode=%s, preset_mode=%s, "
            "holiday_end=%s",
            self._device_id,
            active_holiday_mode,
            preset_mode,
            holiday_end,
        )

        # Validate holiday mode is actually active (H4 != HOLIDAY_MODE_NONE)
        if not active_holiday_mode or active_holiday_mode == HOLIDAY_MODE_NONE:
            _LOGGER.debug(
                "Device %s has no active holiday: active_holiday_mode=%s",
                self._device_id,
                active_holiday_mode,
            )
            return none_display

        # Check if holiday end date is valid
        end_dt = parse_holiday_end(holiday_end)
        if not end_dt or dt_util.now() > end_dt:
            _LOGGER.debug(
                "Device %s holiday schedule invalid or expired: end=%s",
                self._device_id,
                holiday_end,
            )
            return none_display

        mode_name = _holiday_mode_name(dev)
        _LOGGER.debug(
            "Device %s has active holiday mode: %s", self._device_id, mode_name
        )
        return mode_name

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        dev = self._device
        if not dev:
            return {}

        active_holiday_mode = dev.active_holiday_mode
        holiday_end = dev.holiday_end
        holiday_target_temp = dev.holiday_target_temperature

        # Check if holiday is currently active based on active_holiday_mode (H4)
        # and end date
        is_active = False
        time_remaining = None

        if (
            active_holiday_mode
            and active_holiday_mode != HOLIDAY_MODE_NONE
            and (end_dt := parse_holiday_end(holiday_end))
        ):
            now = dt_util.now()
            is_active = now <= end_dt

            if is_active:
                remaining = end_dt - now
                days = remaining.days
                hours, remainder = divmod(remaining.seconds, 3600)
                minutes = remainder // 60

                if days > 0:
                    time_remaining = f"{days}d {hours}h"
                elif hours > 0:
                    time_remaining = f"{hours}h {minutes}m"
                else:
                    time_remaining = f"{minutes}m"

        attributes = {
            "is_active": is_active,
            "time_remaining": time_remaining,
        }

        # Add holiday target temperature when in holiday mode
        if is_active and holiday_target_temp is not None:
            attributes["target_temperature"] = holiday_target_temp

        return attributes


class FenixHolidayUntilSensor(FenixTFTEntity, SensorEntity):
    """Representation of a Fenix TFT holiday schedule until sensor."""

    _attr_translation_key = "holiday_schedule_until"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: FenixTFTCoordinator, device_id: str) -> None:
        """Initialize a Fenix TFT holiday schedule until sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_holiday_schedule_until"

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return super().available and self._device is not None

    @property
    def native_value(self) -> datetime | None:
        """
        Return the holiday end datetime if actively in holiday mode.

        Uses H4 (active_holiday_mode) to check if holiday is truly active,
        not just configured.
        """
        dev = self._device
        if not dev:
            return None

        active_holiday_mode = dev.active_holiday_mode
        holiday_end = dev.holiday_end

        _LOGGER.debug(
            "Holiday until sensor %s: active_holiday_mode=%s, end=%s",
            self._device_id,
            active_holiday_mode,
            holiday_end,
        )

        # Check if holiday mode is actually active (H4 != HOLIDAY_MODE_NONE)
        if not active_holiday_mode or active_holiday_mode == HOLIDAY_MODE_NONE:
            _LOGGER.debug(
                "Device %s has no active holiday: active_holiday_mode=%s",
                self._device_id,
                active_holiday_mode,
            )
            return None

        # Parse and return end date
        end_dt = parse_holiday_end(holiday_end)
        if not end_dt:
            _LOGGER.debug("Device %s has no valid holiday end date", self._device_id)
            return None

        _LOGGER.debug("Device %s holiday ends: %s", self._device_id, end_dt)
        return end_dt

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        dev = self._device
        if not dev:
            return {}

        active_holiday_mode = dev.active_holiday_mode
        holiday_end = dev.holiday_end

        # Only show mode if holiday is currently active (H4 != HOLIDAY_MODE_NONE)
        if not active_holiday_mode or active_holiday_mode == HOLIDAY_MODE_NONE:
            return {}

        # Check if holiday has expired
        end_dt = parse_holiday_end(holiday_end)
        if not end_dt or dt_util.now() > end_dt:
            return {}

        return {"mode": _holiday_mode_name(dev)}


class FenixHolidayTargetTempSensor(FenixTFTEntity, SensorEntity):
    """Representation of a Fenix TFT holiday target temperature sensor."""

    _attr_translation_key = "holiday_target_temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: FenixTFTCoordinator, device_id: str) -> None:
        """Initialize a Fenix TFT holiday target temperature sensor."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_holiday_target_temperature"

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return super().available and self._device is not None

    @property
    def native_value(self) -> float | None:
        """
        Return the holiday target temperature if actively in holiday mode.

        Uses H4 (active_holiday_mode) to check if holiday is truly active.
        """
        dev = self._device
        if not dev:
            return None

        active_holiday_mode = dev.active_holiday_mode
        holiday_target_temp = dev.holiday_target_temperature

        # Only show value when holiday is actually active (H4 != HOLIDAY_MODE_NONE)
        return (
            None
            if not active_holiday_mode or active_holiday_mode == HOLIDAY_MODE_NONE
            else holiday_target_temp
        )
