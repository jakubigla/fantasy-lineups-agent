"""Filesystem locations. Everything hangs off home(), which tests redirect."""

import os
from pathlib import Path
from typing import Literal

Account = Literal["h2h", "roto"]
# A Chrome profile: each Yahoo account's, and Basketball Monster's (``bbm``, #75), which
# never holds a Yahoo session.
Profile = Literal["h2h", "roto", "bbm"]
BBM: Profile = "bbm"


def home() -> Path:
    override = os.environ.get("LINEUPS_AGENT_HOME")
    return Path(override) if override else Path.home()


def data_dir() -> Path:
    return home() / ".local/share/fantasy-lineups-agent"


def config_file() -> Path:
    return home() / ".config/fantasy-lineups-agent/config.toml"


def profile_dir(profile: Profile) -> Path:
    return data_dir() / "profiles" / profile


def state_db() -> Path:
    return data_dir() / "state.sqlite3"


def notes_file() -> Path:
    return data_dir() / "notes.json"


def droppable_file() -> Path:
    return data_dir() / "droppable.json"


def hints_file() -> Path:
    return data_dir() / "hints.json"


def summaries_dir() -> Path:
    return data_dir() / "summaries"


def log_file() -> Path:
    return data_dir() / "agent.log"


def dashboard_file() -> Path:
    """The running cockpit server's pid, port, token and start (``dashboard.server``)."""
    return data_dir() / "dashboard.json"


def dashboard_log() -> Path:
    return data_dir() / "dashboard.log"
