"""Normalize main-account projections. Only the signed reader sees the API key."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import re

from .binance_ledger import dec, merge_windows, num, symbol
from .binance_portfolio import EQUITY_COLUMNS, EQUITY_PATH, HISTORY_PATHS, identifier, recent_pair, timestamp
from .codec import Conflict, encode, fingerprint, millis

SPOT_TOOL = 'BINANCE_API_READONLY'
DAY = 86400000
ZERO = Decimal(0)
SCOPES = ('spot.account', 'spot.open', 'earn.flexible', 'earn.locked', 'earn.redemptions')
OPEN = {'NEW', 'PARTIALLY_FILLED', 'PENDING_NEW', 'PENDING_CANCEL'}
GAP = re.compile(r'HTTP_[1-5][0-9]{2}|BINANCE_-[0-9]{1,6}|READ_FAILED|SIZE_LIMIT|INVALID_RESPONSE|'
                 r'READ_ONLY_NOT_VERIFIED|IDENTITY_CHANGED|IDENTITY_UNAVAILABLE')


def unique(rows, parse):
    result = {}
    if not isinstance(rows, list):
        raise ValueError('missing detail list')
    for row in rows:
        key, value = parse(row)
        if key in result:
            raise ValueError('duplicate account record')
        result[key] = value
    return result


def balance(row, *, wallet=False):
    fields = ('free', 'locked', 'freeze', 'withdrawing') if wallet else ('free', 'locked')
    parts = {k: num(dec(row[k])) for k in fields}
    return symbol(row['asset']), {**parts, 'quantity': num(sum(map(Decimal, parts.values()), ZERO))}


def wallet(row):
    name = row['walletName']
    if (not isinstance(name, str) or not name.strip() or len(name) > 80 or name == 'Trading Bots'
            or type(row['activate']) is not bool):
        raise ValueError('invalid balance source')
    result = {'active': row['activate'], 'btc_equivalent': num(dec(row['balance'], signed=True))}
    try:
        entries = unique(row['assetBalances'], lambda r: balance(r, wallet=True))
        if not entries and dec(row['balance'], signed=True):
            raise ValueError('no detail for wallet')
        result['assets'] = {k: r for k, r in entries.items() if Decimal(r['quantity'])}
    except (KeyError, TypeError, ValueError):
        result['gap'] = 'DETAIL_UNAVAILABLE'
    return name, result


def earn_product(value):
    # Simple Earn project IDs (for example Axs*90) are not trading symbols.
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.*-]{0,63}', value):
        raise ValueError('invalid Simple Earn product ID')
    return value


def flexible(row):
    asset, key = symbol(row['asset']), earn_product(row['productId'])
    total = dec(row['totalAmount'])
    collateral = dec(row['collateralAmount']) if 'collateralAmount' in row else None
    if (collateral is not None and collateral > total or type(row.get('canRedeem')) is not bool):
        raise ValueError('invalid flexible position')
    product = {'asset': asset, 'quantity': num(total), 'can_redeem': row['canRedeem'],
               'collateral': num(collateral) if collateral is not None else None,
               'planning_limit': num(total - (collateral or ZERO)) if row['canRedeem'] else '0'}
    # Missing or malformed optional yield data cannot invalidate a balance.
    for field, name in (('latestAnnualPercentageRate', 'latest_apr'),
                        ('yesterdayRealTimeRewards', 'yesterday_units')):
        if field not in row:
            continue
        raw = row[field]
        if isinstance(raw, str) and re.fullmatch(r'[0-9]{1,20}(?:\.[0-9]{1,24})?', raw):
            product.setdefault('income', {})[name] = num(Decimal(raw))
        else:
            product.setdefault('income_invalid', []).append(name)
    return key, product


def redemption(row, end):
    if (not end - DAY <= row['time'] < end or row['status'] not in ('CREATED', 'PAID', 'FAILED')
            or row['destAccount'] not in ('SPOT', 'FUNDING')):
        raise ValueError('invalid redemption record')
    # The redemption ID identifies the debit. A flexible receipt can omit its product.
    detail = {'asset': symbol(row['asset']), 'amount': num(dec(row['amount'])),
              'time': timestamp(row['time']), 'status': row['status'], 'destination': row['destAccount']}
    if 'projectId' in row:
        detail['product'] = earn_product(row['projectId'])
    return identifier(row['redeemId']), detail


def locked(row):
    return identifier(row['positionId']), {'asset': symbol(row['asset']), 'quantity': num(dec(row['amount'])),
                                           'status': symbol(row['status']), 'project': earn_product(row['projectId'])}


def order(row, now, *, pending=False):
    pair, side = symbol(row['symbol']), row['side']
    key = pair + '/' + identifier(row['orderId'])
    qty, done = dec(row['origQty']), dec(row['executedQty'])
    at, updated = row['time'], row['updateTime']
    if (not at <= updated <= now or side not in ('BUY', 'SELL') or qty and done > qty
            or pending and row['status'] not in OPEN):
        raise ValueError('invalid spot order')
    price, debit = dec(row['price']), dec(row['cummulativeQuoteQty'])
    quote = dec(row.get('origQuoteOrderQty', '0'))
    left = None
    if side == 'BUY' and row['status'] in OPEN:
        if quote > 0 and quote >= debit:
            left = num(quote - debit)
        elif price and qty >= done:
            left = num((qty - done) * price)
    tag = row.get('clientOrderId')
    return key, {'symbol': pair, 'side': side, 'type': symbol(row['type']), 'status': symbol(row['status']),
                 **({'standalone': row['orderListId'] == -1} if pending and 'orderListId' in row else {}),
                 'quantity': num(qty), 'executed': num(done), 'amount': num(debit), 'price': num(price),
                 'time': timestamp(at), 'updated': timestamp(updated), 'open_quote': left,
                 'client_ref': fingerprint(tag.encode()) if isinstance(tag, str) and tag else None}


def trade(row):
    pair = symbol(row['symbol'])
    qty, quote, price = dec(row['qty']), dec(row['quoteQty']), dec(row['price'])
    if (pair[-4:] not in ('USDC', 'USDT') or type(row['isBuyer']) is not bool or min(qty, quote, price) <= 0
            or abs(qty * price - quote) > max(Decimal('0.00000001'), Decimal(1).scaleb(quote.as_tuple().exponent))):
        raise ValueError('invalid spot execution')
    trade_id = identifier(row['id'])
    return pair + '/' + trade_id, {
        'time': timestamp(row['time']), 'asset': symbol(pair[:-4]), 'unit': pair[-4:],
        'side': 'BUY' if row['isBuyer'] else 'SELL', 'price': num(price), 'quantity': num(qty),
        'amount': num(quote), 'fee': num(dec(row['commission'])), 'fee_asset': symbol(row['commissionAsset']),
        'trade_id': trade_id, 'order_id': identifier(row['orderId'])}


def equity_rule(row):
    """Normalize one public USD stock rule. Empty lookups cannot certify tradability."""
    ticker = row['symbol']
    if (not re.fullmatch(r'[A-Z][A-Z0-9.-]{0,15}', ticker)
            or row['tradability'] not in ('BUY_SELL', 'BUY', 'SELL', 'NONE')
            or type(row['fractionable']) is not bool):
        raise ValueError('invalid equity symbol or trading status')
    terms = {k: dec(row[k]) for k in EQUITY_COLUMNS[3:]}
    if (not 0 < terms['minQty'] <= terms['maxQty'] or not 0 < terms['minNotional'] <= terms['maxNotional']
            or terms['stepSize'] <= 0):
        raise ValueError('invalid equity order bounds')
    return ticker, {'symbol': ticker, 'tradability': row['tradability'], 'fractionable': row['fractionable'],
                    **{k: num(v) for k, v in terms.items()}}


def bound_equity_rule(snapshot, asset, at):
    api = snapshot.get('web', {}).get('main_api') or {}
    check = api.get('equity_rules', {}).get(asset)
    opened = snapshot.get('account_window_start')
    if (not check or not opened or api.get('source') != SPOT_TOOL or not check.get('requested_at')
            or not check.get('as_of') or not api.get('completed_at')
            or not millis(opened) <= millis(check['requested_at']) <= millis(check['as_of'])
            <= millis(api['completed_at']) <= millis(at)):
        return None
    url = 'https://api.binance.com' + EQUITY_PATH + '?symbol=' + asset
    view = {'url': url, 'known_at': check['as_of']}
    if check.get('gap') == 'SYMBOL_NOT_LISTED':
        return {**view, 'listed': False}
    row = check.get('rows', {}).get(asset)
    if row and not check.get('gap'):
        symbol, verified = equity_rule(row)
        if symbol == asset:
            return {**view, 'listed': True, 'symbol': verified}
    return None


def observation(body, item, name):
    meta = {}
    try:
        start, end = item['request_ms'], item['as_of_ms']
        if not body['started_ms'] <= start <= end <= body['completed_ms']:
            raise ValueError('outside observation period')
        meta.update(requested_at=timestamp(start), as_of=timestamp(end))
        if name == 'wallets':
            rows = unique(item['wallets'], wallet)
            if not rows:
                raise ValueError('empty wallet response')
            return {**meta, 'rows': rows}
        if 'gap' in item:
            if not GAP.fullmatch(item['gap']) or 'rows' in item:
                raise ValueError('ambiguous read')
            return {**meta, 'gap': item['gap']}
        if name.startswith('equity.'):
            if item.get('truncated') or not isinstance(item.get('rows'), list):
                raise ValueError('incomplete equity lookup')
            if not item['rows']:
                return {**meta, 'gap': 'SYMBOL_NOT_LISTED'}
            if (len(item['rows']) == 1 and isinstance(item['rows'][0], dict)
                    and item['rows'][0].get('symbol') == name.removeprefix('equity.')
                    and set(EQUITY_COLUMNS) - item['rows'][0].keys() == {'minQty'}):
                # A valid balance and a quantity step are not a minimum order size.
                return {**meta, 'gap': 'MISSING_MIN_QTY'}
            rows = unique(item['rows'], equity_rule)
            if set(rows) != {name.removeprefix('equity.')}:
                raise ValueError('wrong equity rule')
            return {**meta, 'rows': rows}
        parse = {'spot.account': balance, 'spot.open': lambda r: order(r, end, pending=True),
                 'earn.flexible': flexible, 'earn.locked': locked, 'earn.redemptions': lambda r: redemption(r, start),
                 'spot.orders': lambda r: order(r, end), 'spot.trades': trade}[name]
        rows = unique(item['rows'], parse)
        if name in HISTORY_PATHS:
            if any(not k.startswith(item['symbol'] + '/') or not item['start_ms'] <= millis(r['time']) < item['end_ms']
                   for k, r in rows.items()):
                raise ValueError('misplaced execution')
            if len(rows) >= 1000 or item.get('truncated'):
                meta['gap'] = 'LIMIT_REACHED'
        elif item.get('truncated'):
            raise ValueError('truncated snapshot')
        return {**meta, 'rows': rows}
    except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
        return {**meta, 'gap': 'INVALID_RESPONSE'}


def merge_history(activity, body, name, item):
    scope = observation(body, item, name)
    rows = scope.pop('rows', {})
    pair = item['symbol']
    start, end = timestamp(item['start_ms']), timestamp(item['end_ms'])
    records = activity.setdefault(name, {})
    windows = activity.setdefault('coverage', {}).setdefault(pair, {})
    for key, row in rows.items():
        old = records.get(key)
        if old and old != row:
            if (name == 'spot.trades' or millis(old['updated']) == millis(row['updated'])
                    or any(old[k] != row[k] for k in ('symbol', 'side', 'time'))):
                scope['gap'] = 'CONFLICTING_EXECUTION'
                continue
            if millis(old['updated']) > millis(row['updated']):
                continue
        records[key] = row
    if 'gap' not in scope:
        windows[name] = merge_windows(windows.get(name, []), start, end)
    return {'pair': pair, 'scope': name, 'from': start, 'until': end, **scope, 'count': len(rows)}


def _tracked(entry):
    return {**entry.get('awaiting', {}), **entry.get('open', {}).get('rows', {})}


def follow_pair(ledger, pairs):
    """Rotate only among observed orders. Leave space for the wallet and fees in the 1 MiB reader."""
    entry = ledger.get('spot_open', {})
    symbols = {row['symbol'] for row in _tracked(entry).values()}
    eligible = sorted(p for p in pairs if p.replace('_', '') in symbols)
    last = entry.get('recent', {}).get('pair', '')
    return next((p for p in eligible if p > last), eligible[0] if eligible else None)


def _recent_rows(body, name, pair, tracked):
    item = body['queries'][name + '.' + pair]
    start, end = item['request_ms'], item['as_of_ms']
    if not body['started_ms'] <= start <= end <= body['completed_ms']:
        raise ValueError('outside observation period')
    if 'gap' in item:
        if 'rows' in item or not GAP.fullmatch(item['gap']):
            raise ValueError('ambiguous recent read')
        return {'as_of': timestamp(end), 'gap': item['gap']}, {}
    rows = item['rows']
    product = pair.replace('_', '')
    if not isinstance(rows, list) or len(rows) > 500 or any(row['symbol'] != product for row in rows):
        raise ValueError('unexpected recent order scope')
    selected = [row for row in rows if product + '/' + identifier(row['orderId']) in tracked]
    parsed = unique(selected, trade if name == 'spot.trades' else lambda r: order(r, end))
    if any(millis(row['time']) > end for row in parsed.values()):
        raise ValueError('future execution')
    return {'as_of': timestamp(end), 'matched': len(parsed), 'limit_reached': len(rows) == 500}, parsed


def _follow_orders(state, body, previous, current):
    """Accept positive matches only. A recent list is never a coverage interval or proof of release."""
    pair = recent_pair(body)
    active = current['open'].get('rows', {})
    known = _tracked(previous)
    awaiting = {ref: row for ref, row in known.items() if ref not in active}
    if awaiting:
        current['awaiting'] = awaiting
    if not pair:
        return
    product = pair.replace('_', '')
    tracked = {k: v for k, v in {**known, **active}.items() if v['symbol'] == product}
    check = current['recent'] = {'pair': pair, 'tracked': len(tracked), 'verified': 0, 'fills': 0}
    try:
        check['orders'], orders = _recent_rows(body, 'spot.orders', pair, tracked)
        check['trades'], fills = _recent_rows(body, 'spot.trades', pair, tracked)
    except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
        check['gap'] = 'INVALID_RESPONSE'
        return
    if any(scope.get('gap') for scope in (current['open'], check['orders'], check['trades'])):
        check['gap'] = 'INCOMPLETE_ORDER_CHECK'
        return
    activity = state.setdefault('spot_activity', {})
    book = activity.setdefault('spot.orders', {})
    trades = activity.setdefault('spot.trades', {})
    by_order = defaultdict(dict)
    for key, row in fills.items():
        by_order[product + '/' + row['order_id']][key] = row
    prior_ids = defaultdict(set)
    for key, row in trades.items():
        prior_ids[row['asset'] + row['unit'] + '/' + row['order_id']].add(key)
    for ref, observed in tracked.items():
        row = orders.get(ref)
        if not row:
            check['gap'] = 'ORDER_NOT_IN_RECENT_LIST'
            continue
        matches = by_order[ref]
        prior = known.get(ref) or observed
        if (row['status'] not in OPEN | {'FILLED', 'CANCELED', 'EXPIRED', 'EXPIRED_IN_MATCH'}
                or (ref in active) != (row['status'] in OPEN)
                or ref in active and any(row[k] != v for k, v in observed.items() if k != 'standalone')
                or row['status'] == 'FILLED' and (not matches or row['type'] in ('LIMIT', 'LIMIT_MAKER')
                                                  and row['executed'] != row['quantity'])
                or any(row[k] != prior[k] for k in ('time', 'side', 'type', 'symbol'))
                or matches and row['client_ref'] != prior['client_ref']
                or millis(row['updated']) < millis(prior['updated'])
                or Decimal(row['executed']) < Decimal(prior['executed'])
                or not prior_ids[ref] <= matches.keys()
                or any(fill['side'] != row['side'] or millis(fill['time']) < millis(row['time'])
                       or trades.get(k, fill) != fill for k, fill in matches.items())
                or sum(Decimal(f['quantity']) for f in matches.values()) != Decimal(row['executed'])
                or sum(Decimal(f['amount']) for f in matches.values()) != Decimal(row['amount'])):
            check['gap'] = 'ORDER_FILL_DIFFERENCE'
            continue
        book[ref] = row
        trades.update(matches)
        awaiting.pop(ref, None)
        check['verified'] += 1
        check['fills'] += len(matches)
    if not awaiting:
        current.pop('awaiting', None)


def apply(state, body, origin):
    reads = body['queries']
    old = state.get('spot_open') or state.get('main_api', {})
    if old and millis(old['origin']['completed_at']) >= body['completed_ms']:
        if old['origin'] != origin and millis(old['origin']['completed_at']) == body['completed_ms']:
            raise Conflict('conflicting main account snapshot')
        return
    if 'spot.account' not in reads:
        current = {'open': observation(body, reads['spot.open'], 'spot.open'), 'origin': origin}
        _follow_orders(state, body, state.get('spot_open', {}), current)
        state['spot_open'] = current
        return
    state.pop('spot_open', None)
    current = {k: observation(body, reads[k], k) for k in SCOPES}
    current['wallets'] = observation(body, reads['trading_bots'], 'wallets')
    rules = {key.removeprefix('equity.'): observation(body, item, key)
             for key, item in reads.items() if key.startswith('equity.')}
    if rules:
        current['equity_rules'] = rules
    history = [merge_history(state.setdefault('spot_activity', {}), body, name, item)
               for name in HISTORY_PATHS for item in reads.get(name, [])]
    state['main_api'] = {**current, 'history': history, 'origin': origin}


def scope_status(scope, *, proof=False):
    result = {k: v for k, v in scope.items() if k != 'rows'}
    if 'rows' in scope:
        result['count'] = len(scope['rows'])
        if proof:
            result['observed_digest'] = fingerprint(encode(scope['rows']))
    return result


def summary(ledger, *, proof=False):
    api = ledger.get('main_api')
    if not api:
        return None
    status = {name: scope_status(api[name], proof=proof) for name in (*SCOPES, 'wallets')}
    result = {'source': SPOT_TOOL, 'completed_at': api['origin']['completed_at'],
              'scopes': status, 'history': api['history']}
    if api.get('equity_rules'):
        result['equity_rules'] = {k: scope_status(v, proof=proof) for k, v in api['equity_rules'].items()}
    if proof and api['origin'].get('channel') == 'MACOS_KEYCHAIN':
        result['inventory'] = signed_inventory(ledger)
    return result


def current_orders(ledger, run_ref, opened, at):
    """A narrower read is only usable within its own frozen account phase."""
    entry = ledger.get('spot_open', {})
    origin, scope = entry.get('origin', {}), entry.get('open', {})
    if (origin.get('binding') != fingerprint(run_ref.encode()) or not scope.get('requested_at')
            or not millis(opened) <= millis(scope['requested_at']) <= millis(scope['as_of'])
            <= millis(origin['completed_at']) <= millis(at)):
        return None
    return {**scope, 'source': SPOT_TOOL,
            **({'recent': entry['recent']} if 'recent' in entry else {}),
            **({'awaiting_orders': len(entry['awaiting'])} if entry.get('awaiting') else {})}


def spot_scope(ledger, run_ref, opened, at):
    """Only this run's post-freeze balance. No caller-supplied quantities."""
    api = ledger.get('main_api', {})
    scope = api.get('spot.account') or {}
    origin = api.get('origin', {})
    if (origin.get('binding') != fingerprint(run_ref.encode()) or 'rows' not in scope
            or not millis(opened) <= millis(scope['requested_at']) <= millis(origin['completed_at']) <= millis(at)):
        return None
    view = {'balances': {k: {**v, 'valuation_status': 'UNPRICED', 'valuation': None, 'available_valuation': None,
                              'quote': 'USDT'} for k, v in scope['rows'].items() if Decimal(v['quantity'])},
            'underlying_rates_usdt': {}}
    return {'tool': SPOT_TOOL, 'arguments': {'scope': 'spot.account'}, 'status': 'CURRENT',
            'requested_at': scope['requested_at'], 'as_of': scope['as_of'],
            'receipt_digest': origin['run_id'].split(':', 1)[1], 'view': view}


