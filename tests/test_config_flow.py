"""Config flow: discovery, pairing (success and every failure), reauth, reconfigure, options."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.grundfos_ble.config_flow import _async_wait_for_button
from custom_components.grundfos_ble.const import (
    CONF_CAPABILITIES,
    CONF_MODEL,
    CONF_PAIRED_SOURCE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    OPT_ADAPTER_SOURCE,
    OPT_SCAN_INTERVAL,
)
from grundfos_ble import ConnectionLost, GrundfosConnectionError, PairingRequired, RequestTimeout

from .conftest import (
    OTHER_SOURCE,
    PROXY_SOURCE,
    PUMP_ADDRESS,
    PUMP_NAME,
    SERVICE_DATA_ALPHA_HWR,
    SERVICE_DATA_BUTTON,
    SERVICE_DATA_IDLE,
    SERVICE_DATA_OTHER_PUMP,
    FakeProxyScanner,
    registered_proxy,
    service_info,
)


async def _start_bluetooth_flow(hass: HomeAssistant) -> dict[str, Any]:
    """Use the flow the Bluetooth integration started from the advert, or start one."""
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=service_info()
    )
    if result["type"] is FlowResultType.ABORT and result["reason"] == "already_in_progress":
        # The Bluetooth integration's own discovery flow got there first (it may start late).
        await hass.async_block_till_done()
        (started,) = [
            f for f in hass.config_entries.flow.async_progress() if f["handler"] == DOMAIN
        ]
        result = await hass.config_entries.flow.async_configure(started["flow_id"])
    assert result["type"] is FlowResultType.FORM, result
    assert result["step_id"] == "bluetooth_confirm"
    return result


async def _run_pairing(
    hass: HomeAssistant, flow_id: str, adapter: str | None = None
) -> dict[str, Any]:
    """Submit the confirm form, let the progress task finish, and continue."""
    result = await hass.config_entries.flow.async_configure(
        flow_id, {OPT_ADAPTER_SOURCE: adapter} if adapter else {}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["step_id"] == "pair"
    assert result["progress_action"] == "pair"
    await hass.async_block_till_done()
    return await hass.config_entries.flow.async_configure(flow_id)


async def test_bluetooth_discovery_pairs_and_creates_entry(
    hass: HomeAssistant,
    proxy: FakeProxyScanner,
    mock_pairing: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    proxy.inject()
    result = await _start_bluetooth_flow(hass)
    assert result["errors"] == {}
    assert (
        PROXY_SOURCE in result["description_placeholders"]["connectable"]
        or "esphome-proxy" in (result["description_placeholders"]["connectable"])
    )

    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == PUMP_NAME
    assert result["data"][CONF_ADDRESS] == PUMP_ADDRESS
    assert result["data"][CONF_MODEL] == "ALPHA2 GO XX-75"
    assert result["data"][CONF_CAPABILITIES] == ["alarms", "operation", "warnings"]
    assert result["data"][CONF_PAIRED_SOURCE] == PROXY_SOURCE
    assert result["result"].unique_id == PUMP_ADDRESS
    paired = next(r.getMessage() for r in caplog.records if "Paired with" in r.getMessage())
    assert paired.startswith("Paired with **:**:**:**:12:34 via **:**:**:**:AA:01 in")
    mock_pairing["transport"].connect.assert_awaited_once()
    mock_pairing["transport"].disconnect.assert_awaited_once()


async def test_a_working_bond_is_never_removed(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    """An adapter's bond is kept unless the pump refuses it inside the button window (C4)."""
    proxy.inject()
    result = await _start_bluetooth_flow(hass)
    with patch(
        "custom_components.grundfos_ble.config_flow.remove_bluez_bond", AsyncMock()
    ) as remove:
        result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    remove.assert_not_awaited()


