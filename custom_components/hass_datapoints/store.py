"""Persistent storage for Hass Data Points."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import sqlite3
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import (
    EVENT_MONITORS_UPDATED,
    MONITOR_SCAN_HISTORY_MAX,
    MONITOR_TRASH_RETENTION_DAYS,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .detection_runner import consume_task_result

_LOGGER = logging.getLogger(__name__)


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    id            TEXT PRIMARY KEY,
    timestamp     TEXT NOT NULL,
    message       TEXT NOT NULL,
    annotation    TEXT NOT NULL DEFAULT '',
    entity_ids    TEXT NOT NULL DEFAULT '[]',
    device_ids    TEXT NOT NULL DEFAULT '[]',
    area_ids      TEXT NOT NULL DEFAULT '[]',
    label_ids     TEXT NOT NULL DEFAULT '[]',
    icon          TEXT NOT NULL DEFAULT 'mdi:bookmark',
    color         TEXT NOT NULL DEFAULT '#03a9f4',
    dev           INTEGER NOT NULL DEFAULT 0,
    automation_id TEXT,
    end_timestamp TEXT,
    tags          TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_events_timestamp     ON events (timestamp);
CREATE INDEX IF NOT EXISTS idx_events_dev           ON events (dev);
CREATE INDEX IF NOT EXISTS idx_events_automation_id ON events (automation_id);
"""

_LIST_FIELDS = {"entity_ids", "device_ids", "area_ids", "label_ids", "tags"}

# Columns added after the original schema. Existing databases are upgraded in
# place by ``_EventDb._init_db`` (``ALTER TABLE ... ADD COLUMN``).
_ADDED_COLUMNS: dict[str, str] = {
    "end_timestamp": "TEXT",
    "tags": "TEXT NOT NULL DEFAULT '[]'",
}

_INSERT_COLUMNS = (
    "id, timestamp, message, annotation, "
    "entity_ids, device_ids, area_ids, label_ids, "
    "icon, color, dev, automation_id, end_timestamp, tags"
)
_INSERT_PLACEHOLDERS = ", ".join(["?"] * 14)
_INSERT_SQL = f"INSERT INTO events ({_INSERT_COLUMNS}) VALUES ({_INSERT_PLACEHOLDERS})"
_INSERT_OR_IGNORE_SQL = (
    f"INSERT OR IGNORE INTO events ({_INSERT_COLUMNS}) VALUES ({_INSERT_PLACEHOLDERS})"
)

MAX_TAGS = 32
MAX_TAG_LENGTH = 64


def normalize_tags(tags: Any) -> list[str]:
    """Return a clean tag list: strings trimmed, empties dropped, de-duplicated.

    De-duplication is case-insensitive and keeps the first spelling seen.
    Accepts a list of strings or a single comma-separated string.
    """
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = tags.split(",")
    result: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        if not isinstance(tag, str):
            continue
        clean = tag.strip()[:MAX_TAG_LENGTH]
        key = clean.casefold()
        if not clean or key in seen:
            continue
        seen.add(key)
        result.append(clean)
        if len(result) >= MAX_TAGS:
            break
    return result


def localize_naive(value: str | None, zone: tzinfo) -> str | None:
    """Give a datetime string without an offset the home time zone.

    Home Assistant's datetime selector sends local wall-clock time with no
    offset (for example ``2026-12-09 17:21:00``). Values that already carry an
    offset, and anything unparseable, are returned unchanged.
    """
    if not value:
        return value
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value
    if dt.tzinfo is not None:
        return value
    return dt.replace(tzinfo=zone).isoformat()


def _overlap_where(start: str | None, end: str | None) -> tuple[str, list[Any]]:
    """Return a WHERE clause and params for events overlapping a window.

    A range note overlaps when it ends at/after the window start and begins
    at/before its end; a point note has no end_timestamp and uses timestamp.
    The start bound is written as an OR of the two indexed columns (not
    COALESCE) so SQLite can answer it from idx_events_timestamp and
    idx_events_end_timestamp instead of scanning the table.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if start is not None:
        clauses.append("(timestamp >= ? OR end_timestamp >= ?)")
        params.extend([start, start])
    if end is not None:
        clauses.append("timestamp <= ?")
        params.append(end)
    return ("WHERE " + " AND ".join(clauses)) if clauses else "", params


def _parse_event_time(value: str | None) -> datetime | None:
    """Parse an ISO timestamp into an aware UTC datetime, or None if invalid."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    if not (1970 <= dt.year <= 2100):
        return None
    return dt.astimezone(UTC)


