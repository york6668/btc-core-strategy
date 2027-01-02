"""The joint decision and the specific exposures its choices depend on."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from . import trading_accounts, trading_decisions as decisions
from .codec import Conflict, identity, millis, stamp, utc
from .entities import Entities, key


OBJECT_ID = 'trading/portfolio/allocation'


def current(database):
    return Entities(database).get('PLAN', OBJECT_ID)


def effective(record, at):
    # Keep historical versions for receipts. Reassess old payment-gated plans.
    # Reassess before using a previous holding comparison in a new decision.
    payload = (record or {}).get('payload', {})
    if any(row.get('kind') == 'MONTHLY' and 'planning_status' not in row
           for row in (payload.get('choice') or {}).get('members', {}).values()):
        return False
    spot = payload.get('spot_discipline') or {}
    if spot.get('decision') == 'REDUCE':
        sales = spot.get('effects') or {}
        if (not spot.get('reductions') or sales.keys() != spot['reductions'].keys() or not record.get('valid_until')
                or sales.keys() != (spot.get('sale_terms') or {}).keys()
                or any(not eff.get('sale', {}).get('minimum_net') for eff in sales.values())):
            return False
    return bool(record and record.get('active')
                and record['payload'].get('allocation_method') == decisions.ALLOCATION_METHOD
                and (not record.get('valid_until') or millis(at) < millis(record['valid_until'])))


def sale_current(db, record, run):
    """A superseding execution book or a different account invalidates an unexecuted sale."""
    from . import trading
    spot = record['payload'].get('spot_discipline') or {}
    if spot.get('decision') != 'REDUCE':
        return True
    if record.get('source_ref') != run['ref'] or not effective(record, run['known_at']):
        return False
    frozen = trading.material(db, run)
    if (frozen.get('market_binding') != record['payload']['market']
            or not frozen.get('account_snapshot') or spot.get('snapshot') != frozen['account_snapshot']):
        return False
    for asset, effect in spot['effects'].items():
        sale = effect['sale']
        key = 'execution/spot/' + asset + sale['currency']
        if frozen.get('latest_books', {}).get(key) != sale['book']:
            return False
        meta = db.metadata('trading.public.' + sale['book']['digest']) or {}
        if (meta.get('execution_basis') != {'market': frozen['market_binding'], 'run': run['ref']}
                or not meta.get('valid_until') or millis(meta['valid_until']) <= max(millis(), millis(run['known_at']))
                or not db.blobs.path(sale['book']['digest']).is_file()):
            return False
    return True


def spot_expiry(record, market_end):
    return min(market_end, record.get('valid_until') or market_end, key=millis)


def _review_identity(source):
    base = {'channel', 'partial', 'run_id', 'completed_at'}
    identified = base | {'task_id', 'conversation_id'}
    if set(source) in (base, identified, identified | {'message_id'}):
        return ('run', decisions._text(source['run_id'], 'original cloud result'))
    if (source.get('channel') in ('HOURLY', 'DAILY')
            and set(source) == {'channel', 'partial', 'report_id', 'record_ref', 'activity_minute'}):
        return ('activity', source['channel'], source['report_id'])
    raise ValueError('cite one native run or one private assistant activity linked to a confirmed reply')


def _check_activity(db, source, run, previous):
    """Validate the cited local reply and time bounds. The author verifies the actual private activity."""
    from datetime import timedelta
    from . import trading, trading_delivery
    moment = utc(source['activity_minute'])
    if moment.astimezone(trading_delivery.DAY).isoformat(timespec='minutes') != source['activity_minute']:
        raise ValueError('use the original displayed activity minute in Japan time without invented seconds')
    receipt = trading.assistant_receipt(db, run, source['report_id']) if db is not None else None
    if not receipt or receipt['record_ref'] != source['record_ref']:
        raise Conflict('the assistant activity must identify the exact confirmed reply at this destination')
    if moment > utc(run['known_at']) or utc(receipt['checked_at']) >= moment + timedelta(minutes=1):
        raise Conflict('the activity minute is outside the confirmed reply and decision window')
    if previous and (source['record_ref'] != previous['record_ref'] or moment < utc(previous['activity_minute'])):
        raise Conflict('the assistant review regressed or the confirmed reply changed')


def _review_choices(payload):
    # Compare decisions, never changing quotes, expiry or eligibility to pay.
    members = (payload.get('choice') or {}).get('members') or {}
    result = {}
    for name, row in members.items():
        if row.get('kind') == 'MONTHLY':
            result['monthly/' + name] = tuple(row.get(k) for k in ('decision', 'amount', 'currency', 'planned_date'))
        elif row.get('kind') == 'TOPUP':
            for group, item in (row.get('groups') or {}).items():
                result['topup/' + group] = tuple(item.get(k) for k in ('decision', 'amount', 'stance'))
    return result


def _same_review(original, pending):
    # The original reply id can be recovered later, without refreshing the analysis.
    left, right = original['source'], pending['source']
    if left != right and not (not left.get('message_id') and right.get('message_id')
                              and {**left, 'message_id': right['message_id']} == right):
        return False
    return all(original.get(k) == pending.get(k) for k in (
        'reviewed_at', 'difference', 'preference', 'disposition', 'basis', 'recheck_when'))


def review_movements(db, at):
    """Compare a carried opinion with the last formal allocation, not a new signal."""
    plan = current(db)
    if not plan or max(plan['known_ms'], plan['recorded_ms']) > millis(at):
        return
    payload = plan['payload']
    pending = [row for row in payload.get('cloud_reviews', ()) if row.get('disposition') == 'PENDING'
               and row.get('reviewed_at') and row['source'].get('run_id') and not row['source']['partial']]
    latest = _review_choices(payload)
    if not pending or not latest:
        return
    # Read the original adoption times together. A nearby version, a
    # later copy or a missing historical body cannot stand in for it.
    times = sorted({millis(row['reviewed_at']) for row in pending})
    slots = ','.join(['%s'] * len(times))
    matches = {}
    for row in db.rows('SELECT known_ms,digest FROM entity_versions WHERE entity_key=%s AND known_ms IN ('
                       + slots + ') AND recorded_ms<=%s AND version<=%s',
                       (plan['entity_key'], *times, plan['recorded_ms'], plan['version'])):
        matches.setdefault(row['known_ms'], []).append(row['digest'])
    archived = {}
    for when, digests in matches.items():
        if len(digests) != 1:
            continue
        try:
            prior = payload if digests[0] == plan['digest'] else db.value(digests[0])['payload']
        except FileNotFoundError:
            continue
        if prior.get('cloud_reviews'):
            archived[when] = (prior['cloud_reviews'], _review_choices(prior))
    changes = {}
    for opinion in pending:
        old, before = archived.get(millis(opinion['reviewed_at']), ((), {}))
        if not before or sum(_same_review(row, opinion) for row in old) != 1:
            continue
        # A missing comparison is distinct from an unchanged decision. Never
        # map a renamed basket to another investment by an approximate name.
        if before.keys() != latest.keys():
            continue
        changes[opinion['source']['run_id']] = sorted(k for k in latest if latest[k] != before[k])
    return {'version': plan['version'], 'changes': changes}


def closed_review_sources(previous, reviews):
    """Remember the last completed native comparison per channel, without carrying old opinions."""
    old = (previous or {}).get('payload', {})
    sources = {s['channel']: s for s in old.get('closed_review_sources', ())}
    for rows in (old.get('cloud_reviews', ()), reviews):
        for row in rows:
            source = row['source']
            if (source.get('partial') is not False or not all(source.get(k) for k in
                    ('run_id', 'message_id', 'completed_at', 'task_id', 'conversation_id'))):
                continue
            channel = source['channel']
            prior = sources.get(channel)
            if prior and utc(source['completed_at']) < utc(prior['completed_at']):
                continue
            if row['disposition'] in ('ADOPT', 'MAINTAIN'):
                sources[channel] = source
            elif prior and prior['run_id'] == source['run_id']:
                del sources[channel]
    return list(sources.values())


def cloud_reviews(previous, updates, run, *, db=None):
    """Repricing retains this run's assessment. Only open issues cross runs."""
    from .contracts import CLOUD_REVIEW
    at = run['known_at']
    same_run = previous and previous['source_ref'] == run['ref']
    rows = previous['payload'].get('cloud_reviews', ()) if previous else ()
    closed = {s['run_id']: s for s in (previous or {}).get('payload', {}).get('closed_review_sources', ())}
    prior = {_review_identity(row['source']): row for row in rows}
    retained = {key: row for key, row in prior.items() if same_run or row['disposition'] == 'PENDING'}
    seen = set()
    for row in updates or ():
        source = row['source']
        key = _review_identity(source)
        if key in seen or (key[0] == 'run' and key[1] != source['run_id']):
            raise ValueError('use each original cloud result once')
        seen.add(key)
        old = prior[key]['source'] if key in prior else closed.get(source.get('run_id'))
        if old and source['partial'] and not old['partial']:
            raise Conflict('retain the previously verified full review under its original identity')
        if key in prior and prior[key]['disposition'] == 'PENDING' and source['partial'] and row['disposition'] != 'PENDING':
            raise Conflict('a truncated original cannot close a pending review')
        if key[0] == 'activity':
            _check_activity(db, source, run, old)
        else:
            import json
            from pathlib import Path
            expected = ('task_id', 'conversation_id')
            config = json.loads(Path(db.settings['host_node_config']).read_bytes())
            registered = config.get('policy_publication', {}).get('sources', {}).get(source['channel'], {})
            if (not all(source.get(k) and source[k] == registered.get(k) for k in expected)
                    or (old and any(k in old and old[k] != source[k] for k in expected))):
                raise Conflict('review the registered native task and original conversation together')
            if old and old.get('message_id') and source.get('message_id') != old['message_id']:
                raise Conflict('the original message for a prior assessment changed')
            completed = utc(source['completed_at'])
            if completed > utc(at):
                raise Conflict('the cited review was not available at this decision time')
            if old and (source['channel'] != old['channel'] or completed != utc(old['completed_at'])):
                raise Conflict('the original review identity or completion time changed')
        fields = {k: decisions._text(row[k], 'cloud review ' + k) for k in CLOUD_REVIEW['required'] if k != 'source'}
        # Repeating a pending note or resolving its original reply id
        # alone does not advance the economic review clock.
        if (key in prior and prior[key]['disposition'] == 'PENDING'
                and (source == old or (not old['partial'] and not old.get('message_id') and source.get('message_id')
                     and source == {**old, 'message_id': source['message_id']}))
                and all(prior[key].get(k) == v for k, v in fields.items())):
            retained[key] = {**prior[key], 'source': source}
        else:
            retained[key] = {'source': source, **fields, 'reviewed_at': at}
    return list(retained.values())


def bound(objects, ref):
    """A holding decision belongs to one exact edition of the joint portfolio."""
    if (not isinstance(ref, dict) or ref.get('object_id') != OBJECT_ID
            or ref.get('kind') != 'PLAN' or type(ref.get('version')) is not int or ref['version'] < 1):
        raise ValueError('bind the original holding portfolio')
    record = objects.get('PLAN', OBJECT_ID, version=ref['version'])
    if not record or record['scope'] != 'PERSONAL' or decisions.binding(record) != ref:
        raise Conflict('the portfolio differs from the original holding decision')
    return record


def held_exposure(holding):
    if holding.get('quantity') is None and Decimal(holding.get('last_verified_bot', {}).get('quantity', '0')) > 0:
        return True
    return any(Decimal(holding.get(field) or '0') > 0
               for field in ('quantity', 'known_quantity', 'last_verified_quantity')) or any(
        Decimal(row.get('quantity') or '0') > 0 for row in holding.get('current_components', {}).values())


def holding_scenarios(view, selected, at):
    from .trading_entry import expired_value
    from .trading_topup import held_group_change
    cost = view.get('risk_account', {}).get('cost_account', {})
    positions = cost.get('positions', {})
    prior = trading_accounts.prior_quantity_times(cost, view.get('account_window_start'))
    estimates = {valuation['holding_estimate']['asset']: valuation['holding_estimate']
                 for source, valuation in selected.items()
                 if source.startswith('valuation/') and valuation.get('holding_estimate')
                 and not expired_value(valuation['holding_estimate'], at)}
    result = {}
    for asset, holding in view.get('holdings', {}).items():
        if asset in trading_accounts.STABLECOINS or not held_exposure(holding):
            continue
        peers = next((p for p in trading_accounts.COMMON_EXPOSURES.values() if asset in p), (asset,))
        estimate = next((estimates[a] for a in (asset, *peers) if a in estimates), {})
        horizon = ('检查点 ' + str(estimate['checkpoint'])) if estimate.get('checkpoint') else estimate.get('horizon')
        group = {a: positions.get(a, {}) for a in peers}
        group[asset] = {**positions.get(asset, {}), 'quantity': holding.get('quantity')}
        # Peers supply price shocks, but only this asset contributes quantity.
        group = {a: r if a == asset else {**r, 'quantity': '0'} for a, r in group.items()}
        fx = view.get('risk_account', {}).get('valuation_fx', {})
        scenarios = ['base', 'adverse', *(k for k in ('delayed', 'risk_value') if estimate.get(k) is not None)]
        limits = {asset: prior[asset]} if asset in prior else {}
        result[asset] = {name: held_group_change(group, estimates, horizon, fx, estimate.get('horizon_days'), name,
                                                 prior=limits)
                         for name in scenarios}
    return result


def _size_conversion(view, asset, position, source, at):
    """Bind both clocks of an account valuation. Never infer an executable exit."""
    from . import binance_costs, binance_prices
    marks = view.get('valuation_marks') or {}
    book = marks.get(asset) or {}
    fx = marks.get('USDT') or {}
    if asset == 'RWUSD':
        # Gross redemption terms use a contemporaneous USDC mark. This
        # instrument has no RWUSDUSDT sale book in the accounting path.
        underlying = marks.get('USDC')
        source = binance_prices.RWUSD_TERMS
        if (not isinstance(underlying, dict)
                or underlying.get('source') != binance_prices.spot_book_url('USDCUSDT')
                or book != {**underlying, 'source': source, 'underlying_source': underlying['source'],
                            'redemption_asset': 'USDC', 'gross_units': '1'}):
            return None
    if (not isinstance(book, dict) or not isinstance(fx, dict)
            or book.get('currency') != 'USDT' or fx.get('currency') != 'USD'
            or book.get('source') != source or position.get('mark_source') != source
            or fx.get('source') != binance_prices.COINBASE + 'ticker'
            or not all(isinstance(row.get(k), str) and row[k]
                       for row in (book, fx) for k in ('price', 'as_of', 'received_at'))):
        return None
    # bookTicker is dated at receipt. The FX ticker dates its last trade.
    # Both reads must be in this account window. Bound the total span as
    # well, including a last trade that may just precede that window.
    try:
        start, end = utc(view['account_window_start']), utc(at)
        trade, received = utc(fx['as_of']), utc(fx['received_at'])
        observed = utc(book['received_at'])
        if (not start <= observed <= end or not start <= received <= end
                or utc(book['as_of']) != observed or trade > received
                or max(observed, received) - min(observed, trade) > timedelta(minutes=1)
                or not all(Decimal(row['price']).is_finite() and Decimal(row['price']) > 0 for row in (book, fx))):
            return None
        price, as_of = binance_costs.dollar_mark(asset, marks)
        if price != Decimal(position['price_usd']) or utc(as_of) != utc(position['mark_as_of']):
            return None
    except (ValueError, TypeError, InvalidOperation, OverflowError):
        return None
    return {'book_at': book['received_at'], 'fx_trade_at': fx['as_of'], 'fx_received_at': fx['received_at']}


def _session_mark(view, asset, session, pos, measured_at, at):
    start = view.get('account_window_start')
    price = Decimal(pos.get('price_usd') or '0')
    if not start or not measured_at or not pos.get('mark_as_of') or price <= 0:
        return None
    from .binance_prices import equity_mark_url
    mark = view.get('valuation_marks', {}).get(asset) or {}
    if (not at or millis(measured_at) > millis(at) or mark.get('source') != equity_mark_url(asset)
            or mark.get('currency') != 'USD' or not mark.get('received_at')
            or not mark.get('as_of') or not session.get('source')
            or not millis(start) <= millis(mark['received_at']) <= millis(at) < millis(session['valid_until'])
            or not millis(session['as_of']) <= millis(session['received_at']) <= millis(start)
            or not millis(session['as_of']) == millis(mark['as_of']) == millis(pos['mark_as_of'])
            or not price == Decimal(mark.get('price') or '0') == Decimal(session['price_usd'])):
        return None
    key = 'account_print' if session.get('basis') == 'ACCOUNT_VALUE_ONLY' else 'regular_close'
    if key == 'account_print' and pos.get('mark_source') != mark['source']:
        return None
    return {key: {**session, 'account_received_at': mark['received_at']}}


def _signed_quantity(row, pos, start):
    """Verify inventory on its own clock. No price or liquidation value."""
    return bool(start and row.get('quantity_basis') == 'VERIFIED_WALLETS' and not row.get('newer_component_change')
                and row.get('as_of') and row['as_of'] == pos.get('quantity_as_of')
                and millis(row['as_of']) >= millis(start)
                and ((pos.get('quality') or {}).get('quantity') or {}).get('status') == 'OBSERVED'
                and Decimal(row.get('quantity') or '0') > 0
                and Decimal(row['quantity']) == Decimal(pos.get('quantity') or '0'))


