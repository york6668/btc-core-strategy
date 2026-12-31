"""Main-account web and approved read-only API observations independent of strategy runs."""
from __future__ import annotations

import copy
from bisect import bisect_left, bisect_right
from collections import defaultdict
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from .codec import Blobs, Conflict, fingerprint, millis, stamp, utc
from .entities import Entities

OWNER = 'trading/accounts/binance/web'
MAIN_POSITION_SOURCES = frozenset({'BINANCE_WEB', 'BINANCE_API_READONLY'})
ROUTES = {'flexible': '/zh-CN/my/wallet/account/earn', 'overview': '/zh-CN/my/wallet/account/overview',
          'history': '/zh-CN/my/orders/futures/positionhistory',
          'download': '/zh-CN/my/download-center'}
SYMBOL = re.compile(r'[A-Za-z0-9_.\-]{1,48}')
VALUE = re.compile(r'[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?')


def flexible_yield(row):
    """Read the authenticated balance's displayed APR, real-time APR and bonus quantity bands."""
    apr = re.fullmatch(r'(最高\s*)?(\d+(?:\.\d+)?)\s*%', row.get('apr_text', '').strip())
    if not apr:
        return {}
    rate = {'apr_pct': num(dec(apr[2])), 'rate_type': 'UPPER_BOUND' if apr[1] else 'DISPLAYED'}
    detail = row.get('rate_detail') or {}
    if not isinstance(detail, dict) or not all(isinstance(detail.get(k, ''), str) for k in ('base', 'tiers')):
        return rate
    base = re.fullmatch(r'(\d+(?:\.\d+)?)%', detail.get('base', ''))
    if not base:
        return rate
    base_rate = dec(base[1])
    lines = [s.strip() for s in detail.get('tiers', '').splitlines() if s.strip()]
    bands = []
    if lines:
        if lines[:2] != ['阶梯年利率', '享有实时年利率之外的阶梯收益！'] or len(lines) < 4 or len(lines) % 2:
            return rate
        for interval, bonus in zip(lines[2::2], lines[3::2]):
            span = re.fullmatch(r'([\d,.]+)\s*[-–]\s*([\d,.]+)\s+' + re.escape(row['symbol']), interval)
            pct = re.fullmatch(r'(\d+(?:\.\d+)?)%', bonus)
            if not span or not pct:
                return rate
            low, high = dec(span[1]), dec(span[2])
            if low != (Decimal(bands[-1]['to']) if bands else 0) or high <= low:
                return rate
            bands.append({'from': num(low), 'to': num(high), 'apr_pct': num(dec(pct[1]))})
    if (apr[1] and not bands or
            abs(base_rate + max((Decimal(b['apr_pct']) for b in bands), default=Decimal(0)) - dec(apr[2])) > Decimal('.02')):
        return rate
    return {**rate, 'rate_type': 'TIERED' if bands else 'DISPLAYED',
            'base_apr_pct': num(base_rate), 'bonus_tiers': bands}


def dec(value, *, signed=False):
    raw = str(value).strip()
    if not VALUE.fullmatch(raw):
        raise ValueError('invalid displayed Binance quantity')
    n = Decimal(raw.replace(',', ''))
    if not signed and n < 0:
        raise ValueError('negative Binance quantity')
    return n


def num(n):
    text = format(n, 'f')
    return (text.rstrip('0').rstrip('.') if '.' in text else text) if n else '0'


def symbol(value):
    if not isinstance(value, str) or not SYMBOL.fullmatch(value):
        raise ValueError('invalid Binance instrument')
    return value


def moment(value):
    if not isinstance(value, str) or utc(value) > utc():
        raise ValueError('invalid Binance observation time')
    return stamp(value)


