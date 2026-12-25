"""Support for Ensto BLE devices."""
import logging
import asyncio
import time
from typing import Optional
from bleak import BleakClient
from bleak_retry_connector import establish_connection, BleakClientWithServiceCache
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from .exceptions import EnstoBleError, EnstoNotConnectedError, error_cause
from .storage_manager import EnstoStorageManager
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta
from homeassistant.util import dt as dt_util

from .const import (
    MANUFACTURER_ID,
    ERROR_CODES_BYTE0,
    ERROR_CODES_BYTE1,
    ACTIVE_MODES,
    EXTERNAL_CONTROL_MODES,
    MODE_MAP,
    CURRENCY_MAP,
    CURRENCY_SYMBOLS,
    DEVICE_NAME_UUID,
    MODEL_NUMBER_UUID,
    SOFTWARE_REVISION_UUID,
    HARDWARE_REVISION_UUID,
    DATE_AND_TIME_UUID,
    DAYLIGHT_SAVING_UUID,
    HEATING_MODE_UUID,
    BOOST_UUID,
    FLOOR_LIMITS_UUID,
    FLOOR_SENSOR_TYPE_UUID,
    ADAPTIVE_TEMPERATURE_CONTROL_UUID,
    HEATING_POWER_UUID,
    FLOOR_AREA_UUID,
    CALIBRATION_VALUE_FOR_ROOM_TEMPERATURE_UUID,
    ENERGY_UNIT_UUID,
    CALENDAR_CONTROL_UUID,
    CALENDAR_DAY_UUID,
    VACATION_TIME_UUID,
    CALENDAR_MODE_UUID,
    FACTORY_RESET_ID_UUID,
    MONITORING_DATA_UUID,
    REAL_TIME_INDICATION_POWER_CONSUMPTION_UUID,
    FORCE_CONTROL_UUID,
)

_LOGGER = logging.getLogger(__name__)

# Upper bound for packets in one split read; the largest payload (monitoring data) needs far fewer
MAX_SPLIT_PACKETS = 100

# Valid real-time temperature ranges (°C) from the protocol specification
ROOM_TEMP_RANGE = (-5.0, 35.0)
FLOOR_TEMP_RANGE = (-5.0, 50.0)

# Seconds to wait after a failed clock synchronization before trying again
CLOCK_SYNC_RETRY_DELAY = 600

