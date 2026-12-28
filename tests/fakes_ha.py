"""The few parts of Home Assistant this integration uses, as small fakes.

The recorder fake enforces the same rules as Home Assistant 2026.12 for
imported statistics, so a missing field fails here and not on a live system.
"""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass
from datetime import datetime, time, timezone
from enum import IntEnum
from zoneinfo import ZoneInfo

LOCAL = ZoneInfo("Europe/Zurich")


class HomeAssistantError(Exception):
    pass


class ConfigEntryAuthFailed(HomeAssistantError):
    pass


class UpdateFailed(HomeAssistantError):
    pass


class StatisticMeanType(IntEnum):
    NONE = 0
    ARITHMETIC = 1


class Clock:
    """The current time, adjustable by a test."""

    now = datetime(2026, 12, 28, 17, 30, tzinfo=LOCAL)


class FakeRecorder:
    """Holds hourly statistics the way the recorder does."""

    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        self.rows: dict[datetime, float] = {}  # electricity
        self.water: dict[datetime, float] = {}
        self.metadata: dict[str, dict] = {}
        self.written = 0

    def _table(self, statistic_id: str) -> dict[datetime, float]:
        return self.water if statistic_id.endswith("_water") else self.rows

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def last(self, _hass, number, statistic_id, _convert, types_):
        assert types_ == {"sum"}
        table = self._table(statistic_id)
        newest = sorted(table, reverse=True)[:number]
        rows = [{"start": at.timestamp(), "sum": table[at]} for at in newest]
        return {statistic_id: rows} if rows else {}

    def during(self, _hass, start, end, ids, period, _units, types_):
        assert period == "hour" and types_ == {"sum"}
        (statistic_id,) = ids
        table = self._table(statistic_id)
        rows = [
            {"start": at.timestamp(), "sum": table[at]}
            for at in sorted(table)
            if start <= at and (end is None or at < end)
        ]
        return {statistic_id: rows} if rows else {}

    def add_external(self, _hass, metadata, statistics):
        for key in ("mean_type", "unit_class"):
            if key not in metadata:
                raise HomeAssistantError(f"Statistics metadata must specify {key}")
        assert metadata["source"] == metadata["statistic_id"].split(":")[0]
        for row in statistics:
            self.written += 1
            start = row["start"]
            assert start.tzinfo is not None
            assert (start.minute, start.second, start.microsecond) == (0, 0, 0)
            self._table(metadata["statistic_id"])[start.astimezone(timezone.utc)] = row["sum"]
        self.metadata[metadata["statistic_id"]] = metadata

    def hours(self) -> dict[datetime, float]:
        """Consumption per hour, recomputed from the running sums."""
        result, before = {}, None
        for at in sorted(self.rows):
            if before is not None:
                result[at.astimezone(LOCAL)] = round(self.rows[at] - before, 4)
            before = self.rows[at]
        return result


class DataUpdateCoordinator:
    def __class_getitem__(cls, _item):
        return cls

    def __init__(self, hass, _logger, *, config_entry, name, update_interval):
        self.hass, self.config_entry = hass, config_entry
        self.name, self.update_interval = name, update_interval
        self.data = None

    async def async_config_entry_first_refresh(self):
        self.data = await self._async_update_data()


class Entry:
    def __class_getitem__(cls, _item):
        return cls

    def __init__(self, data: dict | None = None, **options) -> None:
        self.data, self.options = data or {}, options
        self.asked_to_sign_in = 0

    def async_start_reauth(self, _hass):
        self.asked_to_sign_in += 1


class FakeConfigEntries:
    def __init__(self) -> None:
        self.platforms: list[str] = []

    def async_update_entry(self, entry, *, data):
        entry.data = data

    async def async_forward_entry_setups(self, _entry, platforms):
        self.platforms += platforms


class FakeHass:
    """Runs executor jobs directly and remembers which ones there were."""

    def __init__(self, session=None) -> None:
        self.session, self.executor_jobs = session, []
        self.config_entries = FakeConfigEntries()

    async def async_add_executor_job(self, func, *args):
        result = func(*args)
        self.executor_jobs.append((func.__name__, result))
        return result


