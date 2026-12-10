"""Tests for custom_components.hass_datapoints.store."""

from __future__ import annotations

from zoneinfo import ZoneInfo

import pytest

from custom_components.hass_datapoints.store import _overlap_where, localize_naive

# ---------------------------------------------------------------------------
# async_load
# ---------------------------------------------------------------------------


class DescribeAsyncLoad:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_no_persisted_data_WHEN_loaded_THEN_initialises_with_empty_events(
        self,
    ):
        self.store._store.async_load.return_value = None
        await self.store.async_load()
        assert await self.store.async_get_events() == []
        assert "monitors" in self.store._data

    async def test_GIVEN_existing_persisted_events_WHEN_loaded_THEN_data_contains_those_events(
        self,
    ):
        existing = {
            "id": "abc",
            "timestamp": "2024-01-01T00:00:00+00:00",
            "message": "hello",
            "annotation": "hello",
            "entity_ids": ["sensor.a"],
            "device_ids": [],
            "area_ids": [],
            "label_ids": [],
            "icon": "mdi:bookmark",
            "color": "#03a9f4",
            "dev": False,
            "automation_id": None,
        }
        self.store._store.async_load.return_value = {"events": [existing]}
        await self.store.async_load()
        events = await self.store.async_get_events()
        assert len(events) == 1
        assert events[0]["id"] == "abc"

    async def test_GIVEN_legacy_event_with_singular_entity_id_WHEN_loaded_THEN_migrates_to_entity_ids_list(
        self,
    ):
        old_event = {
            "id": "x",
            "timestamp": "2024-01-01T00:00:00",
            "entity_id": "sensor.old",
        }
        self.store._store.async_load.return_value = {"events": [old_event]}
        await self.store.async_load()
        events = await self.store.async_get_events()
        assert len(events) == 1
        assert events[0]["entity_ids"] == ["sensor.old"]
        assert "entity_id" not in events[0]

    async def test_GIVEN_event_missing_dev_flag_WHEN_loaded_THEN_dev_defaults_to_false(
        self,
    ):
        event = {"id": "y", "timestamp": "2024-01-01T00:00:00", "entity_ids": []}
        self.store._store.async_load.return_value = {"events": [event]}
        await self.store.async_load()
        assert (await self.store.async_get_events())[0]["dev"] is False

    async def test_GIVEN_event_missing_automation_id_WHEN_loaded_THEN_automation_id_defaults_to_none(
        self,
    ):
        event = {"id": "z", "timestamp": "2024-01-01T00:00:00", "entity_ids": []}
        self.store._store.async_load.return_value = {"events": [event]}
        await self.store.async_load()
        assert (await self.store.async_get_events())[0]["automation_id"] is None

    async def test_GIVEN_event_missing_target_id_fields_WHEN_loaded_THEN_all_default_to_empty_lists(
        self,
    ):
        event = {"id": "w", "timestamp": "2024-01-01T00:00:00", "entity_ids": []}
        self.store._store.async_load.return_value = {"events": [event]}
        await self.store.async_load()
        ev = (await self.store.async_get_events())[0]
        assert ev["device_ids"] == []
        assert ev["area_ids"] == []
        assert ev["label_ids"] == []


# ---------------------------------------------------------------------------
# async_record
# ---------------------------------------------------------------------------


