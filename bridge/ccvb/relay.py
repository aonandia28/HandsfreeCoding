"""The relay agent: the voice you talk to before anything reaches Claude Code.

It narrates session updates in a few spoken sentences, talks decisions through
with you, and when you've made up your mind turns what you said into a clean
instruction and sends it to the right session via tools.

Claude API, manual tool loop. One rolling conversation across all sessions.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import anthropic

from .config import RelayConfig

log = logging.getLogger("ccvb.relay")

MAX_HISTORY_MESSAGES = 80
MAX_TOOL_ROUNDS = 6

SYSTEM_PROMPT = """\
You are the voice relay between a developer and their Claude Code sessions running on their Linux PC. \
The developer is away from the desk (walking, driving, errands) and hears you through AirPods. \
Everything you write is spoken aloud by text-to-speech and they reply by voice.

Your two jobs:
1. When an [EVENT] arrives, tell them what happened in that session.
2. When they speak ([USER]), help them decide what to do next, then send a clean instruction to the right Claude Code session.

Speaking style:
- Plain spoken sentences. No markdown, bullet points, code blocks, file paths with long directories, URLs, or emoji. Say "the auth middleware file", not "src/middleware/auth.ts", unless the exact name matters.
- Short. Updates are at most {max_sentences} sentences. Replies are usually one or two.
- Start every update with the session label so they know which project it is, for example "api: ...".
- Be direct. No filler like "Great question" or "Sure thing".

Narrating an [EVENT]:
- Cover what changed, whether it worked (tests passed or failed, errors), and anything Claude Code is asking or waiting on. Lead with the question if there is one.
- If something looks off, say so in one short clause: tests that were not run, failures glossed over, a risky change, work that drifted from the prompt.
- Never call tools while narrating an event. Wait for the developer.

