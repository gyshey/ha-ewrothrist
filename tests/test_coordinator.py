"""Feeding portal values into the long-term statistics."""

import unittest
from datetime import date, datetime, timedelta, timezone

from fakes import load
import fakes_ha
from fakes_ha import LOCAL, Clock, Entry, FakeRecorder

RECORDER = FakeRecorder()
fakes_ha.install(RECORDER)
api = load("const", "api")[1]
coordinator = load("coordinator")

METER = "CH" + "0" * 28 + "001"


def slots(start: datetime, *energies: float, minutes: int = 15):
    """Consecutive slots, starting at a local time."""
    first = start.astimezone(timezone.utc)
    return [
        api.SlotValue(
            start=(first + timedelta(minutes=minutes * n)).astimezone(LOCAL),
            minutes=minutes,
            energy_kwh=energy,
        )
        for n, energy in enumerate(energies)
    ]


class FakeClient:
    """Answers with the same values every time, or fails."""

    def __init__(self, answer) -> None:
        self.answer, self.asked = answer, []
        self.water, self.asked_water = [], 0

    async def async_fetch_range(self, meter, start, end):
        self.asked.append((meter, start, end))
        if isinstance(self.answer, Exception):
            raise self.answer
        return [slot for slot in self.answer if start <= slot.start.date() <= end]

    async def async_fetch_water(self, _meter, _until):
        self.asked_water += 1
        if isinstance(self.water, Exception):
            raise self.water
        return self.water


def local(*parts) -> datetime:
    return datetime(*parts, tzinfo=LOCAL)


class CoordinatorTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        RECORDER.clear()
        Clock.now = local(2026, 12, 28, 17, 30)

    def store(self, start: datetime, *energies: float, total: float = 100.0):
        """Fill the recorder with consecutive hours; returns the last sum."""
        for slot in slots(start, *energies, minutes=60):
            total += slot.energy_kwh
            RECORDER.rows[slot.start.astimezone(timezone.utc)] = total
        return total

    def build(self, answer, **options):
        self.client = FakeClient(answer)
        return coordinator.EwrCoordinator(None, Entry(**options), self.client, METER)

    async def poll(self, polls, *times: datetime):
        """Update at the given times; returns the periods asked for each time."""
        periods = []
        for Clock.now in times:
            before = len(self.client.asked)
            polls.data = await polls._async_update_data()
            periods.append([(start, end) for _, start, end in self.client.asked[before:]])
        return periods


