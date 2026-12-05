"""Config file: ~/.config/ccvb/config.toml"""

from __future__ import annotations

import os
import secrets
import tomllib
from dataclasses import dataclass, field, asdict
from pathlib import Path

from . import paths

ATTACHED_POLICIES = ("fork", "takeover", "refuse")
PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan", "default")


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    token: str = ""


@dataclass
class RelayConfig:
    model: str = "claude-opus-5-5"
    effort: str = "low"
    # Voice-first: keep spoken output short.
    max_spoken_sentences: int = 3


@dataclass
class ClaudeConfig:
    binary: str = "claude"
    # Permission mode for runs the bridge starts or resumes (not terminal sessions).
    permission_mode: str = "acceptEdits"
    # What to do when the target session is open in a terminal that is NOT in tmux:
    #   fork     - resume a copy (--fork-session): full context, terminal untouched
    #   takeover - stop the terminal process, then resume the real session
    #   refuse   - say so and do nothing
    attached_policy: str = "fork"
    # Folders whose subfolders count as projects for "start a session in X".
    project_roots: list[str] = field(default_factory=lambda: ["~/code", "~/projects", "~/src"])
    extra_args: list[str] = field(default_factory=list)
    max_run_minutes: int = 90


@dataclass
class TelegramConfig:
    bot_token: str = ""
    user_id: int = 0


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    relay: RelayConfig = field(default_factory=RelayConfig)
    claude: ClaudeConfig = field(default_factory=ClaudeConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)

    def project_roots(self) -> list[Path]:
        return [Path(os.path.expanduser(p)).resolve() for p in self.claude.project_roots]


class ConfigError(Exception):
    pass


def _merge(dc, data: dict, section: str):
    for k, v in data.items():
        if not hasattr(dc, k):
            raise ConfigError(f"config: unknown key [{section}].{k}")
        setattr(dc, k, v)


def load(path: Path | None = None) -> Config:
    path = path or paths.config_file()
    cfg = Config()
    if path.exists():
        try:
            data = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"config: {path} is not valid TOML: {e}") from e
        for section, values in data.items():
            if not hasattr(cfg, section) or not isinstance(values, dict):
                raise ConfigError(f"config: unknown section [{section}]")
            _merge(getattr(cfg, section), values, section)
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    if cfg.claude.attached_policy not in ATTACHED_POLICIES:
        raise ConfigError(f"config: claude.attached_policy must be one of {ATTACHED_POLICIES}")
    if cfg.claude.permission_mode not in PERMISSION_MODES:
        raise ConfigError(f"config: claude.permission_mode must be one of {PERMISSION_MODES}")


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    raise TypeError(type(v))


def dump(cfg: Config) -> str:
    out = []
    for section, values in asdict(cfg).items():
        out.append(f"[{section}]")
        for k, v in values.items():
            out.append(f"{k} = {_toml_value(v)}")
        out.append("")
    return "\n".join(out)


def save(cfg: Config, path: Path | None = None) -> Path:
    path = path or paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(dump(cfg))
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


def ensure_token(cfg: Config) -> bool:
    """Generate a pairing token if missing. Returns True if one was created."""
    if cfg.server.token:
        return False
    cfg.server.token = secrets.token_urlsafe(32)
    return True
