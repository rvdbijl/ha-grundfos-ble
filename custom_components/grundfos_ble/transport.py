"""Adapt the pinned Grundfos transport to HA Bluetooth proxies."""

from collections.abc import Callable
from math import inf

import ble_bond
from bleak.backends.device import BLEDevice

from grundfos_ble import BleTransport as GrundfosTransport
from grundfos_ble.advertisement import GENI_CHARACTERISTIC_UUID
from grundfos_ble.genibus.telegram import MAX_REPLY_LENGTH, FrameAssembler
from grundfos_ble.transport import DEFAULT_CONNECT_TIMEOUT, DEFAULT_REQUEST_TIMEOUT, POLICY


class _PumpLink(ble_bond.BondedLink):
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
    ) -> None:
        # grundfos-ble 0.5.0 has no public link/assembler injection point.
        self._link = _PumpLink(
            device,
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
