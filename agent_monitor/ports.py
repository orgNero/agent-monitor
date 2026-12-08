"""Configured localhost port search set for the board server (AGENT_MONITOR_PORTS)."""
import os

from . import state

DEFAULT_PORTS = "8765-8775"


def _parse_ports(spec):
    """Parse AGENT_MONITOR_PORTS: a single port, comma list, or inclusive range."""
    ports = []
    seen = set()

    def bad(reason):
        state.die(f"invalid AGENT_MONITOR_PORTS {spec!r}: {reason}")

    for raw in spec.split(","):
        part = raw.strip()
        if not part:
            bad("empty entry")
        if "-" in part:
            lo_s, _, hi_s = part.partition("-")
            lo_s, hi_s = lo_s.strip(), hi_s.strip()
            try:
                lo, hi = int(lo_s), int(hi_s)
            except ValueError:
                bad(f"malformed range {part!r}")
            if lo > hi:
                bad(f"descending range {part!r}")
            if lo < 1 or hi > 65535:
                bad(f"range {part!r} outside 1..65535")
            candidates = range(lo, hi + 1)
        else:
            try:
                candidates = [int(part)]
            except ValueError:
                bad(f"invalid port {part!r}")
            if not 1 <= candidates[0] <= 65535:
                bad(f"port {candidates[0]} outside 1..65535")
        for cand in candidates:
            if cand not in seen:
                seen.add(cand)
                ports.append(cand)
    if not ports:
        bad("no ports configured")
    return ports


def _configured_ports():
    spec = os.environ.get("AGENT_MONITOR_PORTS")
    if spec is None:
        spec = DEFAULT_PORTS
    return _parse_ports(spec), spec


def _parse_port_arg(argv):
    """Return (requested_port_or_None, remaining_args) for an optional --port N."""
    rest = []
    port = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--port":
            if i + 1 >= len(argv):
                state.die("--port needs a port number")
            port = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--port="):
            port = arg.split("=", 1)[1]
            i += 1
            continue
        rest.append(arg)
        i += 1
    return port, rest
