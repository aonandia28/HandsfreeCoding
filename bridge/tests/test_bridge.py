import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import anthropic
import httpx2 as httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer, TestClient

from ccvb.bridge import Bridge
from ccvb.channels import UPDATE, REPLY, ERROR, INFO
from ccvb.daemon import Daemon
from ccvb.registry import Attachment, WAITING, BUSY, IDLE
from ccvb.relay import Relay, TOOLS
from ccvb.server import AppServer
from conftest import response, text_block, tool_block, read_log


def make_bridge(env, client):
    relay = Relay(env.cfg.relay, {}, client=client)
    b = Bridge(env.cfg, env.registry, env.state, relay=relay)
    out = []

    async def sink(m):
        out.append(m)
    b.add_sink(sink)
    return b, out


def hook(name, sid="s-api", cwd=None, spawned=False, proc=None, tmux=None, **extra):
    ev = {"hook_event_name": name, "session_id": sid, "cwd": cwd or "/tmp", **extra}
    return {"type": "hook", "event": ev, "spawned": spawned, "proc": proc, "tmux": tmux}


async def wait_for(pred, timeout=10):
    t0 = time.time()
    while not pred():
        if time.time() - t0 > timeout:
            raise AssertionError("timed out")
        await asyncio.sleep(0.02)


