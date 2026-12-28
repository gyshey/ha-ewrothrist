"""Client for the EW Rothrist customer portal (kundenportal.ewrothrist.ch).

Since December 2026 the portal is a web app on top of a JSON interface. This
client uses the same requests as the web app:

- ``POST /user/login`` with e-mail and password returns a ``state``. Only
  ``success`` carries a usable token; ``2fa`` wants a code sent by e-mail or
  SMS, ``terms``, ``change`` and ``reset`` need the customer in a browser.
- ``POST /user/2fa`` completes the sign-in with that code.
- ``POST /user/refresh`` renews the token without password and code, but only
  within ten hours after the sign-in. Then the session is over for good.
"""

from __future__ import annotations

import json
import logging
import ssl
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

import aiohttp

from .const import API_URL

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = 60
# Renew the token this long before it expires (the web app does the same).
_RENEW_EARLY_SECONDS = 300

# Wording of the portal, including its own typo in "emailUnkown".
_CREDENTIAL_CODES = {
    "error.user.credentials",
    "error.user.emailUnkown",
    "error.user.passwordWrong",
    "error.user.unknown",
    "error.user.disabled",
}
_WRONG_CODE_CODES = {"error.user.codeWrong", "error.user.codeExpired"}
_LIMIT_CODES = {"error.user.limit", "error.user.retryLimit"}
_CUSTOMER_SYSTEM_DOWN = "error.innosolv.unavailable"
_CREDENTIAL_STATUS = {400, 401, 403, 422}
_REFUSED_TOKEN_STATUS = {401, 419}
_REFUSED_RENEWAL_STATUS = {200, 400, 401, 403, 419, 422}
_BROWSER_STEPS = {"terms": "terms", "change": "password", "reset": "password"}

_DELIVERY_ADDRESS = "Zustelladresse"
_NOT_ELECTRICITY = {2, 3}  # water, gas
_FROM_THE_GRID = "importEnergyTotal"
_HOUR = 60
_WATER = "3000"
_YEARS_OF_BILLS = 10


class EwrAuthError(Exception):
    """The portal refused the credentials."""


class EwrCodeError(EwrAuthError):
    """The one-time code is wrong or expired."""


class EwrTwoFactorError(EwrAuthError):
    """The portal wants a one-time code on top of the password."""

    def __init__(self, channel: str, size: int) -> None:
        super().__init__(f"Portal asks for a code sent by {channel}")
        self.channel = channel
        self.size = size


class EwrActionRequiredError(EwrAuthError):
    """The customer has to do something in the browser first."""

    def __init__(self, step: str) -> None:
        super().__init__(f"Portal requires a step in the browser: {step}")
        self.step = step


class EwrSessionOverError(EwrAuthError):
    """A session is over that only the customer can open again, with a code."""

    def __init__(self, ended: float) -> None:
        super().__init__("The session is over, a new code is needed")
        self.ended = ended  # seconds since 1970


class EwrConnectionError(Exception):
    """Portal not reachable or it returned something unexpected."""


class EwrMaintenanceError(EwrConnectionError):
    """The portal announces maintenance."""


class EwrLimitError(EwrConnectionError):
    """The portal accepts no more attempts for the moment."""


@dataclass(frozen=True, slots=True)
class PortalSession:
    """What it takes to stay signed in. Times are in seconds since 1970."""

    token: str
    token_until: float | None  # None: unknown, use it until it is refused
    refresh: str
    refresh_until: float
    with_code: bool

    def token_is_valid(self) -> bool:
        """Whether the token can still be used for a while."""
        return (
            self.token_until is None
            or time.time() < self.token_until - _RENEW_EARLY_SECONDS
        )

    def is_renewable(self) -> bool:
        """Whether the portal should still accept a renewal."""
        return bool(self.refresh) and time.time() < self.refresh_until


@dataclass(frozen=True, slots=True)
class MeteringPoint:
    """A metering point and the account it belongs to."""

    code: str
    account: str
    role: str


@dataclass(slots=True)
class SlotValue:
    """Consumption in one slot of the load profile."""

    start: datetime  # timezone-aware
    minutes: int
    energy_kwh: float

    @property
    def end(self) -> datetime:
        """End of the slot."""
        return self.start + timedelta(minutes=self.minutes)

    @property
    def power_kw(self) -> float:
        """Average power during the slot."""
        return self.energy_kwh * 60 / self.minutes


@dataclass(frozen=True, slots=True)
class WaterBill:
    """Water used in one billing period."""

    start: date
    until: date  # last day
    volume_m3: float


def _timestamp(value: Any) -> float | None:
    """Turn a time of the portal (text or milliseconds) into seconds."""
    if isinstance(value, (int, float)):
        return value / 1000
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (ValueError, OverflowError):
        return None


