"""Condition waits for test code only."""

import math
import time


def wait_until(predicate, *, describe, ceiling=60.0, step=0.01):
    """Return the first truthy sample. Report the observed state on expiry."""
    if not math.isfinite(ceiling) or ceiling < 60:
        raise ValueError("the wait ceiling must be at least 60 seconds and finite")
    if not math.isfinite(step) or step <= 0:
        raise ValueError("the poll step must be positive and finite")
    deadline = time.monotonic() + ceiling
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(step, remaining))
    raise AssertionError(f"wait expired after {ceiling:g} seconds, last state: {describe()}")
