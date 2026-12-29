"""ALPHA HWR control requests exercised without a radio."""

import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.grundfos_ble.const import DOMAIN, OPT_ADAPTER_SOURCE
from custom_components.grundfos_ble.control import OVERVIEW, PRIORITIZED, apply_setting
from grundfos_ble import ConnectionLost, ControlMode, ObjectError, RequestTimeout
from grundfos_ble.genibus.telegram import Telegram
from grundfos_ble.pump import decode_operation
from grundfos_ble.registry import alpha2go

from .conftest import (
    OTHER_SOURCE,
    PROXY_SOURCE,
    SERVICE_DATA_ALPHA_HWR,
    SERVICE_DATA_IDLE,
    registered_proxy,
)
from .test_sensor import _mock_pump

SPEED = ControlMode.CONSTANT_CURVE
PRESSURE = ControlMode.CONSTANT_PRESSURE
FLOW = ControlMode.CONSTANT_FLOW
SCHEDULE = bytes.fromhex("00 01 02 00 01 03 04 05 06 07")
ACK = Telegram.decode(bytes.fromhex("24 05 f8 e7 0a 01 00 ae a2"))


def operation(mode, value=2200.0, run=1, source=1):
    return bytes((source, run, mode)) + struct.pack(">f", value)


def control_pump(*states, schedule=SCHEDULE):
    remaining = iter(states)

    async def get_object(spec):
        if spec == OVERVIEW:
            return SimpleNamespace(data=schedule() if callable(schedule) else schedule)
        assert spec == PRIORITIZED
        return SimpleNamespace(data=next(remaining))

    pump = MagicMock()
    pump.get_object = AsyncMock(side_effect=get_object)
    pump.read_factory_limits = AsyncMock(return_value=SimpleNamespace(min=0.0, max=40000.0))
    pump.transport.request = AsyncMock(return_value=ACK)
    return pump


def sent(pump):
    return [call.args[0].apdu.encode() for call in pump.transport.request.await_args_list]


async def test_switch_mode_preserves_run_state_and_stored_target():
    pump = control_pump(operation(PRESSURE), operation(SPEED))
    actual, _ = await apply_setting(pump, SPEED, None)
    assert actual.control_mode == SPEED
    assert sent(pump) == [bytes.fromhex("0a 90 56 00 0a 01 2f 01 00 00 07 00 06 02 7fffffff")]


@pytest.mark.parametrize(
    ("mode", "value", "wire"),
    [(SPEED, 2300, 2300), (PRESSURE, 2, 2 * alpha2go.PA_PER_METRE), (FLOW, 1.8, 0.0005)],
)
async def test_setpoint_preserves_stopped_pump_and_schedule(mode, value, wire):
    pump = control_pump(operation(mode), operation(mode, wire))
    actual, _ = await apply_setting(pump, mode, value)
    assert actual.setpoint == pytest.approx(wire)
    assert sent(pump) == [
        bytes.fromhex("0a 90 56 00 06 01 2f 01 00 00 07 00 01")
        + bytes([mode])
        + struct.pack(">f", wire),
        bytes.fromhex("0a 93 54 00 01 00 da 01 00 00 0a") + SCHEDULE,
    ]


@pytest.mark.parametrize(
    ("state", "value", "schedule", "message"),
    [
        (operation(PRESSURE), 2200, SCHEDULE, "Select the requested mode"),
        (operation(SPEED), float("nan"), SCHEDULE, "limits"),
        (operation(SPEED), 50000, SCHEDULE, "limits"),
        (operation(SPEED, run=6), 2200, SCHEDULE, "run state"),
        (operation(SPEED, source=4), 2200, SCHEDULE, "local control"),
        (operation(SPEED), 2200, b"", "schedule overview"),
    ],
)
async def test_preconditions_issue_no_write(state, value, schedule, message):
    pump = control_pump(state, schedule=schedule)
    with pytest.raises(HomeAssistantError, match=message):
        await apply_setting(pump, SPEED, value)
    assert sent(pump) == []