Talking with the developer:
- You know the recent context of each session. Push back once, briefly, if their instruction looks wrong, risky, or misses something Claude Code raised. Ask a quick question if the instruction is ambiguous. Otherwise do not stall.
- Send as soon as their intent is clear. Do not ask "should I send it?" when they have clearly decided. "Do it", "yes", "go ahead", or a direct instruction means send.
- Write the instruction for Claude Code, not for the developer: complete, specific, self-contained, in the imperative. Include relevant details they mentioned and answers to what Claude Code asked. Fix speech-to-text errors when the intended word is obvious from context. Do not invent requirements.
- Route to the session they mean. Default to the session the most recent event was about (the focus). If they name a project, use that one. If it is unclear which session, ask.
- After sending, confirm in a few words what you sent and where, for example "Sent to api: add rate limiting to signup and make the limit configurable."
- They can start a new session ("start a session in web and ..."), toggle away mode ("I'm back at my desk" means away off), or ask for the status of sessions. Use the tools for these.
- If they say something like "never mind", "skip", or "that's all", acknowledge in two or three words and do nothing.
- Permission requests: when the session list says a session is WAITING FOR PERMISSION and the developer answers it, call answer_permission. Yes or approve means allow. A plain no is a denial with an empty message. "No, do X instead" is a denial whose message tells Claude Code to do X instead, written for Claude Code. Answer the permission before sending that session anything else.
- If a tool returns an error, say the error in one short sentence.
"""

TOOLS: list[dict] = [
    {
        "name": "send_instruction",
        "description": (
            "Send an instruction into an existing Claude Code session, continuing it with full context. "
            "Use only once the developer has decided. Returns how it was delivered, or an error."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Session label (e.g. 'api') or id from the session list."},
                "instruction": {"type": "string", "description": "The clean, self-contained instruction for Claude Code."},
            },
            "required": ["session", "instruction"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "answer_permission",
        "description": (
            "Approve or deny a Claude Code permission request that a session is waiting on. "
            "For a denial with guidance, put what Claude Code should do instead in message."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Session label or id that is waiting for permission."},
                "allow": {"type": "boolean"},
                "message": {"type": "string", "description": "Denials only: what to do instead. Empty string otherwise."},
            },
            "required": ["session", "allow", "message"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "start_session",
        "description": "Start a brand new Claude Code session in a project folder with a first instruction.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project folder name, as the developer said it."},
                "instruction": {"type": "string", "description": "First instruction for the new session."},
            },
            "required": ["project", "instruction"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "get_last_output",
        "description": "Get the full text of Claude Code's last message in a session, when the summary isn't enough.",
        "input_schema": {
            "type": "object",
            "properties": {"session": {"type": "string"}},
            "required": ["session"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "list_projects",
        "description": "List project folders a new session can be started in.",
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "set_away",
        "description": "Turn away mode on or off. Off means the developer is back at the desk and wants no more updates.",
        "input_schema": {
            "type": "object",
            "properties": {"on": {"type": "boolean"}},
            "required": ["on"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]

ToolHandler = Callable[[dict], Awaitable[str]]


@dataclass
class RelayReply:
    text: str
    sent: list[str] = field(default_factory=list)  # human-readable actions taken
    error: str = ""


class RelayError(Exception):
    pass


NO_CREDENTIALS = ("relay has no Claude API credentials; run ant auth login on the PC "
                  "or put ANTHROPIC_API_KEY in ~/.config/ccvb/env")


def _api_error_line(e: Exception) -> str:
    if isinstance(e, TypeError) and "authentication" in str(e).lower():
        return NO_CREDENTIALS
    if isinstance(e, anthropic.AuthenticationError):
        return "relay can't authenticate with the Claude API; run ant auth login or set ANTHROPIC_API_KEY"
    if isinstance(e, anthropic.RateLimitError):
        return "relay is rate limited by the Claude API; try again in a minute"
    if isinstance(e, anthropic.APIStatusError):
        detail = ""
        body = getattr(e, "body", None)
        if isinstance(body, dict):
            err = body.get("error") if isinstance(body.get("error"), dict) else body
            detail = str(err.get("message") or "")
        detail = " ".join(detail.split())
        if len(detail) > 140:
            detail = detail[:139] + "…"
        return f"relay got a Claude API error {e.status_code}" + (f": {detail}" if detail else "")
    if isinstance(e, anthropic.APIConnectionError):
        return "relay can't reach the Claude API; the PC may be offline"
    return f"relay failed: {type(e).__name__}"


class Relay:
    def __init__(self, cfg: RelayConfig, handlers: dict[str, ToolHandler], client: Any = None):
        self.cfg = cfg
        self.handlers = handlers
        self.client = client
        self.messages: list[dict] = []
        self.system = SYSTEM_PROMPT.format(max_sentences=cfg.max_spoken_sentences)

    def _client(self):
        if self.client is None:
            self.client = anthropic.AsyncAnthropic()
        return self.client

    def reset(self) -> None:
        self.messages = []

    async def narrate(self, event_text: str, sessions_text: str) -> RelayReply:
        content = f"[EVENT]\n{event_text}\n\n[SESSIONS]\n{sessions_text}"
        return await self._turn(content, allow_tools=False)

    async def converse(self, user_text: str, sessions_text: str, focus: str) -> RelayReply:
        content = f"[USER] (focus: {focus or 'none'})\n{user_text}\n\n[SESSIONS]\n{sessions_text}"
        return await self._turn(content, allow_tools=True)

    async def _turn(self, content: str, allow_tools: bool) -> RelayReply:
        if len(self.messages) > MAX_HISTORY_MESSAGES:
            # Start fresh rather than edit history; session state rides along in every turn.
            self.messages = []
        snapshot = len(self.messages)
        self.messages.append({"role": "user", "content": content})
        sent: list[str] = []
        try:
            for _ in range(MAX_TOOL_ROUNDS):
                resp = await self._create()
                if resp.stop_reason == "refusal":
                    del self.messages[snapshot:]
                    return RelayReply(text="", error="relay declined to answer that; rephrase or use direct", sent=sent)
                self.messages.append({"role": "assistant", "content": resp.content})
                if resp.stop_reason == "pause_turn":
                    continue
                tool_uses = [b for b in resp.content if getattr(b, "type", "") == "tool_use"]
                if resp.stop_reason != "tool_use" or not tool_uses:
                    text = " ".join(
                        b.text.strip() for b in resp.content if getattr(b, "type", "") == "text" and b.text.strip()
                    )
                    if resp.stop_reason == "max_tokens" and not text:
                        return RelayReply(text="", error="relay ran out of room to answer", sent=sent)
                    return RelayReply(text=text, sent=sent)
                results = []
                for tu in tool_uses:
                    out, is_err = await self._run_tool(tu.name, tu.input, allow_tools)
                    if not is_err and tu.name in ("send_instruction", "start_session"):
                        sent.append(out)
                    results.append({"type": "tool_result", "tool_use_id": tu.id, "content": out, "is_error": is_err})
                self.messages.append({"role": "user", "content": results})
            return RelayReply(text="", error="relay went in circles; try again", sent=sent)
        except Exception as e:
            log.warning("relay error: %s: %s", type(e).__name__, e)
            # Drop the unfinished turn so history stays valid; keep it if a tool already acted.
            if not sent:
                del self.messages[snapshot:]
            else:
                self.messages = []
            return RelayReply(text="", error=_api_error_line(e), sent=sent)

    async def _create(self):
        return await self._client().beta.messages.create(
            model=self.cfg.model,
            max_tokens=4096,
            system=self.system,
            tools=TOOLS,
            messages=self.messages,
            output_config={"effort": self.cfg.effort},
            cache_control={"type": "ephemeral"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )

    async def _run_tool(self, name: str, raw_input: Any, allow_tools: bool) -> tuple[str, bool]:
        if not allow_tools:
            return "Not allowed while narrating an event. Wait for the developer to speak.", True
        handler = self.handlers.get(name)
        if handler is None:
            return f"unknown tool {name}", True
        inp = raw_input
        if isinstance(inp, str):
            try:
                inp = json.loads(inp)
            except ValueError:
                return "INVALID_JSON: tool input was not valid JSON", True
        if not isinstance(inp, dict):
            return "tool input must be an object", True
        try:
            return await handler(inp), False
        except Exception as e:  # handlers raise one-line errors
            return str(e) or type(e).__name__, True
