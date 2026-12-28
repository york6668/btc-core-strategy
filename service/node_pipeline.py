"""Read the existing local scheduler and the exact last completed business result."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/btc-core-strategy/scripts'))
from node_config import load
from run_usage import automation_roots, source_connection, timestamp


def registrations(config, now):
    identity = config['automation_id']
    with source_connection(config['codex_automations_db']) as conn:
        row = conn.execute('SELECT status,rrule,last_run_at,next_run_at FROM automations WHERE id=?',
                           (identity,)).fetchone()
        history = conn.execute('SELECT thread_id,created_at FROM automation_runs WHERE automation_id=? '
                               'ORDER BY created_at DESC LIMIT 3', (identity,)).fetchall()
    if not row or row[0] != 'ACTIVE':
        return ['SCHEDULE_NOT_ACTIVE'], {}
    if not history or not row[2] or not row[3]:
        return ['SCHEDULE_EVIDENCE_MISSING'], {}
    parts = dict(q.split('=', 1) for q in row[1].removeprefix('RRULE:').split(';'))
    if parts.get('FREQ') != 'HOURLY' or int(parts.get('INTERVAL', 1)) != 1:
        return ['SCHEDULE_CADENCE_CHANGED'], {}
    errors, selected = [], {}
    # A native trigger is not a completed run. During the current analysis
    # check the preceding completed decision and the current pin separately.
    if not 0 <= now - timestamp(history[0][1]) <= 5400 or timestamp(row[3]) <= now:
        errors.append('SCHEDULE_STALE')
    if abs(timestamp(history[0][1]) - timestamp(row[2])) > 60:
        errors.append('SCHEDULE_IDENTITY_MISMATCH')
    root = Path(config['release_root'])
    for ref, created in history:
        path = root / 'runs' / (hashlib.sha256(ref.encode()).hexdigest() + '.json')
        if not path.is_file() or path.is_symlink():
            errors.append('REGISTERED_RUN_NOT_BOUND')
            break
        record = json.loads(path.read_bytes())
        if (record.get('run_id') != ref or not re.fullmatch('[a-f0-9]{40}', record.get('commit', ''))
                or not any(item.get('automation_id') == identity and item.get('root_thread_id') == ref
                           for item in record.get('native_contexts', []))):
            errors.append('RUN_IDENTITY_MISMATCH')
            break
        start = timestamp(record['started_at'])
        if not timestamp(created) <= start <= now:
            errors.append('RUN_TIME_MISMATCH')
        if any(item.get('root_thread_id') == ref and item.get('automation_id') == identity
               and 'registered_ms' in item and item['registered_ms'] != round(timestamp(created) * 1000)
               for item in record['native_contexts']):
            errors.append('RUN_REGISTRATION_MISMATCH')
        if record.get('status') == 'ACTIVE':
            if 'active_ref' in selected or record['commit'] != (root / 'current').resolve().name:
                errors.append('ACTIVE_PIN_CONFLICT')
                break
            selected['active_ref'] = ref
            continue
        if record.get('status') == 'FINISHED' and record.get('finished_at'):
            finish = timestamp(record['finished_at'])
            if start <= finish <= now and now - finish <= 5400:
                selected['run_ref'] = ref
                break
        errors.append('COMPLETED_RUN_UNAVAILABLE')
        break
    if 'run_ref' not in selected and not errors:
        errors.append('COMPLETED_RUN_UNAVAILABLE')
    return errors, selected


def query(config, method, params):
    core = Path(config['release_root']) / 'bin/btc-core'
    process = subprocess.run([str(core), 'data'], capture_output=True, timeout=30,
                             input=json.dumps({'method': method, 'params': params}).encode())
    answer = json.loads(process.stdout)
    if process.returncode or answer.get('ok') is not True:
        raise ValueError('unavailable business receipt')
    return answer['result']


def compare_day(day, registered, window):
    """Compare the complete native roster, including runs without a service operation."""
    start = datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=timezone(timedelta(hours=9)))
    begin = round(start.timestamp() * 1000)
    end = round((start + timedelta(days=1)).timestamp() * 1000)
    if (window.get('day') != day or window.get('timezone') != 'Asia/Tokyo'
            or round(timestamp(window['start']) * 1000) != begin
            or round(timestamp(window['end_exclusive']) * 1000) != end):
        raise ValueError('unexpected acceptance window')
    expected = {}
    for ref, created in registered.items():
        if created is None:
            raise ValueError('ambiguous native registration')
        instant = round(timestamp(created) * 1000)
        if begin <= instant < end:
            expected[ref] = instant
    observed = {entry['run_ref']: entry for entry in window['runs']}
    if len(observed) != len(window['runs']):
        raise ValueError('duplicate run in acceptance window')
    gaps = {}
    for ref in sorted(set(expected) | set(observed)):
        if ref not in observed:
            gaps[ref] = ['MISSING_BUSINESS_RUN']
        elif ref not in expected:
            gaps[ref] = ['MISSING_REGISTRATION']
        else:
            item = observed[ref]
            faults = list(item['gaps'])
            if item['registered_ms'] != expected[ref]:
                faults.append('TRIGGER_TIME_MISMATCH')
            if not item['natural']:
                faults.append('NOT_NATURAL')
            if faults:
                gaps[ref] = faults
    points = [begin, *sorted(expected.values()), end]
    longest = max(y - x for x, y in zip(points, points[1:]))
    errors = []
    if not expected or longest > 5400000:
        errors.append('SCHEDULE_STALE')
    if gaps:
        errors.append('INCOMPLETE_OR_UNMATCHED_RUNS')
    return {'day': day, 'registered': len(expected), 'observed': len(observed),
            'longest_interval_seconds': longest / 1000, 'gaps': gaps, 'errors': errors}


def daily(config, day):
    registry = {}
    automation_roots(config['codex_automations_db'], config['automation_id'], registrations=registry)
    return compare_day(day, registry, query(config, 'acceptance.window', {'day': day}))


def check(config, now):
    try:
        errors, refs = registrations(config, now)
    except PermissionError:
        return ['NATIVE_REGISTRY_ACCESS_DENIED']
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        return ['NATIVE_REGISTRY_UNAVAILABLE']
    if 'run_ref' not in refs:
        return errors
    try:
        result = query(config, 'pipeline.status', refs)
        if result.get('run_ref') != refs['run_ref']:
            errors.append('BUSINESS_RECEIPT_MISMATCH')
        if not isinstance(result['errors'], list) or not all(
                isinstance(code, str) and re.fullmatch('[A-Z_]+', code) for code in result['errors']):
            raise ValueError('invalid error envelope')
        return errors + result['errors']
    except (OSError, KeyError, TypeError, ValueError, subprocess.TimeoutExpired):
        return errors + ['BUSINESS_RECEIPT_UNAVAILABLE']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', help='compare a full JST acceptance day with its original native triggers')
    args = parser.parse_args()
    if args.day:
        evidence = daily(load(), args.day)
        print(json.dumps(evidence))
        raise SystemExit(int(bool(evidence['errors'])))
    problems = check(load(), time.time())
    print(','.join(problems) if problems else 'OK')
    raise SystemExit(int(bool(problems)))