def _observed_position(view, asset, *, session=None, at=None, size_only=False, clock_gaps=None):
    row = view['holdings'][asset]
    pos = view.get('risk_account', {}).get('cost_account', {}).get('positions', {}).get(asset, {})
    start = view.get('account_window_start')
    quality = pos.get('quality') or {}
    if (not pos.get('mark_as_of') or (quality.get('valuation') or {}).get('status') != 'OBSERVED'
            or not _signed_quantity(row, pos, start) or not Decimal(pos.get('price_usd') or '0') > 0):
        return None
    result = {k: pos[k] for k in ('quantity', 'quantity_as_of', 'price_usd', 'mark_as_of')}
    if session:
        match = _session_mark(view, asset, session, pos, row['as_of'], at)
        if not match:
            return None
        result.update(match)
    elif size_only and at:
        if max(utc(pos['mark_as_of']), utc(row['as_of'])) > utc(at):
            return None
        from . import binance_prices
        source = binance_prices.spot_book_url(asset + 'USDT')
        mark = view.get('valuation_marks', {}).get(asset, {})
        if not isinstance(mark, dict):
            return None
        if (asset == 'RWUSD' or pos.get('mark_source') == source or mark.get('currency') == 'USDT'
                or utc(pos['mark_as_of']) < utc(start)):
            conversion = _size_conversion(view, asset, pos, source, at)
            if not conversion:
                return None
            result['conversion'] = conversion
    elif millis(pos['mark_as_of']) < millis(start):
        if clock_gaps is not None:
            clock_gaps[asset] = {'reason': 'BEFORE_ACCOUNT_WINDOW', 'asset': asset,
                                 'as_of': pos['mark_as_of'], 'window_start': start}
        return None
    return result


def _intraday_equity_mark(view, asset, position, at):
    """The ledger price, product, provider clock and account collection must all agree."""
    from .binance_prices import equity_mark_url
    from .trading_entry import equity_hours
    quote = view.get('valuation_marks', {}).get(asset) or {}
    ledger = view['risk_account']['cost_account']['positions'][asset]
    if (quote.get('currency') != 'USD' or not quote.get('received_at') or not quote.get('as_of')
            or quote.get('source') != equity_mark_url(asset) or ledger.get('mark_source') != quote['source']):
        return None
    try:
        marked = utc(quote['as_of'])
        start, end = utc(view['account_window_start']), utc(at)
        if (not start <= marked <= utc(quote['received_at']) <= end
                or not start <= utc(position['quantity_as_of']) <= end
                or marked != utc(position['mark_as_of']) or not equity_hours(marked) or not equity_hours(at)
                or Decimal(quote['price']) != Decimal(position['price_usd'])):
            return None
        return {k: quote[k] for k in ('source', 'price', 'as_of', 'received_at', 'currency')}
    except (ValueError, TypeError, KeyError, InvalidOperation):
        return None


def exit_mark(view, asset, at):
    """A verified reference value, never a promise of liquidation or an estimate of cost."""
    session = (view.get('regular_closes') or {}).get(asset) or (view.get('matched_account_prints') or {}).get(asset)
    return _observed_position(view, asset, at=at, session=session, size_only=True)


def _observed_holding_case(value):
    # Market adoption has already authenticated literal quotes and calculated
    # observations. Do not require a calculated metric to masquerade as a quote.
    from .trading_quality import _holding_fact
    observed = (value.get('holding_case') or {}).get('observation') or {}
    return bool(observed.get('source') and observed['source'] in value.get('evidence', ())
                and (observed.get('quote') or _holding_fact(value)))


def _intraday_unit(view, value, asset, pos, at):
    """Keep both observations. A ledger mark is not the public bid."""
    from .binance_prices import equity_mark_url
    book = view.get('unit_quotes', {}).get(asset)
    if not book or not at:
        return None
    mark = view.get('valuation_marks', {}).get(asset) or {}
    start = view['account_window_start']
    try:
        if (mark.get('currency') != 'USD' or mark.get('source') != equity_mark_url(asset)
                or pos.get('mark_source') != mark['source']
                or Decimal(mark['price']) != Decimal(pos['price_usd']) or Decimal(mark['price']) <= 0
                or millis(mark['as_of']) != millis(pos['mark_as_of'])
                or not millis(book['open']) <= millis(book['as_of']) <= millis(book['received_at']) <= millis(start)
                or not millis(start) <= millis(mark['as_of']) <= millis(mark['received_at']) <= millis(at)
                or millis(at) >= millis(book['valid_until'])
                or book['source'] != (value.get('reference') or {}).get('source')
                or book['source'] not in value['evidence']):
            return None
        return {'regular_quote': book, 'account_received_at': mark['received_at']}
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return None


def _prior_unit_close(view, value, asset, pos, measured, at):
    """A prior inventory can identify the instrument. Both prices must come from this review."""
    close = (view.get('regular_closes') or {}).get(asset)
    if (not close or not close.get('source') or not close.get('confirmed_at') or not close.get('confirmed_source')
            or close['source'] != (value.get('reference') or {}).get('source')
            or close['source'] not in value.get('evidence', ())
            or not millis(close['as_of']) <= millis(close['confirmed_at']) <= millis(view['account_window_start'])):
        return None
    frozen = value.get('reference_mark')
    if frozen and (frozen.get('kind') != 'FUND_REGULAR' or frozen.get('currency') != 'USD'
                   or frozen.get('observed_ms') != millis(close['as_of'])
                   or Decimal(frozen.get('price') or '0') != Decimal(close['price_usd'])):
        return None
    return _session_mark(view, asset, close, pos, measured, at)


def _conditional_unit(view, value, asset, pos, measured, at, *, quantity=None):
    """Only a forward comparison at an authored net threshold. No current price or exit."""
    from .trading_entry import expired_value
    proof = (view.get('historical_unit_sources') or {}).get(asset)
    observed = value['holding_case']['observation']
    estimate = value['holding_estimate']
    mark = view.get('valuation_marks', {}).get(asset) or {}
    reference = value.get('reference')
    if (not proof or proof not in value.get('evidence', ())
            or reference is not None and reference.get('source') != proof
            or not estimate.get('horizon') or not estimate.get('premise') or expired_value(estimate, at)
            or not mark.get('received_at') or not mark.get('as_of')
            or millis(mark['as_of']) >= millis(view['account_window_start'])
            or not millis(view['account_window_start']) <= millis(mark['received_at']) <= millis(at)
            or mark.get('source') != pos.get('mark_source') or mark.get('price') != pos.get('price_usd')
            or not pos.get('mark_as_of') or millis(mark['as_of']) != millis(pos['mark_as_of'])):
        return None
    if quantity is None:
        if proof == observed.get('source'):
            return None
        inventory = {'quantity_gap': 'WALLET_BALANCE_MISSING'}
    else:
        # A fund's signed inventory and the original distribution can
        # survive the quote. Do not also count its adjusted total return.
        from .binance_prices import PUBLIC_FUNDS
        from .trading_quality import _holding_fact
        frozen = value.get('reference_mark') or {}
        if (asset not in PUBLIC_FUNDS or frozen.get('currency') != 'USD' or not _holding_fact(value)
                or (proof == observed.get('source') and observed.get('metric') != 'amount_usd_per_share')):
            return None
        if frozen.get('kind') == 'PRIOR_CLOSE':
            if frozen.get('source') != proof or reference is not None:
                return None
        elif (frozen.get('kind') != 'FUND_REGULAR' or not reference
              or frozen.get('observed_ms') != millis(mark['as_of'])):
            return None
        inventory = {'quantity': quantity, 'execution': 'RELEASE_REQUIRED'}
    return _unit_values({'conditional_only': True, 'price_gap': 'NO_CURRENT_MARK',
                         'inventory_at': measured, **inventory, 'horizon': estimate['horizon'],
                         'liquidation_cost_included': False}, estimate)


def _unit_mark(view, value, required, at):
    """Assess one security without borrowing an earlier quantity, exit route or proceeds."""
    from .trading_entry import expired_value
    estimate = value.get('holding_estimate') or {}
    asset = estimate.get('asset')
    row = view.get('holdings', {}).get(asset) or {}
    if asset not in required or not view.get('account_window_start') or not at:
        return None
    pos = view.get('risk_account', {}).get('cost_account', {}).get('positions', {}).get(asset) or {}
    quantity = None
    if row.get('gap') == 'WALLET_BALANCE_MISSING':
        change = row.get('component_change') or {}
        if (row.get('quantity') is not None or pos.get('quantity') is not None or pos.get('gap') != row['gap']
                or change.get('scope') != 'SIGNED_WALLET_INVENTORY' or change.get('gap') != row['gap']):
            return None
        measured = change.get('as_of')
    elif (not row.get('gap') and asset in (view.get('historical_unit_sources') or {})
          and 'NO_DIRECT_SPOT_BALANCE' in view.get('sale_capacity', {}).get(asset, {}).get('gaps', ())
          and not any(asset in (view.get(key) or {}) for key in ('regular_closes', 'matched_account_prints', 'unit_quotes'))
          and _signed_quantity(row, pos, view['account_window_start'])):
        measured, quantity = row['as_of'], row['quantity']
    elif (row.get('quantity_basis') == 'WEB_AGGREGATE' and not row.get('gap')
          and (pos.get('quality') or {}).get('quantity', {}).get('status') == 'OBSERVED'
          and not row.get('newer_component_change') and row.get('as_of') == pos.get('quantity_as_of')
          and row.get('quantity') == pos.get('quantity') and Decimal(row.get('quantity') or '0') > 0):
        measured = row.get('as_of')
    else:
        return None
    case = value.get('holding_case') or {}
    if (not measured or millis(measured) > millis(at)
            or (pos.get('quality') or {}).get('valuation', {}).get('status') != 'OBSERVED'
            or value.get('assets') != [asset] or not value.get('assessment')
            or case.get('state') not in ('INTACT', 'OPEN_RISK', 'IMPAIRED')
            or not _observed_holding_case(value) or estimate.get('currency') != 'USD'):
        return None
    if quantity is not None:
        return _conditional_unit(view, value, asset, pos, measured, at, quantity=quantity)
    prior = millis(measured) < millis(view['account_window_start'])
    if prior:
        match = _prior_unit_close(view, value, asset, pos, measured, at)
    elif row.get('gap') == 'WALLET_BALANCE_MISSING':
        session = (view.get('regular_closes') or {}).get(asset) or (view.get('matched_account_prints') or {}).get(asset)
        match = (_session_mark(view, asset, session, pos, measured, at) if session
                 else _intraday_unit(view, value, asset, pos, at))
        if not session and not (view.get('unit_quotes') or {}).get(asset):
            return _conditional_unit(view, value, asset, pos, measured, at)
    else:
        return None
    if not match or any(expired_value(estimate, point) for point in (at, pos['mark_as_of'])):
        return None
    result = {**match, 'price_usd': pos['price_usd'], 'mark_as_of': pos['mark_as_of'],
              'quantity_gap': row.get('gap') or 'WEB_AGGREGATE', 'inventory_at': measured,
              'liquidation_cost_included': False}
    if prior:
        result['execution'] = 'QUANTITY_UNCONFIRMED'
    return _unit_values(result, estimate)


def _unit_values(result, estimate):
    for field in ('base', 'adverse'):
        if estimate.get(field) is None:
            return None
        target = Decimal(estimate[field])
        result[field + '_usd'] = decisions._amount_text(target)
        if not result.get('conditional_only'):
            result[field + '_change_usd'] = decisions._amount_text(target - Decimal(result['price_usd']))
    return result


def _holding_mark(view, value, required, at, *, clock_gaps=None):
    """A private mark supports a holding comparison, never an executable price."""
    from .trading_entry import expired_value
    from .trading_topup import held_group_change
    case = value.get('holding_case') or {}
    estimate = value.get('holding_estimate') or {}
    asset = estimate.get('asset')
    if (asset not in required or asset not in value.get('assets', ()) or not value.get('assessment')
            or case.get('state') not in ('INTACT', 'OPEN_RISK', 'IMPAIRED')
            or not _observed_holding_case(value)):
        return None
    sessions = view.get('regular_closes', {})
    session = sessions.get(asset) or (view.get('matched_account_prints') or {}).get(asset)
    pos = _observed_position(view, asset, session=session, at=at, clock_gaps=clock_gaps)
    if not pos or any(expired_value(estimate, point) for point in (at, pos['mark_as_of'], pos['quantity_as_of'])):
        return None
    fx = view['risk_account'].get('valuation_fx', {})
    unit = estimate.get('currency')
    if unit != 'USD':
        rate = fx.get(unit) or {}
        if (not rate.get('as_of') or millis(rate['as_of']) < millis(view['account_window_start'])
                or Decimal(rate.get('price_usd') or '0') <= 0 or expired_value(estimate, rate['as_of'])):
            return None
        pos['fx'] = {unit: rate}
    horizon = ('检查点 ' + str(estimate['checkpoint'])) if estimate.get('checkpoint') else estimate.get('horizon')
    for name in ('base', 'adverse'):
        scenario = held_group_change({asset: pos}, {asset: estimate}, horizon, fx, estimate.get('horizon_days'), name)
        if scenario['change_usd'] is None or scenario['covered_assets'] != [asset]:
            return None
        pos[name + '_change_usd'] = scenario['change_usd']
    pos['liquidation_cost_included'] = False
    marks = {asset: pos}
    if 'account_print' in pos:
        # Compare only this exact holding. Do not propagate a missing
        # regular close to the token, a peer or an execution condition.
        return marks
    # Share a return shock only. Both prices come from the two instruments,
    # at a common verified close or the same observed intraday instant.
    peers = next((g for g in trading_accounts.COMMON_EXPOSURES.values() if asset in g), ())
    for peer in peers:
        if peer == asset or peer not in required or (asset in sessions) != (peer in sessions):
            continue
        other = _observed_position(view, peer, session=sessions.get(peer), at=at, clock_gaps=clock_gaps)
        if not other:
            continue
        if asset in sessions:
            if sessions[peer]['session'] != sessions[asset]['session']:
                continue
            clocks = {'proxy_close': pos['regular_close']}
        else:
            anchor = _intraday_equity_mark(view, asset, pos, at)
            own = _intraday_equity_mark(view, peer, other, at)
            if not anchor or not own:
                continue
            if utc(own['as_of']) != utc(anchor['as_of']):
                if clock_gaps is not None:
                    clock_gaps[peer] = {'reason': 'INDEX_MARK_TIMES_DIFFER', 'asset': peer,
                                        'as_of': own['as_of'], 'peer': asset, 'peer_as_of': anchor['as_of']}
                continue
            clocks = {'intraday_marks': {asset: anchor, peer: own}}
        group = {asset: {**pos, 'quantity': '0'}, peer: other}
        for name in ('base', 'adverse'):
            case = held_group_change(group, {asset: estimate}, horizon, fx, estimate.get('horizon_days'), name)
            if case['change_usd'] is None or case['index_proxies'].get(peer) != asset:
                break
            other[name + '_change_usd'] = case['change_usd']
        else:
            other.update(index_proxy=asset, liquidation_cost_included=False, **clocks)
            marks[peer] = other
    return marks


def _non_spot_routes(asset, wallets, account, balances, current):
    """Describe offsetting wallet claims without making them transferable spot units."""
    web = account.get('web') or {}
    earned = wallets.get('理财账户') or {}
    flexible = (web.get('main_api') or {}).get('flexible') or {}
    routes = {}
    if (current(earned.get('as_of')) and current(flexible.get('requested_at')) and current(flexible.get('as_of'))
            and millis(flexible['requested_at']) <= millis(flexible['as_of'])):
        products = [p for p in (flexible.get('rows') or {}).values() if p['asset'] == asset]
        if products:
            total = sum(Decimal(p['quantity']) for p in products)
            possible = sum((Decimal(p['planning_limit']) for p in products if p['can_redeem']), Decimal(0))
            shares = balances.get('LD' + asset, {}).get('free')
            ceiling = min(Decimal(earned['quantity']), possible)
            if shares is not None:
                ceiling = min(ceiling, Decimal(shares))
            routes['earn'] = {
                'as_of': flexible['as_of'], 'wallet_at': earned['as_of'], 'wallet_units': earned['quantity'],
                'product_units': trading_accounts.number(total), 'planning_ceiling': trading_accounts.number(ceiling),
                'wallet_minus_products': trading_accounts.number(Decimal(earned['quantity']) - total),
                'collateral_known': all(p.get('collateral') is not None for p in products),
                'requires': ['REDEMPTION_LIMIT', 'NET_RECEIPT', 'SPOT_CREDIT']}
    margin = (web.get('readonly_api') or {}).get('margin_assets') or {}
    statement = (margin.get('assets') or {}).get(asset) or {}
    futures = wallets.get('合约账户（U本位）') or {}
    if (statement and current(futures.get('as_of')) and current(margin.get('requested_at'))
            and current(margin.get('as_of')) and millis(margin['requested_at']) <= millis(margin['as_of'])
            and Decimal(futures['quantity']) == Decimal(statement['wallet_balance'])):
        routes['margin'] = {
            'as_of': margin['as_of'], 'wallet_units': futures['quantity'],
            'margin_available': statement.get('available_balance'), 'eligible': statement.get('multi_asset_eligible'),
            'requires': ['MARGIN_RELEASE', 'TRANSFER_LIMIT', 'SPOT_CREDIT']}
    if '交易机器人' in wallets and current(wallets['交易机器人'].get('as_of')):
        routes['bot'] = {'as_of': wallets['交易机器人']['as_of'], 'wallet_units': wallets['交易机器人']['quantity'],
                         'requires': ['ORDER_RELEASE', 'NET_RETURN', 'SPOT_CREDIT']}
    return routes


