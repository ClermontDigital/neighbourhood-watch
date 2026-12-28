"""Config flow: pairing, and re-pairing a property that is already set up."""

import base64
import json
from unittest.mock import patch

from pytest_homeassistant.common import MockConfigEntry

from custom_components.neighbourhood_watch.const import DOMAIN
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType


def _join_code(token: str, *, name: str = "Alpha", property_id: str = "alpha") -> str:
    payload = {
        "v": 1,
        "u": "wss://relay.invalid/hood/testhood/ws",
        "h": "testhood",
        "p": property_id,
        "n": name,
        "t": token,
    }
    raw = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return "NW1." + raw


async def test_a_join_code_creates_the_entry(hass, relay):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={"join_code": _join_code("token-one")}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Alpha (testhood)"
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.unique_id == "testhood:alpha"
    assert entry.data["token"] == "token-one"
    assert entry.data["client_id"]
    assert entry.state is ConfigEntryState.LOADED

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_bad_join_code_shows_an_error(hass, relay):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={"join_code": "not a code"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_join_code"}


async def test_repairing_updates_the_entry_and_reloads_it_once(
    hass, relay, entry_data, caplog
):
    """A rotated join code for a property that is already set up.

    The entry's update listener does the reload. The flow used to ask for a
    second one, which Home Assistant reports as a deprecated pattern.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, title="Alpha (testhood)", unique_id="testhood:alpha", data=entry_data
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(relay.instances) == 1

    with patch.object(
        hass.config_entries,
        "async_schedule_reload",
        wraps=hass.config_entries.async_schedule_reload,
    ) as schedule_reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_USER},
            data={"join_code": _join_code("token-two", name="Alpha House")},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert entry.data["token"] == "token-two"
    assert entry.data["property_name"] == "Alpha House"
    # Untouched by a re-pair.
    assert entry.data["client_id"] == "client-one"

    assert schedule_reload.call_count == 1
    assert "should use it for scheduling a reload" not in caplog.text

    # The reload happened: a second client, built with the new token.
    assert entry.state is ConfigEntryState.LOADED
    assert len(relay.instances) == 2
    assert relay.instances[0].stopped == 1
    assert relay.instances[1].token == "token-two"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_repairing_with_the_same_code_does_not_reload(hass, relay, entry_data):
    entry = MockConfigEntry(
        domain=DOMAIN, title="Alpha (testhood)", unique_id="testhood:alpha", data=entry_data
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={"join_code": _join_code("token-one")}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert len(relay.instances) == 1
    assert relay.instances[0].stopped == 0

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