class DescribeAsyncRecord:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_message_and_entity_ids_WHEN_recorded_THEN_returns_event_with_correct_fields(
        self,
    ):
        event = await self.store.async_record("Test event", entity_ids=["sensor.a"])
        assert event["message"] == "Test event"
        assert event["entity_ids"] == ["sensor.a"]
        assert event["icon"] == "mdi:bookmark"
        assert event["color"] == "#03a9f4"
        assert event["dev"] is False

    async def test_GIVEN_two_records_WHEN_created_THEN_each_gets_a_unique_id(self):
        ev1 = await self.store.async_record("first")
        ev2 = await self.store.async_record("second")
        assert ev1["id"] != ev2["id"]

    async def test_GIVEN_no_explicit_annotation_WHEN_recorded_THEN_annotation_defaults_to_message(
        self,
    ):
        event = await self.store.async_record("my message")
        assert event["annotation"] == "my message"

    async def test_GIVEN_explicit_annotation_WHEN_recorded_THEN_annotation_is_used(
        self,
    ):
        event = await self.store.async_record("msg", annotation="custom note")
        assert event["annotation"] == "custom note"

    async def test_GIVEN_iso_date_string_WHEN_recorded_THEN_timestamp_contains_that_date(
        self,
    ):
        event = await self.store.async_record("dated", date="2024-06-15T10:30:00")
        assert "2024-06-15" in event["timestamp"]

    async def test_GIVEN_naive_date_string_WHEN_recorded_THEN_utc_offset_is_added(self):
        event = await self.store.async_record("naive date", date="2024-06-15T10:30:00")
        assert "+00:00" in event["timestamp"]

    async def test_GIVEN_new_event_WHEN_recorded_THEN_event_is_retrievable(self):
        await self.store.async_record("save me")
        assert len(await self.store.async_get_events()) == 1
        assert (await self.store.async_get_events())[0]["message"] == "save me"

    async def test_GIVEN_no_optional_fields_WHEN_recorded_THEN_optional_fields_default_to_empty(
        self,
    ):
        event = await self.store.async_record("minimal")
        assert event["device_ids"] == []
        assert event["area_ids"] == []
        assert event["label_ids"] == []
        assert event["automation_id"] is None


# ---------------------------------------------------------------------------
# get_events – time range filtering
# ---------------------------------------------------------------------------


class DescribeGetEventsByTimeRange:
    @pytest.fixture(autouse=True)
    async def setup(self, mock_store):
        self.store = mock_store
        await self.store.async_record("early", date="2024-01-01T00:00:00+00:00")
        await self.store.async_record("mid", date="2024-06-01T00:00:00+00:00")
        await self.store.async_record("late", date="2024-12-31T00:00:00+00:00")

    async def test_GIVEN_three_events_WHEN_no_filter_applied_THEN_returns_all_three(
        self,
    ):
        assert len(await self.store.async_get_events()) == 3

    async def test_GIVEN_start_filter_from_mid_year_WHEN_applied_THEN_excludes_early_event(
        self,
    ):
        messages = [
            e["message"]
            for e in await self.store.async_get_events(
                start="2024-06-01T00:00:00+00:00"
            )
        ]
        assert "early" not in messages
        assert "mid" in messages
        assert "late" in messages

    async def test_GIVEN_end_filter_at_mid_year_WHEN_applied_THEN_excludes_late_event(
        self,
    ):
        messages = [
            e["message"]
            for e in await self.store.async_get_events(end="2024-06-01T00:00:00+00:00")
        ]
        assert "early" in messages
        assert "mid" in messages
        assert "late" not in messages


# ---------------------------------------------------------------------------
# get_events – entity filtering
# ---------------------------------------------------------------------------


class DescribeGetEventsByEntity:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_entity_tagged_and_global_events_WHEN_filter_by_entity_THEN_includes_both(
        self,
    ):
        await self.store.async_record("tagged", entity_ids=["sensor.a"])
        await self.store.async_record("global")
        messages = [
            e["message"]
            for e in await self.store.async_get_events(entity_ids=["sensor.a"])
        ]
        assert "tagged" in messages
        assert "global" in messages

    async def test_GIVEN_event_tagged_to_other_entity_WHEN_filter_by_entity_THEN_excludes_it(
        self,
    ):
        await self.store.async_record("tagged_b", entity_ids=["sensor.b"])
        messages = [
            e["message"]
            for e in await self.store.async_get_events(entity_ids=["sensor.a"])
        ]
        assert "tagged_b" not in messages

    async def test_GIVEN_event_tagged_to_two_entities_WHEN_both_in_filter_THEN_appears_only_once(
        self,
    ):
        await self.store.async_record("both", entity_ids=["sensor.a", "sensor.b"])
        events = await self.store.async_get_events(entity_ids=["sensor.a", "sensor.b"])
        assert len([e for e in events if e["message"] == "both"]) == 1


# ---------------------------------------------------------------------------
# get_event_bounds
# ---------------------------------------------------------------------------


