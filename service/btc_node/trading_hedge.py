"""Main BTC hedge. Independent market, marginal order, dispatch and outcome clocks."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from http.client import HTTPException
from time import monotonic, sleep
import json
import re

from . import binance_prices, trading_decisions as dec
from .codec import Conflict, millis, stamp, utc


PERPETUAL_MARK = 'quote/BTCUSDT-PERP'


def research_mark(db, run, evidence):
    """Last closed BTCUSDT perpetual interval actually admitted by this public decision."""
    from . import trading
    from btc_windows import _plan, _same_product
    from market_observation import normalize
    snapshot = trading.material(db, run)
    cutoff = millis(snapshot['public_cutoff'])
    known = millis(run['known_at'])
    admitted = {r['digest'].removeprefix('sha256:') for r in evidence if r.get('type') == 'BLOB'}
    observed = []

    def include(row, step, digest, end, received):
        if (not cutoff <= end <= millis(received) <= known or millis(row['end']) != end
                or millis(row['time']) != end - step * 1000):
            return
        close = dec._decimal(row['close'], 'closed contract price')
        if close > 0:
            observed.append((end, step, close, digest, received))

    if snapshot['market'] in admitted:
        market = db.value(snapshot['market'])
        dataset = market['datasets'].get('binance_futures_1h', {})
        if (dataset.get('instrument'), dataset.get('market'), dataset.get('quote_unit'),
                dataset.get('interval_seconds')) == ('BTCUSDT', 'PERPETUAL', 'USDT', 3600):
            for row in dataset.get('rows', [])[-1:]:
                include(row, 3600, snapshot['market'], cutoff, snapshot['public_known_at'])
    for receipt in trading._run_originals(db, run['ref'], known, set(), admitted=admitted):
        end = millis(receipt['observed_at'])
        if end < cutoff or end % 300000:
            continue
        stop = end // 1000
        spec, endpoint, _ = _plan('PERP', stop - 300, stop, 300)
        if not _same_product(receipt, 'PERP', 300, endpoint, stop - 300, stop):
            continue
        digest = receipt['digest']
        try:
            bars = normalize(spec, json.loads(db.value(digest)['content']), stop)
            for row in bars['rows']:
                include(row, 300, digest, end, receipt['known_at'])
        except (ValueError, TypeError, KeyError, ArithmeticError, OverflowError):
            continue
    if not observed:
        return {'gap': 'NO_CLOSED_PERPETUAL_PRICE'}
    end, step, price, digest, received = max(observed)
    if any(at == end and value != price for at, _, value, _, _ in observed):
        return {'gap': 'CONFLICTING_PERPETUAL_CLOSE'}
    close = dec._amount_text(price)
    time = stamp(datetime.fromtimestamp(end / 1000, timezone.utc))
    return {'instrument': 'BTCUSDT-PERP', 'observed_at': time, 'known_at': received,
            'interval_seconds': step, 'close': close, 'currency': 'USDT',
            'evidence': [{'type': 'BLOB', 'digest': digest}],
            'assessment': f'BTCUSDT 永续 {time} 闭合收盘价 {close} USDT'}


def book(content, receipt):
    data = json.loads(content)
    if (receipt.get('url') != binance_prices.BTC_PERPETUAL_BOOK or receipt.get('instrument') != 'BTCUSDT-PERP'
            or not isinstance(data, dict) or data.get('symbol') != 'BTCUSDT' or type(data.get('time')) is not int
            or type(data.get('lastUpdateId')) is not int):
        raise ValueError('use the native timestamped BTCUSDT perpetual book')
    when = data['time']
    received = millis(receipt['received_at'])
    if not 0 <= received - millis(receipt['requested_at']) <= 60_000 or not 0 <= received - when <= 60_000:
        raise ValueError('the contract quote is stale or its clock is inconsistent')
    values = {key: dec._decimal(data.get(key), key) for key in ('bidPrice', 'askPrice', 'bidQty', 'askQty')}
    if min(values.values()) <= 0 or values['bidPrice'] > values['askPrice']:
        raise ValueError('use positive, uncrossed bid and ask prices and sizes')
    return {'instrument': 'BTCUSDT-PERP', 'observed_at': stamp(datetime.fromtimestamp(when / 1000, timezone.utc)),
            'received_at': receipt['received_at'], 'update_id': data['lastUpdateId'],
            **{k: dec._amount_text(v) for k, v in values.items()}}


def decision_quote(db, source, market, run_ref, at, *, policy_basis):
    if not isinstance(source, dict) or source.get('type') != 'BLOB' or not isinstance(source.get('digest'), str):
        raise ValueError('use decision_quote=source from trading.book_quote for BTCUSDT-PERP')
    digest = source['digest'].removeprefix('sha256:')
    meta = db.metadata('trading.public.' + digest) or {}
    if (not market or not run_ref or meta.get('execution_basis') != {'market': market, 'run': run_ref}
            or not meta.get('direct_book_receipt') or meta.get('digest') != digest
            or not meta.get('valid_until') or millis(meta['valid_until']) <= millis(at)):
        raise Conflict('re-quote the contract in this run after freezing the independent market')
    from .trading import material_key
    snapshot = db.metadata(material_key(run_ref)) or {}
    account = snapshot.get('account_snapshot')
    current = snapshot.get('latest_books', {}).get('execution/BTCUSDT-PERP')
    if (not account or not policy_basis or snapshot.get('market_binding') != market
            or snapshot.get('protection_basis') != {'account': account, 'policy': policy_basis}
            or not current or current['digest'] != digest):
        raise Conflict('use a fresh contract book for this account, policy and assessment')
    evidence = db.value(digest)
    quote = book(evidence['content'], meta['direct_book_receipt'])
    if (evidence['url'] != binance_prices.BTC_PERPETUAL_BOOK or millis(quote['received_at']) > millis(at)
            or millis(at) - millis(quote['observed_at']) >= 15 * 60_000):
        raise Conflict('refresh the decision book in the current personal phase')
    return {**quote, 'source': {'type': 'BLOB', 'digest': digest}}


def conditional_actions(raw, choice):
    if not isinstance(raw, dict) or raw.keys() != {'ABSENT', 'PRESENT'}:
        raise ValueError('current short unknown: supply conditional_actions.ABSENT and PRESENT with decision and reason')
    result = {}
    for key, branch in raw.items():
        actions = {'INCREASE', 'KEEP'} if key == 'ABSENT' else dec.SHORT_DIRECTIONS | {'EXIT'}
        if not isinstance(branch, dict) or branch.get('decision') not in actions:
            raise ValueError('compare opening vs staying flat, and separately evaluate an existing short')
        if key == 'PRESENT' and branch['decision'] != choice:
            raise ValueError('use the conditional PRESENT decision for the held-position comparison')
        result[key] = {'decision': branch['decision'], 'reason': dec._text(branch.get('reason'), key + ' hedge rationale')}
    return result


def hedge_effects(scenarios, quote):
    """Opening crosses the bid. Keeping a short forgoes covering at today's ask."""
    for s in scenarios:
        gross = Decimal(quote['askPrice']) - Decimal(s['exit_price'])
        cost = s.get('hold_cost_difference')
        net = (gross + Decimal(s['funding']) - Decimal(cost)
               if cost is not None and s.get('funding') is not None else None)
        s['hold_minus_cover_per_btc'] = dec._amount_text(net) if net is not None else None
        # Keep an unsettled transfer out of both net amounts. Only compare costs we can price.
        if s.get('funding') is None:
            if s.get('fees_slippage') is not None:
                s['open_before_funding_per_btc'] = dec._amount_text(
                    Decimal(s['gross_per_btc']) - Decimal(s['fees_slippage']))
            if cost is not None:
                s['hold_before_funding_per_btc'] = dec._amount_text(gross - Decimal(cost))
        if s.get('spot_change') is not None:
            change = Decimal(s['spot_change'])
            s['basis_change'] = dec._amount_text(Decimal(s['exit_price']) - Decimal(quote['bidPrice']) - change)
            if 'per_btc' in s:
                s['per_btc']['keep_existing'] = dec._amount_text(change + net) if net is not None else None
        if s.get('role'):
            _sale_parity(s)


