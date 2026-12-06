"""Tests for riding out the Open API's slow samples and transient errors.

Nothing here talks to the real cloud or the real battery.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecos_hub.api import (
    EcosHubApiError,
    EcosHubAuthError,
    EcosHubClient,
    EcosHubConnectionError,
    mask_serial,
)
from custom_components.ecos_hub.const import API_PREFIX, DOMAIN, MAX_STALE_DATA
from custom_components.ecos_hub.coordinator import EcosHubCoordinator

SN = "TESTSN000123"
CURRENT = {"chargeModeCode": "1", "minBatteryCapacity": "10"}


def _metrics(age: timedelta) -> dict:
    sample_ms = int((time.time() - age.total_seconds()) * 1000)
    return {"bat_soc": 55, "_sample_time": sample_ms}


def _coordinator(hass: HomeAssistant, client: AsyncMock) -> EcosHubCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SN,
        data={
            "access_key": "k",
            "access_secret": "s",
            "host": "https://example.invalid",
            "device_sn": SN,
        },
    )
    entry.add_to_hass(hass)
    return EcosHubCoordinator(hass, entry, client, SN)


def _client() -> AsyncMock:
    client = AsyncMock()
    client.async_get_device.return_value = {"device_model": "TIA103"}
    client.async_query_config.return_value = dict(CURRENT)
    # A write ends with a refresh, which reads the metrics.
    client.async_get_latest_metrics.return_value = _metrics(timedelta(seconds=20))
    return client


@pytest.fixture(autouse=True)
def _no_retry_pause():
    with patch(
        "custom_components.ecos_hub.coordinator.CONFIG_READ_RETRY_DELAY_SECONDS", 0
    ):
        yield


# --- Stale limit ----------------------------------------------------------


async def test_sample_just_over_ten_minutes_old_is_kept(hass: HomeAssistant) -> None:
    """The ages seen in the field (10:02 to 10:55) no longer drop the entities."""
    client = _client()
    coord = _coordinator(hass, client)
    client.async_get_latest_metrics.return_value = _metrics(
        timedelta(minutes=10, seconds=55)
    )

    data = await coord._async_update_data()
    assert data.metrics["bat_soc"] == 55


async def test_stale_limit_stays_inside_the_lookback_window() -> None:
    """Past the lookback no rows come back, so a longer limit would be moot."""
    from custom_components.ecos_hub.const import METRICS_LOOKBACK

    assert timedelta(minutes=10) < MAX_STALE_DATA < METRICS_LOOKBACK


# --- Retry on the read before a write -------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        EcosHubApiError(4000, "An unknown error occurred"),
        EcosHubApiError(5000, "Internal error"),
        EcosHubConnectionError("HTTP 502"),
    ],
)
async def test_write_survives_one_failed_read(
    hass: HomeAssistant, error: Exception
) -> None:
    """One bad answer before the write is retried, and the write goes through."""
    client = _client()
    coord = _coordinator(hass, client)
    client.async_query_config.side_effect = [error, dict(CURRENT), dict(CURRENT)]

    await coord.async_write_battery_config(minBatteryCapacity=20)

    client.async_set_battery_config.assert_awaited_once()
    sent = client.async_set_battery_config.await_args.kwargs
    # The untouched field still came from the successful read.
    assert sent["chargeModeCode"] == "1"
    assert sent["minBatteryCapacity"] == 20


async def test_write_gives_up_after_two_failed_reads(hass: HomeAssistant) -> None:
    """Retried once, not forever, and nothing is written blind."""
    client = _client()
    coord = _coordinator(hass, client)
    client.async_query_config.side_effect = EcosHubApiError(4000, "unknown")

    with pytest.raises(HomeAssistantError, match="before writing"):
        await coord.async_write_battery_config(minBatteryCapacity=20)

    assert client.async_query_config.await_count == 2
    client.async_set_battery_config.assert_not_called()


async def test_rejected_key_is_not_retried(hass: HomeAssistant) -> None:
    client = _client()
    coord = _coordinator(hass, client)
    client.async_query_config.side_effect = EcosHubAuthError("bad signature")

    with pytest.raises(HomeAssistantError):
        await coord.async_write_battery_config(minBatteryCapacity=20)

    assert client.async_query_config.await_count == 1
    client.async_set_battery_config.assert_not_called()


async def test_schedule_write_survives_one_failed_read(hass: HomeAssistant) -> None:
    client = _client()
    coord = _coordinator(hass, client)
    client.async_query_config.side_effect = [
        EcosHubApiError(5000, "Internal error"),
        {**CURRENT, "segments": []},
        {**CURRENT, "segments": []},
        dict(CURRENT),
    ]

    await coord.async_write_segment(1, {"chargePower": 3000})

    client.async_set_battery_config.assert_awaited_once()


# --- Serial number kept out of the log ------------------------------------


def test_mask_serial() -> None:
    assert mask_serial(SN) == "...0123"
    assert mask_serial("123") == "..."


async def test_coordinator_log_lines_do_not_carry_the_serial(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The coordinator's own error line, the one users paste, has no serial."""
    client = _client()
    coord = _coordinator(hass, client)
    client.async_get_latest_metrics.return_value = _metrics(
        MAX_STALE_DATA + timedelta(minutes=1)
    )

    with caplog.at_level(logging.DEBUG):
        await coord.async_refresh()

    assert not coord.last_update_success
    assert "has not reported" in caplog.text
    assert "...0123" in caplog.text
    assert SN not in caplog.text


async def test_http_error_message_masks_the_serial() -> None:
    """Error messages quote the request path; the serial in it is masked."""
    import aiohttp

    client = EcosHubClient(
        session=None, host="https://example.invalid", access_key="k", access_secret="s"
    )
    response = AsyncMock()
    response.__aenter__.return_value = response
    response.raise_for_status = lambda: (_ for _ in ()).throw(
        aiohttp.ClientResponseError(None, (), status=502)
    )
    session = AsyncMock()
    session.request = lambda *args, **kwargs: response
    client._session = session

    with pytest.raises(EcosHubConnectionError) as caught:
        await client._request("GET", f"{API_PREFIX}/devices/{SN}")

    assert SN not in str(caught.value)
    assert str(caught.value) == f"HTTP 502 from {API_PREFIX}/devices/...0123"


async def test_debug_lines_do_not_carry_the_serial(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = EcosHubClient(
        session=None, host="https://example.invalid", access_key="k", access_secret="s"
    )
    with (
        caplog.at_level(logging.DEBUG, logger="custom_components.ecos_hub"),
        patch.object(client, "_request", AsyncMock(return_value={"code": 200})),
    ):
        await client.async_set_battery_config(SN, minBatteryCapacity=20)
        await client.async_get_latest_metrics(SN, 0, 1, ["bat_soc"])

    assert "Wrote battery config" in caplog.text
    assert SN not in caplog.text
