"""Shared test configuration.

The app starts an in-process scheduler in its lifespan, and every TestClient
runs that lifespan. Tests must not spin up a real cron thread, so the scheduler
is off by default here; the scheduler tests opt back in explicitly.
"""

import os

os.environ.setdefault("RUSTY_FINANCE_SCHEDULER", "0")


import pytest


@pytest.fixture(autouse=True)
def _fresh_broker():
    """The app caches one broker per process; tests must not share it.

    Each test may select a different broker through env vars, and an in-memory
    venue's books must not carry over from one test to the next.
    """
    from api import broker

    broker.reset_broker()
    yield
    broker.reset_broker()
