"""Replay original main-account executions and cash activity at their observed quantities."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from itertools import chain
import re
from urllib.parse import parse_qs, urlsplit

from .codec import Conflict, encode, fingerprint, stamp, utc
from .binance_ledger import dec, num, symbol, export_window, merge_windows

CONVERSIONS = {'convert_orders', 'recurring_orders'}
EXPORTS = {
    'spot_trades': '现货 - 交易历史',
    'bot_trades': '交易机器人 - 交易历史',
    'account_activity': '资金流水',
    'convert_orders': '闪兑 - 订单历史',
    'recurring_orders': '闪兑 - 定投历史',
    'earn_reward_export': '理财 - 赚币',
    'rwusd_redemptions': '理财 - 赚币',
}
SCOPES = {'stock_orders', 'stock_conversion', 'recurring_history', 'bot_history', 'earn_rewards', *EXPORTS}
ZERO = Decimal(0)
REALTIME_REWARD = 'Simple Earn Real-Time APR'
TIER_REWARD = 'Simple Earn Flexible Interest'
CONTRACT_RESULTS = {'Realized Profit and Loss', 'Fee', 'Funding Fee', 'Insurance Fund Refund'}
CASH_RESULTS = {
    *CONTRACT_RESULTS,
    'Cash Dividends',
    REALTIME_REWARD, TIER_REWARD,
    'Simple Earn Locked Rewards',
    'BFUSD Daily Reward',
    'RWUSD - Distribution',
    'RWUSD - Boost Reward Distribution',
    'Strategy Trading Fee Rebate',
    'Copy Portfolio - Profit Sharing',
    'Copy Portfolio (Spot) - Profit Sharing with Leader',
}


def native_amount(raw):
    match = re.fullmatch(r'([+-]?[\d,.]+)\s*([A-Za-z0-9_.-]+)', raw.strip())
    if not match:
        raise ValueError('expected an original amount with its settlement asset')
    return dec(match[1], signed=True), symbol(match[2])


def execution(raw, zone):
    quantity, asset = native_amount(raw['已执行'])
    amount, unit = native_amount(raw['金额'])
    fee, fee_asset = native_amount(raw['手续费'])
    price = dec(raw['价格'])
    if (
        asset + unit != raw['交易对']
        or raw['方向'] not in ('BUY', 'SELL')
        or min(quantity, amount, price) <= 0
        or abs(quantity * price - amount)
        > max(Decimal('0.00000001'), Decimal(1).scaleb(amount.as_tuple().exponent))
    ):
        raise ValueError('the original execution size, instruments and price do not reconcile')
    return {
        'time': stamp(datetime.fromisoformat(raw['时间']).replace(tzinfo=zone)),
        'asset': asset,
        'unit': unit,
        'side': raw['方向'],
        'price': num(price),
        'quantity': num(quantity),
        'amount': num(amount),
        'fee': num(fee),
        'fee_asset': fee_asset,
        'order_id': raw.get('订单编号'),
        'trade_id': raw.get('交易 ID'),
        **(
            {'conversion': [raw.get('AOR 兑换交易对'), raw.get('AOR 兑换率')]} if raw.get('AOR 兑换交易对') else {}
        ),
    }


def statement(raw, zone):
    return {
        'time': stamp(datetime.fromisoformat(raw['时间']).replace(tzinfo=zone)),
        'wallet': raw['账户'],
        'operation': raw['操作'],
        'asset': symbol(raw['币种']),
        'delta': num(dec(raw['变更'], signed=True)),
        'note': raw.get('备注') or '',
        'reference': raw.get('交易 ID'),
    }


def rwusd_redemption(raw, zone):
    if raw['状态'].casefold() not in ('success', 'successful', '成功'):
        if raw['状态'].casefold() in ('pending', 'processing', 'canceled', 'cancelled', 'failed', '处理中', '已取消', '失败'):
            return None
        raise ValueError('unrecognized RWUSD redemption status')
    gross, product = native_amount(raw['赎回金额'])
    net, unit = native_amount(raw['已收到'])
    fee, fee_unit = native_amount(raw['手续费'])
    if (product != 'RWUSD' or unit != 'USDC' or fee_unit != unit
            or net <= 0 or fee < 0 or gross != net + fee):
        raise ValueError('redemption principal, actual proceeds and fee do not reconcile')
    at = stamp(datetime.fromisoformat(raw['赎回日期']).replace(tzinfo=zone))
    arrival = stamp(datetime.fromisoformat(raw['预计到达日期']).replace(tzinfo=zone))
    if utc(arrival) < utc(at):
        raise ValueError('redemption arrival precedes request')
    return {'time': at, 'expected_arrival': arrival, 'gross': num(gross), 'received': num(net), 'fee': num(fee)}


def conversion(raw, zone):
    status = raw['status']
    if status not in ('成功', 'Successful', 'SUCCESS'):
        if status.casefold() in ('失败', '已取消', '未成交', '处理中', '进行中', '已过期', 'failed', 'failure',
                                 'canceled', 'cancelled', 'expired', 'pending', 'processing', 'new'):
            return None
        raise ValueError('unrecognized conversion status')
    spent, source = native_amount(raw['spent'])
    received, target = native_amount(raw['received'])
    created = stamp(datetime.fromisoformat(raw['created']).replace(tzinfo=zone))
    at = stamp(datetime.fromisoformat(raw['settled']).replace(tzinfo=zone))
    if min(spent, received) <= 0 or source == target or at < created:
        raise ValueError('invalid settled conversion amounts or time')
    result = {'time': at, 'created': created, 'from_asset': source, 'spent': num(spent),
              'to_asset': target, 'received': num(received)}
    if 'plan' in raw:
        if not re.fullmatch(r'[A-Za-z0-9_-]+', raw['plan']):
            raise ValueError('missing native recurring plan identity')
        result['plan'] = raw['plan']
    return result


def recurring_window(item):
    days = {'最近7天': 7, '近30天': 30, '近90天': 90}[item['period']]
    if not (item.get('all_pages') and item.get('all_wallets') and item.get('all_assets')):
        raise ValueError('read all recurring order pages, wallets and assets')
    zone = timezone(timedelta(minutes=int(item['display_offset_minutes'])))
    end = utc(item['as_of'])
    midnight = end.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    return stamp(midnight - timedelta(days=days - 1)), stamp(end), zone


def reward_window(item):
    if not (item.get('all_pages') and item.get('all_assets') and item.get('type') == '奖励'):
        raise ValueError('read all assets and pages of flexible rewards for the selected dates')
    zone = timezone(timedelta(minutes=int(item['display_offset_minutes'])))
    start, last = (datetime.strptime(item[k], '%Y-%m-%d').replace(tzinfo=zone) for k in ('first_date','last_date'))
    end = min(last + timedelta(days=1), utc(item['as_of']))
    if start >= end or (last - start).days not in range(180):
        raise ValueError('invalid flexible rewards observation dates')
    return stamp(start), stamp(end), zone


def flexible_reward(row, zone):
    date, asset, amount, kind = row
    if kind == '实时年利率':
        # The exchange publishes one total for the preceding UTC day. Value
        # that quantity at its closing mark, retaining the original precision.
        day = datetime.strptime(date, '%Y/%m/%d (UTC 0)').replace(tzinfo=timezone.utc)
        when = day + timedelta(days=1)
        operation, wallet = REALTIME_REWARD, 'Earn'
    elif kind == '阶梯年利率':
        when = datetime.strptime(date, '%Y/%m/%d %H:%M:%S').replace(tzinfo=zone)
        operation, wallet = TIER_REWARD, 'Spot'
    else:
        raise ValueError('unknown flexible rewards type')
    quantity = dec(amount)
    if not quantity:
        raise ValueError('expected positive original crypto reward')
    return {'time': stamp(when), 'operation': operation, 'asset': symbol(asset), 'delta': num(quantity),
            'wallet': wallet, 'original_date': date if kind == '实时年利率' else stamp(when)}


def exported_reward(row, zone):
    if row['类型'] == 'Real-time APR Rewards':
        day = datetime.strptime(row['时间'], '%Y-%m-%d').strftime('%Y/%m/%d')
        return flexible_reward([day + ' (UTC 0)', row['币种'], row['金额'], '实时年利率'], zone)
    if row['类型'] == 'Bonus Tiered APR Rewards':
        return flexible_reward([row['时间'].replace('-', '/'), row['币种'], row['金额'], '阶梯年利率'], zone)
    raise ValueError('unknown reward type in original flexible export')


def stock_window(item):
    query = parse_qs(urlsplit(item['url']).query)
    start = datetime.fromtimestamp(int(query['startTime'][0]) / 1000, timezone.utc)
    end = datetime.fromtimestamp((int(query['endTime'][0]) + 1) / 1000, timezone.utc)
    zone = timezone(timedelta(minutes=int(item['display_offset_minutes'])))
    if (
        start.astimezone(zone).isoformat(timespec='seconds')[:19] != item['first_date'] + 'T00:00:00'
        or (end - timedelta(milliseconds=1)).astimezone(zone).date().isoformat() != item['last_date']
        or not item['all_pages']
        or start >= end
    ):
        raise ValueError('bind the complete securities order pages and the displayed dates and time zone')
    return stamp(start), stamp(min(end, utc(item['as_of']))), zone


def stock_fills(row, zone):
    if not re.fullmatch(r'[\w-]{6,100}', row['order_id']) or row['side'] not in ('买入', '卖出'):
        raise ValueError('use the full order ID from the expanded securities order')

    def dollars(raw):
        if not raw.startswith('$'):
            raise ValueError('the original securities price or fee must identify USD')
        return dec(raw[1:])

    fees = dollars(row['fee']) if row['fee'] != '-' else None
    trades = sorted(
        (stamp(datetime.fromisoformat(t).replace(tzinfo=zone)), dollars(p), dec(q)) for t, p, q in row['fills']
    )
    gross = sum((p * q for _, p, q in trades), ZERO)
    if not gross or any(q <= 0 or p <= 0 for _, p, q in trades):
        raise ValueError('missing executed shares or price')
    paid = ZERO
    for i, (t, p, q) in enumerate(trades):
        fee = None if fees is None else fees - paid if i == len(trades) - 1 else fees * (p * q) / gross
        paid += fee or ZERO
        yield {
            'order_id': row['order_id'],
            'sequence': i,
            'time': t,
            'asset': symbol(row['asset']),
            'unit': 'USD',
            'side': 'BUY' if row['side'] == '买入' else 'SELL',
            'price': num(p),
            'quantity': num(q),
            'amount': num(p * q),
            'fee': None if fee is None else num(fee),
            'fee_asset': 'USD',
        }


def bot_history(item):
    if not all(item.get(k) for k in ('all_pages', 'all_assets', 'all_sides')) or item.get('product') != 'SPOT':
        raise ValueError('read the complete main-account spot bot history without asset or side filters')
    if item.get('columns') != ['时间', '交易对', '方向', '价格', '完全成交', '手续费', '角色', '成交额']:
        raise ValueError('bot history execution columns changed')
    zone = timezone(timedelta(minutes=int(item['display_offset_minutes'])))
    start, last = (datetime.strptime(item[k], '%Y-%m-%d').replace(tzinfo=zone) for k in ('first_date', 'last_date'))
    end = min(last + timedelta(days=1), utc(item['as_of']))
    if start >= end or not 0 <= (last - start).days <= 180:
        raise ValueError('invalid bot history dates')
    rows = []
    for time, pair, side, price, quantity, fee, role, amount in item['rows']:
        p, unit = native_amount(price)
        if side not in ('买入', '卖出') or native_amount(amount)[1] != unit:
            raise ValueError('unrecognized bot execution side or quote currency')
        rows.append(execution({'时间': time, '交易对': pair.replace('/', ''),
                               '方向': 'BUY' if side == '买入' else 'SELL', '价格': num(p),
                               '已执行': quantity, '金额': amount, '手续费': fee}, zone))
    return stamp(start), stamp(end), rows


def stock_conversion(item):
    if item.get('columns') != ['时间', '类别', '资产', '数量', '备注'] or len(item['rows']) != 2:
        raise ValueError('read both legs of one stock conversion from the wallet overview')
    zone = timezone(timedelta(minutes=int(item['display_offset_minutes'])))
    legs = {kind: (stamp(datetime.strptime(at, '%Y/%m/%d %H:%M:%S').replace(tzinfo=zone)),
                   symbol(asset), dec(delta, signed=True)) for at, kind, asset, delta in item['rows']}
    if set(legs) != {'bStock - 代币兑换', '股票 - 代币兑换'}:
        raise ValueError('missing stock or token side of the conversion')
    at, token, quantity = legs['bStock - 代币兑换']
    when, equity, shares = legs['股票 - 代币兑换']
    if at != when or equity == token or shares * quantity >= 0 or utc(at) > utc(item['as_of']):
        raise ValueError('unmatched stock conversion')
    return {'time': at, 'token': token, 'token_delta': num(quantity), 'equity': equity, 'share_delta': num(shares)}


def ingest(state, scope, item):
    path = urlsplit(item['url'])
    exported = scope in EXPORTS
    stock = scope == 'stock_orders'
    recurring_page = scope == 'recurring_history'
    reward_page = scope == 'earn_rewards'
    bot_page = scope == 'bot_history'
    expected = {'stock_orders': '/zh-CN/my/orders/stocks/orderhistory',
                'stock_conversion': '/zh-CN/my/wallet/history/overview',
                'earn_rewards': '/zh-CN/my/earn/history/simple-earn/flexible',
                'bot_history': '/zh-CN/my/orders/trading-bots/tradehistory',
                'recurring_history': '/zh-CN/my/orders/convert/recurringorder'}.get(scope, '/zh-CN/my/download-center')
    if path.scheme != 'https' or path.netloc != 'www.binance.com' or path.path != expected:
        raise ValueError('use the original main-account history for this product')
    if scope == 'stock_conversion':
        row = stock_conversion(item)
        history = state.setdefault('finance', {}).setdefault(scope, {'records': {}, 'windows': []})
        key = fingerprint(encode([row['time'], row['token']]))
        if history['records'].setdefault(key, row) != row:
            raise Conflict('different stock movements for the same conversion')
        history['as_of'] = max(item['as_of'], history.get('as_of', item['as_of']), key=utc)
        return  # A two-leg observation cannot extend account-activity coverage.
    if bot_page:
        start, end, rows = bot_history(item)
        scope = 'bot_trades'
    elif stock:
        start, end, zone = stock_window(item)
        rows = (fill for order in item['rows'] for fill in stock_fills(order, zone))
    elif recurring_page:
        start, end, zone = recurring_window(item)
        scope = 'recurring_orders'
        rows = (conversion(row, zone) for row in item['rows'])
    elif reward_page:
        start, end, zone = reward_window(item)
        rows = (flexible_reward(row, zone) for row in item['rows'])
    else:
        start, end, zone = export_window(item)
        if item['kind'] != EXPORTS[scope] or not re.fullmatch('[0-9a-f]{64}', item['file_digest']):
            raise ValueError('bind the authenticated download row and its original archive')
        if scope == 'earn_reward_export':
            if item.get('subtype') != '活期 - 奖励' or not item.get('all_assets'):
                raise ValueError('bind the original flexible rewards selection for all assets')
            scope, parse = 'earn_rewards', exported_reward
        elif scope == 'rwusd_redemptions':
            if item.get('subtype') != 'RWUSD - 赎回' or not item.get('all_assets'):
                raise ValueError('bind the original RWUSD redemption selection for all assets')
            parse = rwusd_redemption
        else:
            parse = conversion if scope in CONVERSIONS else statement if scope == 'account_activity' else execution
        rows = (parse(row, zone) for row in item['rows'])
    history = state.setdefault('finance', {}).setdefault(scope, {'records': {}, 'windows': []})
    records = history['records']
    if scope == 'recurring_orders':
        rows = sorted((r for r in rows if r is not None), key=encode)
    counts = Counter()
    for row in rows:
        if row is None:  # Pending and cancelled orders have no cash or inventory effect.
            continue
        original_date = utc(row.get('created', row['time']))
        if not utc(start) <= original_date <= utc(end) or utc(row['time']) > utc(item['as_of']):
            raise ValueError('financial record outside original observation or export window')
        if stock:
            key = row['order_id'] + '/' + str(row['sequence'])
        elif scope == 'account_activity' and row.get('reference'):
            key = fingerprint(encode([row['reference'], row['wallet'], row['asset'], row['operation']]))
        elif row.get('trade_id'):
            key = row['asset'] + '/' + row['unit'] + '/' + str(row['trade_id'])
        else:
            # Several native exports omit trade IDs. Preserve multiplicity within
            # each complete second and merge overlapping exports by occurrence.
            identity = [row['plan'], row['created'], row['from_asset'], row['to_asset']] if 'plan' in row else row
            digest = fingerprint(encode(identity))
            counts[digest] += 1
            key = digest + '/' + str(counts[digest])
        if key in records and records[key] != row:
            raise Conflict('conflicting financial record for the same original identity')
        records[key] = row
    history['windows'] = merge_windows(history['windows'], start, end)
    history['as_of'] = max(item['as_of'], history.get('as_of', item['as_of']), key=utc)
    if exported:
        archives = history.setdefault('archives', {})
        windows = archives.get(item['file_digest'], [])
        if windows and isinstance(windows[0], str):
            windows = [windows]
        if [start, end] not in windows:
            windows = sorted([*windows, [start, end]])
        archives[item['file_digest']] = windows


def matched_conversion_postings(rows, native):
    # Match signed original quantities in time order. Equal-sized recurring
    # orders may repeat close together, and a single statement leg is used once.
    posted = defaultdict(list)
    for key, row in rows.items():
        if row['operation'] == 'Binance Convert':
            posted[(row['asset'], Decimal(row['delta']))].append((utc(row['time']), key))
    matched = set()
    tolerance = timedelta(seconds=2)
    for leg, times in native.items():
        candidates = deque(sorted(times))
        for at, key in sorted(posted[leg]):
            while candidates and candidates[0] < at - tolerance:
                candidates.popleft()
            if candidates and candidates[0] <= at + tolerance:
                matched.add(key)
                candidates.popleft()
    return matched


def stock_conversion_postings(rows, conversions):
    """Match statement copies of the two wallet legs, never just their date range."""
    if not conversions:
        return set()
    postings = defaultdict(deque)
    times = {r['time'] for r in conversions}
    for key, row in rows.items():
        if row['time'] not in times:
            continue
        operation = row['operation'].casefold()
        if not ('代币兑换' in operation or (('convert' in operation or 'conversion' in operation)
                                         and ('stock' in operation or 'equity' in operation))):
            continue
        postings[(row['time'], row['asset'].removeprefix('EQ_'), Decimal(row['delta']))].append(key)
    matched = set()
    for r in conversions:
        for asset, qty in (('token', 'token_delta'), ('equity', 'share_delta')):
            same = postings.get((r['time'], r[asset], Decimal(r[qty])))
            if same:
                matched.add(same.popleft())
    return matched


def supplementary_rewards(finance):
    """Daily Earn accrual stays in Earn. Spot tier payouts can appear in both source statements."""
    payouts = Counter((utc(r['time']).date(), r['asset'], Decimal(r['delta']))
                      for r in finance.get('account_activity', {}).get('records', {}).values()
                      if r['operation'] == TIER_REWARD and r['wallet'] == 'Spot')
    for r in sorted(finance.get('earn_rewards', {}).get('records', {}).values(), key=lambda v: v['time']):
        key = (utc(r['time']).date(), r['asset'], Decimal(r['delta']))
        if r['operation'] == TIER_REWARD and payouts[key]:
            payouts[key] -= 1
        else:
            yield r


def settled_redemptions(finance):
    postings = defaultdict(list)
    for key, row in finance.get('account_activity', {}).get('records', {}).items():
        if row['operation'] == 'RWUSD - Redemption':
            postings[(row['asset'], Decimal(row['delta']))].append((key, row['time']))
    used = set()
    for order in finance.get('rwusd_redemptions', {}).get('records', {}).values():
        def matches(asset, amount, at):
            return [(k, t) for k, t in postings[asset, amount] if k not in used
                    and abs(utc(t) - utc(at)) <= timedelta(seconds=2)]

        debits = matches('RWUSD', -Decimal(order['gross']), order['time'])
        credits = matches('USDC', Decimal(order['received']), order['expected_arrival'])
        if len(debits) == len(credits) == 1 and utc(credits[0][1]) >= utc(debits[0][1]):
            used.update((debits[0][0], credits[0][0]))
            yield order, debits[0], credits[0]


def _match_purchase_charges(fills, postings):
    """Attach a group identity only to complete purchases with actual commission debits.

    A simultaneous group can have identical commissions and split fills. Match
    the multiset per order once, never allocate an ambiguous debit to a fill.
    """
    margin = timedelta(seconds=5)  # Same cash matching interval as stock_settlements.
    orders, charges = defaultdict(list), []
    for row in fills:
        if row['side'] == 'BUY':
            orders[row['order_id']].append(row)
    for key, p in postings.items():
        if p['operation'] == 'Equity Buy Fill - Commission Debit':
            charges.append((utc(p['time']), key, p))
    if not orders or not charges:
        return
    charges.sort()
    batches = []
    for start, end, rows in sorted(((min(utc(r['time']) for r in rows),
                                     max(utc(r['time']) for r in rows), rows)
                                    for rows in orders.values()), key=lambda g: g[0]):
        # Merge overlapping search windows, including incompatible orders.
        # A multi-period or partially reconciled batch is not a clean sample.
        if not batches or start - batches[-1][1] > margin * 2:
            batches.append([start, end, list(rows)])
        else:
            batches[-1][1] = max(end, batches[-1][1])
            batches[-1][2].extend(rows)
    i = 0
    for start, end, rows in batches:
        if (end - start > margin or len({r['unit'] for r in rows}) != 1
                or any(r['settlement_status'] != 'MATCHED_ACTUAL_CASH' or r['fee'] is None
                       or Decimal(r['fee']) < 0 for r in rows)):
            continue
        unit = rows[0]['unit']
        while i < len(charges) and charges[i][0] < start - margin:
            i += 1
        selected = []
        while i < len(charges) and charges[i][0] <= end + margin:
            selected.append(charges[i])
            i += 1
        if not selected or any(p['asset'] != unit or Decimal(p['delta']) >= 0 for _, _, p in selected):
            continue
        fees = defaultdict(Decimal)
        for row in rows:
            fees[row['order_id']] += Decimal(row['fee'])
        if Counter(fees.values()) != Counter(-Decimal(p['delta']) for _, _, p in selected):
            continue
        pairs = [ref for r in rows for ref in r['settlement_refs']]
        if (len(set(pairs)) != len(pairs) or
                any(Decimal(postings[b]['delta']) <= 0 or Decimal(postings[q]['delta']) >= 0
                    for b, q in (r['settlement_refs'] for r in rows))):
            continue
        receipt = {'digest': fingerprint(encode(sorted(pairs + [key for _, key, _ in selected]))),
                   'fills': len(rows), 'orders': len(fees),
                   'through': stamp(max(selected[-1][0], end, *(utc(r['settlement_at']) for r in rows)))}
        for row in rows:
            row['purchase_charges'] = receipt


def stock_settlements(finance):
    """Reconcile clipped execution displays with actual original settlement legs."""
    groups = defaultdict(list)
    for row in finance.get('stock_orders', {}).get('records', {}).values():
        groups[row['order_id']].append(row)
    postings = finance.get('account_activity', {}).get('records', {})
    used = set()
    results = []
    for rows in groups.values():
        fees = sum((Decimal(r['fee'] or '0') for r in rows), ZERO)
        matched = []
        for row in rows:
            buy = row['side'] == 'BUY'
            base_op = 'Equity Buy Fill - Credit Base' if buy else 'Equity Sell Fill - Debit Base'
            quote_op = 'Equity Buy Fill - Debit Quote' if buy else 'Equity Sell Fill - Credit Quote'
            base = [(k, p) for k, p in postings.items() if k not in used and p['operation'] == base_op
                    and p['asset'] == 'EQ_' + row['asset']
                    and abs((utc(p['time']) - utc(row['time'])).total_seconds()) <= 5
                    and abs(abs(Decimal(p['delta'])) - Decimal(row['quantity'])) < Decimal('0.00000001')]
            # Statement clips shares to eight decimals; execution prices can also
            # be clipped. This bound identifies candidates, never supplies cost.
            precision = Decimal(1).scaleb(Decimal(row['price']).as_tuple().exponent)
            tolerance = precision * Decimal(row['quantity']) + Decimal('0.01')
            gross = Decimal(row['amount'])
            quotes = [(k, p) for k, p in postings.items() if k not in used and len(base) == 1
                      and p['operation'] == quote_op and p['time'] == base[0][1]['time']
                      and gross - tolerance - (fees if not buy else ZERO) <= abs(Decimal(p['delta'])) <= gross + tolerance]
            if len(base) != 1 or len(quotes) != 1:
                matched = []
                break
            matched.append((row, base[0], quotes[0]))
        keys = [k for _, b, q in matched for k, _ in (b, q)]
        if len(matched) != len(rows) or len(set(keys)) != len(keys) or any(r['fee'] is None for r in rows):
            results.extend({**r, 'fee': None, 'settlement_status': 'UNMATCHED_ACTUAL_CASH'} for r in rows)
            continue
        used.update(keys)
        for row, base, quote in matched:
            results.append({**row, 'unit': quote[1]['asset'], 'amount': num(abs(Decimal(quote[1]['delta']))),
                            'fee': row['fee'] if row['side'] == 'BUY' else '0', 'fee_asset': quote[1]['asset'],
                            'settlement_status': 'MATCHED_ACTUAL_CASH', 'settlement_at': quote[1]['time'],
                            'settlement_refs': [base[0], quote[0]]})
    _match_purchase_charges(results, postings)
    return results


def movements(finance, *, stock_rows=None):
    """Return economic movements once. Corresponding statement legs are controls."""
    by_asset = defaultdict(list)
    equity = set()
    controls = defaultdict(lambda: ZERO)

    def add(asset, time, qty, amount=None, kind='TRADE'):
        if qty:
            by_asset[asset].append((time, qty, amount, kind))

    def fill(r, scope):
        at, a, u = r['time'], r['asset'], r['unit']
        q, v = Decimal(r['quantity']), Decimal(r['amount'])
        direction = 1 if r['side'] == 'BUY' else -1
        fee, f = r['fee'], r['fee_asset']
        charge = Decimal(fee) if fee is not None else ZERO
        net = q * direction - (charge if f == a else ZERO)
        cash = -v * direction - (charge if f == u else ZERO)
        basis = {u: -cash * direction}
        if f not in (a, u) and charge:
            basis[f] = charge * direction
            add(f, at, -charge, {f: charge})
        add(a, at, net, basis if fee is not None and not r.get('conversion') else None)
        if scope == 'stock_orders':
            equity.add(a)
            controls[('equity', at, a)] += q * direction
        else:
            add(u, at, cash, {u: abs(cash)})
            wallet = 'Spot' if scope == 'spot_trades' else 'Strategy'
            controls[(wallet, at, a)] += net
            controls[(wallet, at, u)] += cash
            if f not in (a, u):
                controls[(wallet, at, f)] -= charge

    for scope in ('spot_trades', 'bot_trades', 'stock_orders'):
        rows = (stock_settlements(finance) if stock_rows is None else stock_rows) if scope == 'stock_orders' else finance.get(scope, {}).get('records', {}).values()
        for r in rows:
            fill(r, scope)
    # A Convert statement can post the two legs a second apart, or post
    # two recurring purchases in the same second. Match original signed
    # amounts individually before grouping any remaining statement legs.
    conversion_legs = defaultdict(list)
    for scope in sorted(CONVERSIONS):
        for r in finance.get(scope, {}).get('records', {}).values():
            at = r['time']
            debit, credit = Decimal(r['spent']), Decimal(r['received'])
            src, dst = r['from_asset'], r['to_asset']
            add(src, at, -debit, {dst: credit}, 'Binance Convert')
            add(dst, at, credit, {src: debit}, 'Binance Convert')
            for asset, delta in ((src, -debit), (dst, credit)):
                conversion_legs[(asset, delta)].append(utc(at))
    counterpart = defaultdict(lambda: ZERO)
    exchanges = defaultdict(lambda: defaultdict(lambda: ZERO))
    rows = finance.get('account_activity', {}).get('records', {})
    # The activity export can omit a conversion even within its covered window.
    # Keep the verified pair and consume only individual matching statement legs.
    conversions = finance.get('stock_conversion', {}).get('records', {}).values()
    for event in conversions:
        at, asset = event['time'], event['equity']
        equity.add(asset)
        add(event['token'], at, Decimal(event['token_delta']), None, 'STOCK_CONVERSION')
        add(asset, at, Decimal(event['share_delta']), None, 'STOCK_CONVERSION')
    for reward in supplementary_rewards(finance):
        qty = Decimal(reward['delta'])
        add(reward['asset'], reward['time'], qty, {reward['asset']: qty}, reward['operation'])
    converted = matched_conversion_postings(rows, conversion_legs)
    converted.update(stock_conversion_postings(rows, conversions))
    for order, (debit_key, debit_at), (credit_key, credit_at) in settled_redemptions(finance):
        net = Decimal(order['received'])
        add('RWUSD', debit_at, -Decimal(order['gross']), {'USDC': net}, 'RWUSD - Redemption')
        add('USDC', credit_at, net, {'USDC': net}, 'RWUSD - Redemption')
        converted.update((debit_key, credit_key))
    ignored = {
        'Equity Order Fund Collection',
        'Equity Order Cancel - Unlock Quote',
        'Simple Earn Flexible Subscription',
        'Simple Earn Flexible Redemption',
        'Simple Earn Flexible - Futures Margin Swap',
        'Simple Earn Locked Subscription',
        'Simple Earn Locked Redemption',
        'Inter-Wallet Transfer',
    }
    for key, r in rows.items():
        if key in converted:
            continue
        at, name, a, wallet = r['time'], r['operation'], r['asset'], r['wallet']
        d = Decimal(r['delta'])
        if (
            name.startswith('Transfer Between ')
            or name in ignored
            or name in ('Transfer Funds to Spot', 'Transfer Funds to Funding Wallet')
            or not d
        ):
            continue
        if name in (
            'Transaction Buy',
            'Transaction Spend',
            'Transaction Revenue',
            'Transaction Sold',
            'Transaction Fee',
        ):
            counterpart[(wallet, at, a)] += d
        elif name in ('Equity Buy Fill - Credit Base', 'Equity Sell Fill - Debit Base'):
            instrument = a.removeprefix('EQ_')
            equity.add(instrument)
            counterpart[('equity', at, instrument)] += d
        elif name.startswith('Equity ') and 'Fill' in name and ('Quote' in name or 'Commission' in name):
            add(a, at, d, {a: abs(d)}, 'SETTLEMENT')
        elif name in (
            'Binance Convert',
            'Small Assets Exchange BNB',
            'BFUSD Subscription',
            'RWUSD - Subscription',
            'RWUSD - Redemption',
            'Multi-Asset Mode Auto Exchange',
        ):
            detail = r['note'] if name == 'Small Assets Exchange BNB' else ''
            # A Convert can move principal from Funding to Spot before execution.
            # These equal signed postings cancel at main-account level.
            group_wallet = '' if name == 'Binance Convert' else wallet
            exchanges[(at, group_wallet, name, detail)][a] += d
        elif name in CASH_RESULTS:
            add(a, at, d, {a: abs(d)}, name)
        elif name.startswith(('Copy Portfolio (UM) -', 'Copy Portfolio (Spot) -')):
            # Principal moves between the user's wallets and copy portfolio.
            continue
        else:
            add(a, at, d, None, name)
    # Funding books equity cash/stock legs seconds after execution and clips shares
    # to 8 places. Consume each side of the same instrument once across that posting.
    equity_keys = sorted(
        set(k for k in controls if k[0] == 'equity') | set(k for k in counterpart if k[0] == 'equity'),
        key=lambda k: (k[2], utc(k[1])),
    )
    clusters = []
    for k in equity_keys:
        if not clusters or k[2] != clusters[-1][0][2] or (utc(k[1]) - utc(clusters[-1][0][1])).total_seconds() > 5:
            clusters.append([])
        clusters[-1].append(k)
    for keys in clusters:
        for sign in (-1, 1):
            posted = [k for k in keys if counterpart.get(k, ZERO) * sign > 0]
            filled = [k for k in keys if controls.get(k, ZERO) * sign > 0]
            if not posted or not filled:
                continue
            difference = sum((counterpart[k] for k in posted), ZERO) - sum((controls[k] for k in filled), ZERO)
            if abs(difference) <= Decimal('0.00000001') * (len(posted) + len(filled)):
                for k in posted:
                    counterpart.pop(k)
                for k in filled:
                    controls.pop(k)
    for k, d in counterpart.items():
        residual = d - controls.get(k, ZERO)
        # Securities statement clips shares to eight decimal places per fill.
        if k[0] == 'equity' and abs(residual) <= Decimal('0.0000001'):
            continue
        if residual:
            add(k[2], k[1], residual, None, 'UNMATCHED_STATEMENT')
    for (at, _, kind, _note), legs in exchanges.items():
        outgoing = [(a, -q) for a, q in legs.items() if q < 0]
        incoming = [(a, q) for a, q in legs.items() if q > 0]
        if len(outgoing) == len(incoming) == 1:
            (a, spent), (b, received) = outgoing[0], incoming[0]
            add(a, at, -spent, {b: received}, kind)
            add(b, at, received, {a: spent}, kind)
        else:
            for a, d in legs.items():
                add(a, at, d, None, kind)
    return by_asset, equity


def finance_status(state):
    result = {}
    for scope, history in state.get('finance', {}).items():
        times = [record['time'] for record in history['records'].values()]
        result[scope] = {'records': len(times), 'windows': history['windows'], 'as_of': history['as_of'],
                         'first_event_at': min(times, default=None), 'last_event_at': max(times, default=None)}
    return result


def products(ledger):
    from .binance_spot import funding_equities
    rows = ledger.get('overview', {}).get('assets', {})
    result = dict.fromkeys(rows, 'SPOT')
    wallets = ledger.get('main_api', {}).get('wallets', {})
    equities = funding_equities(wallets)
    for name, wallet in wallets.get('rows', {}).items():
        for code in wallet.get('assets', {}):
            if name == 'Funding' and code in equities:
                result[equities[code]] = 'EQUITY'
            else:
                result.setdefault(code, 'SPOT')
    for key in ledger.get('main_api', {}).get('spot.account', {}).get('rows', {}):
        from .trading_accounts import SPOT_EARN_ASSETS
        result.setdefault(SPOT_EARN_ASSETS.get(key, key), 'SPOT')
    bots = ledger.get('trading_bots', {})
    for group in (bots.get('last_verified', {}), bots.get('assets', {})):
        result.update({a: 'SPOT' for a, r in group.items() if Decimal(r.get('quantity', '0')) > 0})
    for r in ledger.get('finance', {}).get('stock_orders', {}).get('records', {}).values():
        result[r['asset']] = 'EQUITY'
    for r in ledger.get('finance', {}).get('stock_conversion', {}).get('records', {}).values():
        result[r['equity']] = 'EQUITY'
    for r in ledger.get('finance', {}).get('account_activity', {}).get('records', {}).values():
        if r['asset'].startswith('EQ_'):
            result[r['asset'][3:]] = 'EQUITY'
    for scope, state in (('USD-M', ledger), ('COIN-M', ledger.get('coin_futures', {}))):
        for position in state.get('positions', {}).get('rows', {}).values():
            result[position['symbol']] = scope
    return result


def value_in_usd(components, at, rates):
    from .binance_prices import previous_hour

    total = ZERO
    for unit, q in components.items():
        if unit == 'USD':
            total += q
        else:
            fx = rates.get(unit + '/' + str(previous_hour(at)))
            if not fx:
                return None
            total += q * Decimal(fx['usd'])
    return total


def dollar_mark(asset, marks):
    row = marks.get(asset)
    if not row:
        return None
    if row['currency'] == 'USD':
        return Decimal(row['price']), row['as_of']
    fx = marks.get(row['currency'])
    if fx and fx['currency'] == 'USD':
        return Decimal(row['price']) * Decimal(fx['price']), min(row['as_of'], fx['as_of'], key=utc)


def inventory(terminal, events, start, end, rates, tolerance=Decimal('0.00000001')):
    # A closing balance identifies the opening quantity after undoing all covered
    # movements. Opening inventory and external deposits carry unknown acquisition cost.
    ordered = sorted(
        (e for e in events if utc(start) <= utc(e[0]) <= utc(end)), key=lambda e: (utc(e[0]), e[1] < 0)
    )
    opening = terminal - sum((q for _, q, _, _ in ordered), ZERO)
    if opening < -tolerance:
        return None
    balance = max(opening, ZERO)
    known = priced = cost = realized = ZERO
    native = defaultdict(Decimal)
    realized_native = defaultdict(Decimal)
    income = defaultdict(Decimal)
    realized_unknown = ZERO
    for at, q, terms, kind in ordered:
        if kind in CASH_RESULTS:
            income[kind] += q
        if q > 0:
            if terms is not None:
                known += q
                for u, n in terms.items():
                    native[u] += n
                usd = value_in_usd(terms, at, rates)
                if usd is not None:
                    priced += q
                    cost += usd
            balance += q
        else:
            if -q > balance + tolerance:
                return None
            if not balance:
                continue
            fraction = min(-q / balance, Decimal(1))
            if terms is not None:
                for u, n in terms.items():
                    realized_native[u] += n * known / balance
                for u, n in native.items():
                    realized_native[u] -= n * fraction
                proceeds = value_in_usd(terms, at, rates)
                if proceeds is not None:
                    realized += proceeds * priced / balance - cost * fraction
                    realized_unknown += (balance - priced) * fraction
                else:
                    realized_unknown += -q
            elif kind == 'TRADE' or kind == 'UNMATCHED_STATEMENT':
                realized_unknown += -q
            balance = max(ZERO, balance + q)
            known *= 1 - fraction
            priced *= 1 - fraction
            cost *= 1 - fraction
            for u in native:
                native[u] *= 1 - fraction
    return {
        'quantity_bridge': {'opening': num(max(opening, ZERO)), 'opening_basis': 'INFERRED_FROM_COVERED_MOVEMENTS',
                            'net_movements': num(sum((q for _, q, _, _ in ordered), ZERO)),
                            'closing': num(terminal), 'rounding_difference': num(min(opening, ZERO)),
                            'tolerance': num(tolerance)},
        'opening_unknown_quantity': num(max(opening, ZERO)),
        'known_quantity': num(min(terminal, known)),
        'unknown_quantity': num(max(ZERO, terminal - known)),
        'priced_cost_quantity': num(min(terminal, priced)),
        'open_cost': {u: num(v) for u, v in native.items() if v},
        'open_cost_usd': num(cost),
        'realized_known_usd': num(realized),
        'realized_known_native': {u: num(v) for u, v in realized_native.items() if v},
        'unpriced_disposals_quantity': num(realized_unknown),
        'income_by_operation': {k: num(v) for k, v in income.items() if v},
    }


def derivative_value(ledger, marks):
    rows = {}
    total = ZERO
    times = {}
    complete = True
    for scope, data in (('USD-M', ledger), ('COIN-M', ledger.get('coin_futures', {}))):
        pos = data.get('positions', {})
        complete &= bool(pos.get('complete'))
        times[scope] = pos.get('as_of')
        subsequent = data.get('subsequent_fills', {}).get('latest') or {}
        contracts = pos.get('rows', {})
        if subsequent and (not pos.get('as_of') or utc(subsequent['as_of']) > utc(pos['as_of'])):
            contracts = subsequent.get('rows', {})
            times[scope] = subsequent['as_of']
            complete &= not bool(subsequent.get('unresolved'))
        for key, p in contracts.items():
            name = p.get('symbol') or key.split(':')[0]
            sign = -1 if (p.get('leg') or key.rsplit(':', 1)[-1]) == 'SHORT' else 1
            mark = marks.get(name)
            if not mark or not p.get('entry_price') or not p.get('quantity'):
                complete = False
                rows[key] = {'quantity': p.get('quantity'), 'entry_price': p.get('entry_price'),
                             'gap': 'MISSING_ENTRY_OR_CONTRACT_MARK'}
                continue
            now, entry, qty = map(Decimal, (mark['price'], p['entry_price'], p['quantity']))
            if scope == 'COIN-M':
                spec = data.get('contract_specs', {}).get(name)
                if not spec or not entry or not now:
                    complete = False
                    rows[key] = {'quantity': p['quantity'], 'entry_price': p['entry_price'], 'price': mark['price'],
                                 'mark_as_of': mark['as_of'], 'gap': 'MISSING_CONTRACT_SPECIFICATION'}
                    continue
                pnl = sign * qty * Decimal(spec['face']) * (1 / entry - 1 / now)
                unit = spec['currency']
            else:
                pnl = sign * qty * (now - entry)
                unit = mark['currency']
            fx = dollar_mark(unit, marks)
            rows[key] = {
                'quantity': p['quantity'],
                'pnl': num(pnl),
                'currency': unit,
                'entry_price': p['entry_price'],
                'price': mark['price'],
                'mark_as_of': mark['as_of'],
            }
            if fx:
                rows[key]['pnl_usd'] = num(pnl * fx[0])
                total += pnl * fx[0]
            else:
                complete = False
    return {
        'known_usd': num(total) if rows and any('pnl_usd' in r for r in rows.values()) or complete else None,
        'complete': complete,
        'positions': rows,
        'position_as_of': times,
    }


def account_income(ledger, end):
    totals = {}
    contract = {}
    finance = ledger.get('finance', {})
    for r in chain(finance.get('account_activity', {}).get('records', {}).values(), supplementary_rewards(finance)):
        name = r['operation']
        if name not in CASH_RESULTS or utc(r['time']) > utc(end):
            continue
        d = Decimal(r['delta'])
        unit = r['asset']
        value = value_in_usd({unit: d}, r['time'], ledger.get('acquisition_fx', {}))
        buckets = [totals]
        if name in CONTRACT_RESULTS and r['wallet'] in ('USD-M Futures', 'COIN-M Futures'):
            buckets.append(contract)
        for bucket in buckets:
            item = bucket.setdefault(name, {'original': defaultdict(Decimal), 'unpriced_original': defaultdict(Decimal),
                                            'known_usd': ZERO, 'unpriced': 0,
                                            'first_at': r['time']})
            item['first_at'] = min(item['first_at'], r['time'])
            if name in ('BFUSD Daily Reward', 'RWUSD - Distribution') or name.startswith('Simple Earn '):
                # Do not date all past receipts at the latest account refresh.
                # The same earnings category can contain several assets.
                periods = item.setdefault('reward_observations', {})
                span = periods.setdefault(unit, {'first_at': r['time'], 'last_at': r['time'], 'days': set()})
                span['first_at'] = min(span['first_at'], r['time'], key=utc)
                span['last_at'] = max(span['last_at'], r['time'], key=utc)
                span['days'].add(utc(r['time']).date())
            item['original'][unit] += d
            if value is None:
                item['unpriced'] += 1
                item['unpriced_original'][unit] += d
            else:
                item['known_usd'] += value

    def amounts(bucket):
        return {name: {'original': {a: num(n) for a, n in v['original'].items()},
                       'unpriced_original': {a: num(n) for a, n in v['unpriced_original'].items()},
                       'known_usd': num(v['known_usd']), 'unpriced': v['unpriced'], 'first_at': v['first_at'],
                       **({'reward_observations': {unit: {'first_at': period['first_at'], 'last_at': period['last_at'],
                                                        'observed_utc_days': len(period['days'])}
                                                  for unit, period in v['reward_observations'].items()}}
                          if v.get('reward_observations') else {})}
                for name, v in bucket.items()}
    return amounts(totals), amounts(contract)


def _closed_redemption_cash(ledger, end):
    """Compare a completed RWUSD position with cash on the actual posting dates.

    Use only a complete run from subscription through zero units. Net credits
    already include distributions and fees. A missing FX observation, transfer
    or unmatched posting invalidates this comparison, not the individual fees.
    """
    finance = ledger.get('finance', {})
    activity = finance.get('account_activity', {})
    rows = activity.get('records', {})
    limit = utc(end)
    subscriptions = defaultdict(list)
    proceeds = {}
    bonuses = []
    units = []
    for key, r in rows.items():
        if r['operation'] == 'RWUSD - Boost Reward Distribution' and r['asset'] != 'RWUSD':
            bonuses.append(r)
            continue
        if r['asset'] != 'RWUSD' and r['operation'] not in ('RWUSD - Subscription', 'RWUSD - Redemption'):
            continue
        when = utc(r['time'])
        if when > limit:
            continue
        if r['asset'] == 'RWUSD':
            units.append((when, key))
        elif r['operation'] == 'RWUSD - Redemption':
            proceeds[key] = when
        else:
            subscriptions[when].append(r)
    if not units:
        return
    units.sort()
    redeemed = {debit: (order, credit) for order, (debit, _), (credit, at) in settled_redemptions(finance)
                if utc(at) <= limit}
    # The statement must cover the product's inception, including possible
    # inbound transfers before the first visible subscription.
    from .binance_prices import RWUSD_LAUNCH
    through = next((utc(b) for a, b in activity.get('windows', ()) if utc(a).timestamp() <= RWUSD_LAUNCH
                    and utc(b) >= units[0][0]), None)
    if not through:
        return
    balance = paid = rewards = received = fees = ZERO
    flows, credits, completed = [], set(), None
    used = set()
    for when, key in units:
        r = rows[key]
        op = r['operation']
        delta = Decimal(r['delta'])
        if when > through or r['wallet'] != 'Spot':
            break
        if op == 'RWUSD - Subscription':
            pair = subscriptions.get(when, [])
            if (when in used or len(pair) != 1 or pair[0]['asset'] != 'USDT' or pair[0]['wallet'] != 'Spot'
                    or delta <= 0 or Decimal(pair[0]['delta']) != -delta):
                break
            used.add(when)
            paid += delta
            flows.append((when, 'USDT', -delta))
        elif op == 'RWUSD - Distribution' and balance > 0 and delta > 0:
            rewards += delta
        elif op == 'RWUSD - Redemption' and key in redeemed:
            order, credit = redeemed[key]
            c = rows[credit]
            amount, fee = Decimal(c['delta']), Decimal(order['fee'])
            if (credit in credits or c['wallet'] != 'Spot' or utc(c['time']) > through or
                    amount <= 0 or fee < 0 or -delta != amount + fee or -delta > balance):
                break
            credits.add(credit)
            received += amount
            fees += fee
            flows.append((utc(c['time']), 'USDC', amount))
        else:
            break
        balance += delta
        if not balance:
            completed = (len(flows), paid, rewards, received, fees, len(used), len(credits))
    if not completed:
        return
    n, paid, rewards, received, fees, count, exits = completed
    flows = sorted(flows[:n])
    start, last = flows[0][0], flows[-1][0]
    if (paid + rewards != received + fees or last <= start or
            any(t <= last and t not in used for t in subscriptions) or
            any(t <= last and k not in credits for k, t in proceeds.items())):
        return
    # Compare growing each signed USD cash flow to the same last receipt at
    # one flat simple ACT/365 rate. No reinvestment assumption for rewards.
    spent = collected = dollar_seconds = ZERO
    for t, unit, amount in flows:
        value = value_in_usd({unit: amount}, t, ledger.get('acquisition_fx', {}))
        if value is None or value * amount <= 0:
            return
        if amount < 0:
            spent -= value
        else:
            collected += value
        dollar_seconds -= value * Decimal(str((last - t).total_seconds()))
    if dollar_seconds <= 0:
        return
    gain = collected - spent
    # Keep additional tokens out of cash receipts even if they have a USD
    # mark. They are also in account_income and must not be booked twice.
    other = defaultdict(Decimal)
    marked, missing = ZERO, 0
    for row in bonuses:
        if row['wallet'] == 'Spot' and start <= utc(row['time']) <= last:
            delta = Decimal(row['delta'])
            other[row['asset']] += delta
            value = value_in_usd({row['asset']: delta}, row['time'], ledger.get('acquisition_fx', {}))
            if value is None:
                missing += 1
            else:
                marked += value
    return {'first_payment': stamp(start), 'last_credit': stamp(last),
            **({'separate_rewards': {'original': {u: num(q) for u, q in other.items()},
                                      'known_usd': num(marked), 'unpriced': missing}} if other else {}),
            'subscriptions': count, 'redemptions': exits, 'paid_usdt': num(paid),
            'distributed_rwusd': num(rewards), 'credited_usdc': num(received), 'fee_included_usdc': num(fees),
            'paid_usd': num(spent), 'credited_usd': num(collected), 'difference_usd': num(gain),
            'cash_indifference_simple_act365_pct': num(round(gain * 36500 * 86400 / dollar_seconds, 6)),
            **({'haircut_erasing_gain_pct': num(round(100 * gain / collected, 6))} if gain > 0 else {})}


def trading_fees(ledger, end, contract):
    """Disclose recorded charges separately; inventory and derivatives already include them."""
    native = defaultdict(Decimal)
    usd = ZERO
    missing = 0
    redeemed = []
    redemption_fees = ZERO
    for scope in ('spot_trades', 'bot_trades', 'stock_orders'):
        for fill in ledger.get('finance', {}).get(scope, {}).get('records', {}).values():
            if utc(fill['time']) > utc(end):
                continue
            if fill['fee'] is None:
                missing += 1
                continue
            amount = Decimal(fill['fee'])
            if amount:
                unit = fill['fee_asset']
                native[unit] += amount
                terms = ({fill['unit']: amount * Decimal(fill['price'])}
                         if unit == fill['asset'] else {unit: amount})
                value = value_in_usd(terms, fill['time'], ledger.get('acquisition_fx', {}))
                if value is None:
                    missing += 1
                else:
                    usd += value
    for order, (_, debit), (_, at) in settled_redemptions(ledger.get('finance', {})):
        fee = Decimal(order['fee'])
        if utc(at) > utc(end):
            continue
        # Actual paired cash entries only. The observed fee is not a
        # current quote and the time between postings is not a promise.
        redeemed.append((at, Decimal(order['gross']), fee, int((utc(at) - utc(debit)).total_seconds())))
        if fee:
            redemption_fees += fee
            native['USDC'] += fee
            value = value_in_usd({'USDC': fee}, at, ledger.get('acquisition_fx', {}))
            if value is None:
                missing += 1
            else:
                usd += value
    if redeemed:
        dates, gross, _, times = zip(*redeemed)
        rates = [100 * fee / units for _, units, fee, _ in redeemed]
        history = {'count': len(redeemed), 'fee_usdc': num(redemption_fees),
                   'first_credit': min(dates, key=utc), 'last_credit': max(dates, key=utc),
                   'gross_range': [num(min(gross)), num(max(gross))],
                   'fee_pct_range': [num(min(rates)), num(max(rates))],
                   'posting_seconds': [min(times), max(times)]}
        closed = _closed_redemption_cash(ledger, end)
        if closed:
            history['closed_cash'] = closed
    futures = contract.get('Fee', {})
    for unit, amount in futures.get('original', {}).items():
        native[unit] -= Decimal(amount)
    return {'original': {u: num(q) for u, q in native.items()}, 'known_usd': num(usd - Decimal(futures.get('known_usd', '0'))),
            'unpriced_or_missing': missing + futures.get('unpriced', 0),
            **({'rwusd_redemptions': history} if redeemed else {})}


def history_coverage(finance, asset, equity, end):
    """Prove coverage per asset; statement controls may close an inactive tail."""
    activity = finance.get('account_activity', {})
    statement = next((w for w in reversed(activity.get('windows', ()))
                      if utc(w[0]) <= utc(end) <= utc(w[1])), None)
    rows = list(activity.get('records', {}).values())
    scopes = ['account_activity', 'stock_orders' if asset in equity else 'spot_trades']
    if asset not in equity and (any(asset in (r['asset'], r['unit'], r.get('fee_asset'))
                                   for r in finance.get('bot_trades', {}).get('records', {}).values())
                               or any(r['asset'] == asset and r['wallet'] == 'Strategy' for r in rows)):
        scopes.append('bot_trades')
    coverage, missing = {}, {}
    for scope in scopes:
        windows = finance.get(scope, {}).get('windows', ())
        direct = next((w for w in reversed(windows) if utc(w[0]) <= utc(end) <= utc(w[1])), None)
        if direct:
            coverage[scope] = {'start': direct[0], 'through': end, 'basis': 'EXPORTED_WINDOW'}
            continue
        previous = max((w for w in windows if utc(w[1]) < utc(end)), default=None, key=lambda w: utc(w[1]))
        if scope != 'account_activity' and previous and statement and utc(statement[0]) <= utc(previous[1]):
            def relevant(row):
                if not utc(previous[1]) < utc(row['time']) <= utc(end):
                    return False
                if scope == 'stock_orders':
                    return row['asset'].removeprefix('EQ_') == asset and row['operation'].startswith('Equity ')
                wallet = 'Strategy' if scope == 'bot_trades' else 'Spot'
                return row['asset'] == asset and row['wallet'] == wallet and row['operation'].startswith('Transaction ')
            if not any(relevant(r) for r in rows):
                coverage[scope] = {'start': previous[0], 'through': end,
                                   'basis': 'EXPORTED_WINDOW_AND_STATEMENT_NO_TRADES',
                                   'export_through': previous[1], 'statement_window': statement}
                continue
        missing[scope] = previous[1] if previous else None
    return coverage, missing


def cost_reconciliation(row, entry):
    """Compare observed bases without replacing actual executions by a UI estimate."""
    reported = row.get('cost_price_usd')
    if reported is None:
        return None
    local = entry.get('average_entry_price_usd')
    comparable = (local is not None and not entry.get('gap') and
                  entry.get('priced_cost_quantity') == entry.get('quantity'))
    result = {'exchange_average_usd': reported, 'exchange_as_of': row.get('metrics_as_of', row.get('as_of')),
              'quantity': entry.get('quantity'), 'local_average_usd': local,
              'local_method': 'MOVING_WEIGHTED_AVERAGE_ACTUAL_EXECUTIONS',
              'exchange_method': 'WALLET_DISPLAY_REFERENCE', 'status': 'INCOMPLETE_LOCAL_BASIS'}
    if comparable:
        difference = Decimal(local) - Decimal(reported)
        tolerance = Decimal(row['cost_price_quantum_usd']) / 2 if row.get('cost_price_quantum_usd') else None
        result.update(difference_usd=num(difference), display_tolerance_usd=num(tolerance) if tolerance is not None else None,
                      status=('DISPLAY_PRECISION_UNRECORDED' if tolerance is None else
                              'WITHIN_DISPLAY_PRECISION' if abs(difference) <= tolerance else 'REQUIRES_EXPLANATION'))
        native = entry.get('open_cost') or {}
        if native and native.keys() <= {'USD', 'USDC', 'USDT'} and Decimal(entry['quantity']):
            nominal = sum(map(Decimal, native.values()), ZERO) / Decimal(entry['quantity'])
            result['difference_components'] = {
                'nominal_stablecoin_average': num(nominal),
                'acquisition_fx_effect_usd': num(Decimal(local) - nominal),
                'nominal_basis_vs_exchange_usd': num(nominal - Decimal(reported)),
                'basis': 'DIAGNOSTIC_1_TO_1_REFERENCE_NOT_AN_EXCHANGE_METHOD_CLAIM'}
    result['basis_details'] = {k: entry.get(k) for k in
        ('quantity_as_of', 'cost_through', 'known_quantity', 'unknown_quantity', 'open_cost', 'priced_cost_quantity', 'gap')}
    result['explanation'] = ('未知取得成本份额或历史覆盖缺口尚未解决，已核份额均价不能与全量网页均价直接比较。' if not comparable else
        '本地按净成交数量、实际费用及取得时汇率核算；网页均价的调整记录未提供，超出显示精度的差额待核，未覆盖原始成本。')
    result['review_dimensions'] = ['QUANTITY_AND_SCOPE', 'FEES', 'ACQUISITION_FX', 'EXTERNAL_OR_OPENING_BASIS',
                                   'EXCHANGE_DISPLAY_METHOD_OR_MANUAL_RESET']
    return result


def _last_purchase(asset, events, end, rates):
    """An observed purchase is a price comparison, never proof of the remaining lot."""
    latest = None
    quantity = cost = ZERO
    cutoff = utc(end)
    for at, q, terms, kind in events:
        if (kind not in ('TRADE', 'Binance Convert') or q <= 0 or utc(at) > cutoff
                or (latest and utc(at) < utc(latest)) or (terms and asset in terms)):
            continue
        if latest != at:
            latest, quantity, cost = at, ZERO, ZERO
        quantity += q
        usd = value_in_usd(terms, at, rates) if terms else None
        cost = cost + usd if cost is not None and usd is not None else None
    if latest and cost is not None and cost > 0:
        return {'at': latest, 'quantity': num(quantity), 'cost_usd': num(cost),
                'unit_cost_usd': num(cost / quantity)}


def _balance_check(events, at, qty, quantum, previous):
    anchor = previous.get('balance_reconciliation', {})
    if anchor.get('status') != 'UNRECONCILED':
        anchor = {}
    opening_at = anchor.get('opening_at') or previous.get('quantity_as_of')
    opening_qty = anchor.get('opening_quantity') or previous.get('quantity') or previous.get('last_verified_quantity')
    if not opening_at or opening_qty is None or utc(opening_at) >= utc(at):
        return None
    delta = sum((ev[1] for ev in events if utc(opening_at) < utc(ev[0]) <= utc(at)), ZERO)
    residual = qty - Decimal(opening_qty) - delta
    opening_quantum = anchor.get('opening_quantum') or previous.get('quantity_quantum')
    precision = (Decimal(quantum or '0') + Decimal(opening_quantum or '0')) / 2
    return {'opening_at': opening_at, 'opening_quantity': opening_qty, 'opening_quantum': opening_quantum,
            'recorded_movement': num(delta), 'closing_at': at, 'closing_quantity': num(qty),
            'unexplained_quantity': num(residual), 'display_tolerance': num(precision),
            'status': 'UNRECONCILED' if abs(residual) > precision else 'MATCHED_DISPLAY_PRECISION'}


def _late_basis(previous, finance, asset, equity, events, rates):
    """A later history export can cover a prior observed holding but not the newer wallet."""
    at = previous.get('quantity_as_of')
    if (not at or not previous.get('gap') or not Decimal(previous.get('quantity') or '0')
            or previous.get('quality', {}).get('quantity', {}).get('status') != 'OBSERVED'):
        return None
    coverage, missing = history_coverage(finance, asset, equity, at)
    if missing:
        return None
    qty = Decimal(previous['quantity'])
    quantum = previous.get('quantity_quantum') or '0'
    anchor = previous.get('balance_reconciliation')
    if anchor:
        check = _balance_check(events, at, qty, quantum, {'quantity_as_of': anchor['opening_at'],
            'quantity': anchor['opening_quantity'], 'quantity_quantum': anchor.get('opening_quantum')})
        if not check or check['status'] != 'MATCHED_DISPLAY_PRECISION':
            return None
    start = max((w['start'] for w in coverage.values()), key=utc)
    book = inventory(qty, events, start, at, rates, Decimal(quantum) / 2)
    if not book or not Decimal(book['priced_cost_quantity']):
        return None
    result = {k: book[k] for k in ('known_quantity', 'unknown_quantity', 'priced_cost_quantity',
                                    'open_cost', 'open_cost_usd')}
    result.update(quantity=previous['quantity'], quantity_as_of=at, cost_through=at)
    if previous.get('price_usd') and previous.get('mark_as_of'):
        result['mark_as_of'] = previous['mark_as_of']
        result['known_unrealized_usd'] = num(Decimal(book['priced_cost_quantity']) *
                                             Decimal(previous['price_usd']) - Decimal(book['open_cost_usd']))
    return result


def _matched_sales(finance, disputed):
    """Historical fills with unique asset, proceeds and applicable fee postings.

    The exports can omit both order and trade identifiers. Never apportion
    an ambiguous statement row between products, venues or identical fills.
    Nothing here changes inventory, booked fees or today's sale capacity.
    """
    statement = finance.get('account_activity', {})
    if not statement.get('as_of'):
        return {}
    actual = Counter((r['wallet'], r['time'], r['asset'], r['operation'], Decimal(r['delta']))
                     for r in statement.get('records', {}).values() if r['wallet'] in ('Spot', 'Strategy')
                     and r['operation'] in ('Transaction Sold', 'Transaction Revenue', 'Transaction Fee'))
    expected, candidates = Counter(), []
    for kind, wallet in (('spot_trades', 'Spot'), ('bot_trades', 'Strategy')):
        export = finance.get(kind, {})
        if not export.get('as_of'):
            continue
        cutoff = min(utc(export['as_of']), utc(statement['as_of']))
        for row in export.get('records', {}).values():
            at, asset, unit = row['time'], row['asset'], row['unit']
            qty, gross = Decimal(row['quantity']), Decimal(row['amount'])
            fee = Decimal(row['fee']) if row.get('fee') is not None else None
            side = row['side']
            legs = []
            if fee:
                legs.append((wallet, at, row['fee_asset'], 'Transaction Fee', -fee))
            if side == 'SELL':
                legs.extend([(wallet, at, asset, 'Transaction Sold', -qty),
                             (wallet, at, unit, 'Transaction Revenue', gross)])
            expected.update(legs)
            if (side == 'SELL' and not {asset, unit, row.get('fee_asset')} & disputed
                    and unit in ('USDC', 'USDT') and asset != unit and qty > 0 and gross > 0
                    and utc(at) <= cutoff and fee is not None and fee >= 0
                    and (not fee or (row['fee_asset'] == unit and gross > fee))):
                candidates.append((asset, wallet, at, unit, legs, gross, fee))
    result = defaultdict(list)
    for asset, wallet, at, unit, legs, gross, fee in candidates:
        if all(expected[k] == actual[k] == 1 for k in legs):
            result[asset].append((at, wallet, unit, gross - fee, fee))
    return result


def _exit_receipts(rows, end):
    seen = {}
    for at, wallet, unit, net, fee in rows:
        if utc(at) > utc(end):
            continue
        item = seen.setdefault((wallet, unit), {'wallet': wallet, 'unit': unit, 'matched_fills': 0,
                                                 'proceeds': ZERO, 'fees': ZERO, 'last': at, 'first': at})
        item['matched_fills'] += 1
        item['first'] = min(item['first'], at, key=utc)
        item['last'] = max(item['last'], at, key=utc)
        item['proceeds'] += net
        item['fees'] += fee
    return [{**v, 'proceeds': num(v['proceeds']), 'fees': num(v['fees'])} for _, v in sorted(seen.items())]


def account(ledger, marks, connector=None, spot=None, prior=None, *, bot_holdings=None):
    from .binance_ledger import portfolio_holding

    from .binance_spot import finance as joined_finance
    finance, disputed_trades = joined_finance(ledger)
    settlements = stock_settlements(finance)
    exits = _matched_sales(finance, set(disputed_trades))
    moves, equity = movements(finance, stock_rows=settlements)
    overview = ledger.get('overview', {})
    assets = overview.get('assets', {})
    subjects = set(assets) | set(moves)
    verified = (spot or {}).get('verified_wallets', {})
    subjects.update(verified)
    subjects.update(bot_holdings or {})
    if connector:
        subjects.update(connector)
    result = {}
    realized = unrealized = ZERO
    priced_any = False
    for a in sorted(subjects):
        row = assets.get(a)
        tracked = (bot_holdings or {}).get(a)
        if tracked:
            if tracked['quantity'] is None:
                result[a] = {k: tracked[k] for k in ('quantity', 'last_verified_quantity', 'last_verified_bot',
                                                     'current_components', 'gap')
                             if k in tracked}
                result[a].update(known_quantity='0', unknown_quantity=None, quantity_as_of=tracked.get('as_of'))
                previous = (prior or {}).get('positions', {}).get(a, {})
                anchor = previous.get('balance_reconciliation') or {}
                if anchor.get('status') == 'UNRECONCILED':
                    result[a]['balance_reconciliation'] = anchor
                if row and row['as_of'] == result[a]['quantity_as_of']:
                    result[a]['quantity_quantum'] = row.get('quantity_quantum')
                mark = dollar_mark(a, marks)
                if mark:
                    result[a].update(price_usd=num(mark[0]), mark_as_of=mark[1], mark_source=marks[a]['source'])
                continue
            qty, end = Decimal(tracked['quantity']), tracked['as_of']
            # A newer signed quantity has no new displayed cost price. Keep the web observation unmodified.
            row = {'quantity_quantum': '0'}
        elif a in verified and (not row or utc(verified[a]['as_of']) >= utc(row['as_of'])):
            qty, end = Decimal(verified[a]['quantity']), verified[a]['as_of']
            # The Funding wallet displays rounded shares. Never use the stock
            # order step or an integer/trailing-zero balance as its precision.
            funding = verified[a]['wallets'].get('资金账户', {})
            scale = qty.as_tuple().exponent
            quantum = (str(Decimal(1).scaleb(scale)) if scale <= -8 and funding.get('wallet_asset') == 'EQ_' + a
                       else '0')
            row = {**(row if row and Decimal(row['quantity']) == qty else {}), 'quantity_quantum': quantum}
        elif row:
            qty = Decimal(row['quantity'])
            end = row['as_of']
            if spot and spot.get('view') and utc(spot['as_of']) > utc(end):
                current = portfolio_holding(a, row, spot)
                if current['quantity_changed_since_valuation'] or current.get('gap') == 'WALLET_BALANCE_MISSING':
                    if current['quantity_basis'] not in ('UPDATED_SPOT_COMPONENT', 'VERIFIED_WALLETS'):
                        result[a] = {
                            'quantity': None,
                            'last_verified_quantity': current['last_verified_quantity'],
                            'quantity_as_of': current['as_of'],
                            'quantity_quantum': row.get('quantity_quantum') if current['as_of'] == end else None,
                            'known_quantity': '0',
                            'unknown_quantity': None,
                            'gap': current.get('gap') or 'WALLET_CHANGE_REQUIRES_RECONCILIATION',
                            'current_components': current['current_components'],
                            'component_change': current['component_change'],
                        }
                        mark = dollar_mark(a, marks)
                        if mark:
                            result[a].update(price_usd=num(mark[0]), mark_as_of=mark[1], mark_source=marks[a]['source'])
                        continue
                    qty = Decimal(current['quantity'])
                    end = current['as_of']
        elif (connector or {}).get(a, {}).get('status') == 'NONZERO':
            q = connector[a].get('quantity')
            result[a] = {
                'quantity': q,
                'known_quantity': '0',
                'unknown_quantity': q,
                'gap': 'ONLY_SPOT_WALLET_OBSERVED',
            }
            continue
        elif overview.get('complete') and overview.get('unfiltered'):
            qty = ZERO
            end = overview['as_of']
        else:
            result[a] = {'known_quantity': '0', 'unknown_quantity': None, 'gap': 'NO_ACCOUNT_BALANCE_AT_CUTOFF'}
            continue
        covered, missing = history_coverage(finance, a, equity, end)
        start = max((w['start'] for w in covered.values()), default=end, key=utc)
        entry = {'quantity': num(qty), 'quantity_as_of': end, 'history_coverage': covered,
                 'quantity_quantum': (row or {}).get('quantity_quantum')}
        previous = (prior or {}).get('positions', {}).get(a, {})
        precision = entry['quantity_quantum']
        if (a in verified and verified[a]['as_of'] == end and precision == previous.get('quantity_quantum')
                and verified[a]['wallets'].get('资金账户', {}).get('wallet_asset') == 'EQ_' + a):
            # A full tick between two readings at the same precision is a change.
            precision = '0'
        check = _balance_check(moves.get(a, ()), end, qty, precision, previous)
        movement_gap = a in disputed_trades or check is not None and check['status'] == 'UNRECONCILED'
        if check:
            entry['balance_reconciliation'] = check
        if qty > 0:
            purchase = _last_purchase(a, moves.get(a, ()), end, ledger.get('acquisition_fx', {}))
            if purchase:
                entry['last_observed_purchase'] = purchase
        if a in equity:
            entry['settlements'] = [{k: r[k] for k in
                ('order_id', 'sequence', 'time', 'quantity', 'unit', 'amount', 'fee', 'settlement_status', 'settlement_at', 'settlement_refs', 'purchase_charges') if k in r}
                for r in settlements if r['asset'] == a and utc(r['time']) <= utc(end)]
        book = (
            inventory(qty, moves.get(a, ()), start, end, ledger.get('acquisition_fx', {}),
                      Decimal((row or {}).get('quantity_quantum', '0')) / 2)
            if not missing and not movement_gap
            else None
        )
        if book is None:
            entry.update(
                known_quantity='0',
                unknown_quantity=num(qty),
                gap='UNRECONCILED_BALANCE_MOVEMENT' if movement_gap else 'MISSING_HISTORY_WINDOW' if missing else 'QUANTITY_MISMATCH',
            )
            if missing:
                entry['missing_history'] = missing
        else:
            entry.update(book, start=start, cost_through=end)
            priced = Decimal(book['priced_cost_quantity'])
            if priced:
                entry['average_entry_price_usd'] = num(Decimal(book['open_cost_usd']) / priced)
            if len(book['open_cost']) == 1 and Decimal(book['known_quantity']):
                unit, amount = next(iter(book['open_cost'].items()))
                entry['average_entry_cost_native'] = {
                    'currency': unit,
                    'price': num(Decimal(amount) / Decimal(book['known_quantity'])),
                }
            realized += Decimal(book['realized_known_usd'])
        m = dollar_mark(a, marks)
        if m:
            price, at = m
            entry.update(price_usd=num(price), mark_as_of=at, mark_source=marks[a]['source'])
            if book and Decimal(book['priced_cost_quantity']):
                diff = Decimal(book['priced_cost_quantity']) * price - Decimal(book['open_cost_usd'])
                entry['known_unrealized_usd'] = num(diff)
                unrealized += diff
                priced_any = True
        elif book and Decimal(book['priced_cost_quantity']):
            quote = marks.get(a)
            if quote:
                entry.update(native_price=quote['price'], native_price_currency=quote['currency'],
                             native_mark_as_of=quote['as_of'])
            entry['missing_valuation_pair'] = (quote['currency'] if quote else a) + '/USD'
        if row and not tracked:
            reconciliation = cost_reconciliation(row, entry)
            if reconciliation:
                entry['reconciliation'] = reconciliation
        entry['quality'] = {
            'quantity': {'status': 'OBSERVED', 'as_of': end},
            'cost': {'status': 'UNKNOWN' if not book else 'COMPLETE' if
                     book['priced_cost_quantity'] == num(qty) else 'PARTIAL',
                     'as_of': entry.get('cost_through'), 'gaps': entry.get('missing_history', {}), 'gap': entry.get('gap')},
            'valuation': {'status': 'OBSERVED' if m else 'UNKNOWN', 'as_of': entry.get('mark_as_of')},
        }
        result[a] = entry
    # A later wallet observation cannot establish the cost of trades in an uncovered interval.
    # Keep the independently reconciled lot and its original clocks available for comparison.
    prior = prior or {}
    previous_rows = prior.get('positions', {})
    historical = False
    for asset, entry in result.items():
        # A missing current quantity does not erase a separately matched
        # past sale. Rebuild solely from this ledger, never from prior cost
        # or inventory, and require the original per-asset cutoff.
        if asset in exits and entry.get('quantity_as_of'):
            verified_sales = _exit_receipts(exits[asset], entry['quantity_as_of'])
            if verified_sales:
                entry['matched_sales'] = verified_sales
        entry.setdefault('quality', {
            'quantity': {'status': 'UNKNOWN' if entry.get('quantity') is None else 'PARTIAL_SCOPE', 'as_of': entry.get('quantity_as_of')},
            'cost': {'status': 'UNKNOWN', 'as_of': None, 'gap': entry.get('gap')},
            'valuation': {'status': 'OBSERVED' if entry.get('price_usd') is not None else 'UNKNOWN',
                          'as_of': entry.get('mark_as_of')}})
        if not entry.get('gap') or entry.get('quantity') == '0':
            continue
        old = previous_rows.get(asset, {})
        previous_cost = old.get('last_reconciled_basis')
        if Decimal(old.get('priced_cost_quantity') or '0') > 0:
            previous_cost = {k: old[k] for k in ('quantity', 'quantity_as_of', 'known_quantity', 'unknown_quantity',
                              'priced_cost_quantity', 'open_cost', 'open_cost_usd', 'cost_through',
                              'known_unrealized_usd', 'mark_as_of') if k in old}
        elif (old.get('quantity_as_of') and entry.get('quantity_as_of')
              and utc(old['quantity_as_of']) < utc(entry['quantity_as_of'])
              and (not (previous_cost or {}).get('cost_through')
                   or utc(old['quantity_as_of']) > utc(previous_cost['cost_through']))):
            previous_cost = _late_basis(old, finance, asset, equity, moves.get(asset, ()),
                                        ledger.get('acquisition_fx', {})) or previous_cost
        if previous_cost:
            entry['last_reconciled_basis'] = previous_cost
            historical = True
    previous_valuation = None
    if historical:
        previous_valuation = prior.get('last_reconciled_valuation')
        if prior.get('known_unrealized_usd') is not None:
            previous_valuation = {k: prior[k] for k in ('as_of', 'status', 'known_unrealized_usd', 'known_realized_usd')
                                  if k in prior}
            prior_times = [r['mark_as_of'] for r in previous_rows.values()
                           if r.get('known_unrealized_usd') is not None and r.get('mark_as_of')]
            if prior_times:
                previous_valuation['latest_mark_at'] = max(prior_times, key=utc)
    full = bool(
        overview.get('unfiltered')
        and overview.get('complete')
        and result
        and all(
            v.get('quantity') is not None
            and (
                not Decimal(v['quantity'])
                or (
                    not v.get('gap')
                    and Decimal(v['priced_cost_quantity']) == Decimal(v['quantity'])
                    and 'price_usd' in v
                )
            )
            for v in result.values()
        )
    )
    derivatives = derivative_value(ledger, marks)
    if derivatives['known_usd'] is not None:
        unrealized += Decimal(derivatives['known_usd'])
    full = full and derivatives['complete']
    income, contract = account_income(ledger, overview['as_of']) if overview.get('as_of') else ({}, {})
    realized_observed = any('realized_known_usd' in v for v in result.values())
    # The funding statement books derivative settlements in the margin currency.
    # The change in the currency's own acquisition value is a separate disposal.
    contract_net = sum((Decimal(item['known_usd']) for item in contract.values()), ZERO)
    rebates = income.get('Strategy Trading Fee Rebate', {})
    realized_total = realized + contract_net + Decimal(rebates.get('known_usd', '0'))
    return {
        'method': 'MOVING_WEIGHTED_AVERAGE',
        'accounting_version': 2,
        'as_of': overview.get('as_of'),
        'fees': trading_fees(ledger, overview['as_of'], contract) if overview.get('as_of') and finance else None,
        'derivatives': derivatives,
        'booked_cash_results': income,
        'flexible_reward_windows': finance.get('earn_rewards', {}).get('windows', []),
        'status': 'COMPLETE' if full else 'PARTIAL' if priced_any else 'UNKNOWN',
        'positions': result,
        **({'last_reconciled_valuation': previous_valuation} if previous_valuation else {}),
        'known_unrealized_usd': num(unrealized) if priced_any or full else None,
        'known_realized_usd': num(realized_total) if realized_observed or contract or rebates else None,
        'disposal_realized_known_usd': num(realized) if realized_observed else None,
        'derivative_settled_pnl': contract.get('Realized Profit and Loss'),
        'derivative_net_settled_usd': num(contract_net) if contract else None,
        'derivative_settlement_components': contract,
        'account_unrealized_usd': num(unrealized) if full else None,
        'fx_method': 'PREVIOUS_COMPLETED_HOURLY_CLOSE',
    }