def _sale_parity(case):
    """At equal proceeds, spot change + sale cost + incremental short return sum to zero."""
    spot = ('spot_change', 'spot_sale_cost')
    known = sum((Decimal(case[k]) for k in spot if case.get(k) is not None), Decimal(0))
    for leg, net, partial in (
            ('new_short', 'net_per_btc', 'open_before_funding_per_btc'),
            ('keep_vs_cover', 'hold_minus_cover_per_btc', 'hold_before_funding_per_btc')):
        # An unknown signed funding transfer belongs on the left of the equation, never in a net return.
        value = case.get(net) if case.get('funding') is not None else case.get(partial)
        if value is None:
            continue
        remaining = [k for k in (*spot, 'funding') if case.get(k) is None]
        difference = dec._amount_text(-known - Decimal(value))
        case.setdefault('sale_parity', {})[leg] = (
            {'terms': remaining, 'break_even_sum': difference} if remaining else {'sell_minus_hedged': difference})


def _short_limit(api, quote, exposure, sell):
    """Conditional opening bound only. Do not add cross-collateral lines or infer a liquidation price."""
    mode, config = api.get('account_mode') or {}, api.get('contract_config') or {}
    rate, balance = api.get('commission_quote') or {}, api.get('usdt_balance') or {}
    missing = []
    if (mode.get('gap') or type(mode.get('multi_asset')) is not bool
            or type(mode.get('dual_side')) is not bool):
        missing.append('ACCOUNT_MODE')
    elif mode['multi_asset']:
        missing.append('JOINT_COLLATERAL')
    if (config.get('gap') or config.get('symbol') != 'BTCUSDT' or not config.get('leverage')
            or not config.get('max_notional') or config.get('margin_type') not in ('CROSSED', 'ISOLATED')):
        missing.append('CONTRACT_CONFIG')
    if rate.get('gap') or rate.get('symbol') != 'BTCUSDT' or rate.get('taker_bps') is None:
        missing.append('TAKER_FEE')
    if balance.get('gap') or balance.get('asset') != 'USDT' or balance.get('available_balance') is None:
        missing.append('AVAILABLE_MARGIN')
    if exposure.get('may_reverse'):
        missing.append('REVERSAL_ORDER')
    if not exposure.get('wallets_reconciled'):
        missing.append('SPOT_RECONCILIATION')
    if missing:
        return {'gaps': missing}
    price = Decimal(quote['bidPrice'])
    margin = max(Decimal(0), Decimal(balance['available_balance']))
    taker = Decimal(rate['taker_bps']) / 10000
    room = Decimal(config['max_notional']) / price - Decimal(exposure['maximum_short_btc'])
    initial = price / config['leverage']
    bound = max(Decimal(0), min(room, sell, margin / (initial + price * taker)))
    return {'ceiling_btc': dec._amount_text(bound), 'margin_type': config['margin_type'],
            'leverage': config['leverage'], 'initial_margin_at_ceiling_usdt': dec._amount_text(initial * bound),
            'opening_taker_fee_usdt': dec._amount_text(bound * price * taker),
            'basis': 'INITIAL_MARGIN_AND_ENTRY_FEE_ONLY'}


def _verified_fee(refresh, quote):
    api = refresh.get('readonly_api') or {}
    fee = api.get('commission_quote') or {}
    state = refresh.get('confirmed_status')
    exposure = refresh.get('btc_exposure') or {}
    if (not quote or quote.get('instrument') != 'BTCUSDT-PERP' or not exposure or exposure.get('gap')
            or refresh.get('gap') or refresh.get('product') != 'USD-M' or refresh.get('instrument') != 'BTCUSDT'
            or state not in ('ABSENT', 'PRESENT') or refresh.get('confirmed_source') != 'BINANCE_API_READONLY'
            or not refresh.get('confirmed_as_of') or refresh['confirmed_as_of'] != (api.get('positions') or {}).get('as_of')
            or api.get('channel') != 'MACOS_KEYCHAIN' or api.get('symbol') != 'BTCUSDT'
            or fee.get('symbol') != 'BTCUSDT' or 'gap' in fee or fee.get('taker_bps') is None
            or not fee.get('as_of') or not api.get('completed_at') or not quote.get('received_at')
            or not millis(fee['as_of']) <= millis(api['completed_at']) <= millis(quote['received_at'])):
        return None
    return fee


def _taker_reference(refresh, quote, scenarios):
    """Per BTC, price only missing cost legs. Leave the forecast and sale parity untouched."""
    fee = _verified_fee(refresh, quote)
    if fee is None:
        return {}
    exposure, state = refresh['btc_exposure'], refresh['confirmed_status']
    rate = Decimal(fee['taker_bps']) / 10000
    bid, ask = Decimal(quote['bidPrice']), Decimal(quote['askPrice'])
    opening = Decimal(exposure.get('additional_ceiling_btc', '0')) > 0
    holding = state == 'PRESENT' and Decimal(exposure.get('coverable_btc', '0')) > 0
    result = {}
    for case in scenarios:
        role = case.get('role')
        if not role:
            continue
        close = Decimal(case['exit_price'])
        # A missing funding observation stays missing in the scenario and in the report.
        funding = Decimal(case['funding']) if case.get('funding') is not None else Decimal(0)
        if opening and case.get('fees_slippage') is None:
            change = bid - close - (bid + close) * rate + funding
            result.setdefault('open', {})[role] = dec._amount_text(change)
        if holding and case.get('hold_cost_difference') is None:
            # The original opening cost is sunk. Compare two possible cover dates.
            change = ask - close - (close - ask) * rate + funding
            result.setdefault('hold', {})[role] = dec._amount_text(change)
    return result