# ------------------------------------------------------------------ narration
async def test_stop_is_narrated_only_in_away_mode(env, fake_api):
    client = fake_api([response(text_block("api: Added rate limiting, tests pass. Claude asks about signup."))])
    b, out = make_bridge(env, client)
    cwd = str(env.projects / "api")
    await b.handle_hook(hook("SessionStart", cwd=cwd))
    await b.handle_hook(hook("Stop", cwd=cwd, last_assistant_message="Done. Should I add it to signup too?"))
    await b.drain()
    assert out == []  # away off: silent
    env.registry.set_away(True)
    await b.handle_hook(hook("Stop", cwd=cwd, last_assistant_message="Done. Should I add it to signup too?"))
    await b.drain()
    assert [m.kind for m in out] == [UPDATE]
    assert out[0].text.startswith("api: Added rate limiting")
    assert out[0].session == "api" and out[0].listen
    call = client.messages.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["output_config"] == {"effort": "low"}
    assert call["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in call["betas"]
    user_turn = call["messages"][0]["content"]
    assert "[EVENT]" in user_turn and "Should I add it to signup too?" in user_turn
    assert env.registry.state.focus == "s-api"
    assert env.registry.get("s-api").last_summary.startswith("api: Added")


async def test_event_narration_cannot_call_tools(env, fake_api):
    client = fake_api([
        response(tool_block("send_instruction", {"session": "api", "instruction": "yolo"})),
        response(text_block("api: finished.")),
    ])
    b, out = make_bridge(env, client)
    called = []
    b.relay.handlers["send_instruction"] = lambda inp: called.append(inp)
    env.registry.set_away(True)
    await b.handle_hook(hook("Stop", cwd=str(env.projects / "api"), last_assistant_message="ok"))
    await b.drain()
    assert called == []
    tool_result = client.messages.calls[1]["messages"][2]["content"][0]
    assert tool_result["is_error"] is True and "Not allowed" in tool_result["content"]
    assert out[0].text == "api: finished."


async def test_relay_down_still_tells_you_something(env, fake_api):
    err = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    client = fake_api([err])
    b, out = make_bridge(env, client)
    env.registry.set_away(True)
    await b.handle_hook(hook("Stop", cwd=str(env.projects / "api"),
                             last_assistant_message="Refactored the parser. All 42 tests pass. Want me to push?"))
    await b.drain()
    assert [m.kind for m in out] == [UPDATE, ERROR]
    assert out[0].text.startswith("api finished a turn: Refactored the parser.")
    assert out[1].text == "relay can't reach the Claude API; the PC may be offline"
    assert b.relay.messages == []  # failed turn removed, history stays valid


async def test_permission_prompt_marks_waiting_and_narrates(env, fake_api):
    client = fake_api([response(text_block("api needs permission to run npm install."))])
    b, out = make_bridge(env, client)
    env.registry.set_away(True)
    await b.handle_hook(hook("Notification", cwd=str(env.projects / "api"), notification_type="permission_prompt",
                             message="Claude needs your permission to use Bash"))
    await b.handle_hook(hook("Notification", cwd=str(env.projects / "api"), notification_type="idle_prompt",
                             message="Claude is waiting for your input"))
    await b.drain()
    assert env.registry.get("s-api").status == WAITING
    assert len(out) == 1 and out[0].kind == UPDATE


async def test_spawned_sessions_dont_double_report(env, fake_api):
    b, out = make_bridge(env, fake_api([]))
    env.registry.set_away(True)
    await b.handle_hook(hook("SessionStart", spawned=True, proc={"pid": 1, "starttime": 1, "headless": True}))
    await b.handle_hook(hook("Stop", spawned=True, last_assistant_message="x"))
    await b.drain()
    assert out == []
    assert env.registry.get("s-api").attached is None


async def test_session_start_attaches_terminal_and_tmux(env, fake_api, fake_terminal):
    b, _ = make_bridge(env, fake_api([]))
    p, start = fake_terminal()
    await b.handle_hook(hook("SessionStart", sid="old", proc={"pid": p.pid, "starttime": start, "headless": False}))
    # /clear in the same terminal starts a new session id on the same pid
    await b.handle_hook(hook("SessionStart", sid="new", proc={"pid": p.pid, "starttime": start, "headless": False},
                             tmux={"socket": "/tmp/s", "pane": "%1"}))
    assert env.registry.get("old").attached is None
    att = env.registry.get("new").attached
    assert att.pid == p.pid and att.tmux_pane == "%1"
    await b.handle_hook(hook("SessionEnd", sid="new", proc={"pid": p.pid, "starttime": start}))
    assert env.registry.get("new").attached is None


async def test_typing_at_desk_turns_away_off(env, fake_api, fake_terminal):
    b, out = make_bridge(env, fake_api([]))
    p, start = fake_terminal()
    env.registry.set_away(True)
    await b.handle_hook(hook("SessionStart", proc={"pid": p.pid, "starttime": start, "headless": False},
                             tmux={"socket": "/tmp/s", "pane": "%1"}))
    # Text we typed ourselves via tmux must not count as you being back.
    b._typed["s-api"] = [("run tests", time.time() - 900)]  # queued while busy, submitted 15 min later
    await b.handle_hook(hook("UserPromptSubmit", prompt="run  tests"))
    assert env.registry.away
    assert b._typed["s-api"] == []
    await b.handle_hook(hook("UserPromptSubmit", prompt="hmm let me look"))
    assert not env.registry.away
    assert out[-1].kind == INFO and "away mode is off" in out[-1].text


# --------------------------------------------------------------- conversation
async def test_converse_sends_instruction_via_tool(env, fake_api):
    client = fake_api([
        response(text_block("Sending."), tool_block("send_instruction", {
            "session": "api", "instruction": "Apply the same rate limiting to signup and make the limit configurable."})),
        response(text_block("Sent to api: rate limit signup, configurable.")),
    ])
    b, out = make_bridge(env, client)
    env.registry.upsert("s-api", cwd=str(env.projects / "api"))
    env.registry.state.focus = "s-api"
    await b.handle_input("yeah do signup too but make the limit configurable")
    await wait_for(lambda: out)
    assert out[0].kind == REPLY and out[0].text == "Sent to api: rate limit signup, configurable."
    assert out[0].listen is False  # decision made, don't hot-mic
    first = client.messages.calls[0]
    assert first["tools"] == TOOLS
    assert "(focus: api)" in first["messages"][0]["content"]
    await wait_for(lambda: read_log(env.log))
    assert read_log(env.log)[0]["prompt"] == "Apply the same rate limiting to signup and make the limit configurable."


async def test_converse_pushback_keeps_listening(env, fake_api):
    client = fake_api([response(text_block("Claude asked whether to keep the old endpoint. Keep it?"))])
    b, out = make_bridge(env, client)
    await b.handle_input("ship it")
    await wait_for(lambda: out)
    assert out[0].kind == REPLY and out[0].listen is True
    assert read_log(env.log) == []


async def test_tool_errors_flow_back_to_relay(env, fake_api):
    client = fake_api([
        response(tool_block("send_instruction", {"session": "ghost", "instruction": "x"})),
        lambda kw: response(text_block("There's no session called ghost.")),
    ])
    b, out = make_bridge(env, client)
    await b.handle_input("tell ghost to do x")
    await wait_for(lambda: out)
    tr = client.messages.calls[1]["messages"][2]["content"][0]
    assert tr["is_error"] and "no session called 'ghost'" in tr["content"]
    assert out[0].text == "There's no session called ghost."


async def test_local_commands_skip_the_relay(env, fake_api):
    b, out = make_bridge(env, fake_api([]))
    env.registry.upsert("s-web", cwd=str(env.projects / "web-app"), status=BUSY)
    await b.handle_input("/away")
    assert env.registry.away and out[-1].kind == INFO
    assert out[-1].text.startswith("Away mode on. Working: web-app.")
    await b.handle_input("I'm back.")
    assert not env.registry.away
    await b.handle_input("status")
    assert "Away mode is off" in out[-1].text
    env.registry.upsert("s-api", cwd=str(env.projects / "api"))
    env.registry.state.focus = "s-api"
    await b.handle_input("direct: run the linter")
    assert out[-1].text == "sent to api"
    await wait_for(lambda: read_log(env.log))
    assert read_log(env.log)[0]["prompt"] == "run the linter"


async def test_relay_auth_error_is_one_line(env, fake_api):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    err = anthropic.AuthenticationError("bad key", response=httpx.Response(401, request=req), body=None)
    b, out = make_bridge(env, fake_api([err]))
    await b.handle_input("hello")
    assert out[-1].kind == ERROR
    assert out[-1].text.startswith("relay can't authenticate")
    assert "direct" in out[-1].text


async def test_relay_without_credentials_is_one_line(env, fake_api):
    err = TypeError("Could not resolve authentication method. Expected one of api_key, auth_token, or credentials")
    b, out = make_bridge(env, fake_api([err]))
    await b.handle_input("hello")
    assert out[-1].kind == ERROR and out[-1].text.startswith("relay has no Claude API credentials")


async def test_run_result_errors_and_denials(env, fake_api, monkeypatch):
    client = fake_api([lambda kw: response(text_block("api: tried npm install but it was blocked."))])
    b, out = make_bridge(env, client)
    s = env.registry.upsert("s-api", cwd=str(env.projects / "api"))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "fail")
    await b.runner.deliver(s, "x")
    await wait_for(lambda: out)
    assert out[0].kind == ERROR and out[0].text == "api: claude failed: Error: session file is locked"
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "denied")
    await b.runner.deliver(s, "install")
    await wait_for(lambda: len(out) == 2)
    assert "Blocked by permissions: Bash: npm install left-pad" in client.messages.calls[0]["messages"][0]["content"]


