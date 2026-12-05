"""Deliver instructions into Claude Code sessions and start new ones.

Delivery paths, in order of preference:
  1. Session is open in a terminal inside tmux  -> type into that pane (same live process)
  2. Session is open in a terminal, no tmux     -> attached_policy: fork | takeover | refuse
  3. Session is not open anywhere               -> claude -p --resume <id>
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from .config import Config
from .registry import Registry, Session, BUSY, IDLE, WAITING, proc_alive


class DeliveryError(Exception):
    """One-line, user-facing failure."""


@dataclass
class RunResult:
    session_id: str
    origin_id: str
    cwd: str
    ok: bool
    text: str = ""
    error: str = ""
    denials: list[str] = field(default_factory=list)
    forked: bool = False
    new: bool = False


ResultCallback = Callable[[RunResult], Awaitable[None]]


def _one_line(s: str, limit: int = 200) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _last_meaningful_line(s: str) -> str:
    for line in reversed((s or "").strip().splitlines()):
        if line.strip():
            return line.strip()
    return ""


def parse_result(stdout: str) -> dict | None:
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                d = json.loads(line)
                if isinstance(d, dict) and ("result" in d or d.get("type") == "result"):
                    return d
            except ValueError:
                continue
    try:
        d = json.loads(stdout)
        return d if isinstance(d, dict) else None
    except ValueError:
        return None


def describe_denials(d: dict) -> list[str]:
    out = []
    for den in d.get("permission_denials") or []:
        if not isinstance(den, dict):
            continue
        name = den.get("tool_name", "a tool")
        inp = den.get("tool_input") or {}
        detail = inp.get("command") or inp.get("file_path") or inp.get("url") or ""
        out.append(f"{name}: {_one_line(str(detail), 80)}" if detail else name)
    return out


class Runner:
    def __init__(self, cfg: Config, registry: Registry, on_result: ResultCallback):
        self.cfg = cfg
        self.reg = registry
        self.on_result = on_result
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self.running: dict[str, asyncio.subprocess.Process] = {}

    # ------------------------------------------------------------------ public
    async def deliver(self, session: Session, text: str) -> str:
        """Send an instruction into an existing session. Returns a short status line.

        Raises DeliveryError with a one-line reason if it cannot be delivered.
        Long runs happen in the background; the result arrives via on_result.
        """
        text = text.strip()
        if not text:
            raise DeliveryError("empty instruction")
        if session.cwd and not os.path.isdir(session.cwd):
            raise DeliveryError(f"{session.label}: project folder {session.cwd} no longer exists")

        att = self.reg.live_attachment(session)
        if att and not att.headless:
            if att.tmux_pane:
                return await self._type_into_tmux(session, text)
            policy = self.cfg.claude.attached_policy
            if policy == "refuse":
                raise DeliveryError(
                    f"{session.label} is open in a terminal (pid {att.pid}) outside tmux. "
                    "Close it, or run claude inside tmux so I can type into it."
                )
            if policy == "takeover":
                await self._takeover(session, att.pid, att.starttime)
                return self._spawn_resume(session, text, fork=False)
            return self._spawn_resume(session, text, fork=True)
        if att and att.headless and session.id not in self.running:
            # Someone else's headless run holds it. Fork rather than race it.
            return self._spawn_resume(session, text, fork=True)
        return self._spawn_resume(session, text, fork=False)

    def resolve_project(self, name: str) -> Path:
        name = name.strip()
        roots = [r for r in self.cfg.project_roots() if r.is_dir()]
        if not roots:
            raise DeliveryError("no project_roots folders exist; set claude.project_roots in config")
        p = Path(os.path.expanduser(name))
        if p.is_absolute():
            p = p.resolve()
            if p.is_dir() and any(p == r or r in p.parents for r in roots):
                return p
            raise DeliveryError(f"{name} is not a folder under your project roots")
        key = name.lower().replace(" ", "").replace("-", "").replace("_", "")
        candidates = []
        for r in roots:
            for child in sorted(r.iterdir()):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                ck = child.name.lower().replace("-", "").replace("_", "").replace(" ", "")
                if ck == key:
                    return child
                if key and key in ck:
                    candidates.append(child)
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            names = ", ".join(c.name for c in candidates[:5])
            raise DeliveryError(f"'{name}' matches several projects: {names}")
        raise DeliveryError(f"no project called '{name}' under {', '.join(str(r) for r in roots)}")

    async def start_new(self, project: str, text: str) -> str:
        cwd = self.resolve_project(project)
        if not text.strip():
            raise DeliveryError("new session needs a first instruction")
        self._check_binary()
        args = self._base_args()
        self._launch(args, text, cwd=str(cwd), origin=None, fork=False)
        return f"starting a new session in {cwd.name}"

    def project_names(self) -> list[str]:
        out = []
        for r in self.cfg.project_roots():
            if r.is_dir():
                out += [c.name for c in sorted(r.iterdir()) if c.is_dir() and not c.name.startswith(".")]
        return out

    async def shutdown(self) -> None:
        for t in list(self._tasks):
            t.cancel()

    # ---------------------------------------------------------------- internals
    def _check_binary(self) -> None:
        b = self.cfg.claude.binary
        if not (os.path.isabs(b) and os.access(b, os.X_OK)) and not shutil.which(b):
            raise DeliveryError(f"claude binary '{b}' not found; set claude.binary in config")

    def _base_args(self) -> list[str]:
        args = [self.cfg.claude.binary, "-p", "--output-format", "json"]
        mode = self.cfg.claude.permission_mode
        if mode and mode != "default":
            args += ["--permission-mode", mode]
        return args + list(self.cfg.claude.extra_args)

    def _lock(self, sid: str) -> asyncio.Lock:
        return self._locks.setdefault(sid, asyncio.Lock())

    def _spawn_resume(self, session: Session, text: str, fork: bool) -> str:
        self._check_binary()
        args = self._base_args() + ["--resume", session.id]
        if fork:
            args.append("--fork-session")
        queued = self._lock(session.id).locked()
        self._launch(args, text, cwd=session.cwd or None, origin=session, fork=fork)
        if queued:
            return f"queued for {session.label}, it's still working on the last one"
        if fork:
            return f"{session.label} is open in a terminal, so I'm continuing it in a forked copy"
        return f"sent to {session.label}"

    def _launch(self, args, text, cwd, origin: Session | None, fork: bool) -> None:
        t = asyncio.create_task(self._run(args, text, cwd, origin, fork))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _run(self, args, text, cwd, origin: Session | None, fork: bool) -> None:
        lock_key = origin.id if origin else f"new:{time.time()}"
        async with self._lock(lock_key):
            if origin:
                origin.status = BUSY
                self.reg.save()
            env = dict(os.environ, CCVB_SPAWNED="1")
            res = RunResult(session_id=origin.id if origin else "", origin_id=origin.id if origin else "",
                            cwd=cwd or "", ok=False, forked=fork, new=origin is None)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args, cwd=cwd, env=env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except OSError as e:
                res.error = f"couldn't start claude: {e.strerror or e}"
                await self._finish(origin, res)
                return
            if origin:
                self.running[origin.id] = proc
            try:
                out, err = await asyncio.wait_for(
                    proc.communicate(text.encode()),
                    timeout=self.cfg.claude.max_run_minutes * 60,
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                res.error = f"run took over {self.cfg.claude.max_run_minutes} minutes, stopped it"
                await self._finish(origin, res)
                return
            except asyncio.CancelledError:
                proc.kill()
                raise
            finally:
                if origin:
                    self.running.pop(origin.id, None)
            stdout, stderr = out.decode(errors="replace"), err.decode(errors="replace")
            d = parse_result(stdout)
            if d is None:
                why = _last_meaningful_line(stderr) or _last_meaningful_line(stdout) or f"exit code {proc.returncode}"
                res.error = f"claude failed: {_one_line(why)}"
            else:
                res.session_id = d.get("session_id") or res.session_id
                res.text = str(d.get("result") or "")
                res.denials = describe_denials(d)
                if d.get("is_error") or proc.returncode != 0:
                    why = res.text or d.get("subtype") or _last_meaningful_line(stderr) or f"exit code {proc.returncode}"
                    res.error = f"claude reported an error: {_one_line(why)}"
                else:
                    res.ok = True
            await self._finish(origin, res)

    async def _finish(self, origin: Session | None, res: RunResult) -> None:
        if origin:
            origin.status = IDLE
            if res.session_id and res.session_id != origin.id:
                origin.superseded_by = res.session_id
                label = origin.label
                origin.label = f"{label}@{origin.id[:8]}"
                self.reg.upsert(res.session_id, cwd=origin.cwd, label=label, spawned=True, status=IDLE)
        elif res.session_id:
            self.reg.upsert(res.session_id, cwd=res.cwd, spawned=True, status=IDLE)
        self.reg.save()
        try:
            await self.on_result(res)
        except Exception:  # never let reporting kill the runner
            pass

    async def _type_into_tmux(self, session: Session, text: str) -> str:
        att = session.attached
        if session.status == WAITING:
            raise DeliveryError(
                f"{session.label} is stuck on a prompt in its terminal and needs you at the desk; "
                "answering prompts from the phone isn't built yet"
            )
        if not shutil.which("tmux"):
            raise DeliveryError("tmux isn't installed but the session claims a tmux pane")
        base = ["tmux"] + (["-S", att.tmux_socket] if att.tmux_socket else [])
        rc, out, err = await _exec(*base, "display-message", "-p", "-t", att.tmux_pane, "#{pane_id}")
        if rc != 0 or out.strip() != att.tmux_pane:
            raise DeliveryError(f"{session.label}: tmux pane {att.tmux_pane} is gone ({_one_line(err) or 'not found'})")
        flat = " ".join(text.split())  # a newline would submit early
        rc, _, err = await _exec(*base, "send-keys", "-t", att.tmux_pane, "-l", "--", flat)
        if rc != 0:
            raise DeliveryError(f"{session.label}: couldn't type into tmux: {_one_line(err)}")
        await asyncio.sleep(0.25)
        rc, _, err = await _exec(*base, "send-keys", "-t", att.tmux_pane, "Enter")
        if rc != 0:
            raise DeliveryError(f"{session.label}: couldn't press enter in tmux: {_one_line(err)}")
        was_busy = session.status == BUSY
        session.status = BUSY
        self.reg.save()
        if was_busy:
            return f"typed into {session.label}'s terminal; it'll pick it up after the current turn"
        return f"typed into {session.label}'s terminal"

    async def _takeover(self, session: Session, pid: int, starttime: int) -> None:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except PermissionError:
            raise DeliveryError(f"{session.label}: not allowed to stop terminal process {pid}")
        for _ in range(40):
            if not proc_alive(pid, starttime):
                session.attached = None
                return
            await asyncio.sleep(0.2)
        raise DeliveryError(f"{session.label}: terminal process {pid} didn't exit; not touching the session")


async def _exec(*args) -> tuple[int, str, str]:
    try:
        p = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, err = await asyncio.wait_for(p.communicate(), timeout=5)
        return p.returncode, out.decode(errors="replace"), err.decode(errors="replace")
    except (OSError, asyncio.TimeoutError) as e:
        return 1, "", str(e)
