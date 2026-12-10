"""Behavioral coverage for the native Data Points tool boundary."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import probatio
import pytest
from homeassistant.exceptions import Unauthorized

from custom_components.hass_datapoints import llm_tools
from custom_components.hass_datapoints.const import DOMAIN, KEY_STORE
from custom_components.hass_datapoints.llm import async_get_tools
from tests.conftest import make_inline_runner

START = "2026-01-01T00:00:00+00:00"
END = "2026-01-01T03:00:00+00:00"
T0 = 1767225600000
HOUR = 3600000


@pytest.fixture
async def hass():
    instance = MagicMock()
    instance.data = {
        DOMAIN: {
            KEY_STORE: MagicMock(),
            "runner": make_inline_runner(),
        }
    }
    instance.loop = asyncio.get_running_loop()
    instance.auth.async_get_user = AsyncMock(
        return_value=SimpleNamespace(is_admin=True)
    )
    instance.states.get.return_value = None
    return instance


async def call(hass, name, arguments):
    tool = next(t for t in llm_tools.create_tools() if t.name == f"{DOMAIN}__{name}")
    return (
        await tool.async_call(
            hass,
            SimpleNamespace(tool_args=arguments),
            SimpleNamespace(context=SimpleNamespace(user_id="test-user")),
        )
    ).data


class DescribeDiscovery:
    async def test_GIVEN_loaded_integration_WHEN_HA_discovers_tools_THEN_only_admin_set_has_serializable_tools(
        self, hass, monkeypatch
    ):
        import sys

        monkeypatch.setitem(
            sys.modules,
            "homeassistant.components.llm",
            SimpleNamespace(LLMTools=SimpleNamespace),
        )
        assert async_get_tools(hass, None, "assist") is None
        tools = async_get_tools(hass, None, "homeassistant").tools
        assert {tool.name for tool in tools} == {
            f"{DOMAIN}__{name}"
            for name in (
                "list_events",
                "list_monitors",
                "get_monitor_anomalies",
                "analyze_chart",
                "aggregate_entity",
                "find_usage_bumps",
                "record",
            )
        }
        for tool in tools:
            assert probatio.to_openapi(tool.parameters)["type"] == "object"
            assert tool.annotations.read_only == (tool.name != f"{DOMAIN}__record")
        hass.data.clear()
        assert async_get_tools(hass, None, "homeassistant") is None

    async def test_GIVEN_non_admin_WHEN_reading_annotations_THEN_access_is_denied(
        self, hass
    ):
        hass.auth.async_get_user.return_value.is_admin = False
        store = hass.data[DOMAIN][KEY_STORE]
        with pytest.raises(Unauthorized):
            await call(hass, "list_events", {})
        store.async_get_events.assert_not_called()


class DescribeChartAnalysis:
    async def test_GIVEN_numeric_history_and_a_prior_window_WHEN_analyzed_THEN_returns_chart_values_and_paging(
        self, hass, monkeypatch
    ):
        async def fetch(_hass, entity_id, start, end):
            if start == START:
                times, values = [T0, T0 + HOUR, T0 + 2 * HOUR], [2, 6, 10]
            else:
                times, values = [T0 - 24 * HOUR, T0 - 22 * HOUR], [1, 5]
            return {
                "samples": [
                    {"time": t, "value": v} for t, v in zip(times, values, strict=True)
                ],
                "statistics": [],
            }

        monkeypatch.setattr(llm_tools, "async_fetch_analysis_data", fetch)
        result = await call(
            hass,
            "analyze_chart",
            {
                "start_time": START,
                "end_time": END,
                "limit": 2,
                "series": [
                    {
                        "entity_id": "sensor.temperature",
                        "trend_methods": [
                            "rolling_average",
                            "linear_trend",
                            "ema",
                            "polynomial_trend",
                            "lowess",
                        ],
                        "trend_window": "1h",
                        "rate_window": "point_to_point",
                        "threshold_value": 4,
                        "comparison": {
                            "entity_id": "sensor.temperature",
                            "start_time": "2025-12-31T00:00:00+00:00",
                            "end_time": "2025-12-31T03:00:00+00:00",
                        },
                    }
                ],
            },
        )
        row = result["series"][0]
        assert row["summary"] == {"min": 2, "max": 10, "mean": 6}
        assert row["points"]["next_offset"] == 2
        assert len(row["trends"]) == 5
        assert row["trends"]["rolling_average"]["items"] == [[T0, 2], [T0 + HOUR, 4]]
        assert row["rate_of_change"]["items"] == [[T0 + HOUR, 4], [T0 + 2 * HOUR, 4]]
        assert row["delta"]["items"] == [[T0, 1], [T0 + HOUR, 3]]
        assert row["threshold_spans"]["items"] == [
            {"start": T0 + HOUR / 2, "end": T0 + 2 * HOUR}
        ]

    async def test_GIVEN_binary_history_with_unknown_time_WHEN_aggregated_THEN_percent_uses_known_time(
        self, hass, monkeypatch
    ):
        monkeypatch.setattr(
            llm_tools,
            "async_fetch_analysis_data",
            AsyncMock(
                return_value={
                    "samples": [
                        {"time": T0, "state": "on"},
                        {"time": T0 + HOUR / 4, "state": "unavailable"},
                        {"time": T0 + HOUR / 2, "state": "off"},
                    ]
                }
            ),
        )
        result = await call(
            hass,
            "aggregate_entity",
            {
                "entity_id": "binary_sensor.door",
                "operation": "state_percentage",
                "interval": "hour",
                "time_zone": "UTC",
                "start_time": START,
                "end_time": END,
                "states": ["on"],
            },
        )
        first = result["points"]["items"][0]
        assert first["value"] == pytest.approx(100 / 3)
        assert first["incomplete"] is True
        assert first["knownDuration"] == 2700000


class DescribeFindUsageBumps:
    async def test_GIVEN_meter_steps_WHEN_asked_around_a_time_THEN_returns_local_range_and_amount(
        self, hass, monkeypatch
    ):
        minute = 60000
        readings = [(0, 100), (20, 100), (21, 102), (27, 110), (32, 118), (90, 118)]

        async def fetch(_hass, entity_id, start, end, statistics=True):
            return {
                "samples": [{"time": T0 + m * minute, "value": v} for m, v in readings],
                "statistics": [],
            }

        monkeypatch.setattr(llm_tools, "async_fetch_analysis_data", fetch)
        hass.config.time_zone = "Europe/Berlin"
        hass.states.get.return_value = SimpleNamespace(
            attributes={
                "state_class": "total_increasing",
                "device_class": "water",
                "unit_of_measurement": "L",
            }
        )
        result = await call(
            hass,
            "find_usage_bumps",
            {
                "entity_id": "sensor.water_meter",
                "start_time": START,
                "end_time": END,
                "around_time": "2026-01-01T00:25:00+00:00",
            },
        )
        assert result["mode"] == "counter"
        (bump,) = result["bumps"]
        assert bump["start"] == "2026-01-01T01:20:00+01:00"
        assert bump["end"] == "2026-01-01T01:32:00+01:00"
        assert bump["amount"] == 18
        assert bump["amount_unit"] == "L"

    async def test_GIVEN_power_reading_before_an_outage_WHEN_scanned_THEN_bump_ends_at_outage(
        self, hass, monkeypatch
    ):
        minute = 60000
        samples = [
            {"time": T0, "value": 0, "state": "0"},
            {"time": T0 + 10 * minute, "value": 0, "state": "0"},
            {"time": T0 + 20 * minute, "value": 2000, "state": "2000"},
            {"time": T0 + 25 * minute, "state": "unavailable"},
            {"time": T0 + 170 * minute, "value": 0, "state": "0"},
        ]

        async def fetch(_hass, entity_id, start, end, statistics=True):
            return {"samples": samples, "statistics": []}

        monkeypatch.setattr(llm_tools, "async_fetch_analysis_data", fetch)
        hass.config.time_zone = "UTC"
        hass.states.get.return_value = SimpleNamespace(
            attributes={"state_class": "measurement", "unit_of_measurement": "W"}
        )
        result = await call(
            hass,
            "find_usage_bumps",
            {"entity_id": "sensor.power", "start_time": START, "end_time": END},
        )
        (bump,) = result["bumps"]
        assert bump["duration_minutes"] == 5
        assert result["samples"] == 4

    async def test_GIVEN_more_than_5000_readings_WHEN_scanned_THEN_it_is_refused(
        self, hass, monkeypatch
    ):
        samples = [{"time": T0 + i * 1000, "value": i} for i in range(5001)]

        async def fetch(_hass, entity_id, start, end, statistics=True):
            return {"samples": samples, "statistics": []}

        monkeypatch.setattr(llm_tools, "async_fetch_analysis_data", fetch)
        hass.config.time_zone = "UTC"
        with pytest.raises(ValueError, match="5000"):
            await llm_tools._find_bumps(
                hass,
                {
                    "entity_id": "sensor.meter",
                    "start_time": START,
                    "end_time": END,
                    "gap_minutes": 10,
                    "limit": 10,
                },
                SimpleNamespace(context=None),
            )

    async def test_GIVEN_readings_WHEN_scanned_THEN_work_runs_as_a_runner_job(
        self, hass, monkeypatch
    ):
        async def fetch(_hass, entity_id, start, end, statistics=True):
            return {"samples": [{"time": T0, "value": 1}], "statistics": []}

        monkeypatch.setattr(llm_tools, "async_fetch_analysis_data", fetch)
        hass.config.time_zone = "UTC"
        runner = hass.data[DOMAIN]["runner"]
        submit = runner.submit
        runner.submit = AsyncMock(side_effect=submit)
        await call(
            hass,
            "find_usage_bumps",
            {"entity_id": "sensor.meter", "start_time": START, "end_time": END},
        )
        runner.submit.assert_awaited_once()

    async def test_GIVEN_no_time_range_WHEN_scanned_THEN_recent_window_is_used_and_latest_bump_comes_first(
        self, hass, monkeypatch
    ):
        minute = 60000
        now = datetime.fromtimestamp((T0 + 180 * minute) / 1000, UTC)
        seen = {}
        readings = [(30, 100), (32, 104), (34, 108), (36, 112), (160, 112), (162, 113)]

        async def fetch(_hass, entity_id, start, end, statistics=True):
            seen.update(start=start, end=end)
            return {
                "samples": [{"time": T0 + m * minute, "value": v} for m, v in readings],
                "statistics": [],
            }

        monkeypatch.setattr(llm_tools, "async_fetch_analysis_data", fetch)
        monkeypatch.setattr(llm_tools, "_now", lambda: now)
        hass.config.time_zone = "UTC"
        hass.states.get.return_value = SimpleNamespace(
            attributes={"state_class": "total_increasing", "unit_of_measurement": "L"}
        )
        result = await call(
            hass, "find_usage_bumps", {"entity_id": "sensor.water_meter"}
        )
        assert datetime.fromisoformat(seen["end"]) == now
        assert datetime.fromisoformat(seen["start"]) == now - timedelta(hours=3)
        assert [b["amount"] for b in result["bumps"]] == [1, 12]


class DescribeRecordRange:
    async def test_GIVEN_range_and_tags_WHEN_recorded_THEN_service_receives_them(
        self, hass
    ):
        hass.services.async_call = AsyncMock()
        args = {
            "message": "Dishwasher",
            "entity_ids": ["sensor.water_meter"],
            "date": "2026-01-15T14:00:00+01:00",
            "end_date": "2026-01-15T14:45:00+01:00",
            "tags": ["dishwasher"],
        }
        result = await call(hass, "record", args)
        assert result == {"recorded": True}
        sent = hass.services.async_call.call_args.args[2]
        assert sent["end_date"] == "2026-01-15T14:45:00+01:00"
        assert sent["tags"] == ["dishwasher"]

    async def test_GIVEN_end_without_timezone_WHEN_recorded_THEN_it_is_rejected(
        self, hass
    ):
        hass.services.async_call = AsyncMock()
        with pytest.raises(ValueError, match="timezone"):
            await llm_tools._record(
                hass,
                {"message": "Dishwasher", "end_date": "2026-01-15T14:45:00"},
                SimpleNamespace(context=None),
            )
        hass.services.async_call.assert_not_called()
