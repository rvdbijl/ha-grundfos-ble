"""Setpoint control for the active ALPHA HWR operating mode."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from grundfos_ble import ControlMode, OperationMode
from grundfos_ble.registry.alpha2go import ControlSource

from .coordinator import GrundfosConfigEntry, GrundfosCoordinator
from .entity import GrundfosEntity, async_add_hwr_control


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GrundfosConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Expose the active setpoint on the pump device page."""
    async_add_hwr_control(entry, async_add_entities, PumpSetpoint)


class PumpSetpoint(GrundfosEntity, NumberEntity):
    """Edit the target in the same units the pump's operation sensor displays."""

    def __init__(self, coordinator: GrundfosCoordinator) -> None:
        super().__init__(
            coordinator,
            NumberEntityDescription(
                key="target_setpoint", translation_key="target_setpoint", mode=NumberMode.BOX
            ),
        )

    @property
    def _display(self) -> tuple[float, str] | None:
        op = self.coordinator.data.operation
        return op.setpoint_display if op else None

    @property
    def _bounds(self) -> tuple[float, float] | None:
        op = self.coordinator.data.operation
        return self.coordinator.setpoint_ranges.get(op.control_mode) if op else None

    @property
    def available(self) -> bool:
        """Require a writable mode, a fresh operation reading and known limits."""
        op = self.coordinator.data.operation
        return (
            super().available
            and op is not None
            and self._display is not None
            and self._bounds is not None
            and op.control_source == ControlSource.LOCAL
            and op.operation_mode in (OperationMode.AUTO, OperationMode.STOP)
        )

    @property
    def native_value(self) -> float | None:
        """Return the current target read from the pump."""
        display = self._display
        return round(display[0], 0 if display[1] == "rpm" else 2) if display else None

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Use the unit for the active mode."""
        display = self._display
        return display[1] if display else None

    @property
    def native_min_value(self) -> float:
        """Return the pump's minimum in display units."""
        bounds = self._bounds
        return bounds[0] if bounds else 0

    @property
    def native_max_value(self) -> float:
        """Return the pump's maximum in display units."""
        bounds = self._bounds
        return bounds[1] if bounds else 0

    @property
    def native_step(self) -> float:
        """Use whole rpm or hundredths of a metre or m³/h."""
        return 1 if self.native_unit_of_measurement == "rpm" else 0.01

    async def async_set_native_value(self, value: float) -> None:
        """Confirm the mode and target on the pump through the existing write path."""
        op = self.coordinator.data.operation
        if op is None or not self.available:
            raise ServiceValidationError("The pump setpoint is currently unavailable")
        await self.coordinator.async_change_setting(ControlMode(op.control_mode), value)