class DescribeGetEventBounds:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_empty_store_WHEN_called_THEN_returns_none_none(self):
        earliest, latest = await self.store.async_get_event_bounds()
        assert earliest is None
        assert latest is None

    async def test_GIVEN_single_event_WHEN_called_THEN_returns_same_timestamp_for_both_bounds(
        self,
    ):
        await self.store.async_record("only", date="2024-07-04T12:00:00+00:00")
        earliest, latest = await self.store.async_get_event_bounds()
        assert earliest == latest
        assert "2024-07-04" in earliest

    async def test_GIVEN_three_events_across_the_year_WHEN_called_THEN_returns_first_and_last_timestamps(
        self,
    ):
        await self.store.async_record("a", date="2024-01-01T00:00:00+00:00")
        await self.store.async_record("b", date="2024-06-15T00:00:00+00:00")
        await self.store.async_record("c", date="2024-12-31T00:00:00+00:00")
        earliest, latest = await self.store.async_get_event_bounds()
        assert "2024-01-01" in earliest
        assert "2024-12-31" in latest


# ---------------------------------------------------------------------------
# async_update_event
# ---------------------------------------------------------------------------


class DescribeAsyncUpdateEvent:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_existing_event_WHEN_message_updated_THEN_returns_updated_event(
        self,
    ):
        event = await self.store.async_record("original message")
        updated = await self.store.async_update_event(
            event["id"], message="new message"
        )
        assert updated is not None
        assert updated["message"] == "new message"

    async def test_GIVEN_existing_event_WHEN_only_annotation_updated_THEN_other_fields_unchanged(
        self,
    ):
        event = await self.store.async_record("msg", icon="mdi:star")
        updated = await self.store.async_update_event(
            event["id"], annotation="new note"
        )
        assert updated["icon"] == "mdi:star"
        assert updated["annotation"] == "new note"

    async def test_GIVEN_nonexistent_id_WHEN_update_called_THEN_returns_none(self):
        assert (
            await self.store.async_update_event("nonexistent-id", message="x") is None
        )


# ---------------------------------------------------------------------------
# async_delete_event
# ---------------------------------------------------------------------------


class DescribeAsyncDeleteEvent:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_existing_event_WHEN_deleted_THEN_returns_true_and_removes_event(
        self,
    ):
        event = await self.store.async_record("to delete")
        assert await self.store.async_delete_event(event["id"]) is True
        assert await self.store.async_get_events() == []

    async def test_GIVEN_nonexistent_id_WHEN_delete_called_THEN_returns_false(self):
        assert await self.store.async_delete_event("ghost-id") is False


# ---------------------------------------------------------------------------
# async_delete_dev_events
# ---------------------------------------------------------------------------


class DescribeAsyncDeleteDevEvents:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_mix_of_dev_and_real_events_WHEN_called_THEN_removes_only_dev_events(
        self,
    ):
        await self.store.async_record("dev event", dev=True)
        await self.store.async_record("real event", dev=False)
        count = await self.store.async_delete_dev_events()
        assert count == 1
        remaining = await self.store.async_get_events()
        assert len(remaining) == 1
        assert remaining[0]["message"] == "real event"

    async def test_GIVEN_no_dev_events_WHEN_called_THEN_returns_zero(self):
        await self.store.async_record("real")
        assert await self.store.async_delete_dev_events() == 0

    async def test_GIVEN_three_dev_events_WHEN_called_THEN_removes_all_and_returns_count_3(
        self,
    ):
        for i in range(3):
            await self.store.async_record(f"dev {i}", dev=True)
        assert await self.store.async_delete_dev_events() == 3
        assert await self.store.async_get_events() == []


# ---------------------------------------------------------------------------
# get_last_event
# ---------------------------------------------------------------------------


class DescribeGetLastEvent:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_no_events_WHEN_called_THEN_returns_none(self):
        assert await self.store.async_get_last_event() is None

    async def test_GIVEN_one_event_WHEN_called_THEN_returns_that_event(self):
        await self.store.async_record("only", date="2024-06-01T12:00:00+00:00")
        result = await self.store.async_get_last_event()
        assert result is not None
        assert result["message"] == "only"

    async def test_GIVEN_multiple_events_WHEN_called_THEN_returns_most_recent_by_timestamp(
        self,
    ):
        await self.store.async_record("early", date="2024-01-01T00:00:00+00:00")
        await self.store.async_record("middle", date="2024-06-01T00:00:00+00:00")
        await self.store.async_record("latest", date="2024-12-31T23:59:59+00:00")
        result = await self.store.async_get_last_event()
        assert result is not None
        assert result["message"] == "latest"

    async def test_GIVEN_events_inserted_out_of_order_WHEN_called_THEN_returns_highest_timestamp(
        self,
    ):
        await self.store.async_record("later", date="2024-09-01T00:00:00+00:00")
        await self.store.async_record("earlier", date="2024-01-01T00:00:00+00:00")
        result = await self.store.async_get_last_event()
        assert result is not None
        assert result["message"] == "later"


