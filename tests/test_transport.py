"""Replay the fragmented ALPHA 15-58FR Boiler Pump motor reply received via Athom."""

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from struct import unpack_from
from unittest.mock import AsyncMock, MagicMock, patch

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
import pytest

from custom_components.grundfos_ble.transport import BleTransport, connection_device
from grundfos_ble import GrundfosPump
from grundfos_ble.exceptions import ConnectionLost, GrundfosConnectionError, RequestTimeout
from grundfos_ble.registry.alpha2go import MOTOR_STATE

from .conftest import OTHER_SOURCE, PROXY_SOURCE, PUMP_ADDRESS, registered_proxy

PIECES = tuple(
    bytes.fromhex(piece)
    for piece in (
        "24 34 f8 e7 0a 30 00 01 00 02 00 00 29 42 eb d0 89 43 25 a8",
        "00 3e 40 31 9a 41 80 a9 70 41 76 15 00 45 52 ad 34 7f ff ff",
        "ff 7f ff ff ff 00 00 00 00 01 00 00 00 00 06 59",
    )
)
MOTOR_V2 = replace(MOTOR_STATE, version=2)


def attach_client(transport, write):
    client = MagicMock(spec=BleakClient)
    client.is_connected = True
    client.write_gatt_char = AsyncMock(side_effect=write)
    transport._link._client = client
    return client


async def test_delayed_motor_reply():
    transport = BleTransport(BLEDevice("00:00:00:00:00:01", "Boiler", {}), request_timeout=2)

    async def replay(*_args, **_kwargs):
        for i, piece in enumerate(PIECES):
            if i == 1:
                await asyncio.sleep(0.65)
            transport._link._on_notify(None, bytearray(piece))

    attach_client(transport, replay)
    obj = await GrundfosPump(transport).get_object(MOTOR_V2)
    assert unpack_from(">f", obj.data, 12)[0] == pytest.approx(16.08, abs=0.01)
    assert unpack_from(">f", obj.data, 20)[0] == pytest.approx(3371, abs=0.5)


async def test_ha_backend_and_connection_retries_use_the_selected_radio(hass, proxy):
    proxy.inject(rssi=-22)
    stronger_device = connection_device(hass, PUMP_ADDRESS, PROXY_SOURCE)
    with registered_proxy(hass, OTHER_SOURCE, "pump proxy") as selected:
        selected.inject(rssi=-78)
        backend = selected.connector.client.return_value
        backend.connect = AsyncMock(side_effect=[BleakError("simulated link loss"), None])
        backend.disconnect = AsyncMock()
        backend.is_connected = True
        transport = BleTransport(
            stronger_device, adapter_source=OTHER_SOURCE, max_attempts=2, pairing=True
        )
        with patch.object(transport._link, "_subscribe", new_callable=AsyncMock):
            await transport.connect()
        try:
            assert transport.last_source == OTHER_SOURCE
            assert backend.connect.await_count == 2
            assert all(call.args[0] is True for call in backend.connect.await_args_list)
            for call in selected.connector.client.call_args_list:
                assert call.args[0].details["source"] == OTHER_SOURCE
            proxy.connector.client.assert_not_called()
        finally:
            await transport.disconnect()


@pytest.mark.parametrize("offline", [True, False], ids=["removed", "slots-full"])
async def test_pinned_link_fails_closed(hass, proxy, offline):
    proxy.inject(rssi=-22)
    device = connection_device(hass, PUMP_ADDRESS, PROXY_SOURCE)
    radio = (
        nullcontext()
        if offline
        else registered_proxy(hass, OTHER_SOURCE, "busy proxy", can_connect=lambda: False)
    )
    with radio as selected:
        if selected is not None:
            selected.inject(rssi=-78)
        transport = BleTransport(device, adapter_source=OTHER_SOURCE, max_attempts=2)
        with pytest.raises(GrundfosConnectionError):
            await transport.connect()
        assert transport.last_source is None
        proxy.connector.client.assert_not_called()
        if selected is not None:
            selected.connector.client.assert_not_called()


async def test_partial_reply_expires_and_cannot_complete_next_request():
    transport = BleTransport(BLEDevice("00:00:00:00:00:01", "Boiler", {}), request_timeout=0.04)
    pump = GrundfosPump(transport)
    for fragments in (PIECES[:1], PIECES[1:]):

        def replay(*_args, pieces=fragments, **_kwargs):
            for piece in pieces:
                transport._link._on_notify(None, bytearray(piece))

        client = attach_client(transport, replay)
        with pytest.raises(RequestTimeout):
            await pump.get_object(MOTOR_V2)
        client.disconnect.assert_awaited_once()
        assert not transport.is_connected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Bluetooth GATT Error address=pump handle=27 error=133 description=Error", ConnectionLost),
        ("Not connected", ConnectionLost),
        ("Insufficient authentication", GrundfosConnectionError),
    ],
)
async def test_subscribe_failure_translation(message, expected):
    transport = BleTransport(BLEDevice("00:00:00:00:00:01", "Boiler", {}))
    client = MagicMock(spec=BleakClient)
    client.is_connected = True
    client.start_notify = AsyncMock(side_effect=BleakError(message))
    with (
        patch.object(transport._link, "_connect_with_retries", AsyncMock(return_value=client)),
        pytest.raises(expected) as raised,
    ):
        await transport.connect()
    assert type(raised.value) is expected
    client.disconnect.assert_awaited_once()
