"""Read the existing local scheduler and the exact last completed business result."""
from __future__ import annotations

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
from run_usage import source_connection, timestamp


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


def check(config, now):
    try:
        errors, refs = registrations(config, now)
    except PermissionError:
        return ['NATIVE_REGISTRY_ACCESS_DENIED']
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        return ['NATIVE_REGISTRY_UNAVAILABLE']
    if 'run_ref' not in refs:
        return errors
    core = Path(config['release_root']) / 'bin/btc-core'
    try:
        process = subprocess.run([str(core), 'data'], capture_output=True, timeout=30,
                                 input=json.dumps({'method': 'pipeline.status', 'params': refs}).encode())
        answer = json.loads(process.stdout)
        if process.returncode or answer.get('ok') is not True:
            return errors + ['BUSINESS_RECEIPT_UNAVAILABLE']
        result = answer['result']
        if result.get('run_ref') != refs['run_ref']:
            errors.append('BUSINESS_RECEIPT_MISMATCH')
        if not isinstance(result['errors'], list) or not all(
                isinstance(code, str) and re.fullmatch('[A-Z_]+', code) for code in result['errors']):
            raise ValueError('invalid error envelope')
        return errors + result['errors']
    except (OSError, KeyError, TypeError, ValueError, subprocess.TimeoutExpired):
        return errors + ['BUSINESS_RECEIPT_UNAVAILABLE']


if __name__ == '__main__':
    problems = check(load(), time.time())
    print(','.join(problems) if problems else 'OK')
    raise SystemExit(int(bool(problems)))
