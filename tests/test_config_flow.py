"""The dialogs for setting up and signing in again."""

import json
import unittest

import test_tls  # noqa: F401  provides certifi when it is not installed
from fakes import PACKAGE_DIR, ClientError, FakePortal, load
import fakes_ha
from test_login import EMAIL, READY, ROLES, WANTS_CODE, refused, signed_in, stamp
from test_metering_points import POWER, accounts, path, points, subject

fakes_ha.install()
config_flow = load("const", "api", "tls", "config_flow")[-1]

NEW_PASSWORD = "auch-nicht-das-echte"
HOUSE = {
    f"GET {ROLES}": accounts(([subject(7)], ["Vertragspartner"])),
    f"GET {path(7, 'Vertragspartner')}": points((POWER, 1)),
}
MAINTENANCE = {"enabled": True, "maintenance": {"enabled": True, "end": stamp(30)}}
PROBLEMS = {
    "invalid_auth": {"POST /user/login": refused("error.user.credentials")},
    "too_many_attempts": {"POST /user/login": refused("error.user.limit")},
    "accept_terms": {"POST /user/login": (200, {"state": "terms"})},
    "change_password": {"POST /user/login": (200, {"state": "change"})},
    "maintenance": {"GET /status": (200, MAINTENANCE)},
    "cannot_connect": {"POST /user/login": ClientError("connection reset")},
}
CODE_PROBLEMS = {
    "invalid_code": refused("error.user.codeWrong"),
    "too_many_attempts": refused("error.user.retryLimit"),
    "cannot_connect": (500, {"message": "boom"}),
}


class DialogTest(unittest.IsolatedAsyncioTestCase):
    def open(self, answers, entry=None):
        self.portal = FakePortal(
            {"GET /status": READY, "POST /user/login": signed_in(), **HOUSE, **answers}
        )
        flow = config_flow.EwrConfigFlow()
        flow.hass, flow.entry = fakes_ha.FakeHass(self.portal), entry
        return flow


class SettingUp(DialogTest):
    credentials = {"email": EMAIL.title(), "password": NEW_PASSWORD}

    async def test_creates_an_entry_for_the_metering_point(self):
        flow = self.open({})
        result = await flow.async_step_user(self.credentials)
        self.assertEqual(result["type"], "create_entry")
        session = result["data"].pop("session")
        self.assertIn("refresh-1", session.values())
        self.assertEqual(result["data"], {**self.credentials, "meter": POWER})
        self.assertIn(POWER, result["title"])
        self.assertEqual(flow.unique_id, EMAIL)

    async def test_trusts_the_portal_certificate_without_blocking(self):
        flow = self.open({})
        await flow.async_step_user(self.credentials)
        ((name, context),) = flow.hass.executor_jobs
        self.assertEqual(name, "create_ssl_context")
        self.assertTrue(all(call.ssl is context for call in self.portal.calls))

    async def test_says_what_is_wrong(self):
        for error, answers in PROBLEMS.items():
            with self.subTest(error):
                result = await self.open(answers).async_step_user(self.credentials)
                self.assertEqual((result["type"], result["errors"]), ("form", {"base": error}))


    async def test_asks_for_the_code_and_then_creates_the_entry(self):
        flow = self.open({"POST /user/login": WANTS_CODE, "POST /user/2fa": signed_in()})
        form = await flow.async_step_user(self.credentials)
        self.assertEqual((form["type"], form["step_id"], form["errors"]), ("form", "code", {}))
        result = await flow.async_step_code({"code": " 012345 "})
        self.assertEqual(result["type"], "create_entry")
        self.assertTrue(result["data"]["session"]["with_code"])
        self.assertEqual(self.portal.asked("POST", "/user/2fa")[0].json["code"], "012345")
        self.assertEqual(len(self.portal.asked("POST", "/user/login")), 1)

    async def test_a_problem_with_the_code_allows_another_try(self):
        for error, answer in CODE_PROBLEMS.items():
            with self.subTest(error):
                flow = self.open(
                    {"POST /user/login": WANTS_CODE, "POST /user/2fa": [answer, signed_in()]}
                )
                await flow.async_step_user(self.credentials)
                form = await flow.async_step_code({"code": "111111"})
                self.assertEqual((form["step_id"], form["errors"]), ("code", {"base": error}))
                result = await flow.async_step_code({"code": "222222"})
                self.assertEqual(result["type"], "create_entry")
                self.assertEqual(len(self.portal.asked("POST", "/user/login")), 1)

    async def test_being_asked_for_the_code_again_means_it_was_wrong(self):
        flow = self.open({"POST /user/login": WANTS_CODE, "POST /user/2fa": WANTS_CODE})
        await flow.async_step_user(self.credentials)
        form = await flow.async_step_code({"code": "111111"})
        self.assertEqual((form["step_id"], form["errors"]), ("code", {"base": "invalid_code"}))

    async def test_a_code_is_not_used_twice_when_only_the_next_step_fails(self):
        flow = self.open(
            {
                "POST /user/login": WANTS_CODE,
                "POST /user/2fa": [signed_in(), refused("error.user.codeWrong")],
                f"GET {ROLES}": [(500, {"message": "boom"}), HOUSE[f"GET {ROLES}"]],
            }
        )
        await flow.async_step_user(self.credentials)
        form = await flow.async_step_code({"code": "111111"})
        self.assertEqual(form["errors"], {"base": "cannot_connect"})
        result = await flow.async_step_code({"code": "111111"})
        self.assertEqual(result["type"], "create_entry")


