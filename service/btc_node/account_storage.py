"""Content-addressed main-account components. A receipt always selects one whole, checked view."""
from __future__ import annotations

from .codec import Conflict, encode, fingerprint


def _positions(value, put):
    # One quote refresh must not rewrite the acquisition basis for every lot.
    # Keep sparse rows and explicit nulls intact. Reconcile the complete payload
    # digest on read, just as for earlier unsplit account revisions.
    columns = {'cost': {}, 'quantity': {}, 'valuation': {}, 'verification': {}, 'coverage': {}}
    for asset, row in value.items():
        columns['cost'][asset] = {}
        for key, field in row.items():
            if key in ('balance_reconciliation', 'quantity_as_of', 'quality', 'reconciliation'):
                group = 'verification'
            elif key in ('history_coverage', 'gap', 'missing_history', 'last_observed_purchase'):
                group = 'coverage'
            elif key in ('price_usd', 'mark_source', 'mark_as_of', 'market_value_usd', 'unrealized_usd'):
                group = 'valuation'
            elif key in ('quantity', 'known_quantity', 'unknown_quantity', 'quantity_quantum'):
                group = 'quantity'
            else:
                group = 'cost'
            columns[group].setdefault(asset, {})[key] = field
    return {'columns': {name: put(rows) for name, rows in columns.items() if rows}}


def _split(value, put, path=()):
    if isinstance(value, dict) and path == ('cost_account', 'positions') and value and all(
            isinstance(row, dict) for row in value.values()):
        return _positions(value, put)
    if isinstance(value, dict) and path in (('web',), ('scopes',), ('scopes', 'main_spot'),
                                            ('web', 'main_api'), ('main_api',), ('cost_account',)):
        # Use the same content keys in the ledger and the bound account. Keep
        # small metadata together so a handful of timestamps cost one blob.
        separate, metadata = {}, {}
        for name, field in value.items():
            if isinstance(field, (list, dict)) and (len(encode(field)) >= 400 or
                    name in ('positions', 'flexible', 'locked', 'orders', 'flexible_available', 'balances')):
                separate[name] = _split(field, put, (*path, name))
            else:
                metadata[name] = field
        if separate:
            return {'fields': separate, **({'metadata': put(metadata)} if metadata else {})}

    # Persistent, identity-keyed histories have stable buckets when a fill is appended.
    # Independent wallet subtrees below a small map can change at different rates.
    if isinstance(value, dict) and len(value) >= 512:
        buckets = {}
        for key, row in value.items():
            bucket = fingerprint(key.encode('utf-8'))[:1]
            buckets.setdefault(bucket, {})[key] = row
        return {'buckets': {name: put(rows) for name, rows in buckets.items()}}
    if isinstance(value, dict) and len(encode(value)) > 262144:
        return {'fields': {k: _split(v, put) for k, v in value.items()}}
    return {'part': put(value)}


def store(db, state, prior):
    previous = {row['digest'] for row in db.rows('SELECT digest FROM account_parts WHERE manifest=%s',
                                               (prior['digest'],))} if prior else set()
    parts = set()

    def put(value):
        content = encode(value)
        digest = fingerprint(content)
        if digest not in previous and digest not in parts:
            db.put_blob(content)
        parts.add(digest)
        return digest

    payload = state['payload']
    index = {name: _split(value, put, (name,)) for name, value in payload.items()}
    envelope = {k: v for k, v in state.items() if k != 'payload'}
    envelope.update(account_parts=index, payload_digest=fingerprint(encode(payload)))
    digest = db.put_blob(encode(envelope))
    if parts and (not prior or digest != prior['digest']):
        with db.connection.cursor() as cursor:
            cursor.executemany('INSERT IGNORE INTO account_parts(manifest,digest) VALUES(%s,%s)',
                               [(digest, d) for d in sorted(parts)])
    return digest