def finance(ledger):
    """Use native trade IDs. Old exports without trade IDs may already cover a whole order."""
    original = ledger.get('finance', {})
    extra = ledger.get('spot_activity', {}).get('spot.trades', {})
    if not extra:
        return original, set()
    source = original.get('spot_trades', {})
    records = dict(source.get('records', {}))
    by_order = defaultdict(list)
    for row in records.values():
        by_order[row['asset'], row['unit'], str(row.get('order_id'))].append(row)
    conflicts = set()
    for row in extra.values():
        previous = by_order[row['asset'], row['unit'], row['order_id']]
        same = [r for r in previous if str(r.get('trade_id')) == row['trade_id']]
        no_id = [r for r in previous if not r.get('trade_id')]
        if same or no_id:
            # A partial or ambiguous match is never a second purchase.
            fields = ('quantity', 'amount', 'side', 'price', 'fee', 'fee_asset')
            if not any(all(old.get(k) == row[k] for k in fields)
                       and millis(old['time']) // 1000 == millis(row['time']) // 1000 for old in same or no_id):
                conflicts.add(row['asset'])
            elif no_id and not same:
                no_id_match = next(old for old in no_id if all(old.get(k) == row[k] for k in fields)
                                   and millis(old['time']) // 1000 == millis(row['time']) // 1000)
                previous.remove(no_id_match)
            continue
        key = '/'.join((row['asset'], row['unit'], row['trade_id']))
        if key in records:
            conflicts.add(row['asset'])
            continue
        records[key] = row
    return {**original, 'spot_trades': {**source, 'records': records}}, conflicts


def settlement_view(ledger, *, orders_only=False):
    """Account identity was checked on import. Keep order linkage without client text in the snapshot."""
    api = ledger.get('spot_open' if orders_only else 'main_api') or {}
    if not api:
        return {}
    activity = ledger.get('spot_activity') or {}
    order_book = activity.get('spot.orders', {})
    latest = api['open'] if orders_only else api['spot.open']
    payments = {}
    for key, fill in activity.get('spot.trades', {}).items():
        if fill['side'] != 'BUY':
            continue
        asset, unit = fill['asset'], fill['unit']
        parent = asset + unit + '/' + fill['order_id']
        source = order_book.get(parent) or latest.get('rows', {}).get(parent) or {}
        spent = Decimal(fill['amount']) + (Decimal(fill['fee']) if fill['fee_asset'] == unit else ZERO)
        net = Decimal(fill['quantity']) - (Decimal(fill['fee']) if fill['fee_asset'] == asset else ZERO)
        payments['spot-' + key.replace('/', '-')] = {
            'kind': 'SPEND', 'asset': asset, 'currency': unit, 'quantity': num(spent), 'net_quantity': num(net),
            'order_ref': parent, 'client_ref': source.get('client_ref') if source.get('side') == 'BUY' else None,
            'fee': fill['fee'], 'fee_asset': fill['fee_asset'], 'settles_at': fill['time'],
            'as_of': api['origin']['completed_at'], 'active': True, 'source': SPOT_TOOL}
    unresolved = {}
    paid_by_order, quotes, sides = defaultdict(Decimal), defaultdict(Decimal), defaultdict(set)
    for fill in activity.get('spot.trades', {}).values():
        parent = fill['asset'] + fill['unit'] + '/' + fill['order_id']
        paid_by_order[parent] += Decimal(fill['quantity'])
        quotes[parent] += Decimal(fill['amount'])
        sides[parent].add(fill['side'])
        if parent not in order_book and fill['side'] == 'BUY':
            unresolved[parent] = fill['time']
    for key, item in order_book.items():
        active = latest.get('rows', {}).get(key)
        if item['side'] != 'BUY' and 'BUY' not in sides[key]:
            continue
        if (paid_by_order[key] != Decimal(item['executed']) or quotes[key] != Decimal(item['amount'])
                or sides[key] - {item['side']} or (item['status'] in OPEN) != bool(active)
                or active and any(active[k] != item[k] for k in ('client_ref', 'executed', 'side', 'amount'))):
            unresolved[key] = item['updated']
    for event in payments.values():
        if event['order_ref'] in unresolved:
            event['reconcile_gap'] = 'ORDER_FILL_DIFFERENCE'
    if orders_only:
        return {'cash_events': payments, 'unresolved': unresolved}
    spot = api['wallets'].get('rows', {}).get('Spot', {}).get('assets')
    locked, transfers = {}, {}
    if spot is not None:
        for unit in ('USDT', 'USDC'):
            row = spot.get(unit, {})
            locked[unit] = row.get('locked', '0')
            transfers[unit] = num(dec(row.get('withdrawing', '0')) + dec(row.get('freeze', '0')))
            if ('rows' not in api['earn.redemptions'] or any(r['asset'] == unit and r['status'] == 'CREATED'
                                                            for r in api['earn.redemptions']['rows'].values())):
                transfers.pop(unit)
    return {'cash_events': payments, 'coverage': activity.get('coverage', {}), 'locked': locked,
            'in_transit': transfers,
            'open': latest, 'unresolved': unresolved, 'observed': api['history'],
            'wallets_as_of': api['wallets'].get('as_of'), 'checked_at': api['origin']['completed_at']}


def merge_payments(web, activity=None):
    """One debit per order or its fills. A coincident numeric ID in another market is unrelated."""
    events = web.setdefault('cash_events', {})
    if activity is None:
        activity = web['main_api']['settlement']
    groups = defaultdict(dict)
    for ref, fill in activity.pop('cash_events', {}).items():
        groups[fill['order_ref']][ref] = fill
    for parent, fills in groups.items():
        original = parent.split('/')[-1]
        event = events.get(original, {})
        first = next(iter(fills.values()))
        if (event.get('kind') == 'SPEND' and event.get('active', True)
                and all(event[k] == first[k] for k in ('currency', 'asset'))):
            total = sum(Decimal(f['quantity']) for f in fills.values())
            tags = {f.get('client_ref') for f in fills.values()} - {None}
            event['order_ref'] = parent
            event['trade_refs'] = sorted(fills)
            if (total != Decimal(event['quantity']) or len(tags) > 1 or parent in activity.get('unresolved', {})):
                event['reconcile_gap'] = 'CONFLICTING_DEBIT'
                event['disputed_amount'] = num(max(total, Decimal(event['quantity'])))
            elif tags:
                event['client_ref'] = tags.pop()
            continue
        for ref, fill in fills.items():
            if ref in events and events[ref] != fill:
                events[ref]['reconcile_gap'] = 'CONFLICTING_DEBIT'
            else:
                events[ref] = fill


def personal(ledger):
    api = ledger.get('main_api')
    if not api:
        return {}
    summary_view = summary(ledger)
    if api.get('equity_rules'):
        summary_view['equity_rules'] = api['equity_rules']
    summary_view.update(flexible=api['earn.flexible'], locked=api['earn.locked'],
                        redemptions=api['earn.redemptions'],
                        wallets=api['wallets'], settlement=settlement_view(ledger))
    return summary_view


# The exchange's BTC wallet totals are never token quantities. Omitted wallet
# details cannot be filled from an old total when another component changed.
WALLETS = {'Spot': '现货账户', 'Funding': '资金账户', 'Earn': '理财账户',
           'USDⓈ-M Futures': '合约账户（U本位）', 'COIN-M Futures': '合约账户（币本位）'}


def funding_equities(wallets):
    """Funding carries stock settlement codes. Keep the raw code in the signed receipt."""
    funding = wallets.get('rows', {}).get('Funding', {}).get('assets', {})
    return {code: code[3:] for code in funding if re.fullmatch(r'EQ_[A-Z][A-Z0-9.-]{0,15}', code)}


def signed_inventory(ledger):
    """On-demand readback from this receipt only, without a website valuation or a run binding."""
    from .binance_ledger import trading_bots_view
    api = ledger['main_api']
    spot, wallets = api['spot.account'], api['wallets']
    result = {'as_of': wallets.get('as_of'), 'assets': {}, 'gaps': {}}
    if (api['origin'].get('channel') != 'MACOS_KEYCHAIN'
            or ledger.get('trading_bots', {}).get('origin') != api['origin']):
        result['gaps']['wallets'] = 'WALLET_RECEIPT_MISMATCH'
    elif 'rows' not in spot:
        result['gaps']['spot.account'] = spot.get('gap', 'MISSING_DETAIL')
    else:
        result['wallets'] = {name: {'active': row['active'], 'count': len(row['assets'])}
                             for name, row in wallets.get('rows', {}).items() if 'assets' in row}
        bots = trading_bots_view(ledger)
        if 'assets' in bots:
            result['wallets']['Trading Bots'] = {'active': True, 'count': len(bots['assets'])}
        view = {'main_api': {'wallets': wallets, 'flexible': api['earn.flexible']},
                'trading_bots': bots}
        scope = {'tool': SPOT_TOOL, 'status': 'CURRENT', 'as_of': spot['as_of'],
                 'view': {'balances': spot['rows']}}
        result['assets'] = components(view, scope, gaps=result['gaps'])
    return result


def _empty_margin_inventory(web, scope, asset, prior, opened, at):
    """Reconcile a missing old spot/margin asset against a complete current receipt.

    This is only a balance in the signed main-account perimeter. The change
    says nothing about a sale, proceeds, a redemption or its destination.
    """
    api, futures = web.get('main_api') or {}, web.get('readonly_api') or {}
    main = api.get('wallets') or {}
    rows = main.get('rows') or {}
    margin = futures.get('margin_assets') or {}
    statement = (margin.get('assets') or {}).get(asset) or {}
    overview = web.get('overview') or {}
    bots = web.get('trading_bots') or {}
    old = prior.get('wallets') or {}
    spot = (api.get('scopes') or {}).get('spot.account') or {}
    required = WALLETS.keys() | {'Copy Trading', 'Cross Margin', 'Isolated Margin', 'Options'}
    # Check the actual wallet balance, never multi-asset purchasing power.
    if (not opened or not at or not prior.get('wallets_complete') or not old
            or not overview.get('complete') or not overview.get('unfiltered')
            or not prior.get('as_of') or millis(prior['as_of']) >= millis(opened)
            or not set(old) <= {'现货账户', '合约账户（U本位）'}
            or '合约账户（U本位）' not in old or statement.get('asset') != asset
            or statement.get('wallet_balance') is None or Decimal(statement['wallet_balance']) != 0
            or api.get('source') != SPOT_TOOL or not scope.get('receipt_digest')
            or futures.get('channel') != 'MACOS_KEYCHAIN'
            or not api.get('completed_at') or api['completed_at'] != futures.get('completed_at')
            or millis(api['completed_at']) > millis(at)
            or not spot.get('requested_at') or spot.get('requested_at') != scope.get('requested_at')
            or spot.get('as_of') != scope.get('as_of') or spot.get('count') is None or spot.get('gap')
            or asset in scope['view']['balances'] or 'LD' + asset in scope['view']['balances']
            or not required <= rows.keys()
            or scope.get('arguments') != {'scope': 'spot.account'}
            or spot['count'] < len(scope['view']['balances'])
            or any(r.get('wallet_asset') == asset or r.get('wallet_asset') == 'EQ_' + asset
                   for r in rows['Funding'].get('assets', {}).values())
            or 'EQ_' + asset in (rows['Funding'].get('assets') or {})
            or any(k not in rows or rows[k].get('active') is not True for k in ('Spot', 'USDⓈ-M Futures'))
            or any('assets' not in w or w.get('gap') for w in rows.values())
            or 'assets' not in bots or any('quantity' not in r for r in bots['assets'].values())):
        return
    for name in ('flexible', 'locked'):
        product = api.get(name) or {}
        if 'rows' not in product or any(r.get('asset') in (asset, 'LD' + asset) for r in product['rows'].values()):
            return
    for part in (margin, spot, main, api['flexible'], api['locked']):
        if (part.get('gap') or not part.get('requested_at') or not part.get('as_of')
                or not millis(opened) <= millis(part['requested_at']) <= millis(part['as_of']) <= millis(api['completed_at'])):
            return
    if not millis(margin['as_of']) <= millis(spot['as_of']) <= millis(main['as_of']):
        return
    return {'basis': 'SIGNED_WALLET_INVENTORY', 'wallet_count': len(rows) + 1,
            'margin_at': margin['as_of'], 'spot_at': spot['as_of'], 'wallets_at': main['as_of']}


def components(web, scope, *, gaps=None, opened=None, at=None):
    gaps = {} if gaps is None else gaps
    api = web.get('main_api') or {}
    wallets = api.get('wallets') or {}
    bots = web.get('trading_bots') or {}
    observed = api.get('scopes', {}).get('spot.account', {})
    if (scope.get('tool') != SPOT_TOOL or scope.get('status') != 'CURRENT'
            or (observed and observed.get('as_of') != scope.get('as_of'))
            or 'rows' not in wallets or not wallets['rows']
            or bots.get('gap') or bots.get('as_of') != wallets['as_of']
            or bots.get('channel') != 'MACOS_KEYCHAIN'):
        gaps['wallets'] = wallets.get('gap') or bots.get('gap') or 'INCOMPLETE_WALLET_READ'
        return {}
    parts = {}
    for name, row in wallets['rows'].items():
        if row.get('gap'):
            if not row['active'] and not Decimal(row['btc_equivalent']):
                continue
            gaps[name] = row['gap']
            return {}
        key = WALLETS.get(name, name)
        if key in parts or key == '交易机器人':
            gaps[name] = 'DUPLICATE_WALLET'
            return {}
        parts[key] = row['assets']
    if '现货账户' not in parts:
        gaps['Spot'] = 'MISSING_DETAIL'
        return {}
    parts['交易机器人'] = bots.get('assets', {})
    for asset, entry in parts['交易机器人'].items():
        if 'quantity' not in entry:
            gaps[asset] = entry.get('gap', 'BOT_DETAIL_INCOMPLETE')
    result = {}
    spot = scope['view']['balances']
    funding = dict(parts.get('资金账户', {}))
    for code, ticker in funding_equities(wallets).items():
        row = funding.pop(code)
        if (ticker in spot or any(ticker in group for group in parts.values())
                or any(code in group for key, group in parts.items() if key != '资金账户')):
            gaps[ticker] = gaps[code] = 'AMBIGUOUS_EQUITY_SYMBOL'
            continue
        funding[ticker] = {**row, 'wallet_asset': code}
    if '资金账户' in parts:
        parts['资金账户'] = funding
    earn = api.get('flexible', {})
    flex = defaultdict(Decimal)
    for row in earn.get('rows', {}).values():
        flex[row['asset']] += Decimal(row['quantity'])
    subjects = set(spot).union(web.get('overview', {}).get('assets', {}), flex, *parts.values())
    for asset in sorted(subjects):
        if not asset or asset in gaps:
            continue
        if asset.startswith('LD') and asset[2:] in subjects and asset in spot:
            if any(asset in group for group in parts.values()):
                gaps[asset] = 'AMBIGUOUS_EARN_COMPONENT'
            continue
        current = spot.get(asset, {})
        native = Decimal(current.get('free', '0')) + Decimal(current.get('locked', '0'))
        if native != Decimal(parts['现货账户'].get(asset, {}).get('quantity', '0')):
            gaps[asset] = 'SPOT_WALLET_DIFFERENCE'
            continue
        # LD and Simple Earn represent a claim on the same units. Either may be
        # incomplete. The wallet summary alone replaces the aggregate only once.
        certificate = spot.get('LD' + asset, {})
        shares = Decimal(certificate.get('free', '0')) + Decimal(certificate.get('locked', '0'))
        wallet_earn = Decimal(parts.get('理财账户', {}).get(asset, {}).get('quantity', '0'))
        prior = web.get('overview', {}).get('assets', {}).get(asset, {})
        if set(prior.get('wallets', {})) - set(parts):
            gaps[asset] = 'WALLET_SCOPE_MISSING'
            continue
        if any('LD' + asset in balances for balances in parts.values()):
            gaps[asset] = 'AMBIGUOUS_EARN_COMPONENT'
            continue
        if max(flex[asset], shares) > wallet_earn:
            gaps[asset] = 'EARN_EXCEEDS_WALLET'
            continue
        series = {k: {'quantity': r[asset]['quantity'], 'as_of': wallets['as_of'],
                      **({'wallet_asset': r[asset]['wallet_asset']} if 'wallet_asset' in r[asset] else {})}
                  for k, r in parts.items() if asset in r}
        if not series and prior and Decimal(prior['quantity']):
            proof = _empty_margin_inventory(web, scope, asset, prior, opened, at)
            if not proof:
                gaps[asset] = 'WALLET_BALANCE_MISSING'
            else:
                result[asset] = {'wallets': {}, 'quantity': '0', 'as_of': wallets['as_of'],
                                 'empty_scope': proof}
            continue
        if '现货账户' in series:
            series['现货账户']['available'] = current.get('free', '0')
        result[asset] = {'wallets': series, 'quantity': num(sum((Decimal(r['quantity']) for r in series.values()), ZERO)),
                         'as_of': wallets['as_of']}
    return result
