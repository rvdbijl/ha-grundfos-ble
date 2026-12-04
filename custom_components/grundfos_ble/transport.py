"""Adapt GENIbus reply assembly to notification timing on HA Bluetooth proxies."""

from math import inf
from typing import Any

from bleak.backends.device import BLEDevice

from grundfos_ble import BleTransport as GrundfosTransport
from grundfos_ble.genibus.telegram import MAX_REPLY_LENGTH, FrameAssembler


class BleTransport(GrundfosTransport):
    """Keep reply fragments for the lifetime of their request."""

    def __init__(self, device: BLEDevice, **options: Any) -> None:
        super().__init__(device, **options)
        # The pinned transport has no public assembler hook. BondedLink resets the
        # assembler for each request and enforces its deadline across all fragments.
        self._link._assembler = FrameAssembler(  # noqa: SLF001
            replies_only=True, max_length=MAX_REPLY_LENGTH, chunk_timeout=inf
        )
