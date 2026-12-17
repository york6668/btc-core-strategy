"""Verified Binance checks. Product-wide snapshots and BTC-only history stay separate."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import re

from . import binance_ledger as ledger
from .codec import Conflict, encode, fingerprint, millis, stamp, utc

# Only the reviewed owner-dispatch collector may supply this version of the receipt.
PROGRAM = 'a5230cb447b1cbc8dccb4170baf7363e60264482'
TARGETS = {'USD-M': 'BTCUSDT', 'COIN-M': 'BTCUSD_PERP'}
SOURCE = 'BINANCE_API_READONLY'
WEEK = 7 * 86400000


def timestamp(value):
    if type(value) is not int or not 0 < value <= millis():
        raise ValueError('invalid Binance API observation time')
    return stamp(datetime.fromtimestamp(value / 1000, timezone.utc))


def identifier(value):
    if not re.fullmatch(r'[0-9]{1,24}', str(value)):
        raise ValueError('invalid Binance API record identifier')
    return str(value)


def validate_origin(receipt):
    body = receipt['body']
    if (not re.fullmatch('[a-f0-9]{64}', receipt['artifact_sha256'])
            or body.get('schema') != 'binance-futures-v1'
            or body.get('repository') != 'york6668/binance-portfolio' or body.get('commit') != PROGRAM
            or not re.fullmatch('[1-9][0-9]{0,23}', body.get('run_id', ''))
            or not re.fullmatch('[1-9][0-9]{0,9}', body.get('attempt', ''))):
        raise ValueError('unrecognized Binance check origin')
    validate_body(body)


def validate_body(body):
    if (not re.fullmatch('[a-f0-9]{64}', body.get('account', ''))
            or set(body.get('products', {})) != set(TARGETS)):
        raise ValueError('invalid Binance main-account coverage')
    timestamp(body['started_ms'])
    timestamp(body['completed_ms'])
    if not 0 <= body['completed_ms'] - body['started_ms'] <= 120000:
        raise ValueError('invalid account check time span')


def local_origin(receipt, *, collector_sha256, binding, earliest_ms):
    body = receipt['body']
    if (set(receipt) != {'body', 'collector_sha256', 'binding'}
            or set(body) != {'schema', 'account', 'started_ms', 'completed_ms', 'products'}
            or body['schema'] != 'binance-keychain-futures-v1'
            or receipt['collector_sha256'] != collector_sha256 or receipt['binding'] != binding):
        raise Conflict('unexpected local Binance collector or run')
    validate_body(body)
    if body['started_ms'] < earliest_ms:
        raise Conflict('local futures read predates the frozen market')
    return {'channel': 'MACOS_KEYCHAIN', 'collector_sha256': collector_sha256, 'binding': binding,
            'run_id': 'local:' + fingerprint(encode(receipt)), 'attempt': '1',
            'completed_at': timestamp(body['completed_ms'])}


def position(row):
    amount = ledger.dec(row['positionAmt'], signed=True)
    leg = 'SHORT' if amount < 0 else 'LONG'
    if not amount or row['positionSide'] not in ('BOTH', leg):
        raise ValueError('invalid signed Binance position')
    return {'symbol': row['symbol'], 'leg': leg, 'quantity': ledger.num(abs(amount)),
            'entry_price': row['entryPrice']}


def order(row, product, at, conditional):
    instrument = ledger.symbol(row['symbol'])
    ledger.check_contract(instrument, product)
    side, leg = row['side'], row['positionSide']
    status = row['algoStatus' if conditional else 'status']
    kind = row['orderType' if conditional else 'type']
    if (leg not in ('LONG', 'SHORT', 'BOTH') or side not in ('SELL', 'BUY')
            or not all(re.fullmatch('[A-Z_0-9]{1,48}', field) for field in (status, kind))):
        raise ValueError('unknown Binance order')
    created = timestamp(row['createTime' if conditional else 'time'])
    if utc(created) > utc(at):
        raise ValueError('order created after the observation')
    result = {'symbol': instrument, 'side': side, 'leg': leg, 'type': kind, 'status': status,
              'time': created, 'exported_at': at, 'quantity': ledger.num(ledger.dec(
                  row['quantity' if conditional else 'origQty'])), 'price': ledger.num(ledger.dec(row['price']))}
    if not conditional:
        result['executed'] = ledger.num(ledger.dec(row['executedQty']))
    for field in ('stopPrice', 'triggerPrice'):
        if field in row:
            result['trigger_price'] = ledger.num(ledger.dec(row[field]))
    for field in ('closePosition', 'reduceOnly'):
        if field in row:
            if type(row[field]) is not bool:
                raise ValueError('invalid order instruction')
            result[field] = row[field]
    if row.get('updateTime'):
        result['updated_at'] = timestamp(row['updateTime'])
    return instrument + '/' + identifier(row['algoId' if conditional else 'orderId']), result


def trade(row):
    result = ledger.fill_record({'symbol': row['symbol'], 'side': row['side'], 'leg': row['positionSide'],
                                 'trade_id': identifier(row['id']), 'order_id': identifier(row['orderId']),
                                 'quantity': row['qty'], 'price': row['price'], 'time': timestamp(row['time']),
                                 'fee': row['commission'] + ' ' + row['commissionAsset'], 'realized': row['realizedPnl']})
    return result['symbol'] + '/' + result['trade_id'], result


def scope(body, product, name, item, window=None):
    """Never turn a failed or malformed partial response into a zero count."""
    requested, observed = item['request_ms'], item['as_of_ms']
    at = timestamp(observed)
    if not body['started_ms'] <= requested <= observed <= body['completed_ms']:
        raise ValueError('observation outside the verified check')
    meta = {'requested_at': timestamp(requested), 'as_of': at}
    if 'gap' in item:
        if 'rows' in item or not re.fullmatch(r'HTTP_[1-5][0-9]{2}|BINANCE_-[0-9]{1,6}|'
                                               r'READ_FAILED|SIZE_LIMIT|INVALID_RESPONSE', item['gap']):
            raise ValueError('invalid Binance API read status')
        return {**meta, 'gap': item['gap']}
    try:
        rows = item['rows']
        if not isinstance(rows, list) or 'truncated' in item and not window:
            raise ValueError('incomplete current account snapshot')
        if name == 'positions':
            values = [position(r) for r in rows]
            view = ledger.positions_view({'as_of': at, 'rows': values, 'product': product,
                                          'complete': True, 'all_symbols': True, 'count': len(values)}, {})
            return {**meta, **view, 'source': SOURCE}
        records = {}
        for row in rows:
            key, result = (trade(row) if name == 'trades' else order(row, product, at, name == 'conditional'))
            if key in records or window and (result['symbol'] != TARGETS[product]
                                             or not window[0] <= millis(result['time']) < window[1]):
                raise ValueError('duplicate or out of scope Binance record')
            if not window:
                remaining = ledger.dec(result['quantity']) - ledger.dec(result.get('executed', '0'))
                if remaining < 0 or not remaining and not result.get('closePosition'):
                    raise ValueError('inconsistent pending order size')
                if not result.get('closePosition'):
                    result['remaining'] = ledger.num(remaining)
            records[key] = result
        if window:
            limit = 100 if name == 'orders' and product == 'COIN-M' else 1000
            if len(rows) >= limit or item.get('truncated'):
                meta['gap'] = 'LIMIT_REACHED'
        return {**meta, 'rows': records}
    except (KeyError, TypeError, ValueError):
        return {**meta, 'gap': 'INVALID_RESPONSE'}


def product_view(body, product):
    raw = body['products'][product]
    current = {key: scope(body, product, key, raw[key]) for key in ('positions', 'open', 'conditional')}
    history = []
    if len(raw['history']) != 2:
        raise ValueError('expected the two original Binance history windows')
    for row in raw['history']:
        start, end = row['start_ms'], row['end_ms']
        if (row['symbol'] != TARGETS[product] or end - start != WEEK
                or history and end != raw['history'][0]['start_ms']
                or not history and not body['started_ms'] <= end <= body['completed_ms']
                or end > min(row[key]['request_ms'] for key in ('orders', 'trades'))):
            raise ValueError('invalid contract or history range')
        history.append({'symbol': row['symbol'], 'from': timestamp(start), 'until': timestamp(end),
                        **{key: scope(body, product, key, row[key], (start, end)) for key in ('orders', 'trades')}})
    return {**current, 'history': history}


def apply(previous, receipt, *, local=None):
    body = receipt['body']
    if local is None:
        validate_origin(receipt)
        origin = {key: body[key] for key in ('run_id', 'attempt', 'commit')}
        origin.update(artifact_sha256=receipt['artifact_sha256'], completed_at=timestamp(body['completed_ms']))
    else:
        origin = local_origin(receipt, **local)
    if not previous or previous.get('account') != body['account']:
        raise Conflict('the Binance main account identity does not match')
    state = copy.deepcopy(previous)
    for product in TARGETS:
        target = state if product == 'USD-M' else state.setdefault('coin_futures', {'product': product})
        prior = target.get('readonly_api', {})
        old = prior.get('origin', {})
        if old:
            if (old['run_id'], old['attempt']) == (origin['run_id'], origin['attempt']) and old != origin:
                raise Conflict('changed Binance receipt for the same run')
            if utc(old['completed_at']) > utc(origin['completed_at']):
                continue
            if old['completed_at'] == origin['completed_at'] and old != origin:
                raise Conflict('conflicting Binance API observations')
        result = product_view(body, product)
        # A failed read has its own time. Keep earlier direct positions with their original time.
        positions = result['positions']
        last = prior.get('last_verified')
        if 'gap' not in positions and (not last or utc(positions['as_of']) >= utc(last['as_of'])):
            last = positions
        if last:
            result['last_verified'] = last
        latest = [r['time'] for w in result['history'] for r in w['trades'].get('rows', {}).values()]
        if prior.get('last_trade_at'):
            latest.append(prior['last_trade_at'])
        if latest:
            result['last_trade_at'] = max(latest, key=utc)
        target['readonly_api'] = {**result, 'origin': origin}
    return state


def summary(api, product):
    """Keep only target order terms, counts and coverage. Omit fills and order identifiers."""
    symbol = TARGETS[product]

    def counts(view):
        result = {'as_of': view['as_of']}
        if 'rows' in view:
            result['count'] = len(view['rows'])
            result['target_count'] = sum(row['symbol'] == symbol for row in view['rows'].values())
        if 'gap' in view:
            result['gap'] = view['gap']
        return result

    history = []
    records = {'orders': {}, 'fills': {}}
    for window in api['history']:
        history.append({'from': window['from'], 'until': window['until'],
                        'orders': counts(window['orders']), 'trades': counts(window['trades'])})
        records['orders'].update(window['orders'].get('rows', {}))
        records['fills'].update(window['trades'].get('rows', {}))
    result = {'source': SOURCE, 'symbol': symbol, 'completed_at': api['origin']['completed_at'],
              'last_positions_at': api.get('last_verified', {}).get('as_of'),
              'history': history, 'execution_check': ledger.order_execution_check(records),
              **{name: counts(api[name]) for name in ('positions', 'open', 'conditional')}}
    result['channel'] = api['origin'].get('channel', 'GITHUB_MANUAL')
    result['execution_check']['partial'] = any('gap' in w[k] for w in history for k in ('orders', 'trades'))
    # Historical commission paid, never the account's current tariff. Inverse contracts
    # and fees in another asset cannot use a linear quote-currency denominator.
    if product == 'USD-M' and not any('gap' in window['trades'] for window in history):
        by_side = {}
        for fill in records['fills'].values():
            by_side.setdefault(fill['side'], []).append(fill)
        for side, rows in by_side.items():
            if not all(r['symbol'] == 'BTCUSDT' and r['fee_asset'] == 'USDT' for r in rows):
                continue
            amount = sum(ledger.dec(r['quantity']) * ledger.dec(r['price']) for r in rows)
            paid = sum(ledger.dec(r['fee'], signed=True) for r in rows)
            times = sorted((r['time'] for r in rows), key=utc)
            result.setdefault('observed_fees', {})[side] = {
                'count': len(rows), 'first_at': times[0], 'last_at': times[-1],
                'weighted_bps': ledger.num(round(10000 * paid / amount, 4))}
    for name in ('open', 'conditional'):
        if result[name].get('target_count'):
            result[name]['pending'] = [
                {key: order[key] for key in ('side', 'leg', 'remaining', 'reduceOnly', 'closePosition',
                                             'type', 'price', 'trigger_price') if key in order}
                for _, order in sorted(api[name]['rows'].items()) if order['symbol'] == symbol]
    if api.get('last_trade_at'):
        result['last_trade_at'] = api['last_trade_at']
    return result


def reconcile(view, state, product):
    """Do not replace browser history or infer a position from a BTC-only trade list."""
    api = state.get('readonly_api')
    if not api:
        return
    view['readonly_api'] = summary(api, product)
    snapshot = api.get('last_verified', {})
    if product != 'USD-M':
        if snapshot and (not view['positions'] or utc(snapshot['as_of']) > utc(view['positions']['as_of'])):
            view['positions'] = snapshot
        return
    before = view.get('short') or {}
    if snapshot:
        when = snapshot['last_complete_at']
        row = snapshot['rows'].get('BTCUSDT:SHORT')
        observation = {'status': 'PRESENT' if row else 'ABSENT', 'as_of': when, 'source': SOURCE,
                       'quantity': row['quantity'] if row else '0'}
        if row:
            observation['entry_price'] = row['entry_price']
        if not before or utc(when) > utc(before['as_of']):
            view['positions'] = snapshot
            view['short'] = observation
        elif utc(when) == utc(before['as_of']) and any(
                observation.get(key) != before.get(key) for key in ('status', 'entry_price', 'quantity')):
            view['short'] = {'status': 'UNKNOWN', 'source': SOURCE, 'as_of': when, 'gap': 'POSITION_CONFLICT'}
        elif before.get('status') == 'UNKNOWN':
            last = before.get('last_verified')
            if not last or utc(when) > utc(last['as_of']):
                view['short'] = {**before, 'last_verified': observation}
    current = view.get('short')
    last_trade = api.get('last_trade_at')
    if current and current['status'] != 'UNKNOWN' and last_trade:
        # An execution during the REST request can race with its snapshot.
        start = snapshot['requested_at'] if current.get('source') == SOURCE else current['as_of']
        if utc(last_trade) >= utc(start):
            view['short'] = {'status': 'UNKNOWN', 'source': SOURCE, 'as_of': last_trade,
                             'gap': 'LATER_TRADE', 'last_verified': current}
