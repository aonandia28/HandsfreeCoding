"""HTTP + WebSocket API for the phone app.

Binds to 127.0.0.1 only. Reach it from the phone through `tailscale serve`
(HTTPS inside your tailnet, never the public internet). Every request needs
the pairing token as a Bearer header.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging

from aiohttp import web, WSMsgType

from .bridge import Bridge
from .channels import Outbound

log = logging.getLogger("ccvb.server")

PROTOCOL_VERSION = 1


def _authorized(request: web.Request, token: str) -> bool:
    if not token:
        return False
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[7:].strip().encode(), token.encode())


class AppServer:
    def __init__(self, bridge: Bridge, token: str):
        self.bridge = bridge
        self.token = token
        self.clients: set[web.WebSocketResponse] = set()
        self._tasks: set[asyncio.Task] = set()
        bridge.add_sink(self._broadcast)

    def app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024)
        app.router.add_get("/v1/health", self.health)
        app.router.add_get("/v1/ws", self.ws)
        app.router.add_post("/v1/say", self.say)
        app.router.add_get("/v1/state", self.state)
        return app

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "protocol": PROTOCOL_VERSION})

    async def state(self, request: web.Request) -> web.Response:
        if not _authorized(request, self.token):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response(self.bridge.state_dict())

    async def say(self, request: web.Request) -> web.Response:
        if not _authorized(request, self.token):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            body = await request.json()
            text = str(body.get("text", ""))
        except (ValueError, AttributeError):
            return web.json_response({"error": "body must be JSON with a text field"}, status=400)
        self._spawn(self.bridge.handle_input(text, source="http"))
        return web.json_response({"ok": True})

    async def ws(self, request: web.Request) -> web.StreamResponse:
        if not _authorized(request, self.token):
            return web.json_response({"error": "unauthorized"}, status=401)
        ws = web.WebSocketResponse(heartbeat=25, max_msg_size=64 * 1024)
        await ws.prepare(request)
        self.clients.add(ws)
        log.info("app connected (%d clients)", len(self.clients))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    await self._send(ws, {"type": "message", "kind": "error", "text": "bad message from app", "listen": False})
                    continue
                await self._handle(ws, data)
        finally:
            self.clients.discard(ws)
            log.info("app disconnected (%d clients)", len(self.clients))
        return ws

    async def _handle(self, ws: web.WebSocketResponse, data: dict) -> None:
        t = data.get("type")
        if t == "hello":
            since = int(data.get("since") or 0)
            backlog = self.bridge.history_since(since)
            if since == 0:
                backlog = backlog[-20:]
            for m in backlog:
                d = m.to_dict()
                d["replay"] = True
                await self._send(ws, d)
            await self._send(ws, {"type": "hello", "protocol": PROTOCOL_VERSION})
            await self._send(ws, self.bridge.state_dict())
        elif t == "say":
            self._spawn(self.bridge.handle_input(str(data.get("text", "")), source="app"))
        elif t == "away":
            self._spawn(self.bridge.set_away(bool(data.get("on"))))
        elif t == "state":
            await self._send(ws, self.bridge.state_dict())
        elif t == "ping":
            await self._send(ws, {"type": "pong"})

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(self._guard(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _guard(self, coro) -> None:
        try:
            await coro
        except Exception as e:
            log.exception("handler failed")
            await self.bridge.emit(Outbound("error", f"bridge error: {type(e).__name__}: {e}"[:200], listen=False))

    async def _broadcast(self, msg: Outbound) -> None:
        payload = msg.to_dict()
        state = self.bridge.state_dict()
        for ws in list(self.clients):
            await self._send(ws, payload)
            await self._send(ws, state)

    async def _send(self, ws: web.WebSocketResponse, payload: dict) -> None:
        if ws.closed:
            self.clients.discard(ws)
            return
        try:
            await ws.send_str(json.dumps(payload))
        except (ConnectionError, RuntimeError):
            self.clients.discard(ws)
