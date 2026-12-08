"""Module entrypoint for `python3 -m agent_monitor`."""
import sys

from . import cli, state


if __name__ == "__main__":
    state.configure_paths()
    cli.main(sys.argv[1:])
