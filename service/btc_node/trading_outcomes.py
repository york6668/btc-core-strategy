"""Price the original opportunity without inferring account activity or rolling its deadline."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from http.client import HTTPException
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit
from zoneinfo import ZoneInfo

from . import binance_prices, trading_decisions as dec, trading_delivery as delivery, trading_hedge, trading_portfolio
from .codec import Conflict, encode, fingerprint, millis, stamp, utc
from .entities import Entities, key as entity_key


def timestamp(ms):
    return stamp(datetime.fromtimestamp(ms / 1000, timezone.utc))


def _receipt_time(db, report, known):
    """A queued, accepted or subsequently edited decision does not establish a display."""
    from .trading import destination
    receipt = report.get('receipt') or {}
    assistant = delivery.publication.display(receipt)
    if (report.get('status') != 'DELIVERED'
            or delivery._channel(report['destination']) != delivery._channel(destination(db))
            or not assistant.get('completed_at') or millis(receipt['checked_at']) > known
            or delivery._confirmed_display(db, report, receipt) == 'MISMATCH'):
        raise Conflict('use the confirmed delivery of this exact decision known by the review cutoff')
    # Exchange history has millisecond resolution. Never include a trade before the actual receipt.
    at = utc(delivery.delayed_readback(report).get('full_readback_at', assistant['completed_at']))
    return millis(at) + int(at.microsecond % 1000 != 0)


def _member_shown(db, report, ref, subject):
    doc = report.get('document') or {}
    if ref not in report.get('decisions', ()) or 'allocation.' + subject in doc.get('pending_review', {}):
        return False
    seen = delivery._displayed_member(db, report, ref['object_id'])
    if not seen or seen.get('decision') != ref:
        return False
    return subject == dec.POSITION_SUBJECT or delivery.allocation_shown(report, subject)


def delivered_at(db, report, record, known):
    shown = _receipt_time(db, report, known)
    if record['object_id'] == trading_portfolio.OBJECT_ID:
        if not _spot_shown(report, record):
            raise Conflict('the delivered holding section differs from this portfolio')
        return shown
    if not _member_shown(db, report, dec.binding(record), record['payload']['subject']):
        raise Conflict('the adopted recommendation was not displayed as current in this edition')
    return shown


def _eligible(record, shown, kind):
    if kind == 'SPOT':
        return shown
    policy = record['payload']['policy']
    if policy['kind'] == 'MONTHLY':
        day = datetime.fromisoformat(record['payload']['result']['planned_date']).replace(tzinfo=ZoneInfo(policy['calendar']))
        return max(shown, millis(day))
    return shown


def _replacements(db, targets, known):
    """Resolve the next registered decision, never today's latest plan or a later review."""
    keys = sorted({(entity_key(t['kind'], t['object_id']), t['version']) for t in targets})
    result = {}
    for offset in range(0, len(keys), 100):
        batch = keys[offset:offset + 100]
        rows = db.rows('SELECT entity_key,version,replaced_ms FROM revision_index '
                       'WHERE (entity_key,version) IN (' + ','.join(['(%s,%s)'] * len(batch))
                       + ') AND replaced_ms<=%s', (*[v for pair in batch for v in pair], known))
        for row in rows:
            result[row['entity_key'], row['version']] = row['replaced_ms']
    return result


def _replaced_at(times, target, report):
    replaced = times.get((entity_key(target['kind'], target['object_id']), target['version']))
    proof = delivery.delayed_readback(report).get('full_readback_at', delivery.publication.display(report['receipt'])['completed_at'])
    # Ceil only when choosing eligible market trades. A replacement after
    # the original proof must not erase a valid delivered comparison.
    return timestamp(replaced) if replaced is not None and replaced <= millis(proof) else None


def evaluation_start(objects, record, data, known):
    clock = data.get('clock')
    earliest = max(record['known_ms'], record['recorded_ms'])
    ref = {'clock': clock, 'decision_ms': earliest}
    if clock == 'DELIVERED':
        name = dec._text(data.get('report_id'), 'report_id for the delivered comparison')
        report = objects.get('DELIVERY', name)
        if not report or not name.startswith(delivery.REPORT):
            raise Conflict('the report being evaluated was not found')
        shown = delivered_at(objects.db, report['payload'], record, known)
        if data.get('kind') == 'SPOT' and record['object_id'] != trading_portfolio.OBJECT_ID:
            displayed = report['payload']
            doc = displayed.get('document') or {}
            if (data.get('portfolio') not in displayed.get('decisions', ())
                    or 'allocation.spot' in doc.get('pending_review', {})
                    or not delivery.allocation_shown(displayed, 'spot')):
                raise Conflict('bind the actual displayed holding decision of this same portfolio')
        if shown < earliest:
            raise Conflict('delivery predates the decision')
        target = (data.get('portfolio') if data.get('kind') == 'SPOT'
                  and record['object_id'] != trading_portfolio.OBJECT_ID else record)
        if _replaced_at(_replacements(objects.db, [target], known), target, report['payload']):
            raise Conflict('decision replaced before confirmed display, no actionable delivered comparison')
        earliest = shown
        ref.update(report_id=name, completed_at=delivery.publication.display(report['payload']['receipt'])['completed_at'],
                   **delivery.delayed_readback(report['payload']))
    elif clock != 'DECISION' or data.get('report_id'):
        raise ValueError('use clock=DECISION or DELIVERED with its report_id; a frozen quote is a research reference')
    return {**ref, 'eligible_ms': _eligible(record, earliest, data.get('kind'))}


def dated_returns(db, data, assets, evidence, known, start, end):
    """Rebuild total returns from cited unit prices. Each product keeps its own session clock."""
    paths = data.get('price_paths')
    if not isinstance(paths, dict) or paths.keys() != set(assets):
        raise ValueError('price_paths needs entry and exit observations for each exact product')
    rates, first, last = {}, [], []
    for asset, path in paths.items():
        if not isinstance(path, dict):
            raise ValueError('give the public observation for each price')
        dec._text(path.get('unit'), 'common adjusted unit, FX and rights basis for ' + asset)
        prices = {}
        for side, times in (('entry', first), ('exit', last)):
            mark = path.get(side)
            if not isinstance(mark, dict) or mark.get('source') not in evidence:
                raise Conflict('the benchmark price must cite this review’s public evidence')
            quote = dec._text(mark.get('quote'), 'original price passage')
            # A number elsewhere in a multi-product source cannot establish the identity of a leg.
            product = mark['source']['product'] if mark['source']['type'] == 'OBSERVATION' else ''
            if not re.search(r'(?<![A-Z0-9])' + re.escape(asset) + r'(?:(?:USDT|USDC|USD))?(?![A-Z0-9])',
                             quote + ' ' + product, re.I):
                raise Conflict('identify ' + asset + ' in its dated price passage or product observation')
            price = dec._decimal(mark.get('price'), 'observed adjusted price')
            if price <= 0 or price not in [Decimal(n.replace(',', '')) for n in re.findall(
                    r'(?<![\d.\-])\d+(?:,\d{3})*(?:\.\d+)?(?![\d.%])', quote)]:
                raise ValueError('cite the actual numeric price in its original unit')
            timing = dec._quoted_observation(db, mark['source'], quote, with_time=True)
            if (not timing or not start <= timing['observed_ms'] <= end
                    or not timing['observed_ms'] <= timing.get('known_ms', known) <= known):
                raise Conflict('use prices observed inside the actionable window and known by review time')
            times.append(timing['observed_ms'])
            prices[side] = price
        if first[-1] >= last[-1]:
            raise Conflict('compare distinct dated prices for ' + asset)
        distribution = dec._decimal(path.get('distribution', '0'), 'net distribution per unit', signed=True)
        if distribution:
            dec._text(path.get('distribution_basis'), 'distribution and entitlement evidence')
        rates[asset] = dec._amount_text((prices['exit'] + distribution - prices['entry']) * 100 / prices['entry'])
    if not first or min(first) != start or max(last) != end:
        raise Conflict('start_at and end_at must coincide with the actual price observations')
    return rates


def _public_history(db, ref, evidence, known):
    if (not isinstance(ref, dict) or ref.get('type') != 'BLOB' or not isinstance(ref.get('digest'), str)
            or set(ref) != {'type', 'digest'} or ref not in evidence):
        raise Conflict('bind each price history to its original public evidence')
    digest = ref['digest'].removeprefix('sha256:')
    meta = db.metadata('trading.public.' + digest)
    if not meta or meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL' or meta.get('digest') != digest:
        raise Conflict('use a registered public price history')
    source = db.value(digest)
    received = millis(source['known_at'])
    if (meta['known_at'] != source['known_at'] or meta['observed_at'] != source['observed_at']
            or not millis(source['observed_at']) <= received <= known):
        raise Conflict('the historical prices were not available by the review cutoff')
    return source['url'], json.loads(source['content'], parse_float=Decimal), received


def _fund_window(db, asset, ref, evidence, known, start, end):
    """Use complete regular sessions, never timestamp a daily close at the bar's open."""
    url, content, received = _public_history(db, ref, evidence, known)
    if asset not in binance_prices.PUBLIC_FUNDS or url != binance_prices.fund_url(asset):
        raise Conflict('use this fund’s registered daily distribution and price history')
    row, = content['chart']['result']
    meta, times = row['meta'], row['timestamp']
    if (meta['symbol'] != asset or meta['instrumentType'] != 'ETF' or meta['currency'] != 'USD'
            or meta['dataGranularity'] != '1d' or meta['exchangeTimezoneName'] != 'America/New_York'):
        raise Conflict('fund, currency or regular-session calendar differs from the original instrument')
    zone = ZoneInfo(meta['exchangeTimezoneName'])
    sessions = [datetime.fromtimestamp(t, zone) for t in times]
    # A later session confirms coverage only. Never read its price as the exit.
    if (not sessions or not millis(sessions[0]) <= start < end < millis(sessions[-1]) <= received
            or any(a >= b for a, b in zip(sessions, sessions[1:]))):
        raise Conflict('wait for a daily series bracketing the complete original window')
    bars = row['indicators']['quote'][0]
    adjusted = row['indicators']['adjclose'][0]['adjclose']
    if any(len(values) != len(times) for values in (bars['open'], bars['close'], adjusted)):
        raise Conflict('missing daily observations in the original price history')
    # 16:00 ET is a conservative upper bound, not a claimed trade time on short sessions.
    dates = [(i, s) for i, s in enumerate(sessions)
             if millis(s) >= start and millis(s.replace(hour=16, minute=0, second=0)) <= end]
    if (not dates or any((s.hour, s.minute, s.second) != (9, 30, 0) for _, s in dates)
            or len({s.date() for _, s in dates}) != len(dates)):
        raise Conflict('need a complete comparable regular session inside the original window')
    (first, opened), (last, closed) = dates[0], dates[-1]
    if millis(opened) - start > 7 * 86400000 or end - millis(closed) > 7 * 86400000:
        raise Conflict('the fund history leaves an unresolved gap at a boundary')
    # Align the opening unit with the adjusted closing series. Do not add distributions twice.
    values = [bars['open'][first], bars['close'][first], adjusted[first], adjusted[last], bars['close'][last]]
    if any(type(v) not in (int, Decimal) or not Decimal(v).is_finite() or v <= 0 for v in values):
        raise Conflict('missing fund boundary price or adjustment factor')
    entry = Decimal(values[0]) * Decimal(values[2]) / Decimal(values[1])
    return {'fund_history': ref, 'unit': 'USD_ADJUSTED', 'entry': {'at': stamp(opened),
            'raw_open': str(values[0]), 'price': dec._amount_text(entry)},
            'exit': {'session_date': str(closed.date()), 'raw_close': str(values[4]),
                     'price': dec._amount_text(Decimal(values[3]))}}


