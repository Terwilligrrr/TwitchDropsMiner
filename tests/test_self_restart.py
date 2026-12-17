"""An unexpected crash must not leave the miner dead until somebody restarts it
(webui/patches_self_restart.py).

Production, 2026-12-17: ``KeyError: <settings.Settings object>`` out of
``return self._settings[name]``. One wrong value, once; the app then sat on
"Application Terminated" until the server's watchdog restarted the container.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_current_drop import _import_twitch_module

_import_twitch_module()
import webui.patches_self_restart as psr  # noqa: E402
from exceptions import (  # noqa: E402
    CaptchaRequired, ExitRequest, GQLException, LoginException, ReloadRequest,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()

    async def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(psr, "_now", clock)
    monkeypatch.setattr(psr.asyncio, "sleep", sleep)
    return clock


def _client():
    lines = []

    async def coro_unless_closed(coro):
        return await coro

    gui = SimpleNamespace(print=lines.append, coro_unless_closed=coro_unless_closed, close_requested=False)
    return SimpleNamespace(gui=gui, lines=lines, _state=None)


def _run(monkeypatch, client, error):
    async def original(self):
        if error is not None:
            raise error

    monkeypatch.setattr(psr, "_original_run", original)
    return asyncio.run(psr._run(client))


def test_an_unexpected_crash_reloads_and_keeps_the_traceback(monkeypatch, clock):
    client = _client()
    with pytest.raises(ReloadRequest):
        _run(monkeypatch, client, KeyError("settings"))
    text = "\n".join(client.lines)
    assert "Traceback" in text and "KeyError" in text and "1/3" in text


def test_a_lasting_fault_still_ends_the_app(monkeypatch, clock):
    client = _client()
    for _ in range(psr.MAX_RESTARTS):
        with pytest.raises(ReloadRequest):
            _run(monkeypatch, client, KeyError("settings"))
    with pytest.raises(KeyError):
        _run(monkeypatch, client, KeyError("settings"))


def test_old_crashes_do_not_count(monkeypatch, clock):
    client = _client()
    for _ in range(psr.MAX_RESTARTS * 3):
        with pytest.raises(ReloadRequest):
            _run(monkeypatch, client, KeyError("settings"))
        clock.now += psr.RESTART_WINDOW


@pytest.mark.parametrize(
    "error",
    [ExitRequest(), ReloadRequest(), CaptchaRequired(), LoginException("bad login"), GQLException("down")],
    ids=["exit", "reload", "captcha", "login", "twitch-error"],
)
def test_the_apps_own_errors_pass_straight_through(monkeypatch, clock, error):
    client = _client()
    with pytest.raises(type(error)):
        _run(monkeypatch, client, error)
    assert client.lines == []


def test_closing_during_the_wait_closes_the_app(monkeypatch, clock):
    client = _client()

    async def closed(coro):
        coro.close()
        raise ExitRequest()

    client.gui.coro_unless_closed = closed
    with pytest.raises(ExitRequest):
        _run(monkeypatch, client, KeyError("settings"))


def test_an_asked_for_close_is_left_alone(monkeypatch, clock):
    client = _client()
    client.gui.close_requested = True
    assert _run(monkeypatch, client, None) is None
    assert client.lines == []


def test_a_dead_background_task_reloads_too(monkeypatch, clock):
    """The watch loop's death only sets State.EXIT, so _run returns as if closed (2026-11-25)."""
    from twitch import State

    client = _client()
    client._state = State.EXIT
    for _ in range(psr.MAX_RESTARTS):
        with pytest.raises(ReloadRequest):
            _run(monkeypatch, client, None)
        assert client._state is not State.EXIT
    client._state = State.EXIT
    assert _run(monkeypatch, client, None) is None
    assert client._state is State.EXIT


def test_patch_is_installed_on_twitch_and_loaded_by_webui():
    from twitch import Twitch

    assert Twitch._run is psr._run
    patches_source = (PROJECT_ROOT / "webui" / "patches.py").read_text(encoding="utf-8")
    assert "import webui.patches_self_restart" in patches_source