def sale_capacity(view, account, funds, at):
    """A sale is limited by the verified spot wallet, not by the size of the exposure."""
    from .binance_ledger import current_spot_fee, received_fee_known
    start = account.get('account_window_start')
    spot = (account.get('scopes') or {}).get('main_spot') or {}
    opening = (funds.get('spot_settlement') or {}).get('open') or {}
    balances = (spot.get('view') or {}).get('balances') or {}
    orders = opening.get('rows')
    cutoff = millis(at)

    def current(value):
        return bool(value and start and millis(start) <= millis(value) <= cutoff)

    verified = (spot.get('tool') == 'BINANCE_API_READONLY' and spot.get('status') == 'CURRENT'
                and spot.get('arguments') == {'scope': 'spot.account'} and spot.get('receipt_digest')
                and current(spot.get('requested_at')) and current(spot.get('as_of'))
                and millis(spot['requested_at']) <= millis(spot['as_of']))
    result = {}
    for asset, holding in view.get('holdings', {}).items():
        if asset in trading_accounts.STABLECOINS or not held_exposure(holding):
            continue
        row = (spot.get('verified_wallets') or {}).get(asset) or {}
        wallets = row.get('wallets') or {}
        wallet = wallets.get('现货账户') or {}
        balance = balances.get(asset) or {}
        item = result[asset] = {'wallets': sorted(wallets), 'gaps': [], 'fees': {}}
        gaps = item['gaps']
        if (not verified or not row or asset in (spot.get('wallet_gaps') or {})
                or holding.get('quantity_basis') != 'VERIFIED_WALLETS' or holding.get('newer_component_change')
                or not current(row.get('as_of')) or not current(holding.get('as_of'))
                or not holding.get('quantity') or not row.get('quantity')
                or Decimal(holding['quantity']) != Decimal(row['quantity'])):
            gaps.append('VERIFY_WALLETS')
        if not gaps:
            routes = _non_spot_routes(asset, wallets, account, balances, current)
            if routes:
                item['non_spot'] = routes
        if not wallet and not balance:
            gaps.append('NO_DIRECT_SPOT_BALANCE' if wallets and not gaps else 'VERIFY_SPOT_BALANCE')
        elif (not current(wallet.get('as_of')) or wallet.get('available') is None
                or not all(balance.get(k) is not None for k in ('quantity', 'free', 'locked'))
                or not wallet.get('quantity')
                or not Decimal(wallet['quantity']) == Decimal(balance['quantity']) ==
                Decimal(balance['free']) + Decimal(balance['locked'])
                or not 0 <= Decimal(balance['free']) == Decimal(wallet['available']) <= Decimal(wallet['quantity'])
                or Decimal(wallet['quantity']) > Decimal(row.get('quantity') or 0)):
            gaps.append('VERIFY_SPOT_BALANCE')
        elif not gaps:
            item.update(free=balance['free'], as_of=spot['as_of'], locked=balance['locked'])
            if Decimal(item['free']) == 0:
                gaps.append('NO_FREE_UNITS')
        units = trading_accounts.STABLECOINS
        symbols = {asset + unit for unit in units}
        unsettled = (funds.get('spot_settlement') or {}).get('unresolved')
        if (not isinstance(orders, dict) or opening.get('gap') or not current(opening.get('requested_at'))
                or not current(opening.get('as_of')) or millis(opening['requested_at']) > millis(opening['as_of'])
                or not isinstance(unsettled, dict)):
            gaps.append('VERIFY_OPEN_ORDERS')
        elif any(order.split('/', 1)[0] in symbols for order in unsettled):
            gaps.append('CHECK_UNSETTLED_ORDER')
        elif any(o.get('side') == 'SELL' and o.get('symbol') in symbols for o in orders.values()):
            gaps.append('CHECK_EXISTING_SELL')
        else:
            item['orders_at'] = opening['as_of']
            item['order_count'] = {unit: sum(o.get('symbol') == asset + unit for o in orders.values())
                                   for unit in sorted(units)}
        for unit in sorted(trading_accounts.STABLECOINS):
            fee = funds.get('spot_fees', {}).get(asset + unit)
            if (current_spot_fee(fee, at) and received_fee_known(fee) and fee.get('source') == 'MACOS_KEYCHAIN'
                    and 0 <= Decimal(fee['taker_pct']) < 100):
                item['fees'][unit] = {k: fee[k] for k in ('as_of', 'taker_pct', 'source')}
        if not item['fees']:
            gaps.append('VERIFY_SELL_FEE')
    return result


def holding_scope(view, selected, *, at, explain=False):
    """The account determines coverage. A rounded web mark never removes an instrument."""
    holdings = view.get('holdings', {})
    required = {a for a, row in holdings.items() if a not in trading_accounts.STABLECOINS and held_exposure(row)}
    by_valuation, by_account_mark, limits, by_thesis = {}, {}, {}, {}
    by_unit = {}
    unmatched = set(required)
    for source_key, value in selected.items():
        if not source_key.startswith('valuation/'):
            continue
        peers = set(value.get('assets', ()))
        for group in trading_accounts.COMMON_EXPOSURES.values():
            if peers.intersection(group):
                peers.update(group)
        unmatched.difference_update(peers)
        covered = peers & required
        direct = covered.intersection(value.get('assets', ()))
        closed = covered.intersection(view.get('regular_closes', {}))
        missing = {a for a in direct if holdings[a].get('gap') == 'WALLET_BALANCE_MISSING'}
        historical = direct.intersection(view.get('historical_unit_sources', {}))
        if (missing or direct & closed or historical) and (unit := _unit_mark(view, value, required, at)):
            by_unit[source_key] = {value['holding_estimate']['asset']: unit}
        quoted = direct - closed - missing if value.get('reference') and value.get('assessment') else set()
        if quoted:
            by_valuation[source_key] = sorted(quoted)
        case = value.get('holding_case') or {}
        if (len(direct) == 1 and not missing and not quoted and not closed and case.get('state') in ('INTACT', 'OPEN_RISK')
                and case.get('observation') and value.get('assessment') and value.get('holding_value_gap')):
            by_thesis[source_key] = sorted(direct)
        if covered - quoted:
            gaps = {} if explain else None
            marks = _holding_mark(view, value, required, at, clock_gaps=gaps)
            if gaps:
                # A missing anchor can also prevent an otherwise unpriced peer
                # from using the same-index return. Do not mix their prices.
                anchor = (value.get('holding_estimate') or {}).get('asset')
                peers = next((g for g in trading_accounts.COMMON_EXPOSURES.values() if anchor in g), ())
                for asset in covered - quoted:
                    gap = gaps.get(asset) or (gaps.get(anchor) if asset in peers else None)
                    if gap:
                        limits.setdefault(asset, []).append({'source': source_key, **gap})
            if marks:
                marks = {k: v for k, v in marks.items() if k not in quoted}
                if marks:
                    by_account_mark[source_key] = marks
                    # A verified fund balance may lack a direct execution route.
                    # Keep the price test symmetric without treating a close as a bid.
                    estimate = value.get('holding_estimate') or {}
                    asset = estimate.get('asset')
                    mark = marks.get(asset) or {}
                    row = holdings.get(asset) or {}
                    capacity = view.get('sale_capacity', {}).get(asset) or {}
                    if (value['assets'] == [asset] and estimate.get('currency') == 'USD'
                            and mark.get('regular_close') and not mark.get('index_proxy')
                            and (value.get('reference_mark') or {}).get('kind') == 'FUND_REGULAR'
                            and row.get('quantity_basis') == 'VERIFIED_WALLETS' and not row.get('gap')
                            and not row.get('newer_component_change') and row.get('quantity') == mark['quantity']
                            and 'NO_DIRECT_SPOT_BALANCE' in capacity.get('gaps', ())):
                        unit = _unit_values({'price_usd': mark['price_usd'], 'mark_as_of': mark['mark_as_of'],
                                             'quantity': mark['quantity'], 'execution': 'RELEASE_REQUIRED',
                                             'liquidation_cost_included': False}, estimate)
                        if unit:
                            by_unit[source_key] = {asset: unit}
    # Compare the combined carrying amount before rounding tiny balances.
    observations, total = {}, Decimal(0)
    for asset in sorted(unmatched):
        pos = _observed_position(view, asset, at=at, size_only=True)
        if not pos:
            continue
        amount = Decimal(pos['quantity']) * Decimal(pos['price_usd'])
        if amount >= trading_accounts.HALF_CENT_USD:
            continue
        total += amount
        observations[asset] = {**pos, 'value_usd': trading_accounts.number(amount)}
    result = {'required': sorted(required), 'by_valuation': by_valuation}
    # A quote can mark the position without valuing its future cash flows.
    # Compare a favorable release with retaining the existing exposure.
    exits = {key: sorted(set(assets) & view.get('economic_exits', {}).keys())
             for key, assets in by_valuation.items()
             if (selected[key].get('holding_case') or {}).get('state') == 'UNESTABLISHED'}
    if any(exits.values()):
        result['exit_test'] = {k: v for k, v in exits.items() if v}
    if by_account_mark:
        result['by_account_mark'] = by_account_mark
    if by_unit:
        result['by_unit'] = by_unit
    if by_thesis:
        result['by_thesis'] = by_thesis
    if limits:
        supported = {a for group in (*by_valuation.values(), *by_account_mark.values()) for a in group}
        unavailable = {asset: limits[asset] for asset in sorted(limits.keys() - supported)}
        if unavailable:
            result['mark_limits'] = unavailable
    if observations and total < trading_accounts.HALF_CENT_USD:
        result.update(observed_size=observations, combined_usd=trading_accounts.number(total))
    return result


def _holding_research(asset):
    # Research routes, never claims that a document or a price was obtained.
    if asset == 'BNB':
        return ('链上原币费用和持续余额、质押净流、销毁和解锁原件',
                '按同一期间去重的持续需求与净供应重算每枚价值，同量扣费卖出后再配置能否胜过持有')
    if asset in ('MINIMAXB', 'ZHIPUB'):
        operations = ('实收、付费转化、推理成本和现金续航' if asset == 'MINIMAXB'
                      else 'API 和部署分部实收、应收账龄和资本开支')
        return ('发行人交易所财报、现金流及附注，代币产品权益和退出条款',
                operations + '能否支持摊薄后每份价值，经汇兑、代币折价和退出成本后与同量净卖出比较')
    if any(asset in group for group in trading_accounts.COMMON_EXPOSURES.values()):
        return ('基金自身净值、跟踪差异、费用和独立盘口，核对同指数两只基金各自的标价时点',
                '比较持有和净退出时，只共用指数变动率。跟踪差异或处置费用足以改判时单独估值')
    if asset == 'BFUSD':
        return ('产品正式兑付及赎回规则、抵押品占用、费用和可兑净额',
                '净赎回额和替代收益能否覆盖放弃的净回报、信用风险和释放抵押品的影响')
    if asset == 'TRX':
        return ('链上真实付费及净发行、理财赎回条款、可用量及同量盘口费率',
                '按可赎数量比较持有期净收益与扣费退出后的替代用途，核对流动性损失')
    return ('该标的原始权益或供需资料、同量买盘及费用凭据',
            '同一期间的独立持有价值与同量扣费卖出再配置净值排序是否改变')


def holding_questions(discipline, view, inputs, market_end, *, at, scope, members):
    """Use the original review clock even when a later view refreshes the evidence."""
    from .trading_delivery import DAY
    tomorrow = utc(at).astimezone(DAY).date() + timedelta(days=1)
    daily = stamp(datetime.combine(tomorrow, datetime.min.time(), DAY))
    # A review may refer to yesterday's decision. Use the current worksheet's
    # clocks for availability, and retain the original date for its review.
    coverage = view.get('assessment_scope')
    result = {}
    for review in discipline.get('assessments', {}).values():
        unit = review.get('basis') == 'UNIT_VALUE'
        if not unit and review.get('decision') not in ('UNRESOLVED', 'PREFER_REDUCTION'):
            continue
        for asset in review.get('assets', ()):
            holding = view.get('holdings', {}).get(asset)
            if not holding or not held_exposure(holding):
                continue
            if coverage is None:
                coverage = holding_scope(view, inputs, at=at, explain=True)
            sources = sorted(k for k, v in inputs.items() if k.startswith('valuation/')
                             and asset in v.get('assets', ()))
            ends = [market_end]
            missing = set() if sources else {'NO_INDEPENDENT_VALUATION'}
            challenges = []
            for anchor in sources:
                source = inputs[anchor]
                for field in ('holding_estimate', 'holding_bounds'):
                    end = (source.get(field) or {}).get('valid_until')
                    if end:
                        ends.append(end)
                if source.get('assets') == [asset]:
                    drivers = source.get('value_drivers') or {}
                    missing.update(drivers.get('gaps') or {})
                    if drivers.get('test'):
                        challenges.append(drivers['test'])
            evidence_until = min(ends, key=millis)
            deadlines = [daily, evidence_until]
            if review.get('exception'):
                deadlines.append(review['exception']['review_at'])
            plans = set()
            for subject, policy in scope.items():
                if policy['kind'] != 'MONTHLY' or asset not in policy['inputs']['weights']:
                    continue
                member = members.get(subject) or {}
                day = member.get('planned_date') or policy.get('planned_date')
                if day:
                    plans.add(day)
                    start = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(policy['calendar']))
                    if start > utc(at):
                        deadlines.append(stamp(start))
                until = member.get('defer_until') or policy.get('deferred_until')
                if until and millis(until) > millis(at):
                    deadlines.append(until)
            prior = (discipline.get('open_questions') or {}).get(asset, {})
            if prior.get('by'):
                deadlines.append(prior['by'])
            lookup, test = _holding_research(asset)
            execution, reason = {}, review['reason']
            if unit and review.get('execution') == 'RELEASE_REQUIRED':
                execution = {'execution': 'RELEASE_REQUIRED', 'preference': discipline['unit_preferences'][asset]}
                lookup = '核对本品种签名持仓、可退出渠道与同量费后净额。常规收盘不能当作可卖价。'
                if (review.get('comparison') or {}).get('conditional_only'):
                    lookup += '补核本品种当期标价，再按已核份额比较净额与两档持有价值。'
                    if (asset in view.get('regular_closes', {}) or asset in view.get('unit_quotes', {})
                            or any(asset in row for row in coverage.get('by_account_mark', {}).values())):
                        deadlines.append(at)
                if (holding.get('quantity') != review['comparison'].get('quantity')
                        or 'NO_DIRECT_SPOT_BALANCE' not in view.get('sale_capacity', {}).get(asset, {}).get('gaps', ())):
                    deadlines.append(at)
            elif unit:
                gap = review.get('execution', 'WALLET_BALANCE_MISSING')
                execution = {'execution': gap, 'preference': discipline['unit_preferences'][asset]}
                reason = ('本轮缺少该品种的签名数量。历史记录只用于识别品种，不能推算持有量、清仓或到账。'
                          if gap == 'QUANTITY_UNCONFIRMED' else
                          '上次签名钱包未列出原持仓，重新核对余额和权益，不能据此推断清仓或到账。')
                lookup = '先查同一代码的签名钱包和结算记录，恢复数量后重比同量净回款。'
                if (review.get('comparison') or {}).get('conditional_only'):
                    reason += '当时也缺当期标价，净额门槛只表示条件。'
                    lookup += '另核本品种新报价与实际退出费。'
                if (holding.get('quantity_basis') == 'VERIFIED_WALLETS' and not holding.get('gap')
                        and not holding.get('newer_component_change') and holding.get('quantity') is not None
                        and view.get('account_window_start') and holding.get('as_of')
                        and millis(view['account_window_start']) <= millis(holding['as_of']) <= millis(at)):
                    execution['execution'] = 'QUANTITY_RESTORED'
                    reason = '本轮已有余额，重新按核实数量评估，不能沿用上轮单位假设。'
                    deadlines.append(at)
            elif review.get('decision') == 'PREFER_REDUCTION':
                execution = {'preference': review['release'], 'execution': 'RELEASE_REQUIRED'}
            result[asset] = {
                'gap': reason, 'limitations': review['limitations'], **execution,
                'reassess_when': review['reconsider_when'], 'compare': test, 'research': lookup,
                **({'current_tests': challenges} if challenges else {}),
                'by': min(deadlines, key=millis), 'evidence_until': evidence_until,
                'valuation': sources, 'value_gaps': sorted(missing),
                **({'mark_limits': coverage['mark_limits'][asset]} if asset in coverage.get('mark_limits', {}) else {}),
                'exit_gaps': view.get('sale_capacity', {}).get(asset, {}).get('gaps', []),
                'evidence': ['spot.holdings.' + asset, 'spot.sale_capacity.' + asset,
                             *('market_inputs.' + source for source in sources)],
                **({'next_plan': min(plans)} if plans else {})}
    return result


