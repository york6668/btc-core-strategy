"""Native host adapter for the direct trading-system service."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from native_usage import require_admission
from node_bridge import decode_node_response, sync_facts


# These queries use the pinned host's original-source adapters. The Docker
# service accepts only their resulting evidence, not these HTTP requests.
_NATIVE_PUBLIC = {'event_search', 'event_slug', 'expectation_quote', 'options_expiry',
                  'issuer_filing', 'bitstamp_window', 'btc_window', 'macro'}
_DEDICATED = {'import_web_accounts', 'import_portfolio_accounts', 'import_local_futures',
              'import_accounts', 'web_sync_status'}


def native_fields():
    """Describe the same inputs request() accepts, before local receipt binding."""
    from btc_node.binance_prices import BTC_VENUES
    from btc_node.contracts import TRADING_FIELDS, TEXT, TIME, OBJECTS, BUSINESS_VERSION, obj
    result = {k: v for k, v in TRADING_FIELDS.items() if k not in _DEDICATED}
    day = {'type': 'string', 'format': 'date'}
    interval = {'start': TIME, 'end': {**TIME, 'description': 'Exclusive end of 1 to 240 closed UTC intervals.'},
                'step_seconds': {'type': 'integer', 'enum': [300, 3600]}}
    names = ['start', 'end', 'step_seconds']
    queries = {
        'btc_window': obj({**interval, 'venues': {'type': 'array', 'minItems': 1, 'uniqueItems': True,
                           'items': {'type': 'string', 'enum': list(BTC_VENUES)}}}, [*names, 'venues']),
        'bitstamp_window': obj(interval, names),
        'macro': {'oneOf': [
            obj({'source': {'enum': ['EFFR', 'CME_FED_FUNDS']}}, ['source']),
            obj({'source': {'const': 'FRED'}, 'series': {'type': 'array', 'minItems': 1, 'maxItems': 20,
                 'uniqueItems': True, 'items': {'type': 'string', 'pattern': '^[A-Z][A-Z0-9_]{0,63}$'}},
                 'start': day, 'end': day}, ['source', 'series', 'start', 'end']),
            obj({'source': {'const': 'FOMC'}, 'date': day}, ['source', 'date'])],
            'description': 'One original at a time. Check available dates and missing series. '
                           'A prior FRED edition cannot establish current readings after revisions.'},
        'issuer_filing': {**obj({'cik': {'type': ['string', 'integer']}, 'form': TEXT, 'accession': TEXT,
                                  'concept': TEXT, 'unit': TEXT, 'start': day, 'end': day,
                                  'source_version': BUSINESS_VERSION,
                                  'refresh': {'enum': ['DUE', 'EVENT', 'REVISION', 'CONFLICT']}}, ['cik', 'form']),
                          'description': 'US GAAP needs accession, concept and unit. Only the current '
                                         'source_index.market.version can be selected. source_version requires an '
                                         'accession and excludes refresh. The fiscal start needs its end.'},
        'event_search': TEXT, 'event_slug': TEXT,
        'expectation_quote': obj({'market_slug': TEXT, 'outcome': TEXT, 'as_of': TIME}, ['market_slug', 'outcome']),
        'options_expiry': day,
    }
    result['public'] = ({**result['public'][0], **queries,
                         'previous_options': {**OBJECTS, 'description': 'Only with options_expiry. '
                                              'Use the original [{url,source}] from the prior observation.'}}, [])
    result['open'] = ({'view': {'enum': ['brief', 'work']}}, [])
    for name, supplied in [('forecast', {'terms'}), ('forecast_quote', {'receipt', 'failure'}),
                           ('forecast_settle', {'receipt', 'official_receipt'}),
                           ('receiver', {'expected_destination'}), ('begin_delivery', {'expected_destination'})]:
        fields, required = result[name]
        caller = {k: v for k, v in fields.items() if k not in supplied}
        keys = [k for k in required if k not in supplied]
        if name == 'forecast':
            caller['market_slug'] = TEXT
            keys.append('market_slug')
        result[name] = (caller, keys)
    return result


def _original(ref, call):
    """Read the registered bytes only. Do not silently substitute a network read for a rejected operation."""
    loaded = call('trading.source', {'digest': ref['digest']})
    if loaded['ok']:
        _verify_original(ref, loaded['result'])
    return loaded


def _verify_original(ref, doc):
    from btc_node.codec import encode, fingerprint
    if (not isinstance(doc, dict) or fingerprint(encode(doc)) != ref['digest']
            or any(doc.get(k) != ref[k] for k in ('url', 'known_at', 'observed_at'))):
        raise ValueError('original public receipt no longer matches its registration')


def _originals(refs, call):
    # The source endpoint limits one batch to 16 registered originals and
    # 8 MiB. Read separately only when the service explicitly requires it.
    for start in range(0, len(refs), 16):
        group = refs[start:start+16]
        if len(group) == 1:
            yield _original(group[0], call)
            continue
        digests = list(dict.fromkeys(r['digest'] for r in group))
        loaded = call('trading.source', {'digests': digests})
        if not loaded['ok']:
            yield loaded
            return
        items = loaded['result']['sources']
        if not isinstance(items, dict) or items.keys() != set(digests):
            raise ValueError('incomplete registered original batch')
        for ref in group:
            item = items[ref['digest']]
            if item['status'] == 'READ_SEPARATELY':
                yield _original(ref, call)
            elif item['status'] == 'AVAILABLE':
                _verify_original(ref, item['original'])
                yield {'ok': True, 'result': item['original']}
            else:
                raise ValueError('public source unavailable for this assessment')


def _filing_rows(raw, seen, scope, cik, form, acc, concept, unit, period):
    try:
        record = json.loads(raw)
        if (not isinstance(record, dict) or str(record.get('cik')).zfill(10) != cik
                or (concept and (record.get('taxonomy') != 'us-gaap' or record.get('tag') != concept))):
            raise ValueError('SEC response does not match issuer or concept')
        if concept:
            candidates = record['units'].get(unit, [])
            if not isinstance(candidates, list):
                raise ValueError('missing concept rows')
            matched = [v for v in candidates if v['accn'] == acc and v['form'] == form]
            if any(v.get('val') is None or not v.get('end') or not v.get('filed') for v in matched):
                raise ValueError('incomplete dated concept')
            rows = [v for v in matched if all(v.get(k) == term for k, term in period.items())]
            issuer = record['entityName']
        else:
            entries = record['filings']['recent']
            keys = ('form', 'accessionNumber', 'filingDate', 'reportDate', 'acceptanceDateTime', 'primaryDocument')
            if any(not isinstance(entries[k], list) or len(entries[k]) != len(entries['form']) for k in keys):
                raise ValueError('inconsistent rows')
            rows = [{k: entries[k][i] for k in keys} for i, f in enumerate(entries['form'])
                    if f == form and (not acc or entries['accessionNumber'][i] == acc)]
            issuer = record['name']
        if not issuer:
            raise ValueError('missing issuer identity')
    except (KeyError, TypeError, ValueError, AttributeError):
        return {'ok': True, 'result': {'status': 'UNUSABLE_RECEIPT', 'requested': scope,
                                       'next': 'LIMITED', 'retrieved_at': seen}}
    return {'issuer': issuer, 'rows': rows}


def issuer_request(query, events, call, run_key, public=None):
    """Read a named SEC index or one of the issuer's standardized financial concepts."""
    allowed = {'cik', 'form', 'accession', 'concept', 'unit', 'start', 'end', 'source_version', 'refresh'}
    if not isinstance(query, dict) or query.keys() - allowed:
        raise ValueError('use the exact SEC issuer, form and optional accession or named concept')
    cik, form = str(query.get('cik')), query.get('form')
    if (not re.fullmatch('[0-9]{1,10}', cik) or not int(cik)
            or not isinstance(form, str) or not re.fullmatch('[A-Z0-9][A-Z0-9 ./-]{0,31}', form)):
        raise ValueError('use the registered CIK and exact form')
    cik = cik.zfill(10)
    acc, concept, unit = (query.get(k) for k in ('accession', 'concept', 'unit'))
    if 'accession' in query and (not isinstance(acc, str) or not re.fullmatch('[0-9]{10}-[0-9]{2}-[0-9]{6}', acc)):
        raise ValueError('use the original accession number')
    period = {k: query[k] for k in ('start', 'end') if k in query}
    for day in period.values():
        if not isinstance(day, str) or datetime.strptime(day, '%Y-%m-%d').date().isoformat() != day:
            raise ValueError('use the original ISO period dates')
    if 'start' in period and ('end' not in period or period['end'] < period['start']):
        raise ValueError('use the complete fiscal period in date order')
    if 'concept' in query or 'unit' in query or period:
        if (not acc or not isinstance(concept, str) or not re.fullmatch('[A-Za-z][A-Za-z0-9]{1,160}', concept)
                or not isinstance(unit, str) or not re.fullmatch('[A-Za-z][A-Za-z0-9/.-]{0,39}', unit)):
            raise ValueError('a US GAAP concept requires accession, concept and exact unit')
        url = 'https://data.sec.gov/api/xbrl/companyconcept/CIK' + cik + '/us-gaap/' + concept + '.json'
    else:
        url = 'https://data.sec.gov/submissions/CIK' + cik + '.json'
    scope = {**query, 'cik': cik}
    public = public or {}
    if 'refresh' in query and query['refresh'] not in ('DUE', 'EVENT', 'REVISION', 'CONFLICT'):
        raise ValueError('name the disclosure, event, amendment or conflicting observation to recheck')
    index = public.get('source_index', {})
    if 'source_version' in query:
        if not acc or 'refresh' in query:
            raise ValueError('select an accession from the current source index or request a fresh check separately')
        found = call('trading.public', {'source_history': {'version': query['source_version']}})
        if not found['ok']:
            return found
        index = found['result']['source_index']
    if 'refresh' not in query:
        # An earlier directory is not proof that there has been no new filing.
        fresh = [r for r in public.get('run_originals', {}).get('sources', ()) if r['url'] == url]
        prior = [r for r in index.get('issuer_sources', {}).get(cik, ()) if r['url'] == url] if acc else []
        candidates = prior if 'source_version' in query else list(reversed(fresh)) or prior
        if candidates:
            ref = candidates[0]
            original = _original(ref, call)
            if not original['ok']:
                return original
            seen = ref['known_at']
            decoded = _filing_rows(original['result']['content'], seen, scope, cik, form, acc, concept, unit, period)
            if 'rows' in decoded:
                rows = decoded['rows']
                if rows or fresh or 'source_version' in query:
                    return {'ok': True, 'result': {'status': 'OBSERVED' if rows else 'NOT_IN_THIS_RESPONSE',
                            'issuer': decoded['issuer'], 'requested': scope, 'retrieved_at': seen,
                            'rows': rows[:20], 'remaining': max(0, len(rows) - 20), 'reused': True,
                            'evidence': {'type': 'BLOB', 'digest': ref['digest']}}}
            if 'source_version' in query:
                return decoded
        if 'source_version' in query:
            return {'ok': True, 'result': {'status': 'NOT_REGISTERED_AT_VERSION', 'requested': scope,
                                           'next': 'CHECK_COVERAGE'}}
    try:
        raw, seen = events.get(url)
    except (OSError, ValueError) as exc:
        code = getattr(exc, 'code', None)
        return {'ok': True, 'result': {'status': 'SOURCE_UNAVAILABLE', 'requested': scope,
                                       'next': 'LIMITED' if code in (401, 403, 429) else 'CHECK_COVERAGE',
                                       'reason': 'HTTP_' + str(code) if code else type(exc).__name__}}
    decoded = _filing_rows(raw, seen, scope, cik, form, acc, concept, unit, period)
    if 'rows' not in decoded:
        return decoded
    issuer, rows = decoded['issuer'], decoded['rows']
    # The retrieval proves the state of this register at capture time. Each
    # economic period and filing date remains in its own row, including amendments.
    source = {'source': 'SEC EDGAR ' + issuer + ' ' + (concept or 'recent filings'),
              'url': url, 'observed_at': seen, 'retrieved_at': seen, 'content': raw}
    identity = hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()
    saved = call('trading.evidence', source, 'edgar:' + run_key + ':' + identity)
    if not saved['ok']:
        return saved
    return {'ok': True, 'result': {'status': 'OBSERVED' if rows else 'NOT_IN_THIS_RESPONSE',
                                    'issuer': issuer, 'requested': scope, 'retrieved_at': seen,
                                    'rows': rows[:20], 'remaining': max(0, len(rows) - 20),
                                    'evidence': saved['result']}}


