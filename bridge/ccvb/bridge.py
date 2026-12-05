"""Core orchestration: hook events in, narrated updates out, your replies routed back."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from . import transcript
from .channels import Outbound, UPDATE, REPLY, ERROR, INFO
from .config import Config
from .registry import Registry, Session, Attachment, BUSY, IDLE, WAITING, ENDED
from .relay import Relay, RelayReply
from .runner import Runner, RunResult, DeliveryError

log = logging.getLogger("ccvb.bridge")

Sink = Callable[[Outbound], Awaitable[None]]

NEEDS_YOU = {"permission_prompt", "elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"}
HISTORY_MAX = 200
MAX_EVENT_MESSAGE_CHARS = 6000
PERMISSION_TIMEOUT = 570.0  # answer before the hook's own 600s limit
PERMISSION_NOTIFY_GRACE = 2.0  # wait for PermissionRequest before narrating a permission Notification

APPROVE = {"approve", "approved", "approve it", "allow", "allow it", "yes approve", "yes, approve",
           "go ahead and approve", "permission granted"}
DENY = {"deny", "denied", "deny it", "reject", "reject it", "don't allow", "dont allow", "do not allow",
        "don't allow it", "permission denied"}
YES = {"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "do it", "go ahead", "yes please"}
NO = {"no", "nope", "nah", "no thanks", "don't", "dont", "don't do it"}
DEFAULT_DENIAL = ("The developer denied this from their phone. Don't retry it or work around it. "
                  "Finish up and say what you'd need to continue.")


# Claude Code wraps long typed or pasted text in these tags before UserPromptSubmit sees it.
_PASTE_TAG = re.compile(r"</?pasted_content\b[^>]*>")


def _norm_prompt(text: str) -> str:
    return " ".join(_PASTE_TAG.sub(" ", text or "").split())


def _home(p: str) -> str:
    h = os.path.expanduser("~")
    return "~" + p[len(h):] if p.startswith(h) else p


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe_tool(tool: str, inp: dict) -> str:
    """Short, speakable description of what Claude Code wants to do."""
    inp = inp if isinstance(inp, dict) else {}
    if tool == "Bash":
        return f"run {_clip(inp.get('command', ''), 300)}"
    if tool in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        path = inp.get("file_path") or inp.get("notebook_path") or "a file"
        return f"{'write' if tool == 'Write' else 'edit'} {_home(str(path))}"
    if tool == "WebFetch":
        return f"fetch {_clip(inp.get('url', ''), 200)}"
    if tool == "WebSearch":
        return f"search the web for {_clip(inp.get('query', ''), 200)}"
    if tool.startswith("mcp__"):
        parts = tool.split("__")
        return f"use {parts[-1]} from {parts[1] if len(parts) > 2 else 'a connector'}"
    detail = _clip(json.dumps(inp), 200) if inp else ""
    return f"use {tool}" + (f" with {detail}" if detail else "")


@dataclass
class PendingPermission:
    id: int
    session_id: str
    label: str
    tool: str
    summary: str
    headless: bool
    created: float
    future: asyncio.Future
    asked_id: int = 0  # id of the update that asked you


def _first_sentences(text: str, n: int = 2, limit: int = 300) -> str:
    text = " ".join((text or "").split())
    out, count = [], 0
    for part in text.replace("? ", "?|").replace(". ", ".|").replace("! ", "!|").split("|"):
        out.append(part)
        count += 1
        if count >= n:
            break
    s = " ".join(out)
    return s if len(s) <= limit else s[: limit - 1] + "…"


class Bridge:
    def __init__(self, cfg: Config, registry: Registry, state_dir: Path,
                 relay: Relay | None = None, runner: Runner | None = None):
        self.cfg = cfg
        self.reg = registry
        self.state_dir = state_dir
        self.runner = runner or Runner(cfg, registry, self.on_run_result)
        self.relay = relay or Relay(cfg.relay, self._tool_handlers())
        if relay is not None:
            relay.handlers = self._tool_handlers()
        self.sinks: list[Sink] = []
        self.history: deque[Outbound] = deque(maxlen=HISTORY_MAX)
        self._next_id = 1
        self._relay_lock = asyncio.Lock()
        # session id -> [(text we typed into its tmux pane, when)]; Claude Code may queue
        # typed text while busy and submit it much later, so match by text, not timing.
        self._typed: dict[str, list[tuple[str, float]]] = {}
        self._tasks: set[asyncio.Task] = set()
        self.pending: dict[int, PendingPermission] = {}
        self._next_permission = 1
        self._last_permission_at: dict[str, float] = {}
        self._load_history()

    def spawn(self, coro) -> None:
        """Run slow work (LLM calls) in the background; failures become a one-line error."""
        async def guarded():
            try:
                await coro
            except Exception as e:
                log.exception("background task failed")
                await self.emit(Outbound(ERROR, f"bridge error: {type(e).__name__}: {e}"[:200], listen=False))
        t = asyncio.create_task(guarded())
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for background work (tests, shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ------------------------------------------------------------- outbound
    def add_sink(self, sink: Sink) -> None:
        self.sinks.append(sink)

    async def emit(self, msg: Outbound) -> Outbound:
        msg.id = self._next_id
        self._next_id += 1
        self.history.append(msg)
        self._save_history()
        log.info("out %s [%s] %s", msg.kind, msg.session, msg.text)
        for sink in list(self.sinks):
            try:
                await sink(msg)
            except Exception as e:
                log.warning("sink failed: %s", e)
        return msg

    def history_since(self, last_id: int) -> list[Outbound]:
        return [m for m in self.history if m.id > last_id]

    def _history_file(self) -> Path:
        return self.state_dir / "history.json"

    def _load_history(self) -> None:
        try:
            items = json.loads(self._history_file().read_text())
            for d in items[-HISTORY_MAX:]:
                d.pop("type", None)
                self.history.append(Outbound(**d))
            if self.history:
                self._next_id = self.history[-1].id + 1
        except (OSError, ValueError, TypeError):
            pass

    def _save_history(self) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._history_file().with_suffix(".tmp")
            tmp.write_text(json.dumps([m.to_dict() for m in self.history]))
            os.chmod(tmp, 0o600)
            tmp.replace(self._history_file())
        except OSError as e:
            log.warning("couldn't save history: %s", e)

    # ------------------------------------------------------------ hook events
    async def handle_hook(self, msg: dict) -> None:
        ev = msg.get("event") or {}
        name = ev.get("hook_event_name", "")
        sid = ev.get("session_id")
        if not sid:
            return
        spawned = bool(msg.get("spawned"))
        s = self.reg.upsert(
            sid,
            cwd=ev.get("cwd") or None,
            transcript_path=ev.get("transcript_path") or None,
        )
        if spawned:
            s.spawned = True

        if name == "SessionStart":
            proc = msg.get("proc")
            if proc and not spawned:
                tmux = msg.get("tmux") or {}
                self.reg.detach_pid(proc["pid"], except_sid=sid)
                s.attached = Attachment(
                    pid=proc["pid"], starttime=proc["starttime"], headless=bool(proc.get("headless")),
                    tmux_socket=tmux.get("socket", ""), tmux_pane=tmux.get("pane", ""),
                )
            if s.status == ENDED:
                s.status = IDLE
        elif name == "SessionEnd":
            self._settle_pending(sid)
            proc = msg.get("proc")
            if s.attached and (not proc or proc.get("pid") == s.attached.pid):
                s.attached = None
            if not spawned:
                s.status = ENDED
        elif name == "UserPromptSubmit":
            self._settle_pending(sid)
            s.status = BUSY
            if not spawned:
                await self._maybe_auto_back(s, ev.get("prompt") or "")
        elif name == "Stop":
            self._settle_pending(sid)
            s.status = IDLE
            text = ev.get("last_assistant_message") or ""
            if not text and s.transcript_path:
                text = transcript.last_turn(s.transcript_path).last_text
            if text:
                s.last_message = text
            if not spawned and self.reg.away:
                self.spawn(self._narrate(s, "finished a turn", text))
        elif name == "Notification":
            ntype = ev.get("notification_type", "")
            if ntype in NEEDS_YOU or (not ntype and "permission" in (ev.get("message") or "").lower()):
                s.status = WAITING
                if self.reg.away and not spawned:
                    if ntype == "permission_prompt" or not ntype:
                        self.spawn(self._narrate_unless_asked(s, ev.get("message") or ""))
                    else:
                        self.spawn(self._narrate(s, "needs you", ev.get("message") or "", notification=True))
        self.reg.save()

    async def _maybe_auto_back(self, s: Session, prompt: str) -> None:
        now = time.time()
        flat = _norm_prompt(prompt)
        recent = [(t, at) for t, at in self._typed.get(s.id, []) if now - at < 3600]
        for i, (t, _) in enumerate(recent):
            if t == flat or (len(t) >= 20 and t in flat):
                del recent[i]
                self._typed[s.id] = recent
                return  # that was us typing into tmux
        self._typed[s.id] = recent
        if self.reg.away and s.attached and not s.attached.headless:
            self.reg.set_away(False)
            await self.emit(Outbound(INFO, f"You typed into {s.label} at the desk, so away mode is off.",
                                     session=s.label, session_id=s.id, listen=False))

    def _event_text(self, s: Session, what: str, message: str, activity: str = "", extra: str = "") -> str:
        lines = [f"Session: {s.label} (id {s.id[:8]}), folder {_home(s.cwd)}", f"What happened: {what}"]
        if message:
            m = message if len(message) <= MAX_EVENT_MESSAGE_CHARS else message[:MAX_EVENT_MESSAGE_CHARS] + " [truncated]"
            lines.append(f"Claude Code's message:\n{m}")
        if activity:
            lines.append(f"Activity this turn:\n{activity}")
        if extra:
            lines.append(extra)
        return "\n".join(lines)

    async def _narrate(self, s: Session, what: str, message: str, notification: bool = False,
                       extra: str = "", fallback: str = "") -> Outbound:
        activity = ""
        if not notification and s.transcript_path:
            try:
                activity = transcript.last_turn(s.transcript_path).describe(s.cwd)
            except OSError:
                pass
        self.reg.state.focus = s.id
        event_text = self._event_text(s, what, message, activity, extra)
        async with self._relay_lock:
            reply = await self.relay.narrate(event_text, self.sessions_text())
        if reply.text:
            s.last_summary = reply.text
            self.reg.save()
            return await self.emit(Outbound(UPDATE, reply.text, session=s.label, session_id=s.id))
        # Relay down: still tell them something useful, plus why.
        raw = fallback or f"{s.label} {what}: {_first_sentences(message) or 'no message'}"
        s.last_summary = raw
        self.reg.save()
        update = await self.emit(Outbound(UPDATE, raw, session=s.label, session_id=s.id))
        await self.emit(Outbound(ERROR, reply.error or "relay gave no answer", session=s.label,
                                 session_id=s.id, listen=False))
        return update

    async def _narrate_unless_asked(self, s: Session, message: str) -> None:
        """A permission Notification usually comes with a PermissionRequest, which asks
        you properly. Only narrate the Notification if no request shows up."""
        await asyncio.sleep(PERMISSION_NOTIFY_GRACE)
        if time.time() - self._last_permission_at.get(s.id, 0) < 60 or self._pending_in(s.id):
            return
        await self._narrate(s, "needs you", message, notification=True)

    # -------------------------------------------------------- permissions
    async def request_permission(self, msg: dict) -> dict:
        """Called by the daemon for a PermissionRequest hook. Returns {"decision": ...}:
        "allow", "deny" (+ message) or None for no decision."""
        try:
            ev = msg.get("event") or {}
            sid = ev.get("session_id")
            if not sid or not self.reg.away:
                return {"decision": None}
            s = self.reg.upsert(sid, cwd=ev.get("cwd") or None, transcript_path=ev.get("transcript_path") or None)
            tool = str(ev.get("tool_name") or "a tool")
            proc = msg.get("proc") or {}
            p = PendingPermission(
                id=self._next_permission, session_id=s.id, label=s.label, tool=tool,
                summary=describe_tool(tool, ev.get("tool_input") or {}),
                headless=bool(msg.get("spawned") or proc.get("headless")),
                created=time.time(), future=asyncio.get_running_loop().create_future(),
            )
        except Exception:
            log.exception("bad permission request")
            return {"decision": None}
        self._next_permission += 1
        self.pending[p.id] = p
        self._last_permission_at[s.id] = time.time()
        s.status = WAITING
        self.reg.state.focus = s.id
        self.reg.save()
        self.spawn(self._ask_aloud(s, p))
        try:
            return await asyncio.wait_for(asyncio.shield(p.future), PERMISSION_TIMEOUT)
        except asyncio.TimeoutError:
            tail = "so it's denied" if p.headless else "so it's waiting for you at the desk"
            await self.emit(Outbound(INFO, f"{p.label}: no answer on the permission request, {tail}.",
                                     session=p.label, session_id=p.session_id, listen=False))
            return {"decision": None}
        finally:
            self.pending.pop(p.id, None)
            if not p.future.done():
                p.future.cancel()

    async def _ask_aloud(self, s: Session, p: PendingPermission) -> None:
        if p.future.done():
            return  # already answered at the desk
        update = await self._narrate(
            s, "is asking permission", f"Claude Code wants to {p.summary}. Approve or deny?",
            notification=True,
            extra=("This is a permission request. Say in a few words what it wants to do, flag it briefly if it "
                   "looks risky or destructive, and end by asking whether to approve or deny."),
            fallback=f"{s.label} wants to {_clip(p.summary, 160)}. Approve or deny?",
        )
        if update is not None:
            p.asked_id = update.id

    def _pending_in(self, sid: str) -> list[PendingPermission]:
        return sorted((p for p in self.pending.values() if p.session_id == sid and not p.future.done()),
                      key=lambda p: p.id)

    def _settle_pending(self, sid: str) -> None:
        """The session moved on (answered at the desk, new prompt, turn ended)."""
        for p in self._pending_in(sid):
            p.future.set_result({"decision": None})

    def _find_pending(self, ref: str) -> PendingPermission | None:
        open_ = sorted((p for p in self.pending.values() if not p.future.done()), key=lambda p: p.id)
        if not open_:
            return None
        if ref:
            s = self.reg.resolve(ref)
            matches = [p for p in open_ if s and p.session_id == s.id]
            return matches[0] if matches else None
        if len(open_) == 1:
            return open_[0]
        focus = [p for p in open_ if p.session_id == self.reg.state.focus]
        return focus[0] if focus else None

    def _last_question_id(self) -> int:
        for m in reversed(self.history):
            if m.kind in (UPDATE, REPLY):
                return m.id
        return 0

    def answer_permission(self, p: PendingPermission, allow: bool, message: str = "") -> str:
        if p.future.done():
            raise DeliveryError(f"{p.label}'s permission request is already settled")
        if allow:
            p.future.set_result({"decision": "allow"})
        else:
            p.future.set_result({"decision": "deny", "message": message.strip() or DEFAULT_DENIAL})
        s = self.reg.get(p.session_id)
        if s and s.status == WAITING and not self._pending_in(s.id):
            s.status = BUSY
            self.reg.save()
        short = _clip(p.summary, 100)
        if allow:
            return f"Approved. {p.label} can {short}."
        return f"Denied. {p.label} won't {short}." + (" I passed on what to do instead." if message.strip() else "")

    async def on_run_result(self, res: RunResult) -> None:
        s = self.reg.get(res.session_id) if res.session_id else None
        origin = self.reg.get(res.origin_id) if res.origin_id else None
        label = (s or origin).label if (s or origin) else os.path.basename(res.cwd) or "new session"
        if not res.ok:
            await self.emit(Outbound(ERROR, f"{label}: {res.error}", session=label,
                                     session_id=res.session_id, listen=False))
            return
        if s is None:
            await self.emit(Outbound(UPDATE, f"{label}: {_first_sentences(res.text)}", session=label))
            return
        s.last_message = res.text or s.last_message
        what = "started as a new session and finished its first turn" if res.new else "finished a turn"
        extra = ""
        if res.forked and origin:
            extra = (f"Note: the original session is open in a terminal, so this ran in a forked copy "
                     f"({s.id[:8]}). Mention this briefly.")
        if res.denials:
            extra += ("\n" if extra else "") + "Blocked by permissions: " + "; ".join(res.denials) + \
                     ". Tell the developer what was blocked."
        await self._narrate(s, what, res.text, extra=extra)

    # -------------------------------------------------------------- inbound
    async def handle_input(self, text: str, source: str = "app") -> None:
        text = (text or "").strip()
        if not text:
            return
        low = text.lower().rstrip(".!")
        try:
            if low in ("/away", "away", "away on", "i'm away", "im away"):
                return await self.set_away(True)
            if low in ("/back", "back", "away off", "i'm back", "im back"):
                return await self.set_away(False)
            if low in ("/sessions", "/status", "sessions", "status"):
                return await self.emit(Outbound(INFO, self.sessions_spoken(), listen=False))
            if low in ("/reset", "reset relay"):
                self.relay.reset()
                return await self.emit(Outbound(INFO, "Relay memory cleared.", listen=False))
            for prefix in ("/direct ", "direct:", "direct "):
                if low.startswith(prefix):
                    return await self._direct(text[len(prefix):].strip())
            p = self._find_pending("")
            if p:
                just_asked = p.asked_id and p.asked_id == self._last_question_id()
                if low in APPROVE or (just_asked and low in YES):
                    return await self.emit(Outbound(INFO, self.answer_permission(p, True), session=p.label,
                                                    session_id=p.session_id, listen=False))
                if low in DENY or (just_asked and low in NO):
                    return await self.emit(Outbound(INFO, self.answer_permission(p, False), session=p.label,
                                                    session_id=p.session_id, listen=False))
        except DeliveryError as e:
            return await self.emit(Outbound(ERROR, str(e), listen=False))

        focus = self.reg.get(self.reg.state.focus) if self.reg.state.focus else None
        async with self._relay_lock:
            reply: RelayReply = await self.relay.converse(text, self.sessions_text(), focus.label if focus else "")
        if reply.error:
            await self.emit(Outbound(ERROR, reply.error + (" (say 'direct' and your instruction to bypass the relay)"
                                                           if not reply.sent else ""), listen=False))
            return
        listen = (not reply.sent) or reply.text.rstrip().endswith("?")
        await self.emit(Outbound(REPLY, reply.text or ("Done." if reply.sent else "OK."),
                                 session=focus.label if focus else "", listen=listen))

    async def _direct(self, instruction: str) -> None:
        s = self.reg.resolve("")
        if not s:
            raise DeliveryError("no session in focus for a direct instruction")
        status = await self._deliver(s, instruction)
        await self.emit(Outbound(INFO, status, session=s.label, session_id=s.id, listen=False))

    async def set_away(self, on: bool) -> None:
        self.reg.set_away(on)
        if on:
            busy = [s.label for s in self.reg.active()[:8] if s.status == BUSY]
            waiting = [s.label for s in self.reg.active()[:8] if s.status == WAITING]
            text = "Away mode on."
            if waiting:
                text += f" Waiting on you: {', '.join(waiting)}."
            if busy:
                text += f" Working: {', '.join(busy)}."
            text += " I'll tell you when sessions need you."
        else:
            for p in list(self.pending.values()):
                if not p.future.done():
                    p.future.set_result({"decision": None})
            text = "Away mode off. Updates paused until you turn it back on."
        await self.emit(Outbound(INFO, text, listen=False))

    async def _deliver(self, s: Session, instruction: str) -> str:
        status = await self.runner.deliver(s, instruction)
        if status.startswith("typed into"):
            self._typed.setdefault(s.id, []).append((" ".join(instruction.split()), time.time()))
            del self._typed[s.id][:-10]
        self.reg.state.focus = s.id
        self.reg.save()
        return status

    # ----------------------------------------------------------- relay tools
    def _tool_handlers(self):
        async def send_instruction(inp):
            s = self.reg.resolve(inp.get("session", ""))
            if not s:
                raise DeliveryError(f"no session called {inp.get('session')!r}")
            waiting = self._pending_in(s.id)
            if waiting:
                raise DeliveryError(f"{s.label} is waiting for permission to {_clip(waiting[0].summary, 120)}; "
                                    "answer that with answer_permission first")
            return await self._deliver(s, inp.get("instruction", ""))

        async def answer_permission(inp):
            p = self._find_pending(inp.get("session", ""))
            if not p:
                raise DeliveryError(f"nothing is waiting for permission in {inp.get('session') or 'any session'}")
            return self.answer_permission(p, bool(inp.get("allow")), str(inp.get("message") or ""))

        async def start_session(inp):
            return await self.runner.start_new(inp.get("project", ""), inp.get("instruction", ""))

        async def get_last_output(inp):
            s = self.reg.resolve(inp.get("session", ""))
            if not s:
                raise DeliveryError(f"no session called {inp.get('session')!r}")
            return (s.last_message or "Nothing recorded for that session yet.")[:8000]

        async def list_projects(inp):
            names = self.runner.project_names()
            return ", ".join(names) if names else "No project folders found under the configured roots."

        async def set_away(inp):
            on = bool(inp.get("on"))
            self.reg.set_away(on)
            return "away mode on" if on else "away mode off"

        return {
            "send_instruction": send_instruction,
            "answer_permission": answer_permission,
            "start_session": start_session,
            "get_last_output": get_last_output,
            "list_projects": list_projects,
            "set_away": set_away,
        }

    # -------------------------------------------------------------- status
    def _where(self, s: Session) -> str:
        att = self.reg.live_attachment(s)
        if s.id in self.runner.running:
            return "running from the bridge"
        if not att:
            return "not open anywhere"
        if att.headless:
            return "held by a headless claude process"
        return "open in a terminal (tmux)" if att.tmux_pane else "open in a terminal (not tmux)"

    def sessions_text(self) -> str:
        sessions = self.reg.active()[:10]
        if not sessions:
            return "No sessions yet."
        lines = []
        for s in sessions:
            mark = " [FOCUS]" if s.id == self.reg.state.focus else ""
            age = int((time.time() - s.updated_at) / 60)
            line = (f"- {s.label}{mark} (id {s.id[:8]}): {s.status}, {self._where(s)}, "
                    f"folder {_home(s.cwd)}, last activity {age} min ago")
            for p in self._pending_in(s.id):
                line += f". WAITING FOR PERMISSION to {_clip(p.summary, 200)} (use answer_permission)"
            if s.last_summary:
                line += f". Last update: {s.last_summary[:200]}"
            lines.append(line)
        return "\n".join(lines)

    def sessions_spoken(self) -> str:
        sessions = self.reg.active()[:6]
        away = f"Away mode is {'on' if self.reg.away else 'off'}."
        if not sessions:
            return f"{away} No sessions yet."
        parts = [f"{s.label} is {s.status}" for s in sessions]
        return f"{away} " + ", ".join(parts) + "."

    def state_dict(self) -> dict:
        return {
            "type": "state",
            "away": self.reg.away,
            "focus": (self.reg.get(self.reg.state.focus).label
                      if self.reg.state.focus and self.reg.get(self.reg.state.focus) else ""),
            "sessions": [
                {"id": s.id, "label": s.label, "status": s.status, "where": self._where(s),
                 "project": s.project, "updated_at": s.updated_at, "summary": s.last_summary}
                for s in self.reg.active()[:20]
            ],
        }
