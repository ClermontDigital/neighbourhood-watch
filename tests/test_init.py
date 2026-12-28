"""Home Assistant level: the config entry sets up and unloads.

The relay client is a fake, so nothing here opens a socket.
"""

from pytest_homeassistant.common import MockConfigEntry

from custom_components.neighbourhood_watch.const import DOMAIN
from homeassistant.config_entries import ConfigEntryState


async def _setup(hass, entry_data, **kwargs):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Alpha (testhood)",
        unique_id="testhood:alpha",
        data=entry_data,
        options=kwargs.get("options", {}),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_entry_sets_up_and_unloads(hass, relay, entry_data):
    entry = await _setup(hass, entry_data)
    assert entry.state is ConfigEntryState.LOADED

    client = relay.instances[-1]
    assert client.url == entry_data["relay_url"]
    assert client.token == "token-one"
    assert client.client_id == "client-one"
    assert client.started == 1
    assert client.profile == ("Alpha", "mdi:home", None)
    # The first thing published is this property's own state.
    assert client.sent and client.sent[-1][0] == "disarmed"

    assert hass.states.get("sensor.alpha_this_property_status").state == "disarmed"
    assert hass.services.has_service(DOMAIN, "panic")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert client.stopped == 1
    assert DOMAIN not in hass.data
    assert not hass.services.has_service(DOMAIN, "panic")


async def test_a_neighbour_from_the_relay_becomes_entities(hass, relay, entry_data):
    entry = await _setup(hass, entry_data)
    client = relay.instances[-1]

    await client.on_snapshot(
        [
            {"id": "alpha", "name": "Alpha", "state": "armed", "online": True},
            {"id": "bravo", "name": "Bravo", "state": "armed", "online": True},
        ]
    )
    await hass.async_block_till_done()

    state = hass.states.get("sensor.bravo_status")
    assert state is not None and state.state == "armed"
    assert state.attributes["nw"] == "property"
    assert state.attributes["property_id"] == "bravo"
    # This property never appears as its own neighbour.
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert list(coordinator.properties) == ["bravo"]

    events = []
    hass.bus.async_listen(f"{DOMAIN}_status_changed", events.append)
    await client.on_update({"id": "bravo", "name": "Bravo", "state": "panic", "online": True})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.bravo_status").state == "panic"
    assert [e.data["state"] for e in events] == ["panic"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