async def test_history_persists_across_restart(env, fake_api):
    b, out = make_bridge(env, fake_api([]))
    await b.handle_input("/away")
    await b.handle_input("/back")
    b2, _ = make_bridge(env, fake_api([]))
    assert [m.id for m in b2.history_since(0)] == [1, 2]
    assert b2.history_since(1)[0].text.startswith("Away mode off")


# -------------------------------------------------------------------- server
async def test_server_auth_ws_replay_and_say(env, fake_api):
    client = fake_api([response(text_block("Got it."))])
    b, _ = make_bridge(env, client)
    await b.handle_input("/away")  # history id 1
    srv = AppServer(b, "test-token")
    async with TestClient(TestServer(srv.app())) as c:
        r = await c.get("/v1/health")
        assert (await r.json())["ok"]
        assert (await c.get("/v1/state")).status == 401
        assert (await c.get("/v1/state", headers={"Authorization": "Bearer nope"})).status == 401
        from aiohttp import WSServerHandshakeError
        with pytest.raises(WSServerHandshakeError) as exc:
            await c.ws_connect("/v1/ws", headers={"Authorization": "Bearer wrong"})
        assert exc.value.status == 401
        ws = await c.ws_connect("/v1/ws", headers={"Authorization": "Bearer test-token"})
        await ws.send_json({"type": "hello", "since": 0})
        replay = await ws.receive_json()
        assert replay["type"] == "message" and replay["replay"] and replay["id"] == 1
        assert (await ws.receive_json())["type"] == "hello"
        state = await ws.receive_json()
        assert state["type"] == "state" and state["away"] is True
        await ws.send_json({"type": "say", "text": "hey"})
        live = await ws.receive_json()
        assert live["kind"] == "reply" and live["text"] == "Got it." and "replay" not in live
        assert (await ws.receive_json())["type"] == "state"
        await ws.send_json({"type": "away", "on": False})
        info = await ws.receive_json()
        assert info["kind"] == "info"
        st = await ws.receive_json()
        assert st["away"] is False
        await ws.send_json({"type": "hello", "since": 3})
        assert (await ws.receive_json())["type"] == "hello"  # nothing newer to replay
        await ws.close()