class EnstoThermostatManager:
    """Manager for Ensto BLE thermostats."""

    def __init__(self, hass: HomeAssistant, mac_address: str) -> None:
        """Initialize the manager."""
        self.hass = hass
        self.mac_address = mac_address
        self._gatt_lock = asyncio.Lock()
        self.client: Optional[BleakClient] = None
        self._connect_lock = asyncio.Lock()
        self.scanner = None
        self.storage_manager = EnstoStorageManager(hass)
        self.model_number = None
        self.device_name = None
        # EnstoCoordinator, created in async_setup_entry
        self.coordinator = None
        self.connected_at: Optional[float] = None
        # True once the Factory Reset ID is written; reads and writes before that
        # return dummy values or drop the connection (spec 1.1.4, 1.1.5)
        self._authenticated = False
        # Failed connection still to be closed, so the adapter or proxy releases it
        self._stale_client: Optional[BleakClient] = None
        # Monotonic time of the last failed clock sync, None after a success
        self._clock_sync_failed_at: Optional[float] = None

    def supports_external_control(self) -> bool:
        """Check if firmware supports external control (1.14+)."""
        if not hasattr(self, 'sw_version') or not self.sw_version:
            return False
        try:
            # Parse version like "1.14.0;..." -> 1.14
            version_str = self.sw_version.split(';')[0]
            parts = version_str.split('.')
            major = int(parts[0])
            minor = int(parts[1]) if len(parts) > 1 else 0
            return (major, minor) >= (1, 14)
        except (ValueError, IndexError):
            _LOGGER.debug("Could not parse firmware version: %s", self.sw_version)
            return False

    @property
    def is_connected(self) -> bool:
        """Return True when the connection is open and authenticated.

        Returns:
            True if reads and writes can be sent to the device.
        """
        return bool(self.client and self.client.is_connected and self._authenticated)

    def setup(self) -> None:
        """Set up the scanner when needed."""
        self.scanner = bluetooth.async_get_scanner(self.hass)

    async def cleanup(self) -> None:
        """Clean up the connection."""
        await self._disconnect_stale_client()
        try:
            # Also when not connected: a dropped client still holds its D-Bus connection
            if self.client:
                await self.client.disconnect()
        except Exception as e:
            _LOGGER.debug("Error during cleanup disconnect: %s", e)
        finally:
            self.client = None

    async def connect(self) -> None:
        """Establish connection to the device."""
        if await self._connect_lock.acquire():
            try:
                if self.client and self.client.is_connected:
                    return

                # A failed connection left open would block the device from reconnecting
                await self._disconnect_stale_client()

                # A client the device dropped keeps its own D-Bus connection open until
                # disconnect() is called; replacing it without that leaked one connection
                # per dropout until dbus-daemon's per-user limit (256) was hit and all
                # Bluetooth in Home Assistant stopped working.
                if self.client is not None:
                    self._stale_client, self.client = self.client, None
                    await self._disconnect_stale_client()

                _LOGGER.debug("Finding device %s", self.mac_address)
                device = bluetooth.async_ble_device_from_address(self.hass, self.mac_address)
                if not device:
                    raise Exception(f"Device {self.mac_address} not found")

                # Block _ble_read/_ble_write until the new connection is authenticated
                self._authenticated = False

                # Use bleak-retry-connector
                _LOGGER.debug("Device [%s]: establishing connection", self.mac_address)
                self.client = await establish_connection(BleakClientWithServiceCache, device, self.mac_address)
                _LOGGER.debug("Device [%s]: connection established", self.mac_address)

                # always pair to set encryption
                _LOGGER.debug("Pairing with device %s", self.mac_address)
                await self.client.pair()
                _LOGGER.debug("Paired device %s", self.mac_address)

                # Check storage first
                stored_id = await self.read_device_info()
                
                if stored_id is None:
                    # No stored ID, need to get factory_reset_id from device
                    _LOGGER.info("No stored Factory Reset ID found, attempting pairing...")
                        
                    # Get Factory Reset ID from device
                    try:
                        device_id = await self.read_factory_reset_id()
                        if device_id:
                            _LOGGER.info("Got Factory Reset ID from device")
                            await self.write_device_info(self.mac_address, device_id)
                            stored_id = device_id
                        else:
                            raise Exception("Could not get Factory Reset ID from device")
                    except Exception as e:
                        # The caller reports the error
                        _LOGGER.debug("Error reading Factory Reset ID from device: %s", e)
                        raise
                
                # Write Factory Reset ID to device
                await self.write_factory_reset_id(stored_id)
                self._authenticated = True

                # Read and store model number and device name after successful connection.
                # Entities depend on the model, so a failed read fails the connection
                # instead of replacing a known model with None.
                model_number = await self.read_model_number()
                if model_number is None:
                    raise EnstoBleError("Invalid model number from the device")
                self.model_number = model_number
                self.device_name = await self.read_device_name()
                
                _LOGGER.info("Successfully verified Factory Reset ID and read model number")
                self.connected_at = time.monotonic()

            except Exception as e:
                # The caller reports the error: setup retry, coordinator or config flow
                _LOGGER.debug("Failed to connect to %s: %s", self.mac_address, e)
                if self.client is not None:
                    self._stale_client = self.client
                self.client = None
                raise
            finally:
                self._connect_lock.release()
        else:
            raise Exception("Already connecting")

    async def ensure_connection(self) -> None:
        """Ensure that we have a connection to the device."""
        if not self.client or not self.client.is_connected:
            await self.connect()

    async def _ble_read(self, uuid: str, label: str = "") -> bytes:
        """Read a single GATT characteristic under the GATT lock.

        Not suitable for split-packet characteristics; use _ble_read_split() for those.

        Args:
            uuid:  UUID of the GATT characteristic to read.
            label: Human-readable name for log messages, e.g. "boost config".
                   Falls back to the UUID string when omitted.

        Returns:
            Raw bytes from the characteristic.

        Raises:
            EnstoNotConnectedError: The thermostat is not connected.
            EnstoBleError: The read failed.
        """
        async with self._gatt_lock:
            return await self._ble_read_unlocked(uuid, label)

    async def _ble_read_unlocked(self, uuid: str, label: str = "") -> bytes:
        """Internal unlocked implementation of single GATT read.

        Raises:
            EnstoNotConnectedError: The thermostat is not connected.
            EnstoBleError: The read failed; the connection is dropped.
        """
        name = label or uuid
        client = self.client

        if not client or not client.is_connected or not self._authenticated:
            raise EnstoNotConnectedError(f"Could not read {name}: not connected")

        try:
            return await client.read_gatt_char(uuid)
        except Exception as e:
            # e.g. a BleakError or a proxy timeout; the connection is unusable
            _LOGGER.debug("Reading %s failed: %r", name, e)
            self._drop_client(client)
            raise EnstoBleError(f"Could not read {name}: {error_cause(e)}") from e

    async def _ble_write(self, uuid: str, data: bytes | bytearray, label: str = "") -> None:
        """Write a single GATT characteristic with response=True under the GATT lock.

        Not suitable for split-packet characteristics; use _ble_write_split() for those.

        Args:
            uuid:  UUID of the GATT characteristic to write.
            data:  Payload bytes to send.
            label: Human-readable name for log messages, e.g. "boost config".
                   Falls back to the UUID string when omitted.

        Raises:
            EnstoNotConnectedError: The thermostat is not connected.
            EnstoBleError: The write failed.
        """
        async with self._gatt_lock:
            await self._ble_write_unlocked(uuid, data, label)

    async def _ble_write_unlocked(self, uuid: str, data: bytes | bytearray, label: str = "") -> None:
        """Internal unlocked implementation of single GATT write.

        Raises:
            EnstoNotConnectedError: The thermostat is not connected.
            EnstoBleError: The write failed; the connection is dropped.
        """
        name = label or uuid
        client = self.client

        if not client or not client.is_connected or not self._authenticated:
            raise EnstoNotConnectedError(f"Could not write {name}: not connected")

        try:
            await client.write_gatt_char(uuid, data, response=True)
        except Exception as e:
            # e.g. a BleakError or a proxy timeout; the connection is unusable
            _LOGGER.debug("Writing %s failed: %r", name, e)
            self._drop_client(client)
            raise EnstoBleError(f"Could not write {name}: {error_cause(e)}") from e

    def _drop_client(self, client: BleakClient) -> None:
        """Forget a failed connection, unless a newer one has already replaced it.

        A read on an old connection can fail just after connect() has set up a
        new one; clearing self.client then would throw the new connection away.
        """
        if self.client is client:
            self.client = None
            self._stale_client = client

    async def _disconnect_stale_client(self) -> None:
        """Close a failed connection so the adapter or proxy releases it.

        Otherwise an ESPHome proxy can keep the link open: the device stops
        advertising and a new connection attempt reuses the broken link.
        """
        client, self._stale_client = self._stale_client, None
        if client is None:
            return
        _LOGGER.debug("Closing old connection to %s", self.mac_address)
        try:
            await asyncio.wait_for(client.disconnect(), timeout=10)
        except Exception as e:
            _LOGGER.debug("Error closing old connection to %s: %s", self.mac_address, e)

    async def write_device_info(self, device_address: str, factory_reset_id: int) -> None:
        """Write device info to Home Assistant storage."""
        await self.storage_manager.async_save_device_data(device_address, factory_reset_id)

    async def read_device_info(self) -> Optional[int]:
        """Read device info from Home Assistant storage."""
        device_data = await self.storage_manager.async_load_device_data(self.mac_address)
        if device_data:
            return device_data.get("factory_reset_id")
        return None

    def find_ensto_devices(self):
        """Scan and find Ensto devices with manufacturer 0x2806 (big endian)."""
        discovered_devices = {}
        
        for discovery_info in bluetooth.async_discovered_service_info(self.hass):
            advertisement_data = discovery_info.advertisement
            if (advertisement_data and
                advertisement_data.manufacturer_data and
                MANUFACTURER_ID in advertisement_data.manufacturer_data):
                discovered_devices[discovery_info.address] = (discovery_info, advertisement_data)
        
        return discovered_devices

    def find_devices_in_pairing_mode(self):
        """Find BLE devices that are in pairing mode (PAIRINGFLAG=1)."""
        ensto_devices = self.find_ensto_devices()
        
        pairing_devices = {}
        for addr, (discovery_info, adv) in ensto_devices.items():
            try:
                service_info = bluetooth.async_last_service_info(self.hass, addr)
                fields = service_info.manufacturer_data[MANUFACTURER_ID].decode('ascii').split(';')
                if len(fields) >= 2 and fields[1] == "1":
                    _LOGGER.info("Device %s address %s is in pairing mode", discovery_info.name, discovery_info.address)
                    pairing_devices[addr] = (discovery_info, adv)
                else:
                    _LOGGER.debug("Device %s address %s is NOT in pairing mode", discovery_info.name, discovery_info.address)

            except Exception as e:
                _LOGGER.error("Error parsing manufacturer data: %s", e)
                
        return pairing_devices

    async def read_factory_reset_id(self) -> Optional[int]:
        """Read Factory Reset ID from the BLE device."""
        try:
            data = await self.client.read_gatt_char(FACTORY_RESET_ID_UUID)
            factory_reset_id = int.from_bytes(data[:4], byteorder="little")
            return factory_reset_id
        except Exception as e:
            raise Exception(f"Failed to read factory reset ID: {e}") from e

    async def write_factory_reset_id(self, factory_reset_id: int) -> None:
        """Write the Factory Reset ID to the BLE device."""
        try:
            id_bytes = factory_reset_id.to_bytes(4, byteorder="little")
            await self.client.write_gatt_char(FACTORY_RESET_ID_UUID, id_bytes)
        except Exception as e:
            raise Exception(f"Failed to write factory reset ID: {e}") from e

    async def _ble_read_split(self, uuid: str, label: str = "") -> Optional[bytes]:
        """Read a split-packet characteristic and return the combined payload."""
        async with self._gatt_lock:
            return await self._ble_read_split_unlocked(uuid, label)

    async def _ble_read_split_unlocked(self, uuid: str, label: str = "") -> Optional[bytes]:
        """Internal unlocked implementation of split read.

        Each packet starts with a header byte; bit 0x40 marks the last packet.
        Packets are read with _ble_read_unlocked(), so connection checks and BLE error
        handling are the same as for single reads.

        Args:
            uuid:  UUID of the GATT characteristic to read.
            label: Human-readable name for log messages, e.g. "monitoring data".
                   Falls back to the UUID string when omitted.

        Returns:
            Combined payload without trailing zero padding, or None if the
            device sends too many packets.

        Raises:
            EnstoNotConnectedError: The thermostat is not connected.
            EnstoBleError: A packet read failed; the connection is dropped.
        """
        combined = bytearray()

        for _ in range(MAX_SPLIT_PACKETS):
            packet = await self._ble_read_unlocked(uuid, label)
            if not packet:
                break

            combined.extend(packet[1:])

            # Last packet has the 0x40 bit set in the header
            if packet[0] & 0x40:
                break
        else:
            _LOGGER.error("Too many packets reading %s", label or uuid)
            return None

        # Remove padding bytes (zeros from the end)
        return bytes(combined).rstrip(b'\x00')

    async def _ble_write_split(self, uuid: str, data: bytes, label: str = "") -> None:
        """Write a split-packet characteristic as two packets."""
        async with self._gatt_lock:
            await self._ble_write_split_unlocked(uuid, data, label)

    async def _ble_write_split_unlocked(self, uuid: str, data: bytes, label: str = "") -> None:
        """Internal unlocked implementation of split write.

        The payload is always split into two halves. The first packet has
        header 0x80 and the last packet header 0x40. Packets are written with
        _ble_write_unlocked(), so connection checks and BLE error handling are the same
        as for single writes.

        Args:
            uuid:  UUID of the GATT characteristic to write.
            data:  Payload bytes to send.
            label: Human-readable name for log messages, e.g. "calendar day".
                   Falls back to the UUID string when omitted.

        Raises:
            EnstoNotConnectedError: The thermostat is not connected.
            EnstoBleError: A packet write failed; the connection is dropped.
        """
        name = label or uuid
        chunk_size = (len(data) + 1) // 2
        chunks = [(0x80, data[:chunk_size]), (0x40, data[chunk_size:])]

        for index, (header, chunk) in enumerate(chunks, start=1):
            packet = bytearray([header]) + chunk
            _LOGGER.debug("Writing %s packet %d/%d: %s", name, index, len(chunks), packet.hex())

            await self._ble_write_unlocked(uuid, packet, label)

            # Small delay between packets
            await asyncio.sleep(0.1)

    def parse_real_time_indication(self, data: bytes) -> dict:
        """
        Parse real time indication data packet.
        
        Data format:
        BYTE[0-1]: Target temperature (uint16_t, 50-500 scaled to 5.0-50.0)
        BYTE[2]: Temperature setting % (uint8_t, 0-100)
        BYTE[3-4]: Room temperature (int16_t, -50 to 350 scaled to -5.0 to 35.0)
        BYTE[5-6]: Floor temperature (int16_t, -50 to 500 scaled to -5.0 to 50.0)
        BYTE[7]: Active relay state (0=off, 1=on)
        BYTE[8-11]: Alarm code
        BYTE[12]: Active mode (1=manual, 2=calendar, 3=vacation)
        BYTE[13]: Active heating mode
        BYTE[14]: Boost mode (0=disabled, 1=enabled)
        BYTE[15-16]: Boost setpoint minutes
        BYTE[17-18]: Boost remaining minutes
        BYTE[19]: Potentiometer absolute % value (0-100)
        """
        if not data or len(data) < 20:
            _LOGGER.error("Invalid data length: %s", len(data) if data else 0)
            return {}

        try:
            # Target temperature (uint16, scaled)
            target_temp = int.from_bytes(data[0:2], byteorder='little') / 10
            
            # Temperature setting percentage
            temp_setting_percent = data[2]
            
            # Room temperature (int16, scaled)
            room_temp = int.from_bytes(data[3:5], byteorder='little', signed=True) / 10
            
            # Floor temperature (int16, scaled)
            floor_temp = int.from_bytes(data[5:7], byteorder='little', signed=True) / 10

            # The device can report invalid values (e.g. -277 °C) right after connecting
            if not ROOM_TEMP_RANGE[0] <= room_temp <= ROOM_TEMP_RANGE[1]:
                _LOGGER.debug("Ignoring out-of-range room temperature: %.1f", room_temp)
                room_temp = None
            if not FLOOR_TEMP_RANGE[0] <= floor_temp <= FLOOR_TEMP_RANGE[1]:
                _LOGGER.debug("Ignoring out-of-range floor temperature: %.1f", floor_temp)
                floor_temp = None
            
            # Active relay state
            relay_active = bool(data[7])
            
            # Parse alarm codes (first 2 bytes only, as others are reserved)
            alarm_bytes = data[8:10]
            active_alarms = []
            
            # Parse each byte and its corresponding error codes
            error_code_maps = [ERROR_CODES_BYTE0, ERROR_CODES_BYTE1]
            for byte_idx, error_map in enumerate(error_code_maps):
                byte_value = alarm_bytes[byte_idx]
                for bit_mask, error_msg in error_map.items():
                    if byte_value & bit_mask:
                        active_alarms.append(error_msg)
            
            # Store both raw code and parsed alarms
            alarm_code = int.from_bytes(alarm_bytes, byteorder='little')

            # Active modes
            active_mode = ACTIVE_MODES.get(data[12], "Unknown")

            # Active heating mode
            heating_mode = MODE_MAP.get(data[13], "Unknown")

            # Boost settings
            boost_enabled = bool(data[14])
            boost_setpoint = int.from_bytes(data[15:17], byteorder='little')
            boost_remaining = int.from_bytes(data[17:19], byteorder='little')
            
            # Potentiometer value
            potentiometer_value = data[19]
            
            return {
                "target_temperature": target_temp,
                "temperature_setting_percent": temp_setting_percent,
                "room_temperature": room_temp,
                "floor_temperature": floor_temp,
                "relay_active": relay_active,
                "alarm_code": alarm_code,
                "active_alarms": active_alarms,
                "active_mode": active_mode,
                "heating_mode": heating_mode,
                "boost_enabled": boost_enabled,
                "boost_setpoint_minutes": boost_setpoint,
                "boost_remaining_minutes": boost_remaining,
                "potentiometer_value": potentiometer_value
            }
        except Exception as e:
            _LOGGER.error("Error parsing real time indication: %s", e)
            return {}

    async def read_model_number(self) -> Optional[str]:
        """Read model number via GATT characteristic."""
        # Read the raw bytes
        model_number_raw = await self._ble_read(MODEL_NUMBER_UUID, "model number")
        if model_number_raw is None:
            return None

        # Decode using UTF-8
        try:
            return model_number_raw.decode('utf-8')
        except UnicodeDecodeError as e:
            _LOGGER.error("Failed to read model number: %s", e)
            return None

    async def read_boost(self) -> dict:
        """Read boost configuration from device."""
        # Read raw data from device
        data = await self._ble_read(BOOST_UUID, "boost config")
        if not data:
            return None

        if len(data) < 8:
            _LOGGER.error("Invalid boost data length: %d", len(data))
            return None

        # Parse data
        enabled = bool(data[0])  # First byte is enable flag

        # Parse temperature offset (bytes 1-2 as signed int16)
        # Convert from raw value (2150 = 21.5 degrees)
        offset_raw = int.from_bytes(data[1:3], byteorder='little', signed=True)
        offset_degrees = offset_raw / 100.0

        # Parse percentage offset (byte 3)
        # Convert percentage offset byte to signed int (range -128 to 127)
        offset_percentage = int.from_bytes([data[3]], byteorder='little', signed=True)

        # Parse time setpoint (bytes 4-5 as unsigned int16)
        setpoint_minutes = int.from_bytes(data[4:6], byteorder='little')

        # Parse remaining time (bytes 6-7 as unsigned int16)
        remaining_minutes = int.from_bytes(data[6:8], byteorder='little')

        return {
            'enabled': enabled,
            'offset_degrees': offset_degrees,
            'offset_percentage': offset_percentage,
            'setpoint_minutes': setpoint_minutes,
            'remaining_minutes': remaining_minutes
        }

    async def write_boost(self, enabled: bool, offset_degrees: float, offset_percentage: int, duration_minutes: int) -> None:
        """Write boost configuration to device."""
        # Validate input values
        if not (-20 <= offset_degrees <= 20):
            raise ValueError(f"Temperature offset must be between -20 and 20 degrees: {offset_degrees}")
        if not (-100 <= offset_percentage <= 100):
            raise ValueError(f"Percentage offset must be between -100 and 100: {offset_percentage}")
        if not (0 <= duration_minutes <= 65535):  # max value for uint16
            raise ValueError(f"Duration must be between 0 and 65535 minutes: {duration_minutes}")

        # Convert temperature to raw value (multiply by 100)
        # e.g., 21.5 degrees becomes 2150
        offset_raw = int(round(offset_degrees * 100))

        # Create data packet (8 bytes)
        data = bytearray(8)
        data[0] = 1 if enabled else 0  # Enable/disable flag

        # Temperature offset as signed int16
        data[1:3] = offset_raw.to_bytes(2, byteorder='little', signed=True)

        # Percentage offset
        # Convert percentage offset to signed int8
        data[3] = offset_percentage.to_bytes(1, byteorder='little', signed=True)[0]

        # Duration setpoint as unsigned int16
        data[4:6] = duration_minutes.to_bytes(2, byteorder='little')

        # Remaining time bytes are left as 0
        data[6:8] = (0).to_bytes(2, byteorder='little')

        # Write to device
        await self._ble_write(BOOST_UUID, data, "boost config")

    async def read_heating_mode(self) -> dict:
        """Read heating mode configuration from device."""
        data = await self._ble_read(HEATING_MODE_UUID, "heating mode")
        if not data:
            return None

        # Get mode number from first byte
        mode_number = data[0]
        mode_name = MODE_MAP.get(mode_number, "Unknown")

        return {
            'mode_number': mode_number,
            'mode_name': mode_name
        }

    async def write_heating_mode(self, mode: int) -> None:
        """Write heating mode configuration to device."""
        # Validate input mode
        if mode not in MODE_MAP:
            raise ValueError(
                f"Invalid heating mode {mode}. Must be: "
                "1 (Floor), 2 (Room), 3 (Combination), "
                "4 (Power), or 5 (Force Control)"
            )

        # Pack data - just a single byte
        await self._ble_write(HEATING_MODE_UUID, bytes([mode]), "heating mode")

    async def read_adaptive_temp_control(self) -> dict:
        """Read adaptive temperature control setting from device."""
        data = await self._ble_read(ADAPTIVE_TEMPERATURE_CONTROL_UUID, "adaptive temperature control")
        if not data:
            return None

        # Parse first byte as boolean
        enabled = bool(data[0])

        return {
            'enabled': enabled
        }

    async def write_adaptive_temp_control(self, enabled: bool) -> None:
        """Write adaptive temperature control setting to device."""
        # Create single byte data
        data = bytes([1 if enabled else 0])

        await self._ble_write(ADAPTIVE_TEMPERATURE_CONTROL_UUID, data, "adaptive temperature control")

    async def read_device_name(self) -> Optional[str]:
        """
        Read device name via GATT characteristic.
        
        Returns:
            str - Device name, or None if the device is unnamed or the name is invalid

        Raises:
            EnstoBleError: The read failed.
        """
        # Device name uses the split protocol (spec 1.1.4, 2.1.2)
        raw_data = await self._ble_read_split(DEVICE_NAME_UUID, "device name")
        if raw_data is None:
            return None

        # Name is padded with null bytes up to 60 bytes
        name_bytes = raw_data.split(b'\x00')[0]

        # If no actual name data, return None
        if not name_bytes:
            return None

        # Decode using UTF-8 to handle Nordic characters
        try:
            return name_bytes.decode('utf-8')
        except UnicodeDecodeError as e:
            _LOGGER.error("Failed to read device name: %s", e)
            return None

    async def read_date_and_time(self) -> dict:
        """Read date and time from device in UTC.

        Returns:
            dict: UTC time components with keys:
                year (int): Full year (e.g. 2024)
                month (int): Month (1-12)
                day (int): Day of month (1-31) 
                hour (int): Hour (0-23)
                minute (int): Minute (0-59)
                second (int): Second (0-59)
            None: If the device returned invalid data

        Raises:
            EnstoBleError: The read failed.
        """
        # Read raw data from device
        data = await self._ble_read(DATE_AND_TIME_UUID, "date and time from device")
        if data is None:
            return None

        # Ensure input is the correct length
        if len(data) != 7:
            _LOGGER.error("Device timestamp must be 7 bytes long.")
            return None

        # Extract individual bytes
        year = int.from_bytes(data[0:2], byteorder="little")
        month = data[2]
        date = data[3]
        hour = data[4]
        minute = data[5]
        second = data[6]

        return {
            "year": year,
            "month": month,
            "day": date,
            "hour": hour,
            "minute": minute,
            "second": second
        }

    async def write_date_and_time(self, year: int, month: int, day: int, hour: int, minute: int, second: int) -> None:
        """Write date and time to device.
        
        All time values must be in UTC as the device internally operates in UTC time 
        and handles DST/timezone conversions based on its settings.
        
        Args:
            year: UTC year (0-9999)
            month: UTC month (1-12)
            day: UTC day (1-31)
            hour: UTC hour (0-23)
            minute: UTC minute (0-59)
            second: UTC second (0-59)
            
        Raises:
            ValueError: A value is out of range.
            EnstoBleError: The write failed.
            
        Note:
            Device specification 2.2.1: MCU operates in UTC, data collection is 
            maintained with UTC timestamps. All timestamps must be in UTC regardless 
            of the device's timezone settings.
        """
        # Validate input values
        if not (0 <= year <= 9999):
            raise ValueError(f"Invalid UTC year: {year}")
        if not (1 <= month <= 12):
            raise ValueError(f"Invalid UTC month: {month}")
        if not (1 <= day <= 31):
            raise ValueError(f"Invalid UTC day: {day}")
        if not (0 <= hour <= 23):
            raise ValueError(f"Invalid UTC hour: {hour}")
        if not (0 <= minute <= 59):
            raise ValueError(f"Invalid UTC minute: {minute}")
        if not (0 <= second <= 59):
            raise ValueError(f"Invalid UTC second: {second}")

        _LOGGER.debug(
            "Writing UTC time to %s for %s: %04d-%02d-%02d %02d:%02d:%02d",
            self.device_name or "Unknown Device",
            self.mac_address,
            year, month, day, hour, minute, second
        )

        # Construct byte array according to device spec 2.2.2:
        # BYTE[0-1]: year as uint16_t
        # BYTE[2]: month 1-12
        # BYTE[3]: date 1-31
        # BYTE[4]: hour 0-23
        # BYTE[5]: minute 0-59
        # BYTE[6]: second 0-59
        year_bytes = year.to_bytes(2, byteorder="little")
        data = bytearray([
            year_bytes[0],    # First byte of year
            year_bytes[1],    # Second byte of year
            month,            # Month
            day,              # Day
            hour,             # Hour
            minute,           # Minute
            second            # Second
        ])

        # Write to device
        await self._ble_write(DATE_AND_TIME_UUID, data, "UTC time to device")

    async def sync_date_and_time(self, drift_seconds: float) -> bool:
        """Set device clock to Home Assistant UTC time.

        Only the clock is written, DST config is left unchanged. After a failed
        write, no new attempt is made for CLOCK_SYNC_RETRY_DELAY seconds.
        Successful syncs are not rate limited.

        Args:
            drift_seconds: Absolute difference between device and HA time, for logging

        Returns:
            bool: True if the clock was written, False if the write failed or was skipped
        """
        failed_at = self._clock_sync_failed_at
        if failed_at is not None and time.monotonic() - failed_at < CLOCK_SYNC_RETRY_DELAY:
            return False

        device_name = self.device_name or "Unknown Device"
        now = dt_util.utcnow()
        try:
            await self.write_date_and_time(
                now.year, now.month, now.day, now.hour, now.minute, now.second
            )
        except EnstoBleError as e:
            error = e
        else:
            error = None

        if error is None:
            if failed_at is not None:
                _LOGGER.info(
                    "Clock synchronization on %s (%s) recovered",
                    device_name, self.mac_address
                )
                self._clock_sync_failed_at = None
            # Format drift as e.g. "3953 d 19 h 1 min", leaving out leading zero units
            days, rem = divmod(int(drift_seconds) // 60, 24 * 60)
            hours, minutes = divmod(rem, 60)
            if days:
                drift = f"{days} d {hours} h {minutes} min"
            elif hours:
                drift = f"{hours} h {minutes} min"
            else:
                drift = f"{minutes} min"
            _LOGGER.debug(
                "Clock on %s (%s) drifted %s, synchronized",
                device_name, self.mac_address, drift
            )
            return True

        if failed_at is None:
            _LOGGER.warning(
                "Failed to synchronize clock on %s (%s): %s, retrying in %d min",
                device_name, self.mac_address, error, CLOCK_SYNC_RETRY_DELAY // 60
            )
        else:
            _LOGGER.debug(
                "Clock synchronization on %s (%s) still failing",
                device_name, self.mac_address
            )
        self._clock_sync_failed_at = time.monotonic()
        return False

    async def read_daylight_saving(self) -> dict:
        """Read daylight saving configuration from device.
        
        Returns:
            dict: Configuration with keys:
                enabled (bool): DST enabled/disabled
                winter_to_summer_offset (int): Offset in minutes for winter->summer transition
                summer_to_winter_offset (int): Offset in minutes for summer->winter transition
                timezone_offset (int): Base timezone offset in minutes from UTC
            None: If the device returned invalid data

        Raises:
            EnstoBleError: The read failed.
        """
        # Read raw data from device
        data = await self._ble_read(DAYLIGHT_SAVING_UUID, "daylight saving config")
        if not data:
            return None

        if len(data) < 8:
            _LOGGER.error("Invalid daylight saving data length: %d", len(data))
            return None

        # Parse data
        enabled = bool(data[0])
        # bytes 2-3: winter->summer offset (signed int16)
        winter_to_summer = int.from_bytes(data[2:4], byteorder='little', signed=True)
        # bytes 4-5: summer->winter offset (signed int16)
        summer_to_winter = int.from_bytes(data[4:6], byteorder='little', signed=True)
        # bytes 6-7: timezone offset in minutes (signed int16)
        timezone_offset = int.from_bytes(data[6:8], byteorder='little', signed=True)

        return {
            'enabled': enabled,
            'winter_to_summer_offset': winter_to_summer,
            'summer_to_winter_offset': summer_to_winter,
            'timezone_offset': timezone_offset
        }

    async def write_daylight_saving(
        self,
        enabled: bool,
        winter_to_summer: int,
        summer_to_winter: int,
        timezone_offset: int
    ) -> None:
        """Write daylight saving configuration to device.
        
        According to protocol specification (chapter 2.2.3), device needs proper timezone
        and DST settings to handle local time display correctly.
        
        Args:
            enabled: Enable/disable daylight saving
            winter_to_summer: Winter to summer transition offset (Ensto app writes 0, device does not store it)
            summer_to_winter: Summer to winter transition offset (Ensto app writes 0, device does not store it)
            timezone_offset: Base timezone offset in minutes (standard time, 120 = UTC+2 for Finland)
            
        Note: 
            For Finland (EET/EEST):
            - timezone_offset should be 120 (UTC+2)
            - Device stores timezone_offset as int8, so it must stay within -128...127
            - Device adds the DST offset automatically when enabled
        """
        data = bytearray(8)
        data[0] = 1 if enabled else 0  # Enable/disable flag
        data[1] = 0  # Reserved byte

        # Winter->summer offset (1h = 60 minutes)
        data[2:4] = winter_to_summer.to_bytes(2, byteorder='little', signed=True)

        # Summer->winter offset (1h = 60 minutes)
        data[4:6] = summer_to_winter.to_bytes(2, byteorder='little', signed=True)

        # Timezone offset (UTC+2 = 120 minutes for Finland)
        data[6:8] = timezone_offset.to_bytes(2, byteorder='little', signed=True)

        await self._ble_write(DAYLIGHT_SAVING_UUID, data, "daylight saving config")

        _LOGGER.debug(
            "Wrote DST config to %s for %s: enabled=%s, timezone=%d min",
            self.device_name or "Unknown Device",
            self.mac_address,
            enabled, timezone_offset
        )

    async def read_floor_limits(self) -> Optional[dict]:
        """Read floor temperature limits from device.
             
        Returns:
            dict with keys:
                low_value: Min floor temp in °C (range 5-42)
                high_value: Max floor temp in °C (range 13-50)
            None if the device returned invalid data

        Raises:
            EnstoBleError: The read failed.
        """
        data = await self._ble_read(FLOOR_LIMITS_UUID, "floor limits")
        if not data or len(data) != 4:
            return None

        return {
            'low_value': int.from_bytes(data[0:2], byteorder='little') / 100,
            'high_value': int.from_bytes(data[2:4], byteorder='little') / 100
        }

    async def write_floor_limits(self, low_value: float, high_value: float) -> None:
        """Write floor temperature limits to device.

        Args:
            low_value: Min floor temp in °C (5-42)
            high_value: Max floor temp in °C (13-50)

        Raises:
            ValueError: A value is out of range.
            EnstoBleError: The write failed.

        Note:
            - Min must be at least 8°C lower than max
            - Used only in combination mode (mode 3)
            - Min absolute value: 5°C
            - Max absolute value: 50°C
        """
        # Input validation
        if not (5 <= low_value <= 42):
            raise ValueError("Min floor temp must be between 5-42°C")

        if not (13 <= high_value <= 50):
            raise ValueError("Max floor temp must be between 13-50°C")

        if high_value - low_value < 8:
            raise ValueError("Min must be at least 8°C lower than max")

        data = bytearray(4)
        low_raw = int(round(low_value * 100))
        high_raw = int(round(high_value * 100))
        data[0:2] = low_raw.to_bytes(2, byteorder='little')
        data[2:4] = high_raw.to_bytes(2, byteorder='little')

        await self._ble_write(FLOOR_LIMITS_UUID, data, "floor limits")

        _LOGGER.debug(
            "Floor limits written successfully: min=%.1f °C, max=%.1f °C",
            low_value,
            high_value
        )

    async def read_floor_sensor_config(self) -> Optional[dict]:
        """Read floor sensor configuration from device.

        Returns:
            dict with keys:
                sensor_type (int): Floor sensor type number
                sensor_missing_limit (int): ADC limit for missing sensor
                sensor_broken_limit (int): ADC limit for broken sensor
                resistance_25c (int): Sensor resistance at 25 °C in ohms
                offset (float): Sensor offset in °C
            None if the device returned invalid data

        Raises:
            EnstoBleError: The read failed.
        """
        data = await self._ble_read(FLOOR_SENSOR_TYPE_UUID, "floor sensor config")
        if not data:
            return None

        if len(data) < 13:
            _LOGGER.error("Invalid floor sensor config data length: %d", len(data))
            return None

        return {
            'sensor_type': data[0],
            'sensor_missing_limit': int.from_bytes(data[1:3], byteorder='little'),
            'sensor_broken_limit': int.from_bytes(data[7:9], byteorder='little'),
            'resistance_25c': int.from_bytes(data[9:11], byteorder='little'),
            'offset': int.from_bytes(data[11:13], byteorder='little', signed=True) / 10
        }

    async def write_floor_sensor_config(self, params: dict) -> None:
        """Write floor sensor configuration to device.

        Args:
            params: Floor sensor parameters, one of the FLOOR_SENSOR_CONFIG entries

        Raises:
            EnstoBleError: The write failed.
        """
        data = bytearray(13)
        data[0] = params["sensor_type"]
        data[1:3] = params["sensor_missing_limit"].to_bytes(2, byteorder='little')
        data[3:5] = params["sensor_b_value"].to_bytes(2, byteorder='little')
        data[5:7] = params["pull_up_resistor"].to_bytes(2, byteorder='little')
        data[7:9] = params["sensor_broken_limit"].to_bytes(2, byteorder='little')
        data[9:11] = params["resistance_25c"].to_bytes(2, byteorder='little')
        data[11:13] = params["offset"].to_bytes(2, byteorder='little', signed=True)

        await self._ble_write(FLOOR_SENSOR_TYPE_UUID, data, "floor sensor config")

    async def read_room_sensor_calibration(self) -> dict:
        """Read room sensor calibration value."""
        data = await self._ble_read(CALIBRATION_VALUE_FOR_ROOM_TEMPERATURE_UUID, "room sensor calibration")
        if not data:
            return None

        raw_value = int.from_bytes(data[0:2], byteorder='little', signed=True)
        calibration_value = round(raw_value / 10, 1)

        return {
            'calibration_value': calibration_value
        }

    async def write_room_sensor_calibration(self, value: float) -> None:
        """Write room sensor calibration value."""
        if not (-5.0 <= value <= 5.0):
            raise ValueError(f"Calibration value must be between -5.0 and +5.0 °C: {value}")

        raw_value = int(value * 10)
        data = raw_value.to_bytes(2, byteorder='little', signed=True)

        await self._ble_write(CALIBRATION_VALUE_FOR_ROOM_TEMPERATURE_UUID, data, "room sensor calibration")

    async def read_software_revision(self) -> Optional[str]:
        """Read software revision string."""
        data = await self._ble_read(SOFTWARE_REVISION_UUID, "software revision")
        if data is None:
            return None

        # Parse format: app;ble;bootloader
        try:
            return data.decode('utf-8')
        except UnicodeDecodeError as e:
            _LOGGER.error("Failed to read software revision: %s", e)
            return None

    async def read_hardware_revision(self) -> Optional[str]:
        """Read hardware revision."""
        data = await self._ble_read(HARDWARE_REVISION_UUID, "hardware revision")
        if data is None:
            return None

        hw_version = int.from_bytes(data[0:4], byteorder='little')
        return str(hw_version)

    async def read_heating_power(self) -> dict:
        """Read custom heating power configuration from device.
        
        Returns:
            dict with keys:
                heating_power (int): Heating power in Watts (range 0-9999)
        """

        # Read raw data from device
        data = await self._ble_read(HEATING_POWER_UUID, "custom heating power value")
        if not data:
            return None

        heating_power = int.from_bytes(data[0:2], byteorder='little')

        return {
            'heating_power': heating_power
        }

    async def write_heating_power(self, value: int) -> None:
        """Write custom heating power configuration to device.
        
        Args:
            value (int): Heating power in Watts (range 0-9999)
            
        Raises:
            ValueError: A value is out of range.
            EnstoBleError: The write failed.
        """

        if not (0 <= value <= 9999):
            raise ValueError("Heating power value must be between 0 and 9999")

        data = value.to_bytes(2, byteorder='little')

        await self._ble_write(HEATING_POWER_UUID, data, "custom heating power value")

    async def read_floor_area(self) -> dict:
        """Read custom floor area configuration from device.
        
        Returns:
            dict with keys:
                floor_area (int): Floor area in square meters (m²)
        """
            
        # Read raw data from device
        data = await self._ble_read(FLOOR_AREA_UUID, "custom floor area value")
        if not data:
            return None

        floor_area = int.from_bytes(data[0:2], byteorder='little')

        return {
            'floor_area': floor_area
        }

    async def write_floor_area(self, value: int) -> None:
        """Write custom floor area configuration to device.
        
        Args:
            value (int): Floor area in square meters (m²)
            
        Raises:
            ValueError: A value is out of range.
            EnstoBleError: The write failed.
            
        Note:
            Maximum value is 65535 due to uint16_t limitation
        """

        if not (0 <= value <= 65535):
            raise ValueError("Floor area value must be between 0 and 65535 for uint16_t")

        data = value.to_bytes(2, byteorder='little')

        await self._ble_write(FLOOR_AREA_UUID, data, "custom floor area value")

    async def read_energy_unit(self) -> dict:
        """Read energy unit configuration from device.
        
        Returns:
            dict with keys:
                currency_code (int): Currency code number
                currency_name (str): Currency name (e.g. "EUR")
                currency_symbol (str): Currency symbol (e.g. "€") 
                price (float): Price per kWh
                
        Example return value:
            {
                'currency_code': 1,
                'currency_name': 'EUR',
                'currency_symbol': '€',
                'price': 12.34
            }
        """

        # Read raw data from device
        data = await self._ble_read(ENERGY_UNIT_UUID, "energy unit configuration")
        if not data:
            return None

        if len(data) < 4:
            _LOGGER.error("Invalid energy unit data length: %d", len(data))
            return None

        # Parse currency (first byte)
        currency = data[0]

        # Parse price (bytes 2-3 as unsigned int16, scaled by 100)
        price_raw = int.from_bytes(data[2:4], byteorder='little')
        price = price_raw / 100.0

        return {
            'currency_code': currency,
            'currency_name': CURRENCY_MAP.get(currency, "Unknown"),
            'currency_symbol': CURRENCY_SYMBOLS.get(currency, ""),
            'price': price
        }

    async def write_energy_unit(self, currency: int, price: float) -> None:
        """Write energy unit configuration to device."""

        if not (0 <= price <= 655.35):
            raise ValueError(f"Price must be between 0 and 655.35: {price}")

        # Prepare data packet
        data = bytearray(4)
        data[0] = currency  # Currency code
        data[1] = 0  # Unused byte

        # Convert price to integer scaled by 100
        price_raw = int(round(price * 100))
        data[2:4] = price_raw.to_bytes(2, byteorder='little')

        # Write to device
        await self._ble_write(ENERGY_UNIT_UUID, data, "energy unit configuration")

        _LOGGER.debug(
            "Wrote energy unit config for %s (%s) - Currency: %s (%d), Price: %.2f",
            self.device_name or "Unknown Device", self.mac_address,
            CURRENCY_MAP.get(currency, "Unknown"), currency, price
        )

    async def read_power_consumption(self) -> dict:
        """Read real time power consumption data.
        
        Returns:
            dict: Dictionary containing:
                - 'timestamp': datetime object of the header timestamp
                - 'measurements': List of dicts with:
                    - 'timestamp': datetime of the measurement
                    - 'ratio': Power consumption ratio (0-100%)
        """
        try:
            data = await self._ble_read_split(REAL_TIME_INDICATION_POWER_CONSUMPTION_UUID, "power consumption")
            
            if not data:
                _LOGGER.debug("No data received from device")
                return None
            
            if len(data) < 4:
                _LOGGER.error("Data too short, expected at least 4 bytes for header")
                return None

            # Restore trailing zeros removed by the split read
            data = data.ljust(4 + 25 * 2, b'\x00')

            # Parse header timestamp
            hour = data[0]  # uint8 hour
            day = data[1]   # uint8 day
            month = data[2] # uint8 month
            year = data[3]  # uint8 year (0-255)
            header_time = datetime(2000 + year, month, day, hour)

            measurements = []

            # Process measurement pairs (delta hour and ratio)
            for i in range(25):  # Current hour + 24 previous hours
                offset = 4 + i * 2  # Start after header, 2 bytes per measurement
                delta_hours = data[offset]
                ratio = data[offset + 1]
                
                # Skip invalid values (0xff)
                if ratio == 0xff:
                    continue
                    
                measurements.append({
                    'timestamp': dt_util.as_local(header_time - timedelta(hours=delta_hours)),
                    'ratio': ratio
                })
            
            return {
                'timestamp': dt_util.as_local(header_time),
                'measurements': measurements
            }

        except EnstoBleError:
            raise
        except Exception as e:
            _LOGGER.error("Error reading power consumption: %s", e)
            return None

    async def read_monitoring_data(self) -> Optional[dict]:
        """Read monitoring data from device which contains power and temperature history.
        
        Returns:
            dict containing:
                - daily_power: List of last 7 days power consumption data
                - monthly_power: List of last 12 months power consumption data
                - temperature_history: List of hourly temperature readings for past week
            None if the device returned invalid data

        Raises:
            EnstoBleError: The read failed.
        """
        try:
            data = await self._ble_read_split(MONITORING_DATA_UUID, "monitoring data")
            if not data:
                _LOGGER.debug("No monitoring data received from device")
                return None
            
            result = {
                'daily_power': [],
                'monthly_power': [],
                'temperature_history': []
            }

            # Current position in data array
            pos = 0

            # Parse daily power data (7 days)
            # Daily data starts from beginning of the data buffer (pos = 0)
            # Header: day(1) + month(1) + year(1) = 3 bytes
            # Data per day: delta_day(1) + ratio(1) = 2 bytes
            if len(data) >= pos + 3:
                day = data[pos]
                month = data[pos + 1]
                year = data[pos + 2]
                pos += 3

                # Process 7 days of power data
                for _ in range(7):
                    if len(data) >= pos + 2:
                        delta_days = data[pos]
                        ratio_raw = data[pos + 1]
                        
                        timestamp = dt_util.as_local(datetime(2000 + year, month, day) - timedelta(days=delta_days))
                        
                        # Convert raw value to ratio, using None for unset values (0xff)
                        ratio = None if ratio_raw == 0xff else ratio_raw

                        # Store the values in result
                        result['daily_power'].append({
                            'time': timestamp.isoformat(),
                            'ratio': ratio
                        })
                        pos += 2

            # Parse last 12 month power data
            # Offset calculation: daily data uses 19 bytes, so monthly starts at 19
            if len(data) >= 19:  # Need at least daily data section length before monthly
                pos = 19  # Skip daily data section (3 bytes header + 7 * 2 bytes data = 19)
               
                # Header: month(1) + year(1) = 2 bytes
                # Data per month: delta_month(1) + ratio(1) = 2 bytes
                if len(data) >= pos + 2:
                    month = data[pos]
                    year = data[pos + 1]
                    pos += 2

                    # Process 12 months of power data
                    for _ in range(12):
                        if len(data) >= pos + 2:
                            delta_months = data[pos]
                            ratio_raw = data[pos + 1]

                            # Calculate timestamp using relativedelta for accurate month subtraction
                            timestamp = dt_util.as_local(datetime(2000 + year, month, 1) - relativedelta(months=delta_months))
                           
                            # Convert raw value to ratio, using None for unset values (0xff)
                            ratio = None if ratio_raw == 0xff else ratio_raw

                            # Store the values in result
                            result['monthly_power'].append({
                                'time': timestamp.isoformat(),
                                'ratio': ratio
                            })
                            pos += 2

            # Parse temperature history (24 hours * 7 days)
            if len(data) >= 47:  # 19 (daily) + 28 (monthly) bytes minimum before temperature data
                pos = 47  # Skip daily (19) and monthly (28) data sections
               
                # Header: hour(1) + day(1) + month(1) + year(1) = 4 bytes
                if len(data) >= pos + 4:
                    hour = data[pos]
                    day = data[pos + 1]
                    month = data[pos + 2]
                    year = data[pos + 3]
                    pos += 4

                    try:
                        header_time = datetime(2000 + year, month, day, hour)
                    except ValueError:
                        _LOGGER.warning(
                            "Invalid temperature history header: %02d.%02d.%d %02d:00",
                            day, month, 2000 + year, hour
                        )
                        header_time = None

                    # Process 168 hours (24*7) of temperature data
                    # Data per hour: delta_hour(1) + floor_temp(2) + room_temp(2) = 5 bytes
                    for _ in range(168):
                        if header_time is not None and len(data) >= pos + 5:
                            delta_hours = data[pos]
                           
                            # Get raw temperature values from bytes
                            floor_temp_raw = int.from_bytes(data[pos+1:pos+3], byteorder='little', signed=True)
                            room_temp_raw = int.from_bytes(data[pos+3:pos+5], byteorder='little', signed=True)

                            # Calculate timestamp for this measurement
                            timestamp = dt_util.as_local(header_time - timedelta(hours=delta_hours))

                            # Convert raw values to temperatures, using None for unset values (0x7fff)
                            floor_temp = None if floor_temp_raw == 0x7fff else floor_temp_raw / 10
                            room_temp = None if room_temp_raw == 0x7fff else room_temp_raw / 10
                           
                            # Store the values in result
                            result['temperature_history'].append({
                                'time': timestamp.isoformat(),
                                'floor_temp': floor_temp,
                                'room_temp': room_temp,
                            })
                            pos += 5

            return result

        except EnstoBleError:
            raise
        except Exception as e:
            _LOGGER.error("Error reading monitoring data: %s", e)
            return None

    async def read_vacation_time(self) -> Optional[dict]:
        """Read vacation time configuration from device."""
        data = await self._ble_read(VACATION_TIME_UUID, "vacation time")
        if data is None:
            return None

        if len(data) < 15:
            _LOGGER.error("Invalid vacation time data length")
            return None

        try:
            # Parse wall clock time from device
            from_year = 2000 + data[0]
            from_month = data[1]
            from_day = data[2]
            from_hour = data[3]
            from_minute = data[4]

            # Create wall clock time as naive datetime
            time_from_naive = datetime(from_year, from_month, from_day, from_hour, from_minute)
            # Assume it's local time and convert to UTC for Home Assistant
            time_from = dt_util.as_utc(dt_util.as_local(time_from_naive))

            # Parse time to wall clock time
            to_year = 2000 + data[5]
            to_month = data[6]
            to_day = data[7]
            to_hour = data[8]
            to_minute = data[9]

            # Create wall clock time as naive datetime
            time_to_naive = datetime(to_year, to_month, to_day, to_hour, to_minute)
            # Assume it's local time and convert to UTC for Home Assistant
            time_to = dt_util.as_utc(dt_util.as_local(time_to_naive))
        except ValueError as e:
            _LOGGER.error("Error reading vacation time: %s", e)
            return None

        # Parse temperature offset
        offset_temp_raw = int.from_bytes(data[10:12], byteorder='little', signed=True)
        offset_temperature = offset_temp_raw / 100

        # Parse remaining fields
        # Convert percentage offset byte to signed int (range -128 to 127)
        offset_percentage = int.from_bytes([data[12]], byteorder='little', signed=True)
        enabled = bool(data[13])
        active = bool(data[14])

        return {
            'time_from': time_from,
            'time_to': time_to,
            'offset_temperature': offset_temperature,
            'offset_percentage': offset_percentage,
            'enabled': enabled,
            'active': active,
            'raw_data': data.hex()  # Include raw data for logging
        }

    async def write_vacation_time(
        self,
        time_from: datetime,
        time_to: datetime,
        offset_temperature: float,
        offset_percentage: int,
        enabled: bool
    ) -> None:
        """Write vacation time configuration to device.

        Args:
            time_from (datetime): Start time of vacation (UTC)
            time_to (datetime): End time of vacation (UTC)
            offset_temperature (float): Temperature offset in degrees (-20 to +20)
            offset_percentage (int): Percentage offset (-100% to 100%)
            enabled (bool): Enable/disable vacation mode
        """
        # Validate input ranges
        if not (-20 <= offset_temperature <= 20):
            raise ValueError(f"Temperature offset must be between -20 and +20: {offset_temperature}")

        if not (-100 <= offset_percentage <= 100):
            raise ValueError(f"Percentage offset must be between -100 and 100: {offset_percentage}")

        # Convert UTC times to local (wall clock) times
        local_from = dt_util.as_local(time_from)
        local_to = dt_util.as_local(time_to)

        # Format for device (remove timezone info)
        from_year = local_from.year - 2000
        if not (0 <= from_year <= 255):
            raise ValueError(f"Start year must be between 2000-2255, got {local_from.year}")

        to_year = local_to.year - 2000
        if not (0 <= to_year <= 255):
            raise ValueError(f"End year must be between 2000-2255, got {local_to.year}")

        # Read current settings to preserve active state
        current_settings = await self.read_vacation_time()
        current_active = False
        if current_settings and 'active' in current_settings:
            current_active = current_settings['active']

        # Create data packet
        data = bytearray(15)

        # Time from (local wall clock)
        data[0] = from_year
        data[1] = local_from.month
        data[2] = local_from.day
        data[3] = local_from.hour
        data[4] = local_from.minute

        # Time to (local wall clock)
        data[5] = to_year
        data[6] = local_to.month
        data[7] = local_to.day
        data[8] = local_to.hour
        data[9] = local_to.minute

        # Temperature offset
        temp_raw = int(round(offset_temperature * 100))
        data[10:12] = temp_raw.to_bytes(2, byteorder='little', signed=True)

        # Percentage and enabled
        # Convert percentage offset to signed int8
        data[12] = offset_percentage.to_bytes(1, byteorder='little', signed=True)[0]
        data[13] = 1 if enabled else 0  # User-set enabled state - byte 13
        data[14] = 1 if current_active else 0  # Preserve current active state - byte 14 (read only)

        await self._ble_write(VACATION_TIME_UUID, data, "vacation time")

    async def read_calendar_mode(self) -> Optional[dict]:
        """Read calendar mode setting from device.
        
        Returns:
            dict with key 'enabled' (bool), or None if the device returned invalid data

        Raises:
            EnstoBleError: The read failed.
        """
        # Read single byte from device
        data = await self._ble_read(CALENDAR_MODE_UUID, "calendar mode")
        if not data:
            return None

        enabled = bool(data[0])

        return {'enabled': enabled}

    async def write_calendar_mode(self, enabled: bool) -> None:
        """Write calendar mode setting to device.
        
        Args:
            enabled: True to enable calendar mode, False to disable
            
        Raises:
            EnstoBleError: The write failed.
        """
        # Create single byte data
        data = bytes([1 if enabled else 0])

        # Write to device
        await self._ble_write(CALENDAR_MODE_UUID, data, "calendar mode")

        _LOGGER.debug("Action [Calendar Mode %s] for [%s]: success",
                     "Enable" if enabled else "Disable", self.mac_address)

    async def read_calendar_day(self, day: int) -> Optional[dict]:
        """Read calendar day programs from device.
        
        Args:
            day: Day number (1=Monday, 7=Sunday)
            
        Returns:
            dict with 'day' and 'programs' list, or None if the day or the
            data from the device is invalid

        Raises:
            EnstoBleError: The read or the control write failed.
        """
        if not (1 <= day <= 7):
            _LOGGER.error("Invalid day number: %s (must be 1-7)", day)
            return None

        # Write day number to control characteristic
        await self._ble_write(CALENDAR_CONTROL_UUID, bytes([day]), "calendar control")

        # Add small delay to let device process the request
        await asyncio.sleep(0.2)

        # Read split data from calendar day characteristic
        data = await self._ble_read_split(CALENDAR_DAY_UUID, "calendar day")
        if not data:
            _LOGGER.error("No calendar day data received")
            return None

        # Parse day number
        day_number = data[0]

        # Valid program data: (length - 1) must be divisible by 8
        if (len(data) - 1) % 8 != 0:
            _LOGGER.error("Invalid calendar day data length: %d (not 1 + multiple of 8)", len(data))
            return None

        # Parse each program (an empty day has no program bytes)
        programs = []
        for i in range((len(data) - 1) // 8):
            offset = 1 + i * 8  # Start after day byte, 8 bytes per program

            temp_offset_raw = int.from_bytes(data[offset + 4:offset + 6], byteorder='little', signed=True)

            programs.append({
                'start_hour': data[offset],
                'start_minute': data[offset + 1],
                'end_hour': data[offset + 2],
                'end_minute': data[offset + 3],
                'temp_offset': temp_offset_raw / 100.0,  # Convert from device format (200 = 2.0°C)
                'power_offset': int.from_bytes([data[offset + 6]], byteorder='little', signed=True),
                'enabled': bool(data[offset + 7])
            })

        return {
            'day': day_number,
            'programs': programs
        }

    async def write_calendar_day(self, day: int, programs: list) -> None:
        """Write calendar day programs to device.
        
        Args:
            day: Day number (1=Monday, 7=Sunday)
            programs: List of up to 6 program dicts with keys:
                     start_hour, start_minute, end_hour, end_minute,
                     temp_offset, power_offset, enabled
                     
        Raises:
            ValueError: A value is out of range.
            EnstoBleError: The write failed.
        """
        if not (1 <= day <= 7):
            raise ValueError(f"Invalid day number: {day} (must be 1-7)")

        if len(programs) > 6:
            raise ValueError(f"Too many programs: {len(programs)} (max 6)")

        # Create 49-byte data packet; unused programs stay all zeros (disabled)
        data = bytearray(49)
        data[0] = day

        try:
            for i, program in enumerate(programs):
                offset = 1 + i * 8

                # Validate program data
                for field in ['start_hour', 'start_minute', 'end_hour', 'end_minute', 'temp_offset', 'power_offset', 'enabled']:
                    if field not in program:
                        raise ValueError(f"Missing field '{field}' in program {i}")

                data[offset] = program['start_hour']
                data[offset + 1] = program['start_minute']
                data[offset + 2] = program['end_hour']
                data[offset + 3] = program['end_minute']

                # Convert temperature offset to device format (20.5°C = 2050)
                temp_raw = int(round(program['temp_offset'] * 100))
                data[offset + 4:offset + 6] = temp_raw.to_bytes(2, byteorder='little', signed=True)

                # Power offset as signed int8
                data[offset + 6] = program['power_offset'].to_bytes(1, byteorder='little', signed=True)[0]
                data[offset + 7] = 1 if program['enabled'] else 0
        except Exception as e:
            raise ValueError(f"Invalid calendar program data: {e}") from e

        # Tell device which day we're writing to
        await self._ble_write(CALENDAR_CONTROL_UUID, bytes([day]), "calendar control")

        # Write using split protocol
        await self._ble_write_split(CALENDAR_DAY_UUID, bytes(data), "calendar day")

        # Add small delay to let device process the request
        await asyncio.sleep(0.2)

        # Save to flash (write 0 to control characteristic)
        await self._ble_write(CALENDAR_CONTROL_UUID, bytes([0]), "calendar control")

    async def read_force_control(self) -> Optional[dict]:
        """Read force control / external control configuration from device.

        Returns:
            dict with keys:
                enabled (bool): External control enabled/disabled
                mode (int): External control mode number
                mode_name (str): Human-readable mode name
                temperature (float): Absolute temperature for mode 5 (5-35°C)
                temperature_offset (float): Temperature offset for mode 6 (-20 to +20°C)
                data_length (int): Length of data received from device
            None if the device returned invalid data

        Raises:
            EnstoBleError: The read failed.

        Note:
            Mode values:
            - 1 = OFF (disabled)
            - 5 = Temperature (absolute target, uses byte[8-9])
            - 6 = Temperature change (offset from normal, uses byte[12-13])
        """
        data = await self._ble_read(FORCE_CONTROL_UUID, "force control")
        if data is None:
            return None

        device_name = self.device_name or "Unknown Device"

        if len(data) >= 19:
            # Extended 19-byte format
            mode = data[17]

            # Mode 5 "Temperature": absolute temperature in byte[8-9]
            temp_raw = int.from_bytes(data[8:10], byteorder='little')
            temperature = temp_raw / 10.0

            # Mode 6 "Temperature change": offset in byte[12-13] (signed)
            offset_raw = int.from_bytes(data[12:14], byteorder='little', signed=True)
            temperature_offset = offset_raw / 10.0

            mode_names = EXTERNAL_CONTROL_MODES

            _LOGGER.debug(
                "Read Force Control %s for %s: mode=%s, temp=%.1f°C, offset=%+.1f°C",
                device_name, self.mac_address,
                mode_names.get(mode, "Unknown"),
                temperature, temperature_offset
            )

            return {
                'enabled': mode in (5, 6),
                'mode': mode,
                'mode_name': EXTERNAL_CONTROL_MODES.get(mode, "Unknown"),
                'temperature': temperature,
                'temperature_offset': temperature_offset,
                'data_length': len(data)
            }

        elif len(data) == 1:
            # Original 1-byte format (potentiometer value only 0-100%)
            _LOGGER.debug(
                "Read Force Control %s for %s: legacy 1-byte format, value=%d%%",
                device_name, self.mac_address, data[0]
            )

            return {
                'enabled': False,
                'mode': 1,
                'mode_name': "Off",
                'temperature': 20.0,
                'temperature_offset': 0.0,
                'data_length': len(data)
            }

        _LOGGER.error(
            "Read Force Control %s for %s: unexpected data length %d",
            device_name, self.mac_address, len(data)
        )
        return None

    async def write_force_control(self, mode: int, temperature: float, temperature_offset: float) -> None:
        """Write force control / external control configuration to device.

        Args:
            enabled: Enable/disable external control
            mode: External control mode (5=Temperature, 6=Temperature change)
            temperature: Absolute temperature for mode 5 (5.0 to 50.0°C)
            temperature_offset: Temperature offset for mode 6 (-20.0 to +20.0°C)

        Raises:
            EnstoBleError: The current settings could not be read or were invalid,
                the firmware does not support external control, or the write failed.
        """
        device_name = self.device_name or "Unknown Device"

        # Read current values to preserve unchanged settings
        current = await self._ble_read(FORCE_CONTROL_UUID, "force control")
        if not current:
            raise EnstoBleError("Invalid force control data from the device")

        # Old firmware has a 1-byte format without external control
        if len(current) < 19:
            raise EnstoBleError("External control is not supported by this firmware")

        # Start with current data
        data = bytearray(current)

        # Update mode 5 temperature (byte[8-9])
        temp_value = int(max(5.0, min(35.0, temperature)) * 10)
        data[8:10] = temp_value.to_bytes(2, byteorder='little')

        # Update mode 6 offset (byte[12-13], signed)
        offset_value = int(max(-20.0, min(20.0, temperature_offset)) * 10)
        data[12:14] = offset_value.to_bytes(2, byteorder='little', signed=True)

        # Set mode
        if mode in EXTERNAL_CONTROL_MODES:
            data[17] = mode

        await self._ble_write(FORCE_CONTROL_UUID, data, "force control")

        mode_names = {2: "Off", 5: "Temperature", 6: "Temperature change"}

        _LOGGER.debug(
            "Wrote Force Control %s for %s: mode=%s, temp=%.1f°C, offset=%+.1f°C",
            device_name, self.mac_address,
            mode_names.get(data[17], "Unknown"),
            temperature, temperature_offset
        )

