"""Public, timestamped prices for acquisition FX, account valuation and native offers."""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from .codec import utc, stamp

SPOT = 'https://api.binance.com/api/v3/'
COINBASE = 'https://api.exchange.coinbase.com/products/USDT-USD/'
RWUSD_TERMS = 'https://www.binance.com/en/support/announcement/detail/b7b32965fc1e4c94a8bd290e5db56a82'
RWUSD_LAUNCH = int(utc('2025-07-28T09:00:00Z').timestamp())
ERRORS = (ValueError, KeyError, TypeError, IndexError, ArithmeticError, OSError, URLError)

# Public research universe, independent of account holdings.
PUBLIC_FUNDS = ('VOO', 'QQQ', 'GLD', 'SCHD', 'QQQM')


def fund_url(symbol):
    return 'https://query1.finance.yahoo.com/v8/finance/chart/' + symbol + '?range=2y&interval=1d&events=div%2Csplits'


def fund_histories():
    def read(symbol):
        try:
            raw, receipt = get(fund_url(symbol))
            return symbol, {'content': raw, 'retrieved_at': receipt['received_at']}
        except ERRORS:
            return symbol, None
    with ThreadPoolExecutor(max_workers=4) as pool:
        return {s: result for s, result in pool.map(read, PUBLIC_FUNDS) if result is not None}


def fund_observations(symbol, receipt, cutoff):
    """Observed per-share distributions and completed, non-overlapping 90-day returns."""
    row = json.loads(receipt['content'])['chart']['result'][0]
    meta = row['meta']
    if meta['symbol'] != symbol or meta['currency'] != 'USD' or meta['instrumentType'] != 'ETF':
        raise ValueError('the fund history must identify the actual USD ETF')
    zone = ZoneInfo(meta['exchangeTimezoneName'])
    end = min(utc(cutoff), utc(receipt['retrieved_at']))
    day = end.astimezone(zone).date()
    session = meta.get('currentTradingPeriod', {}).get('regular', {})
    close = datetime.fromtimestamp(session['end'], zone) if session.get('end') else None
    prices = []
    for ts, adjusted, price in zip(row['timestamp'], row['indicators']['adjclose'][0]['adjclose'], row['indicators']['quote'][0]['close']):
        date = datetime.fromtimestamp(ts, zone).date()
        if date > day or date == day and not (close and close.date() == day and close <= end):
            continue
        if adjusted and price and adjusted > 0 and price > 0:
            prices.append((date, adjusted, price))
    if not prices:
        raise ValueError('no completed fund close at this cutoff')
    latest = prices[-1]
    periods = []
    j = len(prices) - 1
    while j > 0:
        target = prices[j][0] - timedelta(days=90)
        i = j - 1
        while i >= 0 and prices[i][0] > target:
            i -= 1
        if i < 0:
            break
        if (target - prices[i][0]).days <= 7:
            periods.append({'from': str(prices[i][0]), 'to': str(prices[j][0]),
                            'total_return_pct': round(100 * (prices[j][1] / prices[i][1] - 1), 4)})
        j = i
    dividends = []
    for event in row.get('events', {}).get('dividends', {}).values():
        ex = datetime.fromtimestamp(event['date'], zone).date()
        if latest[0] - timedelta(days=366) <= ex <= latest[0]:
            dividends.append({'ex_date': str(ex), 'amount_usd_per_share': event['amount']})
    return {'last_session': str(latest[0]), 'close_usd': latest[2], 'periods': periods,
            'distributions': sorted(dividends, key=lambda v: v['ex_date'])}


def get(url):
    start = stamp()
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0 (public market data)', 'Cache-Control': 'no-cache'})
    with urlopen(request, timeout=6) as response:
        if response.geturl() != url or int(response.headers.get('Age') or 0) > 60:
            raise ValueError('public market response was redirected or cached')
        content = response.read(2_000_001).decode()
    if len(content) > 2_000_000:
        raise ValueError('market response too large')
    return content, {'url': url, 'requested_at': start, 'received_at': stamp()}


def ticker(pair):
    if not re.fullmatch('[A-Z0-9]{3,32}', pair):
        raise ValueError('invalid spot pair')
    content, receipt = get(SPOT + 'ticker/bookTicker?' + urlencode({'symbol': pair}))
    data = json.loads(content)
    if data.get('symbol') != pair or min(Decimal(data[k]) for k in ('bidPrice', 'askPrice', 'askQty')) <= 0:
        raise ValueError('no executable native book')
    return content, receipt