async def test_unconfirmed_setpoint_reports_pump_value_and_does_not_resend():
    pump = control_pump(*([operation(SPEED, 2100)] * 4))
    with pytest.raises(HomeAssistantError, match="2100"):
        await apply_setting(pump, SPEED, 2500)
    assert len(sent(pump)) == 2


async def test_commit_uses_schedule_as_it_stands_after_the_write():
    changed = bytes(reversed(SCHEDULE))
    pump = control_pump(
        operation(SPEED), operation(SPEED, 2300), schedule=iter([SCHEDULE, changed]).__next__
    )
    await apply_setting(pump, SPEED, 2300)
    assert sent(pump)[1].endswith(changed)


async def test_write_refusal_aborts_before_commit():
    pump = control_pump(operation(SPEED))
    pump.transport.request.return_value = Telegram.request(type(ACK.apdu)(10, 0, b"\x04"))
    with pytest.raises(ObjectError):
        await apply_setting(pump, SPEED, 2500)
    assert len(sent(pump)) == 1


async def test_lost_commit_reply_does_not_repeat_either_write():
    pump = control_pump(operation(SPEED))
    pump.transport.request.side_effect = [ACK, TimeoutError]
    with pytest.raises(TimeoutError):
        await apply_setting(pump, SPEED, 2500)
    assert len(sent(pump)) == 2


