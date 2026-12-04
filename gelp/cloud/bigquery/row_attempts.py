"""Compact durable row-insertion intents, represented as half-open ranges."""


def split_row_id(row_id):
    measurement_id, index = row_id.rsplit(':', 1)
    if not measurement_id or not index.isdigit():
        raise ValueError('Invalid insertion row ID')
    return measurement_id, int(index)


def mark_submitted(attempts, row_ids):
    grouped = {}
    for row_id in row_ids:
        measurement_id, index = split_row_id(row_id)
        grouped.setdefault(measurement_id, []).append((index, index + 1))
    for measurement_id, new in grouped.items():
        ranges = sorted([tuple(pair) for pair in attempts.get(measurement_id, [])] + new)
        merged = []
        for start, end in ranges:
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(end, merged[-1][1])
            else:
                merged.append([start, end])
        attempts[measurement_id] = merged


def mark_rejected(attempts, row_ids):
    for row_id in row_ids:
        measurement_id, index = split_row_id(row_id)
        ranges = attempts.get(measurement_id, [])
        result = []
        for start, end in ranges:
            if not start <= index < end:
                result.append([start, end])
            else:
                if start < index:
                    result.append([start, index])
                if index + 1 < end:
                    result.append([index + 1, end])
        if result:
            attempts[measurement_id] = result
        else:
            attempts.pop(measurement_id, None)


def was_submitted(attempts, row_id):
    measurement_id, index = split_row_id(row_id)
    return any(start <= index < end for start, end in attempts.get(measurement_id, []))


def has_unconfirmed(attempts, confirmed, measurement_id):
    """Whether an insertion intent lacks a durably recorded response."""
    known = confirmed.get(measurement_id, [])
    for start, end in attempts.get(measurement_id, []):
        position = start
        for low, high in known:
            if high <= position:
                continue
            if low > position:
                break
            position = max(position, high)
            if position >= end:
                break
        if position < end:
            return True
    return False
