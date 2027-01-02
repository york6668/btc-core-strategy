"""Fill only the requested, closed BTC intervals. No trading or account data here."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from http.client import HTTPException
import hashlib
import json
from math import fsum, isclose
from urllib.parse import parse_qsl, urlencode, urlsplit

import market_observation as market
from btc_node.binance_prices import BTC_VENUES, btc_window
from btc_node.codec import stamp


def _plan(venue, first, stop, step):
    source = BTC_VENUES[venue][0]
    item = market.spec(venue, source, 'OI' if venue == 'OI' else 'CANDLES', step, (stop - first) // step)
    meta = market._request_plan(item, stop)
    return item, meta['endpoint'], meta['parameters']


def _same_product(ref, venue, step, endpoint, first, stop):
    """A different contract, quote unit or step is never a substitute."""
    url = urlsplit(ref['url'])
    if url._replace(query='').geturl() != endpoint:
        return False
    pairs = parse_qsl(url.query, keep_blank_values=True)
    p = dict(pairs)
    if len(p) != len(pairs):
        return False
    period = '5m' if step == 300 else '1h'
    try:
        if venue == 'KRAKEN':
            if not (set(p) == {'pair', 'interval', 'since'} and p['pair'] == 'XBTUSD'
                    and int(p['interval']) * 60 == step):
                return False
            lo, hi = int(p['since']), market.timestamp(ref['observed_at'])
        elif venue == 'COINBASE':
            if set(p) != {'granularity', 'start', 'end'} or int(p['granularity']) != step:
                return False
            lo, hi = market.timestamp(p['start']), market.timestamp(p['end'])
        else:
            field = 'period' if venue == 'OI' else 'interval'
            if (set(p) - {field, 'symbol', 'limit', 'startTime', 'endTime'} or p.get(field) != period
                    or p.get('symbol') != ('BTCUSDC' if venue == 'USDC' else 'BTCUSDT')):
                return False
            lo, hi = int(p['startTime']) / 1000, (int(p['endTime']) + int(venue != 'OI')) / 1000
        return lo < stop and hi > first
    except (ValueError, KeyError, TypeError, OverflowError):
        return False


def _merge(result, rows, source, known, *, until):
    """Preserve both the period of each observation and when it was obtained."""
    used = []
    for row in rows:
        at = market.timestamp(row['time'])
        if at not in result['wanted'] or market.timestamp(row.get('end', row['time'])) > until:
            continue
        if at in result['rows'] and result['rows'][at] != row:
            raise ValueError('conflicting BTC observations for ' + result['venue'] + ' at ' + row['time'])
        if at not in result['rows']:
            used.append(row['time'])
            result['rows'][at] = row
    if used:
        result['sources'].append({'source': source, 'retrieved_at': known, 'times': used})


def _missing(result, step):
    missing = sorted(result['wanted'] - result['rows'].keys())
    while missing:
        low = high = missing.pop(0)
        while missing and missing[0] == high + step:
            high = missing.pop(0)
        if result['venue'] == 'OI':
            # Open interest is an instantaneous sample. Query both ends
            # even if only a single boundary point is missing.
            if high == low:
                if high < max(result['wanted']):
                    high += step
                else:
                    low -= step
        else:
            high += step
        yield low, high


def _fetch(group):
    client = market.PublicClient(timeout=6)
    replies, blocked = [], None
    for venue, item, endpoint, params, end in group:
        if blocked:
            replies.append((venue, None, None, blocked))
            continue
        try:
            raw = client.read_text(endpoint, params)
            seen = datetime.now(timezone.utc)
            if seen.timestamp() < end:
                raise ValueError('not closed')
            rows = market.normalize(item, json.loads(raw), end)
            source = {'source': 'BTC ' + venue + ' closed public window', 'url': endpoint + '?' + urlencode(params),
                      'observed_at': stamp(datetime.fromtimestamp(end, timezone.utc)),
                      'retrieved_at': stamp(seen), 'content': raw}
            replies.append((venue, rows, source, None))
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError, HTTPException) as exc:
            status = getattr(exc, 'code', None)
            error = 'HTTP_' + str(status) if status else type(exc).__name__
            if status in (401, 403, 429):
                blocked = error
            replies.append((venue, None, None, error))
    return replies


def request(query, call, run_key):
    from trading_client import _originals, bitstamp_request
    # Only this validation precedes all service, source and evidence calls.
    # Never classify failures after the first call as unsubmitted.
    try:
        first, stop = btc_window(query)
    except (ValueError, OverflowError, OSError):
        return {'ok': False, 'error': 'INVALID_BTC_WINDOW', 'effect': 'NOT_SUBMITTED',
                'message': '本段取证尚未提交。核对时区、互异场所和已闭合的整点或五分钟边界，限 1 至 240 根。'
                           '普通对照使用 h.closed，指定观察期保留原起止。'}
    ready = call('trading.public', {'btc_window': query})
    if not ready['ok']:
        return ready
    context = ready['result']

    def save(source):
        token = hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()
        return call('trading.evidence', source, 'btc-window:' + run_key + ':' + token)

    batch = collect(query, context, first, stop, None, save, read_many=lambda refs: _originals(refs, call))
    if not batch['ok']:
        return batch
    data = batch['result']
    for view in data.values():
        flow = _taker_flow(view, first, stop, query['step_seconds'])
        if flow:
            view['flow'] = flow
    if 'BITSTAMP' in query['venues']:
        bitstamp = bitstamp_request({k: v for k, v in query.items() if k != 'venues'}, context, call, run_key)
        if not bitstamp['ok']:
            return bitstamp
        data['BITSTAMP'] = bitstamp['result']
    pairs = spot_net_quote(data, stop, query['step_seconds'])
    by_time = _by_time(data, first, stop, query['step_seconds'])
    refs = {row['source']['digest']: row['source'] for view in data.values() for row in view['sources']}
    return {'ok': True, 'result': {'requested': query, 'market_cutoff': context['market_cutoff'],
                                   'venues': data, 'evidence': list(refs.values()),
                                   **({'by_time': by_time} if by_time else {}),
                                   **({'spot_net_quote': pairs} if pairs else {})}}


def _net_quote(row):
    return 2 * Decimal(str(row['taker_buy_quote'])) - Decimal(str(row['quote_volume']))


def _by_time(data, first, stop, step):
    """Read the closed bars across venues without deciding which condition was met."""
    names = [name for name in data if name != 'OI']
    if step != 300 or 'PERP' not in names or len(names) < 2:
        return None
    fields = []
    rows = {at: [] for at in range(first, stop, step)}
    for name in names:
        view = data[name]
        flow = name in ('USDT', 'USDC')
        columns = ['net_taker_quote'] if flow else ['low', 'close']
        fields.extend(name + '.' + key for key in columns)
        # Bitstamp uses the request cadence and ISO key, not time/end columns.
        if name == 'BITSTAMP':
            valid = view.get('pair') == 'BTC/USD' and view['requested']['step_seconds'] == step
        else:
            source = market.SOURCE_INFO[BTC_VENUES[name][0]]
            valid = (view['venue'] == name and view['instrument'] == source['instrument']
                     and view['kind'] == 'CANDLES')
        covered = {key for ref in view['sources'] for key in ref['times']}
        selected = {}
        if valid:
            for key, row in view['rows'].items():
                at = market.timestamp(key)
                if at not in rows or key not in covered:
                    continue
                if name != 'BITSTAMP' and (market.timestamp(row['time']) != at
                                           or market.timestamp(row['end']) != at + step):
                    continue
                if flow:
                    values = [format(_net_quote(row), 'f') if row.get('taker_buy_quote') is not None
                              and row.get('quote_volume') is not None else None]
                else:
                    values = [row.get(k) for k in columns]
                selected[at] = values
        for at, cells in rows.items():
            cells.extend(selected.get(at, [None] * len(columns)))
    return {'fields': fields, 'rows': {market.iso(at): cells for at, cells in rows.items()}}


def spot_net_quote(data, stop, step):
    """Compare only complete spot windows, keeping each book in its own quote unit."""
    return {span: pair for span, pair in _spot_totals(data, stop, step).items() if len(pair) == 2}


def _spot_totals(data, stop, step):
    if step not in (300, 3600) or not all(k in data for k in ('USDT', 'USDC')):
        return {}
    bars = {}
    for name in ('USDT', 'USDC'):
        view = data[name]
        if view['venue'] != name or view['instrument'] != 'BTC' + name:
            return {}
        values = bars[name] = {}
        for row in view['rows'].values():
            at = market.timestamp(row['time'])
            if (not stop - 3600 <= at < stop or market.timestamp(row['end']) != at + step
                    or row.get('quote_volume') is None or row.get('taker_buy_quote') is None):
                continue
            if at in values:
                raise ValueError('repeated observation for ' + name + ' at ' + row['time'])
            values[at] = _net_quote(row)
    out = {}
    for minutes in ((60, 15, 5) if step == 300 else (60,)):
        times = range(stop - minutes * 60, stop, step)
        out[str(minutes) + 'm'] = {k: format(sum(v[t] for t in times), 'f') for k, v in bars.items()
                                    if all(t in v for t in times)}
    return out


def admitted_spot_net(stop, hourly, originals, *, used=None):
    """Frozen observations only. No downloads, new receipts or inferences across gaps."""
    first = stop - 3600
    rows, plans = {}, {}
    for step in (300, 3600):
        rows[step] = {}
        for name in ('USDT', 'USDC'):
            item, endpoint, _ = _plan(name, first, stop, step)
            plans[step, name] = (item, endpoint)
            view = rows[step][name] = dict(venue=name, instrument='BTC' + name, rows={}, sources=[],
                                         wanted=set(range(first, stop, step)))
            if step == 3600 and name == 'USDT':
                _merge(view, hourly, None, None, until=stop)
    for url, ref, doc in originals:
        end = market.timestamp(ref['observed_at'])
        if not first < end <= market.timestamp(ref['known_at']):
            continue
        for (step, name), (item, endpoint) in plans.items():
            if not _same_product({**ref, 'url': url}, name, step, endpoint, first, stop):
                continue
            try:
                content = json.loads(doc['content'])
                parts = market.normalize(item, content, stop)
            except (ValueError, TypeError, KeyError, ArithmeticError, OverflowError):
                continue
            _merge(rows[step][name], parts['rows'], ref, ref['known_at'], until=min(stop, end))
    out = _spot_totals(rows[300], stop, 300)
    complete = set(out['60m'])
    hour = _spot_totals(rows[3600], stop, 3600)['60m']
    # A complete hour from twelve closed bars has the same horizon as
    # the direct hour on the other book. Never add overlapping windows.
    for key, value in hour.items():
        other = out['60m'].get(key)
        if other is not None and not isclose(float(other), float(value), abs_tol=1e-6, rel_tol=1e-12):
            raise ValueError('conflicting BTC ' + key + ' active flows on the same hour. Check both originals')
        out['60m'][key] = value
    paired = {span: pair for span, pair in out.items() if len(pair) == 2}
    if used is not None:
        for step, books in rows.items():
            for name, view in books.items():
                earliest = min((stop - int(k[:-1]) * 60 for k in paired
                                if ((step == 300 and (k != '60m' or name in complete))
                                    or (step == 3600 and k == '60m' and name in hour))), default=stop)
                for source in view['sources']:
                    if source['source'] and any(market.timestamp(t) >= earliest for t in source['times']):
                        used.add(source['source']['digest'])
    return paired


def _taker_flow(view, first, stop, step):
    # The quote asset differs across BTC books. Keep them separate and
    # never use a partial window or missing aggressor side as zero.
    venue = view['venue']
    if venue not in ('USDT', 'USDC', 'PERP') or view['status'] != 'OBSERVED' or view['missing_times']:
        return
    info = market.SOURCE_INFO[BTC_VENUES[venue][0]]
    bars = list(view['rows'].values())
    keys = ('volume_btc', 'quote_volume', 'taker_buy_btc', 'taker_buy_quote')
    if not bars or any(row.get(k) is None for row in bars for k in keys):
        return
    summary = market.summarize_candles(bars, first, stop, step, sum_values=fsum)
    if summary['complete']:
        values = summary['measurements']
        return {'quote_unit': info['quote_unit'], 'net_taker_btc': values['net_taker_btc'],
                'net_taker_quote': values['net_taker_quote']}


def collect(query, context, first, stop, read, save, *, read_many=None):
    """Use one bounded observation and gap-fill path for public analysis and later comparisons."""
    step = query['step_seconds']
    cutoff = market.timestamp(context['market_cutoff'])
    by_host, data, needed = {}, {}, []
    for venue in query['venues']:
        if venue == 'BITSTAMP':
            continue
        spec, endpoint, _ = _plan(venue, first, stop, step)
        view = data[venue] = {'venue': venue, 'instrument': market.SOURCE_INFO[spec['source']]['instrument'],
                              'kind': spec['kind'], 'rows': {}, 'sources': [], 'failures': [],
                              'wanted': set(range(first, stop + int(venue == 'OI'), step))}
        _merge(view, context['rows'].get(venue, ()), context['market_evidence'],
               context['market_known_at'], until=cutoff)
        for ref in context['run_originals']['sources']:
            if _same_product(ref, venue, step, endpoint, first, stop):
                needed.append((view, spec, ref))
    # Inspect every matching original, including overlaps, in original order.
    # A registered source conflict must stop processing before any gap fill.
    refs = [ref for _, _, ref in needed]
    packets = iter(read_many(refs) if read_many is not None else map(read, refs))
    for view, spec, ref in needed:
        original = next(packets, None)
        if original is None:
            raise ValueError('incomplete BTC original reads')
        if not original['ok']:
            return original
        doc = original['result']
        raw = market.normalize(spec, json.loads(doc['content']), stop)
        _merge(view, raw['rows'], {'type': 'BLOB', 'digest': ref['digest']}, doc['known_at'],
               until=min(market.timestamp(doc[k]) for k in ('observed_at','known_at')))
    for venue, view in data.items():
        for lo, hi in _missing(view, step):
            item, endpoint, params = _plan(venue, lo, hi, step)
            by_host.setdefault(urlsplit(endpoint).hostname, []).append((venue, item, endpoint, params, hi))
    # Parallelize independent public reads only. Commit receipts once,
    # serially, using the host's original writer and effect checks.
    with ThreadPoolExecutor(max_workers=4) as pool:
        for batch in pool.map(_fetch, by_host.values()):
            for venue, result, source, error in batch:
                view = data[venue]
                if error or not result['rows']:
                    view['failures'].append(error or 'NO_VALID_OBSERVATIONS')
                    continue
                saved = save(source)
                if not saved['ok']:
                    return saved
                _merge(view, result['rows'], saved['result'], source['retrieved_at'], until=stop)
    for view in data.values():
        missing = sorted(view.pop('wanted') - view['rows'].keys())
        view['status'] = 'OBSERVED' if not missing else 'PARTIAL_COVERAGE' if view['rows'] else 'SOURCE_UNAVAILABLE'
        view['missing_times'] = [market.iso(t) for t in missing]
        view['after_market_cutoff'] = [row['time'] for _, row in sorted(view['rows'].items())
                                       if market.timestamp(row.get('end', row['time'])) > cutoff]
        view['rows'] = {row['time']: row for _, row in sorted(view['rows'].items())}
    return {'ok': True, 'result': data}
