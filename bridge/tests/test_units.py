import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from ccvb import hook, install, transcript, config as cfgmod
from ccvb.registry import Registry, Attachment, proc_alive


# ------------------------------------------------------------------ hook
def test_hook_build_message_and_send(tmp_path, monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1234,0")
    monkeypatch.setenv("TMUX_PANE", "%3")
    monkeypatch.setenv("CCVB_SPAWNED", "1")
    msg = hook.build_message({"session_id": "abc", "hook_event_name": "Stop"})
    assert msg["type"] == "hook"
    assert msg["tmux"] == {"socket": "/tmp/tmux-1000/default", "pane": "%3"}
    assert msg["spawned"] is True
    assert msg["event"]["session_id"] == "abc"

    path = str(tmp_path / "s.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    got = []

    def accept():
        c, _ = srv.accept()
        got.append(c.recv(65536))
        c.close()

    t = threading.Thread(target=accept)
    t.start()
    assert hook.send(msg, path) is True
    t.join(2)
    assert json.loads(got[0])["event"]["session_id"] == "abc"


def test_hook_send_without_daemon_is_silent_and_fast(tmp_path):
    t0 = time.time()
    assert hook.send({"x": 1}, str(tmp_path / "nope.sock")) is False
    assert time.time() - t0 < 0.5


def test_hook_main_never_fails(tmp_path):
    env = dict(os.environ, CCVB_SOCKET=str(tmp_path / "none.sock"))
    root = Path(__file__).resolve().parents[1]
    for stdin in ["not json", "", '{"session_id": "x"}', "[1,2]"]:
        t0 = time.time()
        r = subprocess.run([sys.executable, "-m", "ccvb.hook"], input=stdin, text=True, capture_output=True,
                           env=env, cwd=root)
        assert r.returncode == 0 and r.stdout == "" and r.stderr == ""
        assert time.time() - t0 < 2


def test_find_claude_process_walks_up(tmp_path):
    fake = tmp_path / "claude"
    fake.write_text("#!/usr/bin/env python3\nimport subprocess, sys\n"
                    "p = subprocess.Popen(['sleep', '30'])\nprint(p.pid, flush=True)\np.wait()\n")
    fake.chmod(0o755)
    parent = subprocess.Popen([str(fake), "-p"], stdout=subprocess.PIPE, text=True)
    try:
        child_pid = int(parent.stdout.readline())
        found = hook.find_claude_process(start_pid=child_pid)
        assert found["pid"] == parent.pid and found["headless"] is True
        assert found["starttime"] == hook._read_proc(parent.pid)[1]
        assert hook.find_claude_process(start_pid=1) is None
    finally:
        subprocess.run(["pkill", "-P", str(parent.pid)])
        parent.kill()
        parent.wait()


def test_is_claude_variants():
    assert hook._is_claude("claude", ["/home/u/.local/bin/claude"])
    assert hook._is_claude("node", ["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"])
    assert not hook._is_claude("bash", ["bash", "-c", "echo claude"])
    assert not hook._is_claude("python3", ["python3", "-m", "ccvb.hook"])


# -------------------------------------------------------------- registry
def test_registry_labels_resolve_and_persist(tmp_path):
    reg = Registry(tmp_path / "state.json")
    a = reg.upsert("11111111-aaaa", cwd="/home/u/code/api")
    b = reg.upsert("22222222-bbbb", cwd="/home/u/other/api")
    w = reg.upsert("33333333-cccc", cwd="/home/u/code/web-app")
    assert a.label == "api" and b.label == "api-2" and w.label == "web-app"
    assert reg.resolve("api") is a
    assert reg.resolve("api-2") is b
    assert reg.resolve("33333333") is w
    assert reg.resolve("web") is w
    assert reg.resolve("nothing") is None
    reg.state.focus = w.id
    assert reg.resolve("") is w
    a.superseded_by = "44444444-dddd"
    reg.upsert("44444444-dddd", cwd="/home/u/code/api", label="api-fork")
    assert reg.resolve("11111111-aaaa").id == "44444444-dddd"
    reg.save()
    reg2 = Registry(tmp_path / "state.json")
    assert reg2.get("22222222-bbbb").label == "api-2"
    assert reg2.state.focus == w.id


def test_registry_corrupt_state_recovers(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("{nope")
    reg = Registry(p)
    assert reg.state.sessions == {}
    assert (tmp_path / "state.corrupt").exists()


def test_live_attachment_detects_dead_and_reused_pids(tmp_path, fake_terminal):
    reg = Registry(tmp_path / "state.json")
    p, start = fake_terminal()
    s = reg.upsert("s1", cwd="/x")
    s.attached = Attachment(pid=p.pid, starttime=start)
    assert reg.live_attachment(s) is not None
    s.attached = Attachment(pid=p.pid, starttime=start + 1)  # same pid, different process
    assert reg.live_attachment(s) is None and s.attached is None
    s.attached = Attachment(pid=p.pid, starttime=start)
    p.kill()
    p.wait()
    assert not proc_alive(p.pid, start)
    assert reg.live_attachment(s) is None


# ------------------------------------------------------------ transcript
def _write_transcript(path: Path):
    entries = [
        {"type": "user", "message": {"role": "user", "content": "old prompt"}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "x0", "name": "Edit",
                                                       "input": {"file_path": "/p/old.py"}}]}},
        {"type": "user", "message": {"role": "user", "content": "add rate limiting to login"}},
        {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": ""}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Edit",
                                                       "input": {"file_path": "/p/src/login.py"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Bash",
                                                       "input": {"command": "pytest -q"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "is_error": True,
                                                  "content": "1 failed"}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t3", "name": "Write",
                                                       "input": {"file_path": "/p/src/limits.py"}}]}},
        {"type": "user", "isMeta": True, "message": {"content": "meta stuff"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Added limiter. One test fails."}]}},
    ]
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\nnot-json-line\n")


def test_transcript_last_turn(tmp_path):
    p = tmp_path / "t.jsonl"
    _write_transcript(p)
    act = transcript.last_turn(str(p))
    assert act.prompt == "add rate limiting to login"
    assert act.files_changed == ["/p/src/login.py", "/p/src/limits.py"]
    assert act.commands == ["pytest -q"]
    assert act.failed_commands == ["pytest -q"]
    assert act.last_text == "Added limiter. One test fails."
    d = act.describe("/p")
    assert "src/login.py" in d and "Failed: pytest -q" in d
    assert transcript.last_turn(str(tmp_path / "missing.jsonl")).prompt == ""


# ---------------------------------------------------------------- config
def test_config_roundtrip_and_validation(tmp_path):
    cfg = cfgmod.Config()
    assert cfgmod.ensure_token(cfg) and len(cfg.server.token) > 20
    cfg.claude.project_roots = ["~/a", '~/with "quote"']
    p = cfgmod.save(cfg, tmp_path / "c.toml")
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"
    back = cfgmod.load(p)
    assert back.server.token == cfg.server.token
    assert back.claude.project_roots == cfg.claude.project_roots
    (tmp_path / "bad.toml").write_text('[claude]\nattached_policy = "yolo"\n')
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.load(tmp_path / "bad.toml")
    (tmp_path / "bad2.toml").write_text('[nope]\nx = 1\n')
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.load(tmp_path / "bad2.toml")


# --------------------------------------------------------------- install
def test_hooks_install_preserves_existing_and_is_idempotent(tmp_path):
    settings = tmp_path / "settings.json"
    existing = {
        "model": "opus",
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "notify-send done"}]}],
                  "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard.sh"}]}]},
    }
    settings.write_text(json.dumps(existing))
    install.install_hooks(settings, python="/usr/bin/python3")
    install.install_hooks(settings, python="/usr/bin/python3")  # twice: no duplicates
    data = json.loads(settings.read_text())
    assert data["model"] == "opus"
    assert sorted(install.installed(data)) == sorted(install.HOOK_EVENTS)
    stop_cmds = [h["command"] for g in data["hooks"]["Stop"] for h in g["hooks"]]
    assert stop_cmds.count("notify-send done") == 1
    assert sum("ccvb.hook" in c for c in stop_cmds) == 1
    ours = [h for g in data["hooks"]["Stop"] for h in g["hooks"] if "ccvb.hook" in h["command"]][0]
    assert ours["async"] is True
    end = [h for g in data["hooks"]["SessionEnd"] for h in g["hooks"]][0]
    assert "async" not in end
    assert list(tmp_path.glob("settings.json.ccvb-backup-*"))
    install.uninstall_hooks(settings)
    data = json.loads(settings.read_text())
    assert install.installed(data) == []
    assert data["hooks"]["Stop"][0]["hooks"][0]["command"] == "notify-send done"
    assert "PreToolUse" in data["hooks"] and "SessionEnd" not in data["hooks"]