def _spot_point(db, symbol, ref, evidence, known, start, end, *, first):
    url, rows, received = _public_history(db, ref, evidence, known)
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
    args = dict(pairs)
    if (url.split('?')[0] != binance_prices.SPOT + 'aggTrades' or parts.fragment
            or len(pairs) != 4 or set(args) != {'symbol', 'startTime', 'endTime', 'limit'}
            or args['symbol'] != symbol or args['limit'] != '1000'):
        raise Conflict('use the original settlement pair and a complete spot aggregate-trade slice')
    left, right = int(args['startTime']), int(args['endTime'])
    if (not start <= left <= right <= min(end, received) or right - left >= 3600000
            or (left != start if first else right != end)):
        raise Conflict('anchor the trade search to the original edge and keep it inside one hour')
    sample = _trade_point(rows, left, right, first=first)
    return {**sample, 'source': ref, 'distance_ms': abs(millis(sample['at']) - (start if first else end))}


def sampled_returns(db, paths, assets, evidence, known, start, end, currency):
    """Compute the proxy from source bytes. The policy clock and actual sample times stay distinct."""
    if not paths or not isinstance(paths, dict) or paths.keys() != set(assets) or not start < end <= known:
        raise Conflict('cover every leg of the original window with one sampling method')
    funds = set(assets) <= set(binance_prices.PUBLIC_FUNDS)
    mode = 'FUND_SESSION' if funds else 'SPOT_TRADES'
    samples, rates, sessions = {}, {}, set()
    for asset, value in paths.items():
        if not isinstance(value, dict):
            raise ValueError('give the original sample sources for each asset')
        distribution = Decimal(0)
        if funds:
            if set(value) != {'fund_history'}:
                raise Conflict('cite the fund history alone, without a second distribution or chosen price')
            try:
                sample = _fund_window(db, asset, value['fund_history'], evidence, known, start, end)
            except (TypeError, KeyError, IndexError, OverflowError, OSError, ArithmeticError) as exc:
                raise Conflict('the original fund series lacks valid daily price data') from exc
            sessions.add((sample['entry']['at'], sample['exit']['session_date']))
        else:
            if (set(value) != {'trades', 'distribution', 'distribution_basis'} or currency not in ('USDC', 'USDT')
                    or not isinstance(value['trades'], dict) or set(value['trades']) != {'entry', 'exit'}):
                raise ValueError('give both native trade slices and the distributions per original unit')
            symbol = asset + currency
            sample = {'unit': currency, 'symbol': symbol,
                      **{k: _spot_point(db, symbol, ref, evidence, known, start, end, first=k == 'entry')
                         for k, ref in value['trades'].items()}}
            if millis(sample['entry']['at']) >= millis(sample['exit']['at']):
                raise Conflict('need distinct trades inside the original comparison window')
            distribution = dec._decimal(value['distribution'], 'net per-unit distribution', signed=True)
            sample.update(distribution=dec._amount_text(distribution),
                          distribution_basis=dec._text(value['distribution_basis'], 'unit and entitlement evidence'))
        entry, exit_price = (Decimal(sample[key]['price']) for key in ('entry', 'exit'))
        rates[asset] = dec._amount_text((exit_price + distribution - entry) * 100 / entry)
        samples[asset] = sample
    if len(sessions) > 1:
        raise Conflict('fund legs disagree about the first or last eligible trading session')
    return mode, samples, rates


def _priced_hedge_unit(result):
    """Legacy prose did not bind both a unit price and a protection horizon."""
    unit = result.get('unit_assessment') or {}
    if (not unit.get('current_price') or not unit.get('horizon')
            or not isinstance(unit.get('protection', {}), dict)):
        return {}
    return unit


def hedge_end(result, condition):
    unit = _priced_hedge_unit(result)
    if not unit:
        raise Conflict('no priced assessment with an original hedge horizon is available')
    end = unit.get('protection', {}).get('until')
    end = end or condition.get('observation_end') or condition.get('review_at')
    if not end:
        raise Conflict('no original hedge horizon is available')
    return millis(end)


def hedge_entry_end(result, end):
    """The advice may expire before the original observation horizon."""
    return min(end, millis(result['valid_until'])) if result.get('valid_until') else end


def _history(path, start, end):
    url = 'https://fapi.binance.com/fapi/v1/' + path + '?' + urlencode(
        {'symbol': 'BTCUSDT', 'startTime': start, 'endTime': end, 'limit': 1000})
    content, receipt = binance_prices.get(url, dated_history=True)
    rows = json.loads(content)
    if not isinstance(rows, list):
        raise ValueError('the public contract history is unavailable')
    return rows, content, receipt


def _aggregate_page(a, b, spot):
    if not spot:
        return _history('aggTrades', a, b)
    url = binance_prices.SPOT + 'aggTrades?' + urlencode(
        {'symbol': 'BTCUSDT', 'startTime': a, 'endTime': b, 'limit': 1000})
    content, receipt = binance_prices.get(url, dated_history=True, timeout=2)
    rows = json.loads(content, parse_float=Decimal)
    if not isinstance(rows, list) or receipt['url'] != url or millis(receipt['received_at']) < b:
        raise ValueError('unconfirmed BTCUSDT spot history')
    return rows, content, receipt


def trade_sample(start, end, *, first, spot=False):
    """Use a bounded, complete exchange slice; reject an ambiguous tail, never use a later close."""
    for width in (1000, 10_000, 60_000):
        a, b = (start, min(end, start + width)) if first else (max(start, end - width), end)
        prior = None
        for _ in range(4):
            rows, content, receipt = _aggregate_page(a, b, spot)
            if not rows:
                break
            full_tail = not first and len(rows) == 1000
            point = _trade_point(rows, a, b, first=first or full_tail)
            if prior and (prior['T'] == a and prior not in rows
                          or prior['T'] < a and prior['a'] >= rows[0]['a']):
                raise Conflict('inconsistent aggregate trades across truncated pages')
            if not full_tail:
                return point, content, receipt
            # Keep the deadline fixed. Include the previous page's final
            # timestamp unless that millisecond alone already fills a page.
            prior = rows[-1]
            if a == b:
                break
            a = max(a + 1, prior['T'])
        if prior:
            raise Conflict('truncated tail cannot establish the final aggregate trade')
        if a == start and b == end:
            break
    raise Conflict('no nearby trade inside the original window; retain the price gap')


def _trade_point(rows, a, b, *, first):
    if (not isinstance(rows, list) or not rows or len(rows) > 1000 or not first and len(rows) >= 1000
            or any(not isinstance(r, dict) or type(r.get('T')) is not int or type(r.get('a')) is not int
                   or not a <= r['T'] <= b for r in rows)
            or any(i['T'] > j['T'] or i['a'] >= j['a'] for i, j in zip(rows, rows[1:]))):
        raise Conflict('the aggregate trade window is missing, truncated or unordered')
    sample = rows[0 if first else -1]
    price = dec._decimal(sample.get('p'), 'aggregate trade price')
    if price <= 0 or dec._decimal(sample.get('q'), 'aggregate trade quantity') <= 0:
        raise ValueError('use a positive trade price and quantity')
    return {'at': timestamp(sample['T']), 'price': dec._amount_text(price),
            'trade_id': sample['a'], 'quantity': sample['q']}


def _perpetual_samples(start, entry_end, end):
    # USD-M aggTrades accepts only the last 48 hours. Older samples keep
    # exactly the same 60-second search limit and the original entry expiry.
    bounds = {'entry': (start, min(entry_end - 1, start + 60_000)), 'exit': (max(start, end - 60_000), end)}
    cutoff = millis() - 48 * 3_600_000
    old = {k: v for k, v in bounds.items() if v[0] < cutoff}
    samples = {}
    if old:
        for key, (row, content, receipt) in binance_prices.archived_perpetual(old).items():
            point = _trade_point([row], *old[key], first=key == 'entry')
            samples[key] = point, content, receipt
    for key in bounds:
        if key not in old:
            samples[key] = trade_sample(start, entry_end - 1 if key == 'entry' else end, first=key == 'entry')
    return samples


def _paired_spot(db, run, samples, refs, start, entry_end, end):
    """Sample each market from the original edges. Retain the actual lead or lag of each instrument."""
    from .trading import register_evidence
    reads = {}
    for key, last in (('entry', entry_end - 1), ('exit', end)):
        try:
            reads[key] = trade_sample(start, last, first=key == 'entry', spot=True)
        except (*binance_prices.ERRORS, HTTPException, RecursionError):
            return {'gap': 'SPOT_' + key.upper() + '_UNVERIFIED'}
    opened = max(millis(samples['entry']['at']), millis(reads['entry'][0]['at']))
    closed = min(millis(samples['exit']['at']), millis(reads['exit'][0]['at']))
    if opened >= closed:
        return {'gap': 'NO_COMMON_WINDOW'}
    spot = {}
    for key, (point, raw, receipt) in reads.items():
        ref = register_evidence(db, {**run, 'known_at': receipt['received_at']}, source='Binance BTCUSDT spot aggTrades',
                                url=receipt['url'], observed_at=point['at'], retrieved_at=receipt['received_at'], content=raw)
        refs.append(ref)
        spot[key] = {**point, 'source': ref, 'distance_ms': abs(millis(point['at']) - (start if key == 'entry' else end))}
    return spot


