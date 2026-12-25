"""Unit tests for closing a client that the device has disconnected."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.hass_ensto_ble.ensto_thermostat_manager import (
    EnstoThermostatManager,
)


def _dropped_client() -> MagicMock:
    """Return a client the device has disconnected: it still holds its D-Bus connection."""
    client = MagicMock()
    client.is_connected = False
    client.disconnect = AsyncMock()
    return client


async def test_connect_closes_dropped_client(hass: HomeAssistant) -> None:
    """Test that connect() disconnects a dropped client before replacing it."""
    manager = EnstoThermostatManager(hass, "AA:BB:CC:DD:EE:FF")
    old_client = _dropped_client()
    manager.client = old_client

    with (
        patch(
            "custom_components.hass_ensto_ble.ensto_thermostat_manager.bluetooth.async_ble_device_from_address",
            return_value=None,
        ),
        pytest.raises(Exception, match="not found"),
    ):
        await manager.connect()

    old_client.disconnect.assert_awaited_once()
    assert manager.client is None
    assert manager._stale_client is None


async def test_cleanup_closes_dropped_client(hass: HomeAssistant) -> None:
    """Test that cleanup() disconnects the client even when it is not connected."""
    manager = EnstoThermostatManager(hass, "AA:BB:CC:DD:EE:FF")
    old_client = _dropped_client()
    manager.client = old_client

    await manager.cleanup()

    old_client.disconnect.assert_awaited_once()
    assert manager.client is None
