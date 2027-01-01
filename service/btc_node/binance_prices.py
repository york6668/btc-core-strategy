"""Public, timestamped prices for acquisition FX, account valuation and native offers."""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
from io import BufferedReader
import json
import os
from pathlib import Path
import re
import tempfile
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile
from zoneinfo import ZoneInfo

from .codec import identity, millis, utc, stamp

SPOT = 'https://api.binance.com/api/v3/'
BSC_RPC = 'https://bsc-dataseed.bnbchain.org'
STAKE_HUB = '0x' + '0' * 36 + '2002'
# BSC genesis contracts: getValidators(uint256,uint256) and totalPooledBNB().
VALIDATORS = '0xbff02e20' + format(0, '064x') + format(128, '064x')
ELECTION = '0x63a036b5' + VALIDATORS[10:]  # getValidatorElectionInfo(uint256,uint256)
POOLED_BNB = '0x15d1f898'
BTC_PERPETUAL_BOOK = 'https://fapi.binance.com/fapi/v1/ticker/bookTicker?symbol=BTCUSDT'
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


def fund_observations(symbol, receipt, cutoff, *, currency='USD', instrument='ETF'):
    """Observed per-share distributions and completed, non-overlapping 90-day returns."""
    row = json.loads(receipt['content'])['chart']['result'][0]
    meta = row['meta']
    if meta['symbol'] != symbol or meta['currency'] != currency or meta['instrumentType'] != instrument:
        raise ValueError('the price history must identify the listed instrument and its currency')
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
            dividends.append({'ex_date': str(ex), 'amount_' + currency.lower() + '_per_share': event['amount']})
    result = {'last_session': str(latest[0]), 'close_' + currency.lower(): latest[2], 'periods': periods,
              'distributions': sorted(dividends, key=lambda v: v['ex_date'])}
    if currency == 'USD' and zone.key == 'America/New_York':
        # An adjusted history can end before the last regular session.
        # Do not backdate a current price or impute a distribution return.
        # The history cutoff fixes completed returns. A later regular
        # trade has its own clock and does not finish the current session.
        received = receipt['retrieved_at']
        if symbol in PUBLIC_FUNDS and instrument == 'ETF' and utc(received) >= utc(cutoff):
            trade = _regular_print(row, received, received, zone, intraday=True)
            if trade and result['last_session'] < trade['session']:
                result['session_trade'] = trade
        closed = _regular_print(row, cutoff, received, zone, comparison_only=instrument == 'EQUITY')
        if closed and closed.get('volume_conflict'):
            # The completed daily price and the regular print agree, the
            # volumes do not. Keep this out of the regular-close cache.
            if closed['session'] == result['last_session']:
                result['historical_price'] = closed
            closed = None
        if closed:
            result['regular_close'] = closed
            if closed['session'] != result['last_session']:
                result.update(periods_through=result['last_session'], last_session=closed['session'],
                              close_usd=row['indicators']['quote'][0]['close'][-1])
        elif row['timestamp'] and row['indicators']['quote'][0]['close'][-1] is None:
            bar = datetime.fromtimestamp(row['timestamp'][-1], zone).date()
            if latest[0] < bar and (bar < day or bar == day and close and close.date() == day and close <= end):
                result.update(periods_through=result['last_session'], last_session=None,
                              close_usd=None, missing_close=str(bar))
    return result


def _regular_close(row, cutoff, received_at, zone, *, confirmed_price=None):
    """Use a completed regular session only for valuation, never as a live bid or ask."""
    return _regular_print(row, cutoff, received_at, zone, confirmed_price=confirmed_price)


def _regular_print(row, cutoff, received_at, zone, *, confirmed_price=None, intraday=False,
                   account_only=False, comparison_only=False):
    observed = _session_observation(row, cutoff, received_at, zone, confirmed_price=confirmed_price,
                                    intraday=intraday, account_only=account_only, comparison_only=comparison_only)
    if observed and utc(received_at) < utc(observed['valid_until']):
        return observed
    return None


def _session_observation(row, cutoff, received_at, zone, *, confirmed_price=None, intraday=False,
                         account_only=False, comparison_only=False):
    """Authenticate a dated observation. Only _regular_print admits it as a live reference."""
    try:
        meta = row['meta']
        period = meta['currentTradingPeriod']['regular']
        times = row['timestamp']
        prices = row['indicators']['quote'][0]['close']
        if (meta['dataGranularity'] != '1d' or not times or len(times) != len(prices)
                or prices[-1] is None and confirmed_price is None
                or not all(type(t) is int for t in (times[-1], period['start'], period['end'], meta['regularMarketTime']))
                or type(meta['priceHint']) is not int or not 0 <= meta['priceHint'] <= 8
                or any(a >= b for a, b in zip(times, times[1:]))):
            return None
        bar, opened, closed, traded = (datetime.fromtimestamp(t, zone) for t in
                                       (times[-1], period['start'], period['end'], meta['regularMarketTime']))
        fetched, horizon = utc(received_at).astimezone(zone), utc(cutoff).astimezone(zone)
        if (bar.date() != traded.date()
                or not bar <= traded <= min(horizon, fetched) or not opened < closed
                or opened.date() != closed.date() or opened.weekday() > 4 or bar.weekday() > 4
                or (opened.hour, opened.minute, opened.second) != (9, 30, 0)
                or closed > opened.replace(hour=16, minute=0) or fetched < horizon):
            return None
        delayed, volume_conflict = False, None
        if intraday:
            quote = row['indicators']['quote'][0]
            if (bar != opened or not opened <= traded <= fetched < closed
                    or confirmed_price is not None or not prices[-1]
                    or any(len(quote[k]) != len(times) for k in ('low', 'high', 'volume'))
                    or type(quote['volume'][-1]) is not int or quote['volume'][-1] <= 0):
                return None
            until = closed
        elif opened <= fetched < closed:
            return None
        elif fetched < opened:
            # The feed already declares the next session. The latest completed
            # bar can precede a weekend, a holiday or an early close.
            if (bar.date() >= opened.date() or opened.date() != fetched.date()
                    or (bar.hour, bar.minute, bar.second) != (9, 30, 0)):
                return None
            until = opened
        else:
            if bar != opened or closed > horizon:
                return None
            if traded > closed:
                # NYSE Rule 7.35B allows the closing auction to finish after
                # continuous trading. Limit this treatment to the closing minute
                # and verify regular-session volume as well as the final price.
                volume = row['indicators']['quote'][0].get('volume') or []
                if (meta.get('exchangeName') != 'NYQ' or meta.get('instrumentType') != 'EQUITY'
                        or meta.get('hasPrePostMarketData') is not True
                        or traded.replace(second=0) != closed.replace(second=0)
                        or len(volume) != len(times) or type(volume[-1]) is not int or volume[-1] <= 0
                        or type(meta.get('regularMarketVolume')) is not int or meta['regularMarketVolume'] <= 0):
                    return None
                if volume[-1] != meta['regularMarketVolume']:
                    # Never confirm this close. A separate ledger match still
                    # requires the account price. Public comparison is historical.
                    if prices[-1] is None or not (comparison_only or account_only and confirmed_price is not None):
                        return None
                    volume_conflict = {'bar': volume[-1], 'regular': meta['regularMarketVolume']}
                delayed = True
            # Without a declared next open, stop at the earliest possible regular
            # opening. A later receipt can establish a holiday or changed session.
            until = opened + timedelta(days=1)
            while until.weekday() > 4:
                until += timedelta(days=1)
        price = Decimal(str(meta['regularMarketPrice']))
        last = Decimal(str(confirmed_price if prices[-1] is None else prices[-1]))
        tick = Decimal(1).scaleb(-meta['priceHint'])
        if (not price.is_finite() or not last.is_finite() or price <= 0 or last <= 0
                or price != last.quantize(tick)):
            return None
        if intraday:
            low, high = (Decimal(str(quote[k][-1])).quantize(tick) for k in ('low', 'high'))
            if not 0 < low <= price <= high:
                return None
        return {'session': str(bar.date()), 'price_usd': str(price), 'as_of': stamp(traded),
                'received_at': stamp(fetched), 'valid_until': stamp(until),
                **({'volume_conflict': volume_conflict} if volume_conflict else {}),
                **({'scheduled_close': stamp(closed)} if delayed else {})}
    except ERRORS:
        return None