async def test_reconfigure_only_saves_the_confirmed_adapter(
    hass: HomeAssistant,
    proxy: FakeProxyScanner,
    config_entry: MockConfigEntry,
    mock_pairing: dict[str, Any],
) -> None:
    config_entry.add_to_hass(hass)
    old_data = dict(config_entry.data)
    proxy.inject(rssi=-22)
    with registered_proxy(hass, OTHER_SOURCE, "selected pump proxy") as selected:
        selected.inject(rssi=-78)
        result = await config_entry.start_reconfigure_flow(hass)
        result = await _run_pairing(hass, result["flow_id"], OTHER_SOURCE)
        assert result["errors"] == {"base": "adapter_unverified"}
        assert config_entry.data == old_data
        assert OPT_ADAPTER_SOURCE not in config_entry.options
        mock_pairing["transport"].last_source = OTHER_SOURCE
        result = await _run_pairing(hass, result["flow_id"])
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.options[OPT_ADAPTER_SOURCE] == OTHER_SOURCE
    assert config_entry.data[CONF_PAIRED_SOURCE] == OTHER_SOURCE
    for call in mock_pairing["build_transport"].call_args_list:
        assert call.args[0].details["source"] == OTHER_SOURCE
        assert call.kwargs["adapter_source"] == OTHER_SOURCE