def _migrate_event(event: dict[str, Any]) -> None:
    """Apply all field migrations to a legacy event dict (mutates in-place)."""
    if "entity_id" in event and "entity_ids" not in event:
        event["entity_ids"] = [event.pop("entity_id")]
    elif "entity_ids" not in event:
        event["entity_ids"] = []
    for field in ("device_ids", "area_ids", "label_ids"):
        if field not in event:
            event[field] = []
    if "dev" not in event:
        event["dev"] = False
    if "automation_id" not in event:
        event["automation_id"] = None
    if "end_timestamp" not in event:
        event["end_timestamp"] = None
    if "tags" not in event:
        event["tags"] = []


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a sqlite3.Row to the canonical event dict shape."""
    d: dict[str, Any] = dict(row)
    for field in _LIST_FIELDS:
        d[field] = json.loads(d[field])
    d["dev"] = bool(d["dev"])
    return d


def _event_to_params(event: dict[str, Any]) -> tuple:
    """Convert an event dict to the INSERT parameter tuple."""
    message = event.get("message", "")
    return (
        event["id"],
        event["timestamp"],
        message,
        event.get("annotation", message),
        json.dumps(event.get("entity_ids") or []),
        json.dumps(event.get("device_ids") or []),
        json.dumps(event.get("area_ids") or []),
        json.dumps(event.get("label_ids") or []),
        event.get("icon") or "mdi:bookmark",
        event.get("color") or "#03a9f4",
        1 if event.get("dev") else 0,
        event.get("automation_id"),
        event.get("end_timestamp"),
        json.dumps(normalize_tags(event.get("tags"))),
    )


class _EventDb:
    """Synchronous SQLite backend for event storage.

    Holds a single long-lived connection guarded by a lock rather than opening
    (and leaking) a fresh connection per operation. ``check_same_thread=False``
    lets Home Assistant's executor threads reuse it; the lock serialises access
    so the shared connection is never touched concurrently. All access is
    blocking and MUST be dispatched from an executor, never the event loop.
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA_SQL)
            existing = {
                row[1] for row in self._conn.execute("PRAGMA table_info(events)")
            }
            for column, definition in _ADDED_COLUMNS.items():
                if column not in existing:
                    self._conn.execute(
                        f"ALTER TABLE events ADD COLUMN {column} {definition}"
                    )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_end_timestamp "
                "ON events (end_timestamp)"
            )

    def close(self) -> None:
        """Close the underlying connection. Called once when the entry unloads."""
        with self._lock:
            self._conn.close()

    def insert(self, event: dict[str, Any]) -> None:
        """Insert a new event row."""
        with self._lock, self._conn:
            self._conn.execute(_INSERT_SQL, _event_to_params(event))

    def insert_many(self, events: list[dict[str, Any]]) -> None:
        """Bulk-insert events using INSERT OR IGNORE (idempotent for migration)."""
        params = [_event_to_params(e) for e in events]
        with self._lock, self._conn:
            self._conn.executemany(_INSERT_OR_IGNORE_SQL, params)

    def update(self, event_id: str, fields: dict[str, Any]) -> bool:
        """Update specific fields on an event. Returns True if the row existed."""
        encoded = {
            k: (json.dumps(v) if k in _LIST_FIELDS else v) for k, v in fields.items()
        }
        cols = ", ".join(f"{k}=?" for k in encoded)
        params = list(encoded.values()) + [event_id]
        with self._lock, self._conn:
            cursor = self._conn.execute(f"UPDATE events SET {cols} WHERE id=?", params)
            return cursor.rowcount > 0

    def delete(self, event_id: str) -> bool:
        """Delete an event by ID. Returns True if the row existed."""
        with self._lock, self._conn:
            cursor = self._conn.execute("DELETE FROM events WHERE id=?", (event_id,))
            return cursor.rowcount > 0

    def delete_dev(self) -> int:
        """Delete all dev-flagged events. Returns the number of rows deleted."""
        with self._lock, self._conn:
            cursor = self._conn.execute("DELETE FROM events WHERE dev=1")
            return cursor.rowcount

    def query(
        self,
        start: str | None,
        end: str | None,
        entity_ids: list[str] | None,
        limit: int | None,
        offset: int,
    ) -> list[dict[str, Any]]:
        """Return events filtered by time range (and, in Python, by entity IDs).

        With no entity filter, LIMIT/OFFSET are pushed into SQL so the whole
        table is never materialised. With an entity filter the JSON-array
        intersection has to run in Python, so pagination is applied after it.
        """
        where, params = _overlap_where(start, end)
        sql = ["SELECT * FROM events", where, "ORDER BY timestamp ASC"]
        push_pagination = entity_ids is None
        if push_pagination and (limit is not None or offset):
            # SQLite uses LIMIT -1 to mean "no limit" when only an offset is set.
            sql.append("LIMIT ? OFFSET ?")
            params.extend([limit if limit is not None else -1, offset])
        with self._lock:
            rows = self._conn.execute("\n".join(sql), params).fetchall()

        events = [_row_to_dict(r) for r in rows]

        if entity_ids is not None:
            requested = set(entity_ids)
            seen: set[str] = set()
            filtered: list[dict[str, Any]] = []
            for ev in events:
                ev_entities = set(ev.get("entity_ids", []))
                if (not ev_entities or ev_entities & requested) and ev[
                    "id"
                ] not in seen:
                    seen.add(ev["id"])
                    filtered.append(ev)
            events = filtered
            if offset:
                events = events[offset:]
            if limit is not None:
                events = events[:limit]

        return events

    def count(self) -> int:
        """Return total event count."""
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM events").fetchone()
            return row[0]

    def count_in_range(self, start: str, end: str | None) -> int:
        """Return the number of events recorded (starting) within a time range.

        This feeds the "recorded today/this week" sensors, so a range note that
        started before the window is not counted even if it ends inside it.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM events WHERE timestamp >= ? AND (? IS NULL OR timestamp <= ?)",
                (start, end, end),
            ).fetchone()
            return row[0]

    def bounds(self) -> tuple[str | None, str | None]:
        """Return (earliest_timestamp, latest_timestamp) or (None, None) if empty."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(timestamp), MAX(timestamp) FROM events"
            ).fetchone()
            return row[0], row[1]

    def last(self) -> dict[str, Any] | None:
        """Return the most recently timestamped event, or None if empty."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM events ORDER BY timestamp DESC LIMIT 1"
            ).fetchone()
            return _row_to_dict(row) if row else None

    def automation_manual_counts(self) -> tuple[int, int]:
        """Return (automation_count, manual_count)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(CASE WHEN automation_id IS NOT NULL THEN 1 END),
                    COUNT(CASE WHEN automation_id IS NULL     THEN 1 END)
                FROM events
                """
            ).fetchone()
            return row[0], row[1]

    def get_by_id(self, event_id: str) -> dict[str, Any] | None:
        """Fetch a single event by ID, or None if not found."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM events WHERE id=?", (event_id,)
            ).fetchone()
            return _row_to_dict(row) if row else None


