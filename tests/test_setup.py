"""Starting the whole integration from a config entry."""

import json
import unittest
from datetime import timedelta, timezone

import test_tls  # noqa: F401  provides certifi when it is not installed
from fakes import PACKAGE_DIR, FakePortal, load
from test_coordinator import RECORDER, local
from fakes_ha import Clock, Entry, FakeHass
from test_login import EMAIL, READY, ROLES, refused, signed_in
from test_metering_points import POWER, accounts, path, points, subject
from test_series import SERIES, weeks
from test_water import BILLS, USAGE

setup = load("const", "api", "tls", "coordinator", "__init__")[-1]
sensor = load("sensor")

OVER = {
    "token": "token-1",
    "token_until": 1.0,
    "refresh": "refresh-1",
    "refresh_until": 9e9,
    "with_code": True,
}


class Setup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        RECORDER.clear()
        Clock.now = local(2026, 12, 28, 17, 30)

    def start(self, answers, session=OVER):
        self.portal = FakePortal(
            {
                "GET /status": READY,
                "POST /user/refresh": signed_in(token="token-2", refresh="refresh-2"),
                f"GET {ROLES}": accounts(([subject(7)], ["Vertragspartner"])),
                f"GET {path(7, 'Vertragspartner')}": points((POWER, 1)),
                f"GET {SERIES}": weeks(),
                f"GET {USAGE}": (200, BILLS),
                **answers,
            }
        )
        self.hass = FakeHass(self.portal)
        self.entry = Entry(
            {"email": EMAIL, "password": "p", "meter": POWER, "session": session}, backfill_days=2
        )
        return setup.async_setup_entry(self.hass, self.entry)

    async def test_continues_the_stored_session_and_keeps_the_renewed_one(self):
        self.assertTrue(await self.start({}))
        self.assertEqual(self.portal.asked("POST", "/user/login"), [])
        self.assertEqual(self.entry.data["session"]["refresh"], "refresh-2")
        self.assertEqual(self.entry.data["password"], "p")
        self.assertEqual(self.hass.config_entries.platforms, ["sensor"])
        self.assertEqual(len(RECORDER.rows), 3 * 24)

    async def test_every_sensor_has_a_value(self):
        await self.start({})
        added = []
        await sensor.async_setup_entry(self.hass, self.entry, added.extend)
        self.assertEqual(
            {s.entity_description.key: s.native_value for s in added},
            {
                "last_power": 1.0,
                "data_until": local(2026, 12, 29),
                "energy_today": 24.0,
                "energy_yesterday": 24.0,
                "water_last_bill": 12.5,
            },
        )
        (water,) = (s for s in added if s.entity_description.key == "water_last_bill")
        self.assertEqual(
            water.extra_state_attributes, {"from": "2025-10-01", "until": "2025-12-31"}
        )

    def test_every_sensor_has_a_name_in_every_language(self):
        for name in ("strings.json", "translations/de.json", "translations/en.json"):
            with self.subTest(name):
                texts = json.loads((PACKAGE_DIR / name).read_text(encoding="utf-8"))
                self.assertEqual(
                    set(texts["entity"]["sensor"]), {s.translation_key for s in sensor.SENSORS}
                )

    async def test_starts_without_a_code_when_the_session_is_over(self):
        RECORDER.rows[local(2026, 12, 8, 8).astimezone(timezone.utc)] = 1.0
        await self.start({"POST /user/refresh": refused("error.token.faulty")})
        self.assertEqual(self.portal.asked("POST", "/user/login"), [])
        self.assertEqual(self.entry.runtime_data.data.data_until, local(2026, 12, 8, 9))
        self.assertEqual(self.entry.asked_to_sign_in, 0)

    async def test_asks_for_the_sign_in_without_contacting_the_portal(self):
        """The password of an older entry belongs to the former portal."""
        long_ago = (Clock.now - timedelta(days=60)).timestamp()
        for session in ({**OVER, "refresh_until": long_ago}, None, {"unknown": 1}):
            with self.subTest(session):
                self.assertTrue(await self.start({}, session))
                self.assertEqual(self.entry.asked_to_sign_in, 1)
                self.assertEqual(self.portal.calls, [])
                self.assertEqual(self.hass.config_entries.platforms, ["sensor"])


if __name__ == "__main__":
    unittest.main()
