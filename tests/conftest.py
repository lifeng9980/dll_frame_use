"""Each offline test owns its own real Windows mutex namespace.

Some tests deliberately leave an unconfirmed release pinned until process exit.
Isolate that evidence from later tests, while processes spawned *within* a test
still share the explicitly selected native name. No product fallback is used.
"""
from uuid import uuid4

import pytest


@pytest.fixture(autouse=True)
def isolated_station_mutex(monkeypatch):
    import irworkbench.station_ownership as ownership
    broker = ownership.MutexBroker(name='Local'+chr(92)+'IRWorkbench.Test.'+uuid4().hex)
    monkeypatch.setattr(ownership, '_DEFAULT_BROKER', broker)
