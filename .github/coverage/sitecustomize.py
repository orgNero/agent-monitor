"""Bootstrap coverage in every interpreter when COVERAGE_PROCESS_START is set."""
import os

if os.environ.get("COVERAGE_PROCESS_START"):
    try:
        import coverage
    except ImportError:  # the install step runs before coverage exists
        pass
    else:
        coverage.process_startup()
