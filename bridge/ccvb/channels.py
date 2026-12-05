"""Outbound message model shared by the phone app and Telegram channels."""

from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict

# kinds
UPDATE = "update"      # a session finished a turn / needs you (narrated)
REPLY = "reply"        # relay answering something you said
ERROR = "error"        # one-line failure
INFO = "info"          # short confirmations (away on/off etc.)


@dataclass
class Outbound:
    kind: str
    text: str
    session: str = ""          # label
    session_id: str = ""
    listen: bool = True        # app should open the mic after speaking
    id: int = 0
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["type"] = "message"
        return d
