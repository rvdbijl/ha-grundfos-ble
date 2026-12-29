"""ALPHA HWR mode and scalar setpoint commands over the existing bonded transport."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
import math

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from grundfos_ble import (
    ControlMode,
    FactoryLimits,
    GrundfosPump,
    ObjectError,
    OperationMode,
    OperationState,
)
from grundfos_ble.genibus import objects
from grundfos_ble.genibus.objects import ObjectRef
from grundfos_ble.genibus.telegram import Telegram
from grundfos_ble.pump import decode_operation, encode_control_mode_request
from grundfos_ble.registry import alpha2go
from grundfos_ble.registry.base import ObjectSpec

MODES = {
    "constant_speed": ControlMode.CONSTANT_CURVE,
    "constant_pressure": ControlMode.CONSTANT_PRESSURE,
    "proportional_pressure": ControlMode.PROPORTIONAL_PRESSURE,
    "constant_flow": ControlMode.CONSTANT_FLOW,
}
PRIORITIZED = replace(alpha2go.OPERATION, key="prioritized_request", ref=ObjectRef(86, 7))
OVERVIEW = ObjectSpec(
    key="clock_program_overview",
    ref=ObjectRef(84, 1),
    type=218,
    version=1,
    min_size=10,
    description="Clock program overview used to commit a setpoint",
)


async def _write(pump: GrundfosPump, spec: ObjectSpec, data: bytes) -> None:
    """Send a single typed SET and require its one-byte object acknowledgement."""
    assert spec.type is not None
    assert spec.version is not None
    command = objects.set_request(spec.ref, spec.type, spec.version, data)
    reply = await pump.transport.request(
        Telegram.request(command),
        expect=lambda t: t.apdu.ack != 0 or len(t.apdu.data) == 1,
    )
    status = objects.parse_set_reply(reply.apdu, reply.raw)
    if status != objects.ObjectStatus.OK:
        raise ObjectError(status, reply.raw)


async def _priority(pump: GrundfosPump) -> OperationState:
    return decode_operation((await pump.get_object(PRIORITIZED)).data)


async def _schedule(pump: GrundfosPump) -> bytes:
    overview = await pump.get_object(OVERVIEW)
    if len(overview.data) != 10:
        raise HomeAssistantError("Unrecognised schedule overview")
    return overview.data


async def apply_setting(
    pump: GrundfosPump, mode: ControlMode, value: float | None,
    *, before_write: Callable[[], None] | None = None,
) -> tuple[OperationState, FactoryLimits]:
    """Change one setting and confirm it on the pump; never repeat a SET on timeout."""
    if mode not in MODES.values():
        raise ServiceValidationError("Unsupported pump control mode")
    # Require a readable factory configuration for the requested mode.
    limits = await pump.read_factory_limits(mode)
    before = await _priority(pump)
    if value is None and before.control_mode == mode:
        return before, limits
    if before.control_source != alpha2go.ControlSource.LOCAL:
        raise ServiceValidationError(
            "Changing settings requires the pump to be under local control"
        )
    # Mark a SET as possibly dispatched immediately BEFORE entering the transport.
    # Validation and pure reads above this boundary can safely fail without a write.
    async def write(spec: ObjectSpec, data: bytes) -> None:
        if before_write is not None:
            before_write()
        await _write(pump, spec, data)

    wire = None
    if value is None:
        await write(alpha2go.CONTROL_MODE_REQUEST, encode_control_mode_request(mode))
    else:
        if before.control_mode != mode:
            raise ServiceValidationError("Select the requested mode before setting its target")
        wire = alpha2go.setpoint_wire(mode, value)
        if (
            wire is None
            or not math.isfinite(wire)
            or limits.min is None
            or limits.max is None
            or not math.isfinite(limits.min)
            or not math.isfinite(limits.max)
            or not limits.min <= wire <= limits.max
        ):
            raise ServiceValidationError(f"Setpoint {value} is outside the pump's reported limits")
        if before.operation_mode not in (OperationMode.AUTO, OperationMode.STOP):
            raise ServiceValidationError(
                "The current run state cannot be preserved by this command"
            )
        # HWR accepts the setpoint on 86/6. Its commit writes back the schedule overview.
        # Check it before writing, then commit the latest complete structure.
        await _schedule(pump)
        payload = bytes((0, before.operation_mode, mode)) + objects.encode_f32(wire)
        await write(alpha2go.LOCAL_REQUEST, payload)
        await write(OVERVIEW, await _schedule(pump))

    for delay in (0.2, 0.5, 1.0):
        await asyncio.sleep(delay)
        actual = await _priority(pump)
        if actual.control_mode == mode and (
            wire is None
            or (actual.setpoint is not None and math.isclose(actual.setpoint, wire, rel_tol=1e-5))
        ):
            return actual, limits
    raise HomeAssistantError(
        f"Pump did not confirm the request. Reported mode {actual.control_mode}, "
        f"setpoint {actual.setpoint_display}"
    )
