"""Control mode selector for ALPHA HWR pumps."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CAP_OPERATION
from .control import MODES
from .coordinator import GrundfosConfigEntry, GrundfosCoordinator
from .entity import GrundfosEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GrundfosConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Identify existing entries by advertisement, including entries created before this fork."""
    coordinator = entry.runtime_data
    if not coordinator.has(CAP_OPERATION):
        return

    unsubscribe: CALLBACK_TYPE | None = None

    @callback
    def stop_listening() -> None:
        nonlocal unsubscribe
        if unsubscribe is not None:
            unsubscribe()
            unsubscribe = None

    @callback
    def add_when_identified() -> None:
        adv = coordinator.advertisement
        if adv is None:
            return
        stop_listening()
        if (adv.family, adv.type) == (52, 7):
            async_add_entities([PumpModeSelect(coordinator)])

    unsubscribe = coordinator.async_add_listener(add_when_identified)
    entry.async_on_unload(stop_listening)
    add_when_identified()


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
