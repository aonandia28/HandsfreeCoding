"""Optional Telegram fallback channel (text). Outbound long polling only.

Only messages from the configured numeric user id are accepted; everything
else is dropped silently.
"""

from __future__ import annotations

import asyncio
import logging

import aiohttp

from .bridge import Bridge
from .channels import Outbound, ERROR, INFO

log = logging.getLogger("ccvb.telegram")

API_BASE = "https://api.telegram.org"


class TelegramChannel:
    def __init__(self, bridge: Bridge, token: str, user_id: int, api_base: str = API_BASE):
        self.bridge = bridge
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.user_id = int(user_id)
        self.offset = 0
        self.session: aiohttp.ClientSession | None = None
        bridge.add_sink(self.send)

    async def _call(self, method: str, **params):
        assert self.session
        async with self.session.post(f"{self.api_base}/bot{self.token}/{method}", json=params,
                                     timeout=aiohttp.ClientTimeout(total=70)) as r:
            data = await r.json(content_type=None)
            if not data.get("ok"):
                raise RuntimeError(data.get("description", f"HTTP {r.status}"))
            return data["result"]

    async def send(self, msg: Outbound) -> None:
        if not self.session:
            return
        prefix = {ERROR: "⚠️ ", INFO: ""}.get(msg.kind, "")
        label = f"[{msg.session}] " if msg.session and not msg.text.lower().startswith(msg.session.lower()) else ""
        try:
            await self._call("sendMessage", chat_id=self.user_id, text=f"{prefix}{label}{msg.text}"[:4000])
        except Exception as e:
            log.warning("telegram send failed: %s", e)

    async def run(self) -> None:
        self.session = aiohttp.ClientSession()
        backoff = 1
        try:
            while True:
                try:
                    updates = await self._call("getUpdates", offset=self.offset, timeout=50,
                                               allowed_updates=["message"])
                    backoff = 1
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning("telegram poll failed: %s", e)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                    continue
                for u in updates:
                    self.offset = max(self.offset, u["update_id"] + 1)
                    m = u.get("message") or {}
                    if (m.get("from") or {}).get("id") != self.user_id:
                        continue
                    text = m.get("text") or ""
                    if text.strip() == "/start":
                        await self.bridge.emit(Outbound(INFO, "Connected. /away to start getting updates, /back to stop.", listen=False))
                        continue
                    if text:
                        self.bridge.spawn(self.bridge.handle_input(text, source="telegram"))
        finally:
            await self.session.close()