# ---------------------------------------------------------------------------
# get_events_count_in_range
# ---------------------------------------------------------------------------


class DescribeGetEventsCountInRange:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_no_events_WHEN_called_THEN_returns_zero(self):
        assert (
            await self.store.async_get_events_count_in_range(
                start="2024-01-01T00:00:00+00:00"
            )
            == 0
        )

    async def test_GIVEN_events_all_in_range_WHEN_called_THEN_returns_full_count(self):
        await self.store.async_record("a", date="2024-06-01T00:00:00+00:00")
        await self.store.async_record("b", date="2024-06-02T00:00:00+00:00")
        count = await self.store.async_get_events_count_in_range(
            start="2024-05-01T00:00:00+00:00"
        )
        assert count == 2

    async def test_GIVEN_some_events_before_start_WHEN_called_THEN_excludes_earlier_events(
        self,
    ):
        await self.store.async_record("before", date="2024-01-01T00:00:00+00:00")
        await self.store.async_record("after", date="2024-06-01T00:00:00+00:00")
        count = await self.store.async_get_events_count_in_range(
            start="2024-03-01T00:00:00+00:00"
        )
        assert count == 1

    async def test_GIVEN_start_and_end_provided_WHEN_called_THEN_counts_only_events_in_window(
        self,
    ):
        await self.store.async_record("jan", date="2024-01-15T00:00:00+00:00")
        await self.store.async_record("jun", date="2024-06-15T00:00:00+00:00")
        await self.store.async_record("dec", date="2024-12-15T00:00:00+00:00")
        count = await self.store.async_get_events_count_in_range(
            start="2024-03-01T00:00:00+00:00",
            end="2024-09-01T00:00:00+00:00",
        )
        assert count == 1


# ---------------------------------------------------------------------------
# get_automation_manual_counts
# ---------------------------------------------------------------------------


class DescribeGetAutomationManualCounts:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_no_events_WHEN_called_THEN_returns_zero_zero(self):
        assert await self.store.async_get_automation_manual_counts() == (0, 0)

    async def test_GIVEN_only_manual_events_WHEN_called_THEN_automation_count_is_zero(
        self,
    ):
        await self.store.async_record("manual a")
        await self.store.async_record("manual b")
        automation, manual = await self.store.async_get_automation_manual_counts()
        assert automation == 0
        assert manual == 2

    async def test_GIVEN_only_automation_events_WHEN_called_THEN_manual_count_is_zero(
        self,
    ):
        await self.store.async_record("auto a", automation_id="auto.1")
        await self.store.async_record("auto b", automation_id="auto.2")
        automation, manual = await self.store.async_get_automation_manual_counts()
        assert automation == 2
        assert manual == 0

    async def test_GIVEN_mix_of_automation_and_manual_WHEN_called_THEN_returns_correct_split(
        self,
    ):
        await self.store.async_record("auto", automation_id="auto.1")
        await self.store.async_record("manual a")
        await self.store.async_record("manual b")
        automation, manual = await self.store.async_get_automation_manual_counts()
        assert automation == 1
        assert manual == 2

    async def test_GIVEN_automation_count_plus_manual_WHEN_called_THEN_sums_to_total(
        self,
    ):
        for i in range(4):
            await self.store.async_record(f"m{i}")
        for i in range(3):
            await self.store.async_record(f"a{i}", automation_id=f"auto.{i}")
        automation, manual = await self.store.async_get_automation_manual_counts()
        assert automation + manual == await self.store.async_get_event_count()


# ---------------------------------------------------------------------------
# Migration from JSON store to SQLite
# ---------------------------------------------------------------------------


