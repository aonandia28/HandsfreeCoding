"""The background service: hook socket + phone API + optional Telegram."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from pathlib import Path

from aiohttp import web

from . import paths
from .bridge import Bridge
from .config import Config
from .registry import Registry
from .server import AppServer

log = logging.getLogger("ccvb.daemon")


class Daemon:
    def __init__(self, cfg: Config, state_dir: Path | None = None, socket_path: Path | None = None):
        self.cfg = cfg
        self.state_dir = state_dir or paths.state_dir()
        self.socket_path = socket_path or paths.socket_path()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        self.registry = Registry(self.state_dir / "state.json")
        self.registry.prune()
        self.bridge = Bridge(cfg, self.registry, self.state_dir)
        self._hook_queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=1000)
        self._unix_server: asyncio.AbstractServer | None = None
        self._web_runner: web.AppRunner | None = None
        self._tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        await self._start_socket()
        self._tasks.append(asyncio.create_task(self._hook_worker()))
        if self.cfg.server.token:
            app = AppServer(self.bridge, self.cfg.server.token).app()
            self._web_runner = web.AppRunner(app, access_log=None)
            await self._web_runner.setup()
            site = web.TCPSite(self._web_runner, self.cfg.server.host, self.cfg.server.port)
            await site.start()
            log.info("phone API on http://%s:%d", self.cfg.server.host, self.cfg.server.port)
        else:
            log.warning("no server.token in config; phone API disabled (run: ccvb setup)")
        if self.cfg.telegram.bot_token and self.cfg.telegram.user_id:
            from .telegram import TelegramChannel
            tg = TelegramChannel(self.bridge, self.cfg.telegram.bot_token, self.cfg.telegram.user_id)
            self._tasks.append(asyncio.create_task(tg.run()))
            log.info("telegram channel on")

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await self.bridge.runner.shutdown()
        if self._unix_server:
            self._unix_server.close()
        if self._web_runner:
            await self._web_runner.cleanup()
        try:
            self.socket_path.unlink()
        except OSError:
            pass

    # ------------------------------------------------------------ unix socket
    async def _start_socket(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            # Refuse to run twice; clean up a stale socket from a crash.
            try:
                r, w = await asyncio.wait_for(asyncio.open_unix_connection(str(self.socket_path)), 0.5)
                w.close()
                raise SystemExit(f"ccvb is already running ({self.socket_path})")
            except (OSError, asyncio.TimeoutError):
                self.socket_path.unlink()
        old = os.umask(0o177)
        try:
            self._unix_server = await asyncio.start_unix_server(self._on_conn, path=str(self.socket_path))
        finally:
            os.umask(old)
        os.chmod(self.socket_path, 0o600)
        log.info("hook socket at %s", self.socket_path)

    async def _on_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=10)
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("type") == "hook":
                    try:
                        self._hook_queue.put_nowait(msg)
                    except asyncio.QueueFull:
                        log.warning("hook queue full, dropping event")
                elif msg.get("type") == "ctl":
                    resp = await self._ctl(msg)
                    writer.write((json.dumps(resp) + "\n").encode())
                    await writer.drain()
                elif msg.get("type") == "permission":
                    await self._permission(msg, reader, writer)
                    break
        except (asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    async def _permission(self, msg: dict, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Hold the PermissionRequest hook's connection until you decide. If the hook
        goes away first (answered at the desk, or Claude Code gave up), drop it."""
        decision = asyncio.create_task(self.bridge.request_permission(msg))
        hangup = asyncio.create_task(reader.read(1))
        try:
            done, _ = await asyncio.wait({decision, hangup}, return_when=asyncio.FIRST_COMPLETED)
            if decision in done:
                writer.write((json.dumps(decision.result()) + "\n").encode())
                await writer.drain()
        finally:
            for t in (decision, hangup):
                if not t.done():
                    t.cancel()
            await asyncio.gather(decision, hangup, return_exceptions=True)

    async def _hook_worker(self) -> None:
        while True:
            msg = await self._hook_queue.get()
            try:
                await self.bridge.handle_hook(msg)
            except Exception:
                log.exception("hook handling failed")

    async def _ctl(self, msg: dict) -> dict:
        cmd = msg.get("cmd")
        b = self.bridge
        if cmd == "status":
            return {"ok": True, "state": b.state_dict(), "text": b.sessions_text()}
        if cmd == "away":
            await b.set_away(bool(msg.get("on")))
            return {"ok": True, "away": self.registry.away}
        if cmd == "say":
            b.spawn(b.handle_input(str(msg.get("text", "")), source="cli"))
            return {"ok": True}
        if cmd == "ping":
            from .channels import Outbound, INFO
            await b.emit(Outbound(INFO, str(msg.get("text") or "Test message from your PC. The bridge is working."),
                                  listen=False))
            return {"ok": True}
        return {"ok": False, "error": f"unknown command {cmd!r}"}


async def run(cfg: Config) -> None:
    d = Daemon(cfg)
    await d.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("ccvb running (away mode %s)", "on" if d.registry.away else "off")
    await stop.wait()
    log.info("shutting down")
    await d.stop()