def test_hooks_install_refuses_invalid_json(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text("{broken")
    with pytest.raises(SystemExit):
        install.install_hooks(settings)
    assert settings.read_text() == "{broken"


def test_unit_text_mentions_module():
    t = install.unit_text("/opt/venv/bin/python")
    assert "ExecStart=/opt/venv/bin/python -m ccvb run" in t
    assert "Restart=always" in t


def test_transcript_from_real_claude_code_2_1_337():
    """Rows captured from a real Claude Code 2.1.337 session (trimmed to user/assistant)."""
    f = Path(__file__).with_name("fixtures") / "claude_2.1.337_transcript.jsonl"
    t = transcript.last_turn(str(f))
    assert t.prompt == "Use the Bash tool to run exactly this command and nothing else: touch typed.txt"
    assert t.commands == ["touch typed.txt"] and t.failed_commands == [] and t.tool_errors == 0
    assert t.last_text.startswith("I ran `touch typed.txt`")
    assert "Commands run: touch typed.txt" in t.describe("/home/dev/code/proj")


def test_doctor_api_check_uses_the_real_relay_request(tmp_path):
    import anthropic
    import httpx2 as httpx
    from ccvb.cli import _check_api
    from conftest import FakeClient, response, text_block
    cfg = cfgmod.Config()
    ok_client = FakeClient([response(text_block("ok"))])
    good, line, _ = _check_api(cfg, client=ok_client)
    assert good and "relay works" in line
    call = ok_client.messages.calls[0]
    assert call["output_config"] == {"effort": "low"} and call["fallbacks"] == "default"
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    bad = anthropic.BadRequestError("bad", response=httpx.Response(400, request=req),
                                    body={"type": "error", "error": {"type": "invalid_request_error",
                                                                      "message": "fallbacks: unknown value"}})
    good, _, err = _check_api(cfg, client=FakeClient([bad]))
    assert not good and err == "relay got a Claude API error 400: fallbacks: unknown value"
