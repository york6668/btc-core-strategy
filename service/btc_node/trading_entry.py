"""Resolve a registered observation and compare the marginal original-weight basket to cash."""
from datetime import date, datetime, timezone, time
from zoneinfo import ZoneInfo
from urllib.parse import parse_qs, urlsplit
import json
import re
from decimal import Decimal

from .codec import Conflict, millis, utc
from .binance_ledger import current_spot_fee, received_fee_known
from . import trading_decisions as dec


def term(text, value):
    return re.search(r'(?<![A-Za-z0-9_])' + re.escape(value) + r'(?![A-Za-z0-9_])', text, re.I)


def number(value, label):
    return dec._decimal(value, label)


def observed(db, raw, valuation, at, after, *, execution_basis=None):
    if not isinstance(raw, dict):
        raise ValueError('provide the observed product record from the frozen market')
    source = raw.get('source')
    if (not isinstance(source, dict) or source.get('type') not in ('BLOB', 'OBSERVATION')
            or source not in valuation.get('evidence', ()) and not (
                execution_basis and source.get('type') == 'BLOB' and 'sample' not in source
                and (db.metadata('trading.public.' + source['digest'].removeprefix('sha256:')) or {}).get('execution_basis') == execution_basis)):
        raise Conflict('use the frozen valuation source or a native execution quote bound to this run and market')
    if source.get('type') == 'BLOB' and 'sample' not in source:
        meta = db.metadata('trading.public.' + source['digest'].removeprefix('sha256:')) or {}
        if meta.get('direct_book_receipt') and (not meta.get('valid_until') or millis(meta['valid_until']) <= millis(at)):
            raise Conflict('the quoted book expired or was replaced; use the current quote for this instrument')
    quote = dec._text(raw.get('quote'), 'verbatim product observation')
    timing = dec._quoted_observation(db, source, quote, with_time=True)
    if not timing or not after < timing['observed_ms'] <= timing.get('known_ms', millis(at)) <= millis(at):
        raise Conflict('use an observation made after registration and known by this assessment')
    return {'source': source, 'quote': quote, **timing}


def _equity_filters(row, asset):
    from .binance_spot import equity_rule
    if row.get('symbol') != asset or row.get('tradability') != 'BUY_SELL':
        raise Conflict('this listed security is not open for two-way trading')
    _, row = equity_rule(row)
    step = row['stepSize'] if row['fractionable'] else '1'
    return {'LOT_SIZE': {'stepSize': step, 'minQty': row['minQty'], 'maxQty': row['maxQty']},
            'NOTIONAL': {'minNotional': row['minNotional'], 'maxNotional': row['maxNotional']}}


def equity_rules(db, ref, asset, at, *, funds=None):
    source = ref.get('source') or {}
    digest = source.get('digest', '').removeprefix('sha256:')
    if source.get('type') != 'BLOB' or source.get('sample') or not db.metadata('trading.public.' + digest):
        raise Conflict('bind the original regular-session trading rules for this security')
    stored = db.value(digest)
    url = urlsplit(stored['url'])
    quote = dec._text(ref.get('quote'), 'original per-security trading rules')
    if url.scheme != 'https' or millis(stored['known_at']) > millis(at) or quote not in stored['content']:
        raise Conflict('the cited rules must be known at the time of sizing')
    if url.hostname == 'api.binance.com' and url.path == '/sapi/v1/equity/market/exchangeInfo':
        data = json.loads(stored['content'])
        if (data.get('timezone') != 'UTC' or parse_qs(url.query).get('symbol', [asset]) != [asset]
                or not isinstance(data.get('symbols'), list)):
            raise Conflict('use the original UTC exchange information for this ticker')
        row, = (r for r in data['symbols'] if r.get('symbol') == asset)
        return _equity_filters(row, asset)
    if (url.hostname != 'www.binance.com' or not url.path.endswith('/trade-parameters')
            or parse_qs(url.query).get('biz') != ['stocks']):
        raise Conflict('use the stock trading parameters published by the execution venue')
    header = ref.get('header', '')
    if header not in stored['content'] or not re.search(r'Min\. Order Size.*Max\. Order Size.*Min\. Price Movement.*Min\. Amount Movement', header, re.I):
        raise Conflict('bind the headings of the native stock parameters table')
    cells = quote.strip().strip('|').split('|') if '|' in quote else quote.strip().split('\t')
    if (len(cells) < 5 or cells[0].strip() != asset
            or not re.search(r'^[ \t]*' + re.escape(quote) + r'[ \t]*\r?$', stored['content'], re.M)):
        raise Conflict('quote the complete row for this listed security')
    # Some rendered stock tables express the order limits and tick in USDC
    # while the native quote and execution are USD. Keep those bounds indicative.
    if any(term(cell, 'USDC') for cell in cells[1:5]):
        values = []
        for cell, unit in zip(cells[1:5], ('USDC', 'USDC', 'USDC', asset)):
            match = re.fullmatch(r'\s*(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s+' + re.escape(unit) + r'\s*', cell)
            if not match:
                raise Conflict('verify the USDC bounds, price tick and share step separately')
            values.append(Decimal(match[1].replace(',', '') + (match[2] or '')))
        low, high, tick, step = values
        if not 0 < low <= high or min(tick, step) <= 0:
            raise Conflict('verify positive, ordered stock parameters')
        fx, marks = valuation_conversion(funds or {}, 'USDC', 'USD', at)
        return {'LOT_SIZE': {'stepSize': dec._amount_text(step)},
                'NOTIONAL': {'minNotional': dec._amount_text(low * fx), 'maxNotional': dec._amount_text(high * fx)},
                'indicative': {'currency': 'USDC', 'tickSize': dec._amount_text(tick), 'fx': marks['USDC']}}
    filters = {}
    for cell, field in zip(cells[1:5], ('min', 'max', 'price', 'step')):
        m = re.fullmatch(r'\s*(?:\$\s*)?([\d,]+(?:\.\d+)?)\s*(USD|Shares?|'+re.escape(asset)+r')?\s*', cell, re.I)
        if not m:
            raise Conflict('the native trading parameter needs its numeric value and unit')
        value = dec._amount_text(number(m[1].replace(',', ''), 'stock parameter'))
        in_usd = '$' in cell or (m[2] or '').upper() == 'USD'
        if field in ('min', 'max') and in_usd:
            filters.setdefault('NOTIONAL', {})[field + 'Notional'] = value
        elif field in ('min', 'max') and m[2]:
            filters.setdefault('LOT_SIZE', {})[field + 'Qty'] = value
        elif field == 'price':
            filters['PRICE_FILTER'] = {'tickSize': value}
        elif field == 'step' and not in_usd and Decimal(value) > 0:
            filters.setdefault('LOT_SIZE', {})['stepSize'] = value
        else:
            raise Conflict('the trading row must distinguish share quantities from USD values')
    return filters


def _spot_limit_filters(rows):
    """Match the order simulated by order_fill. MARKET_LOT_SIZE is only for market orders."""
    filters = {row['filterType']: row for row in rows}
    if (len(filters) != len(rows) or not {'LOT_SIZE', 'PRICE_FILTER'} <= filters.keys()
            or not {'NOTIONAL', 'MIN_NOTIONAL'} & filters.keys()):
        raise Conflict('incomplete or ambiguous rules for a spot limit order')
    lot, price = filters['LOT_SIZE'], filters['PRICE_FILTER']
    if not (0 < number(lot.get('minQty'), 'minimum quantity') <= number(lot.get('maxQty'), 'maximum quantity')
            and number(lot.get('stepSize'), 'quantity step') > 0):
        raise Conflict('a spot limit order requires its actual lot bounds and step')
    low, high = (number(price.get(k), k) for k in ('minPrice', 'maxPrice'))
    number(price.get('tickSize'), 'price tick')  # Explicit zero disables this price rule.
    if high and low > high:
        raise Conflict('inconsistent price bounds')
    for key in ('MIN_NOTIONAL', 'NOTIONAL'):
        if key in filters:
            floor = number(filters[key].get('minNotional'), 'minimum notional')
            if key == 'NOTIONAL' and number(filters[key].get('maxNotional'), 'maximum notional') < floor:
                raise Conflict('inconsistent notional bounds')
    return filters