def export_window(item):
    # Use the selected export timezone, including on machines in a different timezone.
    period = re.fullmatch(r'(\d{4}-\d\d-\d\d) - (\d{4}-\d\d-\d\d) \(UTC([+-]\d{1,2})(?::(\d\d))?\)', item['period'])
    if not period:
        raise ValueError('unrecognized export time range')
    hour = int(period[3])
    minutes = (abs(hour) * 60 + int(period[4] or 0)) * (-1 if period[3][0] == '-' else 1)
    zone = timezone(timedelta(minutes=minutes))
    start = datetime.fromisoformat(period[1]).replace(tzinfo=zone)
    end = datetime.fromisoformat(period[2]).replace(tzinfo=zone) + timedelta(days=1)
    requested = datetime.strptime(item['requested'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=zone)
    if start >= end or requested < start or requested > utc():
        raise ValueError('invalid export coverage')
    # The open second at request time will be re-read on the next export.
    return stamp(start), stamp(min(end, requested)), zone


def cash_event(row, at, path):
    # Only a stablecoin transaction detail can supply either cash leg. A USD securities trade is insufficient.
    currency, asset, kind = row['currency'], symbol(row['asset']), row['kind']
    reference, original = row['reference'], row['original']
    amount = dec(row['quantity'])
    if (not re.fullmatch(r'[A-Za-z0-9_-]{6,100}', reference) or reference not in original
            or currency not in ('USDC', 'USDT') or amount <= 0
            or not re.search(r'(?<![A-Z0-9])' + re.escape(asset) + r'(?![A-Z0-9])', original)):
        raise ValueError('keep the full transaction identity, product and original stablecoin amount')
    direction = {'SPEND': r'卖出|扣款|支出|Spent|Sold', 'MATURITY': r'到期到账|预计到账|赎回到账|Redemption amount'}.get(kind)
    matches = re.findall('(?:' + direction + r')[\s:：]*[-−]?([\d,.]+)\s*' + currency + r'(?![A-Z])', original, re.I) if direction else []
    if not any(dec(q) == amount for q in matches):
        raise ValueError('the original transaction must identify this exact stablecoin cash leg')
    due = stamp(row['settles_at'])
    timestamp = row['time_text']
    offset = row.get('display_offset', '')
    if offset and (not re.fullmatch(r'[+-]\d\d:\d\d', offset) or ('UTC' + offset) not in original):
        raise ValueError('bind the displayed transaction timezone')
    if not timestamp.strip() or timestamp not in original or stamp(timestamp + offset) != due:
        raise ValueError('bind settlement to the original timestamp with its displayed time zone')
    if kind == 'SPEND':
        if path.endswith('/earn') or utc(due) > utc(at) or not re.search(r'已完成|成功|Completed|Success', original, re.I):
            raise ValueError('a budget debit needs a completed cash transaction')
    elif kind != 'MATURITY' or not path.endswith('/earn') or asset != currency or not re.search(
            r'已预约赎回|已确认赎回|赎回中|Redeeming|Redemption confirmed|已撤销|已取消|Canceled|Cancelled', original, re.I):
        raise ValueError('count only a confirmed same-currency payment from outside the available balance')
    return reference, {'kind': kind, 'currency': currency, 'asset': asset, 'quantity': num(amount),
                       'active': not bool(re.search(r'已撤销|已取消|Canceled|Cancelled', original, re.I)),
                       'settles_at': due, 'as_of': at, 'source_path': path, 'original': original}


def asset_view(item, previous):
    rows = item['rows']
    if item.get('currency') != 'USD' or type(item['complete']) is not bool or not isinstance(rows, list):
        raise ValueError('expected a USD asset overview')
    at = moment(item['as_of'])
    if previous and millis(at) < millis(previous['as_of']):
        return previous
    assets = {} if item['complete'] else dict(previous.get('assets', {}))
    seen, pending = set(), set()
    for row in rows:
        key = symbol(row['symbol'])
        if key in seen:
            raise ValueError('repeated asset overview row')
        seen.add(key)
        value = dec(row['value_usd'])
        qty = dec(row['quantity'])
        row_at = moment(row.get('as_of', at))
        if utc(row_at) > utc(at):
            raise ValueError('wallet observation is later than its overview')
        parts = {}
        for part in row['wallets']:
            name = part['wallet']
            if not isinstance(name, str) or not name.strip() or name in parts:
                raise ValueError('missing or duplicate wallet name')
            parts[name] = {'quantity': num(dec(part['quantity'])), 'as_of': row_at,
                           'quantity_quantum': str(Decimal(1).scaleb(dec(part['quantity']).as_tuple().exponent))}
            for field in ('available', 'transferable'):
                if field in part:
                    amount = dec(part[field])
                    if amount > dec(part['quantity']):
                        raise ValueError('wallet availability exceeds its reported quantity')
                    parts[name][field] = num(amount)
        detail_complete = row.get('wallets_complete', bool(parts))
        if not detail_complete:
            parts = {**previous.get('assets', {}).get(key, {}).get('wallets', {}), **parts}
        metrics = {field: num(dec(row[field], signed=field == 'floating_pnl_usd'))
                   for field in ('price_usd', 'cost_price_usd', 'floating_pnl_usd') if field in row}
        if 'cost_price_usd' in row:
            metrics['cost_price_quantum_usd'] = str(Decimal(1).scaleb(dec(row['cost_price_usd']).as_tuple().exponent))
        if metrics:
            metric_at = moment(row.get('metrics_as_of', row_at))
            if row.get('metrics_currency', item['currency']) != 'USD' or utc(metric_at) > utc(at):
                raise ValueError('asset cost, price and floating P&L must match the displayed unit and observation time')
            metrics.update(metrics_currency='USD', metrics_as_of=metric_at)
        assets[key] = {**metrics, 'wallets_complete': detail_complete, 'name': row['name'], 'quantity': num(qty), 'value_usd': num(value),
                       'wallets': parts, 'as_of': row_at,
                       'quantity_quantum': str(Decimal(1).scaleb(qty.as_tuple().exponent))}
    if item['complete'] and len(seen) != item['row_count']:
        raise ValueError('asset overview page coverage mismatch')
    totals = {'total_usd': num(sum(dec(row['value_usd']) for row in rows))} if item['complete'] else {}
    latest = {'assets': assets, **totals, 'as_of': at, 'complete': item['complete'], 'unfiltered': item.get('unfiltered') is True, 'threshold_pending': sorted(pending),
              'last_complete_at': at if item['complete'] else previous.get('last_complete_at')}
    if item['complete']:
        latest['row_count'] = len(seen)
    else:
        last = previous if previous.get('complete') else previous.get('last_complete_overview')
        if last:
            latest['last_complete_overview'] = last
    return latest


def positions_view(item, previous):
    at = moment(item['as_of'])
    if previous and millis(at) < millis(previous['as_of']):
        return previous
    complete = item['complete'] is True and item['all_symbols'] is True
    rows = item['rows']
    if (type(item['count']) is not int or item['count'] < len(rows)
            or (complete and len(rows) != item['count'])):
        raise ValueError('the positions tab count differs from the number of rows')
    result = {} if complete else dict(previous.get('rows', {}))
    seen = set()
    for row in rows:
        instrument, leg = symbol(row['symbol']), row['leg']
        check_contract(instrument, item.get('product', 'USD-M'))
        if leg not in ('LONG', 'SHORT'):
            raise ValueError('missing direction in Binance position')
        key = instrument + ':' + leg
        if key in seen:
            raise ValueError('duplicate current contract position')
        seen.add(key)
        quantity = dec(row['quantity'])
        entry = dec(row['entry_price'])
        if not quantity or not entry:
            raise ValueError('expected a nonzero position row')
        result[instrument + ':' + leg] = {'symbol': instrument, 'leg': leg, 'quantity': num(quantity),
                                          'entry_price': num(entry), 'as_of': at}
    return {'rows': result, 'as_of': at, 'complete': complete,
            'last_complete_at': at if complete else previous.get('last_complete_at')}


def fill_record(row):
    instrument = symbol(row['symbol'])
    if row['side'] not in ('BUY', 'SELL') or not str(row['trade_id']).isdigit() or not str(row['order_id']).isdigit():
        raise ValueError('invalid Binance fill identity')
    price, quantity = dec(row['price']), dec(row['quantity'])
    if not price or not quantity:
        raise ValueError('a fill needs an executed quantity and price')
    fee = re.fullmatch(r'([+-]?[\d.,]+)\s*([A-Za-z][A-Za-z0-9]*)', row['fee'])
    if not fee:
        raise ValueError('trade fee requires its original currency')
    out = {'symbol': instrument, 'side': row['side'], 'time': moment(row['time']),
           'trade_id': str(row['trade_id']), 'order_id': str(row['order_id']), 'quantity': num(quantity),
           'price': num(price), 'realized': num(dec(row['realized'], signed=True)),
           'fee': num(dec(fee[1], signed=True)), 'fee_asset': fee[2]}
    if 'leg' in row:
        if row['leg'] not in ('SHORT', 'LONG', 'BOTH'):
            raise ValueError('unknown position side')
        out['leg'] = row['leg']
    return out


def merge_windows(windows, start, end):
    result = []
    for a, b in sorted([*windows, [start, end]], key=lambda w: utc(w[0])):
        if result and utc(a) <= utc(result[-1][1]):
            result[-1][1] = max(b, result[-1][1], key=utc)
        else:
            result.append([a, b])
    return result


def check_contract(instrument, product):
    pattern = (r'[A-Z0-9]+USD_(?:PERP|\d+)' if product == 'COIN-M'
               else r'[A-Z0-9_]+(?:USDT|USDC|BUSD)(?:_\d+)?')
    if not re.fullmatch(pattern, instrument):
        raise ValueError('the contract does not belong to the selected product')


def record_orders(ledger, item, product):
    """Orders describe instructions at the export time. Only fills move the position."""
    meta = item if item.get('kind') == '合约 - 订单历史' else item['exports']['orders']
    if (meta['kind'] != '合约 - 订单历史' or meta['period'] != item['period']
            or meta.get('product', product) != product or meta.get('selected_product', product) != product):
        raise ValueError('the orders do not match the observed download')
    start, end, zone = export_window(meta)
    requested = stamp(datetime.strptime(meta['requested'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=zone))
    orders = ledger.setdefault('orders', {})
    for row in item['orders']:
        instrument = symbol(row['symbol'])
        check_contract(instrument, product)
        if not str(row['order_id']).isdigit() or row['side'] not in ('BUY', 'SELL') or not row['status']:
            raise ValueError('invalid Binance order')
        key = instrument + '/' + str(row['order_id'])
        order = {'side': row['side'], 'status': row['status'], 'executed': num(dec(row['executed'])),
                 'exported_at': requested}
        if row.get('leg'):
            if row['leg'] not in ('LONG', 'SHORT', 'BOTH'):
                raise ValueError('unknown Binance order position side')
            order['leg'] = row['leg']
        if 'time' in row:
            created, updated = moment(row['time']), moment(row['updated_at'])
            if not (utc(start) <= utc(created) < utc(end) + timedelta(seconds=1)
                    and utc(created) <= utc(updated) <= utc(requested)):
                raise ValueError('order outside the observed export')
            order.update(time=created, updated_at=updated, type=row['type'],
                         quantity=num(dec(row['quantity'])), price=num(dec(row['price'])))
        old = orders.get(key, {})
        for field in ('side', 'leg', 'time'):
            if field in old and field in order and order[field] != old[field]:
                raise Conflict('conflicting Binance order identity')
        if old and requested < old['exported_at']:
            continue
        if old and old['exported_at'] == requested and any(old[k] != order[k] for k in old.keys() & order.keys()):
            raise Conflict('conflicting Binance order at the same export time')
        if old.get('leg'):
            order['leg'] = old['leg']
        orders[key] = {**old, **order} if old.get('exported_at') == requested else order
    ledger['order_windows'] = merge_windows(ledger.get('order_windows', []), start, end)


def link_order(fill, orders):
    order = orders.get(fill['symbol'] + '/' + fill['order_id'])
    if order:
        if order['side'] != fill['side'] or (order.get('leg') and fill.get('leg', order['leg']) != order['leg']):
            raise Conflict('order and fill disagree about the trade side')
        if order.get('leg'):
            fill['leg'] = order['leg']


def cycle_summary(row):
    leg = row['leg']
    if leg not in ('SHORT', 'LONG'):
        raise ValueError('unknown historical position direction')
    opened, closed = moment(row['opened_at']), moment(row['closed_at'])
    if utc(closed) < utc(opened):
        raise ValueError('invalid closed cycle dates')
    return {'symbol': symbol(row['symbol']), 'leg': leg, 'opened_at': opened, 'closed_at': closed,
            'entry_price': num(dec(row['entry_price'])), 'exit_price': num(dec(row['exit_price'])),
            'closed_quantity': num(dec(row['closed_quantity'])), 'realized': num(dec(row['realized'], signed=True))}


def walk_fills(fills, leg):
    position, basis, realized, events = Decimal(0), Decimal(0), Decimal(0), []
    for f in sorted(fills, key=lambda r: (utc(r['time']), int(r['trade_id']))):
        q, p = Decimal(f['quantity']), Decimal(f['price'])
        grows = (f['side'] == 'SELL') == (leg == 'SHORT')
        if grows:
            action = 'ADD' if position else 'OPEN'
            basis = (basis * position + p * q) / (position + q)
            position += q
        else:
            if q > position:
                return None
            position -= q
            action = 'REDUCE' if position else 'CLOSE'
        realized += Decimal(f['realized'])
        events.append({'trade_id': f['trade_id'], 'action': action, 'remaining': num(position),
                       'entry_price': num(basis) if position else None, 'realized': num(realized)})
    return events


def unique_executions(rows, quantity, notional, tolerance, *, realized=None, pnl_tolerance=Decimal(0)):
    """Match an exchange settlement only if exactly one set of original trade IDs fits.

    Search the smaller included/excluded quantity in two bounded halves. On an ambiguous or expensive window the fills remain unattributed.
    """
    if not rows:
        return [] if quantity == 0 and abs(notional) <= tolerance else None
    ordered = sorted(rows, key=lambda f: Decimal(f['quantity']), reverse=True)
    total = sum((Decimal(f['quantity']) for f in ordered), Decimal(0))
    if quantity > total:
        return None
    omit = total - quantity < quantity
    if omit:
        quantity = total - quantity
        notional = sum((Decimal(f['quantity'])*Decimal(f['price']) for f in ordered), Decimal(0)) - notional
        if realized is not None:
            realized = sum((Decimal(f['realized']) for f in ordered), Decimal(0)) - realized
    if quantity == 0:
        if abs(notional) <= tolerance and (realized is None or abs(realized) <= pnl_tolerance):
            return ordered if omit else []
        return None
    candidates = [(i, Decimal(f['quantity']), Decimal(f['quantity'])*Decimal(f['price']), Decimal(f['realized']))
                  for i, f in enumerate(ordered) if Decimal(f['quantity']) <= quantity]

    def subsets(half):
        terms = [(Decimal(0), Decimal(0), Decimal(0), 0)]
        for i, q, value, pnl in half:
            terms.extend([(n+q, v+value, realized_sum+pnl, mask | (1 << i)) for n, v, realized_sum, mask in terms
                          if n+q <= quantity])
            if len(terms) > 200000:
                return None
        return terms

    left, right = subsets(candidates[::2]), subsets(candidates[1::2])
    if left is None or right is None:
        return None
    bins = defaultdict(list)
    for q, value, pnl, mask in right:
        bins[q].append((value, pnl, mask))
    for group in bins.values():
        group.sort()
    found = None
    for q, value, pnl, mask in left:
        group = bins.get(quantity-q, [])
        lo = bisect_left(group, (notional-value-tolerance,))
        hi = bisect_right(group, (notional-value+tolerance, Decimal('Infinity')))
        for _, other_pnl, other_mask in group[lo:hi]:
            if realized is not None and abs(pnl+other_pnl-realized) > pnl_tolerance:
                continue
            if found is not None:
                return None
            found = mask | other_mask
    if found is not None:
        return [f for i, f in enumerate(ordered) if bool(found & (1 << i)) != omit]
    return None


def settlement_price(price, face):
    # For inverse contracts this transformation is its own inverse; PnL is
    # quantity times the difference of settlement prices in the margin asset.
    return -face / price if face else price


def settled_events(cycle, matches, face=None):
    closed = Decimal(cycle['closed_quantity'])
    short = cycle['leg'] == 'SHORT'
    if face:
        matches = [{**f, 'price': num(settlement_price(Decimal(f['price']), face))} for f in matches]
    increases = [f for f in matches if (f['side'] == 'SELL') == short and not Decimal(f['realized'])]
    decreases = [f for f in matches if (f['side'] == 'BUY') == short]
    avg = Decimal(cycle['exit_price'])
    quote = settlement_price(avg, face) * closed
    settlement = Decimal(cycle['realized'])
    half_tick = Decimal(cycle['exit_quantum']) / 2
    if avg <= half_tick:
        return None
    tol = abs(settlement_price(avg, face) - settlement_price(avg - half_tick, face)) * closed
    pnl_tol = Decimal(cycle['pnl_quantum']) / 2
    actual_closes = unique_executions(decreases, closed, quote, tol, realized=settlement, pnl_tolerance=pnl_tol)
    if actual_closes is None:
        return None
    quote = sum((Decimal(f['price'])*Decimal(f['quantity']) for f in actual_closes), Decimal(0))
    cost = quote + settlement if short else quote - settlement
    # The exchange rounds each fill's realized PnL in the settlement currency.
    cost_tol = pnl_tol + Decimal('0.00000001') * len(actual_closes)
    actual_opens = unique_executions(increases, closed, cost, cost_tol)
    if actual_opens is None:
        return None
    selected = sorted(actual_opens + actual_closes, key=lambda f: (f['time'], int(f['trade_id'])))
    events = walk_fills(selected, cycle['leg'])
    if (not events or selected[0]['time'] != cycle['opened_at'] or selected[-1]['time'] != cycle['closed_at']
            or any(e['action'] == 'CLOSE' for e in events[:-1]) or events[-1]['action'] != 'CLOSE'):
        return None
    previous_entry = None
    for event, fill in zip(events, selected):
        if event['action'] in ('REDUCE', 'CLOSE'):
            expected = (previous_entry - Decimal(fill['price'])) * Decimal(fill['quantity']) * (1 if short else -1)
            if abs(expected - Decimal(fill['realized'])) > Decimal('0.00000001'):
                return None
        previous_entry = Decimal(event['entry_price']) if event['entry_price'] else None
        if previous_entry and face:
            event['entry_price'] = num(settlement_price(previous_entry, face))
    return events


def reconcile_cycles(ledger):
    by_symbol = {}
    for fill in ledger.get('fills', {}).values():
        by_symbol.setdefault(fill['symbol'], []).append(fill)
    history = ledger.get('history', {})
    for c in history.values():
        c.pop('events', None)
        covered = any(a <= c['opened_at'] and b > c['closed_at'] for a, b in ledger.get('windows', []))
        if not covered:
            c['reconciliation'] = 'INCOMPLETE_TRADE_WINDOW'
            continue
        matches = [f for f in by_symbol.get(c['symbol'], []) if c['opened_at'] <= f['time'] <= c['closed_at']
                   and f.get('leg') in (None, 'BOTH', c['leg'])]
        face = (ledger.get('contract_specs', {}).get(c['symbol']) or {}).get('face')
        if ledger.get('product') == 'COIN-M' and not face:
            c['reconciliation'] = 'MISSING_CONTRACT_SPECIFICATION'
            continue
        if c.get('source') == 'BINANCE_POSITION_EXPORT':
            events = settled_events(c, matches, Decimal(face) if face else None)
        elif face:
            # A web card can aggregate fees and funding. Wait for the original
            # position export before assigning inverse-contract executions.
            events = None
        else:
            events = walk_fills(matches, c['leg'])
            closed = sum((Decimal(f['quantity']) for f in matches if
                          (f['side'] == 'BUY') == (c['leg'] == 'SHORT')), Decimal(0))
            if (not events or events[-1]['action'] != 'CLOSE' or any(e['action'] == 'CLOSE' for e in events[:-1])
                    or closed != Decimal(c['closed_quantity']) or any(f.get('leg') != c['leg'] for f in matches)):
                events = None
        c['reconciliation'] = 'MATCHED' if events else 'UNRESOLVED_ATTRIBUTION'
        if events:
            c['events'] = events
    # An execution cannot be owned by two settled position histories.
    owners = {}
    for key, cycle in history.items():
        for event in cycle.get('events', []):
            owners.setdefault((cycle['symbol'], event['trade_id']), set()).add(key)
    for keys in owners.values():
        if len(keys) > 1:
            for key in keys:
                history[key].pop('events', None)
                history[key]['reconciliation'] = 'UNRESOLVED_ATTRIBUTION'


def store_cycle(history, row, source, at):
    c = cycle_summary(row)
    key = '/'.join(c[k] for k in ('symbol', 'leg', 'opened_at', 'closed_at'))
    old = history.get(key, {})
    samples = dict(old.get('source_values', {}))
    if source not in samples or millis(at) >= millis(samples[source]['as_of']):
        samples[source] = {**c, 'as_of': at,
                           'exit_quantum': str(Decimal(1).scaleb(dec(row['exit_price']).as_tuple().exponent)),
                           'pnl_quantum': str(Decimal(1).scaleb(dec(row['realized'], signed=True).as_tuple().exponent))}
    # Settlement PnL and the website's displayed realized PnL have distinct bases.
    primary = 'BINANCE_POSITION_EXPORT' if 'BINANCE_POSITION_EXPORT' in samples else source
    history[key] = {**samples[primary], 'source': primary, 'source_values': samples}


def since_snapshot(ledger):
    """Replay later fills only from a verified all-symbol baseline inside a covered interval."""
    windows = ledger.get('windows', [])
    anchors = sorted(ledger.get('position_anchors', {}).values(), key=lambda a: utc(a['as_of']))
    timeline, pending, latest = {}, {}, {}
    progress, previous_end = {}, None
    fills = sorted(ledger.get('fills', {}).values(), key=lambda f: (f['time'], int(f['trade_id'])))
    for i, snapshot in enumerate(anchors):
        at = snapshot['as_of']
        end = next((b for a,b in windows if utc(a) <= utc(at) < utc(b)), None)
        if not end:
            continue
        until = min(end, anchors[i+1]['as_of'], key=utc) if i+1 < len(anchors) else end
        books = {k: (Decimal(v['quantity']), Decimal(v['entry_price'])) for k,v in snapshot['rows'].items()}
        episodes = {}
        for key, (quantity, entry) in books.items():
            prior = progress.get(key)
            rounding = Decimal(1).scaleb(entry.as_tuple().exponent) / 2
            if (previous_end == at and prior and prior['quantity'] == quantity
                    and abs(prior['entry'] - entry) <= rounding):
                episodes[key] = prior['episode'].copy()
            else:
                episodes[key] = {'cycle': key + '/anchor/' + at, 'complete': False, 'pnl': Decimal(0)}
        unresolved = set()
        for f in fills:
            if not utc(at) < utc(f['time']) < utc(until):
                continue
            sym = f['symbol']
            if sym in unresolved:
                continue
            size = (ledger.get('contract_specs', {}).get(sym) or {}).get('face')
            face = Decimal(size) if size else None
            if ledger.get('product') == 'COIN-M' and not face:
                unresolved.add(sym)
                pending[sym] = f['time']
                continue
            qty, price, pnl = Decimal(f['quantity']), Decimal(f['price']), Decimal(f['realized'])
            growing, closing = ('LONG', 'SHORT') if f['side'] == 'BUY' else ('SHORT', 'LONG')
            close_key = sym + ':' + closing
            open_qty, entry = books.get(close_key, (Decimal(0), Decimal(0)))
            reducible = min(qty, open_qty)
            earned = ((settlement_price(entry, face)-settlement_price(price, face)) * reducible
                      * (1 if closing == 'SHORT' else -1)) if reducible else Decimal(0)
            could_close = bool(reducible and abs(earned-pnl) <= Decimal('0.00000001'))
            leg = f.get('leg')
            if leg == growing and not pnl:
                reduce = Decimal(0)
            elif leg == closing and could_close and qty <= open_qty:
                reduce = qty
            elif leg == 'BOTH' and (could_close or not open_qty and not pnl):
                reduce = reducible
            elif not leg and (could_close != (pnl == 0)):
                reduce = reducible if could_close else Decimal(0)
            else:
                unresolved.add(sym)
                pending[sym] = f['time']
                continue
            changes = []
            if reduce:
                left = open_qty - reduce
                books[close_key] = left, entry if left else Decimal(0)
                episode = episodes[close_key]
                episode['pnl'] += pnl
                changes.append({'leg': closing, 'action': 'REDUCE' if left else 'CLOSE', 'quantity': num(reduce),
                                'remaining': num(left), 'entry_price': num(entry) if left else None, 'realized': num(pnl),
                                'cycle': episode['cycle'], 'cycle_realized': num(episode['pnl']) if episode['complete'] else None,
                                'observed_realized': num(episode['pnl'])})
                if not left:
                    del episodes[close_key]
            if qty > reduce:
                key = sym + ':' + growing
                prior, base = books.get(key, (Decimal(0), Decimal(0)))
                add = qty-reduce
                left = prior+add
                cost = prior * settlement_price(base, face) if prior else Decimal(0)
                average = settlement_price((cost + add * settlement_price(price, face)) / left, face)
                books[key] = left, average
                if not prior:
                    episodes[key] = {'cycle': key + '/trade/' + f['trade_id'], 'complete': True, 'pnl': Decimal(0)}
                episode = episodes[key]
                changes.append({'leg': growing, 'action': 'ADD' if prior else 'OPEN', 'quantity': num(add),
                                'remaining': num(left),'entry_price': num(average),'realized': '0',
                                'cycle': episode['cycle'], 'cycle_realized': num(episode['pnl']) if episode['complete'] else None,
                                'observed_realized': num(episode['pnl'])})
            timeline[sym+'/'+f['trade_id']] = {'time': f['time'], 'changes': changes}
        progress = {k: {'quantity': q, 'entry': v, 'episode': episodes[k]} for k,(q,v) in books.items()
                    if q and k.split(':')[0] not in unresolved}
        previous_end = until
        if i+1 == len(anchors):
            latest = {'as_of': until, 'from': at, 'unresolved': sorted(unresolved),
                      'rows': {k: {'quantity': num(v['quantity']), 'entry_price': num(v['entry']),
                                   'cycle': v['episode']['cycle'], 'observed_realized': num(v['episode']['pnl']),
                                   'cycle_realized': num(v['episode']['pnl']) if v['episode']['complete'] else None}
                               for k,v in progress.items()}}
    return {'events': timeline, 'pending': pending, 'latest': latest}


def _web_scopes(receipt):
    """Accept the native redemption previews as well as the original batch envelope."""
    for name, item in receipt['scopes'].items():
        if name == 'flexible_available' and (isinstance(item, list) or isinstance(item, dict) and 'original' in item):
            rows = item if isinstance(item, list) else [item]
            if not 1 <= len(rows) <= 2 or any(
                    not isinstance(row, dict) or set(row) != {'url', 'as_of', 'original'} for row in rows):
                raise ValueError('supply one or two original redemption previews from the same Earn page')
            item = {'url': rows[0]['url'], 'as_of': max((moment(r['as_of']) for r in rows), key=utc),
                    'rows': rows}
        if not isinstance(item, dict):
            raise ValueError('expected a Binance observation object for ' + name)
        yield name, item


def flexible_available(item):
    """Use only the displayed amount available to the spot wallet, separate from product units."""
    rows = item.get('rows')
    if not isinstance(rows, list) or not rows or len(rows) > 2:
        raise ValueError('expected stablecoin availability details from one account check')
    balances = {}
    for row in rows:
        if (not isinstance(row, dict) or row.get('url') != item.get('url')
                or not isinstance(row.get('original'), str)):
            raise ValueError('read the original availability detail for each product')
        lines = [s.strip() for s in row['original'].splitlines() if s.strip()]
        if (len(lines) != 9 or lines[1] != '赎回数量' or lines[3] != '最高'
                or lines[5] != '赎回至 现货账户' or lines[7:] != ['产生收益的持仓将优先赎回。', '确认']):
            raise ValueError('verify the redemption destination, restrictions and availability')
        unit = lines[2]
        if unit not in ('USDC', 'USDT') or unit in balances or lines[0] != '赎回 ' + unit:
            raise ValueError('read each stablecoin availability once')
        available = re.fullmatch(r'可用 ([\d,.]+) ' + unit, lines[4])
        limit = re.fullmatch(r'每日最高赎回额度：([\d,.]+) ' + unit + r'。赎回金额当日到账。', lines[6])
        if not available or not limit:
            raise ValueError('verify the available amount and daily redemption limit')
        balances[unit] = {'available': num(dec(available[1])), 'daily_limit': num(dec(limit[1])),
                          'as_of': moment(row['as_of'])}
    at = max((r['as_of'] for r in balances.values()), key=utc)
    if moment(item['as_of']) != at:
        raise ValueError('availability time differs from the last observed product')
    return {'as_of': at, 'balances': balances}


def spot_fee_day_start(at):
    cutoff = millis(at)
    return cutoff - (cutoff - 8 * 3_600_000) % 86_400_000


def current_spot_fee(fee, at):
    """Use a main-account observation only within its own 08:00 UTC fee assessment day."""
    if not fee or fee.get('scope') != 'MAIN' or not fee.get('as_of'):
        return False
    return spot_fee_day_start(at) <= millis(fee['as_of']) <= millis(at)


def received_fee_known(fee):
    """A confirmed rate alone need not identify which asset pays a nonzero commission."""
    return fee.get('bnb_available') is False or Decimal(fee['taker_pct']) == 0


def spot_fees(item):
    """Bind each authenticated quote to its own pair, taker side and observation time."""
    rows = item.get('rows', [item])
    if (not isinstance(rows, list) or not rows or item.get('product', 'USD-M') != 'USD-M'
            or ('rows' in item and ('original' in item or 'url' in item))):
        raise ValueError('expected personal spot fee details')
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ('url', 'original', 'as_of')):
            raise ValueError('expected an original spot fee detail and its observation time')
        url = urlsplit(row['url'])
        path = re.fullmatch(r'/[a-zA-Z-]+/trade/([A-Z0-9]+)_(USDT|USDC)', url.path)
        if (url.scheme != 'https' or url.netloc != 'www.binance.com' or not path
                or url.query.lower() not in ('', 'type=spot') or url.fragment
                or row.get('product', 'USD-M') != 'USD-M'):
            raise ValueError('unexpected Binance spot fee page')
        pair = ''.join(path.groups())
        text = row['original']
        named = set(re.findall(r'\b([A-Z0-9]+)/(USDC|USDT)\b', text))
        if (pair in result or (named and named != {path.groups()})
                or not re.search(r'我的|您的|你的|\byour\b', text, re.I)):
            raise ValueError('expected one personal fee observation per pair')
        entry = {'as_of': moment(row['as_of']), 'url': row['url'], 'scope': 'MAIN'}
        if 'Taker(吃单)' in text or '使用 BNB 支付费用' in text:
            # The two numbers precede the side label. A selected BNB switch
            # alone does not establish that BNB can actually pay the fee.
            lines = [s.strip() for s in text.splitlines() if s.strip()]
            if (len(lines) < 9 or lines[0] != '您的费率等级' or lines[2] != '/'.join(path.groups())
                    or lines[4] != '没有BNB可用' or lines[6] != 'Taker(吃单)' or lines[8] != 'Maker(挂单)'
                    or text.lower().count('taker') != 1 or text.count('吃单') != 1):
                raise ValueError('verify the spot pair and BNB fee availability')
            discount = re.fullmatch(r'使用 BNB 支付费用 (\d+(?:\.\d+)?)% 折扣', lines[3])
            fees = re.fullmatch(r'(\d+(?:\.\d+)?)%\s*(\d+(?:\.\d+)?)%', lines[5])
            if (not discount or not fees or not 0 < dec(discount[1]) < 100
                    or dec(fees[1]) != dec(fees[2]) * (1 - dec(discount[1]) / 100)):
                raise ValueError('unconfirmed undiscounted personal taker rate')
            rate = dec(fees[2])
            entry.update(bnb_available=False, discounted_taker_pct=num(dec(fees[1])))
        else:
            rates = list(re.finditer(r'(?:Taker(?: fee)?|吃单(?:手续费率|费率)?)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*%', text, re.I))
            if len(rates) != 1 or re.match(r'\s*\d+(?:\.\d+)?%', text[rates[0].end():]):
                raise ValueError('read the personal taker rate displayed for this spot pair')
            rate = dec(rates[0][1])
        if rate >= 100:
            raise ValueError('invalid personal taker rate')
        result[pair] = {**entry, 'taker_pct': num(rate)}
    if moment(item['as_of']) != max((v['as_of'] for v in result.values()), key=utc):
        raise ValueError('spot fee batch time differs from its last observation')
    return result


def merge_spot_fee(state, pair, fee):
    stored = state.setdefault('spot_fees', {})
    old = stored.get(pair)
    if old and utc(old['as_of']) == utc(fee['as_of']) and fee != old:
        raise Conflict('conflicting spot fee at the same time')
    if not old or utc(old['as_of']) < utc(fee['as_of']):
        stored[pair] = fee


def apply(previous, receipt):
    account = receipt['account']
    if not re.fullmatch(r'[0-9a-f]{64}', account) or previous and previous['account'] != account:
        raise Conflict('the Binance main account identity does not match')
    state = copy.deepcopy(previous or {'account': account})
    changed = defaultdict(set)
    from . import binance_costs
    for name, item in _web_scopes(receipt):
        if name == 'spot_fees':
            for pair, fee in spot_fees(item).items():
                merge_spot_fee(state, pair, fee)
            continue
        if name in binance_costs.SCOPES:
            moment(item['as_of'])
            binance_costs.ingest(state, name, item)
            for key, rate in item.get('acquisition_fx', {}).items():
                old = state.setdefault('acquisition_fx', {}).get(key)
                if old and old['usd'] != rate['usd']:
                    raise Conflict('changed historical FX for the same completed hour')
                if not old:
                    state['acquisition_fx'][key] = rate
            continue
        product = item.get('product', 'USD-M')
        if product not in ('USD-M', 'COIN-M') or (name in ('overview', 'flexible', 'flexible_available', 'cash_activity') and product != 'USD-M'):
            raise ValueError('unknown Binance product scope')
        ledger = state if product == 'USD-M' else state.setdefault('coin_futures', {'product': product})
        changed[product].add(name)
        url = urlsplit(item['url'])
        if name == 'positions':
            pattern = (r'/zh-CN/futures/[A-Za-z0-9_]+(?:USDT|USDC)(?:_\d+)?' if product == 'USD-M' else
                       r'/zh-CN/(?:delivery|cmfutures)/[A-Za-z0-9]+USD(?:_(?:PERP(?:ETUAL)?|(?:NEXT_)?QUARTER|\d+))?')
            path = re.fullmatch(pattern, url.path, re.IGNORECASE)
        elif name in ('flexible', 'flexible_available'):
            path = url.path in (ROUTES['flexible'], ROUTES['flexible'] + '/simple-earn/flexible')
        elif name == 'cash_activity':
            path = url.path in ('/zh-CN/my/wallet/history/overview', '/zh-CN/my/orders/convert/history',
                                '/zh-CN/my/orders/exchange/tradehistory', '/zh-CN/my/wallet/account/earn')
        else:
            path = url.path == ROUTES.get(name)
        if url.scheme != 'https' or url.netloc != 'www.binance.com' or not path:
            raise ValueError('unexpected Binance account page')
        at = moment(item['as_of'])
        if name == 'overview':
            ledger[name] = asset_view(item, ledger.get(name, {}))
        elif name == 'cash_activity':
            events = state.setdefault('cash_events', {})
            for row in item['rows']:
                key, event = cash_event(row, at, url.path)
                old = events.get(key)
                if old and any(old[k] != event[k] for k in ('currency', 'quantity', 'asset', 'settles_at', 'kind')):
                    raise Conflict('conflicting Binance cash event for the same transaction')
                if not old or utc(at) >= utc(old['as_of']):
                    events[key] = event
        elif name == 'flexible_available':
            sample = flexible_available(item)
            # Each currency has its own observation clock. Never refresh the other
            # currency's quota by updating the batch time or drop it on a partial retry.
            balances = state.setdefault(name, {'balances': {}})['balances']
            for unit, balance in sample['balances'].items():
                old = balances.get(unit)
                if old and utc(balance['as_of']) == utc(old['as_of']) and balance != old:
                    raise Conflict('conflicting flexible availability at the same time for ' + unit)
                if not old or utc(balance['as_of']) > utc(old['as_of']):
                    balances[unit] = balance
            state[name]['as_of'] = max((b['as_of'] for b in balances.values()), key=utc)
        elif name == 'flexible':
            amounts = state.setdefault('flexible', {})
            seen = set()
            for row in item['rows']:
                unit = row['symbol']
                if unit not in ('USDC', 'USDT') or unit in seen or row['product'] != 'FLEXIBLE':
                    raise ValueError('expected each observed redeemable stablecoin once')
                seen.add(unit)
                if unit not in amounts or utc(amounts[unit]['as_of']) <= utc(at):
                    rate = flexible_yield(row)
                    amounts[unit] = {'quantity': num(dec(row['quantity'])), 'as_of': at, **rate}
        elif name == 'positions':
            sample = positions_view(item, {})
            count = item.get('open_order_tab_count')
            if count is not None and (type(count) is not int or count < 0 or not item['all_symbols']):
                raise ValueError('invalid open orders tab count')
            if count is not None and at >= ledger.get('open_order_tab', {}).get('as_of', ''):
                ledger['open_order_tab'] = {'count': count, 'as_of': at}
            if sample['complete']:
                anchors = ledger.setdefault('position_anchors', {})
                if sample['as_of'] in anchors and anchors[sample['as_of']] != sample:
                    raise Conflict('different positions at the same observation time')
                anchors[sample['as_of']] = sample
            ledger[name] = positions_view(item, ledger.get(name, {}))
        elif name == 'history':
            history = ledger.setdefault('history', {})
            for row in item['rows']:
                store_cycle(history, row, 'BINANCE_WEB_POSITION_HISTORY', at)
        elif name == 'download':
            start, end, _ = export_window(item)
            if not re.fullmatch(r'[0-9a-f]{64}', item['file_digest']):
                raise ValueError('expected the original Binance futures export')
            if item.get('selected_product', product) != product:
                raise ValueError('the export is for a different Binance product')
            if 'orders' in item:
                record_orders(ledger, item, product)
                for fill in ledger.get('fills', {}).values():
                    link_order(fill, ledger['orders'])
            if item.get('kind') == '合约 - 订单历史':
                if 'orders' not in item or 'fills' in item or 'cycles' in item:
                    raise ValueError('order history cannot establish fills or closed positions')
                continue
            if item.get('kind', '合约 - 交易历史') != '合约 - 交易历史':
                raise ValueError('expected the original Binance futures trade history')
            spec = item.get('contract_specification')
            if spec and product == 'COIN-M':
                if spec['url'] != 'https://dapi.binance.com/dapi/v1/exchangeInfo':
                    raise ValueError('unknown inverse contract specification')
                for instrument, terms in spec['symbols'].items():
                    face = dec(terms['contractSize'])
                    if not face:
                        raise ValueError('missing inverse contract face value')
                    specifications = ledger.setdefault('contract_specs', {})
                    record = {'face': num(face), 'currency': symbol(terms['marginAsset'])}
                    if instrument in specifications and any(specifications[instrument][k] != v for k,v in record.items()):
                        raise Conflict('inverse contract specification changed; retain original settlement terms')
                    specifications.setdefault(symbol(instrument), {**record, 'as_of': moment(spec['as_of']), 'url': spec['url']})
            if 'cycles' in item:
                meta = item['exports']['cycles']
                if (meta['kind'] != '合约 - 持仓历史' or meta['period'] != item['period']
                        or meta.get('product', product) != product or meta.get('selected_product', product) != product):
                    raise ValueError('position history does not match the observed download')
                a, b, _ = export_window(meta)
                ledger['cycle_windows'] = merge_windows(ledger.get('cycle_windows', []), a, b)
                for row in item['cycles']:
                    check_contract(row['symbol'], product)
                    store_cycle(ledger.setdefault('history', {}), row, 'BINANCE_POSITION_EXPORT', at)
            orders = ledger.get('orders', {})
            fills = ledger.setdefault('fills', {})
            for row in item['fills']:
                fill = fill_record(row)
                check_contract(fill['symbol'], product)
                link_order(fill, orders)
                if utc(fill['time']) < utc(start) or utc(fill['time']) > utc(end) + timedelta(seconds=1):
                    raise ValueError('fill outside its export period')
                key = fill['symbol'] + '/' + fill['trade_id']
                prior = fills.get(key, {})
                if any(prior[k] != fill[k] for k in prior.keys() & fill.keys()):
                    raise Conflict('different execution for the same Binance fill')
                fills[key] = {**prior, **fill}
            ledger['windows'] = merge_windows(ledger.get('windows', []), start, end)
            ledger['last_trade_sync'] = max(at, ledger.get('last_trade_sync', at), key=utc)
        else:
            raise ValueError('unknown web observation')
    for product, scopes in changed.items():
        ledger = state if product == 'USD-M' else state['coin_futures']
        if scopes & {'history', 'download'}:
            reconcile_cycles(ledger)
        if scopes & {'positions', 'download'}:
            ledger['subsequent_fills'] = since_snapshot(ledger)
    return state


def import_receipt(db, digest, *, portfolio=False, resolve_local=None):
    if not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('expected a local receipt digest')
    root = Path(db.settings.get('native_facts_dir', '/run/btc/facts'))
    objects = Entities(db)
    prior = objects.get('FACT_PROJECTION', OWNER)
    previous = prior['payload'] if prior else None
    if portfolio or resolve_local is not None:
        from . import binance_portfolio
        receipt = json.loads(Blobs(root / 'binance-portfolio').get(digest))
        from . import binance_spot
        local = resolve_local(receipt['body'], previous, receipt.get('collector_sha256')) if resolve_local is not None else None
        state = binance_portfolio.apply(previous, receipt, local=local)
        observed = utc(binance_portfolio.timestamp(receipt['body']['completed_ms']))
        if local is None:
            method, reason = 'binance-portfolio-api-v1', 'Reconcile manual main-account futures checks'
        else:
            method, reason = 'binance-keychain-api-v1', 'Reconcile local main-account futures checks'
        if 'trading_bots' in receipt['body']:
            method = 'binance-portfolio-api-v2' if local is None else 'binance-keychain-api-v2'
            reason = 'Reconcile main-account futures and Trading Bots wallet observations'
        elif local is not None and 'queries' in receipt['body']:
            method = 'binance-keychain-reads-v1'
            reason = 'Reconcile signed main-account scopes by the installed query profile'
    else:
        data = (root / 'binance-web' / (digest + '.json')).read_bytes()
        if fingerprint(data) != digest:
            raise Conflict('Binance browser receipt changed')
        receipt = json.loads(data)
        state = apply(previous, receipt)
        observed = max(utc(item['as_of']) for _, item in _web_scopes(receipt))
        method, reason = 'binance-web-v1', 'Reconcile Binance main account browser evidence'
    if prior is None or state != prior['payload']:
        now = stamp()
        # This projection joins independent wallets and products. An older
        # observation for another scope does not move the aggregate backwards.
        if prior is not None:
            observed = max(observed, datetime.fromtimestamp(prior['observed_ms'] / 1000, timezone.utc))
        objects.put({'kind': 'FACT_PROJECTION', 'scope': 'PERSONAL', 'object_id': OWNER, 'payload': state,
                     'observed_at': stamp(observed), 'known_at': now,
                     'method_version': method, 'source_ref': digest, 'change_reason': reason},
                    expected_version=prior['version'] if prior else 0, trusted_projection=True)
    record = objects.get('FACT_PROJECTION', OWNER)
    if portfolio or resolve_local is not None:
        stored = record['payload']
        if stored != state:
            raise Conflict('Binance receipt does not match the stored account projection')
        return {'version': record['version'], 'products': product_status(stored, stamp()),
                'short': personal_view(stored)['short'], 'applied': stored != previous,
                'trading_bots': trading_bots_view(stored),
                **({'spot_open': binance_spot.scope_status(stored['spot_open']['open'], proof=True)}
                   if local and 'spot_open' in stored and local['binding'] == 'ON_DEMAND' else {}),
                **({'recent_orders': stored['spot_open']['recent']}
                   if local and stored.get('spot_open', {}).get('origin', {}).get('run_id') == 'local:' + digest
                   and 'recent' in stored['spot_open'] and local['binding'] == 'ON_DEMAND' else {}),
                'main_api': binance_spot.summary(stored, proof=bool(local and local['binding'] == 'ON_DEMAND'))}
    return {'version': record['version'], 'assets': len(state.get('overview', {}).get('assets', {})),
            'fills': len(state.get('fills', {})), 'closed_cycles': len(state.get('history', {})),
            'windows': state.get('windows', []), 'finance': finance_status(state),
            'products': product_status(state, stamp())}


def finance_status(state):
    from .binance_costs import finance_status as status
    return status(state)


def decision_overview(original):
    # Displayed cost and P&L are preserved in the reconciliation ledger only.
    overview = {**original}
    if 'assets' in overview:
        overview['assets'] = {a:{k:v for k,v in row.items() if k not in ('cost_price_usd','floating_pnl_usd')}
                              for a,row in overview['assets'].items()}
    if overview.get('last_complete_overview'):
        overview['last_complete_overview'] = decision_overview(overview['last_complete_overview'])
    return overview


def trading_bots_view(ledger):
    def summary(entry):
        return {**{k: entry[k] for k in ('requested_at', 'as_of', 'assets', 'gap') if k in entry},
                'channel': entry['origin'].get('channel', 'GITHUB_MANUAL')}

    api = ledger.get('trading_bots')
    if not api:
        return None
    result = summary(api)
    if api.get('last_verified'):
        result['last_verified'] = api['last_verified']
    return result


def personal_view(ledger):
    """Keep trade history private and out of routine prompts. Pin the source version separately."""
    from . import binance_portfolio
    positions = ledger.get('positions', {})
    short = positions.get('rows', {}).get('BTCUSDT:SHORT')
    if short:
        observation = {'status': 'PRESENT', 'quantity': short['quantity'], 'entry_price': short['entry_price'],
                       'as_of': short['as_of'], 'source': 'BINANCE_WEB'}
    elif positions.get('last_complete_at'):
        observation = {'status': 'ABSENT', 'quantity': '0', 'as_of': positions['last_complete_at'], 'source': 'BINANCE_WEB'}
    else:
        observation = None
    after = ledger.get('subsequent_fills', {}).get('latest', {})
    if after and (not observation or utc(after['as_of']) > utc(observation['as_of'])):
        if 'BTCUSDT' in after['unresolved']:
            observation = {'status': 'UNKNOWN', 'as_of': after['as_of'], 'source': 'BINANCE_WEB',
                           'last_verified': observation}
        else:
            book = after['rows'].get('BTCUSDT:SHORT')
            observation = {'status': 'PRESENT' if book else 'ABSENT', 'as_of': after['as_of'],
                           'source': 'BINANCE_WEB', **(book or {'quantity': '0'})}
    view = {'overview': decision_overview(ledger.get('overview', {})), 'positions': positions, 'short': observation,
            'trade_windows': ledger.get('windows', []), 'spot_fees': ledger.get('spot_fees', {}), 'flexible': ledger.get('flexible', {}),
            'cash_events': {k: {f: v for f, v in event.items() if f != 'original'}
                            for k, event in ledger.get('cash_events', {}).items()}}
    view.update({k: ledger[k] for k in ('open_order_tab', 'order_windows', 'cycle_windows', 'flexible_available') if k in ledger})
    if ledger.get('main_api'):
        from . import binance_spot
        view['main_api'] = binance_spot.personal(ledger)
    bots = trading_bots_view(ledger)
    if bots:
        view['trading_bots'] = bots
    binance_portfolio.reconcile(view, ledger, 'USD-M')
    if 'coin_futures' in ledger:
        coin = ledger['coin_futures']
        view['coin_futures'] = {'positions': coin.get('positions', {}), 'trade_windows': coin.get('windows', []),
                                **{k: coin[k] for k in ('open_order_tab', 'order_windows', 'cycle_windows') if k in coin}}
        binance_portfolio.reconcile(view['coin_futures'], coin, 'COIN-M')
    return view


def position_effect(policy):
    value = policy.get('position_confirmation') or {}
    source = value.get('source')
    return (policy.get('position_status'), value.get('quantity'), value.get('entry_price'),
            'MAIN' if source in MAIN_POSITION_SOURCES else source)


def component_changes(overview, current, previous, *, missing_at=None):
    """Persist changed native slices until a later aggregate observation covers them."""
    changes = {}
    prior = previous if previous.get('view') else previous.get('last_success') or {}
    for asset, row in overview.get('assets', {}).items():
        old_change = previous.get('quantity_changes', {}).get(asset) or prior.get('quantity_changes', {}).get(asset)
        verified = current.get('verified_wallets', {}).get(asset)
        if old_change and millis(old_change['as_of']) > millis(row['as_of']):
            if old_change.get('gap') != 'WALLET_BALANCE_MISSING' or not (
                    verified and millis(verified['as_of']) >= millis(old_change['as_of'])):
                changes[asset] = old_change
        # A signed inventory can contradict a stale total without establishing a
        # disposition. Keep the most recent actual measurement across re-reads.
        if (missing_at and not verified and current.get('wallet_gaps', {}).get(asset) == 'WALLET_BALANCE_MISSING'
                and millis(missing_at) > millis(row['as_of'])):
            candidate = prior.get('verified_wallets', {}).get(asset) or {}
            last_at, last_qty = row['as_of'], row['quantity']
            if (old_change or {}).get('gap') == 'WALLET_BALANCE_MISSING':
                if millis(old_change['previous_as_of']) > millis(last_at):
                    last_at, last_qty = old_change['previous_as_of'], old_change['last_verified_quantity']
            if (candidate.get('as_of') and millis(last_at) < millis(candidate['as_of']) < millis(missing_at)):
                last_at, last_qty = candidate['as_of'], candidate['quantity']
            changes[asset] = {'scope': 'SIGNED_WALLET_INVENTORY', 'gap': 'WALLET_BALANCE_MISSING',
                              'as_of': missing_at, 'previous_as_of': last_at, 'last_verified_quantity': last_qty}
            continue
        if (changes.get(asset) or {}).get('gap') == 'WALLET_BALANCE_MISSING':
            continue
        if not current.get('view') or not prior.get('view') or millis(prior['as_of']) <= millis(row['as_of']):
            continue
        def amounts(observation):
            balances = observation['view']['balances']
            return {field: num(sum((dec(balances.get(symbol, {}).get(field, '0'))
                                  for symbol in (asset, 'LD' + asset)), Decimal(0)))
                    for field in ('free', 'locked', 'freeze', 'withdrawing', 'ipoable')}
        before, after = amounts(prior), amounts(current)
        # A free/locked reclassification or same-asset spot/Earn transfer changes no quantity.
        def economic(value):
            return (dec(value['free']) + dec(value['locked']), *(dec(value[k]) for k in ('freeze', 'withdrawing', 'ipoable')))
        if economic(before) != economic(after):
            changes[asset] = {'as_of': current['as_of'], 'previous_as_of': prior['as_of'],
                              'before': before, 'after': after, 'scope': 'MAIN_SPOT_AND_LD_COMPONENTS'}
    return changes


def portfolio_holding(asset, row, spot):
    # The overview is one total; current connector balances replace matching wallet slices.
    # Never add a reported aggregate to its own constituents.
    verified = spot.get('verified_wallets', {}).get(asset)
    if verified and not row:
        return {'status': 'NONZERO' if dec(verified['quantity']) else 'ZERO_IN_SCOPE',
                'source': 'BINANCE_API_READONLY', 'quantity_basis': 'VERIFIED_WALLETS',
                **verified, 'last_verified_quantity': verified['quantity'], 'current_components': {},
                'newer_component_change': False, 'wallets_reconciled_at_web_capture': False,
                'quantity_reconciliation': {'status': 'DIRECT_WALLET_COMPONENTS'},
                'mixed_times': False, 'quantity_changed_since_valuation': None}
    wallets = copy.deepcopy(row['wallets'])
    original_total = dec(row['quantity'])
    quantity = original_total
    subtotal = sum((dec(part['quantity']) for part in wallets.values()), Decimal(0))
    precision_known = bool(row.get('quantity_quantum') and all(p.get('quantity_quantum') for p in wallets.values()))
    tolerance = (Decimal(row['quantity_quantum']) + sum(
        (Decimal(part['quantity_quantum']) for part in wallets.values()), Decimal(0))) / 2 if precision_known else Decimal(0)
    reconciled = bool(wallets and row.get('wallets_complete') and abs(subtotal - original_total) <= tolerance)
    change = spot.get('quantity_changes', {}).get(asset)
    changed = bool(change and millis(change['as_of']) > millis(row['as_of']))
    components = {}
    if spot.get('view') and millis(spot['as_of']) > millis(row['as_of']):
        current = spot['view']['balances'].get(asset)
        if (current or '现货账户' in wallets) and not any(
                dec((current or {}).get(k, '0')) for k in ('freeze', 'withdrawing', 'ipoable')):
            balance = current or {'free': '0', 'locked': '0'}
            latest = dec(balance['free']) + dec(balance['locked'])
            old = dec(wallets.get('现货账户', {}).get('quantity', '0'))
            wallets['现货账户'] = {'quantity': num(latest), 'available': balance['free'], 'as_of': spot['as_of']}
            spot_tolerance = Decimal(row['wallets'].get('现货账户', {}).get('quantity_quantum') or '0') / 2
            changed |= abs(latest - old) > spot_tolerance
        for symbol in (asset, 'LD' + asset):
            balance = spot['view']['balances'].get(symbol)
            if balance:
                components[symbol] = {'quantity': num(dec(balance['free']) + dec(balance['locked'])),
                                      'as_of': spot['as_of']}
        # A component alone can disprove an older aggregate. It cannot establish a new total.
        minimum = sum((dec(v['quantity']) for v in components.values()), Decimal(0))
        changed |= minimum > original_total + Decimal(row.get('quantity_quantum') or '0') / 2
    if (change and change.get('gap') == 'WALLET_BALANCE_MISSING'
            and millis(change['as_of']) > millis(row['as_of'])
            and (not verified or millis(change['as_of']) > millis(verified['as_of']))):
        return {'status': 'UNRECONCILED', 'gap': change['gap'], 'quantity': None,
                'last_verified_quantity': change['last_verified_quantity'], 'as_of': change['previous_as_of'],
                'quantity_basis': change['gap'], 'quantity_reconciliation': {'status': change['gap']},
                'source': 'BINANCE_ACCOUNT_AND_WEB', 'component_change': change, 'wallets': {},
                'current_components': components, 'newer_component_change': True,
                'wallets_reconciled_at_web_capture': reconciled, 'web_quantity': row['quantity'],
                'valuation_as_of': row['as_of'], 'last_web_value_usd': row['value_usd'],
                'mixed_times': True, 'quantity_changed_since_valuation': None}
    if verified and millis(verified['as_of']) >= millis(row['as_of']):
        return {'status': 'NONZERO' if dec(verified['quantity']) else 'ZERO_IN_SCOPE',
                'source': 'BINANCE_API_READONLY', 'quantity_basis': 'VERIFIED_WALLETS',
                **verified, 'last_verified_quantity': verified['quantity'], 'current_components': components,
                'newer_component_change': changed and millis(spot['as_of']) > millis(verified['as_of']),
                'wallets_reconciled_at_web_capture': reconciled,
                'quantity_reconciliation': {'status': 'DIRECT_WALLET_COMPONENTS'},
                'web_quantity': row['quantity'], 'valuation_as_of': row['as_of'],
                'last_web_value_usd': row['value_usd'], 'mixed_times': True,
                'quantity_changed_since_valuation': dec(verified['quantity']) != original_total}
    # LD tokens are one component of Earn. The overview's Earn wallet may also
    # contain other products; its entire balance keeps its own observation time.
    metrics = {k: row[k] for k in ('price_usd', 'metrics_as_of', 'metrics_currency') if k in row}
    return {**metrics, 'status': 'NONZERO' if quantity > 0 or components else 'ZERO_IN_SCOPE',
            'quantity': None if changed else num(quantity), 'last_verified_quantity': num(quantity),
            'current_components': components, 'component_change': change,
            'wallets': wallets, 'as_of': row['as_of'], 'source': 'BINANCE_ACCOUNT_AND_WEB',
            'quantity_basis': 'UNRECONCILED_COMPONENT_CHANGE' if changed else 'WEB_AGGREGATE',
            'quantity_reconciliation': {'difference': num(subtotal - original_total), 'display_tolerance': num(tolerance) if precision_known else None,
                                        'status': 'MATCHED_DISPLAY_PRECISION' if reconciled else 'REQUIRES_RECONCILIATION'},
            'newer_component_change': changed,
            'wallets_reconciled_at_web_capture': reconciled, 'web_quantity': row['quantity'],
            'valuation_as_of': row['as_of'], 'last_web_value_usd': row['value_usd'], 'mixed_times': len(
                {v['as_of'] for v in wallets.values()} | {row['as_of']}) > 1, 'quantity_changed_since_valuation': changed}


def coverage(windows, at):
    """Interior gaps and the unexported tail are different. Neither certifies live positions."""
    end = windows[-1][1] if windows else None
    return {'windows': windows, 'gaps': [[a[1], b[0]] for a, b in zip(windows, windows[1:])],
            'resume_from': windows[0][1] if windows else None,
            'uncovered_tail': [end, at] if not end or utc(end) < utc(at) else None}


def order_execution_check(state):
    """Compare executed quantities at each order export. Never turn an order into a fill."""
    orders = state.get('orders', {})
    totals = defaultdict(Decimal)
    linked = set()
    linked_fills = later = 0
    for fill in state.get('fills', {}).values():
        key = fill['symbol'] + '/' + fill['order_id']
        order = orders.get(key)
        if not order:
            continue
        linked.add(key)
        linked_fills += 1
        # Both CSV clocks have second precision. The request second is open.
        if utc(fill['time']) >= utc(order['exported_at']):
            later += 1
            continue
        totals[key] += Decimal(fill['quantity'])
    matched = excess = pending = 0
    for key, order in orders.items():
        observed, reported = totals.get(key, 0), Decimal(order['executed'])
        if observed > reported:
            excess += 1
        elif observed < reported:
            pending += 1
        elif observed:
            matched += 1
    return {'linked_orders': len(linked), 'linked_fills': linked_fills,
            'fills_at_or_after_export': later, 'positive_quantity_matched': matched,
            'fills_exceed_reported': excess, 'reported_awaiting_fills': pending,
            'both_zero_before_export': len(orders) - matched - excess - pending}


def futures_status(state, at=None):
    at = stamp(at)
    return {'positions_as_of': state.get('positions', {}).get('last_complete_at'),
            'open_order_tab': state.get('open_order_tab'),
            **coverage(state.get('windows', []), at),
            'orders': {**coverage(state.get('order_windows', []), at), 'count': len(state.get('orders', {})),
                       'execution_check': order_execution_check(state)},
            'position_history': coverage(state.get('cycle_windows', []), at),
            'fills': len(state.get('fills', {})),
            'matched_cycles': sum(c.get('reconciliation') == 'MATCHED' for c in state.get('history', {}).values())}


def product_status(state, at):
    from . import binance_portfolio
    result = {}
    for product, account in (('USD-M', state), ('COIN-M', state.get('coin_futures', {}))):
        result[product] = futures_status(account, at)
        if account.get('readonly_api'):
            result[product]['readonly_api'] = binance_portfolio.summary(account['readonly_api'], product)
    return result


def sync_status(db):
    record = Entities(db).get('FACT_PROJECTION', OWNER)
    state = record['payload'] if record else {}
    products = product_status(state, stamp())
    return {**products['USD-M'], 'version': record['version'] if record else None,
            'assets_as_of': state.get('overview', {}).get('as_of'),
            'finance': finance_status(state), 'products': products, 'trading_bots': trading_bots_view(state)}
