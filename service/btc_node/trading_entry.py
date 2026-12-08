"""Resolve a registered observation and compare the marginal original-weight basket to cash."""
from datetime import date, datetime, timezone, time
from zoneinfo import ZoneInfo
from urllib.parse import parse_qs, urlsplit
import json
import re
from decimal import Decimal

from .codec import Conflict, millis, utc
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
    quote = dec._text(raw.get('quote'), 'verbatim product observation')
    timing = dec._quoted_observation(db, source, quote, with_time=True)
    if not timing or not after < timing['observed_ms'] <= timing.get('known_ms', millis(at)) <= millis(at):
        raise Conflict('use an observation made after registration and known by this assessment')
    return {'source': source, 'quote': quote, **timing}


def ask(db, raw, valuation, asset, at, after, *, execution_basis=None):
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
        if (offer_at.date()!=assess_at.date() or assess_at.weekday()>=5 or
                not time(9,30)<=offer_at.time()<time(16) or not time(9,30)<=assess_at.time()<time(16)):
            raise Conflict('use a fresh native equity quote from the current regular session')
        meta=db.metadata('trading.public.'+proof['source']['digest'].removeprefix('sha256:')) or {}
        session=(meta.get('direct_book_receipt') or {}).get('regular_session') or {}
        receipt = meta.get('direct_book_receipt') or {}
        verified = bool(session and receipt.get('transport') == 'wss' and receipt.get('url') == venue.get('url')
                        and endpoint.path == '/equity/stream' and parse_qs(endpoint.query).get('streams') == [asset + '@quote']
                        and millis(session['open']) <= frame['T'] <= millis(at) < millis(session['close']))
        proof.update(observed_ms=frame['T'],quantity=dec._amount_text(number(frame['as'],'ask shares')),session_verified=verified)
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


def cash_holding_period(estimates, assumptions):
    """Use one frozen investment period for the basket and the cash alternative."""
    label, days = assumptions.get('horizon'), assumptions.get('horizon_days')
    if days is not None and (type(days) is not int or days <= 0):
        raise ValueError('give a positive calendar-day count for the cash comparison')
    labels = {e.get('horizon') for e in estimates}
    if len(labels) != 1 or None in labels:
        return label, days
    frozen = labels.pop()
    recorded = {e['horizon_days'] for e in estimates if 'horizon_days' in e}
    # Older frozen estimates can explicitly name the duration from their observed market close.
    # Preserve this clock and reject a different cash accrual period.
    if not recorded:
        literal = re.fullmatch(r'(?:自|从)[^，。；,;\n]*起\s*([1-9]\d*)\s*(?:个自然日|天|日)(?:[，。；,;].*)?', frozen)
        if literal:
            recorded.add(int(literal[1]))
    if label is not None and label != frozen:
        raise Conflict('The basket already has a frozen holding period. Omit horizon to use it, or use its exact reference: ' + frozen)
    if len(recorded) > 1 or recorded and days is not None and days not in recorded:
        raise Conflict('the cash comparison must use the same calendar days as the frozen basket')
    if recorded:
        days = recorded.pop()
    return frozen, days


def order_depth(offer, principal, weight, funds, currency):
    from .trading_accounts import STABLECOINS
    if offer['currency'] == currency or offer['currency'] in STABLECOINS and currency in STABLECOINS:
        rate = Decimal(1)
    elif offer['currency'] == 'USD' and funds.get('valuation_fx', {}).get(currency):
        rate = Decimal(funds['valuation_fx'][currency]['price_usd'])
    else:
        raise Conflict('bind the settlement conversion before sizing this order leg')
    return Decimal(offer['quantity']) * Decimal(offer['price']) >= principal * Decimal(str(weight)) / 100 * rate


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


