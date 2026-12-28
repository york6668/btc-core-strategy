"""Daily business identifiers. Exact revision keys remain stable across readers, writers and recovery."""
from __future__ import annotations

from datetime import datetime
import re
from zoneinfo import ZoneInfo

from .codec import Conflict
from .entities import KINDS, key

DAY = ZoneInfo('Asia/Tokyo')
DAILY = re.compile(r'v([0-9]{8})-(0[1-9]|[1-9][0-9]+)')

def migrate(db):
    """Freeze the actual pre-cutover identities once, before any pruning. The caller holds the writer."""
    db.execute("""INSERT INTO revision_index
        (entity_key,version,business_day,ordinal,previous_version,successor_version,replaced_ms)
        SELECT entity_key,version,day_key,ROW_NUMBER() OVER (PARTITION BY entity_key,day_key ORDER BY version),
               LAG(version) OVER w,LEAD(version) OVER w,LEAD(GREATEST(known_ms,recorded_ms)) OVER w
        FROM (SELECT entity_key,version,known_ms,recorded_ms,
              DATE_FORMAT(TIMESTAMPADD(SECOND, recorded_ms DIV 1000 + 32400,
                          CAST('1970-01-01' AS DATETIME)), '%%Y%%m%%d') AS day_key FROM entity_versions) src
        WINDOW w AS (PARTITION BY entity_key ORDER BY version)""")
    db.execute("""INSERT INTO revision_sequences (entity_key,last_version,business_day,ordinal)
        SELECT i.entity_key,i.version,i.business_day,i.ordinal FROM revision_index i
        JOIN entities e ON e.entity_key=i.entity_key AND i.version=e.current_version""")
    if db.one('SELECT 1 FROM entities e LEFT JOIN revision_sequences s USING(entity_key) '
              'WHERE s.entity_key IS NULL LIMIT 1'):
        raise Conflict('cannot switch with a missing current revision')
    db.execute('UPDATE revision_index i JOIN entities e ON e.entity_key=i.entity_key AND '
               'e.current_version=i.version SET i.valid_until_ms=e.valid_until_ms '
               'WHERE e.valid_until_ms IS NOT NULL')
    adopt(db)


def adopt(db):
    from . import account_storage, trading, trading_delivery
    from .codec import stamp

    account_storage.adopt(db)
    if db.one("SELECT 1 FROM entities WHERE active=1 AND kind='DELIVERY' "
              "AND object_id LIKE 'trading/feedback/%%' LIMIT 1"):
        trading_delivery.reconcile_covered_updates(db, trading.destination(db), stamp())


def allocate(db, owner, previous, recorded):
    day = day_of(recorded)
    last = db.one('SELECT * FROM revision_sequences WHERE entity_key=%s FOR UPDATE', (owner,))
    if last is None:
        if previous:
            raise Conflict('missing revision sequence')
        version, ordinal = 1, 1
        db.execute('INSERT INTO revision_sequences(entity_key,last_version,business_day,ordinal) VALUES(%s,1,%s,1)',
                   (owner, day))
    else:
        if (previous and last['last_version'] != previous) or day < last['business_day']:
            raise Conflict('revision sequence or Japan business day moved backwards')
        version = last['last_version'] + 1
        ordinal = last['ordinal'] + 1 if day == last['business_day'] else 1
        db.execute('UPDATE revision_sequences SET last_version=%s,business_day=%s,ordinal=%s WHERE entity_key=%s',
                   (version, day, ordinal, owner))
    return version, day, ordinal


def day_of(ms):
    return datetime.fromtimestamp(ms // 1000, DAY).strftime('%Y%m%d')


def label(ms, ordinal):
    if type(ordinal) is not int or ordinal < 1:
        raise ValueError('a daily revision starts at one')
    return f'v{day_of(ms)}-{ordinal:02d}'


def resolve(db, kind, object_id, value):
    """Resolve a fixed business label for this exact owner. Integers are internal identities."""
    if type(value) is int:
        return value
    match = DAILY.fullmatch(value) if isinstance(value, str) else None
    if not match or len(match[2]) > 19 or int(match[2]) > 2 ** 63 - 1:
        raise ValueError('use an exact object and vYYYYMMDD-NN')
    row = db.one('SELECT version FROM revision_index WHERE entity_key=%s AND business_day=%s AND ordinal=%s',
                 (key(kind, object_id), match[1], int(match[2])))
    if not row:
        raise Conflict('unknown daily revision for this object')
    return row['version']


def labels(db, revisions, *, expected_known=None):
    pairs = sorted({(key(kind, name), version) for kind, name, version in revisions})
    result = {}
    for offset in range(0, len(pairs), 500):
        batch = pairs[offset:offset + 500]
        rows = db.rows('SELECT i.entity_key,i.version,i.business_day,i.ordinal,v.known_ms FROM revision_index i '
                       'JOIN entity_versions v USING(entity_key,version) WHERE (i.entity_key,i.version) IN ('
                       + ','.join(['(%s,%s)'] * len(batch)) + ')', tuple(v for pair in batch for v in pair))
        for row in rows:
            k = (row['entity_key'], row['version'])
            if expected_known and k in expected_known and row['known_ms'] != expected_known[k]:
                continue
            result[k] = f"v{row['business_day']}-{row['ordinal']:02d}"
    return result


def display(db, kind, name, version):
    return labels(db, [(kind, name, version)]).get((key(kind, name), version), 'EXPIRED')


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
    versions = [{'kind': k, 'object_id': n, 'version': v, 'business_version': names[key(k, n), v]}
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
        if isinstance(kind, str) and kind in KINDS and DAILY.fullmatch(version):
            token = (kind, name, version)
            if token not in cache:
                cache[token] = resolve(db, *token)
            result['version'] = cache[token]
        return result

    return visit(data)
