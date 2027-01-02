"""Bounded reads of the frozen evidence. Differences identify work, never choose an investment."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import math

from .codec import Conflict, encode, fingerprint, millis
from .retention import HOUR
from . import trading_decisions as decisions

# Observation dates, coverage, settlement dates, issuer revisions, order and
# wallet status all matter. Only transport-specific metadata can be ignored
# when comparing otherwise identical measurements, never for cache identity.
TRANSPORT = {'retrieved_at', 'received_at', 'raw_available_at', 'captured_at', 'receipt_digest',
             'checked_at', 'retrieval_id', 'source_version', 'run_id', 'request_id', 'last_checked_ms'}


_PERPETUAL = {'BTC': ('BTCUSDT', 'direct'), 'QQQ': ('QQQUSDT', 'direct'), 'VOO': ('SPYUSDT', 'proxy')}
_KLINES = 'https://fapi.binance.com/fapi/v1/klines'
_OPEN_INTEREST = 'https://fapi.binance.com/futures/data/openInterestHist'


def _candle(row, native):
    keys = ('open', 'high', 'low', 'close', 'volume_btc' if native else 'volume', 'quote_volume', 'taker_buy_quote')
    values = tuple(row[k] for k in keys)
    if any(type(v) not in (int, float) or not 0 <= v < math.inf for v in values):
        raise ValueError('invalid candle')
    op, high, low, close, _, total, buy = values
    if not 0 < low <= min(op, close) <= max(op, close) <= high or buy > total:
        raise ValueError('invalid range or taker amount')
    return values


def _contract_data(asset, item, known, name, endpoint):
    # The reader has already checked the bundle. Never borrow rows from a
    # previous attachment, a different proxy or a subsequently downloaded file.
    ds = item['datasets'][name]
    symbol, relation = _PERPETUAL[asset]
    source_id, = ds['source_ids']
    source = item['sources'][source_id]
    generated = millis(item['generated_at'])
    available = item['transport']['raw_available_at']
    if (item['status'] != 'AUXILIARY' or item['asset_id'] != asset
            or ds['analysis_eligible'] is not False or ds['target_asset'] != asset
            or (ds['instrument'], ds['relation'], ds['unit']) != (symbol, relation, 'USDT')
            or ds['status'] not in ('ok', 'partial', 'collecting')
            or set(ds['quality']['reasons']) - {'source_partial', 'source_collecting'}
            or (source['instrument'], source['endpoint_url'], source['access_scope']) != (symbol, endpoint, 'public')
            or type(available) not in (int, float) or not generated <= available * 1000 <= known
            or not ds['as_of_ms'] <= ds['calculated_at_ms'] <= generated):
        return None
    return ds


def _contract_history(asset, item, known, end):
    ds = _contract_data(asset, item, known, 'derivative_cvd_long', _KLINES)
    if not ds:
        return {}
    bars = {}
    for r in ds['rows']:
        t = r['open_time']
        if (type(t) is not int or t % HOUR or t in bars or t >= end
                or not t + HOUR - 1 == r['close_time'] == r['observed_ms'] < r['retrieved_at_ms'] <= ds['calculated_at_ms']
                or r['provenance'] != {'endpoint_url': _KLINES, 'access_scope': 'public', 'unit': 'USDT'}):
            return {}
        bars[t] = _candle(r, False)
    return bars if bars and max(bars) + HOUR - 1 == ds['as_of_ms'] else {}


def _btc_contract(market, known, end):
    ds = market['datasets']['binance_futures_1h']
    if (ds['source'] != 'binance_futures' or ds['instrument'] != 'BTCUSDT'
            or ds['market'] != 'PERPETUAL' or ds['quote_unit'] != 'USDT' or ds['interval_seconds'] != 3600
            or not end <= millis(market['retrievals']['binance_futures_1h']['retrieved_at']) <= known):
        return {}
    bars = {}
    for r in ds['rows']:
        t = millis(r['time'])
        if t % HOUR or t in bars or t >= end or t + HOUR != millis(r['end']):
            return {}
        bars[t] = _candle(r, True)
    return bars


def _interest_points(rows, latest, *, auxiliary=None):
    points = {}
    for r in rows:
        if auxiliary is None:
            t = millis(r['time'])
            pair = (r['quantity_btc'], r['notional_usdt'])
        else:
            t = r['observed_ms']
            pair = (r['quantity'], r['notional_value'])
            if (type(t) is not int or type(r['retrieved_at_ms']) is not int
                    or not t <= r['retrieved_at_ms'] <= auxiliary
                    or r['provenance'] != {'endpoint_url': _OPEN_INTEREST, 'access_scope': 'public', 'unit': 'USDT'}):
                return {}
        if (t % HOUR or t in points or t > latest
                or any(type(v) not in (int, float) or not 0 <= v < math.inf for v in pair)):
            return {}
        points[t] = pair
    return points


def _btc_interest(market, known, end):
    ds = market['datasets']['binance_oi_1h']
    receipt = market['retrievals']['binance_oi_1h']
    if (ds['source'] != 'binance_futures' or ds['instrument'] != 'BTCUSDT' or ds['kind'] != 'OI'
            or ds['market'] != 'PERPETUAL' or ds['quote_unit'] != 'USDT' or ds['interval_seconds'] != 3600
            or receipt['endpoint'] != _OPEN_INTEREST or receipt['status'] != 'RECEIVED'
            or not end <= millis(receipt['retrieved_at']) <= known):
        return {}
    params = receipt['parameters']
    if (params['symbol'] != 'BTCUSDT' or params['period'] != '1h' or params['endTime'] != end
            or params['startTime'] != millis(ds['requested_start']) or millis(ds['requested_end']) != end):
        return {}
    points = _interest_points(ds['rows'], end)
    return points if points and min(points) >= params['startTime'] else {}


def _attached_interest(asset, item, known, end):
    ds = _contract_data(asset, item, known, 'derivative_oi_long', _OPEN_INTEREST)
    quantity_unit = 'BTC' if asset == 'BTC' else 'contracts'
    if not ds or ds['field_units'] != {'quantity': quantity_unit, 'notional_value': 'USDT'}:
        return {}
    points = _interest_points(ds['rows'], end, auxiliary=ds['calculated_at_ms'])
    return points if points and max(points) == ds['as_of_ms'] else {}


def _matched_interest(asset, market, auxiliary, known, end, stop, flow):
    """Contrast the same contract's stock and turnover. Never infer a flow from open interest."""
    invalid = (KeyError, TypeError, ValueError, OverflowError)
    try:
        direct = _btc_interest(market, known, end) if asset == 'BTC' else {}
    except invalid:
        direct = {}
    try:
        other = _attached_interest(asset, auxiliary['assets'][asset], known, end)
    except invalid:
        other = {}
    result = {}
    if other and direct:
        shared = direct.keys() & other.keys()
        if not shared or any(direct[t] != other[t] for t in shared):
            result['overlap'] = 'CONFLICT' if shared else 'NONE'
            other = {}
        else:
            result['overlap_points'] = len(shared)
    samples = {**other, **direct}
    if not samples or not flow:
        return result
    result['quantity_unit'] = 'BTC' if asset == 'BTC' else 'contracts'
    for span in flow:
        hours = 24 * int(span[:-1])
        start = stop - hours * HOUR
        wanted = range(start, stop + HOUR, HOUR)
        missing = sum(t not in samples for t in wanted)
        if missing:
            result[span] = {'missing_points': missing}
            continue

        def change(i):
            return str(Decimal(str(samples[stop][i])) - Decimal(str(samples[start][i])))

        result[span] = {'quantity_change': change(0), 'notional_change_usdt': change(1),
                        'auxiliary_points': sum(t not in direct for t in wanted)}
    return result


