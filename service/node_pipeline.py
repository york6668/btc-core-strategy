"""Read the existing local scheduler and the exact last completed business result."""
from __future__ import annotations

import argparse
from collections import Counter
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
    from btc_node.acceptance import roster
    expected, preceding, following = {}, None, None
    for ref, created in registered.items():
        if created is None:
            raise ValueError('ambiguous native registration')
        instant = round(timestamp(created) * 1000)
        if instant < begin:
            preceding = max(preceding or instant, instant)
        elif instant >= end:
            following = min(following or instant, instant)
        else:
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
    # Do not hide a skipped native trigger by splitting its interval at midnight.
    points = [preceding or begin, *sorted(expected.values()), following or end]
    longest = max(y - x for x, y in zip(points, points[1:]))
    errors = []
    if not expected or longest > 5400000:
        errors.append('SCHEDULE_STALE')
    if gaps:
        errors.append('INCOMPLETE_OR_UNMATCHED_RUNS')
    return {'day': day, 'registered': len(expected), 'observed': len(observed),
            'native_roster': roster(day, expected) if 'SCHEDULE_STALE' not in errors else None,
            'longest_interval_seconds': longest / 1000, 'gaps': gaps, 'errors': errors}


def _release_usage(groups, observed, summarize):
    """Separate installations without moving failed work into the successful sample."""
    fields = ('model_roundtrips', 'elapsed_seconds', 'total_tokens', 'wait_seconds', 'failed_calls',
              'not_submitted_calls', 'rejected_calls', 'unknown_calls', 'cut_calls')

    def metric(values, count):
        if values['known_runs'] != count:
            return None
        return values['median'] if count == 1 else [values['median'], values['p95']]

    result = []
    for name, items in sorted(groups.items()):
        versions = {}
        for item in items:
            commit = observed[item['root_thread_id']].get('release')
            if not isinstance(commit, str) or not re.fullmatch('[a-f0-9]{40}', commit):
                commit = None
            versions.setdefault(commit, []).append(item)
        for commit, rows in versions.items():
            sample = summarize(rows)
            result.append({'release': commit, 'group': name, 'runs': len(rows),
                           **{k: metric(sample[k], len(rows)) for k in fields}})
    return result


def daily_usage(config, registry, window, comparison, baseline=None):
    """Count a cross-midnight family once, on its registration date.

    Keep total observed costs separate from the distribution of complete
    business decisions. No incomplete decision can make the median look better.
    """
    import run_usage as usage
    begin, end = timestamp(window['start']), timestamp(window['end_exclusive'])
    roots = {ref for ref, when in registry.items() if begin <= timestamp(when) < end}
    if not roots:
        return {'status': 'UNAVAILABLE', 'reason': 'NO_REGISTERED_RUNS'}
    try:
        db = usage.usage_database(configured=config.get('codex_state_db'))
        # An active late run must stay incomplete until its final response.
        raw = usage.audit(db, begin, time.time(), roots)
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        return {'status': 'UNAVAILABLE', 'reason': type(exc).__name__}
    observed = {r['run_ref']: r for r in window['runs']}
    eligible, excluded = [], {}
    turns = {c['thread_id']: c['native_turns'] for c in raw['thread_costs'] if c['role'] == 'main'}
    for ref in sorted(roots):
        item = observed.get(ref, {})
        if ref in comparison['gaps'] or not item.get('finished_at'):
            excluded[ref] = 'BUSINESS_EVIDENCE_INCOMPLETE'
            continue
        finish = timestamp(item['finished_at'])
        families = [v for v in raw['runs'] if v['root_thread_id'] == ref
                    and timestamp(v['started_at']) <= finish <= timestamp(v['completed_at'])]
        # Several turns in the same thread can include a failed attempt.
        # Keep their total but never count just the successful retry.
        attempts = [t for t in turns.get(ref, ()) if t.get('started_at') and timestamp(t['started_at']) <= finish]
        if len(families) != 1 or len(attempts) != 1:
            excluded[ref] = 'UNVERIFIED_NATIVE_TURN'
            continue
        eligible.extend(families)
    groups = {}
    for row in eligible:
        group = '/'.join((row['model'] or 'UNKNOWN', row['effort'] or 'UNKNOWN', row['stratum']))
        groups.setdefault(group, []).append(row)
    complete = {'groups': {name: usage.summarize(items) for name, items in groups.items()}}
    status = ('COMPLETE' if not excluded and not comparison['errors']
              and raw['coverage']['status'] == 'COMPLETE_LOCAL_SCOPE' else 'PARTIAL')
    # A model turn may have finished normally even if the service never
    # adopted the decision or confirmed delivery. Keep that cost visible
    # without counting it twice or admitting it to the successful sample.
    omitted = [r for r in raw['thread_costs'] if r['root_thread_id'] in excluded]
    signals = raw['recurrence_signals']
    return {'status': status, **complete, 'business_runs': len(eligible), 'excluded': excluded,
            'by_release': _release_usage(groups, observed, usage.summarize),
            'excluded_costs': {'measured_roots': len({r['root_thread_id'] for r in omitted}),
                               'measured_threads': len(omitted),
                               'subset_of_all': {k: v for k, v in usage.summarize(omitted).items()
                                                 if k != 'completed_runs'}},
            'recurrence_signals': {name: signals.get(name) for name in
                                   ('rework', 'repeated_errors', 'wait_calls', 'short_wait_calls',
                                    'short_exec_calls', 'short_exec_yields', 'cut_calls', 'compactions')},
            'scope': 'Trigger date in Japan. Registered threads and descendants through read time. '
                     'Excluded trigger costs are a subset of observed threads, independent of model completion. '
                     'No excluded work in business distributions. Cached input counted once.',
            'observed_costs': raw['cost_totals'], 'ordinary_target': usage.absolute_target(complete),
            'comparison': usage.compare(complete, baseline or {}),
            'baseline': 'SUPPLIED' if baseline is not None else 'NOT_SUPPLIED'}


