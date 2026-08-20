"""Polling and long-term statistics for Regional Water Authority usage."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import VolumeConverter

from .api import (
    HourlyBucket,
    Register,
    RWaterAuthError,
    RWaterClient,
    RWaterError,
    RWaterMfaRequired,
)
from .const import (
    BACKFILL_REQUEST_DELAY,
    CONF_BACKFILL_DAYS,
    CONF_LOOKBACK_DAYS,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DISCOVERY_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

# API unit code -> a unit the water dashboard accepts.
UNIT_MAP = {
    "CF": UnitOfVolume.CUBIC_FEET,
    "CCF": UnitOfVolume.CENTUM_CUBIC_FEET,
    "M3": UnitOfVolume.CUBIC_METERS,
    "CM": UnitOfVolume.CUBIC_METERS,
    "GAL": UnitOfVolume.GALLONS,
    "L": UnitOfVolume.LITERS,
    "LTR": UnitOfVolume.LITERS,
}


def statistic_id_for(register: Register) -> str:
    """External statistics are namespaced by the integration domain."""
    return f"{DOMAIN}:{register.key.lower()}_water_consumption"


def unit_for(register: Register) -> str | None:
    """Translate the API's unit code, or ``None`` if it is not dashboard-compatible."""
    unit = UNIT_MAP.get((register.unit or "").upper())
    if unit is None:
        _LOGGER.warning(
            "Meter %s reports usage in %r, which the water dashboard cannot accept; "
            "statistics for it will be skipped. Please report this unit",
            register.meter_id,
            register.unit,
        )
    return unit


@dataclass
class RegisterData:
    """Everything the entities need for one register."""

    register: Register
    hourly: dict[datetime, HourlyBucket] = field(default_factory=dict)
    meter_reading: float | None = None
    meter_reading_date: datetime | None = None

    @property
    def latest(self) -> HourlyBucket | None:
        """The most recent hour that actually has a reading."""
        return self.hourly[max(self.hourly)] if self.hourly else None

    def total_for(self, day: date) -> float | None:
        """Sum of the hours reported so far for a local calendar day."""
        values = [b.value for start, b in self.hourly.items() if start.date() == day]
        return round(sum(values), 3) if values else None


