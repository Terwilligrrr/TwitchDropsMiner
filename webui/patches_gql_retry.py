"""
Wait out Twitch outages instead of ending the app, as a webui-only patch so no
core file is edited.

The core turns every GQL error it does not know into a GQLException, and turns
a half-empty campaign answer into "Inconsistent merge data" or a TypeError.
Each of those ends the whole app, which then sits on "Application Terminated"
until somebody restarts it. Three temporary faults are retried here:

* "service error": Twitch's own "try again" answer (about 3.7 minutes).
* a gateway error inside the GQL answer, e.g. "502: Bad Gateway" (production,
  2026-12-16). Twitch is down; that lasted over 14 minutes, so about an hour.
* an inventory fetch that came back half empty during such an outage. The whole
  fetch is run again, on the same one-hour schedule.

The one-hour wait is skipped for the single queries in HANDLED_OPERATIONS: their
callers catch the failure and carry on, and waiting there would stop the watch
loop from earning minutes.

When the waits run out the original error is raised as before, so a lasting
fault still shows up as a stopped miner.
"""

from __future__ import annotations

import asyncio
import logging
import re

import twitch as _twitch
from constants import GQL_QUERIES
from exceptions import GQLException, MinerException

logger = logging.getLogger("TwitchDrops")

RETRY_DELAYS = (10, 30, 60, 120)
OUTAGE_DELAYS = RETRY_DELAYS + (300,) * 11

HANDLED_OPERATIONS = frozenset(
    GQL_QUERIES[name]["operationName"] for name in ("CurrentDrop", "ClaimDrop", "AvailableDrops")
)

_GATEWAY_ERROR = re.compile(r"5\d\d\b")

_original_gql_request = _twitch.Twitch.gql_request


def _retry_delays(exc: GQLException, ops) -> tuple[int, ...]:
    """The waits this failure deserves; empty when it is not temporary."""
    # GQLException carries the error dicts as args[0]; its other raises pass a str
    errors = exc.args[0] if exc.args else None
    if not isinstance(errors, list) or not errors:
        return ()
    gateway = False
    for error in errors:
        message = error.get("message") if isinstance(error, dict) else None
        if not isinstance(message, str):
            return ()
        if _GATEWAY_ERROR.match(message):
            gateway = True
        elif message != "service error":
            return ()
    if not gateway:
        return RETRY_DELAYS
    if isinstance(ops, dict) and ops.get("operationName") in HANDLED_OPERATIONS:
        return ()
    return OUTAGE_DELAYS


async def _gql_request(self, ops):
    attempt = 0
    while True:
        try:
            return await _original_gql_request(self, ops)
        except GQLException as exc:
            delays = _retry_delays(exc, ops)
            if attempt >= len(delays):
                raise
            delay = delays[attempt]
            attempt += 1
            logger.warning(
                f"Twitch GQL temporary error (retry {attempt}/{len(delays)} "
                f"in {delay}s): {exc.args[0]}"
            )
        await asyncio.sleep(delay)


_twitch.Twitch.gql_request = _gql_request  # type: ignore[method-assign]


def _is_half_empty_answer(exc: Exception) -> bool:
    # Twitch nulls the parts it could not load: merging those with good data, or
    # reading a key out of them, fails with one of these two.
    if isinstance(exc, TypeError):
        return "'NoneType' object" in str(exc)
    return type(exc) is MinerException and exc.args == ("Inconsistent merge data",)


_original_fetch_inventory = _twitch.Twitch.fetch_inventory


async def _fetch_inventory(self) -> None:
    attempt = 0
    while True:
        try:
            return await _original_fetch_inventory(self)
        except (MinerException, TypeError) as exc:
            if attempt >= len(OUTAGE_DELAYS) or not _is_half_empty_answer(exc):
                raise
            delay = OUTAGE_DELAYS[attempt]
            attempt += 1
            logger.warning(
                f"Twitch sent an incomplete inventory (retry {attempt}/{len(OUTAGE_DELAYS)} "
                f"in {delay}s): {exc}"
            )
        await asyncio.sleep(delay)


_twitch.Twitch.fetch_inventory = _fetch_inventory  # type: ignore[method-assign]
