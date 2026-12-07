"""Internal stdlib package for the workspace-wide agent status board."""
from . import cli, commands, doctor, profile, retry, server, state, telemetry
from .cli import main
from .profile import load_project_profile
from .server import SafeBoardHandler
from .state import CODE_DIR, configure_paths

__all__ = [
    "CODE_DIR",
    "ROOT",
    "SafeBoardHandler",
    "cli",
    "commands",
    "configure_paths",
    "doctor",
    "load_project_profile",
    "main",
    "profile",
    "retry",
    "server",
    "state",
    "telemetry",
]


def __getattr__(name):
    if name == "ROOT":
        return state.ROOT
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