def _holding_arguments(reviews, exit_tests=None):
    """Return all missing comparisons together, before pricing or recording any member."""
    required = ('reason', 'countercase', 'alternative', 'tradeoff', 'reconsider_when', 'limitations')
    problems, arguments = {}, {}
    for name, row in reviews.items():
        if not isinstance(row, dict):
            raise ValueError('each holding assessment must be an object')
        fields = {k: row[k].strip() for k in required if isinstance(row.get(k), str) and row[k].strip()}
        arguments[name] = fields
        missing = [k for k in required if k not in fields]
        impact = row.get('report_impact')
        if row.get('decision') == 'PREFER_REDUCTION' and (not isinstance(impact, str) or not impact.strip()):
            missing.append('report_impact')
        if missing:
            problems.setdefault('缺 ' + ', '.join(missing), []).append(name)
        for a, b in (('countercase', 'reconsider_when'), ('tradeoff', 'reason'), ('tradeoff', 'countercase')):
            if a in fields and fields[a] == fields.get(b):
                problems.setdefault(a + ' 复用了 ' + b, []).append(name)
        source, assets = row.get('source'), row.get('assets')
        exposed = (row.get('decision') in ('HOLD', 'REDUCE') and 'basis' not in row
                   and isinstance(source, str) and isinstance(assets, list)
                   and any(a in (exit_tests or {}).get(source, ()) for a in assets if isinstance(a, str)))
        if (exposed or row.get('decision') == 'PREFER_REDUCTION'
                or row.get('basis') in ('WALLET_USE', 'HOLDING_PURPOSE', 'UNIT_VALUE')):
            why = row.get('robustness')
            if not isinstance(why, str) or not why.strip():
                problems.setdefault('缺独立的 robustness', []).append(name)
            else:
                duplicate = next((k for k, value in fields.items() if value == why.strip()), None)
                if duplicate:
                    problems.setdefault('robustness 复用了 ' + duplicate + '，请独立检验更有利的退出条件', []).append(name)
    if problems:
        raise ValueError('。'.join(issue + '（' + ', '.join(names) + '）' for issue, names in problems.items())
                         + '。逐项比较当前持有和净退出。countercase 写最强反证，tradeoff 写释放资金的去向、费用和放弃的收益。')
    return arguments


def _release_preference(review, view, valuation, fields, at):
    """Rank locked exposure without creating a sell instruction or free cash."""
    offer = review.get('release')
    if (len(review['assets']) != 1 or not isinstance(offer, dict)
            or set(offer) != {'route', 'quantity', 'minimum_net_usd'} or not isinstance(offer['route'], str)):
        raise Conflict('PREFER_REDUCTION 仅对单一受限持仓，提供 release={route,quantity,minimum_net_usd}')
    asset = review['assets'][0]
    holding = view['holdings'][asset]
    economic = view.get('economic_exits', {}).get(asset) or {}
    route = view['sale_capacity'].get(asset, {}).get('non_spot', {}).get(offer['route']) or {}
    sample = economic.get('comparison_only') if offer['route'] == 'earn' else None
    if sample and sample.get('basis') == 'SAME_CENT_ONLY':
        route = {**sample, 'as_of': sample['product_at']}
    qty = decisions._decimal(offer['quantity'], 'economic quantity')
    floor = decisions._decimal(offer['minimum_net_usd'], 'economic minimum net USD')
    if (not economic or not route.get('requires') or not route.get('as_of') or millis(route['as_of']) > millis(at)
            or (not sample and holding.get('quantity_basis') != 'VERIFIED_WALLETS') or holding.get('newer_component_change')
            or not 0 < qty <= min(Decimal(route['wallet_units']), Decimal(economic['quantity'])) or floor <= 0):
        raise Conflict('只比较当前已核非现货钱包内的真实数量和正数净回款门槛，不能当作可售或已到账')
    why = decisions._text(review.get('robustness'), 'why the economic threshold compensates lost future use')
    if why in fields.values():
        raise Conflict('说明该净额如何弥补放弃持有的价值、收益或抵押用途以及再配置的代价')
    if review.get('basis') == 'WALLET_USE' and economic.get('observation') and not (
            'source' in review or 'quote' in review):
        source = {'basis': 'WALLET_USE'}
    elif (not review.get('basis') and (review.get('source') or '').startswith('valuation/')
          and valuation.get('assets') == [asset] and valuation.get('assessment')
          and review.get('quote') == valuation['assessment']
          and ((valuation.get('holding_case') or {}).get('observation') or
               (valuation.get('value_drivers') or {}).get('facts'))):
        source = {'source': review['source'], 'quote': review['quote']}
    else:
        raise Conflict('用本产品真实用途或独立经营事实判断存量价值。不能只因无赎回报价改变经济方向')
    release = {'route': offer['route'], 'quantity': decisions._amount_text(qty),
               'minimum_net_usd': decisions._amount_text(floor)}
    return {**source, 'release': release, 'robustness': why, 'comparison': economic,
            'reference_amount_usd': decisions._amount_text(qty * Decimal(economic['reference_usd'])),
            'execution': 'RECONCILE_BEFORE_RELEASE' if sample else 'RELEASE_REQUIRED'}


def holding_discipline(raw, view, selected, scope=None, *, at, db=None, run=None, release_tests=None):
    if not isinstance(raw, dict) or 'decision' in raw:
        raise ValueError('supply spot_discipline.reason and assessments only for the action. '
                         'The service derives the joint decision from individual assessments')
    result = {'reason': decisions._text(raw.get('reason'), 'holding thesis and measured exposure')}
    reviews = raw.get('assessments')
    if not isinstance(reviews, dict):
        raise ValueError('spot_discipline.assessments must be an object keyed by assessment name. '
                         'Give assets and compare holding and reduction even for HOLD')
    from .trading_quality import release_orders
    challenged = {asset for asset in release_tests or {}
                  if 'CASH_AHEAD' in release_orders(release_tests, asset).values()}
    coverage = holding_scope(view, selected, at=at)
    arguments = _holding_arguments(reviews, coverage.get('exit_test'))
    required = set(coverage['required'])
    reviewed, unresolved = set(), set()
    normalized = {}
    impaired = {asset for key, v in selected.items() if key.startswith('valuation/')
                and (v.get('holding_case') or {}).get('state') == 'IMPAIRED'
                for asset in v.get('assets', ())}
    for name, review in reviews.items():
        if not isinstance(review.get('assets'), list):
            raise ValueError('each holding assessment identifies its actual assets')
        if not review['assets'] or not all(isinstance(a, str) for a in review['assets']):
            raise ValueError('identify each instrument in work.spot.assessment_scope.required')
        assets = set(review['assets'])
        if not assets <= required or assets & reviewed or len(assets) != len(review['assets']):
            raise ValueError('assess each instrument exactly once. Outside scope: ' + ', '.join(sorted(assets - required))
                             + '. Repeated: ' + ', '.join(sorted((assets & reviewed) |
                                 {a for a in assets if review['assets'].count(a) > 1})))
        reviewed.update(assets)
        action = review.get('decision')
        if action not in ('HOLD', 'REDUCE', 'PREFER_REDUCTION', 'UNRESOLVED'):
            raise ValueError('each exposure needs its own holding decision')
        if action != 'PREFER_REDUCTION' and 'release' in review:
            raise Conflict('release is only a preference for an observed non-spot balance')
        fields = arguments[name]
        valuation = selected.get(review.get('source'), {})
        if impaired.intersection(assets):
            if action != 'UNRESOLVED' and not review.get('report_impact'):
                raise ValueError('explain how impaired value changes the case for retaining or reducing the existing exposure')
            if action != 'UNRESOLVED' and (valuation.get('holding_case') or {}).get('state') != 'IMPAIRED':
                raise Conflict('assess the impaired position using the actual impairment evidence')
        source = {}
        if 'index_proxy' in review and review.get('basis') != 'ACCOUNT_MARK':
            raise ValueError('index_proxy is only a same-session return shock in by_account_mark')
        if 'minimum_net_per_unit_usd' in review and review.get('basis') != 'UNIT_VALUE':
            raise Conflict('a conditional per-unit threshold requires UNIT_VALUE')
        if review.get('basis') == 'UNIT_VALUE':
            asset = review['assets'][0]
            mark = coverage.get('by_unit', {}).get(review.get('source'), {}).get(asset)
            if (len(assets) != 1 or action not in ('HOLD', 'PREFER_REDUCTION') or not mark
                    or review.get('quote') != valuation.get('assessment') or 'release' in review
                    or 'quantity' in review or not review.get('report_impact')):
                raise Conflict('use one by_unit exposure with its own evidence, no sale or quantity, and report the impact')
            minimum = decisions._decimal(review.get('minimum_net_per_unit_usd'), 'minimum net per unit in USD')
            if minimum <= 0 or (action == 'PREFER_REDUCTION' and not mark.get('conditional_only')
                                and minimum > Decimal(mark['price_usd'])):
                raise Conflict('give a positive unit threshold. A higher required net cannot support reduction at this mark')
            if mark.get('conditional_only'):
                mark = {**mark, **{'net_minus_' + k: decisions._amount_text(minimum - Decimal(mark[k]))
                                   for k in ('base_usd', 'adverse_usd')}}
            test = decisions._text(review.get('robustness'), 'test both unit values, release costs and the opposite choice')
            if test in fields.values():
                raise Conflict('test the favorable alternative separately')
            source = {'basis': 'UNIT_VALUE', 'source': review['source'], 'quote': review['quote'],
                      'minimum_net_per_unit_usd': decisions._amount_text(minimum), 'robustness': test,
                      'comparison': mark, 'execution': mark.get('execution', 'WALLET_BALANCE_MISSING')}
        elif action != 'UNRESOLVED' and any(
                view['holdings'][a].get('gap') == 'WALLET_BALANCE_MISSING' or
                any((group.get(a) or {}).get('quantity_gap') for group in coverage.get('by_unit', {}).values())
                for a in assets):
            raise Conflict('compare only the affected instrument by unit without assigning an unverified quantity')
        elif action == 'PREFER_REDUCTION':
            source = _release_preference(review, view, valuation, fields, at)
        elif review.get('basis') == 'WALLET_USE':
            if len(assets) != 1 or action != 'HOLD' or 'source' in review or 'quote' in review:
                raise Conflict('WALLET_USE only tests retaining one actual product against net release')
            economic = (view.get('economic_exits') or {}).get(review['assets'][0], {})
            if not economic.get('observation'):
                raise Conflict('bind a comparable independent product observation and the verified wallet use')
            test = decisions._text(review.get('robustness'), 'test a favorable redemption against the value of retaining it')
            if test in fields.values():
                raise Conflict('compare even a favorable net exit with the benefit and risk of holding')
            source = {'basis': 'WALLET_USE', 'comparison': economic, 'robustness': test}
        elif review.get('basis') == 'HOLDING_PURPOSE':
            if (action != 'HOLD' or len(assets) != 1 or review.get('quote') != valuation.get('assessment')
                    or not assets <= set(coverage.get('by_thesis', {}).get(review.get('source'), ()))):
                raise Conflict('a purpose-based hold needs this actual observed holding case, not a missing exit quote')
            source = {'basis': 'HOLDING_PURPOSE', 'source': review['source'], 'quote': review['quote'],
                      'robustness': decisions._text(review.get('robustness'),
                                                   'why holding still wins at a feasible favorable net exit')}
            if source['robustness'] in fields.values():
                raise ValueError('separately test what a usable exit would have to deliver to change the holding choice')
        elif review.get('basis') == 'ACCOUNT_MARK':
            marks = coverage.get('by_account_mark', {}).get(review.get('source'), {})
            if action != 'HOLD' or len(assets) != 1 or not assets <= marks.keys() or review.get('quote') != valuation.get('assessment'):
                raise Conflict('ACCOUNT_MARK only supports an explicit HOLD of one matched instrument. '
                               'Use by_account_mark with its exact frozen assessment and current scope')
            asset = review['assets'][0]
            mark = marks[asset]
            if review.get('index_proxy') != mark.get('index_proxy'):
                raise Conflict('explicitly identify the same-index return shock and assess this fund separately')
            source = {'basis': 'ACCOUNT_MARK', 'account_mark': {asset: mark},
                      'source': review['source'], 'quote': review['quote']}
            if mark.get('index_proxy'):
                source['index_proxy'] = mark['index_proxy']
        elif 'basis' in review:
            limited = coverage.get('observed_size', {})
            if (review['basis'] != 'OBSERVED_SIZE' or action != 'HOLD' or not assets <= limited.keys()
                    or 'source' in review or 'quote' in review):
                raise Conflict('check ' + ', '.join(sorted(assets)) + ' in work.spot.assessment_scope. '
                               'OBSERVED_SIZE requires HOLD, no source or quote, and only assets in observed_size. '
                               'Outside observed_size: ' + (', '.join(sorted(assets - limited.keys())) or 'none') +
                               '. For by_valuation omit basis and use its source and exact assessment as quote. '
                               'Review unsupported instruments separately')
            source = {'basis': 'OBSERVED_SIZE', 'observed_size': {a: limited[a] for a in sorted(assets)}}
        elif action != 'UNRESOLVED':
            peers = coverage['by_valuation'].get(review.get('source'), ())
            if not assets.issubset(peers) or review.get('quote') != valuation.get('assessment'):
                if action == 'HOLD' and assets <= coverage.get('by_account_mark', {}).get(review.get('source'), {}).keys():
                    raise Conflict('compare the current account mark and the frozen base and adverse cases. '
                                   'Explicitly choose basis=ACCOUNT_MARK only if the missing executable price '
                                   'does not change HOLD. Otherwise reassess as UNRESOLVED')
                raise Conflict('bind ' + ', '.join(sorted(assets)) + ' to one source in '
                               'work.spot.assessment_scope.by_valuation and its exact assessment. '
                               'Assess any uncovered instrument separately')
            source = {'source': review['source'], 'quote': review['quote']}
            exposed = assets.intersection(coverage.get('exit_test', {}).get(review['source'], ()))
            if exposed:
                test = decisions._text(review.get('robustness'),
                                       'compare the measured favorable exit and residual downside for ' + name)
                if test in fields.values():
                    raise Conflict('compare a favorable release with retaining this exposure and its downside')
                source.update(robustness=test, comparison={a: view['economic_exits'][a] for a in sorted(exposed)})
        else:
            if len(assets) != 1:
                raise Conflict('only leave the actual affected holding unresolved, each with its separate reversal test')
            from .trading_quality import exception
            source['exception'] = exception(review, assets, at, view['market_end'], path=name)
            asset = review['assets'][0]
            exposure = view.get('economic_exits', {}).get(asset)
            unit = next((group[asset] for group in coverage.get('by_unit', {}).values() if asset in group), None)
            if unit and (unit.get('quantity_gap') or unit.get('conditional_only')):
                if source['exception']['issue'] == 'EXPOSURE':
                    raise Conflict(asset + ' 份额、标价和退出缺口分别核。按 by_unit 给 UNIT_VALUE、每份净回门槛与条件方向。'
                                   '若持有价值和释放价值仍无法排序，给真实经济分歧及两侧依据')
                source['exit_test'] = {'per_unit': unit}
            elif exposure:
                source['exit_test'] = exposure
            else:
                # Keep the measured boundary without claiming a sale or a
                # redemption. A zero balance is not inferred from a missing mark.
                pos = exit_mark(view, asset, at)
                source['exit_test'] = ({'quantity': pos['quantity'], 'reference_usd': pos['price_usd'],
                                        'gross_usd': decisions._amount_text(Decimal(pos['quantity']) *
                                                                           Decimal(pos['price_usd']))}
                                       if pos else {'gap': 'NO_VERIFIED_POSITION_MARK'})
            unresolved.update(assets)
        routes = {a: view['sale_capacity'][a]['non_spot'] for a in sorted(assets)
                  if view.get('sale_capacity', {}).get(a, {}).get('non_spot')}
        if action == 'HOLD' and challenged.intersection(assets) and review.get('robustness'):
            source['robustness'] = decisions._text(review['robustness'], 'compare releasing the same units')
        normalized[name] = {**fields, **source, 'assets': sorted(assets), 'decision': action,
                            **({'non_spot': routes} if routes else {})}
        if action == 'UNRESOLVED':
            from .trading_quality import holding_impact
            normalized[name]['report_impact'] = holding_impact(asset, review, source['exception'])
        elif review.get('report_impact'):
            normalized[name]['report_impact'] = decisions._text(review['report_impact'], 'material limitation and its decision impact')
    if reviewed != required:
        raise Conflict('holding comparison omits exposures: ' + ', '.join(sorted(required - reviewed)))
    result.update(assessments=normalized, unresolved_assets=sorted(unresolved),
                  forward_scenarios=holding_scenarios(view, selected, at))
    if raw.get('withdrawn_impacts'):
        # Validated against the locked previous decision and display before
        # adoption. Keep the reason out of the next set of live conditions.
        result['withdrawn_impacts'] = {asset: decisions._text(reason, 'reason for withdrawing the prior holding condition')
                                       for asset, reason in raw['withdrawn_impacts'].items()}
    cuts = raw.get('reductions', {})
    reduced = {a for r in normalized.values() if r['decision'] == 'REDUCE' for a in r['assets']}
    if not isinstance(cuts, dict) or reduced != cuts.keys():
        raise ValueError('give exact original-asset quantities for every REDUCE and no other instrument')
    cases = raw.get('cases', {})
    if not isinstance(cases, dict) or cases.keys() != reduced:
        raise ValueError('give one holding case for each reduced instrument and no other instrument')
    # Classify the resolved part once. No assessed action may be inferred
    # for an empty scope or extended to an unresolved instrument.
    preferences = {r['assets'][0]: r['release'] for r in normalized.values() if 'release' in r}
    units = {}
    for row in normalized.values():
        if row.get('basis') == 'UNIT_VALUE':
            unit = {k: row[k] for k in ('decision', 'minimum_net_per_unit_usd')}
            if row['comparison'].get('conditional_only'):
                unit['price_gap'] = row['comparison']['price_gap']
            if row['execution'] in ('RELEASE_REQUIRED', 'QUANTITY_UNCONFIRMED'):
                unit['execution'] = row['execution']
            units[row['assets'][0]] = unit
    holding = required - unresolved - reduced - preferences.keys() - units.keys()
    if units:
        result['unit_preferences'] = units
    if preferences:
        result['release_preferences'] = preferences
        if holding:
            result['also_holding'] = True
    decision = ('REDUCE' if reduced else 'RELEASE_REQUIRED' if preferences else
                'HOLD' if holding else 'CONDITIONAL' if units else 'UNRESOLVED')
    result['decision'] = decision
    if decision != 'UNRESOLVED' and not (view.get('accounts', {}).get('web_overview') or
                                         view.get('accounts', {}).get('main_spot', {}).get('status') == 'CURRENT'):
        raise Conflict('bind a spot decision to an observed main-account holding scope')
    if cuts:
        result.update(reductions={}, effects={})
    for asset, quantity in cuts.items():
        holding = view.get('holdings', {}).get(asset, {})
        amount = decisions._decimal(quantity, 'spot amount to reduce')
        if asset not in view.get('assets', ()) or not holding.get('quantity') or not 0 < amount <= Decimal(holding['quantity']):
            raise ValueError('reduce only a positive quantity actually held in this instrument')
        basis = cases[asset]
        if not isinstance(basis, dict):
            raise ValueError('each reduced instrument needs its holding case')
        valuation = selected.get(basis.get('source'), {})
        state = valuation.get('holding_case') or {}
        peer_assets = next((m for m in trading_accounts.COMMON_EXPOSURES.values() if asset in m), (asset,))
        if (set(peer_assets).isdisjoint(valuation.get('assets', ())) or not valuation.get('reference') or
                basis.get('quote') != valuation.get('assessment') or not state.get('observation')):
            raise Conflict('tie the reduction to the holding value and the actual shared risk of this asset')
        choice = next(r for r in normalized.values() if asset in r['assets'])
        if db is None or not run or run['known_at'] != at or basis.get('source') != choice.get('source'):
            raise Conflict('use the same holding assessment and a verified sell comparison for this run')
        from .trading_comparison import spot_sale, retention_alternative
        sale = spot_sale(db, run, view, asset=asset, quantity=quantity,
                         currency=basis.get('currency'), book=basis.get('book'))
        sale['holding_comparison'] = retention_alternative(sale, selected, at)
        minimum = decisions._decimal(basis.get('minimum_net'), 'required proceeds after selling fees')
        if not 0 < minimum <= Decimal(sale['net_at_limit']):
            raise Conflict('the full quantity must meet the minimum proceeds even at the limit price after fees')
        sale['minimum_net'] = decisions._amount_text(minimum)
        effect = decisions._text(basis.get('tradeoff'), 'risk relieved versus upside forfeited on the quantity reduced')
        result['effects'][asset] = {'before': holding['quantity'], 'after': decisions._amount_text(Decimal(holding['quantity']) - amount),
                                    'source': basis['source'], 'quote': basis['quote'], 'tradeoff': effect, 'sale': sale}
        result['reductions'][asset] = decisions._amount_text(amount)
    if cuts:
        result['sale_terms'] = {asset: {k: effect['sale'][k] for k in
                                ('currency', 'limit_price', 'minimum_net', 'valid_until')}
                                for asset, effect in result['effects'].items()}
    return result