class StaleSellAverage(Conflict):
    """A current response need not include a recent trade."""

    def __init__(self, minutes, last_ms, depth_ms):
        super().__init__('verify a recent trade in the average used for the sell limit')
        self.gap = {'reason': 'STALE_AVERAGE_TRADE', 'avg_minutes': minutes,
                    'last_trade_ms': last_ms, 'depth_requested_ms': depth_ms,
                    'outside_average_window': depth_ms - last_ms > minutes * 60_000}


def verify_sale_prices(receipt, pair, filters, open_count, limit, worst, best):
    """Check the submitted limit and every crossing bid, which have different price rules."""
    base = 'https://api.binance.com/api/v3/'
    depth = millis(receipt['requested_at'])
    info = receipt['exchange_info']
    if not depth - 60_000 <= millis(info['requested_at']) <= millis(info['received_at']) <= depth:
        raise Conflict('the spot rules must be current at the time of the book')
    instrument, = json.loads(info['content'])['symbols']
    if (info['url'] != base + 'exchangeInfo?symbol=' + pair or instrument['symbol'] != pair
            or instrument.get('isSpotTradingAllowed') is not True
            or _spot_limit_filters(instrument['filters']) != filters):
        raise Conflict('verify the same open spot instrument and its actual order rules')
    ceiling = filters.get('MAX_NUM_ORDERS')
    if type(open_count) is not int or open_count < 0 or (ceiling is not None and (
            type(ceiling.get('maxNumOrders')) is not int or open_count >= ceiling['maxNumOrders'])):
        raise Conflict('verify the available order slots for this pair')
    checks = [millis(info['requested_at'])]
    proof = receipt.get('sell_rules') or {}

    def read(route):
        part = proof.get(route) or {}
        url = base + route + '?symbol=' + pair + ('&limit=1' if route == 'trades' else '')
        if (part.get('url') != url or not part.get('requested_at') or not part.get('received_at')
                or not millis(info['received_at']) <= millis(part['requested_at']) <= millis(part['received_at']) <= depth):
            raise Conflict('capture current sell rules for the same pair using book_quote with sell=true')
        return json.loads(part['content'])

    def price(route, raw, when):
        if (type(when) is not int or not depth - 60_000 <= when <= millis(proof[route]['received_at'])
                or number(raw, route) <= 0):
            raise Conflict('verify the price and original time for ' + route)
        checks.append(when)
        return number(raw, route)

    def inside(rule, prefix, ref, low, high, *, optional=False):
        for suffix, current in (('Down', low), ('Up', high)):
            field = prefix + suffix
            if optional and field not in rule:
                continue
            factor = number(rule.get(field), field)
            if factor <= 0 or (current < ref * factor if suffix == 'Down' else current > ref * factor):
                raise Conflict('the adopted sell limit or an executable bid violates ' + field)

    ref = read('referencePrice')
    if proof['referencePrice'].get('status') == 400 and ref.get('code') == -2043:
        reference = None
    elif ref.get('symbol') == pair and 'referencePrice' in ref:
        reference = (None if ref['referencePrice'] is None else
                     price('referencePrice', ref['referencePrice'], ref.get('timestamp')))
    else:
        raise Conflict('verify the exchange reference price for this pair')
    group, = read('executionRules')['symbolRules']
    rules = group['rules']
    if (group['symbol'] != pair or not isinstance(rules, list) or len(rules) > 1
            or any(r.get('ruleType') != 'PRICE_RANGE' for r in rules)):
        raise Conflict('verify the actual taker execution rules for this pair')
    if rules and reference is not None:
        inside(rules[0], 'askLimitMult', reference, worst, best, optional=True)
    for kind, prefix in (('PERCENT_PRICE', 'multiplier'), ('PERCENT_PRICE_BY_SIDE', 'askMultiplier')):
        if kind not in filters:
            continue
        rule = filters[kind]
        window = rule.get('avgPriceMins')
        benchmark = reference
        if benchmark is None:
            if type(window) is not int or window < 0:
                raise Conflict('verify the exchange averaging window')
            if window:
                average = read('avgPrice')
                if type(average.get('mins')) is not int or average['mins'] != window:
                    raise Conflict('the weighted average must cover the exact exchange filter window')
                last_trade = average.get('closeTime')
                if (type(last_trade) is int and 0 < last_trade < depth - 60_000
                        and last_trade <= millis(proof['avgPrice']['received_at'])
                        and number(average.get('price'), 'avgPrice') > 0):
                    raise StaleSellAverage(window, last_trade, depth)
                benchmark = price('avgPrice', average['price'], last_trade)
            else:
                trade, = read('trades')
                benchmark = price('trades', trade['price'], trade.get('time'))
        inside(rule, prefix, benchmark, limit, limit)
    return min(checks) + 60_000


def equity_hours(at):
    # A necessary condition only. A real session receipt is still required for execution.
    local = utc(at).astimezone(ZoneInfo('America/New_York'))
    return local.weekday() < 5 and time(9, 30) <= local.time() < time(16)


def spot_depth(record, receipt, asset, currency, *, price=None):
    pair = asset + currency
    endpoint = urlsplit(receipt.get('url', ''))
    info = receipt.get('exchange_info') or {}
    if (endpoint.scheme != 'https' or endpoint.netloc != 'api.binance.com' or endpoint.path != '/api/v3/depth'
            or parse_qs(endpoint.query).get('symbol') != [pair]
            or not receipt.get('received_at') or not receipt.get('requested_at')
            or not 0 <= millis(receipt['received_at']) - millis(receipt['requested_at']) <= 60_000
            or info.get('url') != 'https://api.binance.com/api/v3/exchangeInfo?symbol=' + pair):
        raise Conflict('use the native depth and instrument rules captured for this pair')
    rows = json.loads(info['content'])['symbols']
    if (len(rows) != 1 or rows[0]['symbol'] != pair or rows[0]['baseAsset'] != asset or rows[0]['quoteAsset'] != currency
            or rows[0]['status'] != 'TRADING' or 'LIMIT' not in rows[0]['orderTypes']):
        raise Conflict('the execution rules do not belong to the open spot pair')
    asks = record['asks']
    prices = [number(level[0], 'native ask') for level in asks]
    bid_prices = [number(level[0], 'native bid') for level in record.get('bids', ())]
    if (bid_prices != sorted(set(bid_prices), reverse=True) or any(number(q, 'native bid quantity') <= 0 for _, q in record.get('bids', ()))
            or not prices or prices[0] <= 0 or (price is not None and prices[0] != price)
            or prices != sorted(set(prices))
            or any(number(level[1], 'native ask quantity') <= 0 for level in asks)):
        raise Conflict('use the ordered price and quantity levels from the native book')
    return dict(observed_ms=millis(receipt['requested_at']), quantity=asks[0][1], asks=asks,
                 filters=_spot_limit_filters(rows[0]['filters']), bids=record.get('bids', []),
                 update_id=record['lastUpdateId'])


