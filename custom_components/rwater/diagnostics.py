"""Diagnostics support for Regional Water Authority."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from . import RWaterConfigEntry
from .coordinator import statistic_id_for

TO_REDACT = {CONF_PASSWORD, CONF_USERNAME, "account_name", "meter_serial"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: RWaterConfigEntry
) -> dict[str, Any]:
    """Return diagnostics, with credentials and identifying details removed."""
    coordinator = entry.runtime_data
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "registers": [
            async_redact_data(
                {
                    "account_id": data.register.account_id,
                    "account_name": data.register.account_name,
                    "service_id": data.register.service_id,
                    "service_type": data.register.service_type,
                    "meter_id": data.register.meter_id,
                    "meter_serial": data.register.meter_serial,
                    "meter_description": data.register.meter_description,
                    "register_id": data.register.register_id,
                    "unit": data.register.unit,
                    "min_date": str(data.register.min_date),
                    "statistic_id": statistic_id_for(data.register),
                    "hours_loaded": len(data.hourly),
                    "latest_hour": str(data.latest.start) if data.latest else None,
                    "latest_value": data.latest.value if data.latest else None,
                    "meter_reading": data.meter_reading,
                },
                TO_REDACT,
            )
            for data in (coordinator.data or {}).values()
        ],
    }