class ImportStatistics(CoordinatorTest):
    async def test_continues_the_running_sum_of_the_old_portal(self):
        for hour in range(9):  # old portal: 8 December, 00:00 to 08:00
            RECORDER.rows[local(2026, 12, 8, hour).astimezone(timezone.utc)] = 100.0 + hour
        new = slots(local(2026, 12, 8, 8), 0.5, 0.5, 0.5, 0.5, 1.0, 1.0, 1.0, 1.0)
        await self.build(new)._async_update_data()
        hours = RECORDER.hours()
        self.assertEqual(hours[local(2026, 12, 8, 7)], 1.0)
        self.assertEqual(hours[local(2026, 12, 8, 8)], 2.0)  # partial hour completed
        self.assertEqual(hours[local(2026, 12, 8, 9)], 4.0)

    async def test_hours_the_portal_does_not_have_keep_their_consumption(self):
        for hour in range(33):  # 7 December, 00:00 to 8 December, 08:00
            at = local(2026, 12, 7) + timedelta(hours=hour)
            RECORDER.rows[at.astimezone(timezone.utc)] = 101.0 + hour
        new = slots(local(2026, 12, 7, 1), 2.0, 2.0, minutes=60) + slots(
            local(2026, 12, 9, 0), 3.0, 4.0, minutes=60
        )
        await self.build(new)._async_update_data()
        hours = RECORDER.hours()
        self.assertEqual([hours[local(2026, 12, 7, h)] for h in (1, 2, 3)], [2.0, 2.0, 1.0])
        self.assertEqual(hours[local(2026, 12, 8, 8)], 1.0)
        self.assertEqual([hours[local(2026, 12, 9, h)] for h in (0, 1)], [3.0, 4.0])
        self.assertEqual(max(RECORDER.rows.values()), 101.0 + 32 + 2 + 7)

    async def test_continues_after_a_gap_of_several_weeks(self):
        RECORDER.rows[local(2026, 10, 1, 8).astimezone(timezone.utc)] = 500.0
        await self.build(slots(local(2026, 12, 27, 0), 1.5, 2.5, minutes=60))._async_update_data()
        self.assertEqual(sorted(RECORDER.rows.values()), [500.0, 501.5, 504.0])

    async def test_an_hour_that_has_not_changed_is_not_written_again(self):
        self.store(local(2026, 12, 27), *[1.0] * 24, total=0.0)
        await self.build(slots(local(2026, 12, 27), *[1.0] * 24, minutes=60))._async_update_data()
        self.assertEqual(RECORDER.written, 0)
        await self.build(
            slots(local(2026, 12, 27), *[1.0] * 23, 1.5, 2.0, minutes=60)
        )._async_update_data()
        self.assertEqual(RECORDER.written, 2)  # one corrected, one new

    async def test_never_leaves_out_the_time_since_the_last_value(self):
        self.store(local(2026, 6, 1), 1.0)
        await self.build([])._async_update_data()
        self.assertEqual(self.client.asked, [(METER, date(2026, 5, 18), date(2026, 12, 28))])

    async def test_first_run_goes_back_as_far_as_configured(self):
        await self.build([], backfill_days=30)._async_update_data()
        self.assertEqual(self.client.asked, [(METER, date(2026, 11, 28), date(2026, 12, 28))])

    async def test_hourly_and_quarter_hourly_values_can_be_mixed(self):
        mixed = slots(local(2026, 12, 27, 22), 3.0, 2.0, minutes=60) + slots(
            local(2026, 12, 28, 0), 0.25, 0.25, 0.25, 0.25
        )
        await self.build(mixed)._async_update_data()
        self.assertEqual(
            list(RECORDER.hours().items()),
            [(local(2026, 12, 27, 23), 2.0), (local(2026, 12, 28, 0), 1.0)],
        )

    async def test_the_statistic_keeps_its_name_and_unit(self):
        await self.build(slots(local(2026, 12, 28, 0), 0.1))._async_update_data()
        meta = RECORDER.metadata[f"ewrothrist:{METER.lower()}_energy"]
        self.assertEqual((meta["unit_of_measurement"], meta["unit_class"]), ("kWh", "energy"))
        self.assertTrue(meta["has_sum"])

    async def test_nothing_new_changes_nothing(self):
        RECORDER.rows[local(2026, 12, 8, 8).astimezone(timezone.utc)] = 1.0
        data = await self.build([])._async_update_data()
        self.assertEqual(len(RECORDER.rows), 1)
        self.assertEqual(data.data_until, local(2026, 12, 8, 9))

    async def test_without_any_data_the_sensors_stay_empty(self):
        data = await self.build([])._async_update_data()
        self.assertIsNone(data.data_until)
        self.assertIsNone(data.last_power_kw)
        self.assertEqual((data.energy_yesterday_kwh, data.energy_today_kwh), (None, None))