async def test_set_adapter_before_pairing_a_powered_off_pump(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_pairing: dict[str, Any]
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    with registered_proxy(hass, OTHER_SOURCE, "new pump proxy"):
        result = await hass.config_entries.options.async_init(config_entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {OPT_ADAPTER_SOURCE: OTHER_SOURCE, OPT_SCAN_INTERVAL: 120}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        assert config_entry.runtime_data.adapter_source == OTHER_SOURCE
        assert config_entry.runtime_data.scan_interval == 120
    assert config_entry.data[CONF_PAIRED_SOURCE] == PROXY_SOURCE
    result = await config_entry.start_reauth_flow(hass)
    assert result["errors"] == {"base": "adapter_unavailable"}
    mock_pairing["transport"].connect.assert_not_awaited()


async def test_button_presses_only_count_on_selected_adapter(
    hass: HomeAssistant, proxy: FakeProxyScanner
) -> None:
    proxy.inject(service_data=SERVICE_DATA_BUTTON, rssi=-22)
    with registered_proxy(hass, OTHER_SOURCE, "selected pump proxy") as selected:
        selected.inject(rssi=-78)
        listener = hass.async_create_task(
            _async_wait_for_button(hass, PUMP_ADDRESS, 0, hass.loop.time() + 2, OTHER_SOURCE)
        )
        await asyncio.sleep(0)
        proxy.inject(service_data=SERVICE_DATA_BUTTON, rssi=-22)
        await asyncio.sleep(0)
        assert not listener.done()
        selected.inject(service_data=SERVICE_DATA_BUTTON, rssi=-78)
        assert (await listener).source == OTHER_SOURCE
        # The selected scanner's own cache keeps the timestamp if the button preceded the listener.
        cached = await _async_wait_for_button(
            hass, PUMP_ADDRESS, 0, hass.loop.time() + 2, OTHER_SOURCE
        )
        assert cached.time == listener.result().time


async def test_a_stale_local_bond_is_removed_inside_the_window_and_pairing_retried(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    result = await _start_bluetooth_flow(hass)
    proxy.inject(service_data=SERVICE_DATA_BUTTON)  # the window is open
    mock_pairing["transport"].connect.side_effect = [PairingRequired("refused"), None]
    with patch(
        "custom_components.grundfos_ble.config_flow.remove_bluez_bond",
        AsyncMock(return_value=True),
    ) as remove:
        result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (call,) = remove.await_args_list
    assert call.args[0].address == PUMP_ADDRESS
    assert mock_pairing["transport"].connect.await_count == 2


async def test_no_bond_is_removed_once_the_window_has_closed(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    result = await _start_bluetooth_flow(hass)
    mock_pairing["transport"].connect.side_effect = PairingRequired("refused")
    with patch(
        "custom_components.grundfos_ble.config_flow.remove_bluez_bond", AsyncMock()
    ) as remove:
        result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "window_missed"}
    remove.assert_not_awaited()


async def test_stale_bond_recovery_only_touches_the_selected_adapter(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject(service_data=SERVICE_DATA_BUTTON, rssi=-22)
    with registered_proxy(hass, OTHER_SOURCE, "pump proxy") as selected:
        selected.inject(service_data=SERVICE_DATA_BUTTON, rssi=-78)
        mock_pairing["transport"].last_source = OTHER_SOURCE
        mock_pairing["transport"].connect.side_effect = [PairingRequired("refused"), None]
        result = await _start_bluetooth_flow(hass)
        with patch(
            "custom_components.grundfos_ble.config_flow.remove_bluez_bond", return_value=True
        ) as remove:
            result = await _run_pairing(hass, result["flow_id"], OTHER_SOURCE)
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["result"].options[OPT_ADAPTER_SOURCE] == OTHER_SOURCE
        remove.assert_awaited_once()
        assert remove.await_args.args[0].details["source"] == OTHER_SOURCE


async def test_duplicate_is_refused(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=service_info()
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_alpha_hwr_advert_is_offered(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_BLUETOOTH},
        data=service_info(SERVICE_DATA_ALPHA_HWR),
    )
    assert result["type"] is FlowResultType.FORM, result
    assert result["step_id"] == "bluetooth_confirm"


async def test_unsupported_and_malformed_adverts_abort(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_BLUETOOTH},
        data=service_info(SERVICE_DATA_OTHER_PUMP),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unsupported_model"
    assert result["description_placeholders"] == {"family": "57", "type": "7"}

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=service_info(b"\x01\x02")
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"


async def test_no_connectable_proxy_blocks_confirm_until_one_appears(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    with patch("custom_components.grundfos_ble.config_flow._connectable_scanners", return_value=[]):
        result = await _start_bluetooth_flow(hass)
        assert result["errors"] == {"base": "no_connectable_proxy"}
        assert result["description_placeholders"]["connectable"] == "none"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["step_id"] == "bluetooth_confirm"
        assert result["errors"] == {"base": "no_connectable_proxy"}
    proxy.inject()
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (PairingRequired("refused", 82), "window_missed"),
        (GrundfosConnectionError("no slot"), "cannot_connect"),
        (TimeoutError(), "cannot_connect"),
    ],
)
async def test_pairing_failures_then_recovery(
    hass: HomeAssistant,
    proxy: FakeProxyScanner,
    mock_pairing: dict[str, Any],
    failure: Exception,
    error: str,
) -> None:
    proxy.inject()
    mock_pairing["transport"].connect.side_effect = failure
    result = await _start_bluetooth_flow(hass)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pair_failed"
    assert result["errors"] == {"base": error}
    assert result["description_placeholders"]["source"] == PROXY_SOURCE

    # Retry succeeds.
    mock_pairing["transport"].connect.side_effect = None
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_button_timeout_then_recovery(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    mock_pairing["wait_for_button"].side_effect = TimeoutError
    result = await _start_bluetooth_flow(hass)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "button_timeout"}
    mock_pairing["wait_for_button"].side_effect = None
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_proxy_vanishes_before_connect(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    result = await _start_bluetooth_flow(hass)

    async def _forget_device(*_args: Any, **_kwargs: Any) -> Any:
        # The button advert arrives, but by then no connectable path exists.
        from homeassistant.components import bluetooth

        from custom_components.grundfos_ble import config_flow

        config_flow.bluetooth = bluetooth  # keep module intact
        proxy.clear_all_devices() if hasattr(proxy, "clear_all_devices") else None
        return service_info()

    mock_pairing["wait_for_button"].side_effect = _forget_device
    # Make the connectable lookup fail regardless of scanner internals.
    from unittest.mock import patch

    with patch(
        "custom_components.grundfos_ble.config_flow.bluetooth.async_ble_device_from_address",
        return_value=None,
    ):
        result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_connectable_proxy"}


async def test_pump_identity_without_profile(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    mock_pairing["identity"].profile = None
    mock_pairing["identity"].family, mock_pairing["identity"].type = 57, 1
    result = await _start_bluetooth_flow(hass)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unsupported_model"}
    assert result["description_placeholders"]["family"] == "57"


async def test_user_flow_lists_discovered_pumps(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    proxy.inject("AA:BB:CC:DD:EE:FF", name="SCALA1", service_data=SERVICE_DATA_OTHER_PUMP)
    await hass.async_block_till_done()
    # Discovery already opened a flow for the pump; the user flow must still offer it.
    for flow in hass.config_entries.flow.async_progress():
        if flow["handler"] == DOMAIN:
            hass.config_entries.flow.async_abort(flow["flow_id"])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    options = result["data_schema"].schema[CONF_ADDRESS].container
    assert list(options) == [PUMP_ADDRESS, "AA:BB:CC:DD:EE:FF"]
    assert "not supported yet (family 57, type 7)" in options["AA:BB:CC:DD:EE:FF"]
    assert "not supported" not in options[PUMP_ADDRESS]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ADDRESS: PUMP_ADDRESS}
    )
    assert result["step_id"] == "bluetooth_confirm"
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_user_flow_without_pumps_aborts(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_user_flow_skips_configured_pumps(
    hass: HomeAssistant, config_entry: MockConfigEntry, proxy: FakeProxyScanner
) -> None:
    config_entry.add_to_hass(hass)
    proxy.inject()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_reauth_flow(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    proxy: FakeProxyScanner,
    mock_pairing: dict[str, Any],
) -> None:
    config_entry.add_to_hass(hass)
    # Out of range first.
    result = await config_entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "no_longer_in_range"}

    # Submitting while out of range changes nothing; once in range the same submit proceeds.
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "no_longer_in_range"}
    proxy.inject()
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    # Kept from before (autonight got no answer this time), merged with what answered (D3).
    assert config_entry.data[CONF_CAPABILITIES] == ["alarms", "autonight", "operation", "warnings"]


async def test_reconfigure_flow(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    proxy: FakeProxyScanner,
    mock_pairing: dict[str, Any],
) -> None:
    config_entry.add_to_hass(hass)
    proxy.inject()
    result = await config_entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {}
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"


async def test_reauth_without_connectable_proxy(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    from homeassistant.components import bluetooth

    config_entry.add_to_hass(hass)
    # Heard by the local (non-connectable in this test) adapter only.
    bluetooth.async_get_advertisement_callback(hass)(
        service_info(connectable=False, source="local")
    )
    result = await config_entry.start_reauth_flow(hass)
    assert result["errors"] == {"base": "no_connectable_proxy"}


async def test_options_flow(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {OPT_SCAN_INTERVAL: 120}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {OPT_SCAN_INTERVAL: 120}
    assert DEFAULT_SCAN_INTERVAL == 60


async def test_pair_task_is_single_and_disconnects_on_failure(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    mock_pairing["pump"].read_identity = AsyncMock(side_effect=GrundfosConnectionError("lost"))
    result = await _start_bluetooth_flow(hass)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "cannot_connect"}
    mock_pairing["transport"].disconnect.assert_awaited()


async def test_real_button_wait(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    """Run the wait-for-button step for real: the flow continues on a fresh button advert."""
    import asyncio

    from custom_components.grundfos_ble import config_flow

    proxy.inject()
    result = await _start_bluetooth_flow(hass)
    with patch.object(config_flow, "_async_wait_for_button", _async_wait_for_button):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await asyncio.sleep(0)
        proxy.inject(service_data=SERVICE_DATA_BUTTON, rssi=-61)
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_retries_after_an_early_connection_timeout_in_the_same_flow(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    mock_pairing["transport"].connect.side_effect = [TimeoutError(), None]
    mock_pairing["wait_for_button"].side_effect = [
        service_info(SERVICE_DATA_BUTTON),
        service_info(SERVICE_DATA_BUTTON),
    ]
    result = await _start_bluetooth_flow(hass)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    first, second = mock_pairing["wait_for_button"].await_args_list
    assert second.args[2] > first.args[2]
    assert second.args[3] == first.args[3]
    assert mock_pairing["transport"].disconnect.await_count == 2


async def test_wait_accepts_a_new_identical_advert_but_not_its_cached_predecessor(
    hass: HomeAssistant,
    proxy: FakeProxyScanner,
) -> None:
    import asyncio
    import time

    proxy.inject(service_data=SERVICE_DATA_BUTTON)
    after = time.monotonic()
    task = hass.async_create_task(
        _async_wait_for_button(hass, PUMP_ADDRESS, after, hass.loop.time() + 2)
    )
    await asyncio.sleep(0)
    assert not task.done()
    proxy.inject(service_data=SERVICE_DATA_BUTTON)
    assert (await task).time > after


def test_fresh_button_press_filter() -> None:
    import time

    from custom_components.grundfos_ble.config_flow import _fresh_button_press

    assert _fresh_button_press(service_info(SERVICE_DATA_BUTTON))
    assert not _fresh_button_press(service_info(SERVICE_DATA_IDLE))
    assert not _fresh_button_press(service_info(SERVICE_DATA_BUTTON, time=time.monotonic() - 30))
    assert not _fresh_button_press(service_info(b"\x00"))


def test_likely_path_without_scanners(hass: HomeAssistant) -> None:
    from custom_components.grundfos_ble.config_flow import _likely_path

    assert _likely_path(hass, "00:11:22:33:44:55") is None


async def test_unexpected_error_reports_and_recovers(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    mock_pairing["transport"].connect.side_effect = RuntimeError("boom")
    result = await _start_bluetooth_flow(hass)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "unknown"}
    mock_pairing["transport"].connect.side_effect = None
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_silence_after_pairing_is_not_a_missed_window(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    """Once the link is encrypted, silence is the pump, not the button (D4)."""
    proxy.inject()
    mock_pairing["pump"].read_identity = AsyncMock(side_effect=RequestTimeout("silent"))
    result = await _start_bluetooth_flow(hass)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "cannot_connect"}
    assert mock_pairing["transport"].connect.await_count == 2  # one more try on a fresh link


async def test_silence_after_pairing_recovers_on_a_fresh_link(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    identity = mock_pairing["identity"]
    mock_pairing["pump"].read_identity = AsyncMock(side_effect=[RequestTimeout("silent"), identity])
    result = await _start_bluetooth_flow(hass)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_a_lost_link_before_encryption_is_a_missed_window(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    mock_pairing["transport"].connect.side_effect = ConnectionLost("dropped")
    result = await _start_bluetooth_flow(hass)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "window_missed"}


async def test_unsupported_identity_recovers_on_retry(
    hass: HomeAssistant, proxy: FakeProxyScanner, mock_pairing: dict[str, Any]
) -> None:
    proxy.inject()
    profile = mock_pairing["identity"].profile
    mock_pairing["identity"].profile = None
    result = await _start_bluetooth_flow(hass)
    result = await _run_pairing(hass, result["flow_id"])
    assert result["errors"] == {"base": "unsupported_model"}
    mock_pairing["identity"].profile = profile
    result = await _run_pairing(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_reauth_on_a_loaded_entry_pauses_polling_while_pairing(
    hass: HomeAssistant,
    config_entry_basic: MockConfigEntry,
    proxy: FakeProxyScanner,
    mock_pairing: dict[str, Any],
    replay_transport_factory: Any,
) -> None:
    config_entry_basic.add_to_hass(hass)
    with patch(
        "custom_components.grundfos_ble.coordinator.BleTransport",
        side_effect=replay_transport_factory,
    ):
        assert await hass.config_entries.async_setup(config_entry_basic.entry_id)
        await hass.async_block_till_done()
        proxy.inject()
        await hass.async_block_till_done()
        coordinator = config_entry_basic.runtime_data
        seen: list[bool] = []

        async def wait(*_args: Any, **_kwargs: Any) -> Any:
            seen.append(coordinator._paused)
            return service_info()

        mock_pairing["wait_for_button"].side_effect = wait
        result = await config_entry_basic.start_reauth_flow(hass)
        result = await _run_pairing(hass, result["flow_id"])
    assert result["reason"] == "reauth_successful"
    assert seen == [True]
    assert coordinator._paused is False