def _closing_print(row):
    """Identity of the regular trade and the unadjusted bar, excluding the nullable close."""
    meta, times = row['meta'], row['timestamp']
    quote = row['indicators']['quote'][0]
    fields = ('open', 'high', 'low', 'volume')
    if any(len(quote[key]) != len(times) for key in fields):
        return None
    opened, high, low, volume = (quote[key][-1] for key in fields)
    if (not all(type(v) in (float, int) and 0 < v < float('inf') for v in
                (opened, high, low, meta['regularMarketPrice']))
            or type(meta['priceHint']) is not int or not 0 <= meta['priceHint'] <= 8
            or type(volume) is not int or volume <= 0 or type(meta.get('regularMarketVolume')) is not int
            or volume != meta['regularMarketVolume']):
        return None
    # The feed can report the auction open at finer precision than
    # its extrema. Match the full raw print across receipts below.
    tick = Decimal(1).scaleb(-meta['priceHint'])
    first, top, bottom, last = (Decimal(str(v)).quantize(tick)
                                for v in (opened, high, low, meta['regularMarketPrice']))
    if not bottom <= min(first, last) <= max(first, last) <= top:
        return None
    keys = ('symbol', 'instrumentType', 'currency', 'exchangeName', 'exchangeTimezoneName',
            'dataGranularity', 'priceHint', 'regularMarketPrice', 'regularMarketTime', 'hasPrePostMarketData')
    return identity(*(meta[k] for k in keys), times[-1], opened, high, low, volume)


def _confirmed_periods(symbol, row, proof, original, source, session):
    """Use a whole original adjusted series, never infer it from a raw closing price.

    A repeated chart can null out the last close and adjusted close together.
    Confirm the dates, all preceding bars, corporate actions and adjustment
    factors. Compare adjusted prices to half a unit of the reported return
    precision (0.0001 percentage point). Never splice the two series.
    """
    dates = row['timestamp']
    if (not dates or dates != original['timestamp'] or dates != sorted(set(dates))
            or row.get('events') != original.get('events')):
        return {}
    latest, old = (v['indicators']['quote'][0] for v in (row, original))
    for k in ('close', 'open', 'high', 'low', 'volume'):
        if (len(latest[k]) != len(dates) or len(old[k]) != len(dates)
                or latest[k][:-1] != old[k][:-1]):
            return {}
    now, earlier = (v['indicators']['adjclose'][0]['adjclose'] for v in (row, original))
    if (len(now) != len(dates) or len(earlier) != len(dates) or now[-1] is not None
            or latest['close'][-1] is not None
            or not all(type(p) in (int, float) and 0 < p < float('inf') for p in (earlier[-1], old['close'][-1]))):
        return {}
    for left, right in zip(now[:-1], earlier[:-1]):
        if left is None and right is None:
            continue
        if (not all(type(x) in (int, float) and 0 < x < float('inf') for x in (left, right))
                or abs(left / right - 1) > 0.0000005):
            return {}
    saved = fund_observations(symbol, {'retrieved_at': proof['known_at'], 'content': proof['content']},
                              proof['known_at'])
    if (not saved.get('regular_close') or not saved['periods'] or saved['last_session'] != session
            or saved['periods'][0]['to'] != session or saved.get('periods_through')):
        return {}
    return {'periods_source': source, 'periods_through': session,
            'periods': saved['periods'], 'distributions': saved['distributions']}


def bind_regular_close(db, symbol, receipt, cutoff, facts, source):
    """Keep one verified public close until the next open. Only a missing field can use it."""
    close = facts.get('regular_close')
    if not close and not facts.get('missing_close'):
        return facts
    try:
        row = json.loads(receipt['content'])['chart']['result'][0]
        trade = _closing_print(row)
    except ERRORS:
        return facts
    if not trade or row['meta']['symbol'] != symbol:
        return facts
    key = 'trading.regular-close.' + symbol
    prior = db.metadata(key)
    received = millis(receipt['retrieved_at'])
    if close:
        if (millis(close['valid_until']) > millis() and not close.get('confirmed_source')
                and (not prior or millis(prior['received_at']) < received)):
            db.metadata(key, {**close, 'source': source, 'trade': trade}, write=True)
        return facts
    # No use outside the original horizon, after a later bar, for a changed
    # quote/volume, or without the original public price and retrieval proof.
    if (not prior or prior.get('trade') != trade or prior['session'] != facts['missing_close']
            or not millis(prior['received_at']) < received
            or max(received, millis()) >= millis(prior['valid_until'])
            or row['indicators']['quote'][0]['close'][-1] is not None):
        return facts
    digest = prior['source']['digest']
    meta = db.metadata('trading.public.' + digest) or {}
    if (meta.get('digest') != digest or meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL'
            or meta.get('known_at') != prior['received_at'] or not db.blobs.path(digest).is_file()):
        return facts
    # A cached summary alone cannot attest a missing closing price. Check
    # the original bytes and reconstruct the original session before use.
    zone = ZoneInfo('America/New_York')
    try:
        proof = db.value(digest)
        if (proof['url'] != fund_url(symbol) or proof['known_at'] != prior['received_at']
                or proof['observed_at'] != proof['known_at'] or meta.get('observed_at') != proof['observed_at']):
            return facts
        original = json.loads(proof['content'])['chart']['result'][0]
        settled = _regular_close(original, proof['known_at'], proof['known_at'], zone)
        if (not settled or _closing_print(original) != trade
                or {**settled, 'source': prior['source'], 'trade': trade} != prior):
            return facts
    except ERRORS:
        return facts
    confirmed = _regular_close(row, cutoff, receipt['retrieved_at'], zone,
                               confirmed_price=prior['price_usd'])
    if not confirmed or any(confirmed[k] != prior[k] for k in ('session', 'as_of', 'price_usd')):
        return facts
    confirmed.update(confirmed_source=prior['source'], confirmed_at=prior['received_at'],
                     valid_until=min(prior['valid_until'], confirmed['valid_until'], key=millis))
    periods = {}
    if symbol in PUBLIC_FUNDS and facts.get('periods_through'):
        try:
            periods = _confirmed_periods(symbol, row, proof, original, prior['source'], confirmed['session'])
        except ERRORS:
            # The matched close is useful even if the return was revised.
            pass
    return {**facts, **periods, 'regular_close': confirmed, 'last_session': confirmed['session'],
            'close_usd': float(confirmed['price_usd'])}


def _account_histories(snapshot, include_funds):
    mapped = (snapshot.get('bstocks') or {}).get('underlyings') or {}
    for token, data in snapshot.get('holding_inputs', {}).items():
        stock = data.get('underlying') or {}
        asset = stock.get('symbol')
        listing = mapped.get(token) or {}
        if (asset and token != asset and listing.get('market') == 'US' and listing.get('symbol') == asset
                and stock.get('currency') == 'USD'):
            yield asset, stock, 'EQUITY'
    if include_funds:
        for asset, history in (snapshot.get('fund_histories') or {}).items():
            if (asset in PUBLIC_FUNDS and isinstance(history, dict)
                    and not history.get('missing_close') and not history.get('session_trade')):
                yield asset, history, 'ETF'


def matched_account_prints(db, snapshot, marks, at, *, historical_sources=None, account_start=None):
    """Value a held US listing at a matching account print, never patch the bar.

    The ledger and public history can carry the same provider's timestamped
    regular price even with an incomplete daily bar or disputed volume.
    These are two reads from one provider. No execution or proxy use.
    """
    result = {}
    for asset, stock, instrument in _account_histories(snapshot, historical_sources is not None):
        missing = stock.get('missing_close')
        quote = marks.get(asset) or {}
        session = missing or stock.get('last_session')
        if (not session or stock.get('regular_close') or not quote.get('price') or quote.get('currency') != 'USD'
                or quote.get('source') != equity_mark_url(asset)):
            continue
        try:
            proof = stock['source']
            if proof['type'] != 'BLOB':
                continue
            document = db.value(proof['digest'])
            clock = document['known_at']
            if (document['url'] != fund_url(asset) or document['observed_at'] != clock
                    or not millis(snapshot['public_cutoff']) <= millis(clock) <= millis(at)):
                continue
            row, = json.loads(document['content'])['chart']['result']
            meta = row['meta']
            if (meta['symbol'] != asset or meta['instrumentType'] != instrument or meta['currency'] != 'USD'
                    or meta['exchangeTimezoneName'] != 'America/New_York'):
                continue
            last = row['indicators']['quote'][0]['close'][-1]
            if (last is None) != bool(missing) or (not missing and last != stock.get('close_usd')):
                continue
            printed = _session_observation(row, snapshot['public_cutoff'], clock, ZoneInfo('America/New_York'),
                                           confirmed_price=quote['price'], account_only=True)
            if (not printed or printed['session'] != session
                    or millis(printed['as_of']) != millis(quote['as_of'])
                    or Decimal(printed['price_usd']) != Decimal(quote['price'])):
                continue
            if millis(at) >= millis(printed['valid_until']):
                # Both original prices identify the same instrument. Export only
                # its source, never an expired mark, volume or execution price.
                if (historical_sources is not None and not missing
                        and (not account_start or millis(clock) <= millis(account_start))):
                    historical_sources[asset] = proof
                continue
            if instrument != 'EQUITY' or not missing and not printed.get('volume_conflict'):
                continue
            result[asset] = {**printed, 'source': proof, 'basis': 'ACCOUNT_VALUE_ONLY',
                             'bar': 'INCOMPLETE' if missing else 'VOLUME_CONFLICT', 'same_provider': True}
        except ERRORS:
            continue
    return result