def ask(db, raw, valuation, asset, at, after, *, execution_basis=None, funds=None):
    proof = observed(db, raw, valuation, at, after, execution_basis=execution_basis)
    if proof['source'] not in valuation.get('evidence', ()):
        proof['execution_basis'] = execution_basis
    currency = dec._text(raw.get('currency'), 'actual quote currency')
    price = number(raw.get('price'), 'executable offer')
    if raw.get('asset') != asset or not re.fullmatch(r'[A-Z][A-Z0-9]{1,9}', currency) or price <= 0:
        raise Conflict('the quoted product and its unit must match the order leg')
    quote = proof['quote']
    try:
        record = json.loads(quote)
    except ValueError:
        record = None
    venue = {}
    if proof['source']['type']=='BLOB' and not proof['source'].get('sample'):
        native = db.value(proof['source']['digest'].removeprefix('sha256:'))
        venue = native if isinstance(native,dict) else {}
    endpoint = urlsplit(venue.get('url',''))
    native_feed = endpoint.hostname == 'nbstream.binance.com' and endpoint.path.startswith('/equity/')
    documented_feed = (endpoint.hostname == 'developers.binance.com' and endpoint.path.endswith('/ws-streams/market-streams')
                       and 'wss://nbstream.binance.com/equity/stream?streams=' in venue.get('source', '')
                       and asset + '@quote' in venue.get('source', ''))
    if isinstance(record, dict) and (native_feed or documented_feed):
        frame = record.get('data',record)
        if (not isinstance(frame,dict) or frame.get('e')!='quote' or frame.get('s')!=asset or currency!='USD'
                or record.get('stream',asset+'@quote')!=asset+'@quote' or frame.get('src') not in ('BBO','NBBO')
                or type(frame.get('T'))!=int or type(frame.get('E'))!=int or frame['T']>frame['E']
                or frame['E']>millis(at) or frame.get('ap') is None or number(frame['ap'],'native ask')!=price
                or number(frame.get('as'),'native ask size')<=0):
            raise Conflict('use the native equity BBO, its shares and original source quote time')
        offer_at = datetime.fromtimestamp(frame['T']/1000,timezone.utc).astimezone(ZoneInfo('America/New_York'))
        assess_at = utc(at).astimezone(offer_at.tzinfo)
        if (offer_at.date() != assess_at.date() or not equity_hours(at)
                or not time(9, 30) <= offer_at.time() < time(16)):
            raise Conflict('use a fresh native equity quote from the current regular session')
        meta=db.metadata('trading.public.'+proof['source']['digest'].removeprefix('sha256:')) or {}
        session=(meta.get('direct_book_receipt') or {}).get('regular_session') or {}
        receipt = meta.get('direct_book_receipt') or {}
        verified = bool(session and receipt.get('transport') == 'wss' and receipt.get('url') == venue.get('url')
                        and endpoint.path == '/equity/stream' and parse_qs(endpoint.query).get('streams') == [asset + '@quote']
                        and millis(session['open']) <= frame['T'] <= millis(at) < millis(session['close']))
        proof.update(observed_ms=frame['T'],quantity=dec._amount_text(number(frame['as'],'ask shares')),session_verified=verified)
        info = receipt.get('equity_info')
        if info:
            from .binance_portfolio import EQUITY_PATH
            if (not verified or info.get('listed') is not True
                    or info.get('url') != 'https://api.binance.com' + EQUITY_PATH + '?symbol=' + asset
                    or not execution_basis or meta.get('execution_basis') != execution_basis
                    or millis(info['known_at']) > millis(receipt['requested_at'])
                    or receipt.get('received_at') != venue.get('known_at') or quote != venue['content'].strip()):
                raise Conflict('bind this equity rule to the current native order book')
            proof.update(filters=_equity_filters(info.get('symbol') or {}, asset), rules_source=proof['source'])
        elif raw.get('rules'):
            proof.update(filters=equity_rules(db, raw['rules'], asset, at, funds=funds), rules_source=raw['rules']['source'])
    elif isinstance(record, dict) and 'asks' in record:
        receipt = (db.metadata('trading.public.' + proof['source']['digest'].removeprefix('sha256:')) or {}).get('direct_book_receipt') or {}
        if (quote != venue.get('content') or receipt.get('url') != venue.get('url')
                or receipt.get('received_at') != venue.get('known_at')):
            raise Conflict('the observed depth, request and original source must agree')
        proof.update(spot_depth(record, receipt, asset, currency, price=price))
    elif isinstance(record, dict):
        pair = record.get('symbol', record.get('asset'))
        unit = record.get('currency', record.get('quoteAsset'))
        pair_matches = pair == asset and unit == currency or pair == asset + currency and unit in (None, currency)
        value = record.get('askPrice', record.get('ask'))
        if not pair_matches or value is None or number(value, 'quoted offer') != price:
            raise Conflict('the source row does not quote this product, currency and ask together')
        if (record.get('tradable') is False or record.get('marketState') in ('CLOSED', 'HALTED') or
                record.get('productType', 'SPOT').upper() not in ('SPOT', 'STOCK', 'ETF', 'EQUITY', 'TOKENIZED_STOCK')):
            raise Conflict('the original quote is not tradeable')
        event_time = record.get('quoteTime', record.get('observed_at'))
        if event_time:
            proof['observed_ms'] = event_time if type(event_time) is int else millis(event_time)
        elif proof['source']['type'] == 'BLOB' and (endpoint.hostname == 'api.binance.com' or record.get('marketState') != 'LIVE'):
            meta = db.metadata('trading.public.' + proof['source']['digest'].removeprefix('sha256:')) or {}
            receipt = meta.get('direct_book_receipt') or {}
            if (endpoint.hostname!='api.binance.com' or endpoint.path!='/api/v3/ticker/bookTicker'
                    or parse_qs(endpoint.query).get('symbol')!=[asset+currency] or receipt.get('url')!=venue.get('url')
                    or receipt.get('received_at')!=venue.get('known_at') or not receipt.get('requested_at')
                    or not 0<=millis(receipt['received_at'])-millis(receipt['requested_at'])<=60_000):
                raise Conflict('bind the venue quote time or a direct live order-book request receipt')
            proof['observed_ms']=millis(receipt['requested_at'])
        if record.get('askQty') is not None:
            size=number(record['askQty'],'native ask size')
            if size<=0: raise Conflict('the original ask has no executable size')
            proof['quantity']=dec._amount_text(size)
    else:
        # Use one quoted market line. A bid, model price or another side in a different clause cannot supply the ask.
        n = r'([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)'
        side = r'(?:\b(?:best\s+)?ask(?:Price)?\b|\boffer\b|卖一(?:价)?|賣一(?:價)?|卖盘报价)'
        unit = {'USD': r'(?:\bUSD\b|美元|US\$)', 'HKD': r'(?:\bHKD\b|港元|港币|HK\$)'}.get(currency, re.escape(currency) + r'(?![A-Z])')
        ok = False
        for line in re.split(r'[\n;；。|]', quote):
            if not term(line, asset) or not re.search(unit, line, re.I):
                continue
            if re.search(r'情景|假设|收盘|闭市|延迟|期权|永续|期货|模型|预计|模拟|scenario|hypothetical|closed|delayed|futures?|perpetual|options?|prior close', line, re.I):
                continue
            # Exclude records mixing products or currencies on a single line.
            other_units = {u.upper() for u in re.findall(r'\b(?:USD[CT]?|HKD|CNY|EUR|JPY|GBP)\b', line, re.I)}
            if other_units - {currency}: continue
            values = re.findall(side + r'\s*[:=：]?\s*(?:' + unit + r'\s*)?\$?\s*' + n, line, re.I)
            if len(values) == 1 and Decimal(values[0].replace(',', '')) == price:
                prefix = re.split(side, line, maxsplit=1, flags=re.I)[0]
                identifiers = re.findall(r'(?<![A-Za-z0-9_])([A-Z][A-Z0-9.]{1,11})(?![A-Za-z0-9_])', prefix)
                if set(identifiers) <= {asset, currency, 'BBO', 'NBBO', 'ETF', 'NYSE', 'NASDAQ', 'UTC'}:
                    ok = True
        stamp = re.search(r'\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)', quote)
        if stamp:
            proof['observed_ms'] = millis(stamp[0])
        elif proof['source']['type'] == 'BLOB' and not re.search(r'\blive\b|实时盘口|实时卖一', quote, re.I):
            raise Conflict('the offer needs its original market time or an explicitly live venue observation')
        if not ok:
            raise Conflict('quote one executable ask with its actual symbol, side, numeric price and currency')
    if not after < proof['observed_ms'] <= millis(at):
        raise Conflict('use the quote event time, not the retrieval time of an older price')
    # Market quotes cannot be carried across sessions or reused after the order book has gone stale.
    if millis(at) - proof['observed_ms'] > 15 * 60_000:
        raise Conflict('refresh the executable quotes for the decision window')
    return {**proof, 'asset': asset, 'currency': currency, 'price': dec._amount_text(price)}