def _hedge_path(db, run, samples, refs, result):
    """Compare paired closes and separately recheck the original levels with the same bars."""
    from btc_windows import collect
    from . import trading
    from .codec import fingerprint
    from .trading_comparison import drawdown

    spot = samples['spot']
    if spot.get('gap'):
        return {'gap': spot['gap']}
    start = max(millis(row['entry']['at']) for row in (samples, spot))
    end = min(millis(row['exit']['at']) for row in (samples, spot))
    step = 300_000
    # Do not include a bar spanning either execution proxy. Both legs
    # retain their actual edge times separately in the original sample.
    first, stop = (start + step - 1) // step * step, (end - 1) // step * step
    count = (stop - first) // step
    if not 1 <= count <= 240:
        return {'gap': 'NO_BOUNDED_COMMON_GRID'}
    query = {'start': timestamp(first), 'end': timestamp(stop), 'step_seconds': 300, 'venues': ['USDT', 'PERP']}
    context = trading._btc_window_inputs(db, run, query)

    def read(ref):
        doc = db.value(ref['digest'])
        if (fingerprint(encode(doc)) != ref['digest']
                or any(doc.get(k) != ref[k] for k in ('url', 'known_at', 'observed_at'))):
            raise ValueError('the original BTC window receipt changed')
        return {'ok': True, 'result': doc}

    def save(source):
        ref = trading.register_evidence(db, {**run, 'known_at': stamp()}, **source)
        return {'ok': True, 'result': ref}

    venues = collect(query, context, first // 1000, stop // 1000, read, save)['result']
    if any(v['status'] != 'OBSERVED' or len(v['rows']) != count for v in venues.values()):
        return {'gap': 'INCOMPLETE_PAIRED_CLOSES', 'expected_closes': count,
                'missing': {k: v['missing_times'] for k, v in venues.items() if v['missing_times']}}
    plain, protected = [], []
    entry = Decimal(samples['entry']['price'])

    def add(at, cash, contract):
        if not (cash.is_finite() and cash > 0 and contract.is_finite() and contract > 0):
            raise ValueError('invalid paired BTC price')
        plain.append({'at': timestamp(at), 'index': dec._amount_text(cash)})
        protected.append({'at': timestamp(at), 'index': dec._amount_text(cash + entry - contract)})

    add(start, Decimal(spot['entry']['price']), entry)
    pairs = {name: {millis(r['end']): Decimal(str(r['close'])) for r in v['rows'].values()}
             for name, v in venues.items()}
    for at in range(first + step, stop + 1, step):
        add(at, pairs['USDT'][at], pairs['PERP'][at])
    add(end, Decimal(spot['exit']['price']), Decimal(samples['exit']['price']))
    values = {name: drawdown(path, start, end) for name, path in
              (('spot', plain), ('spot_with_equal_short', protected))}
    for venue in venues.values():
        for item in venue['sources']:
            if item['source'] not in refs:
                refs.append(item['source'])
    levels = trading_hedge.traded_levels(result['unit_assessment'], venues['PERP']['rows'].values(),
                                        hedge_entry_end(result, stop))
    return {'basis': 'PRICE_PROXY_BEFORE_FEES_FUNDING_AND_SLIPPAGE', 'step_seconds': 300,
            **({'perp_levels': levels} if levels else {}),
            'first_close': timestamp(first + step), 'last_close': timestamp(stop),
            'paired_closes': count, 'drawdown_pct': values}


def hedge_history(db, run, request):
    """Read-only public market observations, anchored locally after the independent market freeze."""
    from .trading import register_evidence
    from . import trading_horizon
    objects = Entities(db)
    record = dec._bound_record(objects, request['target'])
    if record['kind'] != 'PLAN' or record['payload'].get('subject') != dec.POSITION_SUBJECT:
        raise ValueError('select the original BTC hedge advice')
    result = record['payload']['result']
    condition = next((c for c in result['conditions'] if c['id'] == request.get('condition_id')), None)
    if not condition or not result.get('unit_assessment'):
        raise Conflict('select a condition of the original priced contract assessment')
    known = millis(run['known_at'])
    require_window(record, condition['id'], {**request, 'kind': 'HEDGE'}, known)
    anchor = evaluation_start(objects, record, request, known)
    start, end = anchor['eligible_ms'], hedge_end(result, condition)
    entry_end = hedge_entry_end(result, end)
    if start >= entry_end or end > known:
        raise Conflict('no matured actionable interval before the original deadline')
    samples = {}
    refs = []
    reads = _perpetual_samples(start, entry_end, end)
    for key in ('entry', 'exit'):
        point, content, receipt = reads[key]
        samples[key] = point
        refs.append(register_evidence(db, {**run, 'known_at': receipt['received_at']}, source='Binance BTCUSDT perpetual aggTrades',
                                      url=receipt['url'], observed_at=point['at'], retrieved_at=receipt['received_at'], content=content))
    entered = millis(samples['entry']['at'])
    if entered >= min(entry_end, millis(samples['exit']['at'])):
        raise Conflict('no distinct opening and closing observations in the original window')
    report = (objects.get('DELIVERY', anchor['report_id'])['payload'] if anchor.get('report_id') else None)
    samples['depth'] = depth = trading_hedge.comparison_books(record, report, start, entry_end)
    edge = trading_horizon.closing_book(db, anchor, dec.binding(record), condition['id'], end, known)
    entry_book = None
    if edge and 'quote' in edge:
        quote = edge['quote']
        source = register_evidence(db, run, source='Binance BTCUSDT perpetual book at protection horizon',
                                   url=edge['receipt']['url'], observed_at=quote['observed_at'],
                                   retrieved_at=quote['received_at'], content=edge['content'])
        refs.append(source)
        depth.pop('exit_gap', None)
        depth['horizon'] = {'quote': quote, 'source': source, 'requested_at': edge['receipt']['requested_at'],
                            'before_due_ms': end - millis(quote['observed_at'])}
        if _hedge_quote_review(record, report)['status'] == 'IN_RANGE':
            read = report['hedge_readback']['quote']
            if start <= millis(read['observed_at']) <= millis(read['received_at']) < entry_end:
                entry_book = read
        if not entry_book:
            depth['same_size'] = {'gap': 'NO_IN_RANGE_DELIVERED_BOOK'}
    elif edge:
        depth['exit_gap'] = edge['gap']
    funding = funding_rows = None
    # Preserve the public-trade proxy's original interval. The delivered
    # book may have a different timestamp and therefore different settlements.
    since = min(entered, millis(entry_book['observed_at'])) if entry_book else entered
    try:
        rows, content, receipt = _history('fundingRate', since, end)
        if (len(rows) < 1000 and all(r['symbol'] == 'BTCUSDT' and type(r['fundingTime']) is int
                                    and since <= r['fundingTime'] <= end and r.get('markPrice')
                                    and Decimal(r['markPrice']).is_finite() and Decimal(r['markPrice']) > 0
                                    and Decimal(r['fundingRate']).is_finite() for r in rows)
                and len({r['fundingTime'] for r in rows}) == len(rows)):
            refs.append(register_evidence(db, {**run, 'known_at': receipt['received_at']},
                source='Binance BTCUSDT funding history through original cutoff', url=receipt['url'],
                observed_at=timestamp(end), retrieved_at=receipt['received_at'], content=content))
            funding_rows = rows
            funding = dec._amount_text(sum((Decimal(r['markPrice']) * Decimal(r['fundingRate'])
                                           for r in rows if r['fundingTime'] > entered), Decimal(0)))
    except binance_prices.ERRORS:
        # Funding unavailable is distinct from an observed empty interval.
        pass
    if entry_book:
        try:
            depth['same_size'] = trading_horizon.compare(record, depth, entry_book, edge['quote'], funding_rows, samples)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            # A legacy receipt without size fields cannot erase the original price comparison.
            depth['same_size'] = {'gap': 'UNVERIFIED_BOOK_TERMS'}
    samples['spot'] = _paired_spot(db, run, samples, refs, start, entry_end, end)
    try:
        samples['path'] = _hedge_path(db, run, samples, refs, result)
    except (ValueError, ArithmeticError, HTTPException):
        # Preserve valid edge samples and funding even if the interior
        # path is unverified. Never substitute an endpoint-only drawdown.
        samples['path'] = {'gap': 'PAIRED_CLOSES_UNVERIFIED'}
    proof = {'target': dec.binding(record), 'condition_id': condition['id'], 'anchor': anchor, 'end_ms': end,
             'samples': samples, 'funding': funding, 'evidence': refs}
    digest = db.put_blob(encode(proof))
    db.metadata('trading.hedge_sample.' + digest, {'known_ms': millis()}, write=True)
    return {'evidence': refs, 'samples': samples, 'anchor': anchor,
            'benchmark_comparison': {'kind': 'HEDGE', 'clock': anchor['clock'],
                **({'report_id': anchor['report_id']} if 'report_id' in anchor else {}),
                'sample_digest': digest, 'start_at': samples['entry']['at'], 'end_at': timestamp(end),
                'exit_price': samples['exit']['price'], 'funding': funding, 'fees_slippage': None,
                'basis': 'BTCUSDT 永续公开聚合成交代理，未推定个人成交。'}}


def hedge_sample(db, record, data, anchor, due, condition_id, known, evidence):
    digest = dec._text(data.get('sample_digest'), 'sample_digest returned by trading.book_quote comparison')
    tag = db.metadata('trading.hedge_sample.' + digest)
    if not tag or tag['known_ms'] > known:
        raise Conflict('obtain the observed market sample before submitting the review')
    proof = db.value(digest)
    samples = proof['samples']
    if (proof['target'] != dec.binding(record) or proof['condition_id'] != condition_id or proof['anchor'] != anchor
            or millis(samples['entry']['at']) >= hedge_entry_end(record['payload']['result'], due)
            or proof['end_ms'] != due or millis(data['end_at']) != due or not all(r in evidence for r in proof['evidence'])
            or samples['entry']['at'] != data['start_at'] or data['exit_price'] != samples['exit']['price']
            or data.get('funding') != proof['funding']
            or data.get('fees_slippage') is not None or data.get('hold_cost_difference') is not None):
        raise Conflict('use the unmodified prices, window and evidence of this exact target')
    spot = samples.get('spot')
    if spot is not None and 'gap' not in spot:
        for key in ('entry', 'exit'):
            last = hedge_entry_end(record['payload']['result'], due) - 1 if key == 'entry' else due
            point = _spot_point(db, 'BTCUSDT', spot[key]['source'], evidence, known, anchor['eligible_ms'], last,
                                first=key == 'entry')
            if point != spot[key]:
                raise Conflict('use the bound spot trades at the original hedge window edges')
    return samples


def topup_end(record, case):
    horizon = case.get('horizon') or ''
    if horizon.startswith('检查点 '):
        return millis(horizon.removeprefix('检查点 '))
    if case.get('horizon_days'):
        return record['known_ms'] + case['horizon_days'] * 86400000
    return None


def _spot_shown(report, record):
    doc = report.get('document') or {}
    terms = delivery.displayed_spot_terms(doc, report)
    spot = record['payload'].get('spot_discipline') or {}
    return (dec.binding(record) in report.get('decisions', ()) and bool(spot.get('assessments'))
            and 'allocation.spot' not in (doc.get('pending_review') or {}) and terms.get('kind') == 'SPOT'
            and all(terms.get(k) == spot.get(k) for k in ('decision', 'assessments', 'reductions', 'unresolved_assets', 'sale_terms', 'release_preferences', 'unit_preferences', 'also_holding'))
            and delivery.allocation_shown(report, 'spot'))


def _spot_questions(objects, record):
    """Use the original holding valuation, never a savings plan date or a sibling instrument's return."""
    from .trading_entry import expired_value
    payload = record['payload']
    spot = payload['spot_discipline']
    market = dec._bound_record(objects, payload['market'])
    if market['scope'] != 'PUBLIC' or market['known_ms'] > record['known_ms']:
        raise Conflict('the holding assessment requires the original public market')
    terms = dec.product_valuations(market['payload']['result'])
    holdings = (payload.get('account_statement') or {}).get('holdings') or {}
    for choice in spot['assessments'].values():
        source = choice.get('source') or ''
        term = terms.get(source.removeprefix('valuation/')) or {}
        estimate = term.get('holding_estimate') or {}
        end, days = estimate.get('checkpoint'), estimate.get('horizon_days')
        ref = (term.get('reference') or {}).get('source')
        for asset in choice['assets']:
            item = {'kind': 'SPOT', 'subject': 'spot', 'asset': asset, 'decision': choice['decision'],
                    'condition_id': 'spot/' + asset, 'due_ms': None, 'scope': 'PER_UNIT',
                    'held_quantity': (holdings.get(asset) or {}).get('quantity'),
                    'reduction': spot.get('reductions', {}).get(asset)}
            if choice.get('basis') == 'UNIT_VALUE' and choice.get('execution') != 'RELEASE_REQUIRED':
                item['gap'] = choice.get('execution', 'WALLET_BALANCE_MISSING')
                item['held_quantity'] = None
            elif choice['decision'] == 'PREFER_REDUCTION':
                # Review release through the live holding question. It is
                # neither a quoted sale nor a realized per-unit return.
                item['gap'] = 'RELEASE_REQUIRED'
            elif choice['decision'] == 'UNRESOLVED':
                item['gap'] = 'UNRESOLVED'
            elif not source.startswith('valuation/') or term.get('assessment') != choice.get('quote'):
                item['gap'] = 'UNBOUND_VALUATION'
            elif asset not in term.get('assets', ()):
                item['gap'] = 'RELATED_INSTRUMENT'
            elif (estimate.get('asset') != asset or not estimate.get('currency')
                  or expired_value(estimate, timestamp(record['known_ms']))):
                item['gap'] = 'NO_CURRENT_ESTIMATE'
            elif end or type(days) is int and days > 0:
                item.update(currency=estimate['currency'], timing='CHECKPOINT' if end else 'HOLDING_DAYS',
                            due_ms=millis(end) if end else record['known_ms'] + days * 86400000)
            else:
                item['gap'] = 'NO_HOLDING_PERIOD'
            basis = ({'asset': asset, 'reference': ref, 'currency': item['currency'],
                      'checkpoint': end, 'horizon_days': None if end else days}
                     if item['due_ms'] and ref else None)
            yield item, basis


def spot_condition(objects, record, condition_id):
    for item, _ in _spot_questions(objects, record):
        if item['condition_id'] == condition_id and item['due_ms']:
            return {'id': condition_id, 'asset': item['asset'], 'currency': item['currency'],
                    'observation_end': timestamp(item['due_ms']), 'review_at': None}
    raise Conflict('use the exact portfolio holding and its original, independently dated valuation')


def _subset_review(group, report):
    """Keep the exact subset displayed at the time, separate from an order or a change of mandate."""
    from .trading_proportional import scenario_text
    recovery = group.get('recovery') or {}
    study = group.get('research_only') or {}
    pct = study.get('pct') or recovery.get('partial_comparison_pct')
    if not pct:
        return
    case = next((c for c in group.get('cases', ()) if c['pct'] == pct), None)
    if not case or study and study.get('comparison_budget') != case['amount']:
        return
    kind = 'discounted' if study else recovery.get('partial_comparison_kind', 'retain_unvalued')
    trial = study.get('candidate') if study else case.get('research_only', {}).get(kind)
    if not trial:
        return
    terms = report['document'].get('allocation_terms', {}).get('basket-topup', {})
    clause = scenario_text(group)
    body = delivery._restore_links(delivery.publication.display(report['receipt'])['body'])
    if not clause or clause not in terms.get('required_details', ()) or clause not in body:
        return
    fields = ('assets', 'status', 'principal_by_asset', 'amount', 'entry_fee', 'conversion_cost', 'cash_held',
              'retained_before_exit', 'whole_entry_reserve', 'after_same_exit_fee', 'gross_before_costs')
    result = {'kind': kind, 'pct': pct, 'comparison_budget': case['amount'], 'price_basis': case['price_basis'],
              **{k: trial[k] for k in fields if k in trial}}
    if study:
        result['rule_review'] = study['rule_review']
    if kind == 'positive_subset':
        # The same comparison also mentions the cost of keeping all priced legs. Count the edition once.
        result['all_valued'] = {k: v for k, v in case['research_only']['retain_unvalued'].items() if k in fields}
    return result


def _subset_outcome(item, view):
    """Revalue only the original legs, holding cash on the same basis as the full comparison."""
    study = item['subset_review']
    if (study['pct'] != view.get('pct') or view.get('currency') != item['currency']
            or study['comparison_budget'] != view.get('compared_amount')
            or view.get('cash_pct') is None or not view.get('end_at') or millis(view['end_at']) != item['due_ms']):
        return
    rates = view.get('returns_pct') or {}
    for trial in (study, study.get('all_valued')):
        legs = (trial or {}).get('principal_by_asset')
        if not legs or set(legs) != set(trial['assets']) or not legs.keys() <= rates.keys():
            continue
        gross = sum(Decimal(p) * dec._return_percent(rates[a]) / 100 for a, p in legs.items())
        result = {'gross_before_costs': dec._amount_text(gross), 'price_basis': view['price_basis']}
        if trial.get('after_same_exit_fee') and trial.get('amount') and trial.get('entry_fee') is not None:
            # The retained part earns the same cash return either way. Never prorate whole-basket costs.
            spent = Decimal(trial['amount'])
            fees = spent - sum(map(Decimal, legs.values())) + Decimal(trial['entry_fee'])
            result['minus_cash_same_exit_fee'] = dec._amount_text(
                gross - fees - spent * dec._return_percent(view['cash_pct']) / 100)
        trial['sensitivity'] = result


def evaluation(objects, payload, at, *, spot=False):
    """Freeze available comparisons before observing the result or a user trade."""
    from .retention import HOUR
    record = {'known_ms': millis(at), 'payload': payload}
    if spot:
        if not (payload.get('spot_discipline') or {}).get('assessments'):
            return []
        questions = (q for q, _ in _spot_questions(objects, record))
    else:
        questions = _questions(record)
    result = payload.get('result', {})
    conditions = {c['id']: c for c in result.get('conditions', ())}
    terms = []
    for q in questions:
        end = q.get('due_ms')
        c = conditions.get(q.get('condition_id')) or {}
        term = {k: v for k, v in q.items() if k in (
            'kind', 'decision', 'condition_id', 'basket', 'asset', 'pct', 'alternative', 'due_ms',
            'currency', 'amount', 'research_budget', 'held_quantity', 'condition_amount', 'timing', 'gap')}
        term['basis'] = 'DELIVERED'
        term['observations'] = ['ENTRY', 'EXIT', 'FEES', 'SLIPPAGE']
        term['cost_basis'] = 'BOTH_LEGS_AFTER_COSTS'
        if q['kind'] == 'HEDGE':
            term['observations'] += ['FUNDING', 'SPOT', 'OUTSTANDING_ORDERS']
            term['budget'] = 'PER_BTC'
            api = ((payload['policy'].get('futures_refresh') or {}).get('readonly_api') or {})
            tariff = api.get('commission_quote') or {}
            if (api.get('channel') == 'MACOS_KEYCHAIN' and tariff.get('symbol') == 'BTCUSDT'
                    and tariff.get('taker_bps') is not None and not tariff.get('gap')
                    and tariff.get('as_of') and millis(tariff['as_of']) <= millis(at)):
                term['fee_reference'] = {k: tariff[k] for k in ('as_of', 'taker_bps')}
            term['quote'] = (result.get('unit_assessment') or {}).get('decision_quote')
        elif q['kind'] == 'SPOT':
            term.update(budget='PER_UNIT', alternative='REDUCE' if q['decision'] == 'HOLD' else 'HOLD')
        elif q['kind'] == 'MONTHLY':
            term.update(budget=payload['policy'].get('budget', q.get('amount')),
                        alternative='RETAIN' if q.get('decision') == 'BUY' else 'SCHEDULED_PURCHASE')
        else:
            term['budget'] = q.get('research_budget') or q.get('condition_amount') or q.get('amount')
        if (not end or end <= record['known_ms'] or not q.get('condition_id') or q.get('gap')
                or q.get('decision') == 'UNRESOLVED' or q.get('timing') == 'REVIEW_PROXY'):
            # A gap is a present limitation. It cannot become a retrospective task.
            term['status'] = 'NO_COMPARABLE_BASIS'
        else:
            # The first scheduled hourly assessment after the complete source window.
            # An explicitly dated disclosure may be available later.
            close = end + HOUR
            if c.get('observation_end') and millis(c['observation_end']) == end:
                close = millis(c['close_at'])
            if close <= end:
                term.update(status='NO_COMPARABLE_BASIS', gap='NO_LATER_COLLECTION_OPPORTUNITY')
            else:
                term.update(close_ms=close, status='SCHEDULED')
        terms.append(term)
    return terms


def report_evaluations(db, report):
    limits = []
    for ref in report['decisions']:
        if ref.get('kind') != 'PLAN':
            continue
        objects = Entities(db)
        record = (trading_portfolio.bound(objects, ref) if ref.get('object_id') == trading_portfolio.OBJECT_ID
                  else dec._bound_record(objects, ref))
        if not record['payload'].get('evaluation'):
            continue
        if ref.get('object_id') == trading_portfolio.OBJECT_ID:
            if not _spot_shown(report, record):
                continue
        elif not _member_shown(db, report, ref, record['payload']['subject']):
            continue
        for term in record['payload']['evaluation']:
            if (term.get('close_ms') or 0) > millis():
                limits.append({'target': ref, 'kind': term['kind'], 'condition_id': term['condition_id'],
                               'due_ms': term['due_ms'], 'close_ms': term['close_ms'],
                               **{k: term[k] for k in ('asset', 'basket') if term.get(k)}})
    return limits


def require_window(record, condition_id, request, known):
    for term in record['payload'].get('evaluation', ()):
        if (term.get('condition_id') == condition_id and request.get('kind') == term['kind']
                and all(request.get(k) == term.get(k) for k in ('basket', 'asset') if term.get(k))
                and term.get('status') == 'SCHEDULED' and term['due_ms'] <= known < term['close_ms']
                and millis() < term['close_ms']):
            return term
    raise Conflict('no open prospective measurement window for this decision')


def _window(record, question, report, known, *, open_only, closed):
    from .retention import comparison_until, same_comparison
    for term in record['payload'].get('evaluation', ()):
        close = term.get('close_ms') or 0
        if (not close or term.get('status') != 'SCHEDULED' or term['kind'] != question['kind']
                or any(term.get(k) != question.get(k) for k in ('condition_id', 'asset', 'basket', 'due_ms'))):
            continue
        if close > known:
            return None if closed else {}
        if open_only or (closed and not closed[0] <= close < closed[1]):
            continue
        # The original receipt must already have enrolled this comparison. A retained
        # portfolio or later amendment cannot create a retrospective opportunity.
        original = {**term, 'target': dec.binding(record)}
        until = comparison_until(original)
        if until > max(known, millis()) and any(t['close_ms'] == close and same_comparison(original, t)
                                               for t in report.get('evaluation', ())):
            return {'close_ms': close, 'review_until_ms': until}
    return None


def _questions(record):
    """Use the original preferred alternative, never select the best performer after the fact."""
    payload = record['payload']
    result = payload['result']
    policy = payload['policy']
    conditions = result.get('conditions') or []
    first = conditions[0] if conditions else {}
    base = {'decision': result.get('decision'), 'condition_id': first.get('id'), 'subject': payload['subject']}
    if policy.get('kind') == 'POSITION' and payload['subject'] == dec.POSITION_SUBJECT:
        unit = _priced_hedge_unit(result)
        horizon = unit.get('protection', {}).get('until')
        deadline = horizon or first.get('observation_end') or first.get('review_at')
        end = millis(deadline) if deadline and unit else None
        if end and (entry_end := hedge_entry_end(result, end)) < end:
            base['entry_until_ms'] = entry_end
        yield {**base, 'kind': 'HEDGE', 'position_status': policy.get('position_status'),
               'method_version': unit.get('decision_version', 1),
               'alternative': unit.get('protection', {}).get('alternative'),
               'branches': {name: b['decision'] for name, b in result.get('conditional_actions', {}).items()},
               'cover_timing': result.get('cover_timing'), 'quote_gap': bool(unit.get('quote_gap')),
               'timing': 'PROTECTION' if horizon else 'REVIEW_PROXY',
               'due_ms': end}
    elif policy.get('kind') == 'MONTHLY' and result.get('planned_date'):
        checkpoint = (result.get('comparison_at_price') or {}).get('checkpoint')
        yield {**base, 'kind': 'MONTHLY', 'date': result['planned_date'], 'amount': result.get('amount'),
               'due_ms': millis(checkpoint) if checkpoint else None}
    elif policy.get('kind') == 'TOPUP':
        for basket, group in result.get('topup', {}).get('groups', {}).items():
            recovery = group.get('recovery') or {}
            ids = recovery.get('condition_ids') or ()
            pct = (group.get('planned_pct') if group.get('decision') == 'BUY' else
                   (recovery.get('comparison') or {}).get('alternative_pct') or (recovery.get('conditional') or {}).get('pct')
                   or group.get('planned_pct') or recovery.get('benchmark_pct'))
            cases = group.get('cases') or []
            case = next((c for c in cases if c['pct'] == pct), None) if pct else (cases[0] if cases else None)
            complete = case and case.get('leg_values', {}).keys() == group['weights'].keys()
            stage = ('ADDITIONAL' if group.get('increment_review') else 'FIRST' if group.get('decision') == 'BUY'
                     else 'CONDITIONAL' if recovery.get('conditional') else 'NO_ENTRY')
            yield {**base, 'kind': 'TOPUP', 'basket': basket, 'decision': group.get('decision'),
                   'method_version': result['topup'].get('decision_version', 1), 'stage': stage,
                   'currency': group.get('currency'), 'condition_amount': (recovery.get('conditional') or {}).get('amount'),
                   'research_budget': (group.get('research_only') or {}).get('comparison_budget'),
                   'condition_id': ids[0] if ids else None, 'pct': case and case['pct'],
                   'amount': group.get('amount'), 'alternative': (recovery.get('comparison') or {}).get(
                       'alternative_amount', case and case['amount']),
                   'assessment': recovery.get('assessment', recovery.get('stance')),
                   'due_ms': topup_end(record, case) if complete else None}


def _observations(db, targets, known, closed=None):
    # The dependency index resolves all versions of a review, including an assessment of a
    # decision that has since been superseded. Never infer a result from the current plan.
    result = {}
    for offset in range(0, len(targets), 100):
        chunk = targets[offset:offset + 100]
        rows = db.rows('SELECT v.digest,v.known_ms,v.recorded_ms FROM dependencies d JOIN entity_versions v '
                       'ON d.source_key=v.entity_key AND d.source_version=v.version '
                       "WHERE d.target_type='BLOB' AND d.relation='BENCHMARK_TARGET' AND d.target_key IN ("
                       + ','.join(['%s'] * len(chunk)) + ') AND v.recorded_ms<=%s AND v.known_ms<=%s '
                       'ORDER BY v.recorded_ms,v.version', (*chunk, known, known))
        for row in rows:
            view = db.value(row['digest'])['payload'].get('benchmark_comparison', {})
            if view.get('clock') != 'DELIVERED' or view.get('interim') is not False:
                continue
            key = _key(view)
            if closed and key in closed:
                from .retention import settled_comparison
                item = closed[key]
                if not settled_comparison(row, view, item, item['report_id']):
                    continue
            if view.get('sampling') and key in result and not result[key].get('sampling'):
                continue
            result[key] = view
    return result


def _key(item):
    return (item['target']['digest'], item['target']['version'], item['report_id'], item['kind'],
            item.get('basket'), item.get('pct'), item.get('asset'), item['eligible_ms'], item['due_ms'])


def _hedge_quote_review(record, report):
    """Recheck the original two books using only evidence bound to this advice."""
    ref = dec.binding(record)
    sent = (report.get('attempt') or {}).get('hedge_check') or {}
    read = report.get('hedge_readback') or {}
    if read.get('decision') != ref or read.get('status') not in ('IN_RANGE', 'REASSESS', 'EXPIRED'):
        return {'status': 'UNVERIFIED'}
    if read['status'] != 'IN_RANGE':
        return {'status': read['status']}
    if sent.get('decision') != ref:
        return {'status': 'UNVERIFIED'}
    payload = record['payload']
    unit = payload['result'].get('unit_assessment') or {}
    changed = []
    try:
        confirmed = millis(report['receipt']['checked_at'])
        if (millis(read['confirmed_at']) != confirmed
                or millis(sent['checked_at']) > millis(report['attempt']['started_at'])):
            return {'status': 'UNVERIFIED'}
        for stage, check, start in (('DISPATCH', sent, record['known_ms']), ('READBACK', read, confirmed)):
            quote = check['quote']
            observed, received = millis(quote['observed_at']), millis(quote['received_at'])
            checked = millis(check['checked_at'])
            if (quote['instrument'] != 'BTCUSDT-PERP' or not start <= observed <= received <= checked <= observed + 60_000
                    or checked >= millis(trading_hedge.advice_deadline(payload['result']))
                    or not 0 < dec._decimal(quote['bidPrice'], 'bid') <= dec._decimal(quote['askPrice'], 'ask')):
                return {'status': 'UNVERIFIED'}
            if trading_hedge.taker_reversal(unit, payload['policy'], dispatch_quote=quote):
                changed.append(stage)
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
        return {'status': 'UNVERIFIED'}
    return {'status': 'REASSESS', 'taker_reversal_at': changed} if changed else {'status': 'IN_RANGE'}


def _hedge_observations(item, view, report):
    """Show the delivered result first. Earlier clocks explain price drift at the same exit."""
    observed = item['observed']
    # The first comparable trade is a price proxy, separate from a later executable book.
    check = (report.get('attempt') or {}).get('hedge_check') or {}
    if check.get('decision') == item['target'] and observed.get('entry') is not None:
        limits = trading_hedge.scenario_limits(check.get('constant_cost_sensitivity', ()))
        edge = trading_hedge.reached_scenario(limits, observed['entry'], observed['entry'])
        if edge:
            observed['entry_reached_scenario'] = {k: edge[k] for k in ('reason', 'limit')}
    readback = report.get('hedge_readback')
    if readback and readback['decision'] == item['target']:
        observed['hedge_readback'] = readback
    observed.update({k: view[k] for k in ('gross_per_btc', 'funding', 'fees_slippage', 'hold_cost_difference',
                                           'entry_minus_research', 'taker_fee_sensitivity') if k in view})
    samples = view.get('samples') or {}
    if samples.get('exit'):
        observed['exit_sample_at'] = samples['exit']['at']
    if 'spot_comparison' in view:
        observed['spot_comparison'] = view['spot_comparison']
    if samples.get('path'):
        observed['price_path'] = samples['path']
    if samples.get('depth'):
        observed['comparison_books'] = samples['depth']
    if view.get('gross_per_btc') is None:
        return
    gross, exit_price = Decimal(view['gross_per_btc']), Decimal(view['exit_price'])
    observed['before_fees_slippage_per_btc'] = (
        dec._amount_text(gross + Decimal(view['funding'])) if view.get('funding') is not None else None)

    # Shifting the start may change both settlements and costs. Compare price effects alone.
    def price_effect(price):
        difference = Decimal(price) - exit_price
        return {'gross_per_btc': dec._amount_text(difference), 'opposite_to_delivered': difference * gross < 0}

    comparison = {}
    if view.get('research_reference') is not None:
        price = view['research_reference']
        comparison['research'] = {'price': price, **price_effect(price)}
    completed = utc(delivery.publication.display(report['receipt'])['completed_at'])
    for stage, quote in (('decision', view.get('decision_quote')), ('dispatch', check.get('quote'))):
        if not isinstance(quote, dict) or quote.get('instrument') != 'BTCUSDT-PERP':
            continue
        if stage == 'dispatch' and check.get('decision') != item['target']:
            continue
        try:
            cutoff = utc(check['checked_at']) if stage == 'dispatch' else completed
            received = utc(quote['received_at'])
            if not utc(quote['observed_at']) <= received <= cutoff <= completed:
                continue
            if stage == 'decision' and millis(received) > view['decision_ms']:
                continue
            if stage == 'dispatch' and millis(received) < view['decision_ms']:
                continue
            book = {k: quote[k] for k in ('observed_at', 'bidPrice', 'askPrice')}
            if not 0 < dec._decimal(book['bidPrice'], 'bid') <= dec._decimal(book['askPrice'], 'ask'):
                continue
        except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
            continue  # Incomplete historical quotes must not hide a verified outcome.
        book['open'] = price_effect(book['bidPrice'])
        if item['position_status'] != 'ABSENT':
            book['hold_minus_cover'] = price_effect(book['askPrice'])
        comparison[stage] = book
    observed['price_comparison'] = comparison


def _status(item, view, known):
    if item.get('replaced_before_readback_at'):
        return 'NO_ACTIONABLE_WINDOW'
    if not item['condition_id'] or not item['due_ms']:
        return 'NO_FIXED_WINDOW'
    if item['eligible_ms'] >= item.get('entry_until_ms', item['due_ms']):
        return 'NO_ACTIONABLE_WINDOW'
    if item['due_ms'] > known:
        return 'NOT_DUE'
    if not view:
        return 'CLOSED_UNVERIFIED' if 'review_until_ms' in item else 'DUE_UNASSESSED'
    if item['kind'] == 'HEDGE' and millis(view['start_at']) >= item.get('entry_until_ms', item['due_ms']):
        # Older comparisons could use a first trade after the advice had expired.
        return 'NO_ACTIONABLE_WINDOW'
    item['observed'] = {k: view[k] for k in (
        'start_at', 'end_at', 'currency', 'price_basis', 'entry', 'exit_price', 'net_per_btc', 'hold_minus_cover',
        'with_short_per_btc', 'selected_minus', 'waiting_missed_gain', 'waiting_avoided_loss', 'later_minus_now',
        'observed_drawdown_pct', 'hypothetical_excess', 'comparison_gap', 'valuation_errors', 'original_budget',
        'selected_minus_alternative', 'later_status') if k in view}
    if view.get('later_status') == 'HYPOTHETICAL_UNVERIFIED_TRIGGER':
        item['observed'].pop('later_minus_now', None)
    if item['kind'] == 'SPOT':
        item['observed']['start_delay_ms'] = millis(view['start_at']) - item['eligible_ms']
        item['observed'].update({k: view[k] for k in (
            'price', 'sale_cost', 'cash_pct', 'hold_per_unit', 'reduce_per_unit', 'reduce_minus_hold_per_unit',
            'selected_minus_alternative_per_unit', 'avoided_loss_per_unit', 'missed_gain_per_unit', 'cost_gap')
            if k in view})
    if (item.get('subset_review') and view.get('condition_id') == item['condition_id']
            and millis(view['start_at']) == item['eligible_ms']):
        _subset_outcome(item, view)
    if view.get('sampling'):
        item['observed'].update(sampling=view['sampling'], cost_basis=view['cost_basis'],
                                sample_times={a: {k: leg[k].get('at') or leg[k]['session_date'] for k in ('entry', 'exit')}
                                              for a, leg in view['price_paths'].items()})
        return 'PRICE_PROXY'
    if item['kind'] == 'TOPUP':
        if view.get('condition_id') != item.get('condition_id'):
            return 'OTHER_CONDITION'
        if millis(view['start_at']) != item['eligible_ms']:
            return 'PARTIAL_WINDOW'
        if view.get('price_basis') != 'OFFER':
            return 'PRICE_PROXY'
    if item['kind'] == 'SPOT':
        if view.get('reduce_minus_hold_per_unit') is None:
            return 'INCOMPLETE_COSTS'
        if item['observed']['start_delay_ms']:
            return 'PARTIAL_WINDOW'
    if item['kind'] == 'HEDGE':
        item['scope'] = 'UNIT_SENSITIVITY'
        if item['cover_timing'] in ('AT_ZONE', 'ON_SIGNAL'):
            item['trigger'] = 'NOT_VERIFIED'
        if (view.get('net_per_btc') is None
                or (item['position_status'] != 'ABSENT' and view.get('hold_minus_cover') is None)):
            return 'INCOMPLETE_COSTS'
        if view.get('price_basis') == 'PUBLIC_TRADE_PROXY':
            return 'PRICE_PROXY'
    return 'MEASURED'


def _opportunity(record, question):
    """Identify a decision window from its mandate or original condition, never its later result."""
    payload = record['payload']
    policy, result = payload['policy'], payload['result']
    kind, subject = question['kind'], question['subject']
    if kind == 'MONTHLY':
        keys = ('calendar', 'currency', 'budget')
        if question['due_ms'] and all(policy.get(k) is not None for k in keys):
            return {'subject': subject, 'planned_date': question['date'], 'due_ms': question['due_ms'],
                    **{k: policy[k] for k in keys}}
    elif kind == 'HEDGE':
        if question['due_ms']:
            return {'subject': subject, 'timing': question['timing'], 'due_ms': question['due_ms']}
    elif kind == 'TOPUP':
        basket = question['basket']
        group = result['topup']['groups'][basket]
        opportunity = group.get('opportunity_id') or (group.get('watch') or {}).get('id')
        if opportunity:
            return {'basket': basket, 'opportunity_id': opportunity, 'policy_basis': policy.get('basis')}
        if group.get('tranche_id'):
            return {'basket': basket, 'tranche_id': group['tranche_id']}
        # Carried conditions refer to their first adoption. A predecessor is a different test.
        ids = (group.get('recovery') or {}).get('condition_ids')
        if ids and set(ids) <= {c['id'] for c in result.get('conditions', ())}:
            origins = {}
            for cid in sorted(ids):
                source = payload.get('condition_sources', {}).get(cid)
                origins[cid] = source['target'] if source else dec.binding(record)
            return {'basket': basket, 'conditions': origins}
    # Never merge legacy records merely because both lack the same identifying field.
    return None


def _group_revisions(items, identities, limit):
    """Summarize coverage without picking a winning edition or extending a deadline."""
    groups, counts = {}, defaultdict(lambda: Counter(identified=0, unidentified=0, additional_revisions=0))
    for item in items:
        kind = item['kind']
        basis, tranche = identities[_key(item)]
        totals = counts[kind]
        key = (kind, encode(basis)) if basis else _key(item)
        if key not in groups:
            groups[key] = {'kind': kind, 'basis': basis, 'revisions': []} if len(groups) < limit else None
            totals['identified' if basis else 'unidentified'] += 1
        else:
            totals['additional_revisions'] += 1
        totals['versions'] += 1
        if groups[key] is not None:
            revision = {k: item[k] for k in ('target', 'report_id', 'condition_id', 'shown_at', 'basket', 'date',
                        'eligible_ms', 'due_ms', 'entry_until_ms', 'close_ms', 'review_until_ms',
                        'status', 'decision', 'amount',
                        'alternative', 'pct', 'position_status', 'branches', 'assessment', 'timing', 'overlaps',
                        'asset', 'held_quantity', 'reduction', 'currency', 'gap', 'method_version', 'stage',
                        'condition_amount', 'research_budget', 'subset_review', 'quote_review',
                        'cover_timing', 'native_completed_at', 'last_unconfirmed_at', 'full_readback_at') if k in item}
            if tranche:
                revision['tranche_id'] = tranche
            groups[key]['revisions'].append(revision)
    selected = [g for g in groups.values() if g is not None]
    for group in selected:
        group['revisions'].sort(key=lambda r: (r['eligible_ms'], r['shown_at'], r['target']['version']))
    return {k: dict(v) for k, v in counts.items()}, selected


def _distribution(values):
    ranked = sorted(values)
    size = len(values)
    median = (ranked[(size - 1) // 2] + ranked[size // 2]) / 2
    return {'n': size, 'min': dec._amount_text(ranked[0]), 'median': dec._amount_text(median),
            'max': dec._amount_text(ranked[-1]), 'sum': dec._amount_text(sum(values))}


def _indicator_metrics(summary, item, view):
    """Execution is not inferred from a public print or an assumed cost."""
    if item['kind'] == 'HEDGE':
        spot = view.get('spot_comparison') or {}
        candidates = {'gross_per_btc': view.get('gross_per_btc'),
                      'spot_change': spot.get('spot_change'), 'net_per_btc': view.get('net_per_btc'),
                      'hold_minus_cover': view.get('hold_minus_cover'),
                      'before_slippage_per_btc': (view.get('taker_fee_sensitivity') or {}).get('before_slippage_per_btc')}
        path = (view.get('samples') or {}).get('path') or {}
        for leg, rate in path.get('drawdown_pct', {}).items():
            candidates['gross_price_drawdown_pct/' + leg] = rate
        if spot.get('spot_with_hedge') is not None and spot.get('spot_change') is not None:
            plain, protected = Decimal(spot['spot_change']), Decimal(spot['spot_with_hedge'])
            basis = spot['hedge_basis']
            candidates[basis + '/combined'] = protected
            candidates[basis + '/loss_reduction'] = min(Decimal(0), protected) - min(Decimal(0), plain)
            candidates[basis + '/effect'] = protected - plain
            candidates[basis + '/missed_upside'] = max(Decimal(0), plain - max(Decimal(0), protected))
    else:
        candidates = {k: view.get(k) for k in ('selected_minus_alternative', 'waiting_missed_gain',
                                              'waiting_avoided_loss')}
    for field, value in candidates.items():
        if value is not None:
            summary['proxy_metrics'][field].append(Decimal(value))
            if item.get('quote_review', {}).get('status') == 'IN_RANGE':
                summary['in_range_proxy_metrics'][field].append(Decimal(value))


def _coverage(items, identities, results, known):
    """First eligible edition by receipt order. Never replace an unmeasured window with a winner."""
    totals, occupied, opportunities = {}, {}, set()
    seen_by_group, due_by_group = defaultdict(set), defaultdict(set)
    for item in items:
        kind = item['kind']
        if kind not in ('HEDGE', 'TOPUP'):
            continue
        key, status = _key(item), item['status']
        name = item.get('basket') or item['subject']
        stage = item.get('stage') or item.get('position_status') or 'UNKNOWN'
        unit = 'USDT/BTC' if kind == 'HEDGE' else item.get('currency')
        group = (kind, name, stage, item['method_version'], unit)
        summary = totals.setdefault(group, {'kind': kind, 'subject': name, 'stage': stage,
                                           'method_version': item['method_version'], 'unit': unit,
                                           'observations': 0, 'due': 0, 'complete': 0,
                                           'opportunities': {'unidentified_versions': 0, 'first_due': 0,
                                                             'nonoverlapping_due': 0},
                                           'excluded': Counter(), 'metrics': defaultdict(list),
                                           'proxy_metrics': defaultdict(list), 'separate_reviews': Counter()})
        summary['observations'] += 1
        # A condition can progress from waiting to a first purchase and an addition,
        # or a hedge window can span different position states. Show each stage's
        # denominators without promoting the same original window to another trial.
        identity = identities[key][0]
        fingerprint = (kind, encode(identity)) if identity else None
        if fingerprint:
            seen_by_group[group].add(fingerprint)
        else:
            summary['opportunities']['unidentified_versions'] += 1
        if kind == 'HEDGE':
            summary.setdefault('quote_review_counts', Counter())
            summary.setdefault('in_range_proxy_metrics', defaultdict(list))
        for field in ('condition_amount', 'research_budget'):
            if item.get(field) is not None:
                summary['separate_reviews'][field] += 1
        if item.get('subset_review') and item['subset_review']['kind'] != 'discounted':
            summary['separate_reviews']['partial_comparison'] += 1
        excluded = summary['excluded']
        if not item.get('due_ms') or item['due_ms'] > known or status in ('NO_ACTIONABLE_WINDOW', 'NO_FIXED_WINDOW'):
            excluded[status] += 1
            continue
        summary['due'] += 1
        if not fingerprint:
            excluded['NO_ORIGINAL_OPPORTUNITY'] += 1
            continue
        due_by_group[group].add(fingerprint)
        if fingerprint in opportunities:
            excluded['SAME_OPPORTUNITY'] += 1
            continue
        opportunities.add(fingerprint)
        summary['opportunities']['first_due'] += 1
        series = kind, name
        if occupied.get(series, 0) > item['eligible_ms']:
            excluded['OVERLAPPING_HORIZON'] += 1
            continue
        occupied[series] = item['due_ms']
        summary['opportunities']['nonoverlapping_due'] += 1
        view = results.get(key) or {}
        if kind == 'HEDGE':
            summary['quote_review_counts'][item['quote_review']['status']] += 1
            if view:
                depth = (view.get('samples') or {}).get('depth') or {}
                pair = depth.get('same_size') or {}
                reason = ('SAME_SIZE_BEFORE_SLIPPAGE' if 'net_before_unobserved_slippage_usdt' in pair
                          else pair.get('gap') or depth.get('exit_gap') or depth.get('gap') or 'NO_PAIRED_BOOKS')
                summary.setdefault('book_comparison_counts', Counter())[reason] += 1
        if status in ('PRICE_PROXY', 'INCOMPLETE_COSTS') and view:
            _indicator_metrics(summary, item, view)
        if status != 'MEASURED':
            excluded[status] += 1
            continue
        if kind == 'TOPUP' and (stage == 'CONDITIONAL' or view.get('later_status') == 'HYPOTHETICAL_UNVERIFIED_TRIGGER'
                                and view.get('selected_minus_alternative') is None):
            excluded['CONDITIONAL_ONLY'] += 1
            continue
        if kind == 'HEDGE':
            if item['quote_review']['status'] != 'IN_RANGE':
                excluded['HEDGE_QUOTE_' + item['quote_review']['status']] += 1
                continue
            if view.get('price_basis') == 'PUBLIC_TRADE_PROXY' or item.get('trigger') == 'NOT_VERIFIED':
                excluded['HEDGE_TRADE_PROXY_OR_TRIGGER'] += 1
                continue
            delta = None
            if stage == 'ABSENT':
                net = Decimal(view['net_per_btc'])
                delta = net if item['decision'] == 'INCREASE' else -net
            elif stage == 'PRESENT' and {item['decision'], item.get('alternative')} == {'KEEP', 'EXIT'}:
                gain = Decimal(view['hold_minus_cover'])
                delta = gain if item['decision'] == 'KEEP' else -gain
            if delta is None:
                excluded['NO_QUANTIFIED_HEDGE_PAIR'] += 1
                continue
        else:
            if item.get('decision') not in ('WAIT', 'BUY') or view.get('selected_minus_alternative') is None:
                excluded[view.get('comparison_gap') or 'NO_FORMAL_PAIR'] += 1
                continue
            delta = Decimal(view['selected_minus_alternative'])
        metrics = summary['metrics']
        summary['complete'] += 1
        metrics['selected_minus_alternative'].append(delta)
        for field in ('waiting_missed_gain', 'waiting_avoided_loss'):
            if field in view and item['decision'] == 'WAIT':
                metrics[field].append(Decimal(view[field]))
        if view.get('later_status') in ('AFTER_CONFIRMED_CONDITION', 'RETAINED_CASH'):
            metrics['later_minus_now'].append(Decimal(view['later_minus_now']))
        for asset, pair in view.get('valuation_errors', {}).items():
            for field in ('outside_range_by', 'actual_minus_base'):
                if field in pair:
                    metrics[asset + '/' + pair['unit'] + '/' + field].append(Decimal(pair[field]))
        for path, value in view.get('observed_drawdown_pct', {}).items():
            metrics['observed_drawdown_pct/' + path].append(Decimal(value))
    for group, summary in totals.items():
        summary['opportunities'].update(identified=len(seen_by_group[group]), due=len(due_by_group[group]))
        summary['excluded'] = dict(summary['excluded'])
        summary['separate_reviews'] = dict(summary['separate_reviews'])
        if 'quote_review_counts' in summary:
            summary['quote_review_counts'] = dict(summary['quote_review_counts'])
        if 'book_comparison_counts' in summary:
            summary['book_comparison_counts'] = dict(summary['book_comparison_counts'])
        for field in ('metrics', 'proxy_metrics', 'in_range_proxy_metrics'):
            if field not in summary:
                continue
            summary[field] = {k: _distribution(v) for k, v in summary[field].items()}
    return list(totals.values())


def _collected_samples(db, run, items):
    """Expose a committed sample only for the exact, still unmeasured window in this run."""
    if not items:
        return
    from .trading import _read_source
    known = millis(run['known_at'])
    pending = {encode(item['comparison']): item for item in items}
    missing = set()
    for op in db.rows("SELECT request_digest,result_digest FROM operations WHERE status='COMMITTED' "
                      "AND operation_id LIKE %s AND finished_ms<=%s ORDER BY finished_ms DESC,operation_id",
                      ('hourly:' + run['ref'] + ':book_quote:%', known)):
        req = _read_source(db, op['request_digest'], missing) or {}
        params = req.get('params') or {}
        if (req.get('method') != 'trading.book_quote' or params.get('run_ref') != run['ref']
                or params.get('symbol') != 'BTCUSDT-PERP' or 'comparison' not in params):
            continue
        query = params['comparison']
        item = pending.pop(encode(query), None)
        if not item:
            continue
        try:
            record = dec._bound_record(Entities(db), query['target'])
            term = require_window(record, query['condition_id'], {**query, 'kind': 'HEDGE'}, known)
            receipt = db.value(op['result_digest'])
            observed = receipt['benchmark_comparison']
            anchor = receipt['anchor']
            if (term['due_ms'] != millis(item['due_at']) or anchor['eligible_ms'] != millis(item['eligible_at'])
                    or any(query[k] != anchor.get(k) or query[k] != observed.get(k) for k in ('clock', 'report_id'))):
                raise Conflict('wrong hedge comparison window')
            hedge_sample(db, record, observed, anchor, term['due_ms'], query['condition_id'], known, receipt['evidence'])
            item['sample'] = receipt
        except (KeyError, TypeError, ValueError, OSError, Conflict) as problem:
            # The original operation exists. Never suggest running it again.
            item['sample_gap'] = type(problem).__name__
        if not pending:
            break


def due_protection(db, run):
    """Surface unmeasured delivered windows, including superseded versions. No sampling or review here."""
    from .trading import destination
    at = run['known_at']
    start = db.one("SELECT MIN(e.first_identified_ms) AS first_ms FROM revision_index i "
                   "JOIN entities e ON e.entity_key=i.entity_key AND i.version=e.current_version "
                   "WHERE i.required_until_ms>%s AND e.kind='DELIVERY' "
                   "AND e.scope='PERSONAL' AND e.product=%s AND e.object_id LIKE %s",
                   (millis(at), delivery._channel(destination(db)), delivery.REPORT + '%'))['first_ms']
    if start is None or start >= millis(at):
        return {'as_of': at, 'due': 0, 'items': []}
    since = timestamp(start - 1)
    try:
        history = _performance(db, at, from_at=since, kind='HEDGE', timing='PROTECTION', limit=100, open_only=True)
    except (ValueError, Conflict, KeyError, OSError) as error:
        # An unavailable old receipt must not suppress today's time-sensitive decision.
        return {'as_of': at, 'from_at': since, 'due': None, 'items': [], 'history_gap': type(error).__name__}
    due = history['counts'].get('HEDGE', {}).get('DUE_UNASSESSED', 0)
    pending = sorted((i for i in history['items'] if i['status'] == 'DUE_UNASSESSED'),
                     key=lambda i: (i['due_ms'], i['eligible_ms']))
    items = [{'comparison': {k: item[k] for k in ('target', 'condition_id', 'report_id', 'clock')},
              'eligible_at': timestamp(item['eligible_ms']), 'due_at': timestamp(item['due_ms'])}
             for item in pending[:12]]
    # Derive the operation label from the delivered comparison, not the
    # position of the row in a changing due list. The client scopes it to this run.
    for row in items:
        row['sample_label'] = 'sample-' + fingerprint(encode(row))[:40]
    _collected_samples(db, run, items)
    return {'as_of': at, 'from_at': since, 'due': due, 'items': items, 'truncated': len(items) < due,
            **({'next_due_at': history['next_due_at']} if history.get('next_due_at') else {}),
            'unverified_receipts': history['excluded'].get('unverified_receipts', 0)}


def daily_outcomes(db, at, start, end):
    """Summarize by the original close day, even if the receipt is much older."""
    if not millis(start) < millis(end) <= millis(at):
        raise ValueError('review only a completed day')
    period = millis(start), millis(end)
    summary = {'day': start.date().isoformat(), 'hypothetical': True}
    try:
        history = _performance(db, at, from_at=timestamp(0), closed=period, limit=1)
    except (Conflict, ValueError, TypeError, KeyError, OSError) as error:
        return {**summary, 'history_gap': type(error).__name__}
    # A missed observation and an incomplete price comparison are not a new
    # recommendation. Only non-overlapping original pairs can contribute to net results.
    return {**summary, 'versions': history['counts'], 'excluded': history['excluded'],
            'opportunities': history['opportunity_counts'], 'reliability': history['reliability']}


def performance(db, at, *, from_at, to_at=None, kind=None, limit=12, grouped=False, timing=None):
    """Coverage by delivered recommendation. A group or a window is not an independent trial."""
    return _performance(db, at, from_at=from_at, to_at=to_at, kind=kind, limit=limit, grouped=grouped, timing=timing)


def _performance(db, at, *, from_at, to_at=None, kind=None, limit=12, grouped=False, timing=None,
                 open_only=False, closed=None, book_windows=None):
    from .trading import destination
    since, until, known = millis(from_at), millis(to_at or at), millis(at)
    if not since < until <= known or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('use a past receipt interval, and limit between 1 and 100')
    if kind not in (None, 'HEDGE', 'MONTHLY', 'TOPUP', 'SPOT'):
        raise ValueError('select a measurable recommendation type')
    if timing is not None and (kind != 'HEDGE' or timing not in ('PROTECTION', 'REVIEW_PROXY')):
        raise ValueError('only HEDGE has PROTECTION and REVIEW_PROXY clocks')
    if type(grouped) is not bool:
        raise ValueError('grouped must be a boolean')
    rows = db.rows('SELECT e.object_id,v.digest FROM entities e JOIN entity_versions v '
                   'ON e.entity_key=v.entity_key AND v.version=e.current_version '
                   'JOIN revision_index i ON i.entity_key=v.entity_key AND i.version=v.version '
                   "WHERE e.kind='DELIVERY' AND e.scope='PERSONAL' AND e.active=0 AND e.product=%s "
                   'AND e.object_id LIKE %s AND i.required_until_ms>%s '
                   'AND v.recorded_ms>=%s AND v.recorded_ms<=%s ORDER BY v.recorded_ms',
                   (delivery._channel(destination(db)), delivery.REPORT + '%', max(known,millis()), since, known))
    objects, receipts, excluded = Entities(db), [], Counter()
    for row in rows:
        report = db.value(row['digest'])['payload']
        if report.get('status') != 'DELIVERED':
            continue
        selected = report.get('decisions', ())
        if open_only or closed:
            selected = [t['target'] for t in report.get('evaluation', ()) if (not kind or t['kind'] == kind)
                        and (t['close_ms'] > known if open_only else closed[0] <= t['close_ms'] < closed[1])]
            if not selected:
                continue
        try:
            shown = _receipt_time(db, report, known)
        except (ValueError, KeyError, TypeError):
            excluded['unverified_receipts'] += 1
            continue
        if since <= shown < until:
            receipts.append((shown, row['object_id'], report, selected))
    items, seen, identities = [], set(), {}

    def add_spot(shown, report_id, report):
        ref = next((r for r in report.get('decisions', ()) if r['object_id'] == trading_portfolio.OBJECT_ID), None)
        if not ref:
            excluded['no_portfolio'] += 1
            return
        record = trading_portfolio.bound(objects, ref)
        if not _spot_shown(report, record):
            excluded['not_shown_as_current'] += 1
            return
        if shown < max(record['known_ms'], record['recorded_ms']):
            excluded['inconsistent_clock'] += 1
            return
        if ref['version'] in seen:
            excluded['repeated_decisions'] += 1
            return
        seen.add(ref['version'])
        for question, basis in _spot_questions(objects, record):
            window = _window(record, question, report, known, open_only=open_only, closed=closed)
            if window is None:
                continue
            item = {**question, **window, **delivery.delayed_readback(report), 'target': ref, 'report_id': report_id,
                    'clock': 'DELIVERED', 'shown_at': timestamp(shown), 'eligible_ms': shown}
            items.append(item)
            identities[_key(item)] = (basis, None)

    for shown, report_id, report, selected in sorted(receipts):
        if kind == 'SPOT' or (closed and any(r['object_id'] == trading_portfolio.OBJECT_ID for r in selected)):
            add_spot(shown, report_id, report)
        if kind == 'SPOT':
            continue
        for ref in report.get('decisions', ()):
            if ref not in selected or ref['kind'] != 'PLAN' or not ref['object_id'].startswith(dec.PERSONAL_PREFIX):
                continue
            subject = ref['object_id'].removeprefix(dec.PERSONAL_PREFIX)
            if kind and kind != ('HEDGE' if subject == dec.POSITION_SUBJECT else
                                 'TOPUP' if subject == 'basket-topup' else 'MONTHLY'):
                continue
            key = (ref['object_id'], ref['version'], ref['digest'])
            if key in seen:
                excluded['repeated_decisions'] += 1
                continue
            if not _member_shown(db, report, ref, subject):
                excluded['not_shown_as_current'] += 1
                continue
            record = dec._bound_record(objects, ref)
            if shown < max(record['known_ms'], record['recorded_ms']):
                excluded['inconsistent_clock'] += 1
                continue
            seen.add(key)
            for question in _questions(record):
                window = _window(record, question, report, known, open_only=open_only, closed=closed)
                if window is None:
                    continue
                if not kind or kind == question['kind']:
                    if timing and question['timing'] != timing:
                        excluded['other_timing'] += 1
                        continue
                    item = {**question, **window, **delivery.delayed_readback(report),
                            'target': ref, 'report_id': report_id, 'clock': 'DELIVERED',
                            'shown_at': timestamp(shown), 'eligible_ms': _eligible(record, shown, question['kind'])}
                    if question['kind'] == 'HEDGE':
                        item['quote_review'] = _hedge_quote_review(record, report)
                    items.append(item)
                    topup = record['payload']['result'].get('topup') or {}
                    group = topup.get('groups', {}).get(question.get('basket'), {})
                    if group and (study := _subset_review(group, report)):
                        item['subset_review'] = study
                    identities[_key(item)] = (_opportunity(record, question), group.get('tranche_id'))
    completed = {_key(i): i for i in items if 'review_until_ms' in i}
    results = _observations(db, sorted({item['target']['digest'] for item in items}), known, completed)
    replacements = _replacements(db, (i['target'] for i in items), known)
    reports = {name: report for _, name, report, _ in receipts}
    counts = defaultdict(Counter)
    occupied = {}
    for item in items:
        if replaced := _replaced_at(replacements, item['target'], reports[item['report_id']]):
            item['replaced_before_readback_at'] = replaced
        item['status'] = _status(item, results.get(_key(item)), known)
        if (book_windows is not None and item['status'] == 'NOT_DUE' and item['kind'] == 'HEDGE'
                and item['timing'] == 'PROTECTION' and item['quote_review']['status'] == 'IN_RANGE'):
            from .trading_horizon import include_window
            include_window(book_windows, item, reports[item['report_id']])
        totals = counts[item['kind']]
        totals[item['status']] += 1
        if item['status'] in ('MEASURED', 'DUE_UNASSESSED', 'INCOMPLETE_COSTS', 'PRICE_PROXY',
                              'PARTIAL_WINDOW', 'CLOSED_UNVERIFIED'):
            series = (item['kind'], item.get('asset') or item.get('basket', item['subject']))
            item['overlaps'] = occupied.get(series, 0) > item['eligible_ms']
            if not item['overlaps']:
                totals['nonoverlapping_due'] += 1
                occupied[series] = item['due_ms']
            if item.get('timing') == 'REVIEW_PROXY':
                totals['review_proxy_due'] += 1
    coverage = _coverage(items, identities, results, known)
    priority = {'DUE_UNASSESSED': 0, 'INCOMPLETE_COSTS': 1, 'PRICE_PROXY': 2, 'PARTIAL_WINDOW': 2,
                'MEASURED': 3, 'NOT_DUE': 4}
    items.sort(key=lambda item: (priority.get(item['status'], 4), -(item['due_ms'] or 0)))
    summary, groups = _group_revisions(items, identities, limit if grouped else 0)
    for category in ('TOPUP', 'HEDGE'):
        if category in summary:
            by_stage = [row for row in coverage if row['kind'] == category]
            summary[category].update(
                due=sum(r['opportunities']['first_due'] for r in by_stage),
                nonoverlapping_due=sum(r['opportunities']['nonoverlapping_due'] for r in by_stage),
                complete=sum(r['complete'] for r in by_stage))
    base = {'as_of': at, 'from_at': from_at, 'to_at': to_at or at, 'confirmed_reports': len(receipts),
            'excluded': dict(excluded), 'opportunity_counts': summary, 'hypothetical': True, 'reliability': coverage}
    if timing:
        base['timing'] = timing
    if open_only and kind == 'HEDGE' and timing == 'PROTECTION':
        # Use all actionable delivered windows, before presentation limits.
        # A scheduled comparison is not a sample or a due obligation yet.
        next_due = min((row['due_ms'] for row in items if row['status'] == 'NOT_DUE'), default=None)
        if next_due is not None:
            base['next_due_at'] = timestamp(next_due)
    version_counts = {k: dict(v) for k, v in counts.items()}
    if grouped:
        return {**base, 'version_counts': version_counts, 'version_total': len(items),
                'group_total': sum(n['identified'] + n['unidentified'] for n in summary.values()), 'groups': groups}
    for item in items[:limit]:
        if item['kind'] == 'HEDGE' and 'observed' in item:
            _hedge_observations(item, results[_key(item)], reports[item['report_id']])
    return {**base, 'counts': version_counts, 'total': len(items), 'items': items[:limit]}
