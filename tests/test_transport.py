"""Replay the fragmented ALPHA 15-58FR Boiler Pump motor reply received via Athom."""

import asyncio
from dataclasses import replace
from struct import unpack_from
from unittest.mock import AsyncMock, MagicMock

from bleak import BleakClient
from bleak.backends.device import BLEDevice
import pytest

from custom_components.grundfos_ble.transport import BleTransport
from grundfos_ble import GrundfosPump
from grundfos_ble.exceptions import RequestTimeout
from grundfos_ble.registry.alpha2go import MOTOR_STATE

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