def _public_findings(result):
    findings = result.get('findings') or {}
    arguments = {key: findings[key] for key in ('opportunities', 'crosscheck', 'risks') if key in findings}
    arguments.update({'markets.' + name: finding for name, finding in findings.get('markets', {}).items()})
    if result.get('cross_market'):
        arguments['cross_market'] = result['cross_market']
    if result.get('conclusion'):
        arguments['conclusion'] = result['conclusion']
    for name, terms in decisions.product_valuations(result).items():
        if terms.get('thesis_keys'):
            arguments['valuation/' + name] = decisions.valuation_theses(result, terms)
    return arguments


def copied_public_paths(result, plan):
    """The public premise is evidence, not yet a conclusion about the personal portfolio."""
    if not isinstance(result.get('primary'), str) or not isinstance(result.get('alternatives'), list):
        return []
    public = {item.strip() for item in (result['primary'], *result['alternatives']) if isinstance(item, str)}
    if result.get('cross_market'):
        for path in ['primary', *(f'alternative/{i}' for i in range(len(result['alternatives'])))]:
            public.add(decisions.investment_text(result, path, include_premise=True).strip())
    cases = [('primary', plan.get('primary'))]
    cases.extend((f'alternatives[{i}]', item) for i, item in enumerate(plan.get('alternatives') or ()))
    return [key for key, item in cases if isinstance(item, str) and item.strip() and item.strip() in public]


def check_personal_paths(result, plan):
    if copied := copied_public_paths(result, plan):
        raise ValueError('、'.join(copied) + ' 只复述公开情景。逐项说明该情景如何影响存量、计划金额或补仓，'
                         '包括共用资金的取舍。首选不变时说明为何不变。')


def scenario_review(database, portfolio, market):
    """Compare the frozen public cases and findings behind the joint allocation."""
    if not portfolio:
        return None
    previous = portfolio['payload']['market']
    market_ref = decisions.binding(market)
    original = (market if previous == market_ref else
                Entities(database).get(previous['kind'], previous['object_id'], version=previous['version']))
    current_result = market['payload']['result']
    current_paths = {key: current_result[key] for key in ('primary', 'alternatives')}
    prior_paths = None
    prior_result = {}
    if original and decisions.binding(original) == previous:
        prior_result = original['payload']['result']
        prior_paths = {key: prior_result[key] for key in current_paths}
    old, new = _public_findings(prior_result), _public_findings(current_result)
    changed = {key: {'previous': old.get(key), 'current': new.get(key)}
               for key in sorted(old.keys() | new.keys()) if old.get(key) != new.get(key)}
    copied = copied_public_paths(prior_result, portfolio['payload'])
    if prior_paths == current_paths and not changed and not copied:
        return None
    requires_adoption = (
        bool(copied)
        or prior_paths is None
        or len(prior_paths['alternatives']) != len(current_paths['alternatives'])
        or current_paths['primary'] in prior_paths['alternatives']
        or prior_paths['primary'] in current_paths['alternatives']
    )
    return {'portfolio': decisions.binding(portfolio), 'market': market_ref, 'prior_market': previous,
            'previous_paths': prior_paths, 'current_paths': current_paths, 'changed_findings': changed,
            'requires_adoption': requires_adoption,
            **({'missing_portfolio_effects': copied} if copied else {})}


def spot_action(discipline):
    action = discipline['decision']
    preferences = discipline.get('release_preferences', {})
    release = ''.join(f"{asset} 倾向在解除限制后减持 {item['quantity']} 枚，"
                      f"门槛为净回款至少 {item['minimum_net_usd']} 美元。"
                      for asset, item in sorted(preferences.items()))
    if release:
        release += '当前受限，须先核释放、到账和同量净价，未计入可用资金。'
    units = discipline.get('unit_preferences', {})
    conditional = ''
    restricted = {}
    for asset, case in sorted(units.items()):
        direction = '倾向保留' if case['decision'] == 'HOLD' else '倾向减持'
        if case.get('execution') == 'RELEASE_REQUIRED' and case.get('price_gap') == 'NO_CURRENT_MARK':
            restricted.setdefault(case['decision'], []).append(f"{asset} {case['minimum_net_per_unit_usd']} 美元")
        elif case.get('execution') == 'RELEASE_REQUIRED':
            conditional += (f"{asset} {direction}，须先核退出渠道，减持须每份净回至少 "
                            f"{case['minimum_net_per_unit_usd']} 美元。")
        elif case.get('price_gap') == 'NO_CURRENT_MARK':
            choice = ('倾向保留，达到门槛后再评估减持' if case['decision'] == 'HOLD' else
                      '仅在达到门槛后才倾向减持')
            conditional += (f"若仍持有 {asset}，{choice}。每份扣费后须净回至少 "
                            f"{case['minimum_net_per_unit_usd']} 美元，当前报价与净回款尚未核实。")
        else:
            conditional += (f"若仍持有 {asset}，{direction}，减持须每份净回至少 "
                            f"{case['minimum_net_per_unit_usd']} 美元。")
    if restricted:
        conditional += '已核份额，仍需核实当前报价、退出渠道和费用。'
        for choice, limits in restricted.items():
            action_if_met = '倾向持有，达到后重评减持' if choice == 'HOLD' else '达到后才倾向减持'
            conditional += '每份净回款门槛为' + '、'.join(limits) + '，' + action_if_met + '。'
    if conditional:
        if all(case.get('execution') != 'RELEASE_REQUIRED' for case in units.values()):
            conditional += '钱包未确认数量，'
        conditional += '未计为可卖余额或可用现金。'
    release += conditional
    if action == 'REDUCE':
        from .trading_report import _display_time
        orders = []
        for asset, qty in discipline['reductions'].items():
            terms = discipline.get('sale_terms', {}).get(asset)
            if not terms:
                raise Conflict('reassess the reduction with current wallet, depth and fee evidence')
            unit = terms['currency']
            orders.append(f"{qty} {asset}，限价不低于 {terms['limit_price']} {unit}，"
                          f"全量成交预计扣费后至少收回 {terms['minimum_net']} {unit}，"
                          f"{_display_time(terms['valid_until'])} 前有效")
        quantities = '。减持 '.join(orders)
        pending = discipline.get('unresolved_assets') or []
        return '已有现货减持 ' + quantities + '。' + release + (' ' + '、'.join(pending) + '的存量安排未决。' if pending else '')
    if action == 'RELEASE_REQUIRED':
        pending = discipline.get('unresolved_assets') or []
        rest = '其余已决持仓继续持有。' if discipline.get('also_holding') else ''
        return release + rest + ('、'.join(pending) + '的存量安排未决。' if pending else '')
    if conditional and action in ('HOLD', 'CONDITIONAL'):
        pending = discipline.get('unresolved_assets') or []
        rest = '其余已决持仓继续持有。' if action == 'HOLD' else ''
        return conditional + rest + ('、'.join(pending) + '的存量安排未决。' if pending else '')
    if action == 'HOLD':
        pending = discipline.get('unresolved_assets') or []
        return ('、'.join(pending) + '仍需比较持有和减持，其余现货继续持有。') if pending else '已有现货继续持有。'
    if discipline.get('unresolved_assets') == []:
        return '本轮没有可逐项判断的存量现货。'
    return '存量现货的持有与减持仍无法排序。'


def _choice(record):
    payload = record['payload']
    result = payload['result']
    choice = {key: result[key] for key in ('decision', 'amount', 'month', 'planned_date', 'defer_until', 'cover_timing') if key in result}
    if 'groups' in result.get('topup', {}):
        from .trading_proportional import actions, decision_terms, payment_terms
        choice['groups'] = decision_terms(actions(result['topup']))
        choice['payment'] = payment_terms(result['topup'])
    elif 'topup' in result:
        plan = result['topup']
        watch = plan.get('watch') or {}
        choice.update(reserves=plan['reserves'], remaining=plan['remaining'], basket=watch.get('basket'),
                      tranche=watch.get('amount'), currency=plan.get('currency'))
        review = result.get('size_review') or {}
        if review:
            choice['cost_coverage'] = review['account_status']
        if 'spot_discipline' in result:  # Historical member-owned decisions retain their original comparison.
            discipline = result['spot_discipline']
            choice.update(spot_action=discipline['decision'], reductions=discipline.get('reductions', {}))
        if result['decision'] == 'BUY':
            choice['tranche_id'] = watch['id']
    if result.get('plan_steps'):
        choice['plan_steps'] = result['plan_steps']
    if 'amount' in choice and 'currency' in payload['policy']:
        choice['currency'] = payload['policy']['currency']
    if 'conditional_actions' in result:
        choice['conditional_actions'] = {state: branch['decision']
                                         for state, branch in result['conditional_actions'].items()}
    if 'value_zone' in result:
        choice['value_zone'] = {key: result['value_zone'][key] for key in ('lower', 'upper', 'quote_unit')}
    return choice


def prior_topup_sources(portfolio, scope):
    """Identify the last adopted comparison, never an executable quote or spendable amount."""
    payload = (portfolio or {}).get('payload') or {}
    subject = 'basket-topup'
    if subject not in scope or subject not in (payload.get('decisions') or {}):
        return {}
    review = (payload.get('member_reviews') or {}).get(subject) or {}
    groups = (review.get('current_choice') or {}).get('groups') or {}
    return {name: row['decisive_source'] for name, row in groups.items()
            if name in scope and row.get('decisive_source')}


def _spot_choices(spot):
    return {asset: row['decision'] for row in (spot.get('assessments') or {}).values()
            if isinstance(row, dict) and isinstance(row.get('assets'), list) and row.get('decision')
            for asset in row['assets'] if isinstance(asset, str)}


def spot_impacts(spot):
    """Use the same per-asset comparison in the draft and after adoption."""
    return {asset: row['report_impact'] for row in (spot.get('assessments') or {}).values()
            if isinstance(row, dict) and isinstance(row.get('assets'), list)
            and isinstance(row.get('report_impact'), str) and row['report_impact'].strip()
            for asset in row['assets'] if isinstance(asset, str)}


def _unit_period(value, asset, unit):
    """Match a published stress amount, never infer the author's source or intent."""
    mark = value.get('reference_mark') or {}
    history = value.get('historical_comparison') or {}
    estimate = value.get('holding_estimate') or {}
    periods = history.get('periods')
    if (value.get('assets') != [asset] or estimate.get('asset') != asset
            or estimate.get('currency') != 'USD' or estimate.get('horizon_days') != 90
            or estimate.get('checkpoint') or estimate.get('horizon') != unit.get('horizon')
            or mark.get('kind') != 'PRIOR_CLOSE' or mark.get('currency') != 'USD'
            or history.get('metric') != 'adjusted_return' or history.get('unit') != 'PERCENT'
            or not isinstance(periods, list) or not periods or not mark.get('session')
            or any(not row.get('source') or row['source'] not in (value.get('evidence') or ())
                   for row in (mark, history))):
        return
    try:
        close = decisions._decimal(mark.get('price'), 'prior close')
        stress = decisions._decimal(unit.get('adverse_usd'), 'unit stress')
        if (not close or not stress or stress != decisions._decimal(estimate.get('adverse'), 'stress')
                or decisions._decimal(unit.get('base_usd'), 'unit base') != decisions._decimal(estimate.get('base'), 'base')):
            return
        matches = []
        for row in periods:
            if not isinstance(row, dict):
                return
            end = datetime.fromisoformat(row['to'])
            days = (end - datetime.fromisoformat(row['from'])).days
            if end > datetime.fromisoformat(mark['session']) or not 90 <= days <= 97:
                return
            move = decisions._decimal(row['total_return_pct'], 'adjusted return', signed=True)
            if (close * (1 + move / 100)).quantize(Decimal('0.01'), ROUND_HALF_UP) == stress:
                matches.append({k: row[k] for k in ('from', 'to', 'total_return_pct')})
    except (KeyError, InvalidOperation, TypeError, ValueError):
        return
    return {'close': close, 'stress': stress, 'session': mark['session'], 'periods': periods,
            'match': matches[0] if len(matches) == 1 else None}


def unit_scenario_changes(db, base, inputs, units):
    """Contrast like-for-like unit assumptions after market freeze, against the checked display only."""
    market = (base or {}).get('public_market') or {}
    if (not units or not base or not base.get('seeded') or not base.get('receipt_checked_at') or base.get('limited')
            or 'allocation.spot' in (base.get('pending_review') or {})
            or not base.get('report_id') or not isinstance(market, dict)
            or market.get('kind') != 'DECISION' or market not in (base.get('decisions') or ())):
        return
    spot = (base.get('allocation_terms') or {}).get('spot') or {}
    previous = None
    changes = {}
    for row in (spot.get('assessments') or {}).values():
        source = row.get('source')
        if (row.get('basis') != 'UNIT_VALUE' or len(row.get('assets') or ()) != 1
                or not isinstance(source, str) or source not in units):
            continue
        asset = row['assets'][0]
        prior = row.get('comparison') or {}
        current = units[source].get(asset) or {}
        if (source != 'valuation/' + asset or not prior.get('horizon') or prior['horizon'] != current.get('horizon')
                or prior.get('adverse_usd') == current.get('adverse_usd')):
            continue
        now = _unit_period(inputs.get(source) or {}, asset, current)
        if not now:
            continue
        # At most one exact edition lookup for the whole private comparison.
        if previous is None:
            try:
                record = decisions._bound_record(Entities(db), market)
            except ValueError:
                return
            previous = record['payload']['result'].get('valuations') or {}
        then = _unit_period(previous.get(asset) or {}, asset, prior)
        if (not then or then['stress'] == now['stress']
                or any(then[k] != now[k] for k in ('close', 'session', 'periods'))):
            continue
        changes[asset] = {'session': now['session'], 'close_usd': decisions._amount_text(now['close']),
                          'displayed': {'stress_usd': prior['adverse_usd'], 'period': then['match']},
                          'current': {'stress_usd': current['adverse_usd'], 'period': now['match']}}
    if changes:
        return {'report_id': base['report_id'], 'displayed_market_version': market['version'], 'assets': changes,
                'review': '同品种、前收和复权区间数据相同，90天每份压力估值有变。period 只表示按前收重算至美分唯一吻合，'
                          '空值表示未唯一吻合。核原假设、选窗理由及对持有、定投和补仓的影响。区分情景变动与新市场事实。'}


def _withdrawn_sensitivities(adopted, scope):
    """Check only a proven loss of coverage against the adopted group.

    An unpriced asset with an unverified quantity rules out the earlier
    stress calculation. A verified quantity alone cannot restore it.
    """
    lost = {}
    for subject, policy in scope.items():
        if policy.get('kind') != 'TOPUP':
            continue
        account = (policy.get('planning_funds') or {}).get('cost_account') or {}
        positions = account.get('positions') or {}
        for name, group in ((adopted.get(subject) or {}).get('groups') or {}).items():
            if 'EXPOSURE_SENSITIVITY' not in (group.get('constraints') or ()):
                continue
            screen = (scope.get(name) or {}).get('planning_screen') or {}
            assets = set(group.get('valuation_gaps') or ()).intersection(screen.get('unpriced') or ())
            missing = []
            for asset in sorted(assets):
                quality = (positions.get(asset) or {}).get('quality') or {}
                if (quality.get('quantity') or {}).get('status') == 'UNKNOWN':
                    missing.append(asset)
            if missing:
                lost.setdefault(subject, {})[name] = missing
    return lost


