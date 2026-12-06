"""Module entrypoint for `python3 -m agent_board`."""
import sys

from . import cli, state


if __name__ == "__main__":
    state.configure_paths(invoked_file=str(state.CODE_DIR / "board"))
    cli.main(sys.argv[1:])