def regular_closes(snapshot, at):
    """Require the latest US session seen in this same public collection."""
    moment = at if type(at) is int else millis(at)
    series = list(snapshot.get('fund_histories', {}).items())
    for item in snapshot.get('holding_inputs', {}).values():
        stock = item.get('underlying') or {}
        if stock.get('currency') == 'USD' and stock.get('symbol'):
            series.append((stock['symbol'], stock))
    latest = max((s.get('missing_close') or s.get('last_session') or '' for _, s in series), default='')
    result = {}
    for symbol, facts in series:
        close = facts.get('regular_close')
        if (close and close['session'] == latest and facts.get('source')
                and millis(close['received_at']) <= moment < millis(close['valid_until'])):
            result[symbol] = {**close, 'source': facts['source']}
    return result


def current_histories(snapshot, at):
    """Project the current session without mutating the frozen historical observations."""
    available = regular_closes(snapshot, at)

    def current(name, series):
        if 'regular_close' not in series or name in available:
            return series
        data = {k: v for k, v in series.items() if k != 'regular_close'}
        if series.get('missing_close'):
            data.update(last_session=None, close_usd=None)
        return data

    result = dict(snapshot)
    if 'fund_histories' in result:
        result['fund_histories'] = {name: current(name, v) for name, v in snapshot['fund_histories'].items()}
    if 'holding_inputs' in result:
        inputs = result['holding_inputs'] = dict(snapshot['holding_inputs'])
        for name, item in snapshot['holding_inputs'].items():
            stock = item.get('underlying')
            if stock and 'regular_close' in stock:
                inputs[name] = {**item, 'underlying': current(stock['symbol'], stock)}
    return result


BTC_VENUES = {
    'USDT': ('binance_spot', 'binance_spot_1h'), 'USDC': ('binance_usdc', None),
    'PERP': ('binance_futures', 'binance_futures_1h'), 'OI': ('binance_futures', 'binance_oi_1h'),
    'COINBASE': ('coinbase_spot', 'coinbase_spot_1h'), 'KRAKEN': ('kraken_spot', 'kraken_spot_1h'),
    'BITSTAMP': ('bitstamp', None),
}


def btc_intervals(start, end, step_seconds):
    if type(step_seconds) is not int or step_seconds not in (300, 3600):
        raise ValueError('use five-minute or hourly BTC observations')
    if not all(isinstance(v, (str, datetime)) for v in (start, end)):
        raise ValueError('both bounds must include a time zone')
    a, b = utc(start), utc(end)
    first, stop = int(a.timestamp()), int(b.timestamp())
    if (a.microsecond or b.microsecond or first < 0 or first % step_seconds or stop % step_seconds
            or not 0 < stop - first <= 240 * step_seconds):
        raise ValueError('use one to 240 whole closed intervals on UTC boundaries')
    return first, stop


def btc_window(query):
    if not isinstance(query, dict) or set(query) != {'start', 'end', 'step_seconds', 'venues'}:
        raise ValueError('request BTC venues, start, exclusive end and step_seconds')
    venues = query['venues']
    if (not isinstance(venues, list) or not venues or not all(isinstance(k, str) and k in BTC_VENUES for k in venues)
            or len(set(venues)) != len(venues)):
        raise ValueError('choose distinct BTC venues: ' + ', '.join(BTC_VENUES))
    bounds = btc_intervals(query['start'], query['end'], query['step_seconds'])
    if bounds[1] > utc().timestamp():
        raise ValueError('only closed intervals are available')
    return bounds


def bitstamp_window(start, end, step_seconds):
    """A fixed BTC/USD product. The internal end is exclusive, Bitstamp's end is inclusive."""
    first, stop = btc_intervals(start, end, step_seconds)
    a, b = utc(start), utc(end)
    count = (stop - first) // step_seconds
    return {'asset': 'BTC', 'series': 'bitstamp_1h' if step_seconds == 3600 else 'bitstamp_5m',
            'start': stamp(a), 'end': stamp(b), 'step_seconds': step_seconds,
            'url': 'https://www.bitstamp.net/api/v2/ohlc/btcusd/'
                   f'?step={step_seconds}&limit={count}&start={first}&end={stop - 1}&exclude_current_candle=true'}


def bitstamp_times(spec):
    step = timedelta(seconds=spec['step_seconds'])
    ts, end = utc(spec['start']), utc(spec['end'])
    while ts < end:
        yield stamp(ts)
        ts += step


def bitstamp_observations(spec, receipt):
    if (receipt['url'] != spec['url'] or not isinstance(receipt['retrieved_at'], str)
            or utc(receipt['retrieved_at']) < utc(spec['end'])):
        raise ValueError('wrong product, time range or unfinished Bitstamp candle')
    data = json.loads(receipt['content'])['data']
    if data['pair'] != 'BTC/USD' or not isinstance(data['ohlc'], list) or not data['ohlc']:
        raise ValueError('missing Bitstamp BTC/USD observations')
    expected = {str(int(utc(ts).timestamp())): ts for ts in bitstamp_times(spec)}
    rows = {}
    for item in data['ohlc']:
        ts = expected.get(str(item['timestamp']))
        if not ts or ts in rows:
            raise ValueError('duplicate, misaligned or out-of-scope Bitstamp candle')
        bar = {k: str(item[k]) for k in ('open', 'high', 'low', 'close', 'volume')}
        op, high, low, close, volume = map(Decimal, bar.values())
        if (not all(n.is_finite() for n in (op, high, low, close, volume))
                or not 0 < low <= op <= high or not low <= close <= high or volume < 0):
            raise ValueError('invalid BTC/USD price or volume')
        rows[ts] = bar
    missing = [ts for ts in expected.values() if ts not in rows]
    return {'pair': data['pair'], 'start': spec['start'], 'end_exclusive': spec['end'],
            'step_seconds': spec['step_seconds'], 'complete': not missing, 'missing_times': missing,
            'observed_at': stamp(utc(max(rows)) + timedelta(seconds=spec['step_seconds'])),
            'retrieved_at': stamp(receipt['retrieved_at']), 'rows': dict(sorted(rows.items()))}


def holding_sources(underlyings, *, cutoff=None):
    """Listed-share histories, realized cost and fee burn are distinct public valuation inputs."""
    fee_url = 'https://api.llama.fi/summary/fees/bsc?excludeTotalDataChartBreakdown=true&dataType='
    sources = {
        'BTC': {'asset': 'BTC', 'series': 'realized_cost', 'url': 'https://community-api.coinmetrics.io/v4/timeseries/asset-metrics?assets=btc&metrics=PriceUSD,CapMVRVCur,SplyCur&frequency=1d&page_size=110&paging_from=end'},
        'BNB_fees': {'asset': 'BNB', 'series': 'dailyFees', 'url': fee_url + 'dailyFees'},
        'BNB_burn': {'asset': 'BNB', 'series': 'dailyRevenue', 'url': fee_url + 'dailyRevenue'},
        'BNB_staked': {'asset': 'BNB', 'series': 'staking', 'url': BSC_RPC},
        'BNB_open_interest': {'asset': 'BNB', 'series': 'open_interest', 'symbol': 'BNBUSDT',
                              'url': 'https://fapi.binance.com/futures/data/openInterestHist?symbol=BNBUSDT&period=1d&limit=30'},
        'BNB_funding': {'asset': 'BNB', 'series': 'funding', 'symbol': 'BNBUSDT',
                        'url': 'https://fapi.binance.com/fapi/v1/fundingRate?symbol=BNBUSDT&limit=30'},
    }
    if cutoff is not None:
        # The endpoint's latest row can be provisional. Request only
        # completed UTC dates and independently check the dated series.
        end = millis(cutoff) // 86400000 * 86400000
        from .network_activity import TRON_URL
        sources['TRX_usage'] = {'asset': 'TRX', 'series': 'network_activity', 'url': TRON_URL}
        sources['BNB_gas'] = {'asset': 'BNB', 'series': 'gas_sample', 'url': BSC_RPC}
        sources['TRX_supply'] = {
            'asset': 'TRX', 'series': 'net_issuance',
            'url': ('https://apilist.tronscanapi.com/api/turnover?from=issuance'
                    f'&start_timestamp={end - 91 * 86400000}&end_timestamp={end - 1}&type=0')}
        for step in (3600, 300):
            spec = bitstamp_window(utc(cutoff) - timedelta(hours=2), cutoff, step)
            sources['BTC_' + spec['series']] = spec
    from .economic_inputs import ISSUERS
    direct = ['BNBUSDT', 'TRXUSDT', 'BFUSDUSDT', *(a + 'USDT' for a in ISSUERS if a in underlyings)]
    for symbol, limit in [('BNBBTC', 1000), ('BTCUSDT', 1000), *((s, 366) for s in direct)]:
        sources['spot_' + symbol] = {'asset': symbol.removesuffix('USDT') if symbol.endswith('USDT') else 'BNB',
                                    'series': symbol, 'symbol': symbol,
                                    'url': SPOT + f'klines?symbol={symbol}&interval=1d&limit={limit}'}
    for asset, listing in underlyings.items():
        sym = listing['symbol']
        if listing['market'] == 'HK' and re.fullmatch('[0-9]{1,5}', sym):
            ticker, currency = f'{int(sym):04d}.HK', 'HKD'
        elif listing['market'] == 'US' and re.fullmatch('[A-Z][A-Z0-9.-]{0,11}', sym):
            ticker, currency = sym, 'USD'
        else:
            continue
        sources[asset] = {'asset': asset, 'series': 'underlying', 'symbol': ticker, 'currency': currency, 'url': fund_url(ticker)}
    return sources


