"""Sensors for Regional Water Authority water usage."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import RWaterConfigEntry
from .const import DOMAIN
from .coordinator import (
    RegisterData,
    RWaterCoordinator,
    statistic_id_for,
    unit_for,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class RWaterSensorDescription(SensorEntityDescription):
    """Describes an rwater sensor."""

    value_fn: Callable[[RegisterData], float | datetime | None]
    # Volume sensors take their unit from the register; timestamps do not.
    dynamic_unit: bool = True


SENSORS: tuple[RWaterSensorDescription, ...] = (
    RWaterSensorDescription(
        key="latest_hour",
        translation_key="latest_hour",
        device_class=SensorDeviceClass.WATER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.latest.value if data.latest else None,
    ),
    RWaterSensorDescription(
        key="today",
        translation_key="today",
        device_class=SensorDeviceClass.WATER,
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda data: data.total_for(dt_util.now().date()),
    ),
    RWaterSensorDescription(
        key="yesterday",
        translation_key="yesterday",
        device_class=SensorDeviceClass.WATER,
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda data: data.total_for(dt_util.now().date() - timedelta(days=1)),
    ),
    RWaterSensorDescription(
        key="last_reading",
        translation_key="last_reading",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: data.latest.start if data.latest else None,
        dynamic_unit=False,
    ),
    RWaterSensorDescription(
        key="meter_reading",
        translation_key="meter_reading",
        device_class=SensorDeviceClass.WATER,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: data.meter_reading,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RWaterConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensors, adding any meter that appears later without a reinstall."""
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def _add_new_registers() -> None:
        new = [key for key in (coordinator.data or {}) if key not in known]
        if not new:
            return
        known.update(new)
        _LOGGER.debug("Adding entities for %d register(s)", len(new))
        async_add_entities(
            RWaterSensor(coordinator, key, description) for key in new for description in SENSORS
        )

    _add_new_registers()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_registers))


class RWaterSensor(CoordinatorEntity[RWaterCoordinator], SensorEntity):
    """A single value derived from one meter register."""

    _attr_has_entity_name = True

    entity_description: RWaterSensorDescription

    def __init__(
        self,
        coordinator: RWaterCoordinator,
        register_key: str,
        description: RWaterSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._register_key = register_key
        self._attr_unique_id = f"{register_key}_{description.key}".lower()

        register = coordinator.data[register_key].register
        if description.dynamic_unit:
            self._attr_native_unit_of_measurement = unit_for(register)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, register_key)},
            manufacturer="Regional Water Authority",
            model=register.meter_description or register.service_type,
            name=f"Water meter {register.meter_serial or register.meter_id}",
            serial_number=register.meter_serial or None,
            configuration_url="https://myaccount.rwater.com/",
        )

    @property
    def _data(self) -> RegisterData | None:
        return (self.coordinator.data or {}).get(self._register_key)

    @property
    def available(self) -> bool:
        """Available only while the register is still present on the account."""
        return super().available and self._data is not None

    @property
    def native_value(self) -> float | datetime | None:
        """Return the current value."""
        if (data := self._data) is None:
            return None
        return self.entity_description.value_fn(data)

    @property
    def extra_state_attributes(self) -> dict[str, str | bool | None] | None:
        """Provenance for the reading, including how fresh it is."""
        if (data := self._data) is None:
            return None
        if self.entity_description.key == "meter_reading":
            return {
                "reading_date": (
                    data.meter_reading_date.isoformat() if data.meter_reading_date else None
                )
            }
        attributes: dict[str, str | bool | None] = {
            "statistic_id": statistic_id_for(data.register),
            "meter_id": data.register.meter_id,
            "register_id": data.register.register_id,
        }
        if latest := data.latest:
            attributes["latest_hour_start"] = latest.start.isoformat()
            attributes["is_estimate"] = latest.is_estimate
        return attributes
