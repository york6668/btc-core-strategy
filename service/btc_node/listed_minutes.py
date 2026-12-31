"""Bounded, same-minute relative prices for a listed HK share and its token.

Each leg must have a real observation in the same completed minute. The
interval is an outer bound across four sets of prints, not a simultaneous
quote, redemption promise, investor right or executable spread.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo
import json
import re

from . import binance_prices as prices
from .codec import millis, stamp

WINDOW = 120 * 60
FX = 'https://query2.finance.yahoo.com/v8/finance/chart/HKD=X?range=1d&interval=1m'
USD = prices.COINBASE + 'candles?granularity=60'


def _series(receipt, spec, interval):
    if receipt['url'] != spec['url']:
        raise ValueError('different series')
    row, = json.loads(receipt['content'], parse_float=Decimal)['chart']['result']
    m = row['meta']
    expected = (('CCY', 'CURRENCY', 'Europe/London') if spec['symbol'] == 'HKD=X'
                else ('HKG', 'EQUITY', 'Asia/Hong_Kong'))
    if (m['symbol'] != spec['symbol'] or m['currency'] != 'HKD' or m['dataGranularity'] != interval
            or (m['exchangeName'], m['instrumentType'], m['exchangeTimezoneName']) != expected
            or type(m['regularMarketTime']) is not int or m['regularMarketTime'] * 1000 > millis(receipt['retrieved_at'])):
        raise ValueError('different currency, instrument, exchange or clock')
    return row


def requests(products, receipts, cutoff):
    """Use the observed regular session, without assuming a calendar or an open market."""
    if not cutoff:
        return {}, {}
    stop = millis(cutoff) // 1000
    selected, sources = {}, {}
    for name, spec in products.items():
        if (spec.get('series') != 'underlying' or spec.get('currency') != 'HKD' or
                not re.fullmatch('[A-Z0-9]{2,28}', name)):
            continue
        try:
            m = _series(receipts[name], spec, '1d')['meta']
            hours = m['currentTradingPeriod']['regular']
            start, end = hours['start'], hours['end']
            tick = m['regularMarketTime']
            # A late daily tick can follow the end of regular trading.
            # It permits looking for an earlier print on that same date,
            # never extending the session or replacing minute evidence.
            if not (type(start) is int and type(end) is int and start < end
                    and max(stop - WINDOW, start) + 60 <= min(stop, tick, end)):
                continue
            zone = ZoneInfo(m['exchangeTimezoneName'])
            if datetime.fromtimestamp(tick, zone).date() != datetime.fromtimestamp(start, zone).date():
                continue
        except (prices.ERRORS + (AttributeError,)):
            continue
        selected[name] = (start, end)
        sources[name + '_listed_1m'] = {'symbol': spec['symbol'],
            'url': spec['url'].split('?')[0] + '?range=1d&interval=1m', 'kind': 'share'}
        symbol = name + 'USDT'
        sources[name + '_token_1m'] = {'symbol': symbol,
            'url': prices.SPOT + 'klines?symbol=' + symbol + '&interval=1m&limit=180', 'kind': 'token'}
    # The financing comparison needs both quote units, including outside
    # share trading hours. A four-leg comparison reuses these same reads.
    if selected or any(products.get(k, {}).get('currency') == 'HKD' for k in ('MINIMAXB', 'ZHIPUB')):
        sources['HKD_1m'] = {'symbol': 'HKD=X', 'url': FX, 'kind': 'fx'}
        sources['USDT_USD_1m'] = {'symbol': 'USDT-USD', 'url': USD, 'kind': 'dollar'}
    return selected, sources


def _minutes(receipt, spec, stop, at):
    if (receipt['url'] != spec['url'] or
            not stop * 1000 <= millis(receipt['retrieved_at']) <= millis(at)):
        raise ValueError('mismatched original or unavailable clock')
    rows, times = {}, set()

    def add(t, low, high, first, last, volume=None):
        if type(t) is not int:
            raise ValueError('invalid minute timestamp')
        if t < stop - WINDOW or t + 60 > stop:
            return
        if t in times or t % 60:
            raise ValueError('duplicate or misaligned minute')
        times.add(t)
        if None in (first, last, low, high):
            return
        # The FX leg is an observed currency range. It carries no fill size.
        if kind != 'fx':
            if volume is None or Decimal(str(volume)) == 0:
                return
            if not Decimal(str(volume)).is_finite() or Decimal(str(volume)) < 0:
                raise ValueError('invalid volume')
        values = [Decimal(str(v)) for v in (first, last, low, high)]
        first, last, low, high = values
        if (not all(v.is_finite() for v in values) or
                not 0 < low <= min(first, last) <= max(first, last) <= high):
            raise ValueError('invalid price interval')
        rows[t] = (low, high)

    kind = spec['kind']
    if kind in ('share', 'fx'):
        row = _series(receipt, spec, '1m')
        tick = row['meta']['regularMarketTime']
        quote, = row['indicators']['quote']
        columns = [quote[k] for k in ('low', 'high', 'open', 'close')]
        if kind == 'share':
            columns.append(quote['volume'])
        if not all(len(c) == len(row['timestamp']) for c in columns):
            raise ValueError('unaligned minute observations')
        for t, *values in zip(row['timestamp'], *columns):
            # The last point may be a live tick, not a completed minute.
            if t + 60 <= tick:
                add(t, *values)
    else:
        data = json.loads(receipt['content'], parse_float=Decimal)
        for item in data:
            if kind == 'token':
                t, op, high, low, close, qty, end, turnover, trades, _, _, _ = item
                if (type(t) is not int or t % 60000 or end != t + 59999 or
                        type(trades) is not int or trades < 0):
                    raise ValueError('invalid token candle')
                if (Decimal(qty) > 0) != (trades > 0) or (Decimal(turnover) > 0) != (trades > 0):
                    raise ValueError('inconsistent token trade count')
                add(t // 1000, low, high, op, close, qty)
            else:
                add(*item)
    return rows


def compare(products, receipts, cutoff, at, record, *, financing=None):
    selected, sources = requests(products, receipts, cutoff)
    output, gaps = {}, {}
    if not sources:
        return output, gaps
    stop = millis(cutoff) // 1000
    series, refs = {}, {}

    def instant(ts):
        return stamp(datetime.fromtimestamp(ts, timezone.utc))

    for key, spec in sources.items():
        rec = receipts.get(key) if isinstance(receipts.get(key), dict) else {}
        try:
            rows = _minutes(rec, spec, stop, at)
        except (prices.ERRORS + (AttributeError,)):
            gaps[key] = {'reason': rec.get('gap') if rec.get('gap') == 'NATIVE_READ_FAILED'
                         else 'UNUSABLE_RECEIPT' if rec else 'NO_RECEIPT'}
            continue
        if not rows:
            gaps[key] = {'reason': 'NO_OBSERVED_MINUTE'}
            continue
        series[key] = rows
        refs[key] = record(source=spec['symbol'] + ' minute ' + spec['kind'], url=spec['url'],
                           observed_at=instant(max(rows) + 60), retrieved_at=rec['retrieved_at'],
                           content=rec['content'])
    if financing is not None and 'HKD_1m' in series:
        q = series['HKD_1m']
        last = max(q)
        fx = {'source': refs['HKD_1m'], 'known_at': receipts['HKD_1m']['retrieved_at'],
              'minute_end': instant(last + 60), 'hkd_per_usd': [str(v) for v in q[last]]}
        # Preserve the most recent HKD observation for USD cash runway.
        # For a token sensitivity use only a common *complete* minute.
        usd = series.get('USDT_USD_1m', {})
        common = q.keys() & usd.keys()
        if common:
            t = max(common)
            fx['token_fx'] = {
                'source': refs['USDT_USD_1m'], 'known_at': receipts['USDT_USD_1m']['retrieved_at'],
                'minute_end': instant(t + 60), 'hkd_per_usd': [str(v) for v in q[t]],
                'usd_per_usdt': [str(v) for v in usd[t]]}
        for asset in ('MINIMAXB', 'ZHIPUB'):
            if products.get(asset, {}).get('currency') == 'HKD' and (asset == 'MINIMAXB' or common):
                financing[asset] = dict(fx)
    for name, (start, end) in selected.items():
        keys = [name + '_listed_1m', name + '_token_1m', 'HKD_1m', 'USDT_USD_1m']
        if not all(k in series for k in keys):
            continue
        common = set.intersection(*(set(series[k]) for k in keys))
        valid = [t for t in common if start <= t and t + 60 <= end]
        if not valid:
            gaps[name + '_paired'] = {'reason': 'NO_COMMON_TRADED_MINUTE'}
            continue
        t = max(valid)
        legs = [series[k][t] for k in keys]
        share, token, hkd, usd = legs
        # HKD / USDT = (HKD / USD) * (USD / USDT). Bound the ratio
        # conservatively. The extrema need not have occurred together.
        bounds = [token[i] * usd[i] * hkd[i] / share[1-i] for i in (0, 1)]
        output[name] = {
            'symbol': sources[keys[0]]['symbol'], 'basis': 'TRADED_MINUTE_BEFORE_COSTS',
            'from': instant(t), 'until': instant(t + 60), 'coverage_minutes': len(valid),
            'cutoff_lag_minutes': (stop - t - 60) // 60,
            'ranges': {key: [str(x) for x in interval] for key, interval in zip(
                ('listed_hkd', 'token_usdt', 'hkd_per_usd', 'usd_per_usdt'), legs)},
            'price_ratio': [str(x) for x in bounds],
            'sources': [refs[k] for k in keys]}
    return output, gaps