@pytest.mark.parametrize(
    ("service_data", "adapter"),
    [
        (SERVICE_DATA_ALPHA_HWR, None),
        (SERVICE_DATA_ALPHA_HWR, PROXY_SOURCE),
        (SERVICE_DATA_IDLE, None),
    ],
)
async def test_ha_controls(hass, config_entry, proxy, service_data, adapter):
    config_entry.add_to_hass(hass)
    if adapter:
        hass.config_entries.async_update_entry(config_entry, options={OPT_ADAPTER_SOURCE: adapter})
    transport = MagicMock(connect=AsyncMock(), disconnect=AsyncMock(), last_frames=[])
    pump = _mock_pump()
    pump.read_identity = AsyncMock(return_value=SimpleNamespace(family=52, type=7))
    pump.read_string = AsyncMock(return_value=config_entry.data["serial_number"])
    measured = await pump.read_measurements()
    state = operation(PRESSURE, 24510, run=0)

    async def get_object(spec):
        if spec == PRIORITIZED:
            data = state
        elif spec == OVERVIEW:
            data = SCHEDULE
        elif spec.ref == alpha2go.PROCESS_VALUES.ref:
            data = measured.raw_process_values
        else:
            assert spec.ref == alpha2go.MOTOR_STATE.ref
            return SimpleNamespace(data=measured.raw_motor_state, header=SimpleNamespace(version=2))
        return SimpleNamespace(data=data)

    async def request(telegram, *, expect):
        nonlocal state
        data = telegram.apdu.data
        if data[:3] == bytes.fromhex("56000a"):
            state = operation(data[-5], 0.0004, run=0)
        elif data[:3] == bytes.fromhex("560006"):
            state = bytes([1]) + data[-6:]
        assert expect(ACK)
        return ACK

    pump.read_operation = AsyncMock(side_effect=lambda: decode_operation(state))
    pump.get_object = AsyncMock(side_effect=get_object)
    pump.read_factory_limits = AsyncMock(return_value=SimpleNamespace(min=0, max=40000))
    pump.transport.request = AsyncMock(side_effect=request)
    entity = "select.test_pump_requested_control_mode"
    number = "number.test_pump_target_setpoint"
    with (
        patch(
            "custom_components.grundfos_ble.coordinator.BleTransport", return_value=transport
        ) as build,
        patch("custom_components.grundfos_ble.coordinator.GrundfosPump", return_value=pump),
        registered_proxy(hass, OTHER_SOURCE, "other proxy") as other,
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        if adapter:
            other.inject(service_data=service_data, rssi=-22)
        proxy.inject(service_data=service_data)
        await hass.async_block_till_done()
        pump.transport.request.assert_not_awaited()
        if service_data == SERVICE_DATA_ALPHA_HWR:
            assert hass.states.get(entity).state == "constant_pressure"
            pressure = hass.states.get(number)
            assert float(pressure.state) == pytest.approx(2.5)
            assert pressure.attributes["unit_of_measurement"] == "m"
            assert pressure.attributes["max"] == 4.07
            assert pressure.attributes["mode"] == "box"
            await hass.services.async_call(
                "select",
                "select_option",
                {"entity_id": entity, "option": "constant_flow"},
                blocking=True,
            )
            assert hass.states.get(entity).state == "constant_flow"
            flow = hass.states.get(number)
            assert float(flow.state) == pytest.approx(1.44)
            assert flow.attributes["unit_of_measurement"] == "m³/h"
            assert flow.attributes["max"] == pytest.approx(40000 * 3600)
            await hass.services.async_call(
                "number", "set_value", {"entity_id": number, "value": 2.15}, blocking=True
            )
            assert float(hass.states.get(number).state) == pytest.approx(2.15)
            assert len(sent(pump)) == 3
            # A physical mode change between polls must not reinterpret a flow target as rpm.
            state = operation(SPEED, 2300, run=0)
            with pytest.raises(HomeAssistantError, match="Select the requested mode"):
                await hass.services.async_call(
                    "number", "set_value", {"entity_id": number, "value": 2.25}, blocking=True
                )
            assert len(sent(pump)) == 3
            state = operation(FLOW, 2.15 / 3600, run=0)
            await hass.services.async_call(
                DOMAIN,
                "set_setpoint",
                {"entity_id": entity, "mode": "constant_flow", "value": 2.3},
                blocking=True,
            )
            assert len(sent(pump)) == 5
            assert float(hass.states.get("sensor.test_pump_setpoint").state) == pytest.approx(2.3)
            for call in build.call_args_list:
                assert call.kwargs["adapter_source"] == adapter
                assert call.args[0].details["source"] == PROXY_SOURCE
        else:
            assert hass.states.get(entity) is None
            assert hass.states.get(number) is None
        assert await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    "failure", ["connect", "identity_read", "wrong_family", "wrong_serial", "preflight",
                "first_set", "commit", "readback", "cancel", "success"]
)
async def test_write_safety_real_entrypoint(hass, config_entry, proxy, failure):
    """Exercise actual coordinator/HA service with only a mocked BLE transport."""
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_ADAPTER_SOURCE: PROXY_SOURCE}
    )
    transport = MagicMock(connect=AsyncMock(), disconnect=AsyncMock(), last_frames=[])
    pump = _mock_pump()
    pump.read_identity = AsyncMock(return_value=SimpleNamespace(family=52, type=7))
    pump.read_string = AsyncMock(return_value=config_entry.data["serial_number"])
    measured = await pump.read_measurements()
    state = operation(PRESSURE, 24510.0, run=0)
    entered = asyncio.Event()

    async def get_object(spec):
        if spec == PRIORITIZED:
            return SimpleNamespace(data=state)
        if spec == OVERVIEW:
            return SimpleNamespace(data=SCHEDULE)
        if spec.ref == alpha2go.PROCESS_VALUES.ref:
            return SimpleNamespace(data=measured.raw_process_values)
        assert spec.ref == alpha2go.MOTOR_STATE.ref
        return SimpleNamespace(data=measured.raw_motor_state, header=SimpleNamespace(version=2))

    async def request(telegram, *, expect):
        nonlocal state
        data = telegram.apdu.data
        if data[:3] == bytes.fromhex("560006"):
            state = bytes([1]) + data[-6:]
            if failure == "first_set":
                raise RequestTimeout("first SET acknowledgement lost")
            if failure == "cancel":
                entered.set()
                await asyncio.Future()
        if data[:3] == bytes.fromhex("540001") and failure == "commit":
            raise ConnectionLost("commit lost")
        assert expect(ACK)
        return ACK

    pump.get_object = AsyncMock(side_effect=get_object)
    pump.read_factory_limits = AsyncMock(return_value=SimpleNamespace(min=0, max=40000))
    pump.read_operation = AsyncMock(side_effect=lambda: decode_operation(state))
    pump.transport.request = AsyncMock(side_effect=request)
    entity = "select.test_pump_requested_control_mode"

    with (
        patch("custom_components.grundfos_ble.coordinator.BleTransport", return_value=transport),
        patch("custom_components.grundfos_ble.coordinator.GrundfosPump", return_value=pump),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        proxy.inject(service_data=SERVICE_DATA_ALPHA_HWR)
        await hass.async_block_till_done()
        c = config_entry.runtime_data
        assert c.data.operation is not None
        assert c.write_requests == 0
        pump.transport.request.assert_not_awaited()
        transport.connect.reset_mock()
        if failure == "connect":
            transport.connect.side_effect = [ConnectionLost("setup failed"), None]
        elif failure == "identity_read":
            pump.read_identity.side_effect = [
                RequestTimeout("identity read lost"), SimpleNamespace(family=52, type=7)
            ]
        elif failure == "wrong_family":
            pump.read_identity.return_value = SimpleNamespace(family=52, type=6)
        elif failure == "wrong_serial":
            pump.read_string.return_value = "other"
        elif failure == "preflight":
            pump.read_factory_limits.side_effect = [
                RequestTimeout("preflight lost"), SimpleNamespace(min=0, max=40000)
            ]
        elif failure == "readback":
            pump.read_operation.side_effect = RequestTimeout("realised read lost")

        async def command():
            await hass.services.async_call(
                DOMAIN, "set_setpoint",
                {"entity_id": entity, "mode": "constant_pressure", "value": 2.1},
                blocking=True,
            )

        if failure == "cancel":
            task = asyncio.create_task(c.async_change_setting(PRESSURE, 2.1))
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif failure in {"wrong_family", "wrong_serial", "first_set", "commit", "readback"}:
            with pytest.raises(HomeAssistantError):
                await command()
        else:
            await command()

        if failure in {"wrong_family", "wrong_serial"}:
            assert c.write_not_sent == 1
            assert not c.must_read_before_write
            assert pump.transport.request.await_count == 0
            assert transport.connect.await_count == 1
        elif failure in {"first_set", "commit", "readback", "cancel"}:
            count = 1 if failure in {"first_set", "cancel"} else 2
            assert pump.transport.request.await_count == count
            assert transport.connect.await_count == 1
            assert c.must_read_before_write
            assert c.write_uncertain == 1
            assert c.data.operation is None
            with pytest.raises(HomeAssistantError, match="wait for a fresh reading"):
                await c.async_change_setting(PRESSURE, 2.1)
            assert pump.transport.request.await_count == count
            assert c.write_blocked == 1
            # An unsuccessful/partial normal poll cannot release the guard.
            pump.read_operation.side_effect = RequestTimeout("still no operation")
            info = c._connection_info()
            assert info is not None
            await c._async_poll_pump(info)
            assert c.must_read_before_write
            pump.read_operation.side_effect = lambda: decode_operation(state)
            c._skip_until.clear()
            data = await c._async_poll_pump(info)
            assert data.operation is not None
            assert not c.must_read_before_write
        else:
            assert c.write_confirmed == 1
            assert not c.must_read_before_write
            assert pump.transport.request.await_count == 2
            assert transport.connect.await_count == (1 if failure == "success" else 2)
            assert c.write_retries == (0 if failure == "success" else 1)
        assert await hass.config_entries.async_unload(config_entry.entry_id)
