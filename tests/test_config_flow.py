"""Unit tests for closing the connection the add flow opens."""
from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.hass_ensto_ble.config_flow import CONF_CURRENCY
from custom_components.hass_ensto_ble.const import DOMAIN

MAC = "AA:BB:CC:DD:EE:FF"
DEVICE_FIELD = "Please select an Ensto BLE device in pairing mode"
MANAGER_MODULE = "custom_components.hass_ensto_ble.ensto_thermostat_manager"
MANAGER = f"{MANAGER_MODULE}.EnstoThermostatManager"


@pytest.fixture
def client(hass: HomeAssistant) -> Iterator[MagicMock]:
    """Return a fake Bluetooth client for a thermostat in pairing mode.

    The real connect() and cleanup() run; only the Bluetooth calls are faked.
    """
    # The Bluetooth integrations are not needed, so mark them as already set up
    hass.config.components.update({"bluetooth", "bluetooth_adapters"})

    client = MagicMock()
    client.is_connected = True
    client.pair = AsyncMock()

    async def disconnect() -> None:
        """Close the fake connection."""
        client.is_connected = False

    client.disconnect = AsyncMock(side_effect=disconnect)

    device = MagicMock()
    device.name = "ECO16BT"
    device.rssi = -60

    with (
        patch(f"{MANAGER_MODULE}.bluetooth.async_get_scanner"),
        patch(f"{MANAGER_MODULE}.bluetooth.async_ble_device_from_address"),
        patch(f"{MANAGER_MODULE}.establish_connection", return_value=client),
        patch(f"{MANAGER}.find_devices_in_pairing_mode", return_value={MAC: (device, None)}),
        patch(f"{MANAGER}.read_device_info", return_value=1234),
        patch(f"{MANAGER}.write_factory_reset_id"),
        patch(f"{MANAGER}.read_model_number", return_value="ECO16BT"),
        patch(f"{MANAGER}.read_device_name", return_value="Bathroom"),
    ):
        yield client


async def _add_thermostat(hass: HomeAssistant) -> ConfigFlowResult:
    """Go through the add flow: select the thermostat, then the currency."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {DEVICE_FIELD: MAC}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CURRENCY: 1}
    )


async def test_connection_closed_after_adding(
    hass: HomeAssistant, client: MagicMock
) -> None:
    """Test that the flow closes its connection before the integration opens its own."""
    connected_at_setup = []

    async def setup_entry(*_args) -> bool:
        """Record whether the flow's connection is still open when setup starts."""
        connected_at_setup.append(client.is_connected)
        return True

    with (
        patch("custom_components.hass_ensto_ble.async_setup_entry", setup_entry),
        patch("custom_components.hass_ensto_ble.async_unload_entry", return_value=True),
    ):
        result = await _add_thermostat(hass)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ECO16BT Bathroom"
    assert result["result"].unique_id == MAC
    assert connected_at_setup == [False]
    client.disconnect.assert_awaited_once()


async def test_connection_closed_after_failure(
    hass: HomeAssistant, client: MagicMock
) -> None:
    """Test that the flow closes its connection when pairing fails."""
    client.pair.side_effect = TimeoutError

    result = await _add_thermostat(hass)

    assert result["type"] is FlowResultType.ABORT
    client.disconnect.assert_awaited_once()