def _stored_window(url, spec):
    from btc_node.binance_prices import bitstamp_window
    from urllib.parse import parse_qs, urlsplit
    if not url.startswith('https://www.bitstamp.net/api/v2/ohlc/btcusd/?'):
        return None
    try:
        parts = parse_qs(urlsplit(url).query)
        start = datetime.fromtimestamp(int(parts['start'][0]), timezone.utc)
        stop = datetime.fromtimestamp(int(parts['end'][0]) + 1, timezone.utc)
        prior = bitstamp_window(start.isoformat(), stop.isoformat(), spec['step_seconds'])
    except (KeyError, IndexError, ValueError, OverflowError, OSError):
        return None
    if prior['url'] == url and prior['start'] < spec['end'] and prior['end'] > spec['start']:
        return prior


def bitstamp_request(query, public, call, run_key):
    """Reuse the fixed receipt. Read only requested intervals outside its coverage."""
    from btc_node import binance_prices as prices
    from btc_node.codec import utc, stamp
    if not isinstance(query, dict) or set(query) != {'start', 'end', 'step_seconds'}:
        raise ValueError('use the start, exclusive end and step_seconds of the Bitstamp window')
    spec = prices.bitstamp_window(**query)
    if utc(spec['end']) > utc():
        raise ValueError('only closed Bitstamp intervals are available')
    cutoff = public['market_cutoff']
    fixed = public.get('holding_inputs', {}).get('BTC', {}).get(spec['series'])
    gap = public.get('holding_input_gaps', {}).get('BTC_' + spec['series'], {})
    wanted = list(prices.bitstamp_times(spec))
    rows, sources, failures = {}, [], []
    if fixed:
        rows.update({ts: fixed['rows'][ts] for ts in wanted if ts in fixed['rows']})
        if rows:
            sources.append({'source': fixed['source'], 'retrieved_at': fixed['retrieved_at'],
                            'times': list(rows)})
    for ref in reversed(public.get('run_originals', {}).get('sources', ())):
        prior = _stored_window(ref['url'], spec)
        if not prior or not any(ts in wanted and ts not in rows for ts in prices.bitstamp_times(prior)):
            continue
        raw = _original(ref, call)
        if not raw['ok']:
            return raw
        try:
            prior_rows = prices.bitstamp_observations(prior, {'content': raw['result']['content'], 'url': ref['url'],
                                                             'retrieved_at': ref['known_at']})['rows']
        except prices.ERRORS:
            continue
        if any(ts in rows and rows[ts] != candle for ts, candle in prior_rows.items()):
            raise ValueError('conflicting Bitstamp observations in the requested window')
        extra = {ts: candle for ts, candle in prior_rows.items() if ts in wanted and ts not in rows}
        if extra:
            rows.update(extra)
            sources.append({'source': {'type': 'BLOB', 'digest': ref['digest']}, 'retrieved_at': ref['known_at'],
                            'times': list(extra)})
    if gap.get('error') in ('HTTP_401', 'HTTP_403', 'HTTP_429'):
        failures.append(gap)
    # Group contiguous gaps once. A missing middle candle must not cause the
    # adjoining rows to be downloaded again, or a later range to be skipped.
    offset = 0
    while offset < len(wanted):
        if failures and failures[-1]['error'] in ('HTTP_401', 'HTTP_403', 'HTTP_429'):
            break
        start = wanted[offset]
        offset += 1
        if start in rows:
            continue
        while offset < len(wanted) and wanted[offset] not in rows:
            offset += 1
        end = wanted[offset] if offset < len(wanted) else spec['end']
        part = prices.bitstamp_window(start, end, spec['step_seconds'])
        try:
            raw, seen = prices.get(part['url'], dated_history=True)
            facts = prices.bitstamp_observations(part, {'content': raw, 'url': seen['url'],
                                                       'retrieved_at': seen['received_at']})
        except prices.ERRORS as error:
            code = getattr(error, 'code', None)
            failures.append({'start': start, 'end_exclusive': end, 'checked_at': stamp(), 'url': part['url'],
                             'error': 'HTTP_' + str(code) if code else type(error).__name__})
            continue
        source = {'source': 'Bitstamp BTC/USD ' + part['series'], 'url': part['url'],
                  'observed_at': facts['observed_at'], 'retrieved_at': facts['retrieved_at'], 'content': raw}
        identity = hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()
        saved = call('trading.evidence', source, 'bitstamp:' + run_key + ':' + identity)
        if not saved['ok']:
            return saved
        rows.update(facts['rows'])
        sources.append({'source': saved['result'], 'retrieved_at': facts['retrieved_at'],
                        'times': list(facts['rows'])})
    missing = [ts for ts in wanted if ts not in rows]
    return {'ok': True, 'result': {'status': ('OBSERVED' if not missing else
                                             'PARTIAL_COVERAGE' if rows else 'SOURCE_UNAVAILABLE'),
                                   'pair': 'BTC/USD', 'requested': query, 'market_cutoff': cutoff,
                                   'after_market_cutoff': [ts for ts in wanted if ts in rows and utc(ts) >= utc(cutoff)],
                                   'rows': dict(sorted(rows.items())), 'sources': sources, 'missing_times': missing,
                                   'failures': failures}}


