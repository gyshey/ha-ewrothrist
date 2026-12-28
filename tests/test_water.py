"""Reading the billed water consumption."""

import unittest
from datetime import date

from fakes import FakePortal, load
from test_login import EMAIL, PASSWORD, ROLES, SESSION
from test_metering_points import POWER, accounts, path, points, subject

api = load("const", "api")[1]

USAGE = "/cost-usage/1-7/Vertragspartner/series"


def usage(*periods, unit: str = "m3") -> dict:
    """Billing periods (from, until, water), in the form the portal delivers them."""

    def series(key: str, category: str, label: str, unit: str, values: list) -> dict:
        return {
            "key": key,
            "hardcode": int(key),
            "label": label,
            "categoryKey": category,
            "unit": unit,
            "sign": 1,
            "total": sum(value or 0 for value in values),
            "values": values,
        }

    water = [value for *_, value in periods]
    return {
        "view": "usage",
        "grouping": "term",
        "unit": "kWh",
        "buckets": [
            {"key": until, "from": start, "until": until, "total": 1.0}
            for start, until, _ in periods
        ],
        "categories": [{"key": "group_2", "label": "Wasser", "totals": water}],
        "series": [
            series("2000", "group_1", "Wirkenergie Z1", "kWh", [500.0] * len(periods)),
            series("3000", "group_2", "Wasserbezug", unit, water),
            series("3010", "group_2000", "Abwasser", "m3", water),
        ],
    }


BILLS = usage(
    ("2025-01-01", "2025-06-30", 30),
    ("2025-07-01", "2025-09-30", None),
    ("2025-10-01", "2025-12-31", 12.5),
)


class BilledWater(unittest.IsolatedAsyncioTestCase):
    def ask(self, answer):
        self.portal = FakePortal(
            {
                f"GET {ROLES}": accounts(([subject(7)], ["Vertragspartner"])),
                f"GET {path(7, 'Vertragspartner')}": points((POWER, 1)),
                f"GET {USAGE}": answer,
            }
        )
        client = api.EwrClient(self.portal, EMAIL, PASSWORD, stored=SESSION)
        return client.async_fetch_water(POWER, date(2026, 12, 28))

    async def test_reads_one_value_per_bill(self):
        self.assertEqual(
            await self.ask((200, BILLS)),
            [
                api.WaterBill(date(2025, 1, 1), date(2025, 6, 30), 30.0),
                api.WaterBill(date(2025, 10, 1), date(2025, 12, 31), 12.5),
            ],
        )

    async def test_asks_for_the_consumption_of_the_last_ten_years(self):
        await self.ask((200, BILLS))
        self.assertEqual(
            self.portal.asked("GET", USAGE)[0].params,
            {"view": "usage", "grouping": "term", "from": "2016-01", "until": "2026-12"},
        )

    async def test_an_account_without_water_is_no_error(self):
        only_power = {**BILLS, "series": BILLS["series"][:1]}
        for answer in (only_power, {**BILLS, "buckets": [], "series": []}):
            self.assertEqual(await self.ask((200, answer)), [])

    async def test_an_unknown_format_is_an_outage_instead_of_wrong_consumption(self):
        cases = {
            "other unit": usage(("2025-01-01", "2025-06-30", 30), unit="l"),
            "fewer values than bills": {**BILLS, "buckets": BILLS["buckets"][:2]},
            "bill without dates": {**BILLS, "buckets": [{}, {}, {}]},
            "nothing known at all": {},
        }
        for name, answer in cases.items():
            with self.subTest(name):
                with self.assertRaises(api.EwrConnectionError):
                    await self.ask((200, answer))


if __name__ == "__main__":
    unittest.main()
