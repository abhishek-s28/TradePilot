"""A Mac notification when the bot has been cut off from its broker for a while."""
from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.market.session import is_us_equity_trading_day, minutes_to_close

log = get_logger(__name__)

ALERT_AFTER = 5 * 60                            # seconds offline before the first alert
REPEAT_AFTER = 60 * 60
_EARLIEST_HOUR = 8                              # ET: time to log in before the open
_SCRIPT = (
    'display notification "Open IB Gateway and log in. The bot can\'t trade or exit until then." '
    'with title "TradePilot is offline" sound name "Basso"'
)


async def _notify() -> None:
    if sys.platform != "darwin":
        return
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/osascript", "-e", _SCRIPT,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    await asyncio.wait_for(proc.wait(), timeout=10)


class OfflineAlert:
    def __init__(self, notify=_notify, clock=time.monotonic) -> None:
        self._notify, self._clock = notify, clock
        self._since: float | None = None
        self._last: float | None = None
        self._seen: float | None = None

    def online(self) -> None:
        self._since = self._last = None

    async def offline(self, now: datetime | None = None) -> bool:
        """Call on every failed connection. Returns True when an alert was sent."""
        at = self._clock()
        if self._since is None or at - self._seen > ALERT_AFTER:
            self._since = at                        # a new outage, not the last one still going
        self._seen = at
        now = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
        if not is_us_equity_trading_day(now.date()) or now.hour < _EARLIEST_HOUR or minutes_to_close(now) <= 0:
            return False
        if at - self._since < ALERT_AFTER or (self._last is not None and at - self._last < REPEAT_AFTER):
            return False
        self._last = at
        log.warning("offline_alert.sent", offline_minutes=round((at - self._since) / 60))
        try:
            await self._notify()
        except Exception as exc:  # noqa: BLE001 - an alert must never stop the bot
            log.warning("offline_alert.failed", error=str(exc))
        return True
