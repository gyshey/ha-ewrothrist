"""Signing in to the customer portal and keeping the session alive."""

import json
import time
import unittest
from datetime import datetime, timedelta, timezone

from fakes import ClientError, FakePortal, load

api = load("const", "api")[1]

EMAIL = "kunde@example.com"
PASSWORD = "nicht-das-echte"
READY = (200, {"enabled": True, "reachable": True, "maintenance": {"enabled": False, "end": None}})
ROLES = "/user/current/subject-roles"
NO_ACCOUNTS = (200, {"data": [], "meta": {"subjects": {"max": 1}}})
SESSION = {
    "token": "token-1",
    "token_until": None,
    "refresh": "refresh-1",
    "refresh_until": 9e9,
    "with_code": False,
}
WANTS_CODE = (200, {"state": "2fa", "notify": "email", "size": 6})


def stamp(minutes: float) -> str:
    """Time in the portal's format, relative to now."""
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def signed_in(token="token-1", refresh="refresh-1", valid=60, refreshable=600):
    return (
        200,
        {
            "state": "success",
            "token": token,
            "expire": stamp(valid),
            "refresh": refresh,
            "refresh_end": stamp(refreshable),
            "roles": ["Customer"],
            "ipa": False,
        },
    )


def refused(code, status=401):
    return (status, {"message": "x", "messageCode": code})


def client_for(answers, ssl_context=None, **options):
    portal = FakePortal({"GET /status": READY, **answers})
    return api.EwrClient(portal, EMAIL, PASSWORD, ssl_context, **options), portal


class SignIn(unittest.IsolatedAsyncioTestCase):
    async def test_sends_the_credentials_and_uses_the_token_afterwards(self):
        context = object()
        client, portal = client_for(
            {"POST /user/login": signed_in(), f"GET {ROLES}": NO_ACCOUNTS}, context
        )
        await client.async_login()
        await client.async_get("/user/current/subject-roles")
        login = portal.asked("POST", "/user/login")[0]
        self.assertEqual(login.json, {"email": EMAIL, "password": PASSWORD})
        self.assertIsNone(login.token)
        self.assertEqual(portal.asked("GET", ROLES)[0].token, "Bearer token-1")
        self.assertTrue(all(c.ssl is context for c in portal.calls))

    async def test_refused_credentials_are_an_auth_error_without_the_password(self):
        for status, code in (
            (400, None),
            (401, "error.user.credentials"),
            (401, "error.user.passwordWrong"),
            (403, "error.user.disabled"),
            (404, "error.user.emailUnkown"),
            (422, None),
        ):
            with self.subTest(status=status, code=code):
                client, _ = client_for({"POST /user/login": (status, {"messageCode": code})})
                with self.assertRaises(api.EwrAuthError) as caught:
                    await client.async_login()
                self.assertNotIn(PASSWORD, str(caught.exception))

    async def test_an_outage_is_never_mistaken_for_a_wrong_password(self):
        for answer in (
            (500, {"message": "boom"}),
            (503, "<html>Service unavailable</html>"),
            (429, {"message": "Too many requests"}),
            (401, {"messageCode": "error.user.limit"}),
            (403, {"messageCode": "error.user.retryLimit"}),
            (404, {"messageCode": "errror.notfound", "type": "NotFoundHttpException"}),
            (401, {"messageCode": "error.innosolv.unavailable"}),
            (200, "<!DOCTYPE html><html><body><div id='app'></div></body></html>"),
            ClientError("connection reset"),
            TimeoutError(),
        ):
            with self.subTest(answer=str(answer)[:40]):
                client, _ = client_for({"POST /user/login": answer})
                with self.assertRaises(api.EwrConnectionError) as caught:
                    await client.async_login()
                self.assertNotIsInstance(caught.exception, api.EwrAuthError)

    async def test_a_second_factor_is_reported_with_channel_and_length(self):
        client, _ = client_for({"POST /user/login": WANTS_CODE})
        with self.assertRaises(api.EwrTwoFactorError) as caught:
            await client.async_login()
        self.assertEqual((caught.exception.channel, caught.exception.size), ("email", 6))

    async def test_the_code_completes_the_sign_in(self):
        client, portal = client_for(
            {
                "POST /user/login": WANTS_CODE,
                "POST /user/2fa": signed_in(),
                f"GET {ROLES}": NO_ACCOUNTS,
            }
        )
        with self.assertRaises(api.EwrTwoFactorError):
            await client.async_login()
        await client.async_submit_code("012345")
        await client.async_get(ROLES)
        self.assertEqual(
            portal.asked("POST", "/user/2fa")[0].json,
            {"email": EMAIL, "password": PASSWORD, "code": "012345"},
        )
        self.assertEqual(portal.asked("GET", ROLES)[0].token, "Bearer token-1")
        self.assertEqual(len(portal.asked("POST", "/user/login")), 1)

    async def test_a_wrong_or_expired_code_can_be_told_from_a_wrong_password(self):
        for code in ("error.user.codeWrong", "error.user.codeExpired"):
            with self.subTest(code):
                client, _ = client_for({"POST /user/2fa": refused(code)})
                with self.assertRaises(api.EwrCodeError) as caught:
                    await client.async_submit_code("000000")
                self.assertIsInstance(caught.exception, api.EwrAuthError)
                self.assertNotIn(PASSWORD, str(caught.exception))

    async def test_too_many_attempts_are_named_and_no_wrong_password(self):
        for path in ("/user/login", "/user/2fa"):
            for code in ("error.user.limit", "error.user.retryLimit"):
                with self.subTest(path=path, code=code):
                    client, _ = client_for({f"POST {path}": refused(code)})
                    with self.assertRaises(api.EwrLimitError):
                        if path == "/user/login":
                            await client.async_login()
                        else:
                            await client.async_submit_code("000000")
        self.assertTrue(issubclass(api.EwrLimitError, api.EwrConnectionError))

    async def test_steps_only_the_customer_can_take_are_named(self):
        for state, step in (("terms", "terms"), ("change", "password"), ("reset", "password")):
            with self.subTest(state=state):
                client, _ = client_for({"POST /user/login": (200, {"state": state})})
                with self.assertRaises(api.EwrActionRequiredError) as caught:
                    await client.async_login()
                self.assertEqual(caught.exception.step, step)

    async def test_no_sign_in_while_the_portal_is_in_maintenance(self):
        client, portal = client_for(
            {
                "GET /status": (
                    200,
                    {
                        "enabled": True,
                        "reachable": True,
                        "maintenance": {"enabled": True, "end": stamp(30)},
                    },
                )
            }
        )
        with self.assertRaises(api.EwrMaintenanceError):
            await client.async_login()
        self.assertEqual(portal.asked("POST", "/user/login"), [])
        self.assertTrue(issubclass(api.EwrMaintenanceError, api.EwrConnectionError))


