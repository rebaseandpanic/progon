"""With E2E_SLOW_AFTER=N set (the mutmut-death mutationslow row), every test after the first N sleeps: from then on
each mutant runs into mutmut's own timeout, so the run outlives its --timeout after a few mutants were measured,
whatever order mutmut takes them in. mutmut's own runs of the tests (its stats, the clean run) count too."""

import os
import time
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def e2e_slow_gate():
    after = os.environ.get("E2E_SLOW_AFTER")
    if after:
        counter = Path("/tmp/e2e-mutmut-tests")
        seen = int(counter.read_text()) if counter.is_file() else 0
        counter.write_text(str(seen + 1))
        if seen >= int(after):
            time.sleep(3600)
    yield