def portfolio_risk(objects, record, portfolio, run, market, account, policy):
    """Separate the dated hedge comparison from the allocation decision. Never obtain a quote here."""
    def basis(row):
        data = row['payload']
        if (row['source_ref'] != run['ref'] or data['market'] != market or not account
                or data['account_basis'].get('snapshot') != account or not policy
                or data['policy']['basis'] != policy or row['known_ms'] > millis(run['known_at'])):
            return
        result = data['result']
        unit = result.get('unit_assessment') or {}
        protection = unit.get('protection') or {}
        quote = unit.get('decision_quote') or {}
        if (not protection.get('until') or not quote.get('observed_at') or not quote.get('received_at')
                or not millis(quote['observed_at']) <= millis(quote['received_at']) <= row['known_ms']):
            return
        output = {'version': row['version'], 'decision': result['decision'],
                  'observed_at': quote['observed_at'], 'valid_until': stamp(advice_deadline(result))}
        size = protection.get('btc_sensitivity') or {}
        fees = size.get('taker_reference_per_btc')
        refresh = data['policy'].get('futures_refresh') or {}
        if (fees and size.get('quote_at') == quote['observed_at'] and unit.get('scenarios')
                and fees == _taker_reference(refresh, quote, unit['scenarios'])):
            # Both legs are signed. Compare magnitudes only when one offsets
            # downside and the other loses on a rebound. No equal odds implied.
            output['taker_reference_per_btc'] = fees
            for side, values in fees.items():
                if 'REBOUND' not in values or Decimal(values['REBOUND']) >= 0:
                    continue
                differences = {k: dec._amount_text(Decimal(values[k]) + Decimal(values['REBOUND']))
                               for k in ('RETEST', 'CONTINUATION') if k in values and Decimal(values[k]) > 0}
                if differences:
                    output.setdefault('gain_less_rebound_cost_per_btc', {})[side] = differences
        return output

    market_fields = ('exit_price', 'fees_slippage', 'funding', 'hold_cost_difference')

    def assumptions(row):
        data = row['payload']
        unit = data['result']['unit_assessment']
        fee = _verified_fee(data['policy'].get('futures_refresh') or {}, unit['decision_quote'])
        scenarios = {r.get('role'): tuple(r.get(k) for k in market_fields) for r in unit['scenarios']}
        return scenarios, fee and fee['taker_bps'], stamp(advice_deadline(data['result']))

    current = basis(record)
    if not current or millis(current['valid_until']) <= millis(run['known_at']):
        return
    result = {'current': current}
    if (not portfolio or portfolio['source_ref'] != run['ref'] or portfolio['payload']['market'] != market
            or portfolio['known_ms'] > millis(run['known_at'])):
        return result
    plan = portfolio['payload']
    prior = (plan.get('protection_review') or {}).get('decision')
    if not prior or prior == dec.binding(record):
        return result
    choice = plan['choice']
    adopted = {'portfolio': portfolio['version'], 'version': prior['version'],
               'response_needed': choice['response_needed'], 'risk': choice['risk']}
    result['adopted'] = adopted
    if (prior['kind'] == record['kind'] and prior['object_id'] == record['object_id']
            and prior['version'] < record['version']):
        try:
            old = dec._bound_record(objects, prior)
            original = basis(old) if old['known_ms'] <= portfolio['known_ms'] else None
        except (Conflict, ValueError, FileNotFoundError, KeyError):
            original = None
        if original:
            adopted['original'] = original
            result['observed_after_adoption'] = millis(current['observed_at']) > portfolio['known_ms']
            if (result['observed_after_adoption'] and current.get('gain_less_rebound_cost_per_btc')
                    and original.get('gain_less_rebound_cost_per_btc')):
                same = assumptions(old) == assumptions(record)
                result['same_price_assumptions'] = same
                if same:
                    crossed = []
                    for side, values in current['gain_less_rebound_cost_per_btc'].items():
                        before = original['gain_less_rebound_cost_per_btc'].get(side, {})
                        crossed.extend([side, k] for k, v in values.items()
                                       if k in before and _sign(before[k]) != _sign(v))
                    result['relative_changes'] = crossed
    if 'original' not in adopted:
        adopted['gap'] = 'CHECK_ORIGINAL'
    return result


def taker_reversal(unit, policy, *, successor=None, dispatch_quote=None):
    return bool(_taker_crossings(unit, policy, successor=successor, dispatch_quote=dispatch_quote))


def _taker_crossings(unit, policy, *, successor=None, dispatch_quote=None):
    """Use comparable signed-fee estimates when full costs were unknown on both sides."""
    def reference(unit, policy, book=None):
        if not (unit.get('protection') or {}).get('btc_sensitivity'):
            return {}
        return _taker_reference((policy or {}).get('futures_refresh') or {}, book or unit.get('decision_quote'),
                                unit.get('scenarios', []))

    left = reference(unit, policy)
    if not left:
        return set()
    if successor is not None:
        unit = successor['result'].get('unit_assessment') or {}
        policy = successor['policy']
    right = reference(unit, policy, dispatch_quote)
    roles = {'CONTINUATION', 'REBOUND'}
    compared = roles | {'RETEST'} if dispatch_quote else roles
    crossed = set()
    for side in left.keys() & right.keys():
        a, b = left[side], right[side]
        crossed.update(k for k in a.keys() & b.keys() & compared if _sign(a[k]) != _sign(b[k]))
    return crossed


def _size_quote(quote, quantity, fee):
    """Immediate reversal benchmark at this time, never a fill or a forecast of exit cost."""
    bid, ask = (dec._decimal(quote[side + 'Price'], 'contract price') for side in ('bid', 'ask'))
    if not 0 < bid <= ask or quantity <= 0:
        raise ValueError('use a positive quantity and uncrossed contract book')
    view = {'observed_at': quote['observed_at'], 'quantity_btc': dec._amount_text(quantity)}
    for side in ('bid', 'ask'):
        depth = dec._decimal(quote[side + 'Qty'], 'visible quantity')
        view[side + '_covers_size'] = depth >= quantity
    if not (view['bid_covers_size'] and view['ask_covers_size']):
        return {**view, 'gap': 'INSUFFICIENT_TOP_OF_BOOK'}
    spread = quantity * (ask - bid)
    view['spread_usdt'] = dec._amount_text(spread)
    if fee is None:
        return {**view, 'gap': 'NO_VERIFIED_TAKER_RATE'}
    cost = quantity * (bid + ask) * Decimal(fee['taker_bps']) / 10000
    return {**view, 'fee_as_of': fee['as_of'], 'taker_bps': fee['taker_bps'],
            'two_taker_fees_usdt': dec._amount_text(cost),
            'immediate_reversal_usdt': dec._amount_text(spread + cost)}


def comparison_books(record, report, start, end):
    """Recheck the original conditional size. Never shrink the amount to fit a later book."""
    payload = record['payload']
    unit = payload['result']['unit_assessment']
    current = (unit.get('protection') or {}).get('btc_sensitivity') or {}
    policy = payload['policy']
    opening = policy.get('position_status') == 'ABSENT'
    field = 'bid_limited_btc' if opening else (
        'partial_cover_btc' if current.get('partial_cover_btc') else 'ask_limited_btc')
    if policy.get('position_status') not in ('ABSENT', 'PRESENT') or not current.get(field):
        return {'gap': 'NO_CONFIRMED_COMPARISON_SIZE'}
    quantity = Decimal(current[field])
    if quantity <= 0:
        return {'gap': 'NO_POSITIVE_COMPARISON_SIZE'}
    original = unit.get('decision_quote')
    if not original:
        return {'gap': 'NO_DECISION_QUOTE'}
    refresh = policy.get('futures_refresh') or {}
    fee = _verified_fee(refresh, original)
    books = {'decision': _size_quote(original, quantity, fee)}
    result = {'basis': 'CONDITIONAL_IMMEDIATE_REVERSAL', 'quantity_field': field,
              'quantity_btc': dec._amount_text(quantity), 'books': books,
              'exit_gap': 'NO_BOOK_AT_HORIZON'}
    if opening:
        result['opening_limit'] = current.get('opening_limit') or {'gaps': ['NO_OPENING_LIMIT']}
    if not report:
        return result
    target = dec.binding(record)
    for name, stage in (('dispatch', (report.get('attempt') or {}).get('hedge_check')),
                        ('readback', report.get('hedge_readback'))):
        if not stage or stage.get('decision') != target:
            continue
        book = stage.get('quote') or {}
        try:
            at, seen = millis(book['observed_at']), millis(book['received_at'])
            if (book['instrument'] != 'BTCUSDT-PERP' or not at <= seen <= millis(stage['checked_at'])
                    or (name == 'dispatch' and not record['known_ms'] <= seen <= start)
                    or (name == 'readback' and (stage.get('status') not in ('IN_RANGE', 'REASSESS')
                                                 or not start <= at <= seen < end))):
                books[name] = {'gap': 'NO_VALID_BOOK_AT_STAGE'}
                continue
            books[name] = _size_quote(book, quantity, fee)
            books[name]['from_eligibility_ms'] = at - start
        except (KeyError, ValueError, TypeError, ArithmeticError):
            books[name] = {'gap': 'NO_VALID_BOOK_AT_STAGE'}
    return result


