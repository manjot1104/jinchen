"""Daily counts, last successful Jinchen call, and Support message log helpers."""

from datetime import date, datetime
import json
from pathlib import Path

from connector.poc import OUTBOUND_KINDS


def _to_local_naive(dt):
    if dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


def _parse_ts(stamp):
    if isinstance(stamp, datetime):
        return _to_local_naive(stamp)
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    text = stamp.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return _to_local_naive(datetime.fromisoformat(text))
    except ValueError:
        return None


def _parse_day(day, clock):
    if day is None:
        return _to_local_naive(clock()).date()
    if isinstance(day, datetime):
        return _to_local_naive(day).date()
    if isinstance(day, date):
        return day
    if isinstance(day, str):
        parsed = _parse_ts(day)
        if parsed is not None:
            return parsed.date()
        return date.fromisoformat(day.strip())
    raise ValueError("day must be a date, datetime, or ISO date string.")


def _row_identity(row, index):
    if row.repeat_key:
        return row.repeat_key
    if row.ref:
        return f"{row.ref}|{row.work_order}|{row.kind}"
    if row.attempt_id:
        return f"attempt:{row.attempt_id}|{row.work_order}|{row.kind}"
    return f"row:{index}"


COUNTED_STATUSES = ("Posted", "Business Rejected", "Dead")


def daily_counts(connector, day=None):
    """Return per-day deduplicated totals for Posted, Business Rejected, and Dead."""
    target_day = _parse_day(day, connector.clock)
    latest_by_identity = {}
    for idx, row in enumerate(connector.log):
        dt = _parse_ts(row.timestamp)
        if dt is None or dt.date() != target_day:
            continue
        latest_by_identity[_row_identity(row, idx)] = row.status

    counts = {status: 0 for status in COUNTED_STATUSES}
    for status in latest_by_identity.values():
        if status in counts:
            counts[status] += 1

    return {
        "date": target_day.isoformat(),
        "Posted": counts["Posted"],
        "Business Rejected": counts["Business Rejected"],
        "Dead": counts["Dead"],
    }


def last_successful_jinchen_call(connector):
    """Return the timezone-aware ISO timestamp of the latest successful call to Jinchen, or ''."""
    candidates = []
    explicit = getattr(connector, "last_jinchen_call", "")
    if explicit:
        parsed = _parse_ts(explicit)
        if parsed is not None:
            candidates.append((parsed, explicit))

    for row in connector.log:
        is_outbound = row.direction == "ERPNext to Jinchen" or row.kind in OUTBOUND_KINDS
        if not is_outbound:
            continue
        if row.status in ("Sent", "Posted") and row.timestamp:
            parsed = _parse_ts(row.timestamp)
            if parsed is not None:
                stamp = row.timestamp
                dt_raw = datetime.fromisoformat(stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp)
                if dt_raw.tzinfo is None:
                    stamp = dt_raw.astimezone().isoformat(timespec="seconds")
                candidates.append((parsed, stamp))

    if not candidates:
        return ""
    return max(candidates, key=lambda item: item[0])[1]


def message_log_rows(connector, work_order=None):
    """Return Support-friendly message log rows from connector.log, optionally filtered by exact work_order."""
    wo_filter = work_order.strip() if isinstance(work_order, str) else ""
    first_seen = {}
    rows = []
    for idx, row in enumerate(connector.log):
        key = _row_identity(row, idx)
        if key not in first_seen:
            first_seen[key] = row.timestamp or ""
        if wo_filter and row.work_order != wo_filter:
            continue
        detail = row.document or row.code or row.status
        rows.append({
            "row": idx,
            "message_id": row.ref or row.attempt_id or f"row-{idx}",
            "work_order": row.work_order,
            "operation": row.kind,
            "direction": row.direction,
            "status": row.status,
            "code": row.code,
            "document": row.document,
            "attempts": row.attempts,
            "created_at": first_seen[key],
            "updated_at": row.timestamp or "",
            "detail": detail,
        })
    return rows