def _accounts(answer: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield every account with its roles, the way the web app offers them."""
    for group in answer.get("data") or []:
        roles = group.get("subject_roles") or []
        for subject in group.get("subjects") or []:
            if subject.get("type") == "zusteller":
                yield subject["mandant_subject"], _DELIVERY_ADDRESS
            elif subject.get("type") == "normal":
                for role in roles:
                    if role != _DELIVERY_ADDRESS:
                        yield subject["mandant_subject"], role


def _hours(answer: Any) -> list[SlotValue]:
    """Read the hourly consumption out of an answer of the load profile.

    An hour the portal has no (or not all) values for comes as ``null``.
    Anything unexpected is an outage: no data is better than wrong
    consumption in the statistics.
    """
    try:
        if not answer["series"]:
            return []
        grid = [
            series
            for series in answer["series"]
            if series["key"] == _FROM_THE_GRID and series["variant"] is None
        ]
        if len(grid) != 1 or grid[0]["unit"] != "kWh" or answer["interval"] != _HOUR:
            raise ValueError("no hourly consumption in kWh")
        hours = [
            SlotValue(datetime.fromisoformat(at), _HOUR, float(point["v"]))
            for at, point in zip(answer["axis"], grid[0]["points"], strict=True)
            if point["v"] is not None
        ]
        if any(hour.start.utcoffset() is None for hour in hours):
            raise ValueError("times without offset")
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        raise EwrConnectionError(f"Load profile in an unknown format: {err!r}") from err
    return hours


def _water_bills(answer: Any) -> list[WaterBill]:
    """Read the billed water out of an answer of the consumption page."""
    try:
        bills = []
        for series in answer["series"]:
            if series["key"] != _WATER:
                continue
            if series["unit"] != "m3":
                raise ValueError(f"water in {series['unit']}")
            bills += [
                WaterBill(
                    date.fromisoformat(period["from"]),
                    date.fromisoformat(period["until"]),
                    float(volume),
                )
                for period, volume in zip(answer["buckets"], series["values"], strict=True)
                if volume is not None
            ]
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        raise EwrConnectionError(f"Consumption in an unknown format: {err!r}") from err
    return sorted(bills, key=lambda bill: bill.until)


class EwrClient:
    """Session-holding client for the EW Rothrist portal."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str,
        password: str,
        ssl_context: ssl.SSLContext | None = None,
        *,
        stored: dict[str, Any] | None = None,
        on_session: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Create a client.

        ``on_session`` receives every new session, to be handed back as
        ``stored`` after a restart.
        """
        self._http = session
        self._email = email
        self._password = password
        self._ssl = ssl_context
        self._on_session = on_session
        self._session: PortalSession | None = None
        if stored:
            try:
                self._session = PortalSession(**stored)
            except TypeError:
                _LOGGER.debug("Stored session is not usable")
        self._points: dict[str, MeteringPoint] = {}

    async def async_get_meters(self) -> list[str]:
        """Return the codes of all electricity metering points."""
        await self._async_load_points()
        return list(self._points)

    async def async_fetch_range(
        self, meter: str, start: date, end: date
    ) -> list[SlotValue]:
        """Fetch the hourly consumption from start to end, both included."""
        point = await self._async_point(meter)
        hours: list[SlotValue] = []
        anchor = start
        while anchor <= end:
            answer = await self.async_get(
                f"/load-profile/{point.account}/{point.role}/series",
                {
                    "meteringCode": point.code,
                    "granularity": "week",
                    "interval": _HOUR,
                    "anchor": anchor.isoformat(),
                },
            )
            hours += _hours(answer)
            anchor += timedelta(days=7 - anchor.weekday())  # next Monday
        return [hour for hour in hours if start <= hour.start.date() <= end]

    async def async_fetch_water(self, meter: str, until: date) -> list[WaterBill]:
        """Fetch the water consumption of all billing periods, oldest first.

        The portal has no load profile for water, only what has been billed.
        """
        point = await self._async_point(meter)
        answer = await self.async_get(
            f"/cost-usage/{point.account}/{point.role}/series",
            {
                "view": "usage",
                "grouping": "term",
                "from": f"{until.year - _YEARS_OF_BILLS}-01",
                "until": f"{until:%Y-%m}",
            },
        )
        return _water_bills(answer)

    async def _async_point(self, meter: str) -> MeteringPoint:
        if meter not in self._points:
            await self._async_load_points()
        if (point := self._points.get(meter)) is None:
            raise EwrConnectionError(f"Metering point {meter} is not listed in the portal")
        return point

    async def _async_load_points(self) -> None:
        found: dict[str, MeteringPoint] = {}
        problem = EwrConnectionError("The portal lists no metering point")
        for account, role in _accounts(await self.async_get("/user/current/subject-roles")):
            try:
                answer = await self.async_get(
                    f"/load-profile/{account}/{role}/metering-points"
                )
            except EwrConnectionError as err:
                problem = err
                continue
            for point in answer.get("meteringPoints") or []:
                if point.get("energyType") not in _NOT_ELECTRICITY:
                    code = point["meteringCode"]
                    found.setdefault(code, MeteringPoint(code, account, role))
        if not found:
            raise problem
        self._points = found

    async def async_login(self) -> None:
        """Sign in with e-mail and password."""
        await self._async_check_maintenance()
        await self._async_sign_in(
            "/user/login", {"email": self._email, "password": self._password}
        )

    async def async_submit_code(self, code: str) -> None:
        """Complete the sign-in with the one-time code the portal has sent."""
        await self._async_sign_in(
            "/user/2fa",
            {"email": self._email, "password": self._password, "code": code},
            with_code=True,
        )

    async def async_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """Read from the portal, renewing the session when necessary."""
        for attempt in (1, 2):
            token = await self._async_token(rejected=attempt == 2)
            status, data = await self._async_send("GET", path, params=params, token=token)
            if status == 200:
                return data
            if status not in _REFUSED_TOKEN_STATUS:
                break
            _LOGGER.debug("Portal rejected the session")
        raise EwrConnectionError(
            f"Portal answered {path} with {status} ({data.get('messageCode')})"
        )

    async def _async_token(self, rejected: bool) -> str:
        """Return a usable token, by renewing or signing in if necessary.

        Signing in would send the customer a code nobody asked for. So this
        happens only when the last sign-in did not need one.
        """
        if (session := self._session) is None:
            raise EwrSessionOverError(0.0)
        if session.token_is_valid() and not rejected:
            return session.token
        if session.is_renewable() and await self._async_renew(session):
            return self._session.token
        if session.with_code:
            raise EwrSessionOverError(self._session.refresh_until)
        await self.async_login()
        return self._session.token

    async def _async_renew(self, session: PortalSession) -> bool:
        """Renew the session; False if the portal does not accept it any more."""
        status, data = await self._async_send(
            "POST", "/user/refresh", body={"refresh": session.refresh}
        )
        if status == 200 and data.get("state") == "success":
            self._take_session(data, session)
            return True
        code = data.get("messageCode")
        if status not in _REFUSED_RENEWAL_STATUS or code in {
            *_LIMIT_CODES,
            _CUSTOMER_SYSTEM_DOWN,
        }:
            raise EwrConnectionError(f"Session not renewed ({code or status})")
        _LOGGER.debug("Portal refused to renew the session (%s)", code or status)
        now = time.time()
        self._keep(replace(session, token_until=now, refresh_until=now))
        return False

    async def _async_sign_in(
        self, path: str, body: dict[str, Any], with_code: bool = False
    ) -> None:
        status, data = await self._async_send("POST", path, body=body)
        code = data.get("messageCode")
        if code in _WRONG_CODE_CODES:
            raise EwrCodeError(f"Portal refused the one-time code ({code})")
        if code in _LIMIT_CODES:
            raise EwrLimitError(f"Too many attempts ({code})")
        if code in _CREDENTIAL_CODES or (code is None and status in _CREDENTIAL_STATUS):
            raise EwrAuthError(f"Portal refused the sign-in ({code or status})")
        if status != 200:
            raise EwrConnectionError(f"Sign-in not possible ({code or status})")
        self._take_session(data, PortalSession("", None, "", time.time(), with_code))
        _LOGGER.debug("Signed in to the EW Rothrist portal")

    async def _async_check_maintenance(self) -> None:
        status, data = await self._async_send("GET", "/status")
        maintenance = data.get("maintenance") or {}
        if status == 200 and maintenance.get("enabled"):
            raise EwrMaintenanceError(
                f"Portal is in maintenance until {maintenance.get('end') or 'further notice'}"
            )

    def _take_session(self, data: dict[str, Any], before: PortalSession) -> None:
        """Keep the tokens of a successful sign-in, or say what is missing."""
        state = data.get("state")
        if state == "2fa":
            raise EwrTwoFactorError(data.get("notify") or "email", data.get("size") or 6)
        if state in _BROWSER_STEPS:
            raise EwrActionRequiredError(_BROWSER_STEPS[state])
        if state != "success" or not data.get("token"):
            raise EwrConnectionError(f"Unexpected answer to the sign-in ({state})")
        session = replace(
            before, token=data["token"], token_until=_timestamp(data.get("expire"))
        )
        refresh, refresh_until = data.get("refresh"), _timestamp(data.get("refresh_end"))
        if refresh and refresh_until:
            session = replace(session, refresh=refresh, refresh_until=refresh_until)
        self._keep(session)

    def _keep(self, session: PortalSession) -> None:
        self._session = session
        if self._on_session is not None:
            self._on_session(asdict(session))

    async def _async_send(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        token: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Send one request and return status and decoded answer."""
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        options: dict[str, Any] = {"headers": headers}
        if body is not None:
            options["json"] = body
        if params is not None:
            options["params"] = params
        if self._ssl is not None:
            options["ssl"] = self._ssl
        try:
            async with self._http.request(
                method,
                f"{API_URL}{path}",
                timeout=aiohttp.ClientTimeout(total=_TIMEOUT),
                **options,
            ) as resp:
                status = resp.status
                text = await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise EwrConnectionError(
                f"Portal not reachable: {type(err).__name__} {err}".strip()
            ) from err
        try:
            answer = json.loads(text)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise EwrConnectionError(
                f"Portal answered {path} with {status} but without data"
            )
        return status, answer