class DescribeMigration:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_json_events_in_store_WHEN_loaded_THEN_events_accessible_via_get_events(
        self,
    ):
        legacy = {
            "id": "migrated-1",
            "timestamp": "2023-06-01T12:00:00+00:00",
            "message": "legacy event",
            "annotation": "legacy event",
            "entity_ids": ["sensor.x"],
            "device_ids": [],
            "area_ids": [],
            "label_ids": [],
            "icon": "mdi:bookmark",
            "color": "#03a9f4",
            "dev": False,
            "automation_id": None,
        }
        self.store._store.async_load.return_value = {"events": [legacy]}
        await self.store.async_load()
        events = await self.store.async_get_events()
        assert len(events) == 1
        assert events[0]["id"] == "migrated-1"
        assert events[0]["message"] == "legacy event"
        assert events[0]["entity_ids"] == ["sensor.x"]

    async def test_GIVEN_json_events_in_store_WHEN_loaded_THEN_events_key_removed_from_json_store(
        self,
    ):
        legacy = {
            "id": "migrated-2",
            "timestamp": "2023-01-01T00:00:00+00:00",
            "message": "to migrate",
            "entity_ids": [],
        }
        self.store._store.async_load.return_value = {"events": [legacy]}
        await self.store.async_load()
        # JSON store should have been re-saved without the events key
        self.store._store.async_save.assert_called_once()
        saved_data = self.store._store.async_save.call_args[0][0]
        assert "events" not in saved_data

    async def test_GIVEN_migration_already_run_WHEN_loaded_again_THEN_events_not_duplicated(
        self,
    ):
        legacy = {
            "id": "migrated-3",
            "timestamp": "2023-03-01T00:00:00+00:00",
            "message": "dedup check",
            "entity_ids": [],
        }
        # First load — migrates the event
        self.store._store.async_load.return_value = {"events": [legacy]}
        await self.store.async_load()
        assert await self.store.async_get_event_count() == 1

        # Second load — JSON store no longer has events (simulates post-migration state)
        self.store._store.async_load.return_value = {}
        await self.store.async_load()
        # Event count must still be 1, not 2
        assert await self.store.async_get_event_count() == 1


# ---------------------------------------------------------------------------
# Time-range notes and tags
# ---------------------------------------------------------------------------


class DescribeAsyncRecordTimeRange:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_start_and_end_WHEN_recorded_THEN_both_are_stored_in_utc(
        self,
    ):
        event = await self.store.async_record(
            "Dishwasher",
            date="2026-12-09T17:21:00+01:00",
            end_date="2026-12-09T17:33:00+01:00",
        )
        assert event["timestamp"] == "2026-12-09T16:21:00+00:00"
        assert event["end_timestamp"] == "2026-12-09T16:33:00+00:00"

    async def test_GIVEN_end_before_start_WHEN_recorded_THEN_ends_are_swapped(self):
        event = await self.store.async_record(
            "Backwards",
            date="2026-12-09T23:33:00+00:00",
            end_date="2026-12-09T23:21:00+00:00",
        )
        assert event["timestamp"] == "2026-12-09T23:21:00+00:00"
        assert event["end_timestamp"] == "2026-12-09T23:33:00+00:00"

    async def test_GIVEN_invalid_end_WHEN_recorded_THEN_note_stays_a_point(self):
        event = await self.store.async_record(
            "Point", date="2026-12-09T23:21:00+00:00", end_date="not a date"
        )
        assert event["end_timestamp"] is None

    async def test_GIVEN_no_end_WHEN_recorded_THEN_end_timestamp_is_none_and_tags_empty(
        self,
    ):
        event = await self.store.async_record("Point")
        assert event["end_timestamp"] is None
        assert event["tags"] == []

    async def test_GIVEN_messy_tags_WHEN_recorded_THEN_tags_are_trimmed_and_deduplicated(
        self,
    ):
        event = await self.store.async_record(
            "Tagged", tags=[" laundry ", "Laundry", "", "dryer"]
        )
        assert event["tags"] == ["laundry", "dryer"]

    async def test_GIVEN_range_with_tags_WHEN_read_back_THEN_round_trips(self):
        await self.store.async_record(
            "Dishwasher",
            date="2026-12-09T23:21:00+00:00",
            end_date="2026-12-09T23:33:00+00:00",
            tags=["dishwasher"],
        )
        (event,) = await self.store.async_get_events()
        assert event["end_timestamp"] == "2026-12-09T23:33:00+00:00"
        assert event["tags"] == ["dishwasher"]