class ConfigFlow:
    """Returns the outcome of a step instead of showing it."""

    def __init_subclass__(cls, **_kwargs) -> None:
        pass

    async def async_set_unique_id(self, unique_id):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        pass

    def _get_reauth_entry(self):
        return self.entry

    _get_reconfigure_entry = _get_reauth_entry

    def async_show_form(self, *, step_id, data_schema, errors=None):
        return {
            "type": "form",
            "step_id": step_id,
            "data_schema": data_schema,
            "errors": errors or {},
        }

    def async_create_entry(self, *, title, data):
        return {"type": "create_entry", "title": title, "data": data}

    def async_update_reload_and_abort(self, entry, *, data_updates):
        entry.data = {**entry.data, **data_updates}
        return {"type": "abort"}


@dataclass(frozen=True, kw_only=True)
class SensorEntityDescription:
    key: str
    translation_key: str | None = None
    native_unit_of_measurement: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    suggested_display_precision: int | None = None


class CoordinatorEntity:
    def __class_getitem__(cls, _item):
        return cls

    def __init__(self, coordinator) -> None:
        self.coordinator = coordinator


class _Names:
    """Answers every attribute with its lower-case name, like HA's enums."""

    def __getattr__(self, name: str) -> str:
        return name.lower()


class TextSelector:
    """A text field in a dialog, with hints for the browser."""

    def __init__(self, config: dict) -> None:
        self.config = config


def _anything(*_args, **_kwargs):
    """Stand in for the form validation, which is not tested here."""
    return _args[0] if _args else None


def install(recorder: FakeRecorder | None = None) -> None:
    """Register the fakes under Home Assistant's module names."""

    def module(name: str, **members) -> types.ModuleType:
        found = sys.modules.setdefault(name, types.ModuleType(name))
        for key, value in members.items():
            setattr(found, key, value)
        return found

    for name in (
        "homeassistant",
        "homeassistant.components",
        "homeassistant.helpers",
        "homeassistant.util",
    ):
        module(name)
    module(
        "homeassistant.config_entries",
        ConfigEntry=Entry,
        ConfigFlow=ConfigFlow,
        ConfigFlowResult=dict,
        OptionsFlow=object,
        OptionsFlowWithReload=object,
    )
    module(
        "homeassistant.const",
        CONF_CODE="code",
        CONF_EMAIL="email",
        CONF_PASSWORD="password",
        Platform=_Names(),
        UnitOfEnergy=_Names(),
        UnitOfPower=_Names(),
        UnitOfVolume=_Names(),
    )
    module(
        "homeassistant.components.sensor",
        SensorDeviceClass=_Names(),
        SensorEntity=object,
        SensorEntityDescription=SensorEntityDescription,
        SensorStateClass=_Names(),
    )
    module("homeassistant.helpers.device_registry", DeviceInfo=dict)
    module(
        "homeassistant.helpers.selector",
        TextSelector=TextSelector,
        TextSelectorConfig=dict,
        TextSelectorType=_Names(),
    )
    module("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
    module("homeassistant.core", HomeAssistant=object, callback=lambda func: func)
    module(
        "homeassistant.helpers.aiohttp_client",
        async_get_clientsession=lambda hass: hass.session,
    )
    module(
        "voluptuous",
        **dict.fromkeys(
            ("Schema", "Required", "Optional", "All", "Coerce", "Range"), _anything
        ),
    )
    module("homeassistant.exceptions", ConfigEntryAuthFailed=ConfigEntryAuthFailed)
    module(
        "homeassistant.helpers.update_coordinator",
        CoordinatorEntity=CoordinatorEntity,
        DataUpdateCoordinator=DataUpdateCoordinator,
        UpdateFailed=UpdateFailed,
    )
    dt = module(
        "homeassistant.util.dt",
        now=lambda: Clock.now,
        as_utc=lambda value: value.astimezone(timezone.utc),
        as_local=lambda value: value.astimezone(LOCAL),
        utc_from_timestamp=lambda value: datetime.fromtimestamp(value, timezone.utc),
        start_of_local_day=lambda day: datetime.combine(day, time(), LOCAL),
    )
    sys.modules["homeassistant.util"].dt = dt
    module(
        "homeassistant.components.recorder", get_instance=lambda _hass: recorder
    )
    if recorder is None:
        return
    module(
        "homeassistant.components.recorder.models",
        StatisticData=dict,
        StatisticMetaData=dict,
        StatisticMeanType=StatisticMeanType,
    )
    module(
        "homeassistant.components.recorder.statistics",
        async_add_external_statistics=recorder.add_external,
        get_last_statistics=recorder.last,
        statistics_during_period=recorder.during,
    )


