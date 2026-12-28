"""Test bootstrap.

The integration package's __init__ imports Home Assistant, which we do not want
to require just to test the pure logic. Bind the source directory as a
lightweight package instead, so relative imports inside models.py and const.py
still resolve.

The Home Assistant level tests import the real package, as
custom_components.neighbourhood_watch, and never reach a relay: FakeRelayClient
below stands in for the WebSocket client.
"""

import sys
import types
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ROOT = REPO / "custom_components" / "neighbourhood_watch"

# Lets Home Assistant's loader find custom_components/ in this repository.
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

if "nw" not in sys.modules:
    package = types.ModuleType("nw")
    package.__path__ = [str(ROOT)]
    sys.modules["nw"] = package


import pytest  # noqa: E402


class FakeRelayClient:
    """Stands in for transport.RelayClient. Opens no connection of any kind."""

    instances: list["FakeRelayClient"] = []

    def __init__(self, session, url, token, client_id, *, on_snapshot, on_update,
                 on_link, on_rejected):
        self.url = url
        self.token = token
        self.client_id = client_id
        self.on_snapshot = on_snapshot
        self.on_update = on_update
        self.on_link = on_link
        self.on_rejected = on_rejected
        self.connected = False
        self.started = 0
        self.stopped = 0
        self.profile = None
        self.sent: list[tuple] = []
        FakeRelayClient.instances.append(self)

    def set_profile(self, name, icon, picture):
        self.profile = (name, icon, picture)

    async def async_start(self):
        self.started += 1
        self.connected = True

    async def async_stop(self):
        self.stopped += 1
        self.connected = False

    async def async_send_status(self, state, detail, since):
        self.sent.append((state, detail, since))


@pytest.fixture
def relay(enable_custom_integrations):
    """Load the real integration with the relay client replaced by a fake."""
    from unittest.mock import patch

    FakeRelayClient.instances.clear()
    with patch(
        "custom_components.neighbourhood_watch.coordinator.RelayClient",
        FakeRelayClient,
    ):
        yield FakeRelayClient


@pytest.fixture
def entry_data():
    return {
        "relay_url": "wss://relay.invalid/hood/testhood/ws",
        "hood": "testhood",
        "property_id": "alpha",
        "property_name": "Alpha",
        "token": "token-one",
        "client_id": "client-one",
    }
