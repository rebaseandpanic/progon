"""With E2E_SLOW_AFTER=N set (the cosmic-ray-death-timeout row), every pytest session after the first N sleeps: from
then on each mutant runs into Cosmic Ray's own timeout (cosmic-ray.toml), so the run outlives its --timeout after a few
mutants were measured, whatever order Cosmic Ray takes them in. The baseline is the first session."""

import os
import time
from pathlib import Path


def pytest_sessionstart():
    after = os.environ.get("E2E_SLOW_AFTER")
    if not after:
        return
    counter = Path("/tmp/e2e-cosmic-ray-sessions")
    seen = int(counter.read_text()) if counter.is_file() else 0
    counter.write_text(str(seen + 1))
    if seen >= int(after):
        time.sleep(3600)