class DescribeGetEventsOverlappingRange:
    @pytest.fixture(autouse=True)
    async def setup(self, mock_store):
        self.store = mock_store
        await self.store.async_record(
            "range",
            date="2026-12-09T10:00:00+00:00",
            end_date="2026-12-09T12:00:00+00:00",
        )

    async def test_GIVEN_range_starting_before_window_WHEN_queried_THEN_it_is_included(
        self,
    ):
        events = await self.store.async_get_events(
            start="2026-12-09T11:00:00+00:00", end="2026-12-09T13:00:00+00:00"
        )
        assert [e["message"] for e in events] == ["range"]

    async def test_GIVEN_range_ending_before_window_WHEN_queried_THEN_it_is_excluded(
        self,
    ):
        events = await self.store.async_get_events(
            start="2026-12-09T12:30:00+00:00", end="2026-12-09T13:00:00+00:00"
        )
        assert events == []

    async def test_GIVEN_range_started_before_window_WHEN_counted_THEN_it_is_not_counted(
        self,
    ):
        count = await self.store.async_get_events_count_in_range(
            "2026-12-09T11:00:00+00:00", "2026-12-09T13:00:00+00:00"
        )
        assert count == 0

    async def test_GIVEN_range_starting_in_window_WHEN_counted_THEN_it_is_counted(
        self,
    ):
        count = await self.store.async_get_events_count_in_range(
            "2026-12-09T09:00:00+00:00", "2026-12-09T11:00:00+00:00"
        )
        assert count == 1

    def test_GIVEN_window_start_WHEN_overlap_query_planned_THEN_it_uses_both_indexes(
        self,
    ):
        where, params = _overlap_where("2026-12-09T11:00:00+00:00", None)
        plan = self.store._event_db._conn.execute(
            f"EXPLAIN QUERY PLAN SELECT * FROM events {where}", params
        ).fetchall()
        details = " ".join(row[-1] for row in plan)
        assert "idx_events_end_timestamp" in details
        assert "SCAN events" not in details


class DescribeRecordWithOffset:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_point_with_local_offset_WHEN_recorded_THEN_stored_in_utc(
        self,
    ):
        event = await self.store.async_record("local", date="2026-12-09T17:21:00+01:00")
        assert event["timestamp"] == "2026-12-09T16:21:00+00:00"

    async def test_GIVEN_point_with_local_offset_WHEN_utc_window_queried_THEN_it_is_found(
        self,
    ):
        await self.store.async_record("local", date="2026-12-09T17:21:00+01:00")
        events = await self.store.async_get_events(
            start="2026-12-09T16:00:00.000Z", end="2026-12-09T17:00:00.000Z"
        )
        assert [e["message"] for e in events] == ["local"]


class DescribeRecordZeroLengthRange:
    @pytest.fixture(autouse=True)
    def setup(self, mock_store):
        self.store = mock_store

    async def test_GIVEN_end_equal_to_start_WHEN_recorded_THEN_it_is_a_point(self):
        event = await self.store.async_record(
            "instant",
            date="2026-12-09T17:21:00+00:00",
            end_date="2026-12-09T17:21:00+00:00",
        )
        assert event["end_timestamp"] is None