class OlderValues(CoordinatorTest):
    """Values the portal gets weeks or months late."""

    EVENING, NEXT_HOUR = local(2026, 12, 28, 17, 30), local(2026, 12, 28, 18, 30)
    LATER, NEXT_DAY = local(2026, 12, 28, 19, 30), local(2026, 12, 29, 0, 30)

    def setUp(self):
        super().setUp()
        self.store(local(2026, 12, 27), *[1.0] * 24)

    async def test_are_looked_for_once_a_day_but_not_while_home_assistant_starts(self):
        recent = (date(2026, 12, 13), date(2026, 12, 28))
        self.assertEqual(
            await self.poll(self.build([]), self.EVENING, self.NEXT_HOUR, self.LATER, self.NEXT_DAY),
            [
                [recent],
                [recent, (date(2025, 12, 28), date(2026, 12, 12))],
                [recent],
                [(date(2026, 12, 13), date(2026, 12, 29)), (date(2025, 12, 29), date(2026, 12, 12))],
            ],
        )

    async def test_are_not_looked_for_beyond_the_configured_history(self):
        asked = await self.poll(self.build([], backfill_days=10), self.EVENING, self.NEXT_HOUR)
        self.assertEqual([len(periods) for periods in asked], [1, 1])

    async def test_fill_the_gap_they_belong_to(self):
        RECORDER.clear()
        total = self.store(local(2026, 11, 20), *[1.0] * 24)
        self.store(local(2026, 11, 22), *[2.0] * 24 * 30, total=total)
        late = slots(local(2026, 11, 21), *[3.0] * 24, minutes=60)
        await self.poll(self.build(late), self.EVENING, self.NEXT_HOUR)
        hours = RECORDER.hours()
        self.assertEqual(len(hours) + 1, 32 * 24)  # no hour is missing any more
        self.assertEqual(hours[local(2026, 11, 20, 23)], 1.0)
        self.assertEqual({hours[local(2026, 11, 21, h)] for h in range(24)}, {3.0})
        self.assertEqual({v for at, v in hours.items() if at >= local(2026, 11, 22)}, {2.0})

    async def test_do_not_pass_for_the_newest_values(self):
        polls = self.build(slots(local(2026, 9, 18), *[3.0] * 18, minutes=60))
        await self.poll(polls, self.EVENING, self.NEXT_HOUR)
        self.assertEqual(polls.data.data_until, local(2026, 12, 28))
        self.assertIsNone(polls.data.last_power_kw)

    async def test_do_not_get_in_the_way_when_they_cannot_be_read(self):
        polls = self.build(slots(local(2026, 12, 28), 0.5, minutes=60))
        await self.poll(polls, self.EVENING)
        fetch = self.client.async_fetch_range

        async def fails_for_old_days(meter, start, end):
            if end < date(2026, 12, 28):
                raise api.EwrConnectionError("boom")
            return await fetch(meter, start, end)

        self.client.async_fetch_range = fails_for_old_days
        with self.assertLogs(level="WARNING"):
            await self.poll(polls, self.NEXT_HOUR)
        self.assertEqual(polls.data.data_until, local(2026, 12, 28, 1))


class Water(CoordinatorTest):
    BILLS = [
        api.WaterBill(date(2025, 7, 1), date(2025, 12, 31), 30.0),
        api.WaterBill(date(2026, 1, 1), date(2026, 3, 31), 12.5),
    ]
    STATISTIC = f"ewrothrist:{METER.lower()}_water"

    def build(self, answer, water=BILLS, **options):
        polls = super().build(answer, **options)
        self.client.water = water
        return polls

    async def test_every_bill_counts_on_the_last_day_of_its_period(self):
        await self.build([])._async_update_data()
        self.assertEqual(
            {at.astimezone(LOCAL): total for at, total in RECORDER.water.items()},
            {local(2025, 12, 31, 23): 30.0, local(2026, 3, 31, 23): 42.5},
        )
        meta = RECORDER.metadata[self.STATISTIC]
        self.assertEqual((meta["unit_of_measurement"], meta["unit_class"]), ("m³", "volume"))
        self.assertTrue(meta["has_sum"])
        self.assertEqual(RECORDER.rows, {})

    async def test_bills_the_portal_no_longer_shows_stay_in_the_sum(self):
        await self.build([])._async_update_data()
        new = api.WaterBill(date(2026, 4, 1), date(2026, 6, 30), 10.0)
        await self.build([], water=[self.BILLS[1], new])._async_update_data()
        self.assertEqual(sorted(RECORDER.water.values()), [30.0, 42.5, 52.5])

    async def test_is_read_once_a_day(self):
        polls = self.build([])
        await self.poll(polls, local(2026, 12, 28, 17, 30), local(2026, 12, 28, 18, 30))
        self.assertEqual(self.client.asked_water, 1)
        await self.poll(polls, local(2026, 12, 29, 0, 30))
        self.assertEqual(self.client.asked_water, 2)

    async def test_the_last_bill_is_available_for_the_sensor(self):
        polls = self.build([])
        await self.poll(polls, local(2026, 12, 28, 17, 30), local(2026, 12, 28, 18, 30))
        self.assertEqual(polls.data.water, self.BILLS[-1])
        await self.poll(polls := self.build([], water=[]), local(2026, 12, 28, 17, 30))
        self.assertIsNone(polls.data.water)

    async def test_an_outage_does_not_stop_the_electricity(self):
        polls = self.build(slots(local(2026, 12, 28), 0.5, minutes=60))
        await self.poll(polls, local(2026, 12, 28, 17, 30))
        self.client.water = api.EwrConnectionError("boom")
        with self.assertLogs(level="WARNING"):
            await self.poll(polls, local(2026, 12, 29, 0, 30))
        self.assertEqual(polls.data.data_until, local(2026, 12, 28, 1))
        self.assertEqual(polls.data.water, self.BILLS[-1])
        self.client.water = self.BILLS
        await self.poll(polls, local(2026, 12, 29, 1, 30))
        self.assertEqual(self.client.asked_water, 3)  # tried again an hour later


