"""Cover the ALPHA 15-58 motor layouts with synthetic measurement records."""

from struct import pack_into
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.grundfos_ble.coordinator import GrundfosCoordinator
from grundfos_ble import GrundfosPump
from grundfos_ble.exceptions import ObjectVersionError
from grundfos_ble.genibus.objects import ObjectHeader, ObjectReply
from grundfos_ble.pump import decode_measurements
from grundfos_ble.registry.alpha2go import MOTOR_STATE, PROCESS_VALUES


@pytest.mark.parametrize("version", [2, 3, 4])
async def test_motor_version(version):
    coordinator = SimpleNamespace(advertisement=SimpleNamespace(family=52, type=7))
    process = bytes(48)
    motor = bytearray(48)
    pack_into(">f", motor, 12, 13.25)
    pack_into(">f", motor, 20, 2985.0)
    raw = bytes(motor)
    pump = AsyncMock(spec=GrundfosPump)
    pump.get_object.side_effect = [
        ObjectReply(ObjectHeader(0, 565, 2, len(process)), process),
        ObjectReply(ObjectHeader(0, 256, version, len(raw)), raw),
    ]
    if version == 4:
        with pytest.raises(ObjectVersionError):
            await GrundfosCoordinator._read_measurements(coordinator, pump)
        return
    values = await GrundfosCoordinator._read_measurements(coordinator, pump)
    assert pump.get_object.await_args_list[0].args == (PROCESS_VALUES,)
    spec = pump.get_object.await_args_list[1].args[0]
    assert (spec.type, spec.min_size, spec.version) == (
        MOTOR_STATE.type,
        MOTOR_STATE.min_size,
        None,
    )
    if version == 3:
        assert values == decode_measurements(process, raw)
    else:
        assert (values.power_w, values.speed_rpm) == (13.25, 2985.0)
        assert values.grid_voltage_v is None
        assert values.raw_motor_state == raw