def equity_book(asset):
    from zoneinfo import ZoneInfo
    from websocket import create_connection, WebSocketException

    if not re.fullmatch('[A-Z][A-Z0-9.-]{0,15}', asset):
        raise ValueError('invalid listed security')
    clock, evidence = get('https://api.nasdaq.com/api/market-info')
    data = json.loads(clock)['data']

    def session(key):
        t = datetime.strptime(data[key], '%b %d, %Y %I:%M %p ET')
        return stamp(t.replace(tzinfo=ZoneInfo('America/New_York')))

    opens, closes = session('marketOpeningTime'), session('marketClosingTime')
    regular = data['mrktStatus'].casefold() in ('open', 'u.s. trading session')
    if not regular or not utc(opens) <= utc() < utc(closes):
        raise ValueError('US regular market is closed; keep its last price for valuation only')
    route = 'nbstream.binance.com/equity/stream?streams=' + asset + '@quote'
    start = stamp()
    try:
        ws = create_connection('wss://' + route, timeout=6)
        try:
            raw = ws.recv()
        finally:
            ws.close()
    except WebSocketException as exc:
        raise ValueError('native equity order book unavailable') from exc
    received = stamp()
    frame = json.loads(raw)
    if frame.get('stream') != asset + '@quote' or frame.get('data', {}).get('s') != asset:
        raise ValueError('wait for this security’s native BBO')
    return raw, {
        'url': 'https://' + route,
        'transport': 'wss',
        'requested_at': start,
        'received_at': received,
        'regular_session': {
            'open': opens,
            'close': closes,
            'source': evidence['url'],
            'known_at': evidence['received_at'],
            'original': clock,
        },
    }