def derivative_observations(market, auxiliary, as_of):
    """Align taker flow and open interest to the same contract and complete hours."""
    known, end = millis(as_of), millis(market['cutoff'])
    if end > known or end % HOUR:
        return {}
    invalid = (TypeError, KeyError, ValueError, OverflowError)
    try:
        primary = _btc_contract(market, known, end)
    except invalid:
        primary = {}
    result = {}
    for asset, (symbol, relation) in _PERPETUAL.items():
        try:
            history = _contract_history(asset, auxiliary['assets'][asset], known, end)
        except invalid:
            history = {}
        direct = primary if asset == 'BTC' else {}
        row = {'instrument': symbol, 'relation': relation, 'analysis_eligible': False}
        if history:
            raw = auxiliary['assets'][asset]['datasets']['derivative_cvd_long']
            row['attachment'] = {'status': raw['status'], 'hours': len(history),
                                 'lag_hours': (end - max(history)) // HOUR - 1}
        if direct and history:
            common = history.keys() & direct.keys()
            if not common or any(history[t] != direct[t] for t in common):
                row['overlap'] = 'CONFLICT' if common else 'NONE'
                history = {}
            else:
                row['overlap_hours'] = len(common)
        bars = {**history, **direct}
        if not bars:
            continue
        stop = max(bars) + HOUR
        row['end_exclusive_utc'] = datetime.fromtimestamp(stop // 1000, timezone.utc).isoformat()
        row['lag_hours'] = (end - stop) // HOUR
        net = {}
        for days in (1, 7, 14):
            times = range(stop - days * 24 * HOUR, stop, HOUR)
            if all(t in bars for t in times):
                amount = sum(2 * Decimal(str(bars[t][-1])) - Decimal(str(bars[t][-2])) for t in times)
                net[str(days) + 'd'] = {'net_usdt': str(amount), 'auxiliary_hours': sum(t not in direct for t in times)}
        if net and (interest := _matched_interest(asset, market, auxiliary, known, end, stop, net)):
            row['open_interest'] = interest
        if net or 'overlap' in row:
            result[asset] = {**row, 'taker_flow': net}
    return result


def _hash(value):
    return fingerprint(encode(value))


def _economic(value):
    if isinstance(value, list):
        return [_economic(r) for r in value]
    if not isinstance(value, dict):
        return value
    if set(value) <= {'type', 'digest'} and value.get('type') == 'BLOB':
        return 'RECEIPT'
    return {k: _economic(v) for k, v in value.items() if k not in TRANSPORT}


def _take(row, keys):
    return {k: row[k] for k in keys if k in row}


def factors(db, snapshot, *, personal=False, policies=None, market=None, account=None):
    """One set of numeric/semantic hashes per adopted phase, no snapshot history."""
    rows = {}

    def add(label, value, effects):
        rows[label] = {'value': _hash(_economic(value)), 'source': _hash(value), 'affects': effects}

    if not personal:
        evidence = db.value(snapshot['market'])
        for name, series in evidence['windows'].items():
            for instrument, item in series.items():
                add(name + '/' + instrument, item, ['MARKET', 'BTC', 'PROTECTION'])
        add('availability', [evidence['gaps'], evidence['limitations']], ['EVIDENCE', 'RISK'])
        for name, v in snapshot.get('fund_histories', {}).items():
            add('fund/' + name, v, [name, 'VALUATION', 'PRICE'])
        for name, v in (snapshot.get('bstocks') or {}).get('quotes', {}).items():
            add('quote/' + name, v, [name, 'PRICE', 'AFTER_COST'])
        for name, v in snapshot.get('holding_inputs', {}).items():
            for field, evidence in v.items():
                add(name + '/' + field, evidence, [name, 'VALUATION'])
        for name, item in db.value(snapshot['auxiliary']).get('assets', {}).items():
            add('auxiliary/' + name, item, [name, 'INDEPENDENT_CHECK'])
        add('events', snapshot.get('event_forecasts', {}), ['EVENT', 'RISK'])
        add('input_gaps', snapshot.get('holding_input_gaps', {}), ['EVIDENCE'])
        return rows
    from . import trading_accounts
    if account is None:
        account = trading_accounts.snapshot(db, snapshot.get('account_snapshot')) or {}
    elif not snapshot.get('account_snapshot') or account.get('reference') != snapshot['account_snapshot']:
        raise Conflict('personal changes require the account bound to this run')
    for name, policy in (policies or {}).items():
        add('policy/' + name, _take(policy, ('source', 'basis', 'kind', 'inputs', 'weights',
                                           'planned_date', 'deferred_until', 'amount')), [name, 'POLICY'])
    for name, scope in account.get('scopes', {}).items():
        add('scope/' + name, _take(scope, ('status', 'wallet_gaps', 'gaps', 'reason')), ['ACCESS', 'RISK'])
        for field, value in (scope.get('view') or {}).items():
            if field in ('balances', 'assets', 'funding', 'earn'):
                add(name + '/' + field, value, ['FUNDING', 'RESERVES', 'EXPOSURE', 'SIZING'])
            elif 'order' in field or 'position' in field:
                add(name + '/' + field, value, ['UNSETTLED', 'EXPOSURE', 'PROTECTION'])
            else:
                add(name + '/' + field, value, ['ACCOUNT', 'RISK'])
    add('wallets', account.get('web'), ['FUNDING', 'UNSETTLED', 'EXPOSURE'])
    add('cost', account.get('cost_account'), ['HOLDINGS', 'PROTECTION'])
    for field, value in (market or {}).items():
        if field.startswith('valuation/'):
            add(field, value, [field.partition('/')[2], 'VALUE', 'SIZING'])
        else:
            add('market/' + field, value, ['RISK', 'PROTECTION'])
    return rows


def save(db, snapshot, *, personal=False, policies=None, market=None, account=None):
    phase = 'personal' if personal else 'public'
    method = decisions.ALLOCATION_METHOD if personal else decisions.MARKET_METHOD
    db.metadata('trading.baseline.' + phase,
                {'method': method, 'release': snapshot['release'],
                 'factors': factors(db, snapshot, personal=personal, policies=policies, market=market,
                                    account=account)}, write=True)


def refresh_required(snapshot, now):
    """An independently frozen market may not be replaced by a later collection."""
    return (not snapshot.get('market_binding') and
            millis(snapshot['public_cutoff']) < now // HOUR * HOUR)


def _review_work(context, personal, now, expiry):
    from . import trading
    review = context.get('review') or {}
    states = [*review.values(), (context.get('hedge_advice') or {}).get('review')] if personal else [review]
    checks, reconsider = [], False
    for state in states:
        if not state:
            continue
        reconsider |= state.get('status') in ('NOT_FORMED', 'NEEDS_REVIEW', 'EXPIRED', 'NOT_YET_KNOWN')
        # Monthly matches and the hedge have their own presentation. Count
        # their original obligations once, using the same checks as adoption.
        checks.extend(state.get('conditions', ()))
    due = trading._latest_by_origin(trading._unchecked_due({'conditions': checks}))
    for condition in checks:
        for target in (condition, condition.get('prior_check')):
            if not target or not target.get('pending'):
                continue
            for point in ('next_review_at', 'observation_end', 'close_at'):
                if target.get(point) and millis(target[point]) > now:
                    expiry = min(expiry, millis(target[point]))
    return len(due), reconsider, expiry


def delta(db, run, snapshot, context, *, personal=False):
    phase = 'personal' if personal else 'public'
    policies = context.get('policies') if personal else None
    market = context.get('market_inputs') if personal else None
    method = decisions.ALLOCATION_METHOD if personal else decisions.MARKET_METHOD
    previous = db.metadata('trading.baseline.' + phase) or {}
    same_method = previous.get('method') == method
    old = previous.get('factors', {}) if same_method else {}
    from . import binance_prices
    now = millis()
    visible = binance_prices.current_histories(snapshot, now)
    new = factors(db, visible, personal=personal, policies=policies, market=market,
                  account=context.get('account_snapshot') if personal else None)
    changes, refreshed, impacts = [], [], set()
    for k in sorted(old.keys() | new.keys()):
        if k not in old or k not in new or old[k]['value'] != new[k]['value']:
            changes.append(k)
            impacts.update((new.get(k) or old[k])['affects'])
        elif new[k]['source'] != old[k]['source']:
            refreshed.append(k)
    # A key covers the *current read* until the next clock boundary.
    # Public evidence itself must be refreshed before adoption. A frozen
    # decision has its own validity and never changes identity at midnight.
    expiry = (now // HOUR + 1) * HOUR
    # The next regular open may be halfway through a nominal hourly read.
    closes = binance_prices.regular_closes(visible, now)
    for close in closes.values():
        expiry = min(expiry, millis(close['valid_until']))
    stale = not personal and refresh_required(snapshot, now)
    if stale:
        expiry = millis(snapshot['public_cutoff']) + HOUR
    if personal:
        records = (context.get('current') or {}).values()
    else:
        records = [context.get('current_market')]
    expired_inputs = set()
    for row in records:
        for source in (row or {}, (row or {}).get('payload', {}).get('result', {})):
            if source.get('valid_until'):
                valid = millis(source['valid_until'])
                if valid <= now:
                    expired_inputs.add(row['object_id'])
                else:
                    expiry = min(expiry, valid)
    due, reconsider, expiry = _review_work(context, personal, now, expiry)
    scope = {'phase': phase, 'run': run['ref'], 'method': method, 'release': run['method_version'],
             'window': snapshot['public_cutoff'], 'regular_closes': closes, 'expired_inputs': sorted(expired_inputs),
             'sources': new, 'market': snapshot['market'],
             'auxiliary': snapshot['auxiliary'], 'review': context.get('review'),
             'evidence': context.get('run_originals'), 'research': context.get('research'),
             'market_binding': snapshot.get('market_binding'), 'expires_ms': expiry}
    protection = context.get('protection_due') or {}
    if personal:
        scope.update(account=snapshot.get('account_snapshot'), policies=policies,
                     current=context.get('current'), portfolio=context.get('portfolio'),
                     displayed_topup=context.get('displayed_topup'),
                     comparison_basis=context.get('comparison_basis'),
                     hedge_reference=(context.get('hedge_advice') or {}).get('current'),
                     hedge_review=(context.get('hedge_advice') or {}).get('review'),
                     monthly_rechecks=context.get('monthly_rechecks'),
                     protection_due=_take(protection, ('due', 'items', 'truncated', 'history_gap', 'unverified_receipts')),
                     hedge_policy=((context.get('hedge_advice') or {}).get('policy') or {}).get('basis'))
    else:
        scope.update(market_head=_record(context.get('current_market')), theses=context.get('theses'),
                     drivers=context.get('driver_requests'))
    # Supply the read clock outside the immutable key. A running clock
    # does not, on its own, invalidate an otherwise identical worksheet.
    return {'key': _hash(scope), 'checked_ms': now, 'expires_ms': expiry, 'refresh_required': stale,
            'rebuild': not same_method,
            'changed': changes, 'removed': sorted(old.keys() - new.keys()), 'source_refresh': refreshed,
            'affected': sorted(impacts), 'due': due,
            'expired': expiry <= now, 'expired_inputs': sorted(expired_inputs),
            'reassess': bool(changes or expired_inputs or (context.get('review') or {}).get('replace_inputs')
                             or not same_method or due or reconsider or stale
                             or protection.get('due') or protection.get('history_gap'))}


def _project(context, paths):
    if not isinstance(paths, list) or not 1 <= len(paths) <= 64:
        raise ValueError('supply 1 to 64 exact field paths for one phase')
    out = []
    for path in paths:
        if not isinstance(path, list) or not 1 <= len(path) <= 16:
            raise ValueError('a field path is an array of field names and nonnegative offsets')
        item = context
        for name in path:
            if isinstance(name, str) and isinstance(item, dict) and name in item:
                item = item[name]
            elif type(name) is int and isinstance(item, list) and 0 <= name < len(item):
                item = item[name]
            else:
                out.append({'path': path, 'present': False})
                break
        else:
            out.append({'path': path, 'present': True, 'value': item})
    return out


def _record(row):
    if not row:
        return None
    payload = row.get('payload') or {}
    result = payload.get('result', {})
    summary = _take(row, ('kind', 'object_id', 'version', 'digest', 'valid_until', 'known_ms'))
    if row.get('kind') == 'RESEARCH':
        # Opening a question records an explicit null result. This is a
        # real, reusable request, never a completed valuation or a new task.
        summary.update(_take(payload, ('subject', 'assets', 'phase')), completed=bool(result))
        if result is None:
            return summary
    return {**summary,
            **_take(result, ('primary', 'conclusion', 'decision', 'amount', 'reason', 'valid_until',
                             'planned_date', 'invalidation', 'findings', 'risk', 'value'))}


def _window(series):
    measurements = series.get('measurements')
    if len(encode(measurements)) <= 800:
        return series
    brief = {k: v for k, v in series.items() if k != 'measurements'}
    brief['measurement_fields'] = list(measurements) if isinstance(measurements, dict) else []
    brief['detail_required'] = True
    if isinstance(measurements, dict):
        brief['measurements'] = {k: v for k, v in measurements.items() if not isinstance(v, (dict, list))}
    return brief


def _window_exclusions(gaps):
    # Keep all raw warnings in the evidence and the exact paths projection.
    # Only the closed-window read can distinguish exclusions from missing hours.
    excluded = {}
    for key in ('coinbase_spot_1h', 'kraken_spot_1h'):
        gap = gaps.get(key) or {}
        coverage = gap.get('coverage') or {}
        if (gap.get('status') == 'RECEIVED' and gap.get('issues') == ['UNCLOSED_OR_FUTURE']
                and coverage.get('complete') is True and coverage.get('missing_times') == []
                and coverage.get('actual_count') == coverage.get('expected_count') == 240):
            excluded[key] = 'UNCLOSED_OR_FUTURE'
    return excluded


def read(db, run, snapshot, context, params, *, personal=False, public_writing=None):
    if params.keys() - {'view', 'paths', 'key'} or params.get('view') not in ('brief', 'work'):
        raise ValueError('use view=work or view=brief, optional paths and the same phase key')
    if 'paths' in params and params['view'] != 'brief':
        raise ValueError('use view=brief with paths to select individual fields')
    changes = delta(db, run, snapshot, context, personal=personal)
    if 'paths' in params and 'key' not in params:
        raise ValueError('select exact fields with the changes.key of this public or personal brief')
    if 'key' in params and (params['key'] != changes['key'] or changes['expired']):
        if changes['expired']:
            raise Conflict('the read window closed. Read the same phase with view=work and no old key')
        raise Conflict('dependencies changed. Re-read the current phase')
    # A path starts at the original context or an actual worksheet section.
    # Never interpret an absent path as permission to try an older version.
    roots = {path[0] for path in (params.get('paths') or ())
             if isinstance(path, list) and path and isinstance(path[0], str)}
    sections = {}
    if params['view'] == 'work' or 'work' in roots:
        from . import trading_work
        sections['work'] = (trading_work.personal(context, snapshot, at=run['known_at']) if personal
                            else trading_work.public(context, changes))
    if not personal and public_writing and (params['view'] == 'work' or 'writing' in roots):
        sections['writing'] = public_writing()
    out = {'changes': changes, 'sections': [*context, *sections]}
    if 'paths' in params:
        return {**out, 'fields': _project({**context, **sections}, params['paths'])}
    out.update(_take(context, ('as_of', 'market_cutoff', 'closed_hour', 'review_targets', 'monthly_rechecks',
                              'protection_due', 'market', 'market_evidence', 'auxiliary_evidence',
                              'driver_requests', 'gaps', 'limitations', 'btc_usd_day_lows', 'bstocks',
                              'holding_input_gaps', 'pending_forecasts', 'assistant_review_receipt')))
    if personal:
        out.update(current={k: _record(r) for k, r in context['current'].items()},
                   portfolio=_record(context.get('portfolio')), policy_status=context['policy_status'],
                   agreement={'principles': context.get('principles', {})},
                   policies={k: _take(v, ('kind', 'basis', 'source', 'planned_date', 'deferred_until',
                                          'amount', 'weights', 'currency')) for k, v in context['policies'].items()},
                   account_snapshot=_take(context.get('account_snapshot') or {},
                                          ('reference', 'position_owner', 'account_window_start', 'evidence_checks')),
                   review={k: _take(v, ('status', 'reason', 'assessment_gap', 'review_at', 'expired'))
                           for k, v in context['review'].items()})
    else:
        if excluded := _window_exclusions(out.get('gaps') or {}):
            out['excluded_outside_closed_window'] = excluded
            out['gaps'] = {k: v for k, v in out['gaps'].items() if k not in excluded}
        out.update(current_market=_record(context.get('current_market')),
                   review=_take(context.get('review') or {}, ('status', 'method_reassessment', 'replace_inputs',
                               'market_review_progress', 'valuation_questions', 'valuation_research_to_compare',
                               'valuations_to_compare', 'unreadable_source_digests')),
                   windows={period: {k: _window(v) for k, v in rows.items()}
                            for period, rows in context['windows'].items()},
                   auxiliary={k: {**_take(v, ('status', 'generated_at', 'reasons', 'transport')),
                                  **({'contract_observation': context['derivative_observations'][k]}
                                     if k in context.get('derivative_observations', {}) else {})}
                              for k, v in context.get('auxiliary', {}).get('assets', {}).items()},
                   theses={k: list(v) for k, v in context.get('theses', {}).items()},
                   holding_inputs={k: list(v) for k, v in context.get('holding_inputs', {}).items()},
                   research=[_record(r) for r in context.get('research', [])])
        if params['view'] == 'work':
            work = sections['work']
            out['reading_ids'] = _public_reading_ids(out, work, context['windows'])
            review = work['valuation_review']
            if review['mode'] == 'REBUILD':
                # The method can be unchanged while the assessment has
                # expired. Expose both states on the same refreshed read.
                out['changes'] = {**changes, 'valuation_reset': {
                    'mode': review['mode'], 'reasons': review['reasons'],
                    'prior_keys': sorted(work['previous'].get('prior_tests', {})),
                    'fact_keys': sorted(work['valuation_facts']),
                    'next': '本表 previous.valuations 为空。逐项重估，不交 reviewed。'
                            '旧假设只在 h.inputs(v).priors 有对应键时用作对照，原观测核 work.valuation_facts。'}}
    return {**out, **sections}


def _public_reading_ids(result, work, windows):
    """Identity for presentation only. Never use material deltas or substitute evidence."""
    # Compare the exact public blocks, including original refs and timing.
    # A different basis hour or a different prior decision invalidates all four.
    scope = (result.get('market_cutoff'), work.get('market_binding'))
    if not scope[0]:
        return {}
    prior = work['previous']
    fields = {'windows': windows,
              'assessment': [work.get('valuation_review'), prior.get('assessments'), prior.get('scenario_sources'),
                             prior.get('cross_market'), prior.get('rate_expectation')],
              'valuations': work['previous'].get('valuations'),
              'valuation_questions': (work.get('review') or {}).get('valuation_questions'),
              'driver_requests': result.get('driver_requests')}
    # Price observations are displayed in full on every changed sheet.
    # Identify the remaining assessment separately, including the driver
    # roster, gaps and review flags. An altered premise is a new reading.
    review = work.get('valuation_review') or {}
    if scope[1] and review.get('driver_inputs'):
        terms = {name: {asset: {k: v for k, v in row.items() if k != 'entry'}
                        for asset, row in drivers.items()}
                 for name, drivers in review['driver_inputs'].items()}
        fields['assessment_terms'] = [{**review, 'driver_inputs': terms}, *fields['assessment'][1:]]
    # Quotes can change the entry while exactly the same operating
    # observations and tests are carried forward. Bind them by instrument.
    for name, row in (fields['driver_requests'] or {}).items():
        if isinstance(row, dict) and row.get('operating_test') and row.get('observed'):
            fields['operating/'+name] = {k:v for k,v in row.items() if k not in
                                         ('basis','entry','price','source','fee_exclusive_break_even')}
    # Prior hypotheses and observations can be folded only when both
    # were actually displayed together for a fresh assessment.
    if work['previous'].get('prior_tests'):
        fields.update(prior_tests=work['previous']['prior_tests'], valuation_facts=work.get('valuation_facts'))
    return {key: fingerprint(encode((scope, key, value)))
            for key, value in fields.items() if value is not None}
