"""Validate requests to repeat completed XY_SCAN executions."""
from gelp.cloud.firestore.sequence_run import parse_sequence_run_id


def first_unrecoverable_step(data):
    identity = parse_sequence_run_id(data['sequence_run_id'])
    if identity['sequence_name'] != 'XY_SCAN':
        raise ValueError('This completed sequence cannot be resumed')
    blocks = data.get('blocks') or []
    if data.get('status') != 'completed' or data.get('next_index') != len(blocks):
        raise ValueError('The completed sequence state has changed')
    cloud = data.get('cloud_reconciliation') or {}
    steps = cloud.get('resume_steps')
    if cloud.get('status') != 'pending' or not isinstance(steps, list) or not steps:
        raise ValueError('No locally unrecoverable spectra have been confirmed for this completed sequence')
    if any(type(index) is not int or not 0 <= index < len(blocks) or
           str(blocks[index].get('type', '')).strip().lower() != 'measurement'
           for index in steps):
        raise ValueError('Invalid affected step metadata; recheck cloud recovery')
    return min(steps)


def suggested_resume_step(data):
    """Resume after the last cloud-verified measurement before missing data."""
    missing = first_unrecoverable_step(data)
    blocks = data['blocks']
    verified = data['cloud_reconciliation'].get('verified_steps')
    if not isinstance(verified, list) or any(
        type(index) is not int or not 0 <= index < len(blocks)
        or str(blocks[index].get('type', '')).strip().lower() != 'measurement'
        or not data.get('steps', {}).get(str(index), {}).get('completed')
        for index in verified
    ):
        raise ValueError('Invalid verified step metadata; recheck cloud recovery')
    preceding = [index for index in verified if index < missing]
    if not preceding:
        return 0
    return max(preceding) + 1


def recheck_recovery(original, fresh, selected_index):
    """Reject stale decisions before invalidating a registry entry or starting."""
    previous, current = original.data, fresh.data
    if previous.get('sequence_run_id') != current.get('sequence_run_id'):
        raise ValueError('The recovery identity changed; reopen Resume Sequence')
    if (previous.get('status') != current.get('status') or
            previous.get('next_index') != current.get('next_index') or
            previous.get('blocks') != current.get('blocks')):
        raise ValueError('The recovery changed; reopen Resume Sequence')
    if current.get('status') == 'completed':
        old_first = first_unrecoverable_step(previous)
        new_first = first_unrecoverable_step(current)
        if (previous['cloud_reconciliation'].get('resume_steps') !=
                current['cloud_reconciliation'].get('resume_steps') or old_first != new_first or
                previous['cloud_reconciliation'].get('verified_steps') !=
                current['cloud_reconciliation'].get('verified_steps')):
            raise ValueError('Cloud recovery status changed; reopen Resume Sequence')
        if selected_index != suggested_resume_step(current):
            raise ValueError('Resume point changed; reopen Resume Sequence')
    elif not 0 <= selected_index <= current['next_index']:
        raise ValueError('Invalid recovery step')
    if original.position_at(selected_index) != fresh.position_at(selected_index):
        raise ValueError('The recorded position changed; reopen Resume Sequence')
    return fresh


def route_state_before(data, resume_index, *, parse_pump_targets, parse_valves, required_valves):
    """Reconstruct the last explicitly commanded state, without hardware access.

    Values are collected once while walking backward. Unknown states remain
    unknown; no default for a valve, pump, or MPV is inferred.
    """
    blocks = data['blocks']
    if not 0 <= resume_index <= len(blocks):
        raise ValueError('Invalid route reconstruction position')
    pumps = mpv = None
    valves, sources = {}, {}
    required_valves = set(required_valves)
    for index in range(resume_index - 1, -1, -1):
        block = blocks[index]
        if not data.get('steps', {}).get(str(index), {}).get('completed'):
            raise ValueError(f'Cannot reconstruct route: step {index + 1} was not completed')
        block_type = str(block.get('type') or '').strip().lower()
        if block_type == 'chronogram':
            raise ValueError(f'Cannot reconstruct route across chronogram step {index + 1}')
        if block_type != 'pump_stop':
            raw_mpv = block.get('multiple_valve_position')
            if mpv is None and raw_mpv not in ('', None):
                try:
                    value = float(raw_mpv)
                except (TypeError, ValueError):
                    raise ValueError(f'Invalid MPV position at step {index + 1}') from None
                if not value.is_integer() or not 1 <= value <= 6:
                    raise ValueError(f'Invalid MPV position at step {index + 1}')
                mpv = int(value)
                sources['mpv'] = index
        if pumps is None:
            if block_type == 'pump_stop':
                pumps = {}
                sources['pumps'] = index
            else:
                parsed = parse_pump_targets(block)
                if parsed is not None:
                    pumps = parsed
                    sources['pumps'] = index
        values = parse_valves(block.get('individual_valves'))
        for valve, value in values.items():
            if valve in required_valves and valve not in valves:
                valves[valve] = value
                sources[f'valve_{valve}'] = index
        if pumps is not None and mpv is not None and required_valves <= valves.keys():
            break
    missing = []
    if pumps is None:
        missing.append('pump state')
    if mpv is None:
        missing.append('MPV position')
    missing.extend(f'individual valve {valve}' for valve in sorted(required_valves - valves.keys()))
    return {'pumps': pumps, 'mpv': mpv, 'valves': valves, 'sources': sources, 'missing': missing}


