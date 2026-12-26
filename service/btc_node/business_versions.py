"""Daily business identifiers. Exact revision keys remain stable across readers, writers and recovery."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo

from .codec import Conflict
from .entities import KINDS, key

DAY = ZoneInfo('Asia/Tokyo')
DAILY = re.compile(r'v([0-9]{8})-(0[1-9]|[1-9][0-9]+)')
LEGACY = re.compile(r'v([1-9][0-9]*)')


def day_of(ms):
    return datetime.fromtimestamp(ms // 1000, DAY).strftime('%Y%m%d')


def _interval(date):
    start = datetime.strptime(date, '%Y%m%d').replace(tzinfo=DAY)
    return int(start.timestamp()) * 1000, int((start + timedelta(days=1)).timestamp()) * 1000


def label(ms, ordinal):
    if type(ordinal) is not int or ordinal < 1:
        raise ValueError('a daily revision starts at one')
    return f'v{day_of(ms)}-{ordinal:02d}'


def resolve(db, kind, object_id, value):
    """Convert either public alias into the original integer, scoped to one exact owner."""
    if type(value) is int:
        return value
    if isinstance(value, str) and (old := LEGACY.fullmatch(value)) and len(old[1]) <= 19 and int(old[1]) < 2 ** 63:
        return int(old[1])
    match = DAILY.fullmatch(value) if isinstance(value, str) else None
    if not match or len(match[2]) > 19 or int(match[2]) > 2 ** 63 - 1:
        raise ValueError('use an exact object and vYYYYMMDD-NN or an original revision')
    try:
        start, end = _interval(match[1])
    except (OverflowError, OSError, ValueError):
        raise ValueError('invalid Japan calendar date for a business revision') from None
    row = db.one('SELECT version FROM entity_versions WHERE entity_key=%s '
                 'AND recorded_ms>=%s AND recorded_ms<%s ORDER BY version LIMIT 1 OFFSET %s',
                 (key(kind, object_id), start, end, int(match[2]) - 1))
    if not row:
        raise Conflict('unknown daily revision for this object')
    return row['version']


def labels(db, revisions, *, expected_known=None):
    """Rank the actual writes, including revisions omitted by pagination and previous inactive editions."""
    wanted = {(key(kind, name), version) for kind, name, version in revisions}
    result = {}
    groups = defaultdict(int)
    pairs = sorted(wanted)
    for offset in range(0, len(pairs), 500):
        batch = pairs[offset:offset + 500]
        query = 'SELECT entity_key,version,recorded_ms,known_ms FROM entity_versions WHERE (entity_key,version) IN ('
        for row in db.rows(query + ','.join(['(%s,%s)'] * len(batch)) + ')',
                           tuple(v for pair in batch for v in pair)):
            owner, version, ms = row['entity_key'], row['version'], row['recorded_ms']
            if expected_known and (owner, version) in expected_known and row['known_ms'] != expected_known[owner, version]:
                # A restored review can carry a change from an older lineage. Do not attach
                # the coincidentally equal revision of a different object to that change.
                wanted.discard((owner, version))
                continue
            if version == 1:
                result[owner, version] = label(ms, 1)
            else:
                group = (owner, day_of(ms))
                groups[group] = max(groups[group], version)
    # Read just the relevant object-days. No per-item queries, full history transfer or SQL timezone dependency.
    days = sorted(groups)
    for offset in range(0, len(days), 100):
        args = [(k, *_interval(date), groups[k, date]) for k, date in days[offset:offset + 100]]
        where = ' OR '.join('(entity_key=%s AND recorded_ms>=%s AND recorded_ms<%s AND version<=%s)' for _ in args)
        counts = defaultdict(int)
        for row in db.rows('SELECT entity_key,version,recorded_ms FROM entity_versions WHERE ' + where
                           + ' ORDER BY entity_key,version', tuple(v for pair in args for v in pair)):
            owner, version, ms = row['entity_key'], row['version'], row['recorded_ms']
            date = day_of(ms)
            counts[owner, date] += 1
            if (owner, version) in wanted:
                result[owner, version] = label(ms, counts[owner, date])
    return result


def display(db, kind, name, version):
    return labels(db, [(kind, name, version)]).get((key(kind, name), version), f'v{version}')


def _references(value, changes=None):
    if isinstance(value, dict):
        name, kind = value.get('object_id'), value.get('kind')
        version = value.get('version', value.get('current_version'))
        if (isinstance(name, str) and 0 < len(name) <= 512 and isinstance(kind, str) and kind in KINDS
                and type(version) is int and 0 < version < 2 ** 63):
            yield kind, name, version
        if changes is not None and (kind == 'REVIEW' or 'review_ref' in value):
            # Both a REVIEW detail and an open condition may refer to the last change
            # in judgement. Later KEEP observations advance the latest review only.
            ref, body = ((value, value.get('payload')) if kind == 'REVIEW'
                         else (value.get('review_ref'), value.get('review')))
            if isinstance(ref, dict) and isinstance(body, dict) and ref.get('kind') == 'REVIEW':
                owner = ref.get('object_id')
                number, known = body.get('revision_review_version'), body.get('revision_reviewed_ms')
                if (isinstance(owner, str) and 0 < len(owner) <= 512 and type(known) is int
                        and type(number) is int and type(ref.get('version')) is int
                        and 0 < number < ref['version'] < 2 ** 63):
                    changes['REVIEW', owner, number] = known
        for child in value.values():
            if isinstance(child, (dict, list, tuple)):
                yield from _references(child, changes)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _references(child, changes)


def present(db, method, params, result):
    """Keep response labels outside the signed evidence, exact references and their stored bodies."""
    if not isinstance(result, dict):
        return result
    if method in ('object.list', 'conditions.due', 'object.history'):
        history = method == 'object.history'
        field = 'versions' if history else 'objects'
        ids = [(params['kind'], params['object_id'], row['version']) if history else
               (row['kind'], row['object_id'], row['current_version']) for row in result[field]]
        names = labels(db, ids)
        return {**result, field: [{**row, 'business_version': names[key(k, n), v]}
                                  for row, (k, n, v) in zip(result[field], ids)]}
    if method in ('object.put', 'market.freeze'):
        owner = params.get('spec', params)
        return {**result, 'business_version': display(db, owner['kind'], owner['object_id'], result['version'])}
    if method in ('trading.import_web_accounts', 'trading.import_portfolio_accounts',
                  'trading.import_local_futures', 'trading.web_sync_status') and result.get('version'):
        from .binance_ledger import OWNER
        return {**result, 'business_version': display(db, 'FACT_PROJECTION', OWNER, result['version'])}
    if method == 'trading.research_result':
        number = resolve(db, 'RESEARCH', params['object_id'], params['version'])
        return {**result, 'business_version': display(db, 'RESEARCH', params['object_id'], number)}
    if method != 'object.get' and not method.startswith(('trading.', 'context.', 'facts.')):
        return result
    # Certificate-shaped dictionaries are used verbatim by consumers. Return a separate lookup.
    changes = {}
    owners = set(_references(result, changes))
    prior_indices = defaultdict(list)
    if (method == 'object.get' and result.get('kind') in ('DECISION', 'PLAN')
            and isinstance(result.get('payload'), dict)
            and isinstance(result['payload'].get('open_prior_conditions'), list)):
        from .trading_decisions import legacy_review_owners
        recovered, missing = legacy_review_owners(db, result)
        for index, owner in recovered.items():
            number = result['payload']['open_prior_conditions'][index]['review_version']
            prior_indices['REVIEW', owner, number].append(index)
        owners.update(prior_indices)
        if missing:
            result = {**result, 'prior_review_gaps': missing}
    if method == 'trading.personal_ready':
        from .binance_ledger import OWNER
        spot = (result.get('main_account_refresh') or {}).get('spot_ref')
        if spot:
            owners.add(('FACT_PROJECTION', OWNER, spot['version']))
    if method == 'trading.personal':
        from .trading_policy import PREFIX, POSITION_SUBJECT
        requests = dict((result.get('policy_status') or {}).get('capture_policy_terms') or {})
        if capture := (result.get('hedge_advice') or {}).get('capture'):
            requests[POSITION_SUBJECT] = capture
        owners.update(('PROFILE', PREFIX + subject, request['expected_version'])
                      for subject, request in requests.items() if request.get('expected_version'))
    if not owners:
        return result
    ids = sorted(owners | changes.keys())
    expected = {(key(k, n), v): changes[k, n, v] for k, n, v in changes.keys() - owners}
    names = labels(db, ids, expected_known=expected)
    if (isinstance(result.get('kind'), str) and result['kind'] in KINDS
            and isinstance(result.get('object_id'), str) and 0 < len(result['object_id']) <= 512
            and type(result.get('version')) is int):
        owner = key(result['kind'], result['object_id'])
        if (owner, result['version']) in names:
            result = {**result, 'business_version': names[owner, result['version']]}
    if method == 'facts.project':
        result = {**result, 'objects': [{**r, 'business_version': names[key(r['kind'], r['object_id']), r['version']]}
                                        for r in result['objects']]}
    versions = [{'kind': k, 'object_id': n, 'version': v, 'business_version': names[key(k, n), v],
                 **({'open_prior_indices': prior_indices[k, n, v]} if (k, n, v) in prior_indices else {})}
                for k, n, v in ids if (key(k, n), v) in names]
    return {**result, 'version_labels': versions} if versions else result


def resolve_references(db, data):
    """Translate only typed references. Preserve free text, observations, schema numbers and policy hashes."""
    cache = {}

    def visit(item, field=None):
        if isinstance(item, list):
            return [visit(child) for child in item]
        if not isinstance(item, dict):
            return item
        result = {k: visit(v, k) for k, v in item.items()}
        name, kind, version = item.get('object_id'), item.get('kind'), item.get('version')
        if not isinstance(name, str) or not isinstance(version, str):
            return result
        if not kind and field == 'market_binding':
            kind = 'DECISION'
        if isinstance(kind, str) and kind in KINDS and (DAILY.fullmatch(version) or LEGACY.fullmatch(version)):
            token = (kind, name, version)
            if token not in cache:
                cache[token] = resolve(db, *token)
            result['version'] = cache[token]
        return result

    return visit(data)
