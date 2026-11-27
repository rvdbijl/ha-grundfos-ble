"""Control mode selector for ALPHA HWR pumps."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .control import MODES
from .coordinator import GrundfosConfigEntry, GrundfosCoordinator
from .entity import GrundfosEntity, async_add_hwr_control


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GrundfosConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Identify existing entries by advertisement, including entries created before this fork."""
    async_add_hwr_control(entry, async_add_entities, PumpModeSelect)


class PumpModeSelect(GrundfosEntity, SelectEntity):
    """Change the control mode, or set a target in the currently selected mode."""

    def __init__(self, coordinator: GrundfosCoordinator) -> None:
        self._attr_options = list(MODES)
        super().__init__(
            coordinator,
            SelectEntityDescription(
                key="requested_control_mode", translation_key="requested_control_mode"
            ),
        )

    @property
    def available(self) -> bool:
        """Require a current operation reading for controls."""
        return super().available and self.coordinator.data.operation is not None

    @property
    def current_option(self) -> str | None:
        """Return the mode reported by the pump."""
        op = self.coordinator.data.operation
        return next((key for key, mode in MODES.items() if op and op.control_mode == mode), None)

    async def async_select_option(self, option: str) -> None:
        """Select a mode while preserving its stored setpoint and run state."""
        await self.coordinator.async_change_setting(MODES[option])

    async def async_set_setpoint(self, mode: str, value: float) -> None:
        """Set a target after confirming the specified mode on the device."""
        await self.coordinator.async_change_setting(MODES[mode], value)
