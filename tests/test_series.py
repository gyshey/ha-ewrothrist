"""Reading the hourly consumption of a metering point."""

import unittest
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from fakes import FakePortal, load
from test_login import EMAIL, PASSWORD, ROLES, SESSION
from test_metering_points import POWER, accounts, path, points, subject

api = load("const", "api")[1]

ZURICH = ZoneInfo("Europe/Zurich")
SERIES = "/load-profile/1-7/Vertragspartner/series"


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(), ZURICH).astimezone(timezone.utc)


def series(key: str, values: list) -> dict:
    return {
        "key": key,
        "typeId": 1,
        "labelKey": f"loadProfiler.{key}",
        "variant": None,
        "unit": "kWh",
        "order": 0,
        "axisGroup": "energy",
        "points": [{"v": v, "q": "missing" if v is None else "real"} for v in values],
        "aggregates": {"sum": sum(v or 0 for v in values)},
    }


def week(anchor: str, energy=lambda at: 1.0) -> dict:
    """The week around a day, in the form the portal delivers it."""
    day = date.fromisoformat(anchor)
    monday = day - timedelta(days=day.weekday())
    at, end, hours = midnight(monday), midnight(monday + timedelta(days=7)), []
    while at < end:
        hours.append(at.astimezone(ZURICH))
        at += timedelta(hours=1)
    return {
        "meteringCode": POWER,
        "measure": "energy",
        "sources": ["encontrol"],
        "granularity": "week",
        "interval": 60,
        "from": hours[0].isoformat(),
        "until": (hours[-1] + timedelta(minutes=59, seconds=59)).isoformat(),
        "axis": [hour.isoformat() for hour in hours],
        "series": [
            series("exportEnergy", [99.0] * len(hours)),
            series("importEnergyTotal", [energy(hour) for hour in hours]),
        ],
        "nav": {"prev": None, "next": None},
    }


def client_for(answer):
    portal = FakePortal(
        {
            f"GET {ROLES}": accounts(([subject(7)], ["Vertragspartner"])),
            f"GET {path(7, 'Vertragspartner')}": points((POWER, 1)),
            f"GET {SERIES}": answer,
        }
    )
    return api.EwrClient(portal, EMAIL, PASSWORD, stored=SESSION), portal


def weeks(energy=lambda at: 1.0):
    return lambda call: (200, week(call.params["anchor"], energy))


class LoadProfile(unittest.IsolatedAsyncioTestCase):
    async def test_asks_week_by_week_for_hourly_values(self):
        client, portal = client_for(weeks())
        hours = await client.async_fetch_range(POWER, date(2025, 8, 20), date(2025, 9, 2))
        asked = [call.params for call in portal.asked("GET", SERIES)]
        self.assertEqual(
            [p["anchor"] for p in asked], ["2025-08-20", "2025-08-25", "2025-09-01"]
        )
        for params in asked:
            self.assertEqual(
                (params["meteringCode"], params["granularity"], params["interval"]),
                (POWER, "week", 60),
            )
        self.assertEqual(len(hours), 14 * 24)
        self.assertEqual(hours[0].start, datetime(2025, 8, 20, tzinfo=ZURICH))
        self.assertEqual(hours[-1].start, datetime(2025, 9, 2, 23, tzinfo=ZURICH))

    async def test_reads_the_consumption_from_the_grid_only(self):
        client, _ = client_for(weeks(lambda at: at.hour / 10))
        hours = await client.async_fetch_range(POWER, date(2025, 8, 20), date(2025, 8, 20))
        self.assertEqual([h.energy_kwh for h in hours], [n / 10 for n in range(24)])
        self.assertEqual((hours[23].minutes, hours[23].power_kw), (60, 2.3))

    async def test_missing_values_are_left_out_but_zero_is_a_value(self):
        client, _ = client_for(weeks(lambda at: 0.0 if at.hour < 18 else None))
        hours = await client.async_fetch_range(POWER, date(2025, 9, 18), date(2025, 9, 18))
        self.assertEqual([h.energy_kwh for h in hours], [0.0] * 18)

    async def test_no_hour_is_lost_or_doubled_when_the_clocks_change(self):
        for day, expected in ((date(2024, 10, 27), 25), (date(2025, 3, 30), 23)):
            with self.subTest(day):
                client, _ = client_for(weeks())
                hours = await client.async_fetch_range(POWER, day, day)
                self.assertEqual(len({h.start.timestamp() for h in hours}), expected)

    async def test_a_day_without_any_data_yet_is_no_error(self):
        client, _ = client_for((200, {**week("2026-12-28"), "axis": [], "series": []}))
        self.assertEqual(
            await client.async_fetch_range(POWER, date(2026, 12, 28), date(2026, 12, 28)), []
        )

    async def test_an_unknown_format_is_an_outage_instead_of_wrong_consumption(self):
        good = week("2025-08-20")
        grid = good["series"][1]
        cases = {
            "daily totals": {"interval": 1440},
            "power instead of energy": {"series": [{**grid, "unit": "kW"}]},
            "only other series": {"series": [good["series"][0]]},
            "fewer values than hours": {"series": [{**grid, "points": grid["points"][:-1]}]},
            "time without offset": {"axis": [at[:19] for at in good["axis"]]},
            "text instead of numbers": {
                "series": [{**grid, "points": [{"v": "n/a"} for _ in grid["points"]]}]
            },
            "nothing known at all": {"series": [{}]},
        }
        for name, change in cases.items():
            with self.subTest(name):
                client, _ = client_for((200, {**good, **change}))
                with self.assertRaises(api.EwrConnectionError):
                    await client.async_fetch_range(POWER, date(2025, 8, 20), date(2025, 8, 20))


if __name__ == "__main__":
    unittest.main()