def basket_value(db, raw, weights, valuations, at, after, trigger, funds, currency, amount=None, *, execution_basis=None,
                 require_positive=True, cash_budget=False):
    legs = raw.get('legs') if isinstance(raw, dict) else None
    if not isinstance(legs, dict) or legs.keys() != weights.keys():
        raise ValueError('compare every original-weight constituent with cash over the same holding period')
    estimates = [valuations.get(legs[a].get('valuation'), {}).get('holding_estimate') or {} for a in weights]
    period, days = cash_holding_period(estimates, raw)
    horizon = dec._text(period, 'common holding horizon for the basket and cash')
    cash = number(raw.get('cash_return_pct'), 'cash total return over the common horizon')
    if type(days) is not int or days <= 0:
        raise ValueError('use the same investment period in days to evaluate retaining the settlement currency')
    from .trading_accounts import STABLECOINS, marginal_cash_yield
    alternative = marginal_cash_yield(funds, amount or 0) or {}
    rate = alternative.get('annual_pct')
    rate_type = alternative.get('rate_type')
    cash_reference = raw.get('cash_reference')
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
    if rate is None or abs(cash - Decimal(rate) * days / 365) > Decimal('0.005'):
        raise Conflict('match the horizon return to the rate applicable to this amount')
    costs = number(raw.get('cost_pct'), 'combined trading, FX and funding costs in percent')
    invested = Decimal(1) - costs / 100 if cash_budget else Decimal(1)
    if invested <= 0:
        raise ValueError('the gross cash budget must cover the costs and leave investable principal')
    result = {'horizon': horizon, 'horizon_days': days, 'cash_annual_rate_pct': rate, 'cash_rate_type': rate_type,
              'cash_reference': cash_reference, 'cash_return_pct': dec._amount_text(cash), 'cost_pct': dec._amount_text(costs),
              'cash_basis': dec._text(raw.get('cash_basis'), 'retained shared-cash return and assumptions'),
              'cost_basis': dec._text(raw.get('cost_basis'), 'fees, spread and conversion assumptions'),
              'common_risk': dec._text(raw.get('common_risk'), 'common risk remaining across the original holdings'), 'legs': {}}
    gross = Decimal(0)
    for asset, weight in weights.items():
        leg = legs[asset]
        value = valuations.get(leg.get('valuation'), {})
        case = value.get('holding_case') or {}
        if asset not in value.get('assets', ()) or not value.get('reference') or not case.get('observation'):
            raise Conflict('each investment leg requires its corresponding frozen holding assessment')
        offer = ask(db, leg.get('offer'), value, asset, at, after, execution_basis=execution_basis)
        if amount is not None:
            if offer.get('session_verified') is False:
                raise Conflict('bind the current exchange session, including its actual closing time')
            if 'quantity' not in offer or (offer['currency'] == 'USD' and not offer.get('session_verified')):
                raise Conflict('verify offered quantity for every original-weight leg')
            if not order_depth(offer, amount * invested, weight, funds, currency):
                raise Conflict('the native offer is too small for this tranche at the original weights')
        if asset == trigger.get('asset') and 'price' in trigger and offer != trigger:
            raise Conflict('use the same executable entry quote for the trigger and its basket leg')
        fair = number(leg.get('holding_value'), 'horizon value per unit of the frozen product')
        anchor = dec._text(leg.get('value_basis'), 'frozen basis for this holding value')
        estimate = value.get('holding_estimate', {})
        value_unit = estimate.get('currency', offer['currency']) if cash_budget else offer['currency']
        rate, fx_marks = valuation_conversion(funds, value_unit, offer['currency'], at)
        measured = (estimate.get('asset') == asset and estimate.get('currency') == value_unit and
                    estimate.get('horizon') == horizon and anchor == estimate.get('premise'))
        if funds.get('cost_account') and not measured:
            raise Conflict('each actionable leg needs its independently supported value over the common horizon')
        if not (measured and fair == Decimal(estimate['base'])) and (
                anchor not in (value.get('assessment'), value.get('price_implication'), case.get('countercase'), case.get('transmission'))
                or not value_supported(anchor, fair, value_unit)):
            raise Conflict('ground each estimated holding value in its original frozen product valuation and quote currency')
        item = {'valuation': leg['valuation'], 'offer': offer, 'holding_value': dec._amount_text(fair * rate),
                'value_basis': anchor, 'state': case['state']}
        if fx_marks:
            item['valuation_fx'] = {'currency': value_unit, 'holding_value': dec._amount_text(fair), 'marks': fx_marks}
        if case['state'] != 'INTACT':
            counter = leg.get('risk_case') or {}
            if (counter.get('evidence') != case.get('observation') or not case.get('countercase')
                    or counter.get('countercase') != case['countercase']):
                raise Conflict('price the remaining impairment using its actual frozen evidence and countercase')
            downside = number(counter.get('value'), 'holding value after this adverse case')
            risk_text = dec._text(counter.get('value_basis'), 'frozen adverse valuation')
            supported = (measured and risk_text == estimate['premise'] and downside == Decimal(estimate['adverse']) or
                         risk_text in (value.get('price_implication'), case['countercase'], case['transmission']) and
                         value_supported(risk_text, downside, value_unit))
            if downside > fair or not supported:
                raise Conflict('use the value left after the observed holding risk')
            item['risk_case'] = {**counter, 'value': dec._amount_text(downside * rate),
                                 'reason': dec._text(counter.get('reason'), 'why the compensated risk can be carried')}
            if fx_marks:
                item['valuation_fx']['risk_value'] = dec._amount_text(downside)
            fair = downside
        gross += Decimal(str(weight)) * (fair * rate / Decimal(offer['price']) - 1)
        result['legs'][asset] = item
    advantage = gross * invested - cash - costs
    if require_positive and advantage <= 0:
        raise Conflict('the original-weight investment offers no positive advantage over holding the settlement currency')
    return {**result, 'net_advantage_pct': dec._amount_text(advantage)}