def holding_histories(underlyings, *, cutoff=None):
    def read(item):
        key, spec = item
        try:
            if spec.get('series') == 'staking':
                return key, staking_receipt()
            if spec.get('series') == 'gas_sample':
                from .network_activity import gas_receipt
                return key, gas_receipt(receipts.get('BNB_staked'))
            content, receipt = get(spec['url'], dated_history=True)
            return key, {'content': content, 'url': receipt['url'], 'retrieved_at': receipt['received_at']}
        except ERRORS as error:
            code = getattr(error, 'code', None)
            return key, {'gap': 'NATIVE_READ_FAILED', 'error': 'HTTP_' + str(code) if code else type(error).__name__,
                         'url': spec['url'], 'checked_at': stamp()}
    from . import listed_minutes
    products = holding_sources(underlyings, cutoff=cutoff)
    with ThreadPoolExecutor(max_workers=5) as pool:
        receipts = dict(pool.map(read, ((k, spec) for k, spec in products.items() if k != 'BNB_gas')))
        # Price only products whose actual regular feed overlaps the
        # comparison window. Both currency series are shared by all legs.
        _, extra = listed_minutes.requests(products, receipts, cutoff)
        if 'BNB_gas' in products:
            extra['BNB_gas'] = products['BNB_gas']
        receipts.update(pool.map(read, extra.items()))
        return receipts


def _spot_days(rows, end):
    """Keep only closed UTC days. A partial day must not displace the last complete observation."""
    days = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 11:
            raise ValueError('incomplete public daily candle')
        start, close = row[0], row[6]
        if type(start) is not int or type(close) is not int or start < 0 or start % 86400000 or close != start + 86399999:
            raise ValueError('expected UTC daily candles in milliseconds')
        if close >= end:
            continue
        price, turnover, bought = (Decimal(str(row[i])) for i in (4, 7, 10))
        if not all(x.is_finite() for x in (price, turnover, bought)) or price <= 0 or not 0 <= bought <= turnover:
            raise ValueError('invalid daily spot price or taker volume')
        day = datetime.fromtimestamp(start / 1000, timezone.utc).date()
        if day in days:
            raise ValueError('duplicate spot day')
        days[day] = price, turnover, 2 * bought - turnover
    if not days:
        raise ValueError('no completed daily spot observations')
    return days


