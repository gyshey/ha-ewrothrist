"""Finding the metering point of the customer in the portal."""

import unittest
from datetime import date

from fakes import FakePortal, load
from test_login import EMAIL, PASSWORD, ROLES, SESSION

api = load("const", "api")[1]

POWER = "CH" + "0" * 28 + "001"
OTHER = "CH" + "0" * 28 + "002"


def subject(number: int, kind: str = "normal") -> dict:
    return {"mandant_subject": f"1-{number}", "subject_id": number, "type": kind}


def accounts(*groups) -> tuple[int, dict]:
    return (
        200,
        {
            "data": [{"subjects": s, "subject_roles": r} for s, r in groups],
            "meta": {"subjects": {"max": 5}},
        },
    )


def points(*entries) -> tuple[int, dict]:
    return (
        200,
        {
            "meteringPoints": [
                {"meteringCode": code, "label": "Haus", "energyType": kind}
                for code, kind in entries
            ]
        },
    )


def path(number: int, role: str) -> str:
    return f"/load-profile/1-{number}/{role}/metering-points"


def client_for(answers):
    portal = FakePortal(answers)
    return api.EwrClient(portal, EMAIL, PASSWORD, stored=SESSION), portal


class MeteringPoints(unittest.IsolatedAsyncioTestCase):
    async def test_lists_electricity_only(self):
        client, _ = client_for(
            {
                f"GET {ROLES}": accounts(([subject(7)], ["Vertragspartner"])),
                f"GET {path(7, 'Vertragspartner')}": points(("WASSER", 2), ("GAS", 3), (POWER, None)),
            }
        )
        self.assertEqual(await client.async_get_meters(), [POWER])

    async def test_uses_the_same_role_as_the_web_app(self):
        client, portal = client_for(
            {
                f"GET {ROLES}": accounts(
                    ([subject(7), subject(8, "zusteller"), subject(9, "disabled")],
                     ["Zustelladresse", "Vertragspartner"])
                ),
                f"GET {path(7, 'Vertragspartner')}": points((POWER, 1)),
                f"GET {path(8, 'Zustelladresse')}": points((OTHER, 1), (POWER, 1)),
            }
        )
        self.assertEqual(await client.async_get_meters(), [POWER, OTHER])
        self.assertFalse([c for c in portal.calls if "1-9" in c.path])

    async def test_an_account_without_load_profile_does_not_hide_the_others(self):
        client, _ = client_for(
            {
                f"GET {ROLES}": accounts(
                    ([subject(7)], ["Vermieter"]), ([subject(8)], ["Vertragspartner"])
                ),
                f"GET {path(7, 'Vermieter')}": (403, {"messageCode": "error.user.nopermission"}),
                f"GET {path(8, 'Vertragspartner')}": points((POWER, 1)),
            }
        )
        self.assertEqual(await client.async_get_meters(), [POWER])

    async def test_an_outage_is_reported_instead_of_an_empty_list(self):
        client, _ = client_for(
            {
                f"GET {ROLES}": accounts(([subject(7)], ["Vertragspartner"])),
                f"GET {path(7, 'Vertragspartner')}": (500, {"message": "boom"}),
            }
        )
        with self.assertRaises(api.EwrConnectionError):
            await client.async_get_meters()

    async def test_no_metering_point_at_all_is_an_error(self):
        client, _ = client_for({f"GET {ROLES}": accounts(([], []))})
        with self.assertRaises(api.EwrConnectionError):
            await client.async_get_meters()

    async def test_a_meter_that_is_not_in_the_portal_is_named_as_the_problem(self):
        client, portal = client_for(
            {
                f"GET {ROLES}": accounts(([subject(7)], ["Vertragspartner"])),
                f"GET {path(7, 'Vertragspartner')}": points((OTHER, 1)),
            }
        )
        with self.assertRaisesRegex(api.EwrConnectionError, "not listed"):
            await client.async_fetch_range(POWER, date(2026, 12, 28), date(2026, 12, 28))
        self.assertFalse([c for c in portal.calls if c.path.endswith("/series")])


if __name__ == "__main__":
    unittest.main()