def component(db, entry):
    if 'part' in entry:
        return db.value(entry['part'])
    if 'fields' in entry:
        metadata = db.value(entry['metadata']) if 'metadata' in entry else {}
        return {**metadata, **{k: component(db, v) for k, v in entry['fields'].items()}}
    if 'columns' in entry:
        result = {}
        for part in entry['columns'].values():
            for asset, fields in db.value(part).items():
                result.setdefault(asset, {}).update(fields)
        return result
    result = {}
    for part in entry['buckets'].values():
        result.update(db.value(part))
    return result


def read(db, state):
    payload = {k: component(db, v) for k, v in state.pop('account_parts').items()}
    if fingerprint(encode(payload)) != state.pop('payload_digest'):
        raise Conflict('main-account components do not reconstruct the signed projection')
    return {**state, 'payload': payload}


def adopt(db):
    """One-time v1 cutover. Recompute the current signed account before selecting compact revisions."""
    from datetime import datetime, timezone
    from . import binance_costs, binance_ledger, trading_accounts
    from .codec import stamp
    from .entities import Entities
    from .trading import reference

    objects = Entities(db)
    kind = 'FACT_PROJECTION'
    ledger = objects.get(kind, binance_ledger.OWNER)
    snapshot = objects.get(kind, trading_accounts.OWNER)
    if not ledger:
        if snapshot and snapshot['payload'].get('web_snapshot'):
            raise Conflict('the signed ledger required for account conversion is missing')
        return

    def converted(row):
        return db.one('SELECT 1 FROM account_parts WHERE manifest=%s LIMIT 1', (row['digest'],))

    if converted(ledger) and (not snapshot or converted(snapshot)):
        return

    def convert(row, payload, *, corrected=False):
        if converted(row):
            return row
        def when(field):
            return stamp(datetime.fromtimestamp(row[field] / 1000, timezone.utc))
        spec = {k: row[k] for k in ('kind', 'object_id', 'scope', 'product', 'source_ref', 'method_version',
                                   'dependencies', 'active', 'valid_until', 'review_at')}
        spec.update(payload=payload, known_at=stamp() if corrected else when('known_ms'),
                    observed_at=when('observed_ms'), change_reason='Reconcile and bind signed account components')
        objects.put(spec, expected_version=row['version'], trusted_projection=True)
        result = objects.get(kind, row['object_id'])
        if result['payload'] != payload:
            raise Conflict('signed projection failed the account cutover check')
        return result

    compact = convert(ledger, ledger['payload'])
    if not snapshot:
        return
    payload = snapshot['payload']
    binding = payload.get('web_snapshot')
    corrected = False
    if binding:
        original = ledger if binding == reference(ledger) else objects.get(kind, binance_ledger.OWNER,
                                                                          version=binding['version'])
        if not original or reference(original) != binding:
            raise Conflict('the current projection points to a different signed ledger')
        spot = payload['scopes']['main_spot']
        source = original['payload']
        if spot.get('tool') == 'BINANCE_API_READONLY' and (
                source['main_api']['origin']['run_id'] != 'local:' + spot['receipt_digest']):
            raise Conflict('the account does not match the signed receipt')
        previous = objects.adjacent(kind, snapshot['object_id'], snapshot['version'])
        index = db.one('SELECT previous_version FROM revision_index WHERE entity_key=%s AND version=%s',
                       (snapshot['entity_key'], snapshot['version']))
        if not index or index['previous_version'] is not None and not previous:
            raise Conflict('rebuild requires the original prior account before any pruning')
        native = spot.get('view')
        costs = binance_costs.account(source, payload['valuation_marks'],
                                      trading_accounts.underlying_positions(native) if native else {},
                                      spot if native else None,
                                      (previous or {}).get('payload', {}).get('cost_account'),
                                      bot_holdings=payload.get('bot_holdings'))
        corrected = costs != payload.get('cost_account')
        payload = dict(payload, cost_account=costs)
        if original is ledger:
            payload['web_snapshot'] = reference(compact)
            if spot.get('source_version') == ledger['version']:
                payload['scopes'] = dict(payload['scopes'], main_spot=dict(spot, source_version=compact['version']))
    convert(snapshot, payload, corrected=corrected)