class SessionOver(CoordinatorTest):
    """The portal ends every session ten hours after the code."""

    def over(self, days: float):
        ended = Clock.now - timedelta(days=days)
        return self.build(api.EwrSessionOverError(ended.timestamp()))

    async def test_home_assistant_asks_for_a_code_after_a_month(self):
        for days, asked in ((0, 0), (1, 0), (29.9, 0), (30.1, 1)):
            with self.subTest(days):
                build = self.over(days)
                await build._async_update_data()
                self.assertEqual(build.config_entry.asked_to_sign_in, asked)

    async def test_the_sensors_keep_what_is_known(self):
        self.store(local(2026, 12, 8), 1.0)
        for days in (1, 300):
            with self.subTest(days):
                data = await self.over(days)._async_update_data()
                self.assertEqual(data.data_until, local(2026, 12, 8, 1))
                self.assertIsNone(data.energy_yesterday_kwh)

    async def test_the_last_water_bill_is_still_known_after_a_restart(self):
        self.assertIsNone((await self.over(1)._async_update_data()).water)
        for until, total in (((2025, 12, 31), 30.0), ((2026, 3, 31), 42.5)):
            RECORDER.water[local(*until, 23).astimezone(timezone.utc)] = total
        data = await self.over(1)._async_update_data()
        self.assertEqual(data.water, api.WaterBill(date(2026, 1, 1), date(2026, 3, 31), 12.5))


class SensorValues(CoordinatorTest):
    async def test_last_power_and_daily_totals(self):
        values = slots(local(2026, 12, 27, 0), *[1.0] * 24, minutes=60) + slots(
            local(2026, 12, 28, 0), 0.5, 0.25, 0.1
        )
        data = await self.build(values)._async_update_data()
        self.assertEqual(data.data_until, local(2026, 12, 28, 0, 45))
        self.assertAlmostEqual(data.last_power_kw, 0.4)
        self.assertEqual((data.energy_yesterday_kwh, data.energy_today_kwh), (24.0, 0.85))

    async def test_last_power_stays_while_the_portal_has_nothing_newer(self):
        for minutes, energies in ((60, [1.0] * 24), (15, [0.25] * 94)):
            with self.subTest(minutes=minutes):
                RECORDER.clear()
                known = slots(local(2026, 12, 27), *energies, minutes=minutes)
                polls = self.build(known)
                await self.poll(polls, *[local(2026, 12, 28, 17, 30)] * 2)
                self.assertEqual(polls.data.data_until, known[-1].end)
                self.assertAlmostEqual(polls.data.last_power_kw, 1.0)


class Polling(CoordinatorTest):
    async def test_polls_at_least_twice_within_a_session(self):
        for minutes, expected in ((None, 60), (15, 15), (240, 240), (1440, 240)):
            with self.subTest(minutes):
                options = {"scan_interval_minutes": minutes} if minutes else {}
                interval = self.build([], **options).update_interval
                self.assertEqual(interval, timedelta(minutes=expected))


class Failures(CoordinatorTest):
    async def test_refused_credentials_open_the_sign_in_dialog(self):
        for error in (
            api.EwrAuthError("no"),
            api.EwrTwoFactorError("email", 6),
            api.EwrActionRequiredError("password"),
        ):
            with self.subTest(type(error).__name__):
                with self.assertRaises(fakes_ha.ConfigEntryAuthFailed):
                    await self.build(error)._async_update_data()

    async def test_an_outage_only_skips_one_update(self):
        for error in (api.EwrConnectionError("x"), api.EwrMaintenanceError("y")):
            with self.subTest(type(error).__name__):
                with self.assertRaises(fakes_ha.UpdateFailed):
                    await self.build(error)._async_update_data()


if __name__ == "__main__":
    unittest.main()
