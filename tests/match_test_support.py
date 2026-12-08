"""Shared scaffolding for the 0.3.9 match-test tests.

The CI container does not install AstrBot, so the plugin module can only be
imported after the minimal public symbols it touches exist. `test_main_api.py`
does the same thing inline; this module factors it out for the newer test files
so they do not each carry a copy.
"""
from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PACKAGE_NAME = "worldinfo_match_test_target"


class FakeRequest:
    def __init__(self, payload=None, query=None):
        self.payload = payload if payload is not None else {}
        self.query = query or {}

    async def json(self, default=None):
        return self.payload if self.payload is not None else default


class FakeTextPart:
    def __init__(self, text=""):
        self.text = text
        self.is_temp = False

    def mark_as_temp(self):
        self.is_temp = True
        return self


def install_astrbot_stub():
    """Register the minimal `astrbot.api` surface the plugin imports."""
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event = types.ModuleType("astrbot.api.event")
    provider = types.ModuleType("astrbot.api.provider")
    star = types.ModuleType("astrbot.api.star")
    web = types.ModuleType("astrbot.api.web")
    agents = types.ModuleType("astrbot.api.agents")

    class _Filter:
        @staticmethod
        def on_llm_request():
            return lambda fn: fn

    class _Star:
        def __init__(self, context=None):
            self.context = context
            self.logger = types.SimpleNamespace(
                exception=lambda *a, **k: None,
                debug=lambda *a, **k: None,
                info=lambda *a, **k: None,
                error=lambda *a, **k: None,
                warning=lambda *a, **k: None,
            )

    event.AstrMessageEvent = type("AstrMessageEvent", (), {})
    event.filter = _Filter()
    provider.ProviderRequest = type("ProviderRequest", (), {})
    star.Context = type("Context", (), {})
    star.Star = _Star
    astrbot.Star = _Star
    web.error_response = lambda message, status_code=400, data=None: {
        "error": message, "status": status_code, "data": data if data is not None else {},
    }
    web.file_response = lambda *args, **kwargs: {"file": args, "kwargs": kwargs}
    web.json_response = lambda data: data
    web.request = FakeRequest()
    agents.TextPart = FakeTextPart

    modules = {
        "astrbot": astrbot,
        "astrbot.api": api,
        "astrbot.api.event": event,
        "astrbot.api.provider": provider,
        "astrbot.api.star": star,
        "astrbot.api.web": web,
        "astrbot.api.agents": agents,
    }
    for name, module in modules.items():
        sys.modules.setdefault(name, module)
    return web


def load_plugin_module():
    """Import this project as a package so relative imports resolve."""
    install_astrbot_stub()
    if PACKAGE_NAME not in sys.modules:
        package = types.ModuleType(PACKAGE_NAME)
        package.__path__ = [str(ROOT)]
        package.__package__ = PACKAGE_NAME
        sys.modules[PACKAGE_NAME] = package
    return importlib.import_module(f"{PACKAGE_NAME}.main")


def make_logger():
    return types.SimpleNamespace(
        debug=lambda *a, **k: None,
        info=lambda *a, **k: None,
        exception=lambda *a, **k: None,
        error=lambda *a, **k: None,
        warning=lambda *a, **k: None,
    )