# ----------------------------------------------------------------- end to end
async def test_end_to_end_real_hook_process_into_daemon(env, fake_api):
    d = Daemon(env.cfg, state_dir=env.state, socket_path=env.tmp / "d.sock")
    d.bridge.relay.client = fake_api([response(text_block("api: all done, tests pass."))])
    seen = []

    async def sink(m):
        seen.append(m)
    d.bridge.add_sink(sink)
    await d.start()
    try:
        d.registry.set_away(True)
        root = Path(__file__).resolve().parents[1]
        envv = dict(os.environ, CCVB_SOCKET=str(env.tmp / "d.sock"))
        for payload in [
            {"hook_event_name": "SessionStart", "session_id": "e2e-1", "cwd": str(env.projects / "api"),
             "source": "startup"},
            {"hook_event_name": "Stop", "session_id": "e2e-1", "cwd": str(env.projects / "api"),
             "last_assistant_message": "All done. Tests pass."},
        ]:
            t0 = time.time()
            r = subprocess.run([sys.executable, "-m", "ccvb.hook"], input=json.dumps(payload), text=True,
                               env=envv, cwd=root, capture_output=True)
            assert r.returncode == 0 and time.time() - t0 < 2
        await wait_for(lambda: seen)
        assert seen[0].kind == UPDATE and seen[0].text == "api: all done, tests pass."
        assert d.registry.get("e2e-1").label == "api"
        # control socket
        reader, writer = await asyncio.open_unix_connection(str(env.tmp / "d.sock"))
        writer.write(b'{"type":"ctl","cmd":"status"}\n')
        await writer.drain()
        resp = json.loads(await reader.readline())
        assert resp["ok"] and resp["state"]["away"] is True
        writer.close()
    finally:
        await d.stop()
    assert not (env.tmp / "d.sock").exists()


async def test_telegram_accepts_only_you_and_replies(env, fake_api):
    from ccvb.telegram import TelegramChannel
    me, stranger = 111, 999
    sent, polls = [], []
    updates = [
        {"update_id": 5, "message": {"from": {"id": stranger}, "text": "/away"}},
        {"update_id": 6, "message": {"from": {"id": me}, "text": "/start"}},
        {"update_id": 7, "message": {"from": {"id": me}, "text": "status"}},
    ]

    async def get_updates(request):
        body = await request.json()
        polls.append(body["offset"])
        batch = [u for u in updates if u["update_id"] >= body["offset"]]
        if not batch:
            await asyncio.sleep(0.05)
        return web.json_response({"ok": True, "result": batch})

    async def send_message(request):
        sent.append(await request.json())
        return web.json_response({"ok": True, "result": {}})

    app = web.Application()
    app.router.add_post("/botTOKEN/getUpdates", get_updates)
    app.router.add_post("/botTOKEN/sendMessage", send_message)
    server = TestServer(app)
    await server.start_server()
    b, out = make_bridge(env, fake_api([]))
    tg = TelegramChannel(b, "TOKEN", me, api_base=str(server.make_url("")))
    task = asyncio.create_task(tg.run())
    try:
        await wait_for(lambda: len(sent) >= 2)
        await b.drain()
        assert not env.registry.away, "a stranger's /away must be ignored"
        assert all(m["chat_id"] == me for m in sent)
        assert sent[0]["text"].startswith("Connected.")
        assert sent[1]["text"].startswith("Away mode is off.")
        await wait_for(lambda: polls and polls[-1] == 8)  # offsets advance past handled updates
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await server.close()


