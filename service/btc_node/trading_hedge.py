"""Main BTC hedge. Independent market, marginal order, dispatch and outcome clocks."""
from datetime import datetime, timezone
from decimal import Decimal
from http.client import HTTPException
import json

from . import binance_prices, trading_decisions as dec
from .codec import Conflict, millis, stamp, utc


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


def decision_quote(db, source, market, run_ref, at):
    if not isinstance(source, dict) or source.get('type') != 'BLOB' or not isinstance(source.get('digest'), str):
        raise ValueError('use decision_quote=source from trading.book_quote for BTCUSDT-PERP')
    digest = source['digest'].removeprefix('sha256:')
    meta = db.metadata('trading.public.' + digest) or {}
    if (not market or not run_ref or meta.get('execution_basis') != {'market': market, 'run': run_ref}
            or not meta.get('direct_book_receipt') or meta.get('digest') != digest):
        raise Conflict('re-quote the contract in this run after freezing the independent market')
    evidence = db.value(digest)
    quote = book(evidence['content'], meta['direct_book_receipt'])
    if (evidence['url'] != binance_prices.BTC_PERPETUAL_BOOK or millis(quote['received_at']) > millis(at)
            or millis(at) - millis(quote['observed_at']) > 15 * 60_000):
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


def btc_sensitivity(refresh, quote, scenarios):
    """Reprice the dated BTC exposure at the displayed top level, never an executable hedge size."""
    exposure = (refresh or {}).get('btc_exposure') or {}
    if not exposure or exposure.get('gap') or not quote:
        return {}
    spot = Decimal(exposure['spot_btc'])
    unprotected = Decimal(exposure['uncovered_btc'])
    sell = min(unprotected, Decimal(quote['bidQty']))
    cover = min(Decimal(exposure['short_btc']), Decimal(quote['askQty']))
    balance = (refresh.get('readonly_api') or {}).get('usdt_balance') or {}
    available = (Decimal(balance['available_balance']) if balance.get('asset') == 'USDT'
                 and not balance.get('gap') and balance.get('available_balance') is not None else None)
    rows = {}
    for case in scenarios:
        role = case.get('role')
        if not role:
            continue
        row = rows[role] = {}
        if case.get('spot_change') is not None:
            row['spot_change_usdt'] = dec._amount_text(spot * Decimal(case['spot_change']))
        # Incrementing a short sells at the bid. Releasing an existing hedge buys at the ask.
        # A missing funding transfer or side-specific cost must not become zero by scaling.
        for label, quantity, net, partial in (
                ('increase', sell, 'net_per_btc', 'open_before_funding_per_btc'),
                ('keep_minus_cover', cover, 'hold_minus_cover_per_btc', 'hold_before_funding_per_btc')):
            field = net if case.get(net) is not None else partial
            if not quantity or case.get(field) is None:
                continue
            effect = quantity * Decimal(case[field])
            mode = '_before_funding' if field == partial else ''
            row[label + mode + '_usdt'] = dec._amount_text(effect)
            if label == 'increase' and role == 'REBOUND' and effect < 0 and available and available > 0:
                row['loss' + mode + '_pct_of_available_usdt'] = dec._amount_text(-100 * effect / available)
    return {'btc_sensitivity': {'conditional_only': True, 'bid_limited_btc': dec._amount_text(sell),
                                'uncovered_after_bid_btc': dec._amount_text(unprotected - sell),
                                'ask_limited_btc': dec._amount_text(cover),
                                'quote_at': quote['observed_at'], 'scenarios': rows}}


def _sign(x):
    return None if x is None else (1 if Decimal(x) > 0 else -1 if Decimal(x) < 0 else 0)


def sensitivities(rows, *, dispatch=False, policy=None):
    """A scale-free change test, never a probability or an instruction to trade."""
    result = []
    roles = {s.get('role'): s for s in rows}
    fields = ('net_per_btc', 'hold_minus_cover_per_btc', 'open_before_funding_per_btc',
              'hold_before_funding_per_btc')
    # Only a current, confirmed flat position rules out a hold-versus-cover decision.
    # A held short may also be increased. A previous observation is not current.
    confirmation = (policy or {}).get('position_confirmation') or {}
    if (policy and policy.get('position_account') == 'MAIN' and policy.get('position_status') == 'ABSENT'
            and confirmation.get('status') == 'ABSENT' and confirmation.get('source') in dec.MAIN_POSITION_SOURCES):
        fields = ('net_per_btc', 'open_before_funding_per_btc')
    for field in fields:
        pair = [roles.get(role, {}).get(field) for role in ('CONTINUATION', 'REBOUND')]
        result.append([_sign(n) for n in pair])
        result.append(_sign(sum(map(Decimal, pair))) if None not in pair else None)
        if dispatch:
            result.append(_sign(roles.get('RETEST', {}).get(field)))
    return result


def advice_deadline(result):
    """The action expires at the first boundary, even if outcome tracking continues."""
    return min(utc(result['unit_assessment']['protection']['until']), utc(result['valid_until']))


def scenario_limits(scenarios):
    return {s['role']: s['exit_price'] for s in scenarios if s.get('role') in ('CONTINUATION', 'REBOUND')}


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
    # Older decisions did not persist pre-funding amounts. Compare both books on the same cost basis.
    if sensitivities(priced(prior), dispatch=True, policy=policy) != sensitivities(revised, dispatch=True, policy=policy):
        return revised, {'reason': 'SENSITIVITY'}
    return revised, None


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
        raise Conflict('the dispatch book crossed a decision boundary; refresh BTCUSDT-PERP, reassess and supersede the unsent report')
    checked = {'quote': quote, 'checked_at': at, 'constant_cost_sensitivity': revised}
    if 'btc_sensitivity' in unit['protection']:
        checked.update(btc_sensitivity((policy or {}).get('futures_refresh'), quote, revised))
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
        content, receipt = binance_prices.perpetual_book(timeout=2)
        quote = book(content, receipt)
        at = stamp()
        evidence.update(receipt=receipt, quote=quote)
        if utc(at) >= deadline:
            return {**evidence, 'checked_at': at, 'status': 'EXPIRED'}
        if (utc(quote['observed_at']) < utc(confirmed_at) or utc(receipt['requested_at']) < utc(confirmed_at)
                or utc(quote['received_at']) > utc(at) or millis(at) - millis(quote['observed_at']) > 60_000):
            return {**evidence, 'checked_at': at, 'status': 'UNVERIFIED', 'reason': 'BOOK_TIME'}
        _, boundary = _reprice(result, quote, payload['policy'])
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
            'receipt': receipt, 'decision': dec.binding(record)}