def route_plan(data, resume_index, *, parse_pump_targets, parse_valves, required_valves):
    """Find the last pump block that established the reconstructed route.

    The result is review evidence only and must not operate hardware. A complete
    plan requires an explicit duration and the same known route at that block.
    """
    import math

    kwargs = dict(parse_pump_targets=parse_pump_targets, parse_valves=parse_valves,
                  required_valves=required_valves)
    target = route_state_before(data, resume_index, **kwargs)
    target['stabilization'] = None
    if target['missing']:
        return target
    for index in range(resume_index - 1, -1, -1):
        block = data['blocks'][index]
        if str(block.get('type') or '').strip().lower() != 'pump':
            continue
        candidate = route_state_before(data, index + 1, **kwargs)
        if candidate['missing'] or any(candidate[key] != target[key]
                                        for key in ('pumps', 'mpv', 'valves')):
            continue
        raw = block.get('duration_s')
        if raw in ('', None) or isinstance(raw, bool):
            break
        try:
            seconds = float(raw)
        except (TypeError, ValueError):
            break
        if not math.isfinite(seconds) or seconds < 0:
            break
        target['stabilization'] = {'source_step': index, 'duration_s': seconds}
        return target
    target['missing'].append('duration of the last pump block that established this route')
    return target


def make_resume_plan(data):
    """Pin the completed attempts whose acquisitions may be skipped on replay."""
    import hashlib
    import json

    suggested_resume_step(data)
    steps = sorted(set(data['cloud_reconciliation']['verified_steps']))
    return {'verified_steps': steps,
            'step_digests': {str(i): hashlib.sha256(json.dumps(
                data['steps'][str(i)], sort_keys=True, separators=(',', ':'), allow_nan=False
            ).encode('utf-8')).hexdigest() for i in steps}}


def revalidate_resume_plan(recovery, *, bq_client=None, table=None):
    """Re-read every pinned spectrum after interruption; fail closed on errors."""
    import hashlib
    import json
    from gelp.cloud.bigquery.measurements import get_bigquery_client, table_path
    from gelp.cloud.bigquery.sequence_reconciliation import _query_points, spectrum_digest

    data = recovery.data
    plan = data.get('cloud_resume_plan')
    if not isinstance(plan, dict) or not isinstance(plan.get('verified_steps'), list):
        raise ValueError('Missing cloud resume plan')
    hashes = plan.get('step_digests')
    if not isinstance(hashes, dict):
        raise ValueError('Invalid cloud resume plan')
    captures = []
    seen = set()
    for index in plan['verified_steps']:
        if type(index) is not int or not 0 <= index < len(data['blocks']):
            raise ValueError('Invalid verified step in cloud resume plan')
        block = data['blocks'][index]
        step = data.get('steps', {}).get(str(index), {})
        digest = hashlib.sha256(json.dumps(step, sort_keys=True, separators=(',', ':'),
                                           allow_nan=False).encode('utf-8')).hexdigest()
        if (str(block.get('type') or '').strip().lower() != 'measurement'
                or not step.get('completed') or hashes.get(str(index)) != digest):
            raise ValueError(f'Previously verified step {index + 1} changed')
        repetitions = max(1, int(block.get('repetitions') or 1))
        items = [item for item in step.get('cloud_spectra', [])
                 if isinstance(item, dict) and item.get('attempt') == step.get('attempts')]
        if len(items) < repetitions:
            raise ValueError(f'Incomplete verified step {index + 1}')
        for capture in items[-repetitions:]:
            key = (capture.get('configuration_id'), capture.get('timestamp'))
            if (not isinstance(key[0], str) or not key[0] or type(key[1]) is not int
                    or key in seen or type(capture.get('point_count')) is not int
                    or capture['point_count'] <= 0 or not isinstance(capture.get('point_digest'), str)):
                raise ValueError(f'Invalid verified acquisition at step {index + 1}')
            seen.add(key)
            captures.append((index, capture))
    if not captures:
        if plan['verified_steps']:
            raise ValueError('No verified spectra to preserve')
        return set()
    client = bq_client or get_bigquery_client()
    table = table or table_path(client)
    for offset in range(0, len(captures), 8):
        batch = captures[offset:offset + 8]
        observed = _query_points(client, table, batch)
        for index, capture in batch:
            key = (capture['configuration_id'], capture['timestamp'])
            actual = observed.get(key, [])
            if not actual or spectrum_digest(actual) != (capture['point_count'], capture['point_digest']):
                raise ValueError(f'Previously verified spectrum at step {index + 1} changed or is incomplete')
    return set(plan['verified_steps'])


def preserved_dark_steps(recovery, resume_index, is_dark):
    """Check completed darks that replay would cross without recapturing them."""
    from gelp.hardware.spectrometers.stellar_spectrometer import dark_reference_path
    recovery.verify_darks()
    result, seen_keys = set(), set()
    for index, block in enumerate(recovery.data['blocks']):
        if str(block.get('type') or '').strip().lower() != 'measurement':
            continue
        step = recovery.data.get('steps', {}).get(str(index), {})
        dark = is_dark(block)
        raw_correction = block.get('dark_correction')
        correction = (str(raw_correction).strip().lower() in ('1', 'true', 'yes', 'on'))
        if not dark and (index < resume_index or not correction):
            continue
        if dark and not step.get('completed'):
            continue
        def number(key, default):
            value = block.get(key)
            return int(float(value)) if value not in ('', None) else default
        settings = {'wavelength': str(block.get('spectrometer')),
                    'inttime': number('integration_time_ms', 50),
                    'smooth': number('smooth', 0), 'xtiming': number('xtiming', 3)}
        filename = dark_reference_path(settings, recovery.dark_directory).name
        if dark and filename in seen_keys:
            raise ValueError('Multiple completed darks share one saved reference; cannot determine the correct replay reference')
        if dark:
            seen_keys.add(filename)
        if filename not in recovery.data.get('darks', {}):
            raise ValueError(f'The saved dark reference for step {index + 1} is unavailable')
        if dark and index >= resume_index:
            result.add(index)
    return result
