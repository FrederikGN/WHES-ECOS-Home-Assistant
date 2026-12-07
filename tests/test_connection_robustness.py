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


# --- Row order and clock skew in the metrics feed -------------------------


def _client_answering(rows: list[list]) -> EcosHubClient:
    client = EcosHubClient(
        session=None, host="https://example.invalid", access_key="k", access_secret="s"
    )
    payload = {
        "code": 200,
        "data": {"columns": ["time", "bat_soc", "grid_power"], "rows": rows},
    }
    client._request = AsyncMock(return_value=payload)
    return client


def _ago(minutes: float) -> int:
    return int((time.time() - minutes * 60) * 1000)


async def test_unordered_rows_report_the_newest_sample() -> None:
    """The newest row is not last: its time and values still win."""
    newest = _ago(0.25)
    client = _client_answering(
        [
            [_ago(20), 40, 100],
            [newest, 55, None],
            [_ago(18.5), 41, 200],
        ]
    )

    merged = await client.async_get_latest_metrics(SN, 0, 1, ["bat_soc"])

    assert merged["_sample_time"] == newest
    assert merged["bat_soc"] == 55
    # A gap in the newest row is filled from the next newest, not an older one.
    assert merged["grid_power"] == 200


async def test_future_rows_neither_set_freshness_nor_override_values() -> None:
    """A row stamped hours ahead cannot make stale data look fresh."""
    trusted = _ago(15)
    client = _client_answering(
        [
            [trusted, 41, None],
            [_ago(-6 * 60), 99, 300],
        ]
    )

    merged = await client.async_get_latest_metrics(SN, 0, 1, ["bat_soc"])

    assert merged["_sample_time"] == trusted
    assert merged["bat_soc"] == 41
    # It may still fill a gap the trustworthy rows leave.
    assert merged["grid_power"] == 300


async def test_all_rows_in_the_future_leave_no_sample_time(
    hass: HomeAssistant,
) -> None:
    """With no trustworthy time, freshness falls back to the fetch itself."""
    client = _client_answering([[_ago(-6 * 60), 55, 100]])
    merged = await client.async_get_latest_metrics(SN, 0, 1, ["bat_soc"])
    assert merged["_sample_time"] is None

    mock = _client()
    mock.async_get_latest_metrics.return_value = merged
    coord = _coordinator(hass, mock)
    data = await coord._async_update_data()
    assert data.metrics["bat_soc"] == 55


async def test_a_little_clock_drift_is_tolerated() -> None:
    """Thirty seconds ahead is drift, not a wrong clock."""
    ahead = int((time.time() + 30) * 1000)
    client = _client_answering([[_ago(5), 40, 100], [ahead, 55, 200]])
    merged = await client.async_get_latest_metrics(SN, 0, 1, ["bat_soc"])
    assert merged["_sample_time"] == ahead
    assert merged["bat_soc"] == 55


async def test_debug_line_shows_the_sample_span(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _client_answering([[_ago(20), 40, 100], [_ago(1), 55, 200]])
    with caplog.at_level(logging.DEBUG, logger="custom_components.ecos_hub"):
        await client.async_get_latest_metrics(SN, 0, 1, ["bat_soc"])

    assert "across 2 rows, sampled 20" in caplog.text
    assert SN not in caplog.text
