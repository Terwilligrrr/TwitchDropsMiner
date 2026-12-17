"""
Start the miner again after an unexpected crash, as a webui-only patch so no
core file is edited.

Any exception the core does not know ends the app, which then sits on
"Application Terminated" until somebody clicks something. Nobody sits in front
of a server, so one bad moment stopped the mining. Four production crashes
(2026-11-01, 11-22, 11-23, 12-17) were such moments: one read gave a wrong
value, once, and the same code ran fine before and after.

The crash is printed with its traceback, then the core's own reload path
(ReloadRequest: shut down, start over) runs after a short wait. At most
MAX_RESTARTS times per RESTART_WINDOW: a lasting fault still ends the app, so
the health check and the server's watchdog still report it.

The app's own errors (MinerException: captcha, login, a Twitch error that
outlasted its retries) pass straight through: they are known, and not a glitch.
"""

from __future__ import annotations

import asyncio
import traceback
from time import monotonic as _now

import aiohttp

import twitch as _twitch
from exceptions import MinerException, ReloadRequest

MAX_RESTARTS = 3
RESTART_WINDOW = 6 * 3600
RESTART_DELAY = 30

_original_run = _twitch.Twitch._run


def _may_restart(self) -> bool:
    """Count one more restart; False when the budget is spent."""
    now = _now()
    restarts = [t for t in getattr(self, "_self_restarts", ()) if now - t < RESTART_WINDOW]
    if len(restarts) >= MAX_RESTARTS:
        return False
    self._self_restarts = [*restarts, now]
    return True


async def _run(self) -> None:
    try:
        await _original_run(self)
    except (MinerException, aiohttp.ContentTypeError):
        # ContentTypeError: the core's run() turns it into its own error message
        raise
    except Exception:
        if not _may_restart(self):
            raise
        reason = traceback.format_exc()
    else:
        # The core also ends here when a critical background task died: the task's
        # wrapper logs the traceback and asks the app to exit. Nobody asked to close.
        if self.gui.close_requested or not _may_restart(self):
            return
        reason = "a background task died (its traceback is above)"
    self._state = _twitch.State.IDLE  # change_state() refuses to leave EXIT
    self.gui.print(
        f"Unexpected crash, starting over in {RESTART_DELAY}s "
        f"(restart {len(self._self_restarts)}/{MAX_RESTARTS}):\n{reason}"
    )
    # ends at once, with ExitRequest, when the app is closed during the wait
    await self.gui.coro_unless_closed(asyncio.sleep(RESTART_DELAY))
    raise ReloadRequest()


_twitch.Twitch._run = _run  # type: ignore[method-assign]