def btc_sensitivity(refresh, quote, scenarios, partial_cover=None):
    """Compare from now versus closing now. Use current depth only once per mutually exclusive route."""
    exposure = (refresh or {}).get('btc_exposure') or {}
    if not exposure or exposure.get('gap') or not quote:
        return {}
    spot, short = Decimal(exposure['spot_btc']), Decimal(exposure['short_btc'])
    unprotected = Decimal(exposure.get('additional_ceiling_btc', exposure['uncovered_btc']))
    coverable = Decimal(exposure.get('coverable_btc', exposure['short_btc']))
    sell = min(unprotected, Decimal(quote['bidQty']))
    cover = min(coverable, Decimal(quote['askQty']))
    api = refresh.get('readonly_api') or {}
    limit = (_short_limit(api, quote, exposure, sell) if 'maximum_short_btc' in exposure
             else {'gaps': ['PENDING_EXPOSURE']})
    if 'ceiling_btc' in limit:
        sell = Decimal(limit['ceiling_btc'])
    if partial_cover is not None:
        partial_cover = dec._decimal(partial_cover, 'partial cover comparison in BTC')
        if not 0 < partial_cover < short or partial_cover > cover:
            raise Conflict('compare only a partial cover within uncommitted short quantity and current ask depth')
    rows = {}
    for case in scenarios:
        role = case.get('role')
        if not role:
            continue
        row = rows[role] = {}
        combined = row
        if case.get('spot_change') is not None:
            row['spot_change_usdt'] = dec._amount_text(spot * Decimal(case['spot_change']))
        elif spot:
            # Δspot = Δperpetual − Δbasis. Keep this conditional comparison
            # separate from the forecast, sale parity and actionable limits.
            move = Decimal(case['exit_price']) - Decimal(quote['bidPrice'])
            combined = {'spot_change_usdt': dec._amount_text(spot * move)}
            row['basis_sensitivity'] = {
                'if_unchanged': combined,
                'pnl_change_per_basis_unit_usdt': dec._amount_text(-spot)}
        # Delta versus the original short, including no change. Do not charge historical entry again.
        for label, quantity, net, partial in (
                ('increase', sell, 'net_per_btc', 'open_before_funding_per_btc'),
                ('keep_minus_cover', cover, 'hold_minus_cover_per_btc', 'hold_before_funding_per_btc')):
            field = net if case.get(net) is not None else partial
            if not quantity or case.get(field) is None:
                continue
            unit = Decimal(case[field])
            effect = quantity * unit
            suffix = ('_before_funding' if field == partial else '') + '_usdt'
            row[label + suffix] = dec._amount_text(effect)
            if label == 'increase' and role == 'REBOUND' and effect < 0 and 'ceiling_btc' in limit:
                available = Decimal(api['usdt_balance']['available_balance'])
                row['loss' + ('_before_funding' if field == partial else '') + '_pct_of_available_usdt'] = dec._amount_text(
                    -100 * effect / available)
            if label == 'keep_minus_cover':
                if partial_cover is not None:
                    row['reduce_minus_keep' + suffix] = dec._amount_text(-partial_cover * unit)
                if short == cover:
                    row['exit_minus_keep' + suffix] = dec._amount_text(-effect)
            if 'spot_change_usdt' in combined and ((not short and label == 'increase')
                                                    or (short == cover and label == 'keep_minus_cover')):
                combined['spot_plus_' + label + suffix] = dec._amount_text(Decimal(combined['spot_change_usdt']) + effect)
        tariff = api.get('commission_quote') or {}
        if not tariff.get('gap') and tariff.get('taker_bps') is not None:
            fraction = Decimal(tariff['taker_bps']) / 10000
            close = Decimal(case['exit_price']) * fraction
            row['open_and_cover_taker_per_btc'] = dec._amount_text(Decimal(quote['bidPrice']) * fraction + close)
            row['later_minus_now_cover_fee_per_btc'] = dec._amount_text(close - Decimal(quote['askPrice']) * fraction)
    estimates = _taker_reference(refresh, quote, scenarios)
    return {'btc_sensitivity': {'conditional_only': True, 'bid_limited_btc': dec._amount_text(sell),
                                **({'taker_reference_per_btc': estimates} if estimates else {}),
                                'uncovered_after_bid_btc': dec._amount_text(unprotected - sell),
                                'ask_limited_btc': dec._amount_text(cover),
                                'opening_limit': limit, 'exit_depth_covers_short': bool(short and cover == short),
                                'partial_cover_btc': dec._amount_text(partial_cover) if partial_cover else None,
                                'quote_at': quote['observed_at'], 'scenarios': rows}}


def can_cover_now(refresh, unit):
    """The first cover must fit both the uncommitted short and this decision's ask."""
    from .trading_accounts import orders_verified
    refresh = refresh or {}
    api = refresh.get('readonly_api') or {}
    pending = refresh.get('pending_short') or {}
    exposure = refresh.get('btc_exposure') or {}
    quote = unit.get('decision_quote') or {}
    sizing = (unit.get('protection') or {}).get('btc_sensitivity') or {}
    partial = sizing.get('partial_cover_btc')
    if (refresh.get('confirmed_status') != 'PRESENT' or refresh.get('gap') or exposure.get('gap')
            or not all(orders_verified(api.get(field)) for field in ('open', 'conditional'))
            or pending.get('gap') or pending.get('may_reverse') or not pending.get('coverable_btc')
            or not exposure.get('short_btc') or not exposure.get('coverable_btc')
            or unit.get('quote_gap') or not quote.get('askQty') or not quote.get('askPrice')
            or not quote.get('observed_at') or sizing.get('quote_at') != quote['observed_at'] or not partial):
        return False
    size = Decimal(partial)
    return (0 < size < Decimal(exposure['short_btc']) and size <= Decimal(quote['askQty'])
            and size <= Decimal(exposure['coverable_btc']) and size <= Decimal(pending['coverable_btc']))


def validate_direction(choice, refresh, unit, partial_cover):
    exposure = (refresh or {}).get('btc_exposure') or {}
    if not exposure or exposure.get('gap'):
        if partial_cover is not None:
            raise Conflict('confirm account exposure and orders before comparing a partial amount')
        return
    if choice == 'INCREASE' and not Decimal(exposure['additional_ceiling_btc']):
        raise Conflict('existing and possible short exposure already covers the verified underlying')
    if choice in ('REDUCE', 'EXIT') and not Decimal(exposure['coverable_btc']):
        raise Conflict('reconcile the outstanding cover orders before proposing a further cover')
    view = unit['protection'].get('btc_sensitivity') or {}
    if choice == 'INCREASE' and view.get('bid_limited_btc') == '0':
        raise Conflict('no current capacity for incremental protection')
    if choice == 'REDUCE' and view and partial_cover is None:
        raise ValueError('give protection.partial_cover_btc for a first reduction within ask depth')
    if partial_cover is not None and not can_cover_now(refresh, unit):
        raise Conflict('a quantified cover comparison requires current position, BTC exposure and decision book')


def _sign(x):
    return None if x is None else (1 if Decimal(x) > 0 else -1 if Decimal(x) < 0 else 0)