def economic_test(raw, criterion):
    if not isinstance(raw, dict):
        raise ValueError('define the measurable metric, unit, consecutive quarters and direction in the watch')
    metric = dec._text(raw.get('metric'), 'reported economic metric')
    unit = dec._text(raw.get('unit'), 'unit of the reported economic series')
    periods, direction = raw.get('quarters'), raw.get('direction')
    if direction in ('AT_LEAST', 'AT_MOST'):
        threshold = dec._decimal(raw.get('threshold'), 'metric threshold', signed=True)
        comparator = r'至少|达到|不低于|at least|>=' if direction == 'AT_LEAST' else r'至多|不高于|低至|at most|<='
        if (metric not in criterion or not re.search(comparator, criterion, re.I)
                or not re.search(re.escape(dec._amount_text(threshold)) + r'\s*' + re.escape(unit), criterion)):
            raise ValueError('the metric, direction, threshold and unit must match the registered economic condition')
        return {'metric': metric, 'unit': unit, 'direction': direction, 'threshold': dec._amount_text(threshold)}
    directions = {'RISING': r'回升|上升|增长|升高|改善|ris(?:e|ing)|increas|improv',
                  'FALLING': r'下降|回落|下行|降低|fall|declin|decreas'}
    if (metric not in criterion or direction not in directions or not re.search(directions[direction], criterion, re.I)
            or type(periods) is not int or periods < 1 or periods > 12):
        raise ValueError('bind the metric and sequence direction to the registered economic criterion')
    count = re.search(r'(\d+|一|两|二|三|四|五|六|七|八|九|十|十一|十二)\s*(?:个)?(?:季度|季|quarters?)', criterion, re.I)
    numerals = dict(zip('一二三四五六七八九', range(1,10)), 两=2, 十=10, 十一=11, 十二=12)
    if not count or int(numerals.get(count[1], count[1])) != periods:
        raise ValueError('the tested duration must match the registered number of quarters')
    return {'metric': metric, 'unit': unit, 'direction': direction, 'quarters': periods}


def economics(db, raw, valuation, entry, at, after, *, require_met=True):
    test = economic_test(entry.get('test'), entry['criterion'])
    rows = raw.get('periods') if isinstance(raw, dict) else None
    if not isinstance(raw, dict) or raw.get('asset') != entry['asset'] or not isinstance(rows, list) or len(rows) != test.get('quarters', 0) + 1:
        raise Conflict('show a baseline and the complete registered sequence of economic periods')
    previous_period = previous_value = None
    meets_entry = True
    accepted = []
    for item in rows:
        proof = observed(db, item, valuation, at, 0)
        period = re.fullmatch(r'(\d{4})-Q([1-4])', str(item.get('period')))
        value = dec._decimal(item.get('value'), 'reported metric', signed=True)
        if not period:
            raise ValueError('identify the reported quarter as YYYY-Qn')
        year, quarter = int(period[1]), int(period[2])
        index = year * 4 + quarter
        end = date(year + (quarter == 4), 1 if quarter == 4 else quarter * 3 + 1, 1)
        if end > utc(at).date():
            raise Conflict('a completed economic period must precede the decision')
        # One publisher record must identify the product, metric, period and its own value with unit.
        pattern = (re.escape(test['metric']) + r'[\s:=：,]*([+-]?\d+(?:\.\d+)?)\s*' + re.escape(test['unit']))
        quote = proof['quote']
        matches = re.findall(pattern, quote)
        if (not term(quote, entry['asset']) or item['period'] not in quote or len(matches) != 1
                or Decimal(matches[0]) != value or re.search(r'forecast|estimate|预计|预测|情景', quote, re.I)):
            raise Conflict('the cited period does not establish the actual registered economic metric')
        if ('threshold' in test and (value < Decimal(test['threshold']) if test['direction'] == 'AT_LEAST'
                                      else value > Decimal(test['threshold']))):
            meets_entry = False
        if previous_period is not None:
            if index != previous_period + 1:
                raise Conflict('supply consecutive economic periods for the registered direction')
            if value <= previous_value if test['direction'] == 'RISING' else value >= previous_value:
                meets_entry = False
        accepted.append({**proof, 'period': item['period'], 'value': dec._amount_text(value)})
        previous_period, previous_value = index, value
    last = accepted[-1]
    if last['source']['type'] == 'BLOB':
        published = rows[-1].get('published_at')
        if not isinstance(published, str) or published not in last['quote'] or millis(published) > last['observed_ms']:
            raise Conflict('the final economic period needs its original publication time, independently of quote capture')
        last['published_at'] = published
    if (millis(last['published_at']) if last.get('published_at') else last['observed_ms']) <= after:
        raise Conflict('the last reported observation predates the registered economic entry')
    if require_met and not meets_entry:
        raise Conflict('the economic observations do not satisfy the registered threshold or direction')
    result = {'asset': entry['asset'], 'test': test, 'periods': accepted}
    return result if require_met else {**result, 'entry_met': meets_entry}


def value_supported(passage, amount, unit):
    from .trading_topup import quotes_price
    for clause in re.split(r'[。；;\n]', passage):
        if (re.search(r'持有价值|内在价值|合理价值|公允价|估值中枢|保守价值|可回收价值|合理价|价值区间|fair value|intrinsic|holding value|recoverable', clause, re.I)
                and quotes_price(clause, amount, unit)):
            return True
    return False


def expired_value(estimate, at):
    return any(estimate.get(k) and millis(estimate[k]) <= millis(at) for k in ('valid_until', 'checkpoint'))


def cash_holding_period(estimates, assumptions, *, recovery=False):
    """Use one frozen investment period for the basket and the cash alternative."""
    if recovery and any(e.get('checkpoint') for e in estimates):
        checkpoints = {e.get('checkpoint') for e in estimates}
        if None in checkpoints or len(checkpoints) != 1:
            return None, None
        return '检查点 ' + checkpoints.pop(), None
    label, days = assumptions.get('horizon'), assumptions.get('horizon_days')
    if days is not None and (type(days) is not int or days <= 0):
        raise ValueError('give a positive calendar-day count for the cash comparison')
    labels = {e.get('horizon') for e in estimates}
    if not estimates or None in labels:
        return label, days
    clocks = []
    for estimate in estimates:
        n = estimate.get('horizon_days')
        if n is None:
            literal = re.fullmatch(r'(?:自|从)[^，。；,;\n]*起\s*([1-9]\d*)\s*(?:个自然日|天|日)(?:[，。；,;].*)?', estimate['horizon'])
            n = int(literal[1]) if literal else None
        clocks.append(n)
    recorded = set(clocks) - {None}
    if len(recorded) > 1 or recorded and days is not None and days not in recorded:
        raise Conflict('the cash comparison must use the same calendar days as the frozen basket')
    if len(labels) != 1 and (None in clocks or not recorded):
        return None, days
    if recorded:
        days = recorded.pop()
    frozen = next(iter(labels)) if len(labels) == 1 else str(days) + ' 天'
    if label is not None and label != frozen and label not in labels:
        raise Conflict('use the period of the frozen basket: ' + frozen)
    return frozen, days