def macro_request(query, public, call, run_key):
    """Read an immutable original first. Do not treat a ZIP response as failed text retrieval."""
    import base64
    from http.client import HTTPException
    from urllib.request import urlopen
    from btc_node import trading_macro
    url = trading_macro.endpoint(query)
    # A previous day's fixed transcript can be reused. FRED rows are revision-sensitive.
    refs = public.get('run_originals', {}).get('sources', [])
    if query['source'] == 'FOMC':
        refs = [*refs, *public.get('source_index', {}).get('macro_sources', [])]
    from btc_node.codec import millis
    prior = max((r for r in refs if r['url'] == url), key=lambda r: millis(r['known_at']), default=None)
    if prior:
        return call('trading.source', {'digest': prior['digest'], 'macro': query})
    try:
        with urlopen(url, timeout=10) as response:
            data = response.read(1_499_995)
            if response.geturl() != url or not data or len(data) > 1_499_994:
                raise ValueError('check original location and receipt size')
    except (OSError, ValueError, HTTPException) as exc:
        code = getattr(exc, 'code', None)
        return {'ok': True, 'result': {'status': 'SOURCE_UNAVAILABLE', 'requested': query, 'url': url,
                'next': 'LIMITED' if code in (401, 403, 429) else 'CHECK_COVERAGE',
                'reason': 'HTTP_' + str(code) if code else type(exc).__name__}}
    seen = datetime.now(timezone.utc).isoformat()
    source = {'source': query['source'] + ' direct original', 'url': url,
              'observed_at': seen, 'retrieved_at': seen, 'content': 'base64:' + base64.b64encode(data).decode('ascii')}
    key = hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()
    saved = call('trading.evidence', source, 'macro:' + run_key + ':' + key)
    if not saved['ok']:
        return saved
    return call('trading.source', {'digest': saved['result']['digest'], 'macro': query})