class Session(unittest.IsolatedAsyncioTestCase):
    async def test_never_signs_in_by_itself_without_a_session(self):
        for stored in ({}, {"token": 5}, {"unknown": "x"}, None):
            with self.subTest(stored):
                client, portal = client_for({}, stored=stored)
                with self.assertRaises(api.EwrSessionOverError) as caught:
                    await client.async_get(ROLES)
                self.assertEqual((portal.calls, caught.exception.ended), ([], 0.0))

    async def test_keeps_the_session_while_the_token_is_valid(self):
        client, portal = client_for({"POST /user/login": signed_in(), f"GET {ROLES}": NO_ACCOUNTS})
        await client.async_login()
        for _ in range(3):
            await client.async_get(ROLES)
        self.assertEqual(len(portal.asked("POST", "/user/login")), 1)

    async def test_renews_an_expired_token_without_sending_the_password_again(self):
        client, portal = client_for(
            {
                "POST /user/login": signed_in(valid=-1),
                "POST /user/refresh": signed_in(token="token-2", refresh="refresh-2"),
                f"GET {ROLES}": NO_ACCOUNTS,
            }
        )
        await client.async_login()
        await client.async_get(ROLES)
        self.assertEqual(portal.asked("POST", "/user/refresh")[0].json, {"refresh": "refresh-1"})
        self.assertEqual(portal.asked("GET", ROLES)[0].token, "Bearer token-2")
        self.assertEqual(len(portal.asked("POST", "/user/login")), 1)

    async def test_a_renewal_without_a_new_refresh_token_keeps_the_old_one(self):
        """The web app does the same."""
        renewed = signed_in(token="token-2", valid=-1)
        del renewed[1]["refresh"], renewed[1]["refresh_end"]
        client, portal = client_for(
            {"POST /user/refresh": renewed, f"GET {ROLES}": NO_ACCOUNTS},
            stored={**SESSION, "token_until": 1.0},
        )
        for _ in range(2):
            await client.async_get(ROLES)
        self.assertEqual(
            [call.json for call in portal.asked("POST", "/user/refresh")],
            [{"refresh": "refresh-1"}] * 2,
        )

    async def test_signs_in_again_when_renewing_is_no_longer_possible(self):
        cases = {
            "renewal refused": ([signed_in(valid=-1), signed_in(token="token-3")], (401, {"message": "x"}), 1),
            "renewal period over": ([signed_in(valid=-5, refreshable=-1), signed_in(token="token-3")], (500, {}), 0),
        }
        for name, (logins, refresh, asked) in cases.items():
            with self.subTest(name):
                client, portal = client_for(
                    {
                        "POST /user/login": logins,
                        "POST /user/refresh": refresh,
                        f"GET {ROLES}": NO_ACCOUNTS,
                    }
                )
                await client.async_login()
                await client.async_get(ROLES)
                self.assertEqual(len(portal.asked("POST", "/user/refresh")), asked)
                self.assertEqual(portal.asked("GET", ROLES)[0].token, "Bearer token-3")

    async def test_a_rejected_token_is_renewed_without_the_password(self):
        client, portal = client_for(
            {
                "POST /user/refresh": signed_in(token="token-2", refresh="refresh-2"),
                f"GET {ROLES}": [refused("error.token.faulty"), NO_ACCOUNTS],
            },
            stored=SESSION,
        )
        self.assertEqual(await client.async_get(ROLES), NO_ACCOUNTS[1])
        self.assertEqual([c.token for c in portal.asked("GET", ROLES)], ["Bearer token-1", "Bearer token-2"])
        self.assertEqual(portal.asked("POST", "/user/login"), [])

    async def test_a_rejected_token_leads_to_exactly_one_new_sign_in(self):
        client, portal = client_for(
            {
                "POST /user/login": signed_in(token="token-2"),
                "POST /user/refresh": refused("error.token.faulty"),
                f"GET {ROLES}": [refused("error.token.faulty"), NO_ACCOUNTS],
            },
            stored=SESSION,
        )
        self.assertEqual(await client.async_get(ROLES), NO_ACCOUNTS[1])
        self.assertEqual([c.token for c in portal.asked("GET", ROLES)], ["Bearer token-1", "Bearer token-2"])

    async def test_a_token_that_stays_rejected_is_an_outage_not_a_loop(self):
        client, portal = client_for(
            {
                "POST /user/refresh": signed_in(),
                f"GET {ROLES}": (401, {"message": "no"}),
            },
            stored=SESSION,
        )
        with self.assertRaises(api.EwrConnectionError):
            await client.async_get(ROLES)
        self.assertEqual(len(portal.asked("GET", ROLES)), 2)

    async def test_reads_the_times_as_text_and_as_milliseconds(self):
        """The web app accepts both."""
        for expire in (stamp(60), int((time.time() + 3600) * 1000)):
            with self.subTest(expire):
                kept = []
                answer = signed_in()
                answer[1]["expire"] = answer[1]["refresh_end"] = expire
                client, _ = client_for({"POST /user/login": answer}, on_session=kept.append)
                await client.async_login()
                for key in ("token_until", "refresh_until"):
                    self.assertAlmostEqual(kept[0][key], time.time() + 3600, delta=5)

    async def test_an_unreadable_expiry_does_not_break_the_session(self):
        kept = []
        answer = signed_in()
        answer[1]["expire"] = None
        answer[1]["refresh_end"] = "irgendwann"
        client, _ = client_for(
            {"POST /user/login": answer, f"GET {ROLES}": NO_ACCOUNTS}, on_session=kept.append
        )
        await client.async_login()
        self.assertEqual(await client.async_get(ROLES), NO_ACCOUNTS[1])
        self.assertAlmostEqual(kept[0]["refresh_until"], time.time(), delta=5)

    async def test_an_outage_while_renewing_does_not_cost_the_session(self):
        for outage in (
            (500, {"message": "boom"}),
            (503, "<html>Service unavailable</html>"),
            refused("error.innosolv.unavailable"),
            refused("error.user.limit"),
            ClientError("connection reset"),
        ):
            with self.subTest(str(outage)[:40]):
                client, portal = client_for(
                    {
                        "POST /user/login": signed_in(valid=-1),
                        "POST /user/refresh": [outage, signed_in(token="token-2")],
                        f"GET {ROLES}": NO_ACCOUNTS,
                    }
                )
                await client.async_login()
                with self.assertRaises(api.EwrConnectionError):
                    await client.async_get(ROLES)
                await client.async_get(ROLES)
                self.assertEqual(portal.asked("GET", ROLES)[0].token, "Bearer token-2")
                self.assertEqual(len(portal.asked("POST", "/user/login")), 1)