def daily(config, day, baseline=None, *, review=False):
    registry = {}
    automation_roots(config['codex_automations_db'], config['automation_id'], registrations=registry)
    window = query(config, 'acceptance.window', {'day': day})
    comparison = compare_day(day, registry, window)
    comparison['usage'] = daily_usage(config, registry, window, comparison, baseline)
    if review:
        return window, comparison
    comparison['maintenance'] = window.get('maintenance')
    comparison['host_capacity'] = window.get('host_capacity')
    comparison['complete_receipts'] = len(window.get('complete_receipts', ()))
    return comparison


def _delivery_observations(window):
    """Reconcile notices by original report within the registered runs. Never infer a read."""
    feedback, visibility = Counter(), Counter()
    linked, visible = [], {}
    for row in window['runs']:
        stages, ref = row['stages'], row['run_ref']
        feedback[stages.get('assess_feedback', {}).get('outcome') or 'MISSING'] += 1
        for report, receipt in stages.get('record_delivery', {}).get('reports', {}).items():
            if receipt.get('link') and receipt.get('status') == 'DELIVERED':
                linked.append((ref, report, receipt))
        for report, notice in stages.get('notification', {}).get('reports', {}).items():
            if notice.get('status') == 'NOTICE_VISIBLE' and type(notice.get('at_ms')) is int:
                visible.setdefault(report, {})[ref] = notice['at_ms']
    for ref, report, receipt in linked:
        start = receipt.get('at_ms')
        matches = {key for key, at in visible.get(report, {}).items() if type(start) is int and at >= start}
        visibility['same_run' if ref in matches else 'other_run' if matches else 'not_matched'] += 1
    complete = set(window['complete_receipts'])
    links = {receipt['link'] for _, _, receipt in linked}
    return {'feedback_runs': dict(feedback), 'linked_records': len(linked), 'distinct_links': len(links),
            'visible_notices': {key: visibility[key] for key in ('same_run', 'other_run', 'not_matched')},
            'other_visible_reports': len(visible.keys() - {report for _, report, _ in linked}),
            'complete_from_these_runs': len(complete & links), 'complete_outside_these_links': len(complete - links)}


def day_packet(config, day, run):
    """Build one bounded human-readable view and its exact node evidence from the same inputs."""
    from btc_node.acceptance import daily_scope, daily_revision
    path = Path(config['release_root']) / 'maintenance' / 'usage-baseline.json'
    raw = path.read_bytes() if path.is_file() and not path.is_symlink() else None
    window, audit = daily(config, day, json.loads(raw) if raw else None, review=True)
    if any(row.get('active') for row in window['runs']):
        raise ValueError('wait for the registered cross-midnight run, no daily review yet')
    if raw:
        audit['baseline_digest'] = hashlib.sha256(raw).hexdigest()
    usage = audit['usage']
    revision = daily_revision(window, audit)
    review = {'run_ref':run['run_id'], 'release':run['commit'], 'revision':revision, 'comparison':audit}
    def select(source, *keys):
        return {k:source[k] for k in keys if k in source}
    groups = {}
    for name, row in usage.get('groups', {}).items():
        compared = usage['comparison'][name]
        groups[name] = {**select(row, 'completed_runs', 'model_roundtrips', 'elapsed_seconds', 'total_tokens',
                                  'uncached_input_and_output_tokens', 'wait_calls', 'wait_seconds', 'cut_calls',
                                  'failed_calls', 'not_submitted_calls', 'rejected_calls', 'unknown_calls'),
                        'change': compared['medians']['total_tokens'],
                        **select(compared, 'comparison_status', 'relative_target_met', 'ordinary_roundtrips')}
    maintenance = window.get('maintenance') or {}
    capacity = window.get('host_capacity') or {}
    packet = {'day': day, **select(review, 'run_ref','release','revision'),
              **select(audit, 'registered','observed','longest_interval_seconds','errors','baseline_digest'),
              'missing_registrations_or_runs': [v for v in audit['gaps'].values()
                                               if 'MISSING_BUSINESS_RUN' in v or 'MISSING_REGISTRATION' in v],
              'complete_receipts': len(window['complete_receipts']),
              'delivery': _delivery_observations(window),
              **daily_scope(window, audit),
              'maintenance': {**select(maintenance, 'state','verification','removed','selection','recovery'),
                              **select(maintenance.get('capacity') or {}, 'allocated_file_bytes_status')},
              'host_capacity': select(capacity, 'growth_status','net_growth_bytes','comparison_day','measured_at'),
              'usage': {**select(usage, 'status','reason','baseline','business_runs','recurrence_signals','by_release'),
                        'groups': groups, 'excluded': list(usage.get('excluded', {}).values()),
                        'observed': (usage.get('observed_costs') or {}).get('all')}}
    return packet, review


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
    parser.add_argument('--baseline', type=Path, help='original frozen usage evidence for --day')
    args = parser.parse_args()
    if args.baseline and not args.day:
        parser.error('--baseline requires --day')
    if args.day:
        baseline = json.loads(args.baseline.read_bytes()) if args.baseline else None
        evidence = daily(load(), args.day, baseline)
        print(json.dumps(evidence))
        raise SystemExit(int(bool(evidence['errors'])))
    problems = check(load(), time.time())
    print(','.join(problems) if problems else 'OK')
    raise SystemExit(int(bool(problems)))