class DatapointsStore:
    """Manages persistent storage of recorded data points."""

    def __init__(self, hass: HomeAssistant, db_path: str) -> None:
        self._hass = hass
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._data: dict[str, Any] = {"monitors": []}
        self._listeners: list[Callable[[], None]] = []
        self._event_db = _EventDb(db_path)
        self._monitor_lock = asyncio.Lock()
        self._monitor_revisions: dict[str, int] = {}
        self._entry_lifetime = str(uuid.uuid4())
        self._commit_tasks: set[asyncio.Task[Any]] = set()
        self._revision_listeners: list[Callable[[str], None]] = []

    async def async_load(self) -> None:
        """Load data from persistent storage."""
        data = await self._store.async_load()
        if data is not None:
            self._data = data

        # One-time migration: import any events still in the JSON store into SQLite.
        legacy_events: list[dict[str, Any]] = self._data.pop("events", [])
        if legacy_events:
            for event in legacy_events:
                _migrate_event(event)
            await self._hass.async_add_executor_job(
                self._event_db.insert_many, legacy_events
            )
            _LOGGER.info(
                "hass_datapoints: migrated %d events from JSON store to SQLite",
                len(legacy_events),
            )
            # Clear events from JSON store so migration never re-runs.
            # SQLite rows already exist; a crash here is safe — INSERT OR IGNORE
            # deduplicates on the next boot.
            await self._store.async_save(self._data)

        # Migrate: add monitors key if absent (v1 → v2)
        if "monitors" not in self._data:
            self._data["monitors"] = []
        # Migrate: add baseline and dismissal fields to existing monitors
        for m in self._data.get("monitors", []):
            if "baseline_entity_id" not in m:
                m["baseline_entity_id"] = None
            if "dismissed_windows" not in m:
                m["dismissed_windows"] = []
            if "active_clusters_summary" not in m:
                m["active_clusters_summary"] = []
            if "active_cluster_count" not in m:
                m["active_cluster_count"] = m.get("last_cluster_count", 0)
            if "last_resolved_clusters_summary" not in m:
                m["last_resolved_clusters_summary"] = []
            if "deleted_at" not in m:
                m["deleted_at"] = None
            if m.get("last_scan_status") == "running" or "last_scan_status" not in m:
                m["last_scan_status"] = "unknown"
            if "last_scan_attempt_at" not in m:
                m["last_scan_attempt_at"] = None
            if "last_scan_error" not in m:
                m["last_scan_error"] = None
            self._monitor_revisions[m.get("id", "")] = 0

        # Permanently drop trashed monitors whose retention has elapsed.
        self._data["monitors"] = self.purge_expired_trash(
            self._data.get("monitors", []), datetime.now(UTC)
        )

    def close(self) -> None:
        """Release the SQLite connection. Called when the config entry unloads."""
        self._event_db.close()

    async def async_drain_commits(self, timeout: float = 5.0) -> bool:
        """Wait for cancellation-shielded JSON-store commits to finish."""
        tasks = list(self._commit_tasks)
        if not tasks:
            return True
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        return not pending

    async def async_record(
        self,
        message: str,
        annotation: str | None = None,
        entity_ids: list[str] | None = None,
        device_ids: list[str] | None = None,
        area_ids: list[str] | None = None,
        label_ids: list[str] | None = None,
        icon: str | None = None,
        color: str | None = None,
        date: str | None = None,
        dev: bool = False,
        automation_id: str | None = None,
        end_date: str | None = None,
        tags: list[str] | str | None = None,
    ) -> dict[str, Any]:
        """Record a new event and persist it.

        ``end_date`` turns the note into a time range. An unparseable end is
        ignored (the note stays a point); an end before the start is swapped so
        the stored range always runs forward. Both ends are stored in UTC.
        """
        if date:
            try:
                dt = datetime.fromisoformat(date)
            except ValueError:
                dt = datetime.now(UTC)
            else:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                # Reject implausible years — avoids out-of-range storage / display bugs
                if not (1970 <= dt.year <= 2100):
                    dt = datetime.now(UTC)
            # Queries compare timestamps as strings, so every note is stored in
            # UTC whatever offset the caller used.
            ts = dt.astimezone(UTC).isoformat()
        else:
            ts = datetime.now(UTC).isoformat()

        end_ts: str | None = None
        end_dt = _parse_event_time(end_date)
        if end_dt is not None:
            start_dt = _parse_event_time(ts) or datetime.now(UTC)
            if end_dt < start_dt:
                start_dt, end_dt = end_dt, start_dt
            ts = start_dt.isoformat()
            # A range of zero length is just a point.
            end_ts = end_dt.isoformat() if end_dt != start_dt else None

        event: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "timestamp": ts,
            "message": message,
            "annotation": annotation if annotation is not None else message,
            "entity_ids": entity_ids or [],
            "device_ids": device_ids or [],
            "area_ids": area_ids or [],
            "label_ids": label_ids or [],
            "icon": icon or "mdi:bookmark",
            "color": color or "#03a9f4",
            "dev": dev,
            "automation_id": automation_id,
            "end_timestamp": end_ts,
            "tags": normalize_tags(tags),
        }

        await self._hass.async_add_executor_job(self._event_db.insert, event)
        self._notify_listeners()
        return event

    async def async_get_events(
        self,
        start: str | None = None,
        end: str | None = None,
        entity_ids: list[str] | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Return events, optionally filtered by time range and entity list.

        The blocking SQLite query is dispatched to the executor so callers
        never touch the database on the event loop.

        Filter logic:
        - Events with no entity_ids are global and always included.
        - Events with entity_ids are included only if they intersect with the
          requested entity_ids list.
        - Results are deduplicated by event id (relevant when multiple entity
          filters would match the same event).
        - limit/offset provide pagination; limit=None returns all matches.
        """
        return await self._hass.async_add_executor_job(
            partial(
                self._event_db.query,
                start,
                end,
                entity_ids,
                limit,
                offset,
            )
        )

    async def async_get_event_bounds(self) -> tuple[str | None, str | None]:
        """Return the earliest and latest recorded event timestamps."""
        return await self._hass.async_add_executor_job(self._event_db.bounds)

    async def async_get_event_count(self) -> int:
        """Return the total number of recorded events."""
        return await self._hass.async_add_executor_job(self._event_db.count)

    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a callback for store mutations and return an unsubscribe function."""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def _notify_listeners(self) -> None:
        """Notify registered listeners that the store contents changed."""
        for listener in list(self._listeners):
            listener()

    def _fire_monitors_updated(self, action: str, monitor_id: str | None) -> None:
        """Notify HA clients that monitor records changed."""
        self._hass.bus.async_fire(
            EVENT_MONITORS_UPDATED,
            {
                "action": action,
                "monitor_id": monitor_id,
            },
        )

    async def async_update_event(
        self,
        event_id: str,
        message: str | None = None,
        annotation: str | None = None,
        entity_ids: list[str] | None = None,
        device_ids: list[str] | None = None,
        area_ids: list[str] | None = None,
        label_ids: list[str] | None = None,
        icon: str | None = None,
        color: str | None = None,
        timestamp: str | None = None,
        end_timestamp: str | None = None,
        clear_end: bool = False,
        tags: list[str] | str | None = None,
    ) -> dict[str, Any] | None:
        """Update an existing event. Returns the updated event or None if not found.

        ``timestamp``/``end_timestamp`` move the note; ``clear_end=True`` turns a
        range back into a point. If the resulting range would run backwards the
        two ends are swapped. A malformed ``timestamp`` or ``end_timestamp``
        raises ``ValueError`` and nothing is changed.
        """
        fields: dict[str, Any] = {}
        if timestamp is not None or end_timestamp is not None or clear_end:
            current = await self._hass.async_add_executor_job(
                self._event_db.get_by_id, event_id
            )
            if current is None:
                return None
            if timestamp is not None:
                start_dt = _parse_event_time(timestamp)
                if start_dt is None:
                    raise ValueError(f"Invalid timestamp: {timestamp!r}")
            else:
                start_dt = _parse_event_time(current["timestamp"])
            if clear_end:
                end_dt = None
            elif end_timestamp is not None:
                end_dt = _parse_event_time(end_timestamp)
                if end_dt is None:
                    raise ValueError(f"Invalid end_timestamp: {end_timestamp!r}")
            else:
                end_dt = _parse_event_time(current.get("end_timestamp"))
            if start_dt is not None and end_dt is not None and end_dt < start_dt:
                start_dt, end_dt = end_dt, start_dt
            if start_dt is not None:
                fields["timestamp"] = start_dt.isoformat()
            fields["end_timestamp"] = end_dt.isoformat() if end_dt else None
        if tags is not None:
            fields["tags"] = normalize_tags(tags)
        if message is not None:
            fields["message"] = message
        if annotation is not None:
            fields["annotation"] = annotation
        if entity_ids is not None:
            fields["entity_ids"] = entity_ids
        if device_ids is not None:
            fields["device_ids"] = device_ids
        if area_ids is not None:
            fields["area_ids"] = area_ids
        if label_ids is not None:
            fields["label_ids"] = label_ids
        if icon is not None:
            fields["icon"] = icon
        if color is not None:
            fields["color"] = color

        if not fields:
            return await self._hass.async_add_executor_job(
                self._event_db.get_by_id, event_id
            )

        found = await self._hass.async_add_executor_job(
            self._event_db.update, event_id, fields
        )
        if not found:
            return None

        self._notify_listeners()
        return await self._hass.async_add_executor_job(
            self._event_db.get_by_id, event_id
        )

    async def async_delete_dev_events(self) -> int:
        """Delete all dev-flagged events. Returns count of deleted events."""
        deleted = await self._hass.async_add_executor_job(self._event_db.delete_dev)
        if deleted:
            self._notify_listeners()
        return deleted

    async def async_delete_event(self, event_id: str) -> bool:
        """Delete an event by ID. Returns True if found and deleted."""
        deleted = await self._hass.async_add_executor_job(
            self._event_db.delete, event_id
        )
        if deleted:
            self._notify_listeners()
        return deleted

    async def async_get_last_event(self) -> dict[str, Any] | None:
        """Return the most recently recorded event by timestamp, or None if empty."""
        return await self._hass.async_add_executor_job(self._event_db.last)

    async def async_get_events_count_in_range(
        self, start: str, end: str | None = None
    ) -> int:
        """Return the count of events within the given ISO timestamp range."""
        return await self._hass.async_add_executor_job(
            partial(self._event_db.count_in_range, start, end)
        )

    async def async_get_automation_manual_counts(self) -> tuple[int, int]:
        """Return (automation_count, manual_count) for all recorded events."""
        return await self._hass.async_add_executor_job(
            self._event_db.automation_manual_counts
        )

    # ---------------------------------------------------------------------------
    # Monitor CRUD
    # ---------------------------------------------------------------------------

    def get_monitors(self) -> list[dict[str, Any]]:
        """Return the full list of anomaly monitor records (active and trashed)."""
        return copy.deepcopy(self._data.get("monitors", []))

    def get_active_monitors(self) -> list[dict[str, Any]]:
        """Return monitor records that have not been soft-deleted."""
        return copy.deepcopy(
            [m for m in self._data.get("monitors", []) if not m.get("deleted_at")]
        )

    def get_trashed_monitors(self) -> list[dict[str, Any]]:
        """Return monitor records that have been soft-deleted (in the trash)."""
        return copy.deepcopy(
            [m for m in self._data.get("monitors", []) if m.get("deleted_at")]
        )

    def get_monitor(self, monitor_id: str) -> dict[str, Any] | None:
        """Return a single monitor record by ID, or None if not found."""
        for m in self._data.get("monitors", []):
            if m.get("id") == monitor_id:
                return copy.deepcopy(m)
        return None

    def get_monitor_revision(self, monitor_id: str) -> tuple[str, int]:
        """Return the entry-lifetime and configuration revision for a snapshot."""
        return self._entry_lifetime, self._monitor_revisions.get(monitor_id, 0)

    async def _async_commit_monitor_mutation(
        self,
        mutate: Callable[[dict[str, Any]], tuple[bool, Any]],
        *,
        action: str,
        monitor_id: str | None,
        bump_revision: bool,
        on_published: Callable[[Any], None] | None = None,
    ) -> Any:
        """Serialize, stage, persist, then publish and notify in committed order.

        Waiting for the lock is cancellable and publishes nothing. Once the
        lock is held, staging -> save -> in-memory publish -> notification runs
        in an owned task shielded from the caller: cancelling the caller stops
        it waiting but cannot abandon the commit or release the lock early.
        ``on_published(result)`` runs synchronously inside that transaction, so
        events observe exactly the committed state and order.
        """
        await self._monitor_lock.acquire()

        async def commit() -> Any:
            try:
                staged = copy.deepcopy(self._data)
                changed, result = mutate(staged)
                if not changed:
                    return copy.deepcopy(result)
                await self._store.async_save(staged)
                self._data = staged
                if bump_revision and monitor_id is not None:
                    self._monitor_revisions[monitor_id] = (
                        self._monitor_revisions.get(monitor_id, 0) + 1
                    )
                    for listener in list(self._revision_listeners):
                        listener(monitor_id)
                self._notify_listeners()
                self._fire_monitors_updated(action, monitor_id)
                if on_published is not None:
                    on_published(copy.deepcopy(result))
                return copy.deepcopy(result)
            finally:
                self._monitor_lock.release()

        try:
            task = asyncio.get_running_loop().create_task(commit())
        except BaseException:
            self._monitor_lock.release()
            raise
        self._commit_tasks.add(task)
        task.add_done_callback(self._commit_tasks.discard)
        task.add_done_callback(consume_task_result)
        return await asyncio.shield(task)

    def async_add_revision_listener(
        self, listener: Callable[[str], None]
    ) -> Callable[[], None]:
        """Call ``listener(monitor_id)`` after each configuration/lifecycle commit."""
        self._revision_listeners.append(listener)

        def remove() -> None:
            if listener in self._revision_listeners:
                self._revision_listeners.remove(listener)

        return remove

    async def async_create_monitor(self, monitor: dict[str, Any]) -> dict[str, Any]:
        """Persist a new monitor record and notify listeners."""
        monitor_id = monitor.get("id")

        def mutate(staged: dict[str, Any]) -> tuple[bool, Any]:
            created = copy.deepcopy(monitor)
            created.setdefault("last_scan_attempt_at", None)
            created.setdefault("last_scan_status", "unknown")
            created.setdefault("last_scan_error", None)
            staged.setdefault("monitors", []).append(created)
            return True, created

        return await self._async_commit_monitor_mutation(
            mutate,
            action="created",
            monitor_id=monitor_id,
            bump_revision=True,
        )

    async def async_update_monitor(
        self, monitor_id: str, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Apply *updates* to the monitor identified by *monitor_id*.

        Returns the updated record, or None if the monitor was not found.
        """
        result_fields = {
            "last_scan_attempt_at",
            "last_scan_status",
            "last_scan_error",
            "last_scan_at",
            "last_cluster_count",
            "active_cluster_count",
            "active_clusters_summary",
            "last_resolved_clusters_summary",
            "scan_history",
            "last_scan_data_points",
            "last_anomaly_at",
        }
        # Renames don't invalidate detection results; every other
        # configuration/lifecycle field does.
        cosmetic_fields = {"name"}
        bump_revision = not set(updates).issubset(result_fields | cosmetic_fields)

        def mutate(staged: dict[str, Any]) -> tuple[bool, Any]:
            for monitor in staged.get("monitors", []):
                if monitor.get("id") == monitor_id:
                    monitor.update(copy.deepcopy(updates))
                    if bump_revision:
                        monitor["last_scan_status"] = "unknown"
                        monitor["last_scan_error"] = None
                    return True, monitor
            return False, None

        return await self._async_commit_monitor_mutation(
            mutate,
            action="updated",
            monitor_id=monitor_id,
            bump_revision=bump_revision,
        )

    async def async_commit_monitor_scan(
        self,
        monitor_id: str,
        captured_revision: tuple[str, int],
        build_updates: Callable[[dict[str, Any]], dict[str, Any] | None],
        on_published: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any] | None:
        """Commit scan data only while its copied configuration is still current.

        ``build_updates(current)`` receives a private copy of the committed
        monitor under the store lock and returns the fields to write (or None
        to skip). Returns the committed monitor, or None when the scan was
        superseded by a configuration/lifecycle change, a disable or a delete.
        """

        def mutate(staged: dict[str, Any]) -> tuple[bool, Any]:
            if captured_revision != self.get_monitor_revision(monitor_id):
                return False, None
            for monitor in staged.get("monitors", []):
                if monitor.get("id") != monitor_id:
                    continue
                if monitor.get("deleted_at") or not monitor.get("enabled", True):
                    return False, None
                updates = build_updates(copy.deepcopy(monitor))
                if updates is None:
                    return False, None
                monitor.update(copy.deepcopy(updates))
                return True, monitor
            return False, None

        return await self._async_commit_monitor_mutation(
            mutate,
            action="updated",
            monitor_id=monitor_id,
            bump_revision=False,
            on_published=on_published,
        )

    async def async_soft_delete_monitor(self, monitor_id: str) -> bool:
        """Soft-delete a monitor by stamping ``deleted_at`` with the current time.

        The record is retained (so it can be restored) but excluded from the
        active monitor list. Returns True if the monitor was found.
        """
        deleted_at = datetime.now(UTC).isoformat()

        def mutate(staged: dict[str, Any]) -> tuple[bool, Any]:
            for monitor in staged.get("monitors", []):
                if monitor.get("id") == monitor_id:
                    monitor["deleted_at"] = deleted_at
                    return True, True
            return False, False

        return await self._async_commit_monitor_mutation(
            mutate,
            action="deleted",
            monitor_id=monitor_id,
            bump_revision=True,
        )

    async def async_restore_monitor(self, monitor_id: str) -> dict[str, Any] | None:
        """Restore a soft-deleted monitor by clearing its ``deleted_at`` stamp.

        Returns the restored record, or None if the monitor was not found.
        """

        def mutate(staged: dict[str, Any]) -> tuple[bool, Any]:
            for monitor in staged.get("monitors", []):
                if monitor.get("id") == monitor_id:
                    monitor["deleted_at"] = None
                    monitor["last_scan_status"] = "unknown"
                    monitor["last_scan_error"] = None
                    return True, monitor
            return False, None

        return await self._async_commit_monitor_mutation(
            mutate,
            action="restored",
            monitor_id=monitor_id,
            bump_revision=True,
        )

    async def async_delete_monitor(self, monitor_id: str) -> bool:
        """Permanently remove the monitor identified by *monitor_id*.

        This is the physical purge: the record is dropped from the store (used
        by ``monitors/purge`` to empty the trash). Soft-delete lives in
        :meth:`async_soft_delete_monitor`.

        Returns True if the monitor was found and deleted.
        """

        def mutate(staged: dict[str, Any]) -> tuple[bool, Any]:
            monitors = staged.get("monitors", [])
            kept = [m for m in monitors if m.get("id") != monitor_id]
            if len(kept) == len(monitors):
                return False, False
            staged["monitors"] = kept
            return True, True

        return await self._async_commit_monitor_mutation(
            mutate,
            action="deleted",
            monitor_id=monitor_id,
            bump_revision=True,
        )

    @staticmethod
    def purge_expired_trash(
        monitors: list[dict[str, Any]],
        now: datetime,
        retention_days: int = MONITOR_TRASH_RETENTION_DAYS,
    ) -> list[dict[str, Any]]:
        """Return *monitors* with expired soft-deleted records dropped.

        Mirrors :meth:`prune_dismissed_windows`: time is injected via *now* so
        this is unit-testable without clock mocking. Active records (no
        ``deleted_at``) are always kept. A soft-deleted record is dropped only
        when its ``deleted_at`` is older than *retention_days*. A record whose
        ``deleted_at`` cannot be parsed is kept (non-destructive).
        """
        cutoff = now - timedelta(days=retention_days)
        kept: list[dict[str, Any]] = []
        for m in monitors:
            deleted_at = m.get("deleted_at")
            if not deleted_at:
                kept.append(m)  # active — never purged
                continue
            try:
                del_dt = datetime.fromisoformat(deleted_at)
            except (ValueError, TypeError):
                kept.append(m)  # malformed — keep rather than lose data
                continue
            if del_dt.tzinfo is None:
                del_dt = del_dt.replace(tzinfo=UTC)
            if del_dt >= cutoff:
                kept.append(m)
        return kept

    @staticmethod
    def prune_dismissed_windows(monitor: dict[str, Any], now: datetime) -> None:
        """Remove expired dismissed windows from *monitor* (mutates in-place)."""
        kept = []
        for w in monitor.get("dismissed_windows", []):
            expires_at = w.get("expires_at")
            if expires_at is None:
                kept.append(w)  # permanent — never expires
                continue
            try:
                exp_dt = datetime.fromisoformat(expires_at)
            except ValueError:
                continue  # malformed — drop it
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=UTC)
            if now < exp_dt:
                kept.append(w)
        monitor["dismissed_windows"] = kept

    async def async_dismiss_window(
        self,
        monitor_id: str,
        start_ms: int,
        end_ms: int,
        expires_at: str | None,
    ) -> dict[str, Any] | None:
        """Add a dismissal window to a monitor.

        *expires_at* is an ISO datetime string, or None for a permanent dismissal.
        Returns the updated monitor record, or None if the monitor was not found.
        """
        window: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "start_ms": start_ms,
            "end_ms": end_ms,
            "dismissed_at": datetime.now(UTC).isoformat(),
            "expires_at": expires_at,
        }

        def mutate(staged: dict[str, Any]) -> tuple[bool, Any]:
            for monitor in staged.get("monitors", []):
                if monitor.get("id") == monitor_id:
                    monitor.setdefault("dismissed_windows", []).append(window)
                    return True, monitor
            return False, None

        return await self._async_commit_monitor_mutation(
            mutate,
            action="dismissed",
            monitor_id=monitor_id,
            bump_revision=False,
        )

    async def async_undismiss_window(
        self, monitor_id: str, window_id: str
    ) -> dict[str, Any] | None:
        """Remove a dismissal window by ID from a monitor.

        Returns the updated monitor record, or None if the monitor was not found.
        """

        def mutate(staged: dict[str, Any]) -> tuple[bool, Any]:
            for monitor in staged.get("monitors", []):
                if monitor.get("id") != monitor_id:
                    continue
                windows = monitor.get("dismissed_windows", [])
                kept = [w for w in windows if w.get("id") != window_id]
                changed = len(kept) < len(windows)
                monitor["dismissed_windows"] = kept
                return changed, monitor
            return False, None

        return await self._async_commit_monitor_mutation(
            mutate,
            action="undismissed",
            monitor_id=monitor_id,
            bump_revision=False,
        )

    @staticmethod
    def append_scan_history(
        monitor: dict[str, Any],
        scan_time_iso: str,
        count: int,
        max_entries: int = MONITOR_SCAN_HISTORY_MAX,
    ) -> None:
        """Append a scan result to the monitor's ring buffer (mutates in-place)."""
        history: list[dict[str, Any]] = monitor.setdefault("scan_history", [])
        history.append({"t": scan_time_iso, "count": count})
        if len(history) > max_entries:
            monitor["scan_history"] = history[-max_entries:]