class StoredSession(unittest.IsolatedAsyncioTestCase):
    """The session survives a restart of Home Assistant."""

    async def stored_after_code(self, **validity) -> dict:
        kept = []
        client, _ = client_for(
            {"POST /user/2fa": signed_in(**validity)}, on_session=kept.append
        )
        await client.async_submit_code("012345")
        return json.loads(json.dumps(kept[-1]))  # what the config entry keeps

    async def test_every_new_session_is_handed_over(self):
        kept = []
        client, _ = client_for(
            {
                "POST /user/login": signed_in(valid=-1),
                "POST /user/refresh": signed_in(token="token-2", refresh="refresh-2"),
                f"GET {ROLES}": NO_ACCOUNTS,
            },
            on_session=kept.append,
        )
        await client.async_login()
        await client.async_get(ROLES)
        self.assertEqual(len(kept), 2)
        self.assertIn("refresh-1", kept[0].values())
        self.assertIn("refresh-2", kept[1].values())
        self.assertFalse([text for text in map(str, kept) if PASSWORD in text])

    async def test_continues_where_it_left_off(self):
        session = await self.stored_after_code()
        client, portal = client_for({f"GET {ROLES}": NO_ACCOUNTS}, stored=session)
        await client.async_get(ROLES)
        self.assertEqual([c.token for c in portal.calls], ["Bearer token-1"])

    async def test_renews_the_stored_session(self):
        session = await self.stored_after_code(valid=-30)
        client, portal = client_for(
            {"POST /user/refresh": signed_in(token="token-2"), f"GET {ROLES}": NO_ACCOUNTS},
            stored=session,
        )
        await client.async_get(ROLES)
        self.assertEqual(portal.asked("GET", ROLES)[0].token, "Bearer token-2")

    async def test_never_requests_a_code_in_the_background(self):
        """Signing in would send the customer an unexpected e-mail."""
        session = await self.stored_after_code(valid=-700, refreshable=-100)
        client, portal = client_for({}, stored=session)
        with self.assertRaises(api.EwrSessionOverError) as caught:
            await client.async_get(ROLES)
        self.assertEqual(portal.calls, [])
        self.assertAlmostEqual(caught.exception.ended, time.time() - 100 * 60, delta=5)
        self.assertIsInstance(caught.exception, api.EwrAuthError)

    async def test_a_session_the_portal_has_ended_early_stays_over(self):
        kept = []
        client, portal = client_for(
            {"POST /user/refresh": refused("error.token.faulty")},
            stored=await self.stored_after_code(valid=-30),
            on_session=kept.append,
        )
        with self.assertRaises(api.EwrSessionOverError) as first:
            await client.async_get(ROLES)
        self.assertAlmostEqual(first.exception.ended, time.time(), delta=5)
        client, portal = client_for({}, stored=json.loads(json.dumps(kept[-1])))
        with self.assertRaises(api.EwrSessionOverError) as second:
            await client.async_get(ROLES)
        self.assertEqual(second.exception.ended, first.exception.ended)
        self.assertEqual(portal.calls, [])

    async def test_the_need_for_a_code_is_remembered_after_renewing(self):
        kept = []
        session = await self.stored_after_code(valid=-30)
        client, _ = client_for(
            {"POST /user/refresh": signed_in(valid=-30, refreshable=-1), f"GET {ROLES}": NO_ACCOUNTS},
            stored=session,
            on_session=kept.append,
        )
        await client.async_get(ROLES)
        client, portal = client_for({}, stored=kept[-1])
        with self.assertRaises(api.EwrAuthError):
            await client.async_get(ROLES)
        self.assertEqual(portal.calls, [])


if __name__ == "__main__":
    unittest.main()
