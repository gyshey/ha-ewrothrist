"""Coordinator: polls the portal and feeds long-term statistics.

The portal delivers its values late. Regular sensor states cannot represent
that - instead the coordinator imports them as external long-term statistics
(``ewrothrist:<meter>_energy`` and ``ewrothrist:<meter>_water``), which the
Energy dashboard picks up retroactively.

Electricity, per refresh:
- the first run uses the configured history. Afterwards the window starts
  OVERLAP_DAYS before the newest imported hour. Once a day the whole history
  is compared again, so values the portal gets months late are found as well.
- the cumulative sum continues from the last statistic before the window.
  Hours the portal has no value for keep the consumption that is already
  stored, so a gap in the portal never makes the sum fall.
- only hours whose sum has changed are written.

Water, once a day: the portal only knows the billed consumption, one value per
billing period. It counts in the last hour of that period.

Once the session is over, the sensors show what is already in the statistics,
and after a while Home Assistant asks the customer to sign in again.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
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
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    EwrAuthError,
    EwrClient,
    EwrConnectionError,
    EwrSessionOverError,
    SlotValue,
    WaterBill,
)
from .const import (
    ASK_FOR_CODE_AFTER_DAYS,
    CONF_BACKFILL_DAYS,
    CONF_SCAN_INTERVAL_MINUTES,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DOMAIN,
    MAX_SCAN_INTERVAL_MINUTES,
    OVERLAP_DAYS,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class EwrData:
    """State exposed to the sensor platform."""

    data_until: datetime | None
    last_power_kw: float | None
    energy_today_kwh: float | None
    energy_yesterday_kwh: float | None
    water: WaterBill | None


def _last_hour(day: date) -> datetime:
    """Return the start of the last hour of a day."""
    next_day = dt_util.start_of_local_day(day + timedelta(days=1))
    return dt_util.as_utc(next_day) - timedelta(hours=1)


class EwrCoordinator(DataUpdateCoordinator[EwrData]):
    """Fetch portal data and maintain external statistics."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: EwrClient,
        meter: str,
    ) -> None:
        minutes = entry.options.get(
            CONF_SCAN_INTERVAL_MINUTES, DEFAULT_SCAN_INTERVAL_MINUTES
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {meter}",
            update_interval=timedelta(minutes=min(minutes, MAX_SCAN_INTERVAL_MINUTES)),
        )
        self.client = client
        self.meter = meter
        self._history = timedelta(
            days=entry.options.get(CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS)
        )
        self._energy = self._statistic("energy", "Verbrauch", "kWh", "energy")
        self._water = self._statistic("water", "Wasser", "m³", "volume")
        self._last_bill: WaterBill | None = None
        self._water_read_on: date | None = None
        self._history_read_on: date | None = None

    def _statistic(
        self, key: str, name: str, unit: str, unit_class: str
    ) -> StatisticMetaData:
        return StatisticMetaData(
            statistic_id=f"{DOMAIN}:{self.meter.lower()}_{key}",
            source=DOMAIN,
            name=f"EW Rothrist {name} {self.meter}",
            unit_of_measurement=unit,
            unit_class=unit_class,
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
        )

    async def _async_update_data(self) -> EwrData:
        try:
            return await self._update()
        except EwrSessionOverError as err:
            over_since = dt_util.utc_from_timestamp(err.ended)
            if dt_util.now() - over_since > timedelta(days=ASK_FOR_CODE_AFTER_DAYS):
                self.config_entry.async_start_reauth(self.hass)
            return await self._known_data()
        except EwrAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except EwrConnectionError as err:
            raise UpdateFailed(str(err)) from err

    async def _update(self) -> EwrData:
        today = dt_util.now().date()
        last_stat_end = await self._newest_statistic_end()
        if last_stat_end is None:
            start = today - self._history
            _LOGGER.info("First import for %s, starting with %s", self.meter, start)
        else:
            newest = dt_util.as_local(last_stat_end - timedelta(hours=1)).date()
            start = newest - timedelta(days=OVERLAP_DAYS)
        slots = await self.client.async_fetch_range(self.meter, start, today)
        slots = await self._older_slots(today, start) + slots
        if slots:
            await self._import_energy(slots)
        await self._update_water(today)
        return self._build_sensor_data(slots, last_stat_end)

    async def _older_slots(self, today: date, end: date) -> list[SlotValue]:
        """Once a day, read the history before the regular window as well.

        This takes a request per week, so not while Home Assistant is starting.
        """
        start = today - self._history
        if self.data is None or self._history_read_on == today or start >= end:
            return []
        self._history_read_on = today
        try:
            return await self.client.async_fetch_range(
                self.meter, start, end - timedelta(days=1)
            )
        except EwrConnectionError as err:
            _LOGGER.warning("History not compared today: %s", err)
            return []

    async def _update_water(self, today: date) -> None:
        if self._water_read_on == today:
            return
        try:
            bills = await self.client.async_fetch_water(self.meter, today)
        except EwrConnectionError as err:
            _LOGGER.warning("Water consumption not available: %s", err)
            return
        self._water_read_on = today
        if bills:
            self._last_bill = bills[-1]
            await self._import(
                self._water, {_last_hour(bill.until): bill.volume_m3 for bill in bills}
            )

    async def _known_data(self) -> EwrData:
        """Return what is in the statistics, without the portal."""
        return EwrData(
            data_until=await self._newest_statistic_end(),
            last_power_kw=None,
            energy_today_kwh=None,
            energy_yesterday_kwh=None,
            water=self._last_bill or await self._stored_bill(),
        )

    async def _newest_statistic_end(self) -> datetime | None:
        """Return the end of the newest imported statistic hour, if any."""
        rows = await self._newest_rows(self._energy, 1)
        return rows[0][0] + timedelta(hours=1) if rows else None

    async def _stored_bill(self) -> WaterBill | None:
        """Return the newest bill, which starts where the one before ended."""
        rows = await self._newest_rows(self._water, 2)
        if len(rows) < 2:
            return None
        (previous, sum_before), (newest, sum_after) = rows
        return WaterBill(
            dt_util.as_local(previous).date() + timedelta(days=1),
            dt_util.as_local(newest).date(),
            round(sum_after - sum_before, 3),
        )

    async def _newest_rows(
        self, metadata: StatisticMetaData, number: int
    ) -> list[tuple[datetime, float]]:
        """Return start and sum of the newest hours, oldest first."""
        stats = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics,
            self.hass,
            number,
            metadata["statistic_id"],
            False,
            {"sum"},
        )
        return sorted(
            (dt_util.utc_from_timestamp(row["start"]), row["sum"] or 0.0)
            for row in stats.get(metadata["statistic_id"]) or []
        )

    async def _stored(
        self, statistic_id: str, window_start: datetime
    ) -> tuple[float, dict[datetime, float]]:
        """Return the sum before the window and the sums stored in it."""

        async def query(start: datetime) -> list:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                start,
                None,
                {statistic_id},
                "hour",
                None,
                {"sum"},
            )
            return stats.get(statistic_id) or []

        # The window normally starts just inside existing statistics, so a
        # short lookback suffices; fall back to the full history for gaps.
        rows = await query(window_start - timedelta(days=7))
        if not rows or rows[0]["start"] >= window_start.timestamp():
            rows = await query(window_start - timedelta(days=3660))

        before, inside = 0.0, {}
        for row in rows:
            hour_start = dt_util.utc_from_timestamp(row["start"])
            if hour_start < window_start:
                before = row["sum"] or 0.0
            else:
                inside[hour_start] = row["sum"] or 0.0
        return before, inside

    async def _import_energy(self, slots: list[SlotValue]) -> None:
        hours: dict[datetime, float] = {}
        for slot in slots:
            hour_start = dt_util.as_utc(slot.start).replace(minute=0, second=0)
            hours[hour_start] = hours.get(hour_start, 0.0) + slot.energy_kwh
        await self._import(self._energy, hours)

    async def _import(
        self, metadata: StatisticMetaData, delivered: dict[datetime, float]
    ) -> None:
        """Merge the consumption per hour into the stored running sum."""
        before, stored = await self._stored(metadata["statistic_id"], min(delivered))
        new_sum = old_sum = before
        statistics: list[StatisticData] = []
        for hour_start in sorted(stored.keys() | delivered.keys()):
            old = stored.get(hour_start)
            if hour_start in delivered:
                new_sum += delivered[hour_start]
            else:
                new_sum += old - old_sum
            if old is None or round(new_sum - old, 4):
                statistics.append(
                    StatisticData(start=hour_start, sum=round(new_sum, 4))
                )
            if old is not None:
                old_sum = old
        if not statistics:
            return

        async_add_external_statistics(self.hass, metadata, statistics)
        _LOGGER.debug(
            "Imported %s hours of %s (%s .. %s)",
            len(statistics),
            metadata["name"],
            statistics[0]["start"],
            statistics[-1]["start"],
        )

    def _build_sensor_data(
        self, slots: list[SlotValue], last_stat_end: datetime | None
    ) -> EwrData:
        last = slots[-1] if slots else None
        if last and last_stat_end and last.end <= last_stat_end - timedelta(hours=1):
            last = None  # only older hours were delivered, newer ones are known
        today = dt_util.now().date()

        def day_total(day: date) -> float | None:
            day_slots = [s for s in slots if s.start.date() == day]
            if not day_slots:
                return None
            return round(sum(s.energy_kwh for s in day_slots), 3)

        return EwrData(
            data_until=last.end if last else last_stat_end,
            last_power_kw=round(last.power_kw, 3) if last else None,
            energy_today_kwh=day_total(today),
            energy_yesterday_kwh=day_total(today - timedelta(days=1)),
            water=self._last_bill,
        )