def previous_hour(t):
    return (int(utc(t).timestamp()) // 3600 - 1) * 3600


def timestamp(seconds):
    return stamp(datetime.fromtimestamp(seconds, timezone.utc))


def price_requests(moves):
    requests = defaultdict(set)
    for events in moves.values():
        for at, _, consideration, _ in events:
            for unit in consideration or {}:
                if unit != 'USD':
                    requests[unit].add(previous_hour(at))
    return requests


def history(requests, cache):
    """Use the last completed hourly close in each actual consideration currency.
    Native fills retain their exact settlement amounts regardless of FX availability.
    """
    cache = Path(cache)
    needs = {
        unit: set(hours)
        for unit, hours in requests.items()
        if unit != 'USD' and re.fullmatch('[A-Z0-9]{1,24}', unit)
    }
    needs.setdefault('USDT', set()).update(h for hours in requests.values() for h in hours)
    # Rewards are units of the Earn product, redeemable gross at one USDC per unit.
    # The USDC/USD mark and any fee on an actual redemption are separate facts.
    reward_hours = {h for h in needs.pop('RWUSD', ()) if h + 3600 >= RWUSD_LAUNCH}
    needs.setdefault('USDC', set()).update(reward_hours)
    cache.mkdir(parents=True, exist_ok=True)
    jobs = defaultdict(set)
    for unit, hours in needs.items():
        for hour in hours:
            jobs[(unit, hour // (240 * 3600))].add(hour)

    def collect(item):
        (unit, block), hours = item
        file = cache / (unit + '-' + str(block) + '.json')
        values = json.loads(file.read_bytes()) if file.exists() else {}
        missing = sorted(h for h in hours if str(h) not in values)
        if missing:
            lo, hi = missing[0], missing[-1] + 3600
            if unit == 'USDT':
                url = (
                    COINBASE
                    + 'candles?'
                    + urlencode({'granularity': 3600, 'start': timestamp(lo), 'end': timestamp(hi)})
                )
            else:
                url = (
                    SPOT
                    + 'klines?'
                    + urlencode(
                        {
                            'symbol': unit + 'USDT',
                            'interval': '1h',
                            'startTime': lo * 1000,
                            'endTime': hi * 1000 - 1,
                            'limit': 500,
                        }
                    )
                )
            try:
                raw, receipt = get(url)
                for row in json.loads(raw):
                    h = int(row[0]) if unit == 'USDT' else int(row[0]) // 1000
                    if lo <= h < hi and Decimal(str(row[4])) > 0:
                        values[str(h)] = {
                            'close': str(row[4]),
                            'source': receipt['url'],
                            'known_at': receipt['received_at'],
                        }
                with tempfile.NamedTemporaryFile(mode='w', dir=cache, delete=False) as f:
                    json.dump(values, f, separators=(',', ':'))
                os.replace(f.name, file)
            except ERRORS:
                pass
        return unit, {h: values[str(h)] for h in hours if str(h) in values}

    native = defaultdict(dict)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for unit, rows in pool.map(collect, jobs.items()):
            native[unit].update(rows)
    result = {}
    for unit, hours in needs.items():
        for h in hours:
            fx = native['USDT'].get(h)
            product = native[unit].get(h)
            if not fx or not product:
                continue
            rate = Decimal(fx['close']) * (1 if unit == 'USDT' else Decimal(product['close']))
            result[unit + '/' + str(h)] = {
                'usd': str(rate),
                'as_of': timestamp(h + 3600),
                'known_at': max(product['known_at'], fx['known_at']),
                'sources': list(dict.fromkeys([product['source'], fx['source']])),
            }
    for h in reward_hours:
        rate = result.get('USDC/' + str(h))
        if rate:
            result['RWUSD/' + str(h)] = {**rate, 'sources': [RWUSD_TERMS, *rate['sources']],
                                         'redemption_asset': 'USDC', 'gross_units': '1'}
    return result


def marks(products):
    requests = dict(products)
    requests['USDT'] = 'SPOT'
    redeemable = 'RWUSD' in requests
    if redeemable:
        requests.pop('RWUSD')
        requests.setdefault('USDC', 'SPOT')

    def sample(entry):
        unit, product = entry
        if not re.fullmatch('[A-Z0-9.-]{1,24}', unit):
            return unit, None
        try:
            if unit == 'USD':
                return unit, {'price': '1', 'currency': 'USD', 'source': 'USD', 'as_of': stamp()}
            if unit == 'USDT':
                raw, proof = get(COINBASE + 'ticker')
                row = json.loads(raw)
                price, at, currency = row['price'], row['time'], 'USD'
            elif product in ('USD-M', 'COIN-M'):
                inverse = product == 'COIN-M'
                host = 'https://dapi.binance.com/dapi/v1/' if inverse else 'https://fapi.binance.com/fapi/v1/'
                raw, proof = get(host + 'premiumIndex?' + urlencode({'symbol': unit}))
                row = json.loads(raw)
                if isinstance(row, list):
                    row = next((r for r in row if r.get('symbol') == unit), {})
                if row.get('symbol') != unit:
                    return unit, None
                price, at = row['markPrice'], timestamp(int(row['time']) / 1000)
                currency = 'USD' if inverse else 'USDC' if unit.endswith('USDC') else 'USDT'
            elif product == 'EQUITY':
                url = 'https://query1.finance.yahoo.com/v8/finance/chart/' + unit + '?interval=1d&range=5d'
                raw, proof = get(url)
                row = json.loads(raw)['chart']['result'][0]['meta']
                if row['symbol'] != unit or row['currency'] != 'USD':
                    return unit, None
                price, at, currency = row['regularMarketPrice'], timestamp(row['regularMarketTime']), 'USD'
            else:
                raw, proof = ticker(unit + 'USDT')
                row = json.loads(raw)
                price = (Decimal(row['bidPrice']) + Decimal(row['askPrice'])) / 2
                at, currency = proof['received_at'], 'USDT'
            if Decimal(str(price)) <= 0 or utc(at) > utc(proof['received_at']):
                return unit, None
            return unit, {
                'price': str(price),
                'currency': currency,
                'as_of': stamp(at),
                'source': proof['url'],
                'received_at': proof['received_at'],
            }
        except ERRORS:
            return unit, None

    with ThreadPoolExecutor(max_workers=5) as pool:
        result = {u: r for u, r in pool.map(sample, requests.items()) if r}
    if redeemable and 'USDC' in result:
        unit = result['USDC']
        result['RWUSD'] = {**unit, 'source': RWUSD_TERMS, 'underlying_source': unit['source'],
                           'redemption_asset': 'USDC', 'gross_units': '1'}
    return result