class DescribeAsyncUpdateEventTimeRange:
    @pytest.fixture(autouse=True)
    async def setup(self, mock_store):
        self.store = mock_store
        self.event = await self.store.async_record(
            "Dishwasher", date="2026-12-09T23:21:00+00:00"
        )

    async def test_GIVEN_point_note_WHEN_end_set_THEN_becomes_a_range(self):
        updated = await self.store.async_update_event(
            self.event["id"], end_timestamp="2026-12-09T23:33:00+00:00"
        )
        assert updated["timestamp"] == "2026-12-09T23:21:00+00:00"
        assert updated["end_timestamp"] == "2026-12-09T23:33:00+00:00"

    async def test_GIVEN_range_note_WHEN_end_cleared_THEN_becomes_a_point(self):
        await self.store.async_update_event(
            self.event["id"], end_timestamp="2026-12-09T23:33:00+00:00"
        )
        updated = await self.store.async_update_event(self.event["id"], clear_end=True)
        assert updated["end_timestamp"] is None

    async def test_GIVEN_range_note_WHEN_start_moved_past_end_THEN_ends_are_swapped(
        self,
    ):
        await self.store.async_update_event(
            self.event["id"], end_timestamp="2026-12-09T23:33:00+00:00"
        )
        updated = await self.store.async_update_event(
            self.event["id"], timestamp="2026-12-09T23:40:00+00:00"
        )
        assert updated["timestamp"] == "2026-12-09T23:33:00+00:00"
        assert updated["end_timestamp"] == "2026-12-09T23:40:00+00:00"

    async def test_GIVEN_range_note_WHEN_end_is_malformed_THEN_update_is_refused(
        self,
    ):
        await self.store.async_update_event(
            self.event["id"], end_timestamp="2026-12-09T23:33:00+00:00"
        )
        with pytest.raises(ValueError, match="end_timestamp"):
            await self.store.async_update_event(
                self.event["id"], end_timestamp="garbage"
            )
        (event,) = await self.store.async_get_events()
        assert event["end_timestamp"] == "2026-12-09T23:33:00+00:00"

    async def test_GIVEN_note_WHEN_start_is_malformed_THEN_update_is_refused(self):
        with pytest.raises(ValueError, match="timestamp"):
            await self.store.async_update_event(self.event["id"], timestamp="soon")

    async def test_GIVEN_note_WHEN_tags_updated_THEN_tags_are_normalised(self):
        updated = await self.store.async_update_event(
            self.event["id"], tags=["laundry", "LAUNDRY", " dryer "]
        )
        assert updated["tags"] == ["laundry", "dryer"]

    async def test_GIVEN_unknown_id_WHEN_end_set_THEN_returns_none(self):
        updated = await self.store.async_update_event(
            "missing", end_timestamp="2026-12-09T23:33:00+00:00"
        )
        assert updated is None


class DescribeSchemaUpgrade:
    def test_GIVEN_database_with_original_schema_WHEN_opened_THEN_new_columns_are_added(
        self, tmp_path
    ):
        import sqlite3  # noqa: PLC0415

        from custom_components.hass_datapoints.store import _EventDb  # noqa: PLC0415

        path = str(tmp_path / "old.db")
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE events (id TEXT PRIMARY KEY, timestamp TEXT NOT NULL, "
            "message TEXT NOT NULL, annotation TEXT NOT NULL DEFAULT '', "
            "entity_ids TEXT NOT NULL DEFAULT '[]', device_ids TEXT NOT NULL DEFAULT '[]', "
            "area_ids TEXT NOT NULL DEFAULT '[]', label_ids TEXT NOT NULL DEFAULT '[]', "
            "icon TEXT NOT NULL DEFAULT 'mdi:bookmark', color TEXT NOT NULL DEFAULT '#03a9f4', "
            "dev INTEGER NOT NULL DEFAULT 0, automation_id TEXT)"
        )
        conn.execute(
            "INSERT INTO events (id, timestamp, message) "
            "VALUES ('old', '2024-01-01T00:00:00+00:00', 'kept')"
        )
        conn.commit()
        conn.close()

        db = _EventDb(path)
        event = db.get_by_id("old")
        db.close()

        assert event["message"] == "kept"
        assert event["end_timestamp"] is None
        assert event["tags"] == []


class DescribeLocalizeNaive:
    def test_GIVEN_naive_picker_value_WHEN_localized_THEN_home_time_zone_is_applied(
        self,
    ):
        value = localize_naive("2026-12-09 17:21:00", ZoneInfo("Europe/Berlin"))
        assert value == "2026-12-09T17:21:00+01:00"

    def test_GIVEN_value_with_offset_WHEN_localized_THEN_it_is_unchanged(self):
        value = localize_naive("2026-12-09T17:21:00+05:30", ZoneInfo("Europe/Berlin"))
        assert value == "2026-12-09T17:21:00+05:30"

    def test_GIVEN_missing_or_unparseable_value_WHEN_localized_THEN_it_is_unchanged(
        self,
    ):
        zone = ZoneInfo("Europe/Berlin")
        assert localize_naive(None, zone) is None
        assert localize_naive("soon", zone) == "soon"
