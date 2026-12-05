"""Session registry and bridge state, persisted to state.json."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path

IDLE = "idle"          # turn finished, waiting for the next prompt
BUSY = "busy"          # working on a turn
WAITING = "waiting"    # blocked on a permission prompt / question in the TUI
ENDED = "ended"        # process exited (session can still be resumed)

STALE_AFTER = 7 * 24 * 3600


@dataclass
class Attachment:
    """A live claude process (usually a terminal) that has this session open."""
    pid: int
    starttime: int
    headless: bool = False
    tmux_socket: str = ""
    tmux_pane: str = ""


@dataclass
class Session:
    id: str
    cwd: str = ""
    transcript_path: str = ""
    label: str = ""
    status: str = IDLE
    updated_at: float = 0.0
    attached: Attachment | None = None
    spawned: bool = False          # created by the bridge (headless)
    superseded_by: str = ""        # set when we forked away from this session
    last_message: str = ""         # last assistant text (full)
    last_summary: str = ""         # last spoken summary

    @property
    def project(self) -> str:
        return os.path.basename(self.cwd.rstrip("/")) or self.cwd or "unknown"

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "Session":
        att = d.get("attached")
        d = dict(d)
        d["attached"] = Attachment(**att) if att else None
        known = Session.__dataclass_fields__.keys()
        return Session(**{k: v for k, v in d.items() if k in known})


def proc_alive(pid: int, starttime: int) -> bool:
    """True if pid is running and is the same process (guards pid reuse)."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read().decode(errors="replace")
        fields = stat[stat.rindex(")") + 2 :].split()
        if fields[0] in ("Z", "X"):  # zombie / dead
            return False
        return int(fields[19]) == starttime
    except (OSError, ValueError, IndexError):
        return False


@dataclass
class State:
    away: bool = False
    focus: str = ""
    sessions: dict[str, Session] = field(default_factory=dict)


class Registry:
    def __init__(self, path: Path):
        self.path = path
        self.state = State()
        self.load()

    # ---------- persistence ----------
    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            d = json.loads(self.path.read_text())
            self.state = State(
                away=bool(d.get("away", False)),
                focus=d.get("focus", ""),
                sessions={k: Session.from_dict(v) for k, v in d.get("sessions", {}).items()},
            )
        except (ValueError, TypeError, KeyError):
            # Corrupt state: keep a copy, start clean rather than crash.
            self.path.replace(self.path.with_suffix(".corrupt"))
            self.state = State()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        d = {
            "away": self.state.away,
            "focus": self.state.focus,
            "sessions": {k: s.to_dict() for k, s in self.state.sessions.items()},
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    # ---------- queries ----------
    @property
    def away(self) -> bool:
        return self.state.away

    def set_away(self, on: bool) -> None:
        self.state.away = on
        self.save()

    def get(self, sid: str) -> Session | None:
        return self.state.sessions.get(sid)

    def upsert(self, sid: str, **fields) -> Session:
        s = self.state.sessions.get(sid)
        if s is None:
            s = Session(id=sid)
            self.state.sessions[sid] = s
        for k, v in fields.items():
            if v is not None:
                setattr(s, k, v)
        s.updated_at = time.time()
        if not s.label:
            s.label = self._unique_label(s)
        return s

    def _unique_label(self, s: Session) -> str:
        base = s.project.lower().replace(" ", "-")
        taken = {o.label for o in self.state.sessions.values() if o is not s and o.label}
        if base not in taken:
            return base
        n = 2
        while f"{base}-{n}" in taken:
            n += 1
        return f"{base}-{n}"

    def live_attachment(self, s: Session) -> Attachment | None:
        a = s.attached
        if a and proc_alive(a.pid, a.starttime):
            return a
        if a:
            s.attached = None
        return None

    def detach_pid(self, pid: int, except_sid: str = "") -> None:
        for s in self.state.sessions.values():
            if s.id != except_sid and s.attached and s.attached.pid == pid:
                s.attached = None

    def active(self) -> list[Session]:
        now = time.time()
        out = [
            s for s in self.state.sessions.values()
            if not s.superseded_by and now - s.updated_at < STALE_AFTER
        ]
        return sorted(out, key=lambda s: s.updated_at, reverse=True)

    def resolve(self, ref: str) -> Session | None:
        """Find a session by id, id prefix, label or project name."""
        if not ref:
            return self.get(self.state.focus) if self.state.focus else None
        ref = ref.strip().lower()
        if ref in self.state.sessions:
            return self._follow(self.state.sessions[ref])
        sessions = self.active()
        for s in sessions:
            if s.id == ref or s.label == ref:
                return self._follow(s)
        for s in sessions:
            if len(ref) >= 6 and s.id.startswith(ref):
                return self._follow(s)
        matches = [s for s in sessions if s.project.lower() == ref]
        if not matches:
            matches = [s for s in sessions if ref in s.label or ref in s.project.lower()]
        return self._follow(matches[0]) if matches else None  # most recent first

    def _follow(self, s: Session) -> Session:
        seen = set()
        while s.superseded_by and s.superseded_by not in seen:
            seen.add(s.id)
            nxt = self.get(s.superseded_by)
            if not nxt:
                break
            s = nxt
        return s

    def prune(self) -> None:
        now = time.time()
        for sid in [k for k, s in self.state.sessions.items() if now - s.updated_at > 4 * STALE_AFTER]:
            del self.state.sessions[sid]