def comparison_basis(portfolio, base, scope, run):
    """Earlier choices for comparison only. Never project stale prices, orders or available cash."""
    from .trading_report import displayed_modules, exact_passage, spot_lead_passages
    previous = (portfolio or {}).get('payload') or {}
    shown = {}
    passages = ()
    if base and base.get('seeded') and base.get('receipt_checked_at'):
        visible = displayed_modules(base)['allocation']
        shown = {s: item for s, item in (base.get('allocation_terms') or {}).items() if visible.get(s)}
        if ('spot' in shown and not base.get('limited')
                and 'allocation.spot' not in (base.get('pending_review') or {})):
            passages = (visible['spot'], *spot_lead_passages(base))
    adopted = {s: item['current_choice'] for s, item in (previous.get('member_reviews') or {}).items()
               if item.get('current_choice') and s in previous.get('decisions', {})}
    adopted['spot'] = previous.get('spot_discipline') or {}

    def compact(members, *, displayed=False):
        terms = {}
        for s, policy in scope.items():
            item = members.get(s) or {}
            if policy['kind'] == 'MONTHLY' and item:
                terms[s] = {k: item[k] for k in ('decision', 'planned_date', 'amount', 'currency') if k in item}
            if policy['kind'] == 'TOPUP' and item.get('groups'):
                terms[s] = {g: {k: row[k] for k in ('decision', 'thesis', 'stance', 'value', 'direction', 'execution',
                                                      'decisive_source', 'restrictions') if k in row}
                            for g, row in item['groups'].items() if g in scope}
        if members.get('spot'):
            spot = members['spot']
            terms['spot'] = _spot_choices(spot)
            # HOLD can itself carry a release and net-proceeds condition.
            # The displayed side can be shorter than the adopted assessment.
            impacts = {a: text for a, text in spot_impacts(spot).items() if terms['spot'].get(a) == 'HOLD'
                       and (not displayed or any(exact_passage(part, text) for part in passages))}
            if impacts:
                terms['prior_hold_impacts'] = impacts
            # These are previous conditions only, never a current balance
            # or authority to release assets from a wallet.
            exits = {asset: {k: row[k] for k in ('route', 'quantity', 'minimum_net_usd') if k in row}
                     for asset, row in (spot.get('release_preferences') or {}).items()
                     if terms['spot'].get(asset) == 'PREFER_REDUCTION'}
            if exits:
                terms['prior_release_conditions'] = exits
            units = {asset: {k: row[k] for k in ('decision', 'minimum_net_per_unit_usd', 'execution', 'price_gap') if k in row}
                     for asset, row in (spot.get('unit_preferences') or {}).items()
                     if row.get('minimum_net_per_unit_usd') and row.get('decision') == terms['spot'].get(asset)}
            if units:
                terms['prior_unit_conditions'] = units
        return terms

    withdrawn = _withdrawn_sensitivities(adopted, scope)
    return {'previous': compact(adopted), 'displayed': compact(shown, displayed=True),
            **({'withdrawn_sensitivities': withdrawn} if withdrawn else {}),
            'same_run': bool(portfolio and portfolio.get('source_ref') == run['ref']),
            **({k: base[k] for k in ('report_id', 'receipt_ref', 'receipt_checked_at') if k in base} if shown else {})}


def revision_issue(same_run, revision):
    """A second write is a correction or a reassessment, never an automatic retry."""
    if not same_run:
        return '本轮尚无正式组合，不能把前一轮的决定当作本轮修订对象' if revision is not None else None
    if (not isinstance(revision, dict) or revision.keys() != {'kind', 'reason', 'impact'}
            or revision.get('kind') not in ('NEW_EVIDENCE', 'CORRECTION')
            or not all(isinstance(revision[k], str) and revision[k].strip() for k in ('reason', 'impact'))
            or revision['reason'].strip() == revision['impact'].strip()):
        return ('本轮已有正式组合。先读原结果并继续反馈，禁止按同一事实重复采用。'
                '确有新事实或须纠正时给 revision={kind:NEW_EVIDENCE 或 CORRECTION,reason,impact}，'
                '分别说明原错误或新证据、对决定或报告的实际影响')


def check_revision_change(previous, market, records, assessed):
    """A revision note, fresh evaluation clock or changed reuse label alone cannot create another plan."""
    if 'revision' not in assessed:
        return
    old = previous['payload']
    if (old.get('market') != decisions.binding(market) or
            old.get('decisions') != {name: decisions.binding(member) for name, member in records.items()}):
        return
    if any(old.get(k) != assessed.get(k) for k in (
            'choice', 'conclusion', 'primary', 'alternatives', 'interactions', 'compensation',
            'protection_review', 'spot_discipline', 'cloud_reviews', 'unavailable_members')):
        return
    raise Conflict('本轮组合、依据和判断没有变化。继续核反馈和原操作，仅补充修订说明不产生新版本')


def release_impact_issue(basis, spot):
    """Separate a changed direction from an unexamined removal while still holding."""
    if not isinstance(spot, dict) or not isinstance(spot.get('assessments'), dict):
        return
    required = {a for side in ('previous', 'displayed') for a, decision in basis[side].get('spot', {}).items()
                if decision == 'PREFER_REDUCTION'}
    holds = {a for a, action in _spot_choices(spot).items() if action == 'HOLD'}
    absent = holds - spot_impacts(spot).keys()
    missing = absent & required
    problems = []
    if missing:
        problems.append('、'.join(sorted(missing)) + ' 从有条件减持改为持有。用各项 report_impact 说明原条件保留、调整或撤销的依据。'
                        '仍适用的数量和净回门槛写清适用前提，不把原数量视作当前可售额')
    sides = [basis[k].get('prior_hold_impacts', {}) for k in ('previous', 'displayed')]
    removed = (absent - required) & (sides[0].keys() | sides[1].keys())
    reasons = spot.get('withdrawn_impacts', {})
    if not isinstance(reasons, dict) or reasons.keys() - removed:
        problems.append('withdrawn_impacts 只给继续持有且明确撤销原条件的资产，不能同时保留或替代转向说明')
        reasons = {}
    unresolved = [a for a in sorted(removed) if not isinstance(reasons.get(a), str)
                  or not reasons[a].strip() or any(reasons[a].strip() == old.get(a) for old in sides)]
    if unresolved:
        problems.append('、'.join(unresolved) + ' 继续持有却漏了前版或实收的条件。核 comparison_basis 两侧 prior_hold_impacts。'
                        '仍适用或有调整时逐项给 report_impact，真正撤销才在 spot_discipline.withdrawn_impacts 按资产说明依据')
    return '。'.join(problems) or None


def _operating_scope(policy, inputs):
    """Scope statements to what was measured on these legs of this frozen market."""
    weights = (policy.get('inputs') or {}).get('weights') or {}
    observed = {}
    for key, item in inputs.items():
        if not key.startswith('valuation/') or not isinstance(item, dict):
            continue
        if not any(asset in weights for asset in item.get('assets', ())):
            continue
        driver = item.get('value_drivers') or {}
        test = driver.get('operating_test') or {}
        fees = test.get('fee_prices') or {}
        unit = fees.get('unit')
        gaps = driver.get('gaps') or {}
        if test.get('basis') == 'BSC_DOLLAR_FEES_ONLY' and unit == 'BNB_EQUIVALENT_PER_DAY':
            observed[key] = {'unit': unit, 'basis': test['basis'],
                             'period': [test.get('period_start'), test.get('period_end')],
                             'change_pct': {k: v['change_pct'] for k, v in fees.items()
                                            if k.startswith('vs_previous_') and isinstance(v, dict) and 'change_pct' in v},
                             'meaning': '网络费用按日价折为 BNB 等值。区块实付量另看 gas_sample，费率另须分母'}
        elif test.get('basis') == 'REPORTED_PERIOD_FIXED_OTHER_ITEMS':
            missing = [k for k in gaps if k == 'collections' or k.endswith('_collections')]
            if not missing:
                continue
            cash = test.get('cash_flow') or {}
            observed[key] = {'missing': missing, 'period': [test.get('period_start'), test.get('period_end')],
                             'unit': test.get('unit'),
                             'measured': {k: test.get(k, cash.get(k)) for k in (
                                 'operating_outflow', 'equipment_purchases', 'revenue', 'net_operating_cash',
                                 'asset_payments_including_deposits') if k in test or k in cash},
                             'financing_as_of': (test.get('capital_update') or {}).get('as_of'),
                             'meaning': '收入、经营现金消耗和期后融资分开。客户实际收现改善仍需同口径数据'}
    return observed


def _member_facts(policy, result, inputs):
    """Use the same evidence limits for the editable copy and the service pre-write check."""
    problems, facts = [], {}
    if policy['kind'] == 'MONTHLY':
        comparison = result.get('comparison_at_price')
        if isinstance(comparison, dict):
            planned = policy.get('planned_date') or result.get('planned_date')
            try:
                decisions.monthly_checkpoint(comparison.get('checkpoint'), policy, planned)
            except ValueError as exc:
                problems.append(str(exc))
        facts = _operating_scope(policy, inputs)
        if not facts:
            return problems, facts
        # Distinguish a claim about receipts from an explicit condition, a gap
        # or a cash-flow projection. Do not infer the customer's payments.
        reason = result.get('reason')
        clauses = re.split(r'[，。；！？,;\n]', re.sub(r'[ \t]+', '', reason)) if isinstance(reason, str) else []
        if any(v.get('unit') == 'BNB_EQUIVALENT_PER_DAY' for v in facts.values()):
            if any(re.search(r'BNB(?:链上|网络)?费率(?:等值|折算)|(?:网络|链上)费率(?:等值|折算成BNB)', c)
                   and not re.search(r'并非|不能|不可|不代表|误称|不是|未将', c) for c in clauses):
                problems.append('reason 把网络费用折算量写成费率。核 operating_test.fee_prices 的单位及单块实付量，费率另须分母')
        missing = [key for key, scope in facts.items() if scope.get('missing')]
        if missing:
            subjects = [re.escape(k.partition('/')[2]) for k in missing]
            if len(missing) > 1:
                subjects.extend(['两家(?:模型)?公司', '两家模型', '两模型', '模型公司', '两家企业', '模型业务'])
            assertion = re.compile(r'(?:' + '|'.join(subjects) + r').{0,10}?'
                                   r'(?:实收|回款|收现|现金收款)(?:已经|同比|环比|持续|明显|实际|已|的){0,3}'
                                   r'(?:改善|增加|增长|转好)', re.I)
            for clause in clauses:
                match = assertion.search(clause)
                if (match and not re.search(r'若|如能|如果|假设|等待|有待|仍需核|是否|有望|预计|可能|不确定|尚无|未|无从|不能|没有|不足以证明|难以|无法|需证明|须证明|误称|待证',
                                            clause[:match.end()])
                        and not re.search(r'待核|待证|待验|需核|需验|需证|须核|假设|未证|未核|未获|未确认|未验证|不能确认|没有依据|不确定|无实测|才考虑|才可|仍是条件',
                                          clause[match.end():])):
                    problems.append('reason 所称实收改善缺原件。' + '、'.join(missing)
                                    + ' 仍缺客户回款实测。区分经营现金、融资与客户收现，明确假设和可核的变化')
                    break
    elif policy['kind'] == 'TOPUP':
        topup = result.get('topup')
        groups = topup.get('groups') if isinstance(topup, dict) else None
        for name, row in (groups if isinstance(groups, dict) else {}).items():
            if not isinstance(row, dict):
                continue
            basket = (policy.get('baskets') or {}).get(name) or {}
            weights, books = basket.get('weights') or {}, row.get('books') or {}
            if not weights or not isinstance(books, dict):
                continue
            # These are submitted references, not proof of execution, validity
            # or capacity. Their contents and expiry are checked separately.
            quoted = [k for k in weights if isinstance(books.get(k), dict)
                      and books[k].get('type') == 'BLOB' and books[k].get('digest')]
            facts[name] = {'legs': list(weights), 'quoted': quoted, 'missing': [k for k in weights if k not in quoted]}
            if len(quoted) != len(weights):
                continue
            recovery = row.get('recovery') or {}
            for note in (row.get('reconsider_when'), recovery.get('reconsider_when') if isinstance(recovery, dict) else None):
                if not isinstance(note, str) or re.search(r'不同来源|第二来源|另一市场|独立于|交叉验证|另一交易所|第二家|跨市场', note):
                    continue
                for clause in re.split(r'[，。；！？\n]', re.sub(r'\s+', '', note)):
                    match = re.search(r'([一二三四五六七八九\d]+)(?:个|条|腿|项)已核(?:价格|报价|盘口)'
                                      r'(?:与|和|加|及)第([一二三四五六七八九\d]+)(?:个|条|腿|项)(?:独立)?(?:报价|价格|盘口)', clause)
                    if not match or re.search(r'上轮|原先|此前', clause):
                        continue
                    numbers = {v: str(i) for i, v in enumerate('零一二三四五六七八九')}
                    a, b = (numbers.get(n, n) for n in match.groups())
                    if (a, b) == (str(len(quoted) - 1), str(len(quoted))):
                        problems.append(f'{name} reconsider_when 本次已引用全部 {len(quoted)} 腿报价。'
                                        '核实际同量成本、下一窗口和退出条件。另需独立报价时写清不同来源及用途')
                        break
    return list(dict.fromkeys(problems)), facts


def _monthly_coverage_issue(policy, result, gap):
    if not gap or result.get('decision') in (None, 'UNRESOLVED') or result.get('account_constraint'):
        return
    try:
        if not decisions.standing_contribution(policy, result):
            return gap
    except ValueError as exc:
        return str(exc)


def _matches_exposure_trial(row, trial):
    """Only compare the standard direct-book sizes and fees actually remeasured."""
    if (not trial or row.get('decision') != 'WAIT' or trial['books'] != row.get('books')
            or row.get('funding_basis', trial['funding_basis']) != trial['funding_basis']
            or row.keys() & {'basket_comparison', 'decision_case', 'fees', 'pct', 'paths', 'research'}
            or not isinstance(row.get('recovery'), dict) or 'loss_capacity' in row['recovery']):
        return False
    sizes = row.get('sizes', [])
    return isinstance(sizes, list) and all(isinstance(item, dict) and item.keys() == {'pct'}
                                           and item['pct'] in trial['sizes'] for item in sizes)