# ---------------------------------------------------------------- permissions
def perm(sid="s-api", cwd=None, tool="Bash", tool_input=None, spawned=False, headless=False):
    ev = {"hook_event_name": "PermissionRequest", "session_id": sid, "cwd": cwd or "/tmp", "tool_name": tool,
          "tool_input": tool_input if tool_input is not None else {"command": "npm install lodash"},
          "permission_suggestions": []}
    return {"type": "permission", "event": ev, "spawned": spawned,
            "proc": {"pid": 1, "starttime": 1, "headless": headless}, "tmux": None}


async def test_permission_without_away_answers_at_once(env, fake_api):
    b, out = make_bridge(env, fake_api([]))
    t0 = time.time()
    assert await b.request_permission(perm()) == {"decision": None}
    assert time.time() - t0 < 0.1 and out == [] and not b.pending


async def test_permission_asked_aloud_and_approved_with_yes(env, fake_api):
    client = fake_api([response(text_block("api wants to run npm install lodash. Approve?"))])
    b, out = make_bridge(env, client)
    env.registry.set_away(True)
    task = asyncio.create_task(b.request_permission(perm(cwd=str(env.projects / "api"))))
    await wait_for(lambda: out)
    assert out[0].kind == UPDATE and out[0].listen and out[0].text.endswith("Approve?")
    assert env.registry.get("s-api").status == WAITING
    narration = client.messages.calls[0]["messages"][0]["content"]
    assert "npm install lodash" in narration and "WAITING FOR PERMISSION" in narration
    await b.handle_input("Yes.")
    assert await asyncio.wait_for(task, 2) == {"decision": "allow"}
    assert out[-1].kind == INFO and out[-1].text == "Approved. api can run npm install lodash."
    assert env.registry.get("s-api").status == BUSY and not b.pending


async def test_permission_denied_with_guidance_through_the_relay(env, fake_api):
    client = fake_api([
        response(text_block("api wants to run npm install lodash. Approve?")),
        response(tool_block("answer_permission", {"session": "api", "allow": False,
                                                  "message": "Use pnpm instead of npm."})),
        response(text_block("Denied. Told api to use pnpm.")),
    ])
    b, out = make_bridge(env, client)
    env.registry.set_away(True)
    task = asyncio.create_task(b.request_permission(perm(cwd=str(env.projects / "api"))))
    await wait_for(lambda: out)
    await b.handle_input("no, use pnpm")
    assert await asyncio.wait_for(task, 2) == {"decision": "deny", "message": "Use pnpm instead of npm."}
    results = [c for m in b.relay.messages if m["role"] == "user" and isinstance(m["content"], list)
               for c in m["content"] if isinstance(c, dict) and c.get("type") == "tool_result"]
    assert results[0]["content"].startswith("Denied. api won't run npm install lodash.")
    assert results[0]["is_error"] is False
    assert out[-1].kind == REPLY and out[-1].text == "Denied. Told api to use pnpm."


async def test_plain_yes_only_counts_right_after_the_question(env, fake_api):
    client = fake_api([response(text_block("api wants to run npm install lodash. Approve?")),
                       response(text_block("web: done."))])
    b, out = make_bridge(env, client)
    env.registry.set_away(True)
    task = asyncio.create_task(b.request_permission(perm(cwd=str(env.projects / "api"))))
    await wait_for(lambda: out)
    await b.handle_hook(hook("Stop", sid="s-web", cwd=str(env.projects / "web-app"), last_assistant_message="done"))
    await b.drain()
    assert out[-1].text == "web: done."
    b.relay.client = fake_api([response(text_block("Yes to what? api is waiting on npm install."))])
    await b.handle_input("yes")  # ambiguous now: goes to the relay, nothing approved
    assert not task.done()
    await b.handle_input("approve")  # explicit word works any time
    assert await asyncio.wait_for(task, 2) == {"decision": "allow"}