def event_request(release, method, params, operation, call, run_key):
    # The host owns public HTTP. The service records clocks, identities and market decisions.
    service = str(release / 'service')
    if service not in sys.path:
        sys.path.insert(0, service)
    from btc_node import market_events as events
    if method == 'trading.public':
        if len(params) != 1 and set(params) != {'options_expiry', 'previous_options'}:
            raise ValueError('request one source at a time')
        if 'btc_window' in params:
            from btc_windows import request as venue_request
            return venue_request(params['btc_window'], call, run_key)
        ready = call('trading.public', {})
        if not ready['ok']:
            return ready
        if 'macro' in params:
            return macro_request(params['macro'], ready['result'], call, run_key)
        if 'bitstamp_window' in params:
            return bitstamp_request(params['bitstamp_window'], ready['result'], call, run_key)
        if 'issuer_filing' in params:
            return issuer_request(params['issuer_filing'], events, call, run_key, ready['result'])
        if 'expectation_quote' in params:
            request = params['expectation_quote']
            if not isinstance(request, dict) or set(request) not in ({'market_slug', 'outcome'}, {'market_slug', 'outcome', 'as_of'}):
                raise ValueError('expectation_quote needs the exact market_slug and outcome, with an optional historical as_of')
            provider = 'Polymarket Gamma'
            try:
                source = events.receipt(request['market_slug'])
                raw = json.loads(source['content'])
                terms = events.terms(raw)
                if 'as_of' in request:
                    provider = 'Polymarket CLOB price history'
                    quote, historical = events.historical_pricing(raw, request['outcome'], request['as_of'])
                else:
                    historical = None
                    quote = events.pricing(raw, request['outcome'], source['retrieved_at'])
            except (OSError, ValueError, KeyError) as error:
                return {'ok': True, 'result': {'status': 'SOURCE_UNAVAILABLE', 'source': provider,
                                                'reason': str(error)}}
            identity = hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()
            saved = call('trading.evidence', source, 'expectation:' + run_key + ':' + identity)
            if not saved['ok']:
                return saved
            result = {**quote, 'terms': terms, 'outcome': request['outcome'], 'updated_at': source['observed_at'],
                      'retrieved_at': source['retrieved_at'], 'evidence': saved['result']}
            if historical:
                identity = hashlib.sha256(json.dumps(historical, sort_keys=True).encode()).hexdigest()
                stored = call('trading.evidence', historical, 'expectation-history:' + run_key + ':' + identity)
                if not stored['ok']:
                    return stored
                result.update(terms_evidence=saved['result'], terms_retrieved_at=source['retrieved_at'],
                              evidence=stored['result'], updated_at=historical['observed_at'], retrieved_at=historical['retrieved_at'])
        elif 'options_expiry' in params:
            import deribit_options
            try:
                result, sources = deribit_options.collect(params['options_expiry'])
            except (OSError, ValueError, KeyError) as error:
                return {'ok': True, 'result': {'status': 'SOURCE_UNAVAILABLE', 'source': 'Deribit',
                                                'expiry': params['options_expiry'], 'reason': str(error)}}
            result['evidence'] = []
            for source in sources:
                identity = hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()
                saved = call('trading.evidence', source, 'option:' + run_key + ':' + identity)
                if not saved['ok']:
                    return saved
                result['evidence'].append({'url': source['url'], 'source': saved['result']})
            if 'previous_options' in params:
                earlier = []
                for ref in params['previous_options']:
                    original = call('trading.source', {'digest': ref['source']['digest']})
                    if not original['ok']:
                        return original
                    if ref['url'] != original['result'].get('url'):
                        raise ValueError('the earlier reference names a different source')
                    earlier.append(original['result'])
                result['previous'] = {**deribit_options.compare_previous(result, earlier),
                                      'evidence': params['previous_options']}
        else:
            try:
                result = events.discover(search=params.get('event_search'), event=params.get('event_slug'))
            except (OSError, ValueError, KeyError) as error:
                return {'ok': True, 'result': {'status': 'SOURCE_UNAVAILABLE', 'source': 'Polymarket Gamma',
                                                'reason': str(error)}}
        return {'ok': True, 'result': result}
    if not operation:
        raise ValueError('supply the original operation identity')
    if method == 'trading.forecast':
        if 'terms' in params:
            raise ValueError('the host reads the published terms using market_slug')
        market_slug = params['market_slug']
        raw = json.loads(events.receipt(market_slug)['content'])
        if raw.get('closed') or not raw.get('active') or not raw.get('acceptingOrders'):
            raise ValueError('the market is not accepting a prospective comparison')
        return call(method, {**{k: v for k, v in params.items() if k != 'market_slug'}, 'terms': events.terms(raw)}, operation)
    if 'receipt' in params or 'official_receipt' in params:
        raise ValueError('the host reads the original Gamma response')
    detail = call('trading.public', {'forecast': params['forecast']})
    if not detail['ok']:
        return detail
    data = detail['result']
    if method == 'trading.forecast_quote' and data['this_run'].get('quote', {}).get('status') not in (None, 'UNAVAILABLE'):
        return {'ok': True, 'result': data['this_run']}
    if method == 'trading.forecast_settle' and data['settlement'] and data['settlement']['status'] in events.FINAL_SETTLEMENTS:
        return {'ok': True, 'result': data['settlement']}
    try:
        source = events.receipt(data['terms']['slug'])
    except (OSError, ValueError, KeyError) as error:
        if method == 'trading.forecast_quote':
            return call(method, {**params, 'failure': str(error)}, operation)
        return {'ok': True, 'result': {'status': 'SOURCE_UNAVAILABLE', 'source': 'Polymarket Gamma', 'reason': str(error)}}
    if method == 'trading.forecast_settle' and 'evidence' not in params:
        official_url = events.binance_close_url(data['terms'])
        if official_url and events.utc(source['retrieved_at']) >= events.utc(data['terms']['end_at']):
            try:
                content, retrieved = events.get(official_url)
            except OSError:
                return call(method, {**params, 'receipt': source}, operation)
            params = {**params, 'official_receipt': {'source': 'Binance BTCUSDT final 1m candle', 'url': official_url,
                      'content': content, 'observed_at': data['terms']['end_at'], 'retrieved_at': retrieved}}
    return call(method, {**params, 'receipt': source}, operation)


def read_native_result(config, root, outcome, *, receiving_run=None):
    """A retained request can be researched by its original run or the active run receiving the result."""
    import run_usage
    from v4.research import _completed_turn

    origin_id = outcome['origin_run']
    key = hashlib.sha256(origin_id.encode()).hexdigest()
    origin = json.loads((root / 'runs' / (key + '.json')).read_bytes())
    original = {row['thread_id'] for row in origin.get('native_contexts', [])}
    # Only request() supplies an admitted run. An outcome cannot nominate a third execution tree.
    receiving = set()
    if receiving_run and receiving_run['status'] == 'ACTIVE' and receiving_run['run_id'] != origin_id:
        receiving = {row['thread_id'] for row in receiving_run.get('native_contexts', [])}
    allowed = original | receiving
    agent = outcome['agent_id']
    database = run_usage.usage_database(configured=config.get('codex_state_db'))
    threads, parents = run_usage.native_threads(database)
    if origin.get('run_id') != origin_id or not original or agent not in threads or agent in allowed:
        raise ValueError('a completed independent native research identity is required')
    seen, parent = {agent}, parents.get(agent)
    while parent and parent not in allowed and parent not in seen:
        seen.add(parent)
        parent = parents.get(parent)
    if parent not in allowed:
        raise ValueError('research belongs to another native execution tree')
    result = _completed_turn(threads[agent]['rollout_path'], agent, outcome['turn_id'])
    body = result['last_agent_message']
    if 'sha256:' + hashlib.sha256(body.encode()).hexdigest() != outcome['result_ref']:
        raise ValueError('the admitted result must reference the actual completed output')
    bound = {k: v for k, v in outcome.items() if k != 'author_run'}
    if parent not in original:
        if result['started_at'] < datetime.fromisoformat(receiving_run['started_at']).timestamp():
            raise ValueError('the research predates the receiving native run')
        bound['author_run'] = receiving_run['run_id']
    return {**bound, 'body': body, 'native_parent': parent,
            **{key: datetime.fromtimestamp(result[key], timezone.utc).isoformat()
               for key in ('started_at', 'completed_at')}}


def _collect_public(config, release):
    require_admission(config)
    import market_observation
    market = market_observation.collect()
    sys.path.insert(0, str(release / 'service'))
    from btc_node import binance_prices
    # Independent public histories share one fixed cutoff. Capture the
    # short-lived product quotes last, before the original single write.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as pool:
        funds = pool.submit(binance_prices.fund_histories)
        holdings = binance_prices.holding_histories(config.get('public_bstocks') or {}, cutoff=market['cutoff'])
        histories = funds.result()
    market = market_observation.validate_evidence(market_observation.complete_open_interest(market))
    evidence = {'market': market, 'fund_histories': histories, 'holding_histories': holdings}
    if config.get('public_bstocks'):
        evidence['bstocks'] = market_observation.collect_bstocks(config['public_bstocks'])
    return evidence