def order_fill(offer, principal, weight, funds, currency):
    """Price a marketable limit at the last required ask, preserving any cash below one lot."""
    if offer['currency'] == currency:
        rate = Decimal(1)
    else:
        mark = funds.get('valuation_fx', {})
        source = '1' if currency == 'USD' else (mark.get(currency) or {}).get('price_usd')
        target = '1' if offer['currency'] == 'USD' else (mark.get(offer['currency']) or {}).get('price_usd')
        if not source or not target:
            return {'covered': False, 'gap': '兑换计价待核'}
        rate = Decimal(source) / Decimal(target)
    target = principal * Decimal(str(weight)) / 100 * rate
    if target <= 0 or not offer.get('quantity'):
        return {'covered': False, 'gap': '可成交数量待核'}
    levels = [(Decimal(p), Decimal(q)) for p, q in offer.get('asks', [(offer['price'], offer['quantity'])])]
    filters = offer.get('filters', {})
    lot = filters.get('LOT_SIZE', {})
    step = Decimal(lot.get('stepSize', '0'))
    remaining, quantity, affordable = target, Decimal(0), Decimal(0)
    for price, available in levels:
        if remaining <= available * price:
            quantity += remaining / price
            remaining = Decimal(0)
        else:
            remaining -= available * price
            quantity += available
        if step:
            # A higher limit can require more reserved cash for units already available at a lower limit.
            affordable = max(affordable, min(quantity, target / price))
        if not remaining:
            break
    # Only a further whole lot affordable at the last limit requires deeper offers.
    # Better fills release cash after execution, not while the limit is reserved.
    if remaining and (not step or target >= (quantity // step + 1) * step * price):
        return {'covered': False, 'gap': '可见卖盘不足', 'visible_notional': dec._amount_text(target - remaining)}
    if step:
        quantity = (affordable // step) * step
    fill = quantity_fill(filters, levels, quantity)
    if not fill['covered']:
        return fill
    spend = Decimal(fill['notional'])
    return {**fill, 'quantity': dec._amount_text(quantity), 'vwap': dec._amount_text(spend / quantity),
            'unspent': dec._amount_text(max(Decimal(0), target - spend)), 'currency': offer['currency']}


def quantity_fill(filters, levels, quantity, *, sell=False):
    """Price a fixed limit order against already validated levels on the selected side."""
    lot = filters.get('LOT_SIZE', {})
    step = Decimal(lot.get('stepSize', '0'))
    if (quantity <= 0 or (step and quantity % step) or quantity < Decimal(lot.get('minQty', '0'))
            or (Decimal(lot.get('maxQty', '0')) and quantity > Decimal(lot['maxQty']))):
        return {'covered': False, 'gap': '数量不符交易步长或数量限额'}
    pending, spend, count = quantity, Decimal(0), 0
    for price, available in levels:
        take = min(pending, available)
        spend += take * price
        pending -= take
        count += 1
        if pending <= 0:
            break
    if pending > 0:
        return {'covered': False, 'gap': '可见买盘不足' if sell else '可见卖盘不足'}
    limit_value = quantity * price
    for f in (filters.get('NOTIONAL', {}), filters.get('MIN_NOTIONAL', {})):
        minimum, maximum = Decimal(f.get('minNotional', '0')), Decimal(f.get('maxNotional', '0'))
        if limit_value < minimum or (maximum and limit_value > maximum):
            failure = {'covered': False, 'gap': '数量取整后不符名义金额限额'}
            if sell:
                below = limit_value < minimum
                boundary = minimum if below else maximum
                show = dec._amount_text
                failure['execution_gap'] = {'reason': 'BELOW_MIN_NOTIONAL' if below else 'ABOVE_MAX_NOTIONAL',
                                            'notional_at_bid': show(limit_value), 'threshold': show(boundary),
                                            'difference': show(abs(limit_value - boundary))}
            return failure
    pf = filters.get('PRICE_FILTER', {})
    tick = Decimal(pf.get('tickSize', '0'))
    if (price < Decimal(pf.get('minPrice', '0')) or (Decimal(pf.get('maxPrice', '0')) and price > Decimal(pf['maxPrice']))
            or (tick and price % tick)):
        return {'covered': False, 'gap': '最末买价不符限价规则' if sell else '最末卖价不符限价规则'}
    return {'covered': True, 'notional': dec._amount_text(spend), 'levels_used': count,
            'worst_bid' if sell else 'worst_ask': dec._amount_text(price)}


def order_depth(offer, principal, weight, funds, currency):
    return order_fill(offer, principal, weight, funds, currency)['covered']


def valuation_conversion(funds, source, target, at):
    """Translate a unit holding value into the actual book currency using the bound account marks."""
    if source == target:
        return Decimal(1), {}
    marks = {}
    for currency in (source, target):
        if currency == 'USD':
            continue
        mark = funds.get('valuation_fx', {}).get(currency) or {}
        if not mark.get('as_of') or millis(mark['as_of']) > millis(at) or Decimal(mark.get('price_usd') or '0') <= 0:
            raise Conflict('a dated account FX mark is required to compare the holding value with the executable offer')
        marks[currency] = mark
    source_usd = Decimal(marks[source]['price_usd']) if source != 'USD' else Decimal(1)
    target_usd = Decimal(marks[target]['price_usd']) if target != 'USD' else Decimal(1)
    return source_usd / target_usd, marks


def _stock_schedule(db, source, at):
    """The stock table now lists only VIP rows. Bind the ordinary tier to its dated Binance notice."""
    digest = source.get('digest', '').removeprefix('sha256:') if isinstance(source, dict) else ''
    if (not digest or source.get('type') != 'BLOB' or 'sample' in source
            or not db.metadata('trading.public.' + digest)):
        raise Conflict('cite the original published US stock fee change')
    notice = db.value(digest)
    url = urlsplit(notice['url'])
    content = re.sub(r'[\s|]+', ' ', notice['content'])
    date = re.search(r'stock trading starting from (\d{4}-\d\d-\d\d \d\d:\d\d) \(UTC\)', content, re.I)
    rows = re.search(r'Platform Fee \(USD\) (Regular User .+?) For each order,', content, re.I)
    if (url.scheme != 'https' or url.hostname != 'www.binance.com'
            or not re.fullmatch('/en/support/announcement/detail/[0-9a-f]{32}', url.path)
            or millis(notice['known_at']) > millis(at) or not date or not rows
            or not re.search(r'U\.S\. Stock Trading Fees', content, re.I)
            or 'whichever is higher' not in content or 'rounded up to two decimal places' not in content):
        raise Conflict('verify the date, standard tier and charging method of the US stock tariff')
    tiers = {}
    row = re.compile(r'(Regular User|VIP \d+) [-–] VIP (\d+) (\d+(?:\.\d+)?)% (\d+(?:\.\d+)?)')
    if row.sub('', rows[1]).strip():
        raise Conflict('verify each published tier in the stock fee schedule')
    for first, last, rate, minimum in row.findall(rows[1]):
        start = 0 if first == 'Regular User' else int(first.split()[1])
        if (start != len(tiers) or not start <= int(last) <= 99
                or (first == 'Regular User') != (start == 0)):
            raise Conflict('verify continuous stock fee tiers')
        for n in range(start, int(last) + 1):
            tiers[n] = Decimal(rate), Decimal(minimum)
    if len(tiers) < 2 or any(r > tiers[0][0] or m > tiers[0][1] for r, m in tiers.values()):
        raise Conflict('verify the ordinary stock tariff against all tiers')
    return date[1], tiers


def _stock_ceiling(evidence, schedule, minimum):
    effective, tiers = schedule
    content = re.sub(r'[\s|]+', ' ', evidence['content'])
    table = re.search(r'Min Fee per Order (.+?) (?:\d+\. )?Currency Conversion', content, re.I)
    if (not table or 'US Stocks Trading Fee Effective from ' + effective + ' (UTC)' not in content
            or utc(evidence['observed_at']) < utc(effective + ':00+00:00')):
        raise Conflict('use a current stock fee table with the same effective date as the notice')
    row = re.compile(r'VIP (\d+) (\d+(?:\.\d+)?)% (\d+(?:\.\d+)?) USD')
    rows = row.findall(table[1])
    if (row.sub('', table[1]).strip() or len(rows) != len(tiers) - 1 or
            {int(i): (Decimal(r), Decimal(m)) for i, r, m in rows} != {k: v for k, v in tiers.items() if k}):
        raise Conflict('the stock fee table and published tiers disagree or are incomplete')
    return tiers[0][0] if minimum == tiers[0][1] else None


def fee_terms(db, raw, weights, funds, currency, at, *, execution_basis=None):
    """Resolve personal spot rates and dated venue tariffs separately from the executable price."""
    if raw is None:
        return None
    legs = raw.get('legs', {})
    if legs.keys() != weights.keys():
        raise ValueError('identify the fees for every trading leg')
    funding = raw.get('funding_unit', currency)
    if funding not in ('USDC', 'USDT'):
        raise ValueError('identify the stablecoin actually used')
    model = {'funding_unit': funding, 'settlement_currency': currency, 'legs': {}}
    schedule = None
    if 'stock_notice' in raw:
        if not all(item.get('currency') == 'USD' and item.get('basis') != 'MAIN' for item in legs.values()):
            raise Conflict('the stock notice applies to direct USD equities only')
        schedule = _stock_schedule(db, raw['stock_notice'], at)
        model['stock_notice'] = raw['stock_notice']
    for asset, item in legs.items():
        unit = item['currency']
        if unit not in (currency, 'USD'):
            raise Conflict('use the quoted payment currency of the basket')
        if item.get('basis') == 'MAIN':
            actual = funds.get('spot_fees', {}).get(asset + unit, {})
            if not current_spot_fee(actual, at):
                raise Conflict('the synchronized main account has no applicable taker rate for this pair')
            if not received_fee_known(actual):
                raise Conflict('use the verified rate for cost only until the fee asset establishes net quantity')
            model['legs'][asset] = {**actual, 'rate_pct': actual['taker_pct'], 'minimum': '0', 'currency': unit}
            continue
        source, quote = item.get('source') or {}, item.get('quote')
        digest = source.get('digest', '').removeprefix('sha256:')
        if source.get('type') != 'BLOB' or source.get('sample') or not db.metadata('trading.public.' + digest):
            raise Conflict('cite the observed venue tariff for this market')
        evidence = db.value(digest)
        endpoint = urlsplit(evidence['url'])
        path = 'stocks' if unit == 'USD' else 'trading'
        if (endpoint.scheme != 'https' or endpoint.hostname != 'www.binance.com' or not endpoint.path.endswith('/fee/' + path)
                or millis(evidence['known_at']) > millis(at) or not quote or quote not in evidence['content']):
            raise Conflict('bind the original fee table for the execution venue and product')
        rate = number(item['rate_pct'], 'published fee percentage')
        minimum = number(item.get('minimum', '0'), 'per-order minimum')
        if (rate >= 100 or rate not in [Decimal(x) for x in re.findall(r'(\d+(?:\.\d+)?)\s*%', quote)]
                or minimum and minimum not in [Decimal(x or y) for x,y in re.findall(r'(\d+(?:\.\d+)?)\s*USD|\$\s*(\d+(?:\.\d+)?)', quote)]
                or unit == 'USD' and minimum <= 0):
            raise Conflict('identify the percentage and applicable minimum on the dated tariff')
        ceiling = None
        if unit == 'USD':
            # Include the undiscounted tariff when the publication also shows a temporary promotion.
            standard = re.search(r'Trading spread(.*?)Account \(Opening', evidence['content'], re.I | re.S)
            table = re.search(r'Min Fee per Order(.*?)Currency Conversion', evidence['content'], re.I | re.S)
            if schedule:
                ceiling = _stock_ceiling(evidence, schedule, minimum)
            elif standard and table:
                rates = [Decimal(v) for v in re.findall(r'(\d+(?:\.\d+)?)\s*%', standard[1] + table[1])]
                minima = [Decimal(v) for v in re.findall(r'(\d+(?:\.\d+)?)\s+USD', table[1])]
                if rates and minima and minimum == max(minima):
                    ceiling = max(rates)
        else:
            regular = re.search(r'(?:Regular User|普通用户)(.*?)(?:VIP\s*1|$)', quote, re.I | re.S)
            if regular:
                regular_rates = re.search(r'(\d+(?:\.\d+)?)%\s*/\s*(\d+(?:\.\d+)?)%', regular[1])
                stable_rate = re.search(r'(?:Standard|标准)\s*/\s*(\d+(?:\.\d+)?)%', regular[1], re.I)
                if regular_rates and (unit != 'USDC' or stable_rate):
                    ceiling = Decimal(stable_rate[1] if unit == 'USDC' else regular_rates[2])
        model['legs'][asset] = {'scope': 'PUBLISHED_CEILING' if ceiling is not None and rate >= ceiling else 'PUBLISHED_REFERENCE', 'rate_pct': dec._amount_text(rate), 'minimum': dec._amount_text(minimum),
                                'currency': unit, 'source': source, 'quote': quote, 'as_of': evidence['known_at']}
    conversion = raw.get('conversion')
    targets = {row['currency'] for row in model['legs'].values()} - {funding}
    if not targets:
        if conversion:
            raise Conflict('the payment currency already settles these orders directly')
    else:
        if len(targets) != 1:
            raise Conflict('bind the actual funding route to each traded currency')
        target = next(iter(targets))
        if target == 'USD':
            proof = next((r['source'] for r in model['legs'].values() if r.get('source')), None)
            original = db.value(proof['digest'].removeprefix('sha256:'))['content'] if proof else ''
            if not re.search(r'conversion spread is fully absorbed|zero conversion (?:fee|cost)|0 conversion fees|免.*兑换费', original, re.I):
                raise Conflict('verify the funding conversion terms for the direct-equity order')
            model['equity_conversion'] = {'from': 'USDC', 'to': 'USD', 'cost_pct': '0', 'source': proof}
            target = 'USDC'
        if funding != target:
            proof = (conversion or {}).get('offer') or {}
            base, unit = proof.get('asset'), proof.get('currency')
            if {base, unit} != {funding, target}:
                raise Conflict('cite the stablecoin pair actually exchanged before placing the basket orders')
            quote = ask(db, proof, {}, base, at, 0, execution_basis=execution_basis)
            if not quote.get('asks'):
                raise Conflict('use current native depth for the funding conversion')
            commission = funds.get('spot_fees', {}).get(base + unit, {})
            if not current_spot_fee(commission, at):
                raise Conflict('price the main-account conversion fee for this pair')
            if not received_fee_known(commission):
                raise Conflict('verify the payment asset before sizing net conversion proceeds')
            model['conversion'] = {'from': funding, 'to': target, 'offer': quote, 'commission': commission}
        elif conversion:
            raise Conflict('there is no additional stablecoin exchange on this route')
    return model


def size_cost(model, amount, weights, funds):
    """Budget one order per member, including each order minimum and its own payment currency."""
    funding = model['funding_unit']
    charges, rates = {}, {}
    conversion = model.get('conversion', {})
    # For a direct spot buy without BNB payment the commission is deducted from
    # the received asset. Its quote equivalent is a cost, not a second cash debit.
    received_fee = (not conversion and not model.get('equity_conversion')
                    and all(t.get('scope') == 'MAIN' and received_fee_known(t)
                            and t['currency'] == funding for t in model['legs'].values()))
    fx_cost = Decimal(0)
    conversion_view = None
    if conversion:
        book = conversion['offer']
        if book['asset'] == funding:
            lot = book['filters']['LOT_SIZE']
            step = Decimal(lot['stepSize'])
            quantity = (amount // step) * step
            if not Decimal(lot['minQty']) <= quantity <= Decimal(lot['maxQty']):
                raise Conflict('the funding conversion fails the native lot limits')
            remain, gross = quantity, Decimal(0)
            for price, available in book['bids']:
                take = min(remain, Decimal(available))
                gross += take * Decimal(price)
                remain -= take
                if not remain:
                    break
            if remain or not gross:
                raise Conflict('visible bids do not cover the actual funding conversion')
            for f in (book['filters'].get('NOTIONAL', {}), book['filters'].get('MIN_NOTIONAL', {})):
                limit_value = quantity * Decimal(price)
                if limit_value < Decimal(f.get('minNotional', '0')) or (Decimal(f.get('maxNotional', '0')) and limit_value > Decimal(f['maxNotional'])):
                    raise Conflict('the funding conversion fails the native notional limits')
            unspent = amount - quantity
        else:
            fill = order_fill(book, amount, 100, funds, funding)
            if not fill['covered']:
                raise Conflict(fill['gap'])
            gross, unspent = Decimal(fill['quantity']), Decimal(fill['unspent'])
        received = gross * (1 - Decimal(conversion['commission']['taker_pct']) / 100)
        fx_cost = amount - received
        conversion_view = {'from': funding, 'to': conversion['to'], 'received': dec._amount_text(received),
                           'unspent': dec._amount_text(unspent), 'fee': dec._amount_text(gross - received)}
    for asset, term in model['legs'].items():
        settlement = model['settlement_currency']
        rate = Decimal(1)
        if term['currency'] != settlement:
            if term['currency'] != 'USD' or settlement not in funds.get('valuation_fx', {}):
                raise Conflict('bind the settlement FX mark used to size the actual fees')
            rate = Decimal(funds['valuation_fx'][settlement]['price_usd'])
        rates[asset] = rate
        leg = (amount - fx_cost) * Decimal(str(weights[asset])) / 100 * rate
        pct = Decimal(term['rate_pct'])
        minimum = Decimal(term['minimum'])
        # The USD stock tariff rounds up to the cent. Spot rates apply to traded principal.
        fee = max(minimum, leg * pct / (100 if received_fee else 100 + pct))
        if term['currency'] == 'USD':
            from decimal import ROUND_CEILING
            fee = fee.quantize(Decimal('0.01'), rounding=ROUND_CEILING)
        charges[asset] = fee
    total = sum(fee / rates[a] for a, fee in charges.items()) + fx_cost
    if total >= amount:
        raise Conflict('trading and conversion costs consume this amount')
    result = {'cost_pct': dec._amount_text(100 * total / amount), 'cash_cost': dec._amount_text(total),
            'fees_by_asset': {a: dec._amount_text(v) for a, v in charges.items()}, 'funding_unit': funding,
            'quote_units_per_settlement': {a: dec._amount_text(v) for a, v in rates.items()},
            'conversion': conversion_view or model.get('equity_conversion')}
    if received_fee:
        result.update(reserve_cost_pct='0', received_fees={
            a: {'scope': t['scope'], 'as_of': t['as_of'], 'rate_pct': t['rate_pct']} for a, t in model['legs'].items()})
    return result


def received_fraction(charges, asset):
    fee = (charges or {}).get('received_fees', {}).get(asset)
    return Decimal(1) - Decimal(fee['rate_pct']) / 100 if fee else Decimal(1)


def quoted_charges(charges, model, fills, amount):
    if not charges or fills.keys() != model['legs'].keys() or not all(f['covered'] for f in fills.values()):
        return charges
    from decimal import ROUND_CEILING
    fees = {}
    spent = Decimal(0)
    for asset, fill in fills.items():
        term = model['legs'][asset]
        value = Decimal(fill['notional'])
        fee = max(Decimal(term['minimum']), value * Decimal(term['rate_pct']) / 100)
        if term['currency'] == 'USD':
            fee = fee.quantize(Decimal('0.01'), rounding=ROUND_CEILING)
        spent += value / Decimal(charges['quote_units_per_settlement'][asset])
        fees[asset] = fee
    conversion = charges.get('conversion') or {}
    received = Decimal(conversion.get('received', amount))
    original_left = Decimal(conversion.get('unspent', '0'))
    fee_total = sum(fee / Decimal(charges['quote_units_per_settlement'][a]) for a, fee in fees.items())
    net_cost = amount - received - original_left + fee_total
    debit = spent if charges.get('received_fees') else spent + fee_total
    result = {**charges, 'reserve_cost_pct': charges.get('reserve_cost_pct', charges['cost_pct']),
            'cost_pct': dec._amount_text(100 * net_cost / amount),
            'cash_cost': dec._amount_text(net_cost), 'fees_by_asset': {a: dec._amount_text(v) for a, v in fees.items()},
            'trade_debit': dec._amount_text(debit), 'settlement_unspent': dec._amount_text(received - debit)}
    if charges.get('received_fees'):
        result['received_fees'] = {}
        for asset, term in charges['received_fees'].items():
            gross = Decimal(fills[asset]['quantity'])
            net = gross * received_fraction(charges, asset)
            result['received_fees'][asset] = {**term, 'fee_quantity': dec._amount_text(gross - net),
                                             'net_quantity': dec._amount_text(net)}
    return result


def _cash_comparison(db, raw, valuations, at, funds, amount, days, cash_budget):
    from .trading_accounts import STABLECOINS, marginal_cash_yield
    alternative = marginal_cash_yield(funds, amount or 0) or {}
    rate = alternative.get('annual_pct')
    rate_type = alternative.get('rate_type')
    cash_reference = raw.get('cash_reference')
    if cash_budget and rate is not None:
        cash_reference = None
    if cash_reference is not None:
        subject = valuations.get(cash_reference.get('valuation'), {})
        proof = observed(db, cash_reference, subject, at, 0)
        quote = proof['quote']
        values = re.findall(r'(?:APR|年利率)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*%', quote, re.I)
        if (not any(term(quote, u) for u in STABLECOINS) or len(values) != 1
                or re.search(r'最高|阶梯|分层|加成|up to|tier|bonus', quote, re.I)):
            raise Conflict('use a dated flat rate or the applicable quantity tiers from the account')
        if rate_type == 'MARGINAL' and Decimal(values[0]) < Decimal(rate):
            raise Conflict('account for the confirmed alternative already available on this amount')
        rate, rate_type = values[0], 'DATED_REFERENCE'
    if rate_type == 'UPPER_BOUND' and raw.get('cash_rate_type') != 'UPPER_BOUND':
        raise Conflict('identify the maximum as a conservative cash return ceiling, or document the actual tier')
    cash = (Decimal(rate) * days / 365 if cash_budget and rate is not None and raw.get('cash_return_pct') is None
            else number(raw.get('cash_return_pct'), 'cash total return over the common horizon'))
    if rate is None or abs(cash - Decimal(rate) * days / 365) > Decimal('0.005'):
        raise Conflict('match the horizon return to the rate applicable to this amount')
    return {'cash_annual_rate_pct': rate, 'cash_rate_type': rate_type, 'cash_reference': cash_reference,
            'cash_return_pct': dec._amount_text(cash),
            'cash_basis': dec._text(raw.get('cash_basis'), 'retained shared-cash return and assumptions')}


def basket_value(db, raw, weights, valuations, at, after, trigger, funds, currency, amount=None, *, execution_basis=None,
                 require_positive=True, cash_budget=False, recovery=False):
    legs = raw.get('legs') if isinstance(raw, dict) else None
    if not isinstance(legs, dict) or legs.keys() != weights.keys():
        raise ValueError('compare every original-weight constituent over the same holding period')
    estimates = [valuations.get(legs[a].get('valuation'), {}).get('holding_estimate') or {} for a in weights]
    period, days = cash_holding_period(estimates, raw, recovery=recovery)
    horizon = dec._text(period, 'common valuation checkpoint or holding horizon')
    if not recovery and (type(days) is not int or days <= 0):
        raise ValueError('use the same investment period in days to evaluate retaining the settlement currency')
    cash_fields = {} if recovery else _cash_comparison(db, raw, valuations, at, funds, amount, days, cash_budget)
    model = fee_terms(db, raw.get('fees'), weights, funds, currency, at, execution_basis=execution_basis)
    charges = size_cost(model, amount, weights, funds) if model and amount is not None else None
    costs = Decimal(charges['cost_pct']) if charges else number(raw.get('cost_pct'), 'combined trading, FX and funding costs in percent')
    reserved = Decimal((charges or {}).get('reserve_cost_pct', costs))
    invested = Decimal(1) - reserved / 100 if cash_budget else Decimal(1)
    if invested <= 0:
        raise ValueError('the gross cash budget must cover the costs and leave investable principal')
    result = {'horizon': horizon, 'horizon_days': days, **cash_fields, 'cost_pct': dec._amount_text(costs),
              'cost_basis': dec._text(raw.get('cost_basis'), 'fees, spread and conversion assumptions'),
              'common_risk': dec._text(raw.get('common_risk'), 'common risk remaining across the original holdings'), 'legs': {}}
    if model:
        result.update(fee_terms=model, charges=charges)
    gross = {k: Decimal(0) for k in ('BASE', 'HOLDING_RISK', 'ADVERSE')}
    selection = raw.get('decision_case', 'HOLDING_RISK')
    if selection not in gross:
        raise ValueError('choose a frozen economic scenario for the basket')
    for asset, weight in weights.items():
        leg = legs[asset]
        value = valuations.get(leg.get('valuation'), {})
        case = value.get('holding_case') or {}
        if asset not in value.get('assets', ()) or not value.get('reference') or not case.get('observation'):
            raise Conflict('each investment leg requires its corresponding frozen holding assessment')
        offer = ask(db, leg.get('offer'), value, asset, at, after, execution_basis=execution_basis, funds=funds)
        if model and offer['currency'] != model['legs'][asset]['currency']:
            raise Conflict('price the tariff in the actual book currency')
        if amount is not None:
            if offer.get('session_verified') is False:
                raise Conflict('bind the current exchange session, including its actual closing time')
            if 'quantity' not in offer or (offer['currency'] == 'USD' and not offer.get('session_verified')):
                raise Conflict('verify offered quantity for every original-weight leg')
            fill = order_fill(offer, amount * invested, weight, funds, currency)
            if not fill['covered']:
                raise Conflict(fill['gap'])
        if asset == trigger.get('asset') and 'price' in trigger and offer != trigger:
            raise Conflict('use the same executable entry quote for the trigger and its basket leg')
        fair = number(leg.get('holding_value'), 'horizon value per unit of the frozen product')
        anchor = dec._text(leg.get('value_basis'), 'frozen basis for this holding value')
        estimate = value.get('holding_estimate', {})
        if recovery and expired_value(estimate, at):
            raise Conflict('renew the expired valuation before using its entry terms')
        value_unit = estimate.get('currency', offer['currency']) if cash_budget else offer['currency']
        rate, fx_marks = valuation_conversion(funds, value_unit, offer['currency'], at)
        measured = (estimate.get('asset') == asset and estimate.get('currency') == value_unit and
                    (estimate.get('horizon') == horizon or
                     recovery and '检查点 ' + str(estimate.get('checkpoint')) == horizon or
                     days is not None and estimate.get('horizon_days') == days) and anchor == estimate.get('premise'))
        if funds.get('cost_account') and not measured:
            raise Conflict('each actionable leg needs its independently supported value over the common horizon')
        if not (measured and fair == Decimal(estimate['base'])) and (
                anchor not in (value.get('assessment'), value.get('price_implication'), case.get('countercase'), case.get('transmission'))
                or not value_supported(anchor, fair, value_unit)):
            raise Conflict('ground each estimated holding value in its original frozen product valuation and quote currency')
        item = {'valuation': leg['valuation'], 'offer': offer, 'holding_value': dec._amount_text(fair * rate),
                'value_basis': anchor, 'state': case['state']}
        if amount is not None:
            item['fill'] = fill
        if fx_marks:
            item['valuation_fx'] = {'currency': value_unit, 'holding_value': dec._amount_text(fair), 'marks': fx_marks}
        fair = Decimal(item['holding_value'])
        if recovery and case['state'] in ('IMPAIRED', 'UNESTABLISHED'):
            raise Conflict('reassess the impaired or unestablished thesis before buying')
        if case['state'] != 'INTACT':
            counter = leg.get('risk_case') or {}
            if (counter.get('evidence') != case.get('observation') or not case.get('countercase')
                    or counter.get('countercase') != case['countercase']):
                raise Conflict('price the remaining impairment using its actual frozen evidence and countercase')
            downside = number(counter.get('value'), 'holding value after this adverse case')
            risk_text = dec._text(counter.get('value_basis'), 'frozen adverse valuation')
            supported = (measured and recovery and estimate.get('risk_value') is not None
                         and risk_text == estimate.get('risk_basis') and downside == Decimal(estimate['risk_value']) or
                         measured and risk_text == estimate['premise'] and downside == Decimal(estimate['adverse']) or
                         risk_text in (value.get('price_implication'), case['countercase'], case['transmission']) and
                         value_supported(risk_text, downside, value_unit))
            if recovery and (estimate.get('risk_value') is None or downside != Decimal(estimate['risk_value'])
                             or risk_text != estimate.get('risk_basis')):
                raise Conflict('use the independently evidenced residual value, not the adverse stress scenario')
            if downside * rate > fair or not supported:
                raise Conflict('use the value left after the observed holding risk')
            item['risk_case'] = {**counter, 'value': dec._amount_text(downside * rate),
                                 'reason': dec._text(counter.get('reason'), 'why the compensated risk can be carried')}
            if fx_marks:
                item['valuation_fx']['risk_value'] = dec._amount_text(downside)
            fair = downside * rate
        entry_price = Decimal(fill['vwap'] if amount is not None else offer['price'])
        spent = Decimal(fill['notional']) if amount is not None else Decimal(1)
        fraction = spent / (spent + Decimal(fill['unspent'])) if amount is not None else Decimal(1)
        fraction *= received_fraction(charges, asset)
        central = Decimal(item['holding_value'])
        terminal = Decimal(estimate['adverse']) * rate if measured else fair
        for k, value in (('BASE', central), ('ADVERSE', terminal), ('HOLDING_RISK', fair)):
            gross[k] += Decimal(str(weight)) * fraction * (value / entry_price - 1)
        result['legs'][asset] = item
    if charges:
        charges = quoted_charges(charges, model, {a: leg['fill'] for a, leg in result['legs'].items()}, amount)
        result.update(charges=charges, cost_pct=charges['cost_pct'])
        costs = Decimal(charges['cost_pct'])
    net = {k: value * invested - costs for k, value in gross.items()}
    if recovery:
        return {**result, 'decision_case': selection, 'net_returns_pct': {k: dec._amount_text(v) for k, v in net.items()}}
    cash = Decimal(cash_fields['cash_return_pct'])
    advantages = {k: value - cash for k, value in net.items()}
    advantage = advantages[selection]
    if require_positive and advantage <= 0:
        raise Conflict('the original-weight investment offers no positive advantage over holding the settlement currency')
    return {**result, 'net_advantage_pct': dec._amount_text(advantage), 'decision_case': selection,
            'scenario_advantage_pct': {k: dec._amount_text(v) for k, v in advantages.items()}}