def draft_comparison(work, body, *, matched_moves=None):
    """Pure comparison on the keyed private worksheet. No decision, feedback or notice is created."""
    from .trading_comparison import monthly_fee_review
    from .trading_proportional import draft_limits, group_changes, thesis_issue
    from .trading_quality import historical_countercase_issue
    basis = work['comparison_basis']
    checks, changes, member_evidence, fee_reviews = [], {}, {}, {}
    spot_pairs = []
    if problem := revision_issue(basis['same_run'], body.get('revision')):
        checks.append(problem)
    hedge = work.get('hedge') or {}
    if hedge.get('policy') and (hedge.get('review') or {}).get('status') not in ('CURRENT', 'UNRESOLVED'):
        checks.append('保护尚未按本轮事实复核。先独立完成保护，再按新工作键复核组合，独立紧急风险照常处理')
    policies = work['policies']

    def compare(path, sides, proposed, *, group=False, limits=None):
        for side, old in sides.items():
            if not old:
                continue
            keys = old.keys() & proposed.keys()
            if group:
                # Compare only fields available before the final price and capacity checks.
                updated = {**old, **{k: proposed[k] for k in keys}}
                keys = group_changes({path: old}, {path: updated}).get(path, set())
            changed = {k: [old[k], proposed[k]] for k in sorted(keys) if old[k] != proposed[k]}
            restrictions = old.get('restrictions') or {}
            for field, state in (limits or {}).items():
                if 'restrictions' in old and restrictions.get(field) != state:
                    changed['access.' + field] = [restrictions.get(field), state]
            if changed:
                changes.setdefault(path, {})[side] = changed

    for entry in body.get('decisions') or ():
        if not isinstance(entry, dict) or not isinstance(entry.get('result'), dict):
            continue
        name, result = entry.get('subject'), entry['result']
        policy = policies.get(name) if isinstance(name, str) else None
        if not policy:
            continue
        problems, facts = _member_facts(policy, result, work.get('market_inputs') or {})
        checks.extend(name + ' ' + message for message in problems)
        if facts:
            member_evidence[name] = facts
        sides = {side: basis[side].get(name, {}) for side in ('previous', 'displayed')}
        if policy['kind'] == 'MONTHLY':
            compare(name, sides, result)
            if fees := monthly_fee_review(policy, result):
                fee_reviews[name] = fees
            gap = (work.get('members') or {}).get(name, {}).get('valuation_gap')
            if issue := _monthly_coverage_issue(policy, result, gap):
                checks.append(name + ' ' + issue)
            if issue := decisions.policy_reason_gap(
                    'MONTHLY', result, name, shared_funds=decisions.shared_funding(policy, policy.get('account_view'))):
                checks.append(name + ' ' + issue)
            comparison = result.get('comparison_at_price')
            # The host only has the worksheet. The pricing client must
            # still establish a matching, live summary before objecting.
            if decisions.manual_spot_pair(comparison, policy.get('currency')):
                spot_pairs.append(name)
            cases = comparison.get('cases') if isinstance(comparison, dict) else None
            if isinstance(cases, list) and any(isinstance(c, dict) and c.get('report_as') for c in cases):
                if issue := decisions.paired_amount_issue(result.get('reason'), policy.get('currency')):
                    checks.append(name + ' ' + issue)
            continue
        topup = result.get('topup')
        if policy['kind'] != 'TOPUP' or not isinstance(topup, dict) or not isinstance(topup.get('groups'), dict):
            continue
        review = (body.get('member_reviews') or {}).get(name) or {}
        for group, row in topup['groups'].items():
            if not isinstance(row, dict):
                continue
            terms = row.get('economics') if isinstance(row.get('economics'), dict) else {}
            proposed = {k: terms[k] for k in ('thesis', 'value') if terms.get(k) not in (None, 'UNKNOWN')}
            if row.get('decision'):
                proposed['decision'] = row['decision']
            recovery = row.get('recovery')
            if isinstance(recovery, dict) and recovery.get('stance'):
                proposed['stance'] = recovery['stance']
                if row.get('decision') == 'WAIT' and not row.get('basket_comparison'):
                    screen = None if row.get('books') or row.get('sizes') else (work.get('entry_screens') or {}).get(group)
                    if issue := historical_countercase_issue(recovery.get('risk_tradeoff'),
                                                             matched=(matched_moves or {}).get(group), entry=screen):
                        checks.append(group + ' ' + issue)
            path = name + '/' + group
            assets = ((policies.get(group) or {}).get('inputs') or {}).get('weights')
            observed = (work.get('product_observations') or {}).get(group)
            limits = {}
            if isinstance(observed, dict):
                try:
                    limits = draft_limits(row, assets, observed)
                except ValueError as exc:
                    checks.append(path + ' ' + str(exc))
            compare(path, {k: v.get(group) for k, v in sides.items()}, proposed, group=True, limits=limits)
            lost = (basis.get('withdrawn_sensitivities') or {}).get(name, {}).get(group)
            trial = (work.get('exposure_changes') or {}).get(group) if name == 'basket-topup' else None
            detail = ''
            if lost:
                # Member review uses exact terms. The separate alert comparison
                # still treats this as a continuing unresolved exposure.
                previous = changes.setdefault(path, {}).setdefault('previous', {})
                previous['exposure_sensitivity'] = ['EXPOSURE_SENSITIVITY', {'quantity_unverified': lost}]
                detail = '。' + '、'.join(lost) + ' 数量未核，原敞口压力测算不能沿用'
            elif _matches_exposure_trial(row, trial):
                previous = changes.setdefault(path, {}).setdefault('previous', {})
                previous['exposure_sensitivity'] = [trial['before'], trial['after']]
                effect = '恢复' if trial['after'] == 'EXPOSURE_SENSITIVITY' else '失效'
                detail = '。同一盘口和档位复算，' + '、'.join(trial['assets']) + ' 敞口压力测算' + effect
            diff = changes.get(path, {})
            evidence = ((policies.get(group) or {}).get('planning_screen') or {}).get('holding_evidence')
            if evidence and (issue := thesis_issue(row, evidence)):
                prior = '，'.join(k + ' ' + str(v['thesis'][0]) for k, v in diff.items() if 'thesis' in v)
                checks.append(group + (' ' + prior + ' → ' + str(terms.get('thesis')) if prior else '') + ' ' + issue)
            if (diff.get('previous') and isinstance(review, dict) and
                    review.get('relation') in ('CONTINUE', 'READY', 'REPRICE')):
                checks.append(group + ' 相对前版改变 ' + '、'.join(diff['previous']) + detail +
                              '。先核实际差异。确有改判用 REVISE，确实无法排序才用 UNRESOLVED')
    spot = body.get('spot_discipline') or {}
    if isinstance(spot, dict) and isinstance(spot.get('assessments'), dict):
        compare('spot', {side: basis[side].get('spot') for side in ('previous', 'displayed')}, _spot_choices(spot))
        impacts = spot_impacts(spot)
        prior = {side: basis[side].get('prior_hold_impacts', {}) for side in ('previous', 'displayed')}
        compare('hold_impacts', prior, {a: impacts.get(a) for a in _spot_choices(spot)})
        if issue := release_impact_issue(basis, spot):
            checks.append(issue)
    return {'validation': checks, 'differences': changes,
            **({'member_evidence': member_evidence} if member_evidence else {}),
            **({'fee_reviews': fee_reviews} if fee_reviews else {}),
            **({'manual_spot_pairs': spot_pairs} if spot_pairs else {})}


def check_member_inputs(db, scope, submitted, inputs, prior_refs, reviews, *, spot=None, view=None, at=None):
    """Report independent, repairable input errors before adopting the first member.

    Leave the final quantity, account and normalized terms checks with adoption.
    A changed economic argument does not itself establish a report obligation.
    """
    issues = []
    for subject, proposal in submitted.items():
        policy, result = scope[subject], proposal.get('result')
        if not isinstance(result, dict):
            continue
        problems, _ = _member_facts(policy, result, inputs)
        issues.extend(subject + ' ' + message for message in problems)
        if policy['kind'] == 'MONTHLY' and at:
            selected = decisions.basket_valuations(inputs, policy)
            gap = decisions.spot_coverage_gap(subject, policy, selected, at=at)
            if issue := _monthly_coverage_issue(policy, result, gap):
                issues.append(subject + ' ' + issue)
        if 'evidence' in proposal:
            try:
                decisions._evidence(proposal['evidence'], required=False)
            except ValueError as exc:
                issues.append(subject + ' ' + str(exc))
        if (result.get('decision') == 'UNRESOLVED'
                and (not isinstance(result.get('gap'), str) or not result['gap'].strip())):
            issues.append(subject + ' UNRESOLVED: result.gap 说明什么新证据会改变本组选择，组内条目不能代替。')
        if (policy['kind'] == 'MONTHLY' and result.get('decision') == 'UNRESOLVED'
                and result.get('account_constraint') is None):
            sources = decisions.monthly_risk_sources(inputs, policy)
            refs = proposal.get('market_refs') or ()
            anchor = result.get('case_basis')
            source = anchor.get('source') if isinstance(anchor, dict) else None
            missing = [field for field in ('material_risk', 'reason')
                       if not isinstance(result.get(field), str) or not result[field].strip()]
            if not isinstance(source, str) or source not in sources or source not in refs:
                missing.append('case_basis 需同时在 market_refs 和本组 monthly_risks 内'
                               if sources else '本组没有符合条件的产品风险，重审未决依据')
            if missing:
                issues.append(subject + ' UNRESOLVED: ' + ', '.join(missing))
        review = reviews.get(subject) if isinstance(reviews, dict) else None
        if policy['kind'] == 'TOPUP' and isinstance(result.get('topup'), dict):
            from .trading_comparison import holding_evidence
            from .trading_proportional import thesis_issue
            groups = result['topup'].get('groups')
            if isinstance(groups, dict) and policy['inputs'].get('opportunity_basis') == 'DISCOUNT_RECOVERY':
                for name, row in groups.items():
                    basket = policy['baskets'].get(name)
                    if isinstance(row, dict) and basket:
                        if issue := thesis_issue(row, holding_evidence(basket['weights'], inputs)):
                            issues.append(name + ' ' + issue)
        if (policy['kind'] != 'TOPUP' or not isinstance(review, dict)
                or review.get('relation') not in ('CONTINUE', 'READY', 'REPRICE')
                or not isinstance(result.get('topup'), dict) or not prior_refs.get(subject)):
            continue
        previous = prior_refs[subject]
        prior = Entities(db).get(previous['kind'], previous['object_id'], version=previous['version'])
        if not prior or decisions.binding(prior) != previous:
            continue
        groups = result['topup'].get('groups')
        if not isinstance(groups, dict):
            continue
        before = _choice(prior).get('groups') or {}
        changes = []
        for group, row in groups.items():
            old = (before.get(group) or {}).get('decisive_source')
            recovery = row.get('recovery') if isinstance(row, dict) else None
            basis = recovery.get('basis') if isinstance(recovery, dict) else None
            source = basis.get('source') if isinstance(basis, dict) else None
            if old and isinstance(source, str) and old != source and source in inputs:
                changes.append(f'{group} {old} -> {source}')
        if changes:
            issues.append(subject + ' 决定性产品变化，' + '，'.join(changes) + '。' + review['relation']
                          + ' 不适用，说明本组改判的经济依据，用 REVISE。确实无法排序才用 UNRESOLVED。'
                          '未变的定投组按各自的比较复核。')
    if issues:
        # A member mismatch must not hide an independent holding defect. On success
        # holding_discipline runs these checks once with the same frozen inputs.
        assessments = spot.get('assessments') if isinstance(spot, dict) else None
        if isinstance(assessments, dict) and view is not None:
            exits = holding_scope(view, inputs, at=at).get('exit_test')
            try:
                _holding_arguments(assessments, exits)
            except ValueError as exc:
                issues.append(str(exc))
        raise ValueError(' | '.join(issues))


def ranking_reference(record, policy, portfolio, at, *, comparison_only=False):
    """Recall the same plan's economic alternatives, never old funding or orders."""
    payload = record['payload']
    previous, result = payload['policy'], payload['result']
    if (policy.get('kind') != 'MONTHLY' or previous.get('kind') != 'MONTHLY'
            or not policy.get('planned_date') or policy['planned_date'] != result.get('planned_date')
            or not policy.get('basis') or any(policy.get(k) != previous.get(k) for k in ('basis', 'budget', 'currency'))
            or (policy.get('inputs') or {}).get('weights') != previous.get('weights')
            or not result.get('valid_until')
            or (not comparison_only and millis(result['valid_until']) <= millis(at))
            or result.get('amount') is None or result.get('runner_up_amount') is None
            or not result.get('comparison_at_price') or decisions.assessment_gap(payload)
            or not portfolio or portfolio['payload'].get('decisions', {}).get(payload['subject']) != decisions.binding(record)):
        return
    history = millis(result['valid_until']) <= millis(at)
    return {'review_only': True, 'version': record['version'], 'currency': policy['currency'],
            **({'expired_at': result['valid_until']} if history else {}),
            'planned_date': result['planned_date'], 'decision': result['decision'], 'amount': result['amount'],
            'runner_up_amount': result['runner_up_amount'],
            **({} if history else {'source': (result.get('case_basis') or {}).get('source')}),
            'branches': [{k: b[k] for k in ('amount', 'when')}
                         for b in result['comparison_at_price'].get('branches', ())]}


def alternative_issues(reviews, members):
    """Verify changes to the next-best or conditional sizes, independently of a stable first choice."""
    from .trading_quality import _text, cash_tokens
    reasons, issues = {}, []
    for subject, row in reviews.items():
        change = row.get('alternative_changes')
        if not change or subject not in members:
            continue
        reason = row.get('reason') or ''
        branches = change.get('conditional_amounts') or {}
        affected = set(branches.get('before', ())) ^ set(branches.get('after', ()))
        if runner := change.get('runner_up_amount'):
            affected.add(runner['after'])
        cited = cash_tokens(reason)
        if any(word in reason for word in ('零档', '零额', '本期不投', '本期零', '归零')):
            cited.add(Decimal(0))
        missing = [v for v in sorted(affected, key=Decimal) if Decimal(v) not in cited]
        if row.get('relation') != 'REVISE' or not _text(reason) or missing:
            issues.append(subject + ' 同期首选不变。用 REVISE 说明改变备选或条件档 '
                          + '、'.join(missing or sorted(affected)) + ' 的新证据与经济取舍')
        reasons.setdefault(_text(reason), []).append(subject)
    for same in reasons.values():
        if len(same) > 1:
            issues.append('、'.join(same) + ' 共用换档说明。分别核对原条件和该组实际变化，不能以账户刷新代替')
    return issues


def compare_members(database, prior_refs, records, reuse, reviews):
    """Bind each author's economic comparison to the actual previous and adopted choices."""
    if not isinstance(reviews, dict) or not reviews.keys() <= records.keys():
        raise ValueError('member reviews must refer to applicable adopted decisions')
    objects = Entities(database)
    compared = {}
    for subject, current_record in records.items():
        previous = prior_refs.get(subject)
        prior_choice = None
        if previous:
            prior = current_record if decisions.binding(current_record) == previous else objects.get(
                previous['kind'], previous['object_id'], version=previous['version'])
            if prior and decisions.binding(prior) == previous:
                prior_choice = _choice(prior)
        current_choice = _choice(current_record)
        row = {'previous': previous, 'previous_choice': prior_choice, 'current_choice': current_choice,
               'adoption': 'REUSED' if subject in reuse else 'ASSESSED'}
        # Keep the arrangement itself independent of its best alternative.
        # A fresh quote alone cannot explain adding/removing a conditional amount.
        if (prior_choice is not None and subject not in reuse and
                current_record['payload']['policy'].get('kind') == 'MONTHLY' and
                prior_choice.get('currency') == current_choice.get('currency')):
            change = decisions.monthly_reassessment(prior['payload']['result'], current_record['payload']['result'])
            if change:
                item = reviews.get(subject)
                if not isinstance(item, dict) or item.get('relation') != 'REVISE':
                    raise Conflict(subject + ' 同期首选未变，' + '、'.join(change)
                                   + ' 已变化。复核原条件和经济差异，确有调整时用 REVISE 说明依据。')
                row['alternative_changes'] = change
        if subject in reviews:
            review = reviews[subject]
            if not isinstance(review, dict) or not {'relation', 'reason'} <= review.keys() <= {
                    'relation', 'reason', 'review_basis', 'public_review_basis'}:
                raise ValueError('a member review needs its relation and decisive reason')
            if 'review_basis' in review and subject not in reuse:
                raise ValueError('a fresh member already binds its current market inputs')
            relation, reason = review['relation'], review['reason']
            if (relation not in ('CONTINUE', 'READY', 'ADDITIONAL', 'REPRICE', 'REVISE', 'NEW', 'UNRESOLVED')
                    or not isinstance(reason, str) or not reason.strip()):
                raise ValueError('invalid relation or empty reasoning for a member review')
            if prior_choice is None and relation in ('CONTINUE', 'READY', 'ADDITIONAL', 'REPRICE', 'REVISE'):
                raise ValueError('a continuing or revised arrangement requires its previous decision')
            if subject in reuse and relation not in ('CONTINUE', 'READY', 'UNRESOLVED'):
                raise ValueError('a new or revised arrangement requires a newly assessed decision')
            if relation in ('CONTINUE', 'READY') and prior_choice != current_choice:
                missing = object()
                different = sorted(k for k in prior_choice.keys() | current_choice.keys()
                                   if prior_choice.get(k, missing) != current_choice.get(k, missing))
                raise ValueError(subject + ' changed ' + ', '.join(different) + '. ' + relation
                                 + ' requires unchanged terms. Review this member separately with REVISE'
                                 ' or, if the choice cannot be ranked, UNRESOLVED')
            if relation == 'REPRICE':
                different = [key for key in ('decision', 'amount', 'currency', 'month', 'planned_date', 'defer_until',
                                              'cover_timing', 'conditional_actions', 'plan_steps', 'groups', 'payment')
                             if prior_choice.get(key) != current_choice.get(key)]
                if different:
                    raise ValueError(subject + ' changed ' + ', '.join(different)
                                     + '. Review the new terms with REVISE or UNRESOLVED, not REPRICE')
            if relation == 'ADDITIONAL' and decisions.binding(current_record) == previous:
                raise ValueError('an additional action must be a separately assessed choice')
            if (relation == 'ADDITIONAL' and current_record['payload']['policy']['kind'] == 'OPPORTUNITY'
                    and current_record['payload']['policy'].get('limit') == 1
                    and prior_choice and prior_choice.get('month') == current_choice.get('month')):
                raise ValueError('reprice the independent monthly opportunity within its existing allowance')
            row.update(relation=relation, reason=reason.strip())
        compared[subject] = row
    if issues := alternative_issues(compared, records):
        raise Conflict('。'.join(issues))
    return compared


def followup(database, target, *, as_of):
    """Look up user feedback and the position review for the exact recommendation, including older plans."""
    objects = Entities(database)
    original = decisions._bound_record(objects, target)
    if original['kind'] != 'PLAN' or original['scope'] != 'PERSONAL' or original['known_ms'] > millis(as_of):
        raise ValueError('follow-up needs a personal recommendation already known at this time')
    root = _arrangement(objects, original, as_of)
    view = _followup(objects, root, as_of)
    if original['digest'] != root['digest']:
        view['queried_decision'] = target
        view['queried_terms'] = _choice(original)
    return view


def first_member_review(objects, member, at):
    """Read the joint decision that first adopted these exact terms."""
    row = objects.db.one(
        'SELECT v.digest FROM dependencies d JOIN entity_versions v ON v.entity_key=d.source_key '
        'AND v.version=d.source_version WHERE d.target_key=%s AND d.target_type=%s AND d.relation=%s '
        'AND d.source_key=%s AND v.known_ms<=%s ORDER BY d.source_version LIMIT 1',
        (member['digest'], 'BLOB', 'PORTFOLIO_DECISION', key('PLAN', OBJECT_ID), millis(at)))
    if row:
        joint = objects.db.value(row['digest'])['payload']
        return joint.get('member_reviews', {}).get(member['payload']['subject'], {})
    return {}


def _arrangement(objects, member, at):
    root = first_member_review(objects, member, at).get('arrangement')
    return decisions._bound_record(objects, root) if root and root != decisions.binding(member) else member


