"""Adapt the pinned Grundfos transport to HA Bluetooth proxies."""

from __future__ import annotations

from collections.abc import Callable
from math import inf
from typing import TYPE_CHECKING, Any

import ble_bond
from ble_bond.bluez import bluez_device_path
from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import device_source, establish_connection
from habluetooth import BaseHaRemoteScanner, HaBleakClientWrapper
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.core import HomeAssistant, callback

from grundfos_ble import BleTransport as GrundfosTransport
from grundfos_ble.advertisement import GENI_CHARACTERISTIC_UUID
from grundfos_ble.genibus.telegram import MAX_REPLY_LENGTH, FrameAssembler
from grundfos_ble.transport import DEFAULT_CONNECT_TIMEOUT, DEFAULT_REQUEST_TIMEOUT, POLICY

if TYPE_CHECKING:
    from habluetooth.manager import BluetoothManager
    from habluetooth.wrappers import _HaWrappedBleakBackend


@callback
def connection_device(hass: HomeAssistant, address: str, source: str | None) -> BLEDevice | None:
    """Get the device from the selected scanner, or use HA's normal discovery."""
    if source is None:
        return bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    scanner = bluetooth.async_scanner_by_source(hass, source)
    if (
        scanner
        and scanner.connectable
        and (pair := scanner.get_discovered_device_advertisement_data(address))
    ):
        return pair[0]
    return None


@callback
def last_advertisement(
    hass: HomeAssistant, address: str, source: str | None
) -> BluetoothServiceInfoBleak | None:
    """Return the selected scanner's cached packet with its original receive time."""
    if source is not None:
        scanner = bluetooth.async_scanner_by_source(hass, source)
        if scanner is None or not scanner.connectable:
            return None
        packet = scanner.get_discovered_device_advertisement_data(address)
        if packet is None:
            return None
        if (received := scanner.discovered_device_timestamps.get(address)) is not None:
            return BluetoothServiceInfoBleak.from_scan(source, *packet, received, True)
    info = bluetooth.async_last_service_info(hass, address, connectable=True)
    return info if info and (source is None or info.source == source) else None


class _AdapterClient(HaBleakClientWrapper):
    """Keep HA's connection tracking and slot allocation, restricting its backend choice."""

    def __init__(
        self,
        device: BLEDevice,
        *,
        adapter_source: str,
        record_source: Callable[[str], None],
        **kwargs: Any,
    ) -> None:
        super().__init__(device, **kwargs)
        self._pump_address = device.address
        self._adapter_source = adapter_source
        self._record_source = record_source

    def _async_get_best_available_backend_and_device(
        self,
        manager: BluetoothManager,
    ) -> _HaWrappedBleakBackend:
        # HA resolves a BLEDevice a second time inside connect(). Restrict the choice here,
        # before any backend opens a link or pairs, including on the connector's retries.
        scanner = manager.async_scanner_by_source(self._adapter_source)
        if scanner is None or not scanner.connectable:
            raise BleakError(f"Selected Bluetooth adapter {self._adapter_source} is unavailable")
        pair = scanner.get_discovered_device_advertisement_data(self._pump_address)
        if pair is None:
            raise BleakError(f"Selected Bluetooth adapter {scanner.source} cannot hear the pump")
        device, _advert = pair
        if (
            isinstance(scanner, BaseHaRemoteScanner) or scanner.connector is not None
        ) and device_source(device) != scanner.source:
            raise BleakError("Bluetooth device does not belong to the selected proxy")
        backend = self._async_get_backend_for_ble_device(manager, scanner, device)
        if backend is None:
            raise BleakError(f"Selected Bluetooth adapter {scanner.source} has no connection slot")
        self._record_source(backend.scanner.source)
        return backend


class _PumpLink(ble_bond.BondedLink):
    def __init__(self, device: BLEDevice, *, adapter_source: str | None, **kwargs: Any) -> None:
        super().__init__(device, **kwargs)
        self._adapter_source = adapter_source
        self._attempted_source: str | None = None

    def _record_source(self, source: str) -> None:
        self._attempted_source = source

    @property
    def last_source(self) -> str | None:
        """For a pinned link, report only the backend actually selected at connect time."""
        return super().last_source if self._adapter_source is None else self._attempted_source

    async def _establish(self, *, pair: bool) -> BleakClient:
        if self._adapter_source is None:
            return await super()._establish(pair=pair)
        self._attempted_source = None
        if not hasattr(HaBleakClientWrapper, "_async_get_best_available_backend_and_device"):
            raise BleakError("This Home Assistant Bluetooth version cannot select a single adapter")
        return await establish_connection(
            _AdapterClient,
            self.device,
            self._name,
            disconnected_callback=self._on_disconnect,
            max_attempts=1,
            pair=pair,
            use_services_cache=bluez_device_path(self.device) is None,
            adapter_source=self._adapter_source,
            record_source=self._record_source,
        )

    def _subscribe_error(self, err: BaseException, *, unencrypted: bool) -> ble_bond.LinkError:
        """Identify a dropped notification subscription before generic link error translation."""
        error = super()._subscribe_error(err, unencrypted=unencrypted)
        message = str(err).lower()
        gatt_failure = "bluetooth gatt error" in message and "error=133" in message.split()
        if not unencrypted and (
            not self.is_connected or "not connected" in message or gatt_failure
        ):
            return ble_bond.ConnectionLost(f"Notification subscription lost: {error}")
        return error


class BleTransport(GrundfosTransport):
    """Use the standard pump policy with request-scoped frames and subscription recovery."""

    def __init__(
        self,
        device: BLEDevice,
        *,
        name: str | None = None,
        max_attempts: int = 2,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        disconnected_callback: Callable[[], None] | None = None,
        device_callback: Callable[[], BLEDevice | None] | None = None,
        pairing: bool = False,
        adapter_source: str | None = None,
    ) -> None:
        # grundfos-ble 0.5.0 has no public link/assembler injection point.
        self._link = _PumpLink(
            device,
            adapter_source=adapter_source,
            notify_uuid=GENI_CHARACTERISTIC_UUID,
            assembler=FrameAssembler(
                replies_only=True, max_length=MAX_REPLY_LENGTH, chunk_timeout=inf
            ),
            policy=POLICY,
            name=name,
            max_attempts=max_attempts,
            connect_timeout=connect_timeout,
            request_timeout=request_timeout,
            disconnected_callback=disconnected_callback,
            device_callback=device_callback,
            expect_new_bond=pairing,
        )
        self.last_frames = self._link.last_frames