def sensitivities(rows, *, dispatch=False, policy=None):
    """Check each feasible payoff. Mutually exclusive paths have no implicit weights."""
    roles = {s.get('role'): s for s in rows}
    fields = ('net_per_btc', 'hold_minus_cover_per_btc', 'open_before_funding_per_btc',
              'hold_before_funding_per_btc')
    # Only a current, confirmed flat position rules out a hold-versus-cover decision.
    # A held short may also be increased. A previous observation is not current.
    confirmation = (policy or {}).get('position_confirmation') or {}
    if (policy and policy.get('position_account') == 'MAIN' and policy.get('position_status') == 'ABSENT'
            and confirmation.get('status') == 'ABSENT' and confirmation.get('source') in dec.MAIN_POSITION_SOURCES):
        fields = ('net_per_btc', 'open_before_funding_per_btc')
    paths = ('CONTINUATION', 'REBOUND', 'RETEST') if dispatch else ('CONTINUATION', 'REBOUND')
    return {role: tuple(_sign(roles.get(role, {}).get(field)) for field in fields) for role in paths}


def same_taker_direction(left, right):
    """Compare the direction of one signed-fee sensitivity on two flat-account assessments.

    One may show the two commissions separately and the other may include
    their cent amount in the scenario. Never substitute this comparison for
    a net return or infer a realized fee, slippage, funding or a fill.
    """
    fields = ('basis', 'position_status', 'position_account', 'source')
    lp, rp = left['policy'], right['policy']
    if (lp.get('position_account') != 'MAIN' or lp.get('position_status') != 'ABSENT'
            or not lp.get('basis') or any(lp.get(k) != rp.get(k) for k in fields)
            or any(left['result'].get(k) != right['result'].get(k)
                   for k in ('hedged_assets', 'plan_steps'))):
        return False
    curves = []
    for payload in (left, right):
        policy, result = payload['policy'], payload['result']
        confirmation = policy.get('position_confirmation') or {}
        unit = result.get('unit_assessment') or {}
        quote = unit.get('decision_quote') or {}
        refresh = policy.get('futures_refresh') or {}
        fee = _verified_fee(refresh, quote)
        rows = unit.get('scenarios') or []
        view = (unit.get('protection') or {}).get('btc_sensitivity') or {}
        if (result.get('decision') != 'KEEP' or confirmation.get('status') != 'ABSENT'
                or confirmation.get('source') != 'BINANCE_API_READONLY' or not fee or not view
                or refresh.get('confirmed_status') != 'ABSENT'
                or unit.get('quote_gap') or not unit.get('horizon') or len(rows) != 3
                or {s.get('role') for s in rows} != {'RETEST', 'CONTINUATION', 'REBOUND'}
                or len({s.get('fees_slippage') is None for s in rows}) != 1):
            return False
        # Reprice on each original book. Compare estimates only where the
        # existing verified-fee calculation supports opening on that account.
        separate = rows[0].get('fees_slippage') is None
        reference = _taker_reference(refresh, quote, [{**s, 'fees_slippage': None} for s in rows]).get('open', {})
        shown = (view.get('taker_reference_per_btc') or {}).get('open', {})
        if not reference or (reference if separate else {}) != shown:
            return False
        signs = {}
        for row in rows:
            if (not row.get('exit_price') or row.get('gross_per_btc') is None
                    or any(row.get(k) is not None for k in ('net_per_btc', 'funding', 'spot_change', 'spot_sale_cost',
                                                            'hold_minus_cover_per_btc',
                                                            'hold_cost_difference', 'hold_before_funding_per_btc'))):
                return False
            role = row['role']
            gross = Decimal(row['gross_per_btc'])
            if gross != Decimal(quote['bidPrice']) - Decimal(row['exit_price']) or role not in reference:
                return False
            margin = Decimal(reference[role])
            if separate:
                if row.get('open_before_funding_per_btc') is not None:
                    return False
            else:
                charge = Decimal(row['fees_slippage'])
                commission = gross - margin
                if (charge not in (commission, commission.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
                        or row.get('open_before_funding_per_btc') is None
                        or Decimal(row['open_before_funding_per_btc']) != gross - charge
                        or _sign(gross - charge) != _sign(margin)):
                    return False
            signs[role] = _sign(margin)
        curves.append((separate, Decimal(fee['taker_bps']), signs))
    a, b = curves
    return a[0] != b[0] and a[1:] == b[1:]


def same_before_funding(left, right):
    """Check a change of funding basis on a common gross-minus-cost curve.

    This compares directions only. Never fill an unknown funding amount or
    change the cost basis of a quote, dispatch, outcome or displayed return.
    """
    lp, rp = left['policy'], right['policy']
    if (lp.get('position_status') not in ('ABSENT', 'PRESENT')
            or any(lp.get(k) != rp.get(k) for k in ('position_status', 'position_account', 'source'))
            or lp.get('position_account') != 'MAIN'):
        return False
    curves = []
    for payload in (left, right):
        policy, result = payload['policy'], payload['result']
        confirmation = policy.get('position_confirmation') or {}
        if (confirmation.get('source') not in dec.MAIN_POSITION_SOURCES
                or confirmation.get('status') != policy['position_status']):
            return False
        rows = (result.get('unit_assessment') or {}).get('scenarios') or []
        roles = {s.get('role') for s in rows}
        if not {'CONTINUATION', 'REBOUND'} <= roles or len(roles) != len(rows):
            return False
        view, basis = [], {}
        for s in rows:
            known = s.get('funding') is not None
            if known and Decimal(s['funding']) != 0:
                return False
            basis[s['role']] = known
            opening = s.get('net_per_btc' if known else 'open_before_funding_per_btc')
            holding = s.get('hold_minus_cover_per_btc' if known else 'hold_before_funding_per_btc')
            if (opening is None or s.get('gross_per_btc') is None or s.get('fees_slippage') is None
                    or Decimal(opening) != Decimal(s['gross_per_btc']) - Decimal(s['fees_slippage'])
                    or policy['position_status'] == 'PRESENT' and holding is None):
                return False
            view.append({'role': s['role'], 'open_before_funding_per_btc': opening,
                         'hold_before_funding_per_btc': holding})
        curves.append((basis, sensitivities(view, dispatch=True, policy=policy)))
    a, b = curves
    return a[0].keys() == b[0].keys() and a[0] != b[0] and a[1] == b[1]


def advice_deadline(result):
    """The action expires at the first boundary, even if outcome tracking continues."""
    return min(utc(result['unit_assessment']['protection']['until']), utc(result['valid_until']))


def scenario_limits(scenarios):
    return {s['role']: s['exit_price'] for s in scenarios if s.get('role') in ('CONTINUATION', 'REBOUND')}


def switch_prices(levels, assessment):
    """Validate future crossings at adoption, before the decision book becomes the dispatch baseline."""
    if not isinstance(levels, list):
        raise ValueError('give a list of hedge switch prices')
    quote = assessment.get('decision_quote')
    if quote:
        bid, ask = Decimal(quote['bidPrice']), Decimal(quote['askPrice'])
        research = Decimal(assessment['research_price'])
        # The continuation and rebound scenarios already specify their direction against this book.
        priced = {Decimal(x) for x in assessment['readback_limits'].values()}
    result = []
    for level in levels:
        direction = None
        if isinstance(level, dict):
            if set(level) != {'price', 'direction'} or level['direction'] not in ('UP', 'DOWN'):
                raise ValueError('use a hedge price or {price, direction: UP or DOWN}')
            direction, level = level['direction'], level['price']
        value = dec._decimal(level, 'hedge switch price')
        if value <= 0:
            raise ValueError('give positive prices that would reverse this decision')
        if quote:
            if bid <= value <= ask or (direction == 'UP' and value <= ask) or (direction == 'DOWN' and value >= bid):
                raise Conflict(f'hedge switch {value} already reached at {bid}/{ask}; reassess the trigger and its wording')
            if direction is None and value not in priced and min(research, bid) <= value <= max(research, ask):
                raise Conflict(f'hedge switch {value} lies between research and the decision book {bid}/{ask}; '
                               'reassess now or specify the next crossing as UP above ask or DOWN below bid')
        # Outside the spread the book determines the next side. Keep the original numeric wire format.
        result.append(dec._amount_text(value))
    return result


def traded_levels(unit, rows, until):
    """Test only complete, traded bars during the life of the original decision.

    A trade is neither a bid/ask observation nor proof of an executable
    position change. Keep the paired drawdown and book checks independent.
    """
    quote = unit.get('decision_quote') or {}
    if not isinstance(quote, dict) or quote.get('instrument') != 'BTCUSDT-PERP':
        return
    try:
        observed = millis(quote['observed_at'])
        bid, ask = Decimal(quote['bidPrice']), Decimal(quote['askPrice'])
        if not (bid.is_finite() and ask.is_finite() and 0 < bid <= ask):
            return
        levels = {}
        for price in unit.get('switch_prices') or ():
            levels[Decimal(price)] = ['SWITCH']
        for role, price in (unit.get('readback_limits') or {}).items():
            if role in ('CONTINUATION', 'REBOUND'):
                levels.setdefault(Decimal(price), []).append(role)
        if not levels or any(not price.is_finite() or price <= 0 or bid <= price <= ask for price in levels):
            return
        bars = []
        for row in rows:
            end = millis(row['end'])
            if end > until:
                continue
            first = millis(row['time'])
            if end - first != 300_000 or first < observed:
                return
            low, close, high, volume = (Decimal(str(row[k])) for k in ('low', 'close', 'high', 'volume_btc'))
            if not all(x.is_finite() for x in (low, close, high, volume)) or not 0 < low <= close <= high or volume < 0:
                return
            if volume:
                bars.append((end, row['end'], low, close, high))
        if not bars:
            return
        bars.sort()
        tests = {}
        for level, roles in sorted(levels.items()):
            down = level < bid
            touched = [at for _, at, low, _, high in bars if (low <= level if down else high >= level)]
            closed = [at for _, at, _, close, _ in bars if (close <= level if down else close >= level)]
            tests[dec._amount_text(level)] = {
                'roles': roles, 'test': 'LE' if down else 'GE',
                'touch_bars': len(touched), 'close_bars': len(closed),
                **({'first_touch_bar_end': touched[0]} if touched else {}),
                **({'first_close_at': closed[0]} if closed else {})}
        return {'basis': 'BTCUSDT_PERP_TRADES_ONLY', 'bars': len(bars),
                'first_close': bars[0][1], 'last_close': bars[-1][1],
                'low': dec._amount_text(min(b[2] for b in bars)),
                'high': dec._amount_text(max(b[4] for b in bars)), 'levels': tests}
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        # Missing OHLC does not invalidate an independently measured drawdown.
        return


def trade_window(original, condition, known):
    """Closed, whole PERP bars after formation. This is neither a quote nor a receipt clock."""
    if not condition.get('observation_end'):
        return
    step = 300_000
    start = max(original['known_ms'], original['recorded_ms'])
    first = (start + step - 1) // step * step
    end = millis(condition['observation_end'])
    if 0 < end - first <= 240 * step and end <= known and not end % step:
        return {'start': datetime.fromtimestamp(first // 1000, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                'end': condition['observation_end'], 'step_seconds': step // 1000}


def review_trades(db, original, condition, references, known):
    """Reconstruct the complete bars wholly inside an adopted condition, from its own receipts."""
    from . import trading
    from .codec import encode, fingerprint
    from .execution import load_methods
    from urllib.parse import parse_qsl, urlsplit

    if (original.get('kind') != 'PLAN' or original['payload'].get('subject') != dec.POSITION_SUBJECT
            or not condition.get('observation_end')):
        return
    unit = original['payload']['result'].get('unit_assessment') or {}
    window = trade_window(original, condition, known)
    if not unit.get('decision_quote') or not window:
        return
    first, end, step = millis(window['start']), millis(window['end']), window['step_seconds'] * 1000
    digests = {r['digest'].removeprefix('sha256:') for r in references
               if r.get('type') == 'BLOB' and not r.get('relation')}
    if not digests:
        return
    load_methods(trading._collector_release(db))
    from btc_windows import _plan, _same_product
    from market_observation import normalize
    spec, endpoint, _ = _plan('PERP', first // 1000, end // 1000, 300)
    rows = {}
    for url, ref, doc in trading._registered_sources(db, digests, known, set(), after=first):
        if (not _same_product({**ref, 'url': url}, 'PERP', 300, endpoint, first // 1000, end // 1000)
                or fingerprint(encode(doc)) != ref['digest']):
            continue
        try:
            params = dict(parse_qsl(urlsplit(url).query))
            lo = int(params['startTime'])
            hi = min(int(params['endTime']) + 1, millis(ref['observed_at']), end)
            data = normalize(spec, json.loads(doc['content']), end // 1000)
            for row in data['rows']:
                left, right = millis(row['time']), millis(row['end'])
                if left < max(first, lo) or right > hi or right - left != step or left % step:
                    continue
                if left in rows and rows[left] != row:
                    return
                rows[left] = row
        except (TypeError, KeyError, ValueError, ArithmeticError, OverflowError):
            continue
    # Missing, conflicting or zero-volume bars cannot settle a "never" claim.
    if len(rows) != (end - first) // step:
        return
    levels = traded_levels(unit, rows.values(), end)
    if levels and levels['bars'] == len(rows):
        return {**levels, 'start': rows[first]['time']}


def trade_summary(test):
    """Keep historical price prints distinct from evidence about available quotes."""
    def at(value):
        return utc(value).astimezone(timezone(timedelta(hours=9))).strftime('%m-%d %H:%M')

    lines = [f"决定后 {at(test['start'])} 至 {at(test['last_close'])} JST，"
             f"{test['bars']} 根完整五分钟柱的永续成交区间为 {test['low']} 至 {test['high']} USDT。"]
    for level, row in test['levels'].items():
        if 'SWITCH' not in row['roles']:
            continue
        side = '不高于' if row['test'] == 'LE' else '不低于'
        first = f"，首次见于 {at(row['first_touch_bar_end'])} 结束的柱" if row['touch_bars'] else ''
        lines.append(f"成交{side} {level} 的有 {row['touch_bars']} 根，收盘仍在该侧的有 {row['close_bars']} 根{first}。")
    return ''.join(lines) + '成交不能证明当时买一、卖一或可成交量。'


def trade_disagreement(test, text):
    """Only a direct perpetual-price claim can contradict a measured switch.

    Never interpret a lack of order-book evidence as a claim about trades.
    No inference from other venues, different tenors or hypothetical order prices.
    """
    if not test:
        return
    number = r'(?<![0-9.,])(?:[1-9]\d{0,2}(?:,\d{3})+|\d+)(?:\.\d+)?(?![0-9.,%％‰万亿])'
    tokyo = timezone(timedelta(hours=9))
    start, end = (utc(test[k]).astimezone(tokyo) for k in ('start', 'last_close'))
    for segment in re.split(r'[。；！？\n]', text):
        if '永续' not in segment or '成交' not in segment:
            continue
        # Require a direct claim in this instrument and window. A price quoted
        # for another date, market, subset or hypothetical is not a correction.
        prefix, trade = segment.split('永续', 1)
        if not re.match(r'^(?:合约)?(?:实际|公开)?成交', trade) or re.search(
                r'永续|现货|假设|情景|若|个别|部分|预计|盘口|首根|最后|分时|上一|上期|决定前|开仓前|[0-9]{1,2}:[0-9]{2}', trade):
            continue
        label = r'(?:币安|Binance)?(?:BTC(?:USDT)?)?'
        base = r'(?:原窗(?:口)?|本窗(?:口)?|原观察窗(?:口)?|本期|决定后)?'
        text_scope = re.sub(r'\s+', '', prefix)
        period = re.fullmatch(base + r'(?:(\d{4}-\d{2}-\d{2}))?(\d{1,2}):(\d{2})(?:至|到|–|—|-)'
                              r'(\d{1,2}):(\d{2})JST[，,]?(?:闭合|完整)?' + label, text_scope)
        if period:
            date, h, m, h2, m2 = period.groups()
            if (date and date != start.date().isoformat()) or start.date() != end.date():
                continue
            if not (0 <= int(m) < 60 and 0 <= int(m2) < 60 and int(h) < 24 and int(h2) < 24
                    and start.hour * 60 + start.minute - 5 <= int(h) * 60 + int(m) <= start.hour * 60 + start.minute
                    and int(h2) * 60 + int(m2) == end.hour * 60 + end.minute):
                continue
        elif not re.fullmatch(base + label, text_scope):
            continue
        for side, label in (('LE', '最低'), ('GE', '最高')):
            match = re.search(label + r'(?:成交)?(?:价|点)?(?:为|约|是)?\s*(' + number + ')', trade)
            if not match:
                continue
            claimed = Decimal(match[1].replace(',', ''))
            for limit, row in test['levels'].items():
                threshold = Decimal(limit)
                if row['test'] != side or 'SWITCH' not in row['roles']:
                    continue
                # Reject only a disjoint range AND an explicit missed touch.
                untouched = claimed > threshold if side == 'LE' else claimed < threshold
                if not row['touch_bars'] or not untouched:
                    continue
                denied = re.search(r'成交(?:代理|价)?(?:均|并)?未(?:触及|达到?|至|越过|触达|到)' +
                                   r'([^，。；]{1,64})', trade)
                if denied and any(Decimal(n.replace(',', '')) == threshold
                                  for n in re.findall(number, denied[1])):
                    return 'TRADE_SWITCH_CONTRADICTION'


def recorded_conditions(db, run_ref):
    """Inspect the exact committed personal checks, never a rescanned draft or a later sample."""
    from .entities import Entities
    objects = Entities(db)
    prefix = 'hourly:' + run_ref + ':review:'
    for row in db.rows("SELECT operation_id, request_digest, result_digest FROM operations "
                       "WHERE status='COMMITTED' AND operation_id LIKE %s ORDER BY started_ms", (prefix + '%',)):
        if not row['operation_id'].startswith(prefix):
            continue
        request = db.value(row['request_digest'])
        params = request.get('params', {})
        if (request.get('method') != 'trading.review' or params.get('run_ref') != run_ref
                or params.get('outcome') == 'MEASURED'
                or (params.get('target') or {}).get('object_id') != dec.PERSONAL_PREFIX + dec.POSITION_SUBJECT):
            continue
        result = db.value(row['result_digest'])
        if result.get('kind') != 'REVIEW' or result.get('source_ref') != run_ref:
            continue
        current = objects.get('REVIEW', result['object_id'])
        if not current or dec.binding(current) != dec.binding(result):
            continue
        payload = current['payload']
        if (params['target'] != payload['subject'] or params.get('condition_id') != payload['condition_id']
                or params.get('notification') or current['scope'] != 'PERSONAL'):
            continue
        plan = dec._bound_record(objects, payload['subject'])
        if current['object_id'] != dec._review_id(plan, payload['condition_id']):
            continue
        cond = next((c for c in plan['payload']['result']['conditions'] if c['id'] == payload['condition_id']), None)
        if cond:
            yield current, plan, cond


def review_conflicts(db, run_ref):
    """A later correction must not reopen a settled condition or be mistaken for a new performance sample."""
    for check, plan, cond in recorded_conditions(db, run_ref):
        values = review_trades(db, plan, cond, check['dependencies'], check['known_ms'])
        if code := trade_disagreement(values, check['payload']['explanation']):
            yield check, plan, values, code


def reconcile_trade_reviews(db, run, successor):
    """Correct a proven historical price error on the next review of that same protection.

    The original remains addressable. The subsequent advice, observation cutoff,
    unverified book and any independent outcome measurement are not revised.
    """
    from .entities import Entities
    from . import trading
    source = successor['source_ref']
    if source == run['ref'] or successor['object_id'] != dec.PERSONAL_PREFIX + dec.POSITION_SUBJECT:
        return []
    objects = Entities(db)
    try:
        prior = trading._registered_run(db, source)
        if (prior.get('run_id') != source or prior.get('status') != 'FINISHED'
                or not prior.get('started_at') or not prior.get('finished_at')):
            return []
        issues = list(review_conflicts(db, source))
    except (Conflict, KeyError, OSError, TypeError, ValueError):
        # A missing historical receipt never prevents the current review.
        return []
    updates = []
    for review, original, values, issue in issues:
        fact = review['payload']
        if (review['version'] != 1 or review['active'] or fact['outcome'] != 'PARTIAL' or fact['impact'] != 'KEEP'
                or fact['revision_required'] or fact.get('next_review_at') or fact.get('benchmark_comparison')
                or fact.get('judgement_change') or original['object_id'] != successor['object_id']
                or original['version'] >= successor['version']
                or original['payload']['policy']['basis'] != successor['payload']['policy']['basis']
                or not millis(prior['started_at']) <= review['known_ms'] <= review['recorded_ms']
                <= successor['known_ms'] <= successor['recorded_ms'] <= millis(prior['finished_at'])
                < millis(run['known_at'])):
            continue
        # A disagreement over trading evidence must not change the historical
        # investment judgement, settle the book or generate a new order.
        explanation = ('更正原复评中永续成交未触线的说法。' + trade_summary(values)
                       + '这要求重比保护，不代表应当开仓。实时报价仍不能由成交还原。'
                         '原条件保持部分核实，后续保护取当时另行登记的判断。')
        corrected = {**fact, 'perp_levels': values, 'explanation': explanation,
                     'trade_correction': {'original': dec.binding(review), 'issue': issue,
                                          'subsequent_advice': dec.binding(successor)}}
        evidence = [*review['dependencies'], {'type': 'BLOB', 'digest': review['digest'],
                                             'relation': 'ORIGINAL_REVIEW'}]
        result = dec._save(objects, kind='REVIEW', object_id=review['object_id'], scope='PERSONAL',
                           payload=corrected, evidence=evidence, run=run, expected_version=review['version'],
                           reason=explanation)
        updates.append(dec.binding(result))
    return updates


def reached_scenario(limits, bid, ask):
    if 'CONTINUATION' in limits and Decimal(bid) <= Decimal(limits['CONTINUATION']):
        return {'reason': 'CONTINUATION', 'limit': limits['CONTINUATION'], 'side': 'bidPrice'}
    if 'REBOUND' in limits and Decimal(ask) >= Decimal(limits['REBOUND']):
        return {'reason': 'REBOUND', 'limit': limits['REBOUND'], 'side': 'askPrice'}
    return None


def _reprice(result, quote, policy):
    """Use identical economic boundaries before dispatch and after confirmed display."""
    unit = result['unit_assessment']
    prior = unit['decision_quote']
    scenarios = unit.get('scenarios', [])
    keys = {'case', 'role', 'exit_price', 'funding', 'fees_slippage', 'spot_change', 'spot_sale_cost', 'hold_cost_difference'}
    raw = [{k: v for k, v in row.items() if k in keys} for row in scenarios]

    def priced(book):
        rows = dec.hedge_scenarios(Decimal(book['bidPrice']), raw) if raw else []
        hedge_effects(rows, book)
        return rows

    revised = priced(quote)
    boundary = reached_scenario(scenario_limits(revised), quote['bidPrice'], quote['askPrice'])
    if boundary:
        return revised, boundary
    view = unit['protection'].get('btc_sensitivity') or {}
    partial = view.get('partial_cover_btc')
    if partial and Decimal(partial) > Decimal(quote['askQty']):
        return revised, {'reason': 'COVER_DEPTH', 'limit': partial}
    if result.get('decision') == 'EXIT' and view.get('exit_depth_covers_short') and (
            Decimal(view['ask_limited_btc']) > Decimal(quote['askQty'])):
        return revised, {'reason': 'EXIT_DEPTH'}
    if result.get('decision') == 'INCREASE' and view.get('opening_limit', {}).get('ceiling_btc'):
        new = btc_sensitivity((policy or {}).get('futures_refresh'), quote, revised).get('btc_sensitivity') or {}
        if new.get('bid_limited_btc') in (None, '0'):
            return revised, {'reason': 'OPENING_CAPACITY'}
    limits = list(unit.get('switch_prices', ()))
    zone = result.get('value_zone', {})
    limits.extend(zone[k] for k in ('lower', 'upper') if k in zone)
    low = unit['protection'].get('recent_low')
    if low:
        limits.append(low)
    for limit in limits:
        for side in ('bidPrice', 'askPrice'):
            if _sign(Decimal(prior[side]) - Decimal(limit)) != _sign(Decimal(quote[side]) - Decimal(limit)):
                return revised, {'reason': 'PRICE_LEVEL', 'limit': limit, 'side': side}
    # Recompute each alternative with its original costs. A fee reference
    # is useful where full execution costs could not be observed.
    before = sensitivities(priced(prior), dispatch=True, policy=policy)
    after = sensitivities(revised, dispatch=True, policy=policy)
    crossed = {role for role in before if before[role] != after[role]}
    crossed.update(_taker_crossings(unit, policy, dispatch_quote=quote))
    if crossed:
        return revised, {'reason': 'SENSITIVITY', 'paths': sorted(crossed)}
    return revised, None


class RepriceBeforeSend(Conflict):
    """A dispatch book invalidated the protection comparison before any send."""

    def __init__(self, message, observed_at):
        super().__init__(message)
        self.observed_ms = millis(observed_at)


def check_price(result, quote, at, *, policy=None):
    """Reprice original exits at dispatch. Never mutate the signed advice or reuse a stale side."""
    unit = result['unit_assessment']
    prior = unit['decision_quote']
    if (millis(at) >= millis(advice_deadline(result))
            or millis(quote['observed_at']) < millis(prior['observed_at'])
            or not millis(quote['received_at']) <= millis(at) <= millis(quote['observed_at']) + 60_000):
        raise Conflict('the contract evaluation window or dispatch quote expired; reassess before dispatch')
    revised, changed = _reprice(result, quote, policy)
    if changed:
        # Rejections don't create a delivery attempt. Give the original
        # caller the public observation and the exact test that failed.
        # Never include private quantities or position limits in this error.
        reason = changed['reason']
        boundary = (f" {changed['side']} limit {changed['limit']}" if 'side' in changed else '')
        if changed.get('paths'):
            boundary = ' ' + '/'.join(changed['paths'])
        raise RepriceBeforeSend(
            f"dispatch stopped before sending: {reason}{boundary}, BTCUSDT-PERP "
            f"{quote['bidPrice']}/{quote['askPrice']} at {quote['observed_at']}. "
            "Read a new book, reassess and supersede the unsent report", quote['observed_at'])
    checked = {'quote': quote, 'checked_at': at, 'constant_cost_sensitivity': revised}
    if 'btc_sensitivity' in unit['protection']:
        checked.update(btc_sensitivity((policy or {}).get('futures_refresh'), quote, revised,
                                       unit['protection']['btc_sensitivity'].get('partial_cover_btc')))
    return checked


def readback_check(record, confirmed_at):
    """A later public book can invalidate advice, never its native receipt or original deadline."""
    payload = record['payload']
    result = payload['result']
    deadline = advice_deadline(result)
    evidence = {'decision': dec.binding(record), 'confirmed_at': confirmed_at, 'until': stamp(deadline)}
    at = stamp()
    if utc(at) >= deadline:
        return {**evidence, 'checked_at': at, 'status': 'EXPIRED'}
    try:
        # A request made after confirmation can return the last exchange
        # update from just before it. Keep that observation and require a new
        # event, without extending the read budget or the decision window.
        stop = monotonic() + 2
        timeout = min(2, (deadline - utc(at)).total_seconds())
        previous = None
        for sample in range(3):
            content, receipt = binance_prices.perpetual_book(timeout=timeout)
            quote = book(content, receipt)
            at = stamp()
            evidence.update(receipt=receipt, quote=quote)
            if utc(at) >= deadline:
                return {**evidence, 'checked_at': at, 'status': 'EXPIRED'}
            invalid = {**evidence, 'checked_at': at, 'status': 'UNVERIFIED', 'reason': 'BOOK_TIME'}
            remaining = stop - monotonic()
            if (remaining < 0 or utc(receipt['requested_at']) < utc(confirmed_at) or utc(quote['received_at']) > utc(at)
                    or millis(at) - millis(quote['observed_at']) > 60_000):
                return invalid
            if previous and (utc(receipt['requested_at']) < utc(previous['received_at'])
                             or quote['update_id'] <= previous['update_id']
                             or utc(quote['observed_at']) < utc(previous['observed_at'])):
                return invalid
            _, boundary = _reprice(result, quote, payload['policy'])
            if utc(quote['observed_at']) >= utc(confirmed_at):
                break
            if sample == 2 or boundary or remaining <= 0:
                return invalid
            # The feed can advance twice but still be short of the receipt clock.
            # Preserve both early observations and never look past a crossed boundary.
            previous = quote
            evidence['intermediate_book' if sample else 'earlier_book'] = {
                'quote': quote, 'receipt': receipt, 'checked_at': at, 'reason': 'BOOK_TIME'}
            # Give the feed time to advance. Reserve at least half of the
            # remaining window for the request and recheck both clocks.
            lag = (utc(quote['received_at']) - utc(quote['observed_at'])).total_seconds()
            sleep(min(lag, remaining / 2, (deadline - utc(at)).total_seconds() / 2))
            at = stamp()
            if utc(at) >= deadline:
                return {**evidence, 'checked_at': at, 'status': 'EXPIRED'}
            timeout = min(stop - monotonic(), (deadline - utc(at)).total_seconds())
            if timeout <= 0:
                return {**invalid, 'checked_at': at}
    except (*binance_prices.ERRORS, HTTPException, RecursionError):
        at = stamp()
        return {**evidence, 'checked_at': at, 'status': 'EXPIRED' if utc(at) >= deadline else 'UNVERIFIED',
                'reason': 'NO_VALID_BOOK'}
    return {**evidence, 'checked_at': at, 'status': 'REASSESS' if boundary else 'IN_RANGE', **(boundary or {})}


def dispatch_check(record):
    result = record['payload']['result']
    unit = result.get('unit_assessment') or {}
    if 'research_price' in unit and millis() >= millis(advice_deadline(result)):
        raise Conflict('the original protection assessment expired before dispatch')
    if not unit.get('decision_quote'):
        return None
    try:
        content, receipt = binance_prices.perpetual_book()
        quote = book(content, receipt)
    except binance_prices.ERRORS as error:
        raise Conflict('no current dispatch book; reassess conditionally with quote_gap before sending') from error
    return {**check_price(result, quote, stamp(), policy=record['payload']['policy']),
            'dispatch_before_ms': min(millis(advice_deadline(result)), millis(quote['observed_at']) + 60_000),
            'receipt': receipt, 'decision': dec.binding(record)}
