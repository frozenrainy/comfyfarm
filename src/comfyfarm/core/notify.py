"""Notifications (docs/design/20, "Notifications"): one webhook URL, set in System → Settings. Rollouts and releases
say when they start, stop for a person, go back and end — a JSON POST each, retried, never in their way: a queue in
memory, one sender, a full queue drops (and says so in the log). A notification that never arrives is written to the
audit log — without the URL, which often carries a token."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging

import httpx

log = logging.getLogger("comfyfarm.notify")

DELAYS = (2.0, 10.0, 30.0)          # retries after the first try
TIMEOUT = 10.0
QUEUE = 200


class Notifier:
    def __init__(self, router):
        self.r = router
        self.q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE)
        self.delays = DELAYS
        self.http = httpx.AsyncClient(timeout=TIMEOUT)

    def emit(self, event: str, text: str, **detail):
        """Never blocks and never raises: whatever calls it goes on."""
        item = {"event": event, "text": text, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **detail}
        try:
            self.q.put_nowait(item)
        except asyncio.QueueFull:
            log.warning("notification %s dropped: %d waiting already", event, self.q.qsize())

    async def url(self) -> str:
        from ..api.admin import get_setting
        async with self.r.db.conn() as c:
            return (await get_setting(c, "webhook_url") or "").strip()

    async def run(self):
        while True:
            item = await self.q.get()
            try:
                await self.send(item)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("notification %s: the sender failed", item.get("event"))

    async def send(self, item: dict):
        url = await self.url()
        if not url:
            return
        why = None
        for i, delay in enumerate((0.0, *self.delays)):
            if delay:
                await asyncio.sleep(delay)
            try:
                r = await self.http.post(url, json=item)
                if 200 <= r.status_code < 300:
                    return
                why = f"HTTP {r.status_code}"
            except httpx.HTTPError as e:
                why = type(e).__name__              # never the message: it may quote the URL
        log.warning("notification %s not delivered after %d tries (%s)", item["event"], len(self.delays) + 1, why)
        from ..rollout.engine import audit
        async with self.r.db.conn() as c:
            await audit(c, "notifications", "notification failed", item["event"], why=why, tries=len(self.delays) + 1)

    async def stop(self):
        await self.http.aclose()
