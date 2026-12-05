"""Pull a compact activity summary of the last turn out of a session transcript."""

from __future__ import annotations

import json
import re
import os
from dataclasses import dataclass, field

TAIL_BYTES = 2_000_000
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


@dataclass
class TurnActivity:
    prompt: str = ""
    files_changed: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    failed_commands: list[str] = field(default_factory=list)
    tool_errors: int = 0
    last_text: str = ""

    def describe(self, cwd: str = "") -> str:
        def rel(p: str) -> str:
            if cwd and p.startswith(cwd.rstrip("/") + "/"):
                return p[len(cwd.rstrip("/")) + 1 :]
            return p

        parts = []
        if self.prompt:
            parts.append(f"Prompt: {self.prompt[:300]}")
        if self.files_changed:
            parts.append("Files changed: " + ", ".join(rel(f) for f in self.files_changed[:15]))
        if self.commands:
            parts.append("Commands run: " + " | ".join(c[:120] for c in self.commands[-8:]))
        if self.failed_commands:
            parts.append("Failed: " + " | ".join(c[:120] for c in self.failed_commands[-5:]))
        if self.tool_errors:
            parts.append(f"Tool errors: {self.tool_errors}")
        return "\n".join(parts)


def _tail_lines(path: str) -> list[str]:
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        data = f.read()
    lines = data.split(b"\n")
    if size > TAIL_BYTES:
        lines = lines[1:]  # first line is probably partial
    return [l.decode(errors="replace") for l in lines if l.strip()]


def _is_real_prompt(e: dict) -> str | None:
    if e.get("type") != "user" or e.get("isMeta") or e.get("isSidechain"):
        return None
    c = (e.get("message") or {}).get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            return None
        texts = [b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(texts) if texts else None
    return None


def last_turn(path: str) -> TurnActivity:
    act = TurnActivity()
    if not path or not os.path.exists(path):
        return act
    entries = []
    for line in _tail_lines(path):
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    start = 0
    for i in range(len(entries) - 1, -1, -1):
        p = _is_real_prompt(entries[i])
        if p is not None:
            act.prompt = " ".join(re.sub(r"</?pasted_content\b[^>]*>", " ", p).split())
            start = i + 1
            break
    pending: dict[str, str] = {}  # tool_use_id -> bash command
    for e in entries[start:]:
        if e.get("isSidechain"):
            continue
        content = (e.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if e.get("type") == "assistant" and t == "tool_use":
                name, inp = b.get("name"), b.get("input") or {}
                if name in EDIT_TOOLS:
                    fp = inp.get("file_path") or inp.get("notebook_path")
                    if fp and fp not in act.files_changed:
                        act.files_changed.append(fp)
                elif name == "Bash" and inp.get("command"):
                    act.commands.append(inp["command"])
                    pending[b.get("id", "")] = inp["command"]
            elif e.get("type") == "assistant" and t == "text" and b.get("text", "").strip():
                act.last_text = b["text"].strip()
            elif e.get("type") == "user" and t == "tool_result" and b.get("is_error"):
                act.tool_errors += 1
                cmd = pending.get(b.get("tool_use_id", ""))
                if cmd:
                    act.failed_commands.append(cmd)
    return act