def _followup(objects, original, at):
    exact = decisions.binding(original)
    key = 'trading/review/arrangement/' + identity(exact['object_id'], exact['version'], exact['digest'])
    saved = objects.get('REVIEW', key, as_of=at)
    result = original['payload']['result']
    fields = ('decision', 'reason', 'risk', 'opportunity_cost', 'comparisons', 'comparison_at_price',
              'unranked_comparison', 'direction_comparison', 'conditional_actions')
    if original['payload']['policy'].get('review_focus') == decisions.SHORT_REVIEW:
        fields += ('unit_assessment', 'cover_timing', 'value_zone')
    return {'target': exact, 'object_id': key, 'record': decisions.binding(saved) if saved else None,
            'expected': {k: result[k] for k in fields if k in result},
            **(saved['payload'] if saved else {'confirmations': [], 'adoption': 'UNKNOWN', 'execution': 'UNKNOWN'})}


def followup_context(db, portfolio):
    objects = Entities(db)
    context = {}
    for subject, row in (portfolio or {}).get('payload', {}).get('member_reviews', {}).items():
        details = {}
        accepted = row.get('accepted_arrangement')
        if accepted:
            confirmed = decisions._bound_record(objects, accepted)
            details['accepted_arrangement'] = {'target': accepted, 'choice': _choice(confirmed),
                                               'reason': confirmed['payload']['result']['reason']}
        for name in ('arrangement_feedback', 'last_user_feedback', 'last_retrospective'):
            ref = row.get(name)
            if not ref:
                continue
            record = objects.get('REVIEW', ref['object_id'], version=ref['version'])
            if not record or decisions.binding(record) != ref:
                raise Conflict('the bound personal follow-up is unavailable')
            payload = record['payload']
            target = payload['target']
            if name == 'last_retrospective':
                target = payload['retrospective'].get('target', target)
            original = decisions._bound_record(objects, target)['payload']['result']
            details[name] = {'review': ref, 'original_reason': original['reason'], **payload}
        if details:
            context[subject] = details
    return context


def assessment(market, scopes, conclusion, primary, alternatives, interactions, compensation):
    conclusion = decisions._text(conclusion, 'joint allocation conclusion and the economic trade-off behind it')
    if conclusion in [primary, *alternatives]:
        raise ValueError('decide how to combine the monthly plan and the overlays across the competing paths')
    if not primary.strip() or len(alternatives) != len(market['payload']['result']['alternatives']):
        raise ValueError('assess the primary scenario and each frozen alternative')
    if any(not effect.strip() for effect in alternatives):
        raise ValueError('each frozen alternative needs its joint portfolio effect')
    check_personal_paths(market['payload']['result'], {'primary': primary, 'alternatives': alternatives})
    monthly = {s for s, policy in scopes.items() if policy['kind'] == 'MONTHLY'}
    overlays = scopes.keys() - monthly
    links = set()
    for entry in interactions:
        subject, source = entry['subject'], entry['depends_on']
        if subject == decisions.POSITION_SUBJECT:
            raise ValueError('submit the holdings-based hedge independently with trading.hedge_advice')
        if (subject not in overlays or source not in scopes or subject == source
                or (subject, source) in links or not entry['reason'].strip()):
            raise ValueError('assess compensation against its inputs after fixing the independent monthly contributions')
        links.add((subject, source))
    if not isinstance(compensation, dict) or compensation.keys() != overlays:
        raise ValueError('compare the incremental value of each applicable portfolio overlay')
    for subject, change in compensation.items():
        if (not isinstance(change, dict) or set(change) != {'primary', 'alternatives'}
                or not isinstance(change['alternatives'], list) or len(change['alternatives']) != len(alternatives)
                or not all(isinstance(p, str) and p.strip() for p in [change['primary'], *change['alternatives']])):
            raise ValueError('compare the same baseline with and without the overlay in each frozen scenario')
        sources = {source for member, source in links if member == subject}
        if monthly and not sources.intersection(monthly):
            raise ValueError('link each overlay to the monthly group to which it adds exposure or protection')
        if subject in linked_sources(interactions, sources):
            raise ValueError('compensation dependencies must be acyclic')
    return {'allocation_method': decisions.ALLOCATION_METHOD, 'conclusion': conclusion,
            'primary': primary, 'alternatives': alternatives,
            'interactions': interactions, 'compensation': compensation}


CHOICE_FIELDS = ('reason', 'alternative', 'opportunity_cost', 'risk', 'switch_when')


def _choice_fields(conclusion, arguments):
    if not isinstance(arguments, dict) or set(arguments) != set(CHOICE_FIELDS) | {'response_needed'}:
        raise ValueError('choice needs reason, alternative, opportunity_cost, risk, response_needed and switch_when')
    response = arguments['response_needed']
    if response is not None and type(response) is not bool:
        raise ValueError('assess the need for a portfolio risk response as true, false or null and explain it in risk')
    choice = {k: decisions._text(arguments.get(k), 'joint choice ' + k).strip() for k in CHOICE_FIELDS}
    # Only strip the renderer's identical full sentence before a new adoption.
    # Prior decisions, historical report hashes and different judgements stay intact.
    from .trading_report import RESPONSE_LEADS
    lead = RESPONSE_LEADS[response]
    while choice['risk'].startswith(lead):
        choice['risk'] = choice['risk'][len(lead):].lstrip()
    if not choice['risk'] or choice['risk'].startswith(tuple(RESPONSE_LEADS.values())):
        raise ValueError('choice.risk 需给出与 response_needed 一致的实际风险依据，首句由报告生成')
    fields = {}
    for name, value in {'conclusion': conclusion.strip(), **choice}.items():
        if value in fields:
            raise ValueError(f'{fields[value]} 与 {name} 重复。conclusion 写首选动作，reason 写改变取舍的依据，'
                             'alternative 写真实备选，opportunity_cost 写放弃什么，risk 写风险，switch_when 写改判条件。')
        fields[value] = name
    return choice


def check_proposal(plan, choice, scopes, *, spot=None):
    """Report independent wording and funding issues before writing any members."""
    def funding():
        if not any(decisions.shared_funding(p, p.get('account_view')) for p in scopes.values()):
            return
        fields = {'conclusion': plan['conclusion'], **_scenario_fields(plan)}
        if isinstance(choice, dict):
            fields.update(('choice.' + key, choice.get(key)) for key in CHOICE_FIELDS)
        if any(p['kind'] == 'MONTHLY' for p in scopes.values()):
            gates = [key for key, text in fields.items() if decisions.payment_gate(text)]
            if gates:
                raise ValueError(', '.join(gates) + ' ' + decisions.PLANNING_REASON)
        invalid = [key for key, text in fields.items() if decisions.single_currency_funding(text)]
        if invalid:
            raise ValueError(', '.join(invalid) + ' ' + decisions.SHARED_FUNDING_REASON)

    def timing():
        fields = {'conclusion': plan.get('conclusion')}
        if isinstance(choice, dict):
            fields.update(('choice.' + k, choice.get(k)) for k in CHOICE_FIELDS)
        if isinstance(spot, dict):
            fields['spot_discipline.reason'] = spot.get('reason')
            rows = spot.get('assessments')
            if isinstance(rows, dict):
                for name, row in rows.items():
                    # Unresolved holdings already project their bound event
                    # or the actual economic conflict and reversal.
                    if isinstance(row, dict) and row.get('decision') != 'UNRESOLVED':
                        fields['assessments.' + name + '.report_impact'] = row.get('report_impact')
        if issue := decisions.interim_issue(fields):
            raise ValueError(issue)

    decisions.check_fields({'choice': lambda: _choice_fields(plan['conclusion'], choice),
                            'funding': funding, 'report': timing})


def joint_choice(conclusion, arguments, records, assessed):
    """One adopted recommendation. Commitments come only from the verified members."""
    from .trading_proportional import BASKET_NAMES, aggregate
    choice = _choice_fields(conclusion, arguments)
    decisions.check_joint_reason(' '.join([conclusion, *choice.values()]), records)
    instructions = {}
    for subject, row in sorted(records.items()):
        payload = row['payload']
        result, policy = payload['result'], payload['policy']
        order = {k: result.get(k) for k in ('decision', 'amount', 'valid_until')}
        order.update(kind=policy['kind'], currency=policy.get('currency'))
        if policy['kind'] == 'TOPUP':
            plan = result['topup']
            action, verified = aggregate(plan['groups'])
            if (action != result['decision'] or verified['confirmed_amount'] != result.get('amount')
                    or any(plan.get(k) != v for k, v in verified.items())):
                raise Conflict('the joint choice must use the actual independently approved baskets')
            order.update(currency=trading_accounts.STABLE_POOL, **verified)
            order['groups'] = {}
            for k, r in sorted(plan['groups'].items()):
                end = min(filter(None, (order['valid_until'], r.get('reserve_until'))), key=millis)
                order['groups'][k] = {'label': BASKET_NAMES.get(k, '／'.join(r['weights']) + ' 组'),
                                      'decision': r['decision'], 'amount': r.get('amount'), 'valid_until': end,
                                      'stance': (r.get('recovery') or {}).get('stance')}
        elif policy['kind'] == 'MONTHLY':
            order.update(label=BASKET_NAMES.get(subject, '／'.join(policy['weights']) + ' 组'),
                         planned_date=result.get('planned_date'), defer_until=result.get('defer_until'),
                         planning_status=(result.get('funding_check') or {}).get('status'))
            if (result.get('account_constraint') or {}).get('kind') == 'FUNDING_GAP':
                if result['decision'] != 'UNRESOLVED' or result.get('amount') is not None:
                    raise Conflict('unverified planning principal cannot set an unconditional amount')
                order['funding_unverified'] = True
        elif policy['kind'] == 'OPPORTUNITY':
            order['asset'] = policy['asset']
        instructions[subject] = order
    # Keep the author's independent conclusion for validation and review.
    # For a complete decision the public actions have one signed source.
    display = {'action_source': 'MEMBERS'} if instructions and all(
        r['kind'] in ('MONTHLY', 'TOPUP', 'OPPORTUNITY') for r in instructions.values()) else {}
    return {'preferred': conclusion, **choice, **display, 'response_needed': arguments['response_needed'], 'members': instructions,
            'spot': {k: v for k, v in assessed['spot_discipline'].items()
                     if k in ('decision', 'reductions', 'unresolved_assets', 'sale_terms', 'release_preferences', 'unit_preferences', 'also_holding')}}


def _scenario_fields(plan):
    effects = {'primary': plan.get('primary', '')}
    effects.update((f'alternatives[{i}]', value) for i, value in enumerate(plan.get('alternatives', ())))
    effects.update((f'interactions[{i}].reason', link['reason']) for i, link in enumerate(plan.get('interactions', ())))
    for subject, overlay in plan.get('compensation', {}).items():
        effects[f'compensation.{subject}.primary'] = overlay['primary']
        effects.update((f'compensation.{subject}.alternatives[{i}]', value)
                       for i, value in enumerate(overlay['alternatives']))
    return effects


def scenario_effects(plan):
    # The consumer needs the originating overlay as well as the text.
    return _scenario_fields(plan)


def _selection(record):
    if record is None:
        return None
    payload = record['payload']
    result = payload['result']
    return (payload['policy']['basis'], _choice(record), result.get('material_risk'), result.get('case_basis'),
            result.get('risk_acceptance'), result.get('incremental_value'), result.get('unit_assessment'))


def _links(interactions):
    return {(entry['subject'], entry['depends_on']) for entry in interactions}


def linked_sources(interactions, subjects):
    links = _links(interactions)
    seen = set(subjects)
    while sources := {source for subject, source in links if subject in seen} - seen:
        seen.update(sources)
    return seen.difference(subjects)


def changed_inputs(database, previous, records, *, interactions=None):
    """Return dependents whose linked selection or dependency actually changed."""
    if previous is None:
        return {}
    payload = previous['payload']
    old_links = _links(payload['interactions'])
    new_links = old_links if interactions is None else _links(interactions)
    objects = Entities(database)
    changes = {}
    changed_sources = {}
    for subject, source in sorted(old_links | new_links):
        if subject not in records or subject == decisions.POSITION_SUBJECT:
            continue
        link = (subject, source)
        if link in old_links and link in new_links:
            if source not in changed_sources:
                ref = payload['decisions'][source]
                new = records.get(source)
                changed_sources[source] = False
                if new is None or decisions.binding(new) != ref:
                    old = objects.get('PLAN', ref['object_id'], version=ref['version'])
                    changed_sources[source] = (old is None or decisions.binding(old) != ref
                                               or _selection(old) != _selection(new))
            if not changed_sources[source]:
                continue
        changes.setdefault(subject, []).append(source)
    return changes


def save(database, *, market, records, assessed, run, expected_version):
    objects = Entities(database)
    market_ref = decisions.binding(market)
    refs = {subject: decisions.binding(record) for subject, record in records.items()}
    from .trading_outcomes import evaluation
    payload = {'market': market_ref, 'decisions': refs, **assessed}
    payload['evaluation'] = evaluation(objects, payload, run['known_at'], spot=True)
    until = min((mark[key]['valid_until'] for item in payload.get('spot_discipline', {}).get('assessments', {}).values()
                 for mark in item.get('account_mark', {}).values() for key in ('regular_close', 'proxy_close', 'account_print') if key in mark),
                default=None, key=millis)
    sales = [effect['sale'] for effect in payload.get('spot_discipline', {}).get('effects', {}).values()]
    if sales:
        until = min([sale['valid_until'] for sale in sales] + ([until] if until else []), key=millis)
        if millis(until) <= millis():
            raise Conflict('refresh the sale comparison before adoption')
    evidence = [{'type': 'BLOB', 'digest': market_ref['digest'], 'relation': 'FROZEN_MARKET_BASIS'}]
    evidence += [{**sale['book'], 'relation': 'SPOT_SALE_DEPTH'} for sale in sales]
    evidence += [{'type': 'BLOB', 'digest': refs[subject]['digest'], 'relation': 'PORTFOLIO_DECISION'}
                 for subject in sorted(refs)]
    objects.put({
        'kind': 'PLAN', 'object_id': OBJECT_ID, 'scope': 'PERSONAL',
        'payload': payload, 'known_at': run['known_at'], 'observed_at': run['known_at'],
        'source_ref': run['ref'], 'method_version': run['method_version'],
        'change_reason': 'Adopt the joint allocation decisions', 'valid_until': until,
        'dependencies': evidence,
    }, expected_version=expected_version)
    return current(database)


def _public_changes(db, records, at):
    """Group only the public causes actually awaiting review on these plan members."""
    members = {key('PLAN', decisions.PERSONAL_PREFIX + s): s for s in records}
    if not members:
        return {}
    slots = ','.join(['%s'] * len(members))
    rows = db.rows('SELECT r.entity_key,r.requirement_key,r.cause_version,c.kind,c.object_id,v.digest '
                   'FROM review_requirements r JOIN entities c ON c.entity_key=r.cause_key '
                   'JOIN entity_versions v ON v.entity_key=c.entity_key AND v.version=r.cause_version '
                   f"WHERE r.entity_key IN ({slots}) AND c.scope='PUBLIC' AND c.kind IN ('DECISION','REVIEW') "
                   'AND r.resolved_ms IS NULL AND r.opened_ms<=%s AND v.known_ms<=%s '
                   'ORDER BY r.entity_key,c.object_id,r.cause_version', (*members, millis(at), millis(at)))
    grouped = {}
    for row in rows:
        item = grouped.setdefault(members[row['entity_key']], {'requirements': [], 'causes': {}})
        item['requirements'].append(row['requirement_key'])
        item['causes'][(row['object_id'], row['cause_version'])] = {
            'object_id': row['object_id'], 'kind': row['kind'], 'version': row['cause_version'], 'digest': row['digest']}
    return grouped


def public_review_inputs(db, records, at):
    result = {}
    for subject, group in _public_changes(db, records, at).items():
        causes = []
        for ref in group['causes'].values():
            payload = db.value(ref['digest'])['payload']
            causes.append({'source': ref, 'judgement': payload.get('explanation')
                           or payload.get('result', {}).get('conclusion'), 'condition_id': payload.get('condition_id')})
        result[subject] = {'basis': identity(group['requirements']), 'causes': causes}
    return result


def resolve_public_changes(db, portfolio, records, reviews, run):
    objects = Entities(db)
    for subject, group in _public_changes(db, records, run['known_at']).items():
        basis = identity(group['requirements'])
        review = reviews.get(subject, {})
        if review.get('public_review_basis') != basis:
            raise Conflict('read public_changes and explain which risk survives before adopting ' + subject)
        is_hedge = subject == decisions.POSITION_SUBJECT
        review_id = decisions.REVIEW_PREFIX + ('hedge/' if is_hedge else 'portfolio/') + basis
        record = records[subject]
        objects.put({'kind': 'REVIEW', 'object_id': review_id, 'scope': 'PERSONAL', 'source_ref': run['ref'],
                     'known_at': run['known_at'], 'observed_at': run['known_at'], 'method_version': run['method_version'],
                     'change_reason': 'Assess the public changes against the independent hedge' if is_hedge else
                                      'Assess the outstanding public changes against the scheduled portfolio',
                     'payload': {'subject': decisions.binding(record), 'requirements': group['requirements'],
                                 'outcome': 'REASSESSED', 'explanation': review['reason']},
                     'dependencies': [{'type': 'BLOB', 'digest': portfolio['digest'], 'relation': 'HEDGE_ADVICE' if is_hedge else 'PORTFOLIO_DECISION'},
                                      *({'type': 'BLOB', 'digest': ref['digest'], 'relation': 'REVIEWED_PUBLIC_CHANGE'}
                                        for ref in group['causes'].values())]}, expected_version=0)
        for requirement in group['requirements']:
            objects.resolve(requirement, review_id)
