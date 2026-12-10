"""Discoverable Data Points tools for Home Assistant's administrative LLM API."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, KEY_STORE

if TYPE_CHECKING:
    from homeassistant.components.llm import LLMTools
    from homeassistant.helpers.llm import LLMContext


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Contribute only to the HA 2026.11+ administrator tool set.

    Lazy imports keep the optional platform inert on older HA releases, which
    do not request the homeassistant API, and avoid exposing unrestricted data
    through Assist's exposed-entity boundary.
    """
    if api_id != "homeassistant" or KEY_STORE not in hass.data.get(DOMAIN, {}):
        return None
    from homeassistant.components.llm import LLMTools  # noqa: PLC0415

    from .llm_tools import create_tools  # noqa: PLC0415

    return LLMTools(
        tools=create_tools(),
        prompt=(
            "Use hass_datapoints tools for chart history analysis, trends, rate, "
            "comparison deltas, thresholds, anomalies, calendar aggregates and annotations. "
            "analyze_chart accepts per-entity settings and explicit comparison windows; "
            "aggregate_entity handles measurement, binary state, event and meter data. "
            "Use the user's AI query brief for the current chart context; these tools "
            "cannot see a browser's selected range. Times must include a timezone. "
            "Results include pagination and scan timestamps; missing data is not zero. "
            "record creates an annotation only when the user requests it. "
            "To label past usage the user describes (for example 'the water use just "
            "now was the dishwasher'), find the entity the user means from the "
            "available entities (a meter, energy, water or power sensor), call "
            "find_usage_bumps for it (omit start_time/end_time for 'just now' or "
            "'recently'; pass around_time for a time the user names), and take the "
            "first bump. When the user has said what it was, call record with the "
            "bump start as date, its end as end_date, the user's label as message "
            "and as a tag, and the entity_id, then tell the user the time span and "
            "amount. Ask first only when no bump or several equally likely bumps "
            "were found."
        ),
    )