def spot_day_flow(source, day):
    """Reconcile one closed UTC day in an original spot kline receipt, in the pair's quote units."""
    url = urlsplit(source.get('url', ''))
    args = parse_qsl(url.query, keep_blank_values=True)
    fields = dict(args)
    symbol = fields.get('symbol', '')
    if (url.scheme != 'https' or url.netloc not in ('api.binance.com', 'data-api.binance.vision')
            or url.path != '/api/v3/klines' or url.fragment or len(args) != len(fields)
            or fields.get('interval') != '1d' or fields.get('timeZone', '0') != '0'
            or not re.fullmatch('[A-Z0-9]+', symbol)):
        raise ValueError('select an original Binance spot UTC daily kline source for a single symbol')
    if not isinstance(day, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', day):
        raise ValueError('specify the exact UTC date YYYY-MM-DD')
    target = date.fromisoformat(day)
    opened = millis(day + 'T00:00:00Z')
    if (('startTime' in fields and int(fields['startTime']) > opened)
            or ('endTime' in fields and int(fields['endTime']) < opened)):
        raise ValueError('requested day lies outside the registered spot query')
    rows = json.loads(source['content'], parse_float=Decimal)
    if not isinstance(rows, list):
        raise ValueError('expected an array of original spot candles')
    # The exchange close is an inclusive millisecond. Never take a later retrieval
    # as proof that a partial observation was complete at its original cutoff.
    end = min(millis(source['known_at']), millis(source['observed_at']) + 1)
    try:
        values = _spot_days(rows, end).get(target)
    except (ArithmeticError, OSError) as exc:
        raise ValueError('invalid spot candle amounts or timestamps') from exc
    if not values:
        raise ValueError('the requested complete UTC day is absent from this source')
    price, turnover, net = values
    return {'symbol': symbol, 'day': day, 'close': str(price), 'turnover_quote': str(turnover),
            'net_taker_buy_quote': str(net), 'observed_at': source['observed_at'], 'known_at': source['known_at']}


def _realized_price_moves(days, last):
    """Use consecutive traded closes. Do not pad a new listing or bridge a missing day."""
    descending = []
    for i in range(361):
        day = last - timedelta(days=i)
        if day not in days or days[day][1] <= 0:
            break
        descending.append(days[day][0])
    if len(descending) < 8:
        return None
    n = min(90, len(descending) - 1)
    close = descending[0]
    window = descending[:n + 1]
    def pct(end, start):
        return str((100 * (end / start - 1)).quantize(Decimal('0.000001')))
    result = {'from': str(last - timedelta(days=n)), 'to': str(last), 'days': n,
              'basis': 'TRADED_UTC_CLOSE_USDT', 'change_pct': pct(close, window[-1]),
              'low_vs_last_pct': pct(min(window), close), 'high_vs_last_pct': pct(max(window), close)}
    # Each return uses a separate interval. Adjacent windows share only
    # their boundary close. These are observations, never outcome odds.
    if n == 90:
        result['nonoverlap_90d_pct'] = [pct(descending[i - 90], descending[i])
                                       for i in range(90, len(descending), 90)]
    return result


def _spot_history(symbol, rows, end, *, closes=None):
    days = _spot_days(rows, end)
    last = max(days)
    result = {'symbol': symbol, 'quote': 'BTC' if symbol == 'BNBBTC' else 'USDT',
              'day': str(last), 'close': str(days[last][0]), 'observations': len(days), 'flows': []}
    expected = datetime.fromtimestamp(end // 1000, timezone.utc).date() - timedelta(days=1)
    if last < expected:
        result['missing_complete_through'] = str(expected)
    for offset in (0, 7):
        finish = last - timedelta(days=offset)
        dates = [finish - timedelta(days=i) for i in range(7)]
        if all(d in days for d in dates):
            result['flows'].append({'from': str(dates[-1]), 'to': str(finish),
                                    'turnover_quote': str(sum(days[d][1] for d in dates)),
                                    'net_taker_buy_quote': str(sum(days[d][2] for d in dates))})
    if symbol.endswith('USDT') and symbol != 'BTCUSDT' and last == expected:
        moves = _realized_price_moves(days, last)
        if moves:
            result['price_moves'] = moves
    if symbol in ('BFUSDUSDT', 'TRXUSDT'):
        window = [last - timedelta(days=i) for i in range(90)]
        if all(d in days for d in window):
            prices = [days[d][0] for d in window]
            result['close_range_90d'] = [str(min(prices)), str(max(prices))]
            result['change_30d_pct'] = str(100 * (prices[0] / prices[30] - 1))
            if symbol == 'BFUSDUSDT':
                result['market_vs_par_bps'] = str(10000 * (prices[0] - 1))
                result['below_par_days'] = sum(x < 1 for x in prices)
    if symbol in ('BNBBTC', 'BTCUSDT'):
        previous = last - timedelta(days=30)
        if previous in days:
            result['preceding_30d_pct'] = str(100 * (days[last][0] / days[previous][0] - 1))
        # Align independent feeds by calendar dates, never by row index or a nearest available day.
        periods = []
        finish = last
        while finish - timedelta(days=90) >= min(days):
            start = finish - timedelta(days=90)
            previous = start - timedelta(days=30)
            if start in days and finish in days:
                period = {'from': str(start), 'to': str(finish), 'start': str(days[start][0]),
                          'end': str(days[finish][0])}
                if previous in days:
                    period['preceding_30d_pct'] = str(100 * (days[start][0] / days[previous][0] - 1))
                periods.append(period)
            finish = start
        result['periods'] = periods
        if closes is not None:
            closes[symbol] = {day: row[0] for day, row in days.items()}
    return result


def _prior_fee_windows(comparisons, fees, receipt):
    """A historical reconstruction at this retrieval. Never include the start day or a missing day's fees."""
    # Only use the original chart that passed the BSC check in holding_observations.
    chart = json.loads(receipt['content'])['totalDataChart']
    days = {}
    for ts, amount in chart:
        day = datetime.fromtimestamp(ts, timezone.utc).date()
        if day.isoformat() > fees['day']:
            continue
        try:
            value = Decimal(str(amount))
            if not value.is_finite() or value < 0 or day in days and days[day] != value:
                value = None
        except ArithmeticError:
            value = None
        days[day] = value
    for item in comparisons:
        start = date.fromisoformat(item['from'])
        series = [days.get(start - timedelta(days=i)) for i in range(1, 61)]
        if None not in series:
            item['prior_30d_fees_usd'] = str(sum(series[:30]))
            item['previous_30d_fees_usd'] = str(sum(series[30:]))


def _rolling_pairs(closes, last):
    """Use the same closed candles as the fixed sample. Neither endpoint may be substituted."""
    btc, ratio = closes.get('BTCUSDT', {}), closes.get('BNBBTC', {})
    common = btc.keys() & ratio.keys()
    rows = []
    for finish in sorted(common):
        start = finish - timedelta(days=90)
        if finish > last or start not in common:
            continue
        row = {'from': str(start), 'to': str(finish), 'end_btc_per_bnb': ratio[finish]}
        previous = start - timedelta(days=30)
        for key, prices in (('ratio', ratio), ('btc', btc)):
            if previous in prices:
                row[key + '_preceding_30d_pct'] = 100 * (prices[start] / prices[previous] - 1)
        rows.append(row)
    return rows


def _start_sensitivity(sample, last):
    # Each alignment has disjoint 90-day returns. Different alignments overlap
    # and cannot be pooled as independent opportunities or probabilities.
    buckets = [[] for _ in range(90)]
    for period in sample:
        end = date.fromisoformat(period['to'])
        buckets[(last - end).days % 90].append(period['end_btc_per_bnb'])
    populated = [max(b) for b in buckets if b]
    result = {'alignments': len(buckets), 'with_sample': len(populated),
              'min_count': min(map(len, buckets)), 'max_count': max(map(len, buckets))}
    if sample:
        peak = max(sample, key=lambda p: p['end_btc_per_bnb'])
        result.update(peak_from=peak['from'], peak_to=peak['to'],
                      lowest_high=str(min(populated)), highest_high=str(max(populated)))
        outside = [p['end_btc_per_bnb'] for p in sample
                   if p['to'] <= peak['from'] or p['from'] >= peak['to']]
        if outside:
            result['high_without_peak_overlap'] = str(max(outside))
    return result


def _direction_checks(current, periods, rolling=()):
    """Show how the sample changes under different starting conditions, before looking at terminal prices."""
    def directions(item):
        values = {k: Decimal(item[k + '_preceding_30d_pct']) for k in ('btc', 'ratio')
                  if k + '_preceding_30d_pct' in item}
        if 'prior_30d_fees_usd' in item and 'previous_30d_fees_usd' in item:
            values['fees_usd'] = Decimal(item['prior_30d_fees_usd']) - Decimal(item['previous_30d_fees_usd'])
        return {k: v.compare(0) for k, v in values.items()}

    now = directions(current)
    history = [(p, directions(p)) for p in periods if p['to'] <= current['from']]
    shifted = [(p, directions(p)) for p in rolling if p['to'] <= current['from']]
    result = []
    for keys in (('btc',), ('btc', 'ratio'), ('btc', 'fees_usd'), ('btc', 'ratio', 'fees_usd')):
        if not all(k in now for k in keys):
            continue
        sample = [p for p, prior in history if all(prior.get(k) == now[k] for k in keys)]
        row = {'same_direction': list(keys), 'starts': [p['from'] for p in sample], 'count': len(sample)}
        if sample:
            values = [Decimal(p['end_btc_per_bnb']) for p in sample]
            row.update(low_btc_per_bnb=str(min(values)), high_btc_per_bnb=str(max(values)))
        if shifted:
            matched = [p for p, prior in shifted if all(prior.get(k) == now[k] for k in keys)]
            row['start_sensitivity'] = _start_sensitivity(matched, date.fromisoformat(current['from']))
        result.append(row)
    return result


def relative_observations(inputs, fee_receipt=None, *, closes=None):
    """Pair non-overlapping completed windows by both endpoints. These are observations, not estimates."""
    pair = inputs.get('BNB', {}).get('BNBBTC', {})
    anchor = inputs.get('BTC', {}).get('BTCUSDT', {})
    history = {(p['from'], p['to']): p for p in anchor.get('periods', ())}
    pairs = []
    for ratio in pair.get('periods', ()):
        btc = history.get((ratio['from'], ratio['to']))
        if not btc:
            continue
        period = {'from': ratio['from'], 'to': ratio['to'], 'start_btc_per_bnb': ratio['start'],
                  'end_btc_per_bnb': ratio['end'], 'btc_start_usdt': btc['start'], 'btc_end_usdt': btc['end']}
        for key, source in (('ratio', ratio), ('btc', btc)):
            if 'preceding_30d_pct' in source:
                period[key + '_preceding_30d_pct'] = source['preceding_30d_pct']
        pairs.append(period)
    if not pairs:
        return {}
    result = {'horizon_days': 90, 'windows': pairs, 'sources': [pair['source'], anchor['source']]}
    comparisons = list(pairs)
    rolling = []
    if (pair.get('day') and pair['day'] == anchor.get('day')
            and not pair.get('missing_complete_through') and not anchor.get('missing_complete_through')):
        current = {'from': pair['day']}
        for key, source in (('ratio', pair), ('btc', anchor)):
            if 'preceding_30d_pct' in source:
                current[key + '_preceding_30d_pct'] = source['preceding_30d_pct']
        result['current'] = current
        comparisons.append(current)
        if closes:
            rolling = _rolling_pairs(closes, date.fromisoformat(pair['day']))
            comparisons.extend(rolling)
    fees = inputs.get('BNB', {}).get('dailyFees')
    if fees and fee_receipt:
        _prior_fee_windows(comparisons, fees, fee_receipt)
        if any('prior_30d_fees_usd' in c for c in comparisons):
            result['sources'].append(fees['source'])
            result['fee_history'] = 'RECONSTRUCTED_AT_RETRIEVAL'
    if 'current' in result:
        result['direction_checks'] = _direction_checks(result['current'], pairs, rolling)
    return result


def _bsc_batch(calls, deadline):
    """Only read public BSC state. A failed or incomplete batch cannot establish a zero."""
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise ValueError('staking read exceeded its source deadline')
    batch = [{'jsonrpc': '2.0', 'method': method, 'params': args, 'id': i}
             for i, (method, args) in enumerate(calls, 1)]
    request = Request(BSC_RPC, json.dumps(batch).encode(), headers={'Content-Type': 'application/json'})
    with urlopen(request, timeout=min(6, remaining)) as response:
        if response.geturl() != BSC_RPC or response.status != 200:
            raise ValueError('unverified chain response')
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError('staking response too large')
    rows = json.loads(raw)
    if (not isinstance(rows, list) or len(rows) != len(batch) or any(
            not isinstance(r, dict) or r.get('jsonrpc') != '2.0' or type(r.get('id')) is not int
            or 'error' in r or r.get('result') is None for r in rows)
            or {r['id'] for r in rows} != set(range(1, len(batch) + 1))):
        raise ValueError('incomplete staking read')
    return [r['result'] for r in sorted(rows, key=lambda row: row['id'])]


def _credit_addresses(data):
    if not isinstance(data, str) or not re.fullmatch('0x(?:[0-9a-fA-F]{64})+', data):
        raise ValueError('invalid StakeHub response')
    words = [data[i:i + 64].lower() for i in range(2, len(data), 64)]
    n = int(words[2], 16)
    if (not 0 < n <= 128 or len(words) != 5 + 2 * n or int(words[0], 16) != 96
            or int(words[1], 16) != (4 + n) * 32 or int(words[3], 16) != n or int(words[4 + n], 16) != n):
        raise ValueError('partial StakeHub validator set')
    operators, credits = words[4:4 + n], words[5 + n:]
    for group in (operators, credits):
        if len(set(group)) != n or any(int(addr[:24], 16) or not int(addr, 16) for addr in group):
            raise ValueError('invalid or repeated validator or credit address')
    return ['0x' + word[24:] for word in credits]


def _stake_pools(validators, election):
    # Both StakeHub views iterate _validatorSet in the same order at this height.
    # Power equals totalPooledBNB except for jailed validators, whose power is zero.
    credits = _credit_addresses(validators)
    n = len(credits)
    if not isinstance(election, str) or not re.fullmatch('0x(?:[0-9a-fA-F]{64})+', election):
        raise ValueError('invalid StakeHub election result')
    fields = [int(election[i:i + 64], 16) for i in range(2, len(election), 64)]
    if (fields[:5] != [128, 32 * (5 + n), 32 * (6 + 2 * n), n, n] or fields[5 + n] != n
            or fields[6 + 2 * n] != n or len(set(fields[5:5 + n])) != n
            or any(not 0 < addr < 2**160 for addr in fields[5:5 + n])):
        raise ValueError('inconsistent validator or voting power coverage')
    offset = 7 + 2 * n
    cursor = offset + n
    for i in range(n):
        if fields[offset + i] != 32 * (cursor - offset):
            raise ValueError('invalid validator vote offset')
        cursor += 1 + (fields[cursor] + 31) // 32
    if cursor != len(fields):
        raise ValueError('truncated election data')
    return dict(zip(credits, fields[6 + n:6 + 2 * n]))


def staking_receipt():
    """Read the current finalized height once, independently of the earlier bar cutoff."""
    deadline = monotonic() + 18

    def header(tag):
        block, = _bsc_batch([('eth_getHeaderByNumber', [tag])], deadline)
        if tag != 'finalized' and tag != block['number']:
            raise ValueError('wrong BSC height')
        return {k: block[k] for k in ('number', 'timestamp', 'hash')}

    chain, = _bsc_batch([('eth_chainId', [])], deadline)
    if chain != '0x38':
        raise ValueError('expected BSC mainnet')
    block = header('finalized')
    height = block['number']
    validators, election = _bsc_batch([('eth_call', [{'to': STAKE_HUB, 'data': data}, height])
                                        for data in (VALIDATORS, ELECTION)], deadline)
    powers = _stake_pools(validators, election)
    missing = [address for address, power in powers.items() if not power]
    amounts = _bsc_batch([('eth_call', [{'to': a, 'data': POOLED_BNB}, height]) for a in missing],
                          deadline) if missing else []
    if header(height) != block:
        raise ValueError('staking block changed during the read')
    receipt = {'chain': chain, 'tag': 'finalized', 'block': block, 'hub': STAKE_HUB, 'query': VALIDATORS,
               'validators': validators, 'election_query': ELECTION, 'election': election,
               'method': POOLED_BNB, 'pools': dict(zip(missing, amounts))}
    return {'url': BSC_RPC, 'retrieved_at': stamp(), 'content': json.dumps(receipt, separators=(',', ':'))}


def staking_snapshot(receipt, cutoff):
    raw = json.loads(receipt['content'])
    block = raw['block']
    if (raw['chain'] != '0x38' or raw['hub'] != STAKE_HUB or raw['query'] != VALIDATORS
            or raw['method'] != POOLED_BNB or raw['tag'] != 'finalized'
            or int(block['number'], 16) <= 0 or not re.fullmatch(r'0x[0-9a-fA-F]{64}', block['hash'])
            or not 0 < int(block['timestamp'], 16) * 1000 <= millis(receipt['retrieved_at'])):
        raise ValueError('invalid chain or observation time')
    if raw['election_query'] != ELECTION:
        raise ValueError('mismatched election view')
    powers = _stake_pools(raw['validators'], raw['election'])
    pools = raw['pools']
    if (not isinstance(pools, dict) or {a for a, v in powers.items() if not v} != pools.keys()
            or not all(re.fullmatch(r'0x[0-9a-fA-F]{64}', v) for v in pools.values())):
        raise ValueError('missing or invalid credit balance')
    wei = sum(powers.values()) + sum(int(v, 16) for v in pools.values())
    return {'balance_bnb': str(wei // 10**18) + '.' + format(wei % 10**18, '018d'), 'pools': len(powers), 'direct_pool_checks': len(pools),
            'after_market_cutoff': int(block['timestamp'], 16) * 1000 > millis(cutoff),
            'block': block['number'], 'block_hash': block['hash'], 'quote': block['hash'],
            'clock': 'BSC_FINALIZED', 'metric': 'TOTAL_POOLED_BNB_INCLUDING_REWARDS',
            'chain_as_of': stamp(datetime.fromtimestamp(int(block['timestamp'], 16), timezone.utc)),
            'retrieved_at': receipt['retrieved_at']}


def _perpetual_history(spec, rows, end):
    funding = spec['series'] == 'funding'
    time_key, key = ('fundingTime', 'fundingRate') if funding else ('timestamp', 'sumOpenInterest')
    observations, supply = {}, {}
    for row in rows:
        ts = row[time_key]
        if row['symbol'] != spec['symbol'] or type(ts) is not int or ts <= 0:
            raise ValueError('invalid perpetual observation identity')
        if ts > end:
            continue
        value = Decimal(str(row[key]))
        if not value.is_finite() or not funding and value < 0 or ts in observations:
            raise ValueError('invalid or duplicate perpetual observation')
        observations[ts] = str(value)
        # The optional CMC estimate is distinct from contract size, unlocks and net selling.
        if not funding and row.get('CMCCirculatingSupply') is not None:
            try:
                quantity = Decimal(str(row['CMCCirculatingSupply']))
                if quantity.is_finite() and quantity > 0:
                    supply[ts] = str(quantity)
            except ArithmeticError:
                continue
    if not observations:
        raise ValueError('no perpetual observation by the cutoff')
    result = {'symbol': spec['symbol'], 'metric': key, 'unit': 'fraction' if funding else 'BNB',
              'observations': [[ts, observations[ts]] for ts in sorted(observations)]}
    if supply:
        result['circulating_supply'] = {'metric': 'CMCCirculatingSupply', 'unit': 'BNB',
                                        'observations': [[ts, supply[ts]] for ts in sorted(supply)]}
    return result


def _trx_issuance(raw, before):
    """Separate produced and burned TRX. A staking balance is a stock, not a payment flow."""
    rows = {}
    for item in raw['data']:
        day = date.fromisoformat(item['day'])
        if not before - timedelta(days=91) <= day < before:
            continue
        fields = ('total_produce', 'total_burn', 'worth', 'total_turn_over', 'freeze1Balance', 'freeze2Balance')
        if day in rows or any(type(item[k]) is not int or (k != 'worth' and item[k] < 0) for k in fields):
            raise ValueError('duplicate or invalid TRX day')
        if item['total_produce'] - item['total_burn'] != item['worth'] or not item['total_turn_over']:
            raise ValueError('TRX production and burn do not reconcile to net issuance')
        rows[day] = item
    if not rows:
        raise ValueError('no completed TRX supply days')
    end = max(rows)
    recent = rows[end]
    result = {'day': str(end), 'observations': len(rows), 'unit': 'TRX',
              'circulating': recent['total_turn_over'], 'staked': recent['freeze1Balance'] + recent['freeze2Balance']}
    if end < before - timedelta(days=1):
        result['missing_complete_through'] = str(before - timedelta(days=1))
    for n in (7, 90):
        days = [end - timedelta(days=i) for i in range(n + 1)]
        if any(day not in rows for day in days):
            continue
        names = {'produced': 'total_produce', 'burned': 'total_burn', 'net': 'worth'}
        totals = {k: sum(rows[day][source] for day in days[:-1]) for k, source in names.items()}
        # TRONSCAN publishes whole units for the supply stock and the flows.
        # Keep their actual discrepancy visible, never fill an undisclosed change.
        prior = rows[days[-1]]
        totals['stock_minus_flow'] = recent['total_turn_over'] - prior['total_turn_over'] - totals['net']
        totals['staked_change'] = result['staked'] - prior['freeze1Balance'] - prior['freeze2Balance']
        result[f'issuance_{n}d'] = {**totals, 'from': str(days[-2]), 'to': str(end)}
    return result


def holding_observations(spec, receipt, cutoff, *, closes=None):
    if receipt['url'] != spec['url']:
        raise ValueError('the history must come from the documented product series')
    if spec['series'] in ('bitstamp_1h', 'bitstamp_5m'):
        if utc(spec['end']) > utc(cutoff):
            raise ValueError('supplementary observations cannot enter a prior cutoff')
        return bitstamp_observations(spec, receipt)
    if spec['series'] == 'underlying':
        facts = fund_observations(spec['symbol'], receipt, cutoff, currency=spec['currency'], instrument='EQUITY')
        return {**facts, 'symbol': spec['symbol'], 'currency': spec['currency']}
    if spec['series'] == 'staking':
        return staking_snapshot(receipt, cutoff)
    day = min(utc(cutoff), utc(receipt['retrieved_at'])).date()
    first = day - timedelta(days=90)
    raw = json.loads(receipt['content'])
    if spec['series'] == 'net_issuance':
        return _trx_issuance(raw, day)
    if spec['series'] == 'network_activity':
        from .network_activity import trx_activity
        return trx_activity(raw, day)
    if spec['series'] == 'gas_sample':
        from .network_activity import gas_sample
        return gas_sample(receipt, cutoff)
    if (spec.get('symbol') == spec['series'] and
            (spec['series'] == 'BNBBTC' or spec['series'].endswith('USDT'))):
        return _spot_history(spec['symbol'], raw, min(millis(cutoff), millis(receipt['retrieved_at'])), closes=closes)
    if spec['series'] in ('open_interest', 'funding'):
        return _perpetual_history(spec, raw, min(millis(cutoff), millis(receipt['retrieved_at'])))
    if spec['series'] == 'realized_cost':
        rows = sorted((r for r in raw['data'] if r['asset'] == 'btc' and first.isoformat() <= r['time'][:10] < day.isoformat()
                       and r.get('CapMVRVCur') and r.get('PriceUSD') and min(Decimal(r['CapMVRVCur']), Decimal(r['PriceUSD'])) > 0),
                      key=lambda r: r['time'])
        if not rows:
            raise ValueError('no completed BTC cost and market observation')
        recent = rows[-1]
        ratios = sorted(Decimal(r['CapMVRVCur']) for r in rows)
        # Repricing coins at their last move is not evidence of an equal
        # amount of new cash or durable demand. Compare matching day-ends.
        changes = {}
        days = {r['time'][:10]: r for r in rows}
        end = datetime.fromisoformat(recent['time'][:10]).date()
        for lag in (7, 30):
            prior = days.get((end - timedelta(days=lag)).isoformat())
            if not prior or len(days) != len(rows):
                continue
            try:
                current_qty, earlier_qty = (Decimal(r['SplyCur']) for r in (recent, prior))
                if not all(q.is_finite() and q > 0 for q in (current_qty, earlier_qty)):
                    continue
            except (KeyError, TypeError, ArithmeticError):
                continue
            new_cost, old_cost = (Decimal(r['PriceUSD']) / Decimal(r['CapMVRVCur']) for r in (recent, prior))
            changes[str(lag)] = {'from': prior['time'][:10], 'to': end.isoformat(),
                                 'supply_change_btc': str(current_qty - earlier_qty),
                                 'implied_realized_cap_change_usd': str(current_qty * new_cost - earlier_qty * old_cost),
                                 'implied_cost_change_pct': str(100 * (new_cost / old_cost - 1))}
        return {'day': recent['time'][:10], 'price_usd': recent['PriceUSD'], 'mvrv': recent['CapMVRVCur'],
                'cost_basis_changes': changes,
                'implied_realized_price_usd': str(Decimal(recent['PriceUSD']) / Decimal(recent['CapMVRVCur'])),
                'supply_btc': recent.get('SplyCur'), 'first_day': rows[0]['time'][:10], 'observations': len(rows),
                'observed_mvrv_range': [str(ratios[0]), str(ratios[-1])]}
    if not isinstance(raw, dict) or raw.get('module') != 'bsc' or raw.get('name') != 'BSC':
        raise ValueError('the economic flow must identify the BSC chain')
    values = {}
    for ts, amount in raw['totalDataChart']:
        date = datetime.fromtimestamp(ts, timezone.utc).date()
        if first <= date < day and amount is not None:
            value = Decimal(str(amount))
            if not value.is_finite() or value < 0 or (date in values and values[date] != value):
                raise ValueError('invalid or contradictory BSC daily flow')
            values[date] = value
    if not values:
        raise ValueError('no completed BSC daily observations')
    last = max(values)
    definition = raw['methodology']['Fees' if spec['series'] == 'dailyFees' else 'Revenue']
    result = {'day': last.isoformat(), 'value_usd': str(values[last]), 'definition': definition,
              'first_day': min(values).isoformat(), 'observations': len(values)}
    if spec['series'] == 'dailyRevenue':
        result.update(derived_from='dailyFees', independent_observation=False,
                      methodology_url='https://github.com/DefiLlama/dimension-adapters/blob/master/fees/bsc.ts')
    for n in (7, 90):
        dates = [last - timedelta(days=i) for i in range(n)]
        if all(d in values for d in dates):
            result[f'total_{n}d_usd'] = str(sum(values[d] for d in dates))
    return result


def bnb_burn_share(inputs):
    fees, burn = inputs.get('dailyFees', {}), inputs.get('dailyRevenue', {})
    if not fees.get('day') or fees['day'] != burn.get('day'):
        return {}
    windows = {}
    for n in (7, 90):
        key = f'total_{n}d_usd'
        if fees.get(key) is None or burn.get(key) is None or Decimal(fees[key]) <= 0:
            continue
        windows[str(n)] = {'fees_usd': fees[key], 'burn_usd': burn[key],
                           'burn_share_pct': str(100 * Decimal(burn[key]) / Decimal(fees[key]))}
    return {'end_date': fees['day'], 'windows': windows, 'sources': [fees['source'], burn['source']],
            'derived_from': 'dailyFees', 'independent_observation': False} if windows else {}


def get(url, *, dated_history=False, timeout=6):
    start = stamp()
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0 (public market data)', 'Cache-Control': 'no-cache'})
    with urlopen(request, timeout=timeout) as response:
        if response.geturl() != url or (not dated_history and int(response.headers.get('Age') or 0) > 60):
            raise ValueError('public market response was redirected or cached')
        content = response.read(2_000_001)
    if len(content) > 2_000_000:
        raise ValueError('market response too large')
    return content.decode(), {'url': url, 'requested_at': start, 'received_at': stamp()}


def _daily_perpetual(day, ranges):
    """Verify one UTC file in full, retaining only requested BTCUSDT aggregate trade edges."""
    name = 'BTCUSDT-aggTrades-' + str(day)
    url = 'https://data.binance.vision/data/futures/um/daily/aggTrades/BTCUSDT/' + name + '.zip'
    checksum, _ = get(url + '.CHECKSUM', dated_history=True)
    parts = checksum.split()
    if len(parts) != 2 or parts[1] != name + '.zip' or not re.fullmatch('[a-f0-9]{64}', parts[0]):
        raise ValueError('missing or mismatched Binance daily archive checksum')
    digest = hashlib.sha256()
    deadline = monotonic() + 30
    with tempfile.TemporaryFile() as tmp:
        with urlopen(url, timeout=10) as response:
            if response.geturl() != url or response.status != 200:
                raise ValueError('unexpected Binance daily archive response')
            for block in iter(lambda: response.read(262144), b''):
                if tmp.tell() + len(block) > 128 * 1024 ** 2 or monotonic() > deadline:
                    raise ValueError('daily archive exceeds the bounded retrieval')
                digest.update(block)
                tmp.write(block)
        if digest.hexdigest() != parts[0]:
            raise ValueError('Binance daily archive failed its published checksum')
        try:
            with ZipFile(tmp) as archive:
                files = archive.infolist()
                if (len(files) != 1 or files[0].filename != name + '.csv'
                        or files[0].compress_type != ZIP_DEFLATED or files[0].file_size > 1024 ** 3):
                    raise ValueError('unexpected Binance daily archive member')
                with BufferedReader(archive.open(files[0])) as rows:
                    matches, proof = _perpetual_edges(rows, day, ranges)
        except BadZipFile as exc:
            raise ValueError('incomplete Binance daily archive') from exc
    return matches, {**proof, 'url': url, 'checksum_url': url + '.CHECKSUM', 'sha256': parts[0]}


def _perpetual_edges(rows, day, ranges):
    header = b'agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker'
    if rows.readline(256).rstrip(b'\r\n') != header:
        raise ValueError('unrecognized USD-M aggregate trade columns')
    start = millis(str(day) + 'T00:00:00Z')
    stop = start + 86_400_000
    first_id = previous = None
    last_ms = start
    matches = {}
    for raw in iter(lambda: rows.readline(257), b''):
        fields = raw.split(b',')
        if len(fields) != 7 or len(raw) > 256 or not fields[0].isdigit() or not fields[5].isdigit():
            raise ValueError('malformed aggregate trade record')
        number, at = int(fields[0]), int(fields[5])
        if not last_ms <= at < stop or (previous is not None and number != previous + 1):
            raise ValueError('incomplete or unordered USD-M archive')
        if first_id is None:
            first_id = number
        previous, last_ms = number, at
        for edge, (left, right) in ranges.items():
            if left <= at <= right and (edge == 'exit' or edge not in matches):
                matches[edge] = raw.rstrip(b'\r\n').decode('ascii')
    if first_id is None:
        raise ValueError('empty USD-M archive')
    return matches, {'first_id': first_id, 'last_id': previous, 'columns': header.decode()}


def archived_perpetual(ranges):
    """Use the exchange's daily copy of the same USD-M stream beyond REST retention."""
    days = defaultdict(dict)
    for edge, (left, right) in ranges.items():
        if edge not in ('entry', 'exit') or not 0 <= right - left <= 60_000:
            raise ValueError('select only bounded edges of the original hedge window')
        for boundary in (left, right):
            days[datetime.fromtimestamp(boundary / 1000, timezone.utc).date()][edge] = (left, right)
    found, files = {}, defaultdict(list)
    for day in sorted(days):
        matches, proof = _daily_perpetual(day, days[day])
        for edge in days[day]:
            if files[edge] and files[edge][-1]['last_id'] + 1 != proof['first_id']:
                raise ValueError('USD-M sequence gap across midnight')
            files[edge].append(proof)
            if edge in matches and (edge == 'exit' or edge not in found):
                found[edge] = matches[edge], proof['url']
    if found.keys() != ranges.keys():
        raise ValueError('no archived trade near an original hedge boundary')
    result = {}
    for edge, (line, url) in found.items():
        number, price, qty, _, _, at, _ = line.split(',')
        row = {'a': int(number), 'T': int(at), 'p': price, 'q': qty}
        content = json.dumps({'files': files[edge], 'edge': edge, 'range_ms': ranges[edge], 'row': line})
        result[edge] = row, content, {'url': url, 'received_at': stamp()}
    return result


def spot_book_url(pair):
    return SPOT + 'ticker/bookTicker?' + urlencode({'symbol': pair})


def ticker(pair):
    if not re.fullmatch('[A-Z0-9]{3,32}', pair):
        raise ValueError('invalid spot pair')
    content, receipt = get(spot_book_url(pair))
    data = json.loads(content)
    if data.get('symbol') != pair or min(Decimal(data[k]) for k in ('bidPrice', 'askPrice', 'askQty')) <= 0:
        raise ValueError('no executable native book')
    return content, receipt


def perpetual_book(*, timeout=6):
    content, receipt = get(BTC_PERPETUAL_BOOK, timeout=timeout)
    return content, {**receipt, 'instrument': 'BTCUSDT-PERP'}


def _sell_rules(pair, instrument):
    """Capture both order price filters and the separate taker execution limits."""
    def query(route):
        url = SPOT + route + '?' + urlencode({'symbol': pair})
        if route == 'trades':
            url += '&limit=1'
        start = stamp()
        try:
            content, proof = get(url)
        except HTTPError as exc:
            if route != 'referencePrice' or exc.code != 400 or exc.geturl() != url:
                raise
            with exc:
                content = exc.read(4097).decode()
            if len(content) > 4096 or json.loads(content).get('code') != -2043:
                raise
            proof = {'url': url, 'requested_at': start, 'received_at': stamp(), 'status': 400}
        return {**proof, 'content': content}

    proof = {route: query(route) for route in ('executionRules', 'referencePrice')}
    ref = json.loads(proof['referencePrice']['content'])
    if ref.get('referencePrice') is None:
        windows = {row['avgPriceMins'] for row in instrument['filters']
                   if row['filterType'] in ('PERCENT_PRICE', 'PERCENT_PRICE_BY_SIDE')}
        for route in sorted({'avgPrice' if minutes else 'trades' for minutes in windows}):
            proof[route] = query(route)
    return proof


def spot_book(pair, limit=20, *, sell=False):
    if not re.fullmatch('[A-Z0-9]{3,32}', pair) or type(limit) is not int or not 1 <= limit <= 5000:
        raise ValueError('invalid native depth request')
    info, info_receipt = get(SPOT + 'exchangeInfo?' + urlencode({'symbol': pair}))
    rows = json.loads(info)['symbols']
    if len(rows) != 1 or rows[0]['symbol'] != pair or rows[0]['status'] != 'TRADING' or 'LIMIT' not in rows[0]['orderTypes']:
        raise ValueError('the spot instrument is not open for limit orders')
    rules = {'sell_rules': _sell_rules(pair, rows[0])} if sell else {}
    data, receipt = get(SPOT + 'depth?' + urlencode({'symbol': pair, 'limit': limit}))
    book = json.loads(data)
    if not book.get('asks') or type(book.get('lastUpdateId')) != int:
        raise ValueError('no visible asks in native depth response')
    return data, {**receipt, **rules, 'exchange_info': {'content': info, **info_receipt}}


NASDAQ_CLOCK = 'https://api.nasdaq.com/api/market-info'


def equity_clock():
    return get(NASDAQ_CLOCK, timeout=2)


def _equity_session(asset, session_clock=None):
    """Only a timeout permits using the listed instrument's clock. Neither clock supplies execution prices."""
    zone = ZoneInfo('America/New_York')
    try:
        clock, evidence = equity_clock() if session_clock is None else session_clock.result()
    except (TimeoutError, URLError) as exc:
        if hasattr(exc, 'code') or not isinstance(getattr(exc, 'reason', exc), TimeoutError):
            raise
        try:
            clock, evidence = get('https://query1.finance.yahoo.com/v8/finance/chart/' + asset + '?range=1d&interval=1m')
            chart = json.loads(clock)['chart']
            row, = chart['result']
            meta = row['meta']
            period = meta['currentTradingPeriod']['regular']
            trade = meta['regularMarketTime']
            times, prices = row['timestamp'], row['indicators']['quote'][0]['close']
            start, end = period['start'], period['end']
            known = utc(evidence['received_at']).astimezone(zone)
            if (chart.get('error') or meta['symbol'] != asset or meta['currency'] != 'USD'
                    or meta['instrumentType'] not in ('EQUITY', 'ETF') or meta['exchangeTimezoneName'] != zone.key
                    or meta['dataGranularity'] != '1m' or meta['range'] != '1d'
                    or not all(type(t) is int for t in (start, end, trade, times[-1]))
                    or not start <= trade <= known.timestamp() < end or known.timestamp() - trade > 60
                    or len(times) != len(prices) or not start <= times[-1] <= trade or times[-1] // 60 != trade // 60
                    or type(prices[-1]) not in (float, int) or not 0 < prices[-1] < float('inf')):
                raise ValueError('missing current regular trade')
            opens, closes = (datetime.fromtimestamp(t, zone) for t in (start, end))
        except ERRORS as gap:
            raise ValueError('Nasdaq timed out and no current regular-session trade was verified for ' + asset) from gap
        source = {'primary': NASDAQ_CLOCK, 'primary_gap': 'NASDAQ_TIMEOUT', 'trade_at': timestamp(trade)}
    else:
        data = json.loads(clock)['data']
        if data['mrktStatus'].casefold() not in ('open', 'u.s. trading session'):
            raise ValueError('US regular market is closed; keep its last price for valuation only')
        opens, closes = (datetime.strptime(data[key], '%b %d, %Y %I:%M %p ET').replace(tzinfo=zone)
                         for key in ('marketOpeningTime', 'marketClosingTime'))
        source = {}
    now = utc().astimezone(zone)
    if (now.weekday() >= 5 or not opens.date() == now.date() == closes.date()
            or not opens <= utc(evidence['received_at']) <= now < closes
            or opens < now.replace(hour=9, minute=30, second=0, microsecond=0)
            or closes > now.replace(hour=16, minute=0, second=0, microsecond=0)):
        raise ValueError('US regular market is closed; keep its last price for valuation only')
    return {'open': stamp(opens), 'close': stamp(closes), 'source': evidence['url'],
            'known_at': evidence['received_at'], 'original': clock, **source}


def equity_book(asset, *, session_clock=None):
    from websocket import create_connection, WebSocketException

    if not re.fullmatch('[A-Z][A-Z0-9.-]{0,15}', asset):
        raise ValueError('invalid listed security')
    session = _equity_session(asset, session_clock)
    route = 'nbstream.binance.com/equity/stream?streams=' + asset + '@quote'
    start = stamp()
    try:
        ws = create_connection('wss://' + route, timeout=6)
        try:
            raw = ws.recv()
        finally:
            ws.close()
    except (WebSocketException, TimeoutError) as exc:
        raise ValueError('native equity order book unavailable') from exc
    received = stamp()
    frame = json.loads(raw)
    quote = frame.get('data') if isinstance(frame, dict) else None

    def positive(value):
        try:
            amount = Decimal(str(value))
            return amount.is_finite() and amount > 0
        except ArithmeticError:
            return False

    if (not isinstance(quote, dict) or frame.get('stream') != asset + '@quote'
            or quote.get('s') != asset or quote.get('e') != 'quote'
            or quote.get('src') not in ('BBO', 'NBBO') or type(quote.get('T')) != int or type(quote.get('E')) != int
            or not millis(session['open']) <= quote['T'] <= quote['E'] <= millis(received) < millis(session['close'])
            or millis(received) - quote['T'] > 60_000
            or not positive(quote.get('ap')) or not positive(quote.get('as'))):
        raise ValueError('wait for this security’s live regular-session native BBO and ask size')
    return raw, {
        'url': 'https://' + route,
        'transport': 'wss',
        'requested_at': start,
        'received_at': received,
        'regular_session': session,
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


def equity_mark_url(symbol):
    return 'https://query1.finance.yahoo.com/v8/finance/chart/' + symbol + '?interval=1d&range=5d'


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
                url = equity_mark_url(unit)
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
