"""Filesystem locations. Stdlib only: imported by the hook."""

import os
from pathlib import Path


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(os.environ.get("CCVB_CONFIG_DIR") or Path(base) / "ccvb")


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(os.environ.get("CCVB_STATE_DIR") or Path(base) / "ccvb")


def socket_path() -> Path:
    if os.environ.get("CCVB_SOCKET"):
        return Path(os.environ["CCVB_SOCKET"])
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and os.path.isdir(runtime):
        return Path(runtime) / "ccvb.sock"
    return state_dir() / "ccvb.sock"


def config_file() -> Path:
    return config_dir() / "config.toml"