async def test_permission_notification_is_not_narrated_twice(env, fake_api):
    client = fake_api([response(text_block("api wants to run npm install lodash. Approve?"))])
    b, out = make_bridge(env, client)
    env.registry.set_away(True)
    cwd = str(env.projects / "api")
    task = asyncio.create_task(b.request_permission(perm(cwd=cwd)))
    await b.handle_hook(hook("Notification", cwd=cwd, notification_type="permission_prompt",
                             message="Claude needs your permission to use Bash"))
    await wait_for(lambda: out)
    await asyncio.sleep(0.2)
    assert len([m for m in out if m.kind == UPDATE]) == 1
    await b.handle_hook(hook("Stop", cwd=cwd, last_assistant_message="ok"))  # session moved on
    assert await asyncio.wait_for(task, 2) == {"decision": None}
    env.registry.set_away(False)
    await b.drain()


async def test_instruction_waits_for_the_permission_answer(env, fake_api):
    client = fake_api([response(text_block("api wants to run npm install lodash. Approve?"))])
    b, out = make_bridge(env, client)
    env.registry.set_away(True)
    task = asyncio.create_task(b.request_permission(perm(cwd=str(env.projects / "api"))))
    await wait_for(lambda: out)
    with pytest.raises(Exception, match="waiting for permission"):
        await b.relay.handlers["send_instruction"]({"session": "api", "instruction": "also fix the tests"})
    await b.set_away(False)  # back at the desk: hand it back to the terminal dialog
    assert await asyncio.wait_for(task, 2) == {"decision": None}


async def test_permission_end_to_end_real_hook_process(env, fake_api):
    sock = env.tmp / "p.sock"
    d = Daemon(env.cfg, state_dir=env.state, socket_path=sock)
    d.bridge.relay.client = fake_api([response(text_block("api wants to run npm install lodash. Approve?"))])
    seen = []

    async def sink(m):
        seen.append(m)
    d.bridge.add_sink(sink)
    await d.start()
    root = Path(__file__).resolve().parents[1]
    envv = dict(os.environ, CCVB_SOCKET=str(sock))
    payload = json.dumps(perm(cwd=str(env.projects / "api"))["event"])

    async def run_hook():
        p = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "ccvb.hook", cwd=root, env=envv,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        return p
    try:
        # Not away: no decision, no output, fast.
        t0 = time.time()
        p = await run_hook()
        so, _ = await p.communicate(payload.encode())
        assert p.returncode == 0 and so == b"" and time.time() - t0 < 3
        # Away: the hook waits for your answer and prints Claude Code's decision format.
        d.registry.set_away(True)
        p = await run_hook()
        p.stdin.write(payload.encode())
        p.stdin.close()
        await wait_for(lambda: seen)
        await d.bridge.handle_input("approve")
        so = await asyncio.wait_for(p.stdout.read(), 5)
        await p.wait()
        assert p.returncode == 0
        assert json.loads(so) == {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                                         "decision": {"behavior": "allow"}}}
        # Hook killed (you answered at the desk): the request is dropped.
        p = await run_hook()
        p.stdin.write(payload.encode())
        p.stdin.close()
        await wait_for(lambda: d.bridge.pending)
        p.kill()
        await p.wait()
        await wait_for(lambda: not d.bridge.pending)
    finally:
        d.registry.set_away(False)
        await d.stop()


async def test_long_typed_text_wrapped_by_claude_code_still_counts_as_ours(env, fake_api, fake_terminal):
    """Real Claude Code 2.1.337 wraps long typed text in <pasted_content> tags in UserPromptSubmit."""
    b, out = make_bridge(env, fake_api([]))
    p, start = fake_terminal()
    cwd = str(env.projects / "api")
    await b.handle_hook(hook("SessionStart", cwd=cwd, proc={"pid": p.pid, "starttime": start, "headless": False},
                             tmux={"socket": "/tmp/x", "pane": "%0"}))
    env.registry.set_away(True)
    long_text = "Reply with OK. " + " ".join(f"item{i} is fine." for i in range(160))
    b._typed["s-api"] = [(" ".join(long_text.split()), time.time())]
    wrapped = '\n\n<pasted_content id="b72b">\n' + long_text + "\n</pasted_content>"
    await b.handle_hook(hook("UserPromptSubmit", cwd=cwd, prompt=wrapped))
    assert env.registry.away, "the bridge's own typing must not switch away mode off"
    await b.handle_hook(hook("UserPromptSubmit", cwd=cwd, prompt="something I typed myself"))
    assert not env.registry.away
