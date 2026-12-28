"""Fakes that let the tests run without Home Assistant, aiohttp or a network."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent.parent / "custom_components/ewrothrist"


class ClientError(Exception):
    """Stand-in for aiohttp.ClientError."""


class ClientTimeout:
    """Stand-in for aiohttp.ClientTimeout."""

    def __init__(self, total: float | None = None) -> None:
        self.total = total


def _install_aiohttp() -> None:
    module = types.ModuleType("aiohttp")
    module.ClientError = ClientError
    module.ClientTimeout = ClientTimeout
    module.ClientSession = object
    sys.modules["aiohttp"] = module


def load(*names: str):
    """Import modules of the integration without running its __init__."""
    if "aiohttp" not in sys.modules:
        _install_aiohttp()
    if "ewrothrist" not in sys.modules:
        package = types.ModuleType("ewrothrist")
        package.__path__ = [str(PACKAGE_DIR)]
        sys.modules["ewrothrist"] = package
    loaded = []
    for name in names:
        full = f"ewrothrist.{name}"
        if full not in sys.modules:
            spec = importlib.util.spec_from_file_location(
                full, PACKAGE_DIR / f"{name}.py"
            )
            module = importlib.util.module_from_spec(spec)
            sys.modules[full] = module
            spec.loader.exec_module(module)
            if name == "__init__":
                package = sys.modules["ewrothrist"]
                for key, value in vars(module).items():
                    if not key.startswith("__"):
                        setattr(package, key, value)
        loaded.append(sys.modules[full])
    return loaded[0] if len(loaded) == 1 else loaded


class _Response:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body

    async def text(self) -> str:
        return self._body

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *exc) -> bool:
        return False


class Call:
    """One recorded request."""

    def __init__(self, method: str, path: str, kwargs: dict) -> None:
        self.method = method
        self.path = path
        self.params = kwargs.get("params")
        self.json = kwargs.get("json")
        self.headers = kwargs.get("headers") or {}
        self.ssl = kwargs.get("ssl")

    @property
    def token(self) -> str | None:
        return self.headers.get("Authorization")


class FakePortal:
    """Answers like the customer portal and records what was asked.

    ``answers`` maps "METHOD /path" to either one answer or a list of answers
    that are used up in order (the last one is repeated). An answer is
    ``(status, data)``, an exception to raise, or a callable taking the call.
    """

    BASE = "https://kundenportal.ewrothrist.ch/api"

    def __init__(self, answers: dict) -> None:
        self.answers = answers
        self.calls: list[Call] = []

    def request(self, method: str, url: str, **kwargs) -> _Response:
        assert url.startswith(self.BASE), f"unexpected address {url}"
        call = Call(method, url[len(self.BASE) :], kwargs)
        self.calls.append(call)
        key = f"{method} {call.path}"
        assert key in self.answers, f"unexpected request {key}"
        answer = self.answers[key]
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if callable(answer) and not isinstance(answer, type):
            answer = answer(call)
        if isinstance(answer, BaseException):
            raise answer
        status, data = answer
        body = data if isinstance(data, str) else json.dumps(data)
        return _Response(status, body)

    def asked(self, method: str, path: str) -> list[Call]:
        return [c for c in self.calls if c.method == method and c.path == path]