class RWaterCoordinator(DataUpdateCoordinator[dict[str, RegisterData]]):
    """Polls usage, keeps entities fed, and writes long-term statistics."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: RWaterClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=DEFAULT_SCAN_INTERVAL,
        )
        self.client = client
        self._backfill_task: asyncio.Task | None = None
        self._backfilled: set[str] = set()
        self._backfill_done: set[str] = set()
        self._registers: list[Register] = []
        self._registers_at: datetime | None = None

    @property
    def _lookback_days(self) -> int:
        return self.config_entry.options.get(CONF_LOOKBACK_DAYS, DEFAULT_LOOKBACK_DAYS)

    @property
    def _backfill_days(self) -> int:
        return self.config_entry.options.get(
            CONF_BACKFILL_DAYS,
            self.config_entry.data.get(CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS),
        )

    async def _async_discover(self) -> list[Register]:
        """Discovered meters, cached and re-walked once per DISCOVERY_INTERVAL."""
        now = dt_util.utcnow()
        if self._registers and self._registers_at and now - self._registers_at < DISCOVERY_INTERVAL:
            return self._registers

        registers = await self.client.async_discover()
        if registers:
            self._registers = registers
            self._registers_at = now
        return registers or self._registers

    async def _async_readings(self, registers: list[Register]) -> dict[str, tuple[float, datetime]]:
        """Latest billed meter index per register."""
        readings: dict[str, tuple[float, datetime]] = {}
        for register in registers:
            if reading := await self.client.async_latest_meter_reading(register):
                readings[register.key] = reading
        return readings

    async def _async_update_data(self) -> dict[str, RegisterData]:
        try:
            registers = await self._async_discover()
        except RWaterMfaRequired as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except RWaterAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except RWaterError as err:
            raise UpdateFailed(str(err)) from err

        if not registers:
            raise UpdateFailed("no active water meters were found on this account")

        today = dt_util.now().date()
        days = [today - timedelta(days=offset) for offset in range(self._lookback_days)]

        try:
            readings = await self._async_readings(registers)
        except RWaterAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except RWaterError as err:
            raise UpdateFailed(str(err)) from err

        result: dict[str, RegisterData] = {}
        for register in registers:
            data = RegisterData(register=register)
            try:
                for day in days:
                    for bucket in await self.client.async_hourly_usage(
                        register, day, dt_util.DEFAULT_TIME_ZONE
                    ):
                        data.hourly[bucket.start] = bucket
            except RWaterAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except RWaterError as err:
                raise UpdateFailed(str(err)) from err

            if reading := readings.get(register.key):
                data.meter_reading, data.meter_reading_date = reading

            result[register.key] = data
            if data.hourly and register.key in self._backfill_done:
                await self._async_write_statistics(register, list(data.hourly.values()))

        self._schedule_backfill(registers)
        return result

    # ------------------------------------------------------------------- statistics

    async def _async_write_statistics(
        self, register: Register, buckets: list[HourlyBucket], baseline: float | None = None
    ) -> float:
        """Insert hourly buckets as external statistics, returning the final sum.

        Rows are keyed by start time, so re-writing a day updates it in place. Writes
        are queued on the recorder rather than committed, so a caller writing several
        batches in sequence must thread ``baseline`` through instead of reading it back.
        """
        if not buckets:
            return baseline or 0.0
        if (unit := unit_for(register)) is None:
            return baseline or 0.0
        buckets = sorted(buckets, key=lambda bucket: bucket.start)
        statistic_id = statistic_id_for(register)

        if baseline is None:
            baseline = await self._async_sum_before(statistic_id, buckets[0].start)

        running = baseline
        rows: list[StatisticData] = []
        for bucket in buckets:
            running += bucket.value
            rows.append(StatisticData(start=bucket.start, state=bucket.value, sum=running))

        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{register.meter_serial or register.meter_id} water consumption",
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_class=VolumeConverter.UNIT_CLASS,
            unit_of_measurement=unit,
        )
        async_add_external_statistics(self.hass, metadata, rows)
        _LOGGER.debug(
            "Wrote %d hourly statistics for %s ending %s (sum %s)",
            len(rows),
            statistic_id,
            rows[-1]["start"],
            running,
        )
        return running

    async def _async_sum_before(self, statistic_id: str, when: datetime) -> float:
        """Running sum immediately before ``when``, so re-writes stay continuous."""
        recorder = get_instance(self.hass)

        last = await recorder.async_add_executor_job(
            get_last_statistics, self.hass, 1, statistic_id, True, {"sum"}
        )
        rows = (last or {}).get(statistic_id) or []
        if not rows:
            return 0.0
        if rows[0]["start"] < when.timestamp():
            return float(rows[0].get("sum") or 0.0)

        # Rewriting history: find the last row preceding this batch.
        previous = await recorder.async_add_executor_job(
            statistics_during_period,
            self.hass,
            when - timedelta(days=45),
            when,
            {statistic_id},
            "hour",
            None,
            {"sum"},
        )
        window = (previous or {}).get(statistic_id) or []
        return float(window[-1].get("sum") or 0.0) if window else 0.0

    # --------------------------------------------------------------------- backfill

    def _schedule_backfill(self, registers: list[Register]) -> None:
        """Kick off history loading once per register, in the background."""
        pending = [r for r in registers if r.key not in self._backfilled]
        if not pending or (self._backfill_task and not self._backfill_task.done()):
            return
        for register in pending:
            self._backfilled.add(register.key)
        self._backfill_task = self.config_entry.async_create_background_task(
            self.hass, self._async_backfill(pending), f"{DOMAIN}_backfill"
        )

    async def _async_backfill(self, registers: list[Register]) -> None:
        """Write the whole series, oldest first, in one ordered pass.

        The range runs to today inclusive rather than stopping where stored data
        begins: the running sum has to be continuous across the join, and only one
        writer can own it. The regular poll defers to this until it finishes.
        """
        requested = self._backfill_days
        today = dt_util.now().date()

        for register in registers:
            statistic_id = statistic_id_for(register)
            # 0 means "as far back as this account allows".
            target = register.min_date if requested == 0 else today - timedelta(days=requested)
            if register.min_date and target and target < register.min_date:
                target = register.min_date
            if target is None:
                _LOGGER.debug("No backfill floor available for %s", statistic_id)
                self._backfill_done.add(register.key)
                continue

            # Already covered back to the target, so the stored series is coherent and
            # the poll can keep the tail up to date on its own.
            oldest = await self._async_oldest_statistic(statistic_id, target)
            if oldest and oldest.date() <= target:
                _LOGGER.debug("History for %s already reaches %s", statistic_id, target)
                self._backfill_done.add(register.key)
                continue

            _LOGGER.info(
                "Backfilling %d day(s) of history for %s (%s to %s)",
                (today - target).days + 1,
                statistic_id,
                target,
                today,
            )
            running = await self._async_sum_before(statistic_id, dt_util.start_of_local_day(target))
            written = 0
            day = target
            while day <= today:
                try:
                    buckets = await self.client.async_hourly_usage(
                        register, day, dt_util.DEFAULT_TIME_ZONE
                    )
                except RWaterError as err:
                    _LOGGER.warning("Backfill stopped at %s: %s", day, err)
                    return
                if buckets:
                    running = await self._async_write_statistics(register, buckets, running)
                    written += len(buckets)
                day += timedelta(days=1)
                await asyncio.sleep(BACKFILL_REQUEST_DELAY)
            self._backfill_done.add(register.key)
            _LOGGER.info("Backfill for %s complete: %d hourly values", statistic_id, written)

    async def _async_oldest_statistic(self, statistic_id: str, since: date) -> datetime | None:
        """Earliest stored statistic at or after ``since``, read as daily rollups."""
        recorder = get_instance(self.hass)
        rows = await recorder.async_add_executor_job(
            statistics_during_period,
            self.hass,
            dt_util.start_of_local_day(since),
            None,
            {statistic_id},
            "day",
            None,
            {"sum"},
        )
        window = (rows or {}).get(statistic_id) or []
        if not window:
            return None
        return dt_util.utc_from_timestamp(window[0]["start"])