def _interim_originals(response, params, send, key, *, cash_only=False):
    """Fetch only missing public filings or one bounded BSC distribution requested for the original worksheet."""
    if not response.get('ok') or params != {'view': 'work'}:
        return response
    drivers = response['result'].get('driver_requests', {})
    selected = {a: d['issuer_document'] for a, d in drivers.items() if d.get('issuer_document')}
    window = drivers.get('BNB', {}).get('pool_window')
    if cash_only:
        selected = {a: d for a, d in selected.items() if d.get('cash_statement')}
        window = None
    else:
        selected.update({a + ':' + k: row for a, d in drivers.items()
                         for k, row in d.get('capital_documents', {}).items()})
    if not selected and not window:
        return response
    import base64
    from concurrent.futures import ThreadPoolExecutor
    from http.client import HTTPException
    from urllib.error import HTTPError
    from urllib.request import HTTPRedirectHandler, Request, build_opener
    from btc_node import hkex_statements as reports

    class ExactAddress(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    def fetch(asset):
        try:
            lookup = selected[asset]
            url = reports.address(lookup['url'])
            limit = reports.CASH_LIMIT if asset == 'ZHIPUB' and lookup.get('cash_statement') else reports.MAX_BYTES
            prior = lookup.get('conditional_get')
            issuer, _, edition = asset.partition(':')
            source = reports.CAPITAL_SOURCE if edition else reports.SOURCE
            opener = build_opener(ExactAddress())
            request = url
            if prior:
                request = Request(url, headers={'If-Modified-Since': prior['last_modified']})
            try:
                response = opener.open(request, timeout=10)
            except HTTPError as exc:
                with exc:
                    if not prior or exc.code != 304 or exc.geturl() != url:
                        raise
                    if exc.headers.get_all('Last-Modified') == [prior['last_modified']]:
                        seen = datetime.now(timezone.utc).isoformat()
                        return asset, {'source': source + issuer, 'url': url, 'observed_at': seen,
                                       'retrieved_at': seen, 'content': 'Not Modified',
                                       '_issuer_http': {**prior, 'status': 304}}, None
                # A CDN can return an older timestamp. Check the actual bytes.
                response = opener.open(url, timeout=10)
            with response as reply:
                raw = reply.read(limit + 1)
                if reply.status != 200 or reply.geturl() != url or not raw.startswith(b'%PDF-') or len(raw) > limit:
                    return asset, None, 'UNEXPECTED_ORIGINAL'
                seen = datetime.now(timezone.utc).isoformat()
                headers = reply.headers.get_all('Last-Modified') or []
                modified = reports.modification_date(headers[0], seen) if len(headers) == 1 else None
            doc = {'source': source + issuer, 'url': url, 'observed_at': seen, 'retrieved_at': seen}
            # Some endpoints reply with the full PDF even for an unchanged
            # validator. Hash the actual bounded response before base64/IPC.
            # Never infer equality from a date or turn this into a 304.
            if prior and modified and modified == prior['last_modified'] and lookup.get('checked_pdf_sha256'):
                observed = hashlib.sha256(raw).hexdigest()
                if observed == lookup['checked_pdf_sha256']:
                    return asset, {**doc, 'content': 'sha256:' + observed,
                                   '_issuer_http': {**prior, 'status': 200}}, None
            doc['content'] = 'base64:' + base64.b64encode(raw).decode('ascii')
            if modified:
                doc['_issuer_http'] = {'status': 200, 'last_modified': modified}
            return asset, doc, None
        except (OSError, HTTPException, ValueError) as exc:
            code = getattr(exc, 'code', None)
            return asset, None, 'HTTP_' + str(code) if code else type(exc).__name__

    def fetch_needed(asset):
        if asset != 'BNB':
            return fetch(asset)
        from btc_node import binance_prices, network_activity
        try:
            return asset, network_activity.reward_receipt(window), None
        except (HTTPException, *binance_prices.ERRORS) as exc:
            return asset, None, type(exc).__name__

    gaps, registered = {}, {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for asset, original, error in pool.map(fetch_needed, [*sorted(selected), *(['BNB'] if window else [])]):
            if error:
                gaps[asset] = error
                continue
            cash = selected.get(asset, {}).get('cash_statement')
            prefix = 'bsc:' if asset == 'BNB' else 'issuer-cash:' if cash else 'issuer:'
            saved = send('trading.evidence', original, prefix + key + ':' + asset)
            if not saved['ok']:
                if saved.get('effect') == 'UNKNOWN' or saved.get('error') not in ('ValueError', 'Conflict'):
                    return saved
                gaps[asset] = saved.get('message', 'unverified public original')[:180]
                continue
            registered[asset] = saved['result']
    if registered:
        response = send('trading.public', params)
        if not response['ok'] or 'refresh_of' in response['result']:
            return response
        for asset, ref in registered.items():
            issuer, _, edition = asset.partition(':')
            view = response['result']['driver_requests'][issuer]
            if edition:
                filings = (view.get('operating_test') or {}).get('capital_filings') or {}
                if filings.get(edition, {}).get('source') != ref:
                    gaps[asset] = 'CHECK_CAPITAL_DISCLOSURE'
            elif asset == 'BNB':
                if view.get('supply_tests', {}).get('pools', {}).get('source') != ref:
                    gaps[asset] = 'CHECK_DISTRIBUTION'
            else:
                part = 'cash_flow' if selected[asset].get('cash_statement') else 'statement'
                if (view.get('operating_test') or {}).get(part, {}).get('source') != ref:
                    gaps[asset] = 'CHECK_REGISTERED_EDITION'
    # A reconciled announcement may identify one additional full cash
    # statement. Never repeat a failed request or a pool sample in this pass.
    if (not cash_only and 'ZHIPUB' in registered and 'ZHIPUB' not in gaps
            and not selected['ZHIPUB'].get('cash_statement')):
        response = _interim_originals(response, params, send, key, cash_only=True)
        if not response['ok'] or 'refresh_of' in response['result']:
            return response
        gaps.update(response['result'].get('issuer_gaps', {}))
    if 'BNB' in gaps:
        response['result']['driver_requests']['BNB']['pool_gap'] = gaps.pop('BNB')
    if gaps:
        response['result']['issuer_gaps'] = gaps
    return response


def _opened_public(params, send, key):
    """Complete the public collection once, whichever read crossed the hour."""
    work = {'view': 'work'}
    ready = send('trading.public', work)
    if not ready['ok'] or 'refresh_of' in ready['result']:
        return ready
    ready = _interim_originals(ready, work, send, key)
    if params == work or not ready['ok'] or 'refresh_of' in ready['result']:
        return ready
    # A BTC window and the macro index do not carry the issuer requests.
    # Keep their original request, including the exact start/end and venues.
    view = send('trading.public', params)
    if view['ok'] and 'refresh_of' not in view['result']:
        gaps = dict(ready['result'].get('issuer_gaps', {}))
        pool = ready['result'].get('driver_requests', {}).get('BNB', {}).get('pool_gap')
        if pool:
            gaps['BNB'] = pool
        if gaps:
            view['result']['refresh_gaps'] = gaps
    return view


def _public_read(config, release, params, send, key, *, initialize=False):
    """Collect once per actual closed hour, only while the public phase is still open."""
    previous = send('trading.public', params)
    if (initialize and not previous['ok']
            and previous.get('message') == 'prepare the same run with its original public evidence first'):
        prepared = send('trading.open', _collect_public(config, release), 'trading-open:' + key)
        if not prepared['ok']:
            return prepared
        previous = _opened_public(params, send, key)
    if not previous['ok'] or 'refresh_of' not in previous['result']:
        return previous
    old = previous['result']['refresh_of']
    evidence = _collect_public(config, release)
    prepared = send('trading.open', {**evidence, 'refresh_of': old},
                    'trading-refresh:' + key + ':' + old['digest'])
    if not prepared['ok']:
        return prepared
    refreshed = _opened_public(params, send, key + ':' + old['digest'])
    if refreshed['ok']:
        if 'refresh_of' in refreshed['result']:
            return {'ok': False, 'message': 'another hour closed. Re-read the same public work before assessment'}
        refreshed['result']['refreshed_from'] = previous['result']['previous_cutoff']
    return refreshed


def with_readback_hash(params):
    """Hash the original native response, never a preview or normalized rendering."""
    if params.get('action') not in ('CONFIRM', 'CONFIRM_ARCHIVED'):
        return params
    receipt = params.get('receipt')
    if not isinstance(receipt, dict):
        return params
    assistant, review = receipt.get('assistant'), receipt.get('review')
    if (not isinstance(review, dict) or 'display_hash' in review or not isinstance(assistant, dict)
            or assistant.get('role') != 'assistant' or assistant.get('completed') is not True
            or not isinstance(assistant.get('body'), str) or not assistant['body'].strip()):
        return params
    digest = hashlib.sha256(assistant['body'].encode('utf-8')).hexdigest()
    return {**params, 'receipt': {**receipt, 'review': {**review, 'display_hash': digest}}}


_EDITABLE = {'trading.market', 'trading.portfolio_decision', 'trading.hedge_advice'}


def _draft_folder(root, run_id):
    if not re.fullmatch('[a-fA-F0-9-]{36}', run_id):
        raise ValueError('a native run is required')
    folder = root / 'run-work' / run_id
    if folder.parent.is_symlink() or folder.is_symlink():
        raise ValueError('unexpected run work link')
    return folder


def _protection_reuse(root, run_id, method, response):
    """Limit automatic reuse across native calls, including a resumed run."""
    if method == 'trading.begin_delivery':
        cutoff = response.get('reprice_after_ms')
        if (response.get('ok') is not False or response.get('error') != 'Conflict'
                or response.get('effect') == 'UNKNOWN' or type(cutoff) is not int or not 0 < cutoff < 10**16):
            return response
        # One empty marker per distinct trigger. Concurrent or late replies
        # cannot lower the cutoff. Normal terminal cleanup owns this folder.
        try:
            folder = _draft_folder(root, run_id)
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            marker = folder / f'reprice-{cutoff}'
            try:
                with marker.open('xb'):
                    pass
            except FileExistsError:
                if marker.is_symlink() or not marker.is_file():
                    raise
        except (OSError, ValueError):
            return {**response, 'message': response['message'] +
                    ' 未保留本轮报价截止。复评必须用 protect:true,refresh:true 主动核新盘口。'}
        return response
    if method != 'trading.personal_ready' or not response.get('ok'):
        return response
    ready = response['result']
    book = ready.get('protection_book')
    if not book:
        return response
    folder = _draft_folder(root, run_id)
    if folder.is_dir():
        cutoff = max((int(m[1]) for path in folder.iterdir()
                      if (m := re.fullmatch(r'reprice-([0-9]{1,16})', path.name))), default=0)
        if cutoff:
            observed = datetime.fromisoformat(book['contract']['observed_at'].replace('Z', '+00:00'))
            if observed.tzinfo is None or int(observed.timestamp() * 1000) <= cutoff:
                return {**response, 'result': {**ready, 'protection_book': None}}
    return response


def _repeat(root, run, native, phase, key, cause, label, digest):
    if cause:
        try:
            from run_cache import decision_rework
            return decision_rework(root, run, matching=(phase,key,cause), compare=(native,label,digest))
        except (ImportError, OSError, TypeError, ValueError, KeyError, RecursionError):
            pass  # A diagnostic cannot invalidate the original editable receipt.
    return {}


def _rejected_input(root, run, native, request, response):
    """Keep a rejected *decision* editable until this same run finishes.

    No transport failures, dispatches, account captures or successes enter
    this path. The original business rejection always remains a rejection.
    """
    method = request['method']
    key = request.get('worksheet_key')
    if (method not in _EDITABLE or not native or not key or response.get('ok') is not False
            or response.get('effect') == 'UNKNOWN' or response.get('error') not in ('Conflict', 'ValueError')):
        return response
    owner = run['run_id']
    if not re.fullmatch('hourly:' + re.escape(owner) + ':' + method[8:] + ':[A-Za-z0-9_-]{1,64}',
                        request.get('operation_id') or ''):
        return response
    message = response.get('message')
    cause = (hashlib.sha256((response['error'] + '\n' + message).encode()).hexdigest()
             if isinstance(message, str) and message.strip() else None)
    digest = _save_work(root, run, native, 'rejected', request, rejection=cause)
    label = request['operation_id'].rsplit(':',1)[1]
    return {**response, 'rejected_input': digest,
            **_repeat(root, run, native, method[8:], key, cause, label, digest)}


def _save_work(root, run, native, origin, request, *, rejection=None):
    owner = run['run_id']
    content = json.dumps({'run': owner, 'thread': native, 'commit': run['commit'], 'input': request,
                          **({'rejection': rejection} if rejection else {})},
                         ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    digest = hashlib.sha256(content).hexdigest()
    folder = _draft_folder(root, owner)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
        f.write(content)
    os.replace(f.name, folder / (origin + '-' + digest + '.json'))
    return digest


def _read_rejected(root, run, native, ref):
    if (not native or set(ref) != {'digest', 'operation_id'} or
            not re.fullmatch('[a-f0-9]{64}', ref.get('digest') or '')):
        raise ValueError('use the original local rejection receipt')
    raw = _read_work(root, run, native, 'rejected', ref['digest'])
    if raw['operation_id'] != ref['operation_id'] or raw['method'] not in _EDITABLE:
        raise ValueError('read only the original rejected operation')
    return {'ok': True, 'result': {'key': raw['worksheet_key'], 'body': raw['params']}}


def _read_work(root, run, native, origin, digest):
    path = _draft_folder(root, run['run_id']) / (origin + '-' + digest + '.json')
    if path.is_symlink() or not path.is_file():
        raise ValueError('missing original decision input')
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('decision input changed')
    item = json.loads(data)
    if item['run'] != run['run_id'] or item['thread'] != native or item['commit'] != run['commit']:
        raise ValueError('read only this native run and release')
    return item['input']


def _preflight_input(root, run, native, params, *, stage):
    """Private run-work only. No operation, service dispatch or adoption receipt."""
    label = params.get('label')
    if not native or not re.fullmatch('[A-Za-z0-9_-]{1,64}', label or ''):
        raise ValueError('use the native preflight label')
    if set(params) == {'label', 'digest'} and re.fullmatch('[0-9a-f]{64}', params['digest'] or ''):
        saved = _read_work(root, run, native, 'preflight', params['digest'])
        if saved['label'] != label or saved.get('stage', 'portfolio') != stage:
            raise ValueError('use the same preflight stage and label')
        return {'ok': True, 'result': {k: saved[k] for k in ('key', 'body', 'missing_fields', 'validation') if k in saved}}
    body = params.get('body')
    missing = params.get('missing_fields', [])
    validation = params.get('validation', [])
    if stage == 'market':
        valid = (isinstance(body, dict) and isinstance(body.get('result'), dict)
                 and isinstance(body['result'].get('valuations'), dict)
                 and not body.keys() & {'work', 'decisions', 'spot_discipline', 'choice'})
    elif stage == 'hedge':
        valid = (isinstance(body, dict) and isinstance(body.get('result'), dict)
                 and isinstance(body.get('market_refs'), list)
                 and not body.keys() & {'work', 'decisions', 'spot_discipline', 'choice'})
    else:
        valid = (isinstance(body, dict) and isinstance(body.get('decisions'), list)
                 and isinstance(body.get('spot_discipline'), dict) and isinstance(body.get('choice'), dict))
    if (set(params) - {'missing_fields', 'validation', 'preview'} != {'label', 'key', 'body'}
            or ('preview' in params and (params['preview'] is not True or stage != 'portfolio'))
            or not isinstance(validation, list) or not all(isinstance(v, str) and v.strip() for v in validation)
            or not isinstance(missing, list)
            or any(not isinstance(path, list) or not path or not all(isinstance(k, str) and k for k in path)
                   for path in missing)
            or not re.fullmatch('[0-9a-f]{64}', params['key'] or '')
            or not valid or body.keys() & {'operation_id', 'run_ref', 'method'}):
        raise ValueError('save only an unsubmitted decision on its own worksheet')
    draft = {**params, 'stage': stage}
    digest = _save_work(root, run, native, 'preflight', draft)
    if params.get('preview') and not validation and not missing:
        return {'ok': True, 'result': {'digest': digest}}
    cause = json.dumps(sorted(validation), ensure_ascii=False) if validation else None
    return {'ok': True, 'result': {'digest': digest,
            **_repeat(root, run, native, 'preflight', (stage, params['key']), cause, label, digest)}}


class FinishedRun(ValueError):
    """This exact authenticated run has ended. No service request was made."""


def _review_candidate(view, candidate):
    """Use this keyed read, without forwarding an editable draft as a service operation."""
    stage, body = candidate['stage'], candidate['body']
    if stage == 'portfolio':
        from btc_node.trading_portfolio import draft_comparison
        # The matched period is a local hint from this lot, never sent to the
        # service. Adoption computes the comparison again from the bound books.
        return draft_comparison(view['work'], body, matched_moves=candidate.get('matched_moves'))
    from btc_node.trading_decisions import hedge_input_issues
    result = body.get('result') or {}
    actions = (view['work'].get('hedge') or {}).get('directions') or ()
    if result.get('decision') not in actions:
        return {'validation': []}
    return {'validation': hedge_input_issues(result, at=view['changes']['checked_ms'], native_draft=True)}


def request(config, run_id, arguments, stdin):
    key = hashlib.sha256(run_id.encode()).hexdigest()
    root = Path(config['release_root']).resolve()
    run = json.loads((root / 'runs' / (key + '.json')).read_bytes())
    release = Path(__file__).resolve().parents[3]
    if (run.get('status') not in ('ACTIVE', 'FINISHED') or run.get('run_id') != run_id
            or run.get('commit') != release.name):
        raise ValueError('use the installed release selected for the original active native run')
    native = os.environ.get('CODEX_THREAD_ID')
    if config.get('codex_automations_db') and not any(
            item['thread_id'] == native for item in run.get('native_contexts', [])):
        raise ValueError('enter this run using the real native execution identity first')
    if run['status'] == 'FINISHED':
        raise FinishedRun('本轮已结束，未调用业务服务。使用 finish 的原始回执，后续补核由下一次原调度承接。')

    value = json.load(stdin)
    method = value['method']
    if not isinstance(method, str) or not method.startswith('trading.'):
        raise ValueError('the trading entry only accepts closed-loop operations')
    if method.removeprefix('trading.') in _DEDICATED:
        raise ValueError('this operation uses its dedicated host entry')
    params = value.get('params', {})
    candidate = value.pop('candidate', None)
    if candidate is not None and not (
            method == 'trading.personal' and 'operation_id' not in value and isinstance(params, dict)
            and params.keys() == {'view', 'key'} and params['view'] == 'work'
            and isinstance(params['key'], str) and re.fullmatch('[a-f0-9]{64}', params['key'])
            and isinstance(candidate, dict)
            and (candidate.keys() == {'stage', 'body'} or (
                candidate.keys() == {'stage', 'body', 'matched_moves'} and candidate['stage'] == 'portfolio'
                and isinstance(candidate['matched_moves'], dict)
                and all(isinstance(row, dict) and row.keys() == {'case', 'from', 'to'}
                        and row['case'] == 'MATCHED_CHANGES'
                        and all(isinstance(row[k], str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', row[k])
                                for k in ('from', 'to')) for row in candidate['matched_moves'].values())))
            and candidate['stage'] in ('portfolio', 'hedge') and isinstance(candidate['body'], dict)):
        raise ValueError('compare a draft only on the corresponding personal work key')
    extras = set(value) - {'method', 'params', 'operation_id'}
    if (method in _EDITABLE and extras == {'worksheet_key'} and isinstance(value['worksheet_key'], str)
            and re.fullmatch('[0-9a-f]{64}', value['worksheet_key'])
            and (method != 'trading.market' or isinstance(params, dict) and params.get('work') == value['worksheet_key'])):
        extras.clear()
    if not isinstance(params, dict) or 'run_ref' in params or extras:
        raise ValueError('supply only the method, its parameters and the stable write identity')
    if '_issuer_http' in params:
        raise ValueError('only the public collector supplies disclosure response headers')
    if method in ('trading.rejected_input', 'trading.portfolio_input', 'trading.market_input', 'trading.hedge_input'):
        if 'operation_id' in value:
            raise ValueError('local worksheet inputs have no service operation')
        if method != 'trading.rejected_input':
            return _preflight_input(root, run, native, params, stage=method[8:-6])
        return _read_rejected(root, run, native, params)

    if method == 'trading.record_delivery':
        params = with_readback_hash(params)
    if method == 'trading.personal' and params.keys() & {'overview_check', 'futures_check'}:
        raise ValueError('本轮只用原生核对结果绑定账户。不要传网页处置字段。')

    def send(name, supplied, operation=None):
        envelope = {'method': name, 'params': {**supplied, 'run_ref': run_id}}
        if operation is not None:
            envelope['operation_id'] = operation
        response = subprocess.run(arguments, input=json.dumps(envelope).encode(), capture_output=True)
        return decode_node_response(response, operation)

    refresh_gaps = {}

    def call(name, supplied, operation=None):
        if (name == 'trading.public' and not operation and
                (supplied in ({}, {'view': 'brief'}, {'view': 'work'}) or set(supplied) == {'btc_window'})):
            response = _public_read(config, release, supplied, send, key)
            if response['ok']:
                refresh_gaps.update(response['result'].get('refresh_gaps', {}))
            return response
        return send(name, supplied, operation)

    def personal_ready(*, refresh):
        binding = call('trading.personal_ready', {})
        result = binding.get('result') or {}
        checks = result.get('evidence_checks') or {}
        task = checks.get('account') or {}
        fees = result.get('spot_fees_refresh') or {}
        due = fees.get('pairs') or []
        main = result.get('main_account_refresh') or {}
        needs_local = task.get('next') == 'READ_NATIVE' and task.get('reason') == 'READ_MAIN_API'
        if (not refresh or not config.get('binance_account') or not binding.get('ok')
                or result.get('account_snapshot')):
            return binding
        if task.get('next') == 'RECONCILE':
            return {'ok': False, 'error': 'Conflict', 'message': '先核收同一主账户操作，不能改道或重复读取。'}
        status = None
        if needs_local:
            sys.path.insert(0, str(release / 'service'))
            sys.path.insert(0, str(release / 'scripts'))
            from local_futures import refresh as read_main
            status = read_main(config, arguments, run_id, fee_pairs=due or (),
                               history_pairs=main.get('history_pairs', ()), days=main.get('days', 1),
                               recent=main.get('recent_pair'))
            if status in ('IMPORTED', 'IMPORT_UNCONFIRMED'):
                binding = call('trading.personal_ready', {})
                result = binding.get('result') or {}
                if not binding.get('ok') or result.get('account_snapshot'):
                    return binding
                main = result.get('main_account_refresh') or {}
                if status == 'IMPORT_UNCONFIRMED' and not main.get('spot_ref'):
                    # Resume the original operation on re-entry. Never pin a failed fallback over an unknown import.
                    raise ValueError('核对原只读回执的 Docker 导入结果后再绑定个人快照')
        step = (result.get('evidence_checks') or {}).get('account')
        preview = step and step.get('next') == 'READ_NATIVE'
        if preview:
            from binance_accounts import capture
            capture(config, run, Path(config['docker_service']['fact_bridge_dir']), preview=True,
                    local_check=main.get('spot_blocked') or status, spot_ref=main.get('spot_ref'))
            # Only the service readback can establish an actionable position.
            binding = call('trading.personal_ready', {})
            if (binding.get('result') or {}).get('evidence_checks', {}).get('account', {}).get('next') == 'RECONCILE':
                return {'ok': False, 'error': 'Conflict', 'message': '本次主账户身份或回执尚未核清，保留原操作，不切换通道。'}
        if status and binding.get('ok') and not binding['result'].get('account_snapshot'):
            for scope in ('futures_refresh', 'trading_bots_refresh', 'spot_fees_refresh', 'main_account_refresh'):
                if scope in binding['result']:
                    binding['result'][scope]['local_check'] = status
        return binding

    if method == 'trading.personal_ready' and not params and 'operation_id' not in value:
        return personal_ready(refresh=True)

    if (method in {'trading.forecast', 'trading.forecast_quote', 'trading.forecast_settle'} or
            method == 'trading.public' and params.keys() & _NATIVE_PUBLIC):
        response = event_request(release, method, params, value.get('operation_id'), call, key)
        if method == 'trading.public' and response['ok'] and refresh_gaps and isinstance(response['result'], dict):
            response['result']['refresh_gaps'] = refresh_gaps
        return response

    if method == 'trading.open':
        if params and params not in ({'view': 'brief'}, {'view': 'work'}):
            raise ValueError('the native collecting entry takes its inputs from the original sources')
        return _public_read(config, release, params, send, key, initialize=True)

    if candidate is not None:
        # The keyed view can only inspect bindings made by the personal phase.
        # Never capture an account, import a policy, or post a draft here.
        response = call(method, params)
        if response.get('ok'):
            view = response['result']
            if view['changes']['key'] != params['key'] or view['changes']['expired']:
                raise ValueError('dependencies changed. Re-read the current phase')
            sys.path.insert(0, str(release / 'service'))
            view['crosscheck'] = _review_candidate(view, candidate)
        return response

    if method == 'trading.personal' and params.keys() & {'condition', 'followup', 'performance', 'source_history', 'review_reports'}:
        # Exact historical reads use the service's phase check and need no policy import.
        return call(method, params)
    public_risk = method == 'trading.report' and params.get('purpose') == 'RISK' and params.get('decisions') == []
    silent_review = method == 'trading.assess_feedback' and params.get('outcome') == 'SILENT'
    if (silent_review or method in {'trading.personal', 'trading.portfolio_decision', 'trading.hedge_advice',
                                    'trading.bind_policy', 'trading.report',
                                    'trading.begin_delivery'}) and not public_risk:
        ordinary_personal = method == 'trading.personal' and not params.get('operation_records')
        capture_account = ordinary_personal or method in {'trading.portfolio_decision', 'trading.hedge_advice'} or silent_review
        binding = personal_ready(refresh=capture_account)
        if not binding['ok'] and method != 'trading.begin_delivery':
            return binding
        if binding['ok']:
            project = Path(config['project_dir'])
            bridge = Path(config['docker_service']['fact_bridge_dir'])
            policy = sync_facts(project, bridge, allow_missing=True, policy_only=True)
            if method == 'trading.personal' and params.get('operation_records'):
                full = sync_facts(project, bridge, allow_missing=True)
                if {k: v for k, v in full.items() if k != '操作记录.md'} != policy:
                    raise ValueError('confirmed policy changed during operation capture')
            if config.get('binance_account') and not binding['result'].get('account_snapshot') and capture_account:
                from binance_accounts import capture, restore_preview
                check = binding['result']['futures_refresh']
                totals = binding['result'].get('spot_totals_refresh', {})
                checks = binding['result'].get('evidence_checks') or {}
                capture(
                    config, run, Path(config['docker_service']['fact_bridge_dir']),
                    binding['result'].get('valuation_products', {}),
                    local_check=totals.get('local_check') or check.get('local_check'),
                    spot_ref=binding['result'].get('main_account_refresh', {}).get('spot_ref'),
                    evidence_checks=checks)
                imported = call('trading.import_accounts', {}, 'trading-accounts:' + key)
                if not imported['ok']:
                    restore_preview(run, Path(config['docker_service']['fact_bridge_dir']), imported)
                    return imported
    if method == 'trading.personal':
        # Still sync and validate the live sources every time. Skip only a
        # replay of the same committed receipt, never a new policy or run.
        current = policy.get('投资方式与执行偏好.json')
        if not current or current != binding['result'].get('bound_agreement_hash'):
            bound = call('trading.bind_policy', {}, 'trading-policy:' + key)
            if not bound['ok']:
                return bound
    if method in ('trading.begin_delivery', 'trading.receiver'):
        params = {**params, 'expected_destination': config['report_destination']}
    if method == 'trading.research' and params.get('outcome') is not None:
        params = {**params, 'outcome': read_native_result(config, root, params['outcome'], receiving_run=run)}
    response = call(method, params, value.get('operation_id'))
    if method in ('trading.begin_delivery', 'trading.personal_ready'):
        return _protection_reuse(root, run_id, method, response)
    if method in _EDITABLE and not response.get('ok') and 'worksheet_key' in value:
        try:
            return _rejected_input(root, run, native, value, response)
        except (OSError, ValueError, TypeError):
            return {**response, 'draft_unavailable': True}
    return response
