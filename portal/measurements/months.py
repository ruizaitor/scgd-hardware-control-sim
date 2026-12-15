"""Validate requested calendar months and construct Firestore range queries."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from google.cloud.firestore_v1.base_query import FieldFilter


def selected_month_ranges(args):
    """Return half-open UTC epoch-ms ranges, or None for legacy requests.

    Months are calendar months in an explicit IANA zone; each selected month
    produces a separate Firestore query so non-adjacent months do not read the
    intervening period. The current UI sends all three arguments together.
    """
    year_value, month_value, tz_value = (args.get(key) for key in ('year', 'months', 'timezone'))
    if year_value is None and month_value is None and tz_value is None:
        return None
    if not year_value or not month_value or not tz_value:
        raise ValueError('year, months, and timezone are required together')
    try:
        year = int(year_value)
        months = sorted(set(int(value) for value in month_value.split(',')))
        zone = ZoneInfo(tz_value)
    except (ValueError, TypeError, ZoneInfoNotFoundError) as exc:
        raise ValueError('Invalid year, months, or timezone') from exc
    if not 1970 <= year <= 9998 or not months or any(m < 1 or m > 12 for m in months):
        raise ValueError('Invalid year or months')
    ranges = []
    for month in months:
        start = datetime(year, month, 1, tzinfo=zone).astimezone(timezone.utc)
        end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=zone).astimezone(timezone.utc)
        ranges.append((int(start.timestamp() * 1000), int(end.timestamp() * 1000)))
    return ranges


def selected_snapshots(query, ranges, field='started_at_ms'):
    """Stream only requested calendar ranges; propagate missing-index errors."""
    if ranges is None:
        yield from query.stream()
        return
    for start, end in ranges:
        bounded = query.where(filter=FieldFilter(field, '>=', start)).where(
            filter=FieldFilter(field, '<', end))
        yield from bounded.stream()


def selected_sequence_snapshots(query, ranges, device_id, sequence_names):
    """Select direct-run configs by canonical run-id start timestamp.

    This uses run identity rather than config creation time: a configuration
    can be created after the run started, including in the following month.
    """
    if ranges is None:
        yield from query.stream()
        return
    from urllib.parse import quote
    prefix = quote(device_id, safe='') + '|'
    for name in sorted(sequence_names):
        seq_prefix = prefix + quote(name, safe='') + '|'
        for start, end in ranges:
            lower = seq_prefix + f'{start:013d}|'
            upper = seq_prefix + f'{end:013d}|'
            bounded = query.where(filter=FieldFilter('sequence_run_id', '>=', lower)).where(
                filter=FieldFilter('sequence_run_id', '<', upper))
            yield from bounded.stream()
