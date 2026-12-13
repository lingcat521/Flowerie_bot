"""A due task is claimed before the first outbound write, with no blind retries."""

import asyncio
from datetime import datetime

from .store import fingerprint


class Reminders:
    def __init__(self, store, config, tz, allowed, deliver):
        self.store, self.config, self.tz = store, config, tz
        self.allowed, self.deliver = allowed, deliver

    def quiet(self, now):
        start = getattr(self.config, "NIGHT_SILENCE_START", 0)
        end = getattr(self.config, "NIGHT_SILENCE_END", 8)
        hour = datetime.fromtimestamp(now, self.tz).hour
        return start <= hour < end if start <= end else hour >= start or hour < end

    async def tick(self, now):
        if self.quiet(now):
            return
        for item in await asyncio.to_thread(self.store.ready, now):
            if now - item.data.get("scheduled", item.due) > 43200:
                await asyncio.to_thread(self.store.change, item, "missed", "clock", "expired", now)
                continue
            if not self.allowed(item.room):
                # Move ineligible rooms behind other due work. Preserve the original deadline.
                data = dict(item.data, scheduled=item.data.get("scheduled", item.due))
                await asyncio.to_thread(
                    self.store.change, item, "open", "clock", "deferred", now, data=data, due=now + 300
                )
                continue
            operation = fingerprint(item.room.key(), item.uid, item.version)
            claimed = await asyncio.to_thread(
                self.store.change, item, "unknown", "clock", "claim", now, data=dict(item.data, operation=operation)
            )
            if claimed is None:
                continue
            if not self.allowed(item.room):
                await asyncio.to_thread(self.store.change, claimed, "failed", "clock", "disabled", now)
                continue
            try:
                receipt = await asyncio.wait_for(
                    self.deliver(item.room, f"提醒 {item.owner} · {item.data['text']}（{item.uid}）", operation),
                    timeout=20,
                )
            except Exception:
                receipt = "unknown"
            if receipt in ("accepted", "failed"):
                status = "notified" if receipt == "accepted" else "failed"
                await asyncio.to_thread(self.store.change, claimed, status, "clock", receipt, now)