class SigningInAgain(DialogTest):
    def entry(self):
        return fakes_ha.Entry({"email": EMAIL, "password": "alt", "meter": POWER})

    async def test_stores_the_new_password_and_the_session(self):
        entry = self.entry()
        result = await self.open({}, entry).async_step_reauth_confirm({"password": NEW_PASSWORD})
        self.assertEqual(result["type"], "abort")
        self.assertIn("refresh-1", entry.data.pop("session").values())
        self.assertEqual(entry.data, {"email": EMAIL, "password": NEW_PASSWORD, "meter": POWER})

    async def test_only_the_code_is_needed_when_the_password_is_unchanged(self):
        for step in ("reauth_confirm", "reconfigure"):  # asked for, or on one's own
            with self.subTest(step):
                await self.only_the_code(step)

    async def only_the_code(self, step):
        entry = self.entry()
        flow = self.open({"POST /user/login": WANTS_CODE, "POST /user/2fa": signed_in()}, entry)
        form = await getattr(flow, f"async_step_{step}")()
        self.assertEqual((form["type"], form["step_id"]), ("form", step))
        form = await getattr(flow, f"async_step_{step}")({})
        self.assertEqual((form["step_id"], form["errors"]), ("code", {}))
        result = await flow.async_step_code({"code": "012345"})
        self.assertEqual(result["type"], "abort")
        self.assertEqual(self.portal.asked("POST", "/user/login")[0].json["password"], "alt")
        self.assertEqual(entry.data["password"], "alt")
        self.assertTrue(entry.data["session"]["with_code"])

    async def test_keeps_the_old_password_when_something_is_wrong(self):
        for error, answers in PROBLEMS.items():
            with self.subTest(error):
                entry = self.entry()
                flow = self.open(answers, entry)
                result = await flow.async_step_reauth_confirm({"password": NEW_PASSWORD})
                self.assertEqual(result["errors"], {"base": error})
                self.assertEqual(entry.data["password"], "alt")


class PasswordField(DialogTest):
    async def test_the_browser_does_not_fill_in_the_password_of_home_assistant(self):
        """The portal would get it with the next click on OK."""
        entry = fakes_ha.Entry({"email": EMAIL, "password": "alt", "meter": POWER})
        for step in ("user", "reauth_confirm", "reconfigure"):
            with self.subTest(step):
                form = await getattr(self.open({}, entry), f"async_step_{step}")()
                field = form["data_schema"]["password"]
                self.assertEqual(
                    getattr(field, "config", field),
                    {"type": "password", "autocomplete": "new-password"},
                )


class Texts(unittest.TestCase):
    def test_every_message_exists_in_every_language(self):
        def keys(node, prefix=""):
            if not isinstance(node, dict):
                return {prefix}
            return set().union(*(keys(v, f"{prefix}.{k}") for k, v in node.items()))

        texts = {
            name: json.loads((PACKAGE_DIR / name).read_text(encoding="utf-8"))
            for name in ("strings.json", "translations/de.json", "translations/en.json")
        }
        expected = keys(texts["strings.json"])
        for name, content in texts.items():
            with self.subTest(name):
                self.assertEqual(keys(content), expected)
                self.assertEqual(
                    {*PROBLEMS, *CODE_PROBLEMS, "unknown"}, set(content["config"]["error"])
                )
                self.assertEqual(
                    {"user", "code", "reauth_confirm", "reconfigure"},
                    set(content["config"]["step"]),
                )
                self.assertEqual(
                    {"already_configured", "reauth_successful", "reconfigure_successful"},
                    set(content["config"]["abort"]),
                )


if __name__ == "__main__":
    unittest.main()
