"""Direct public macro originals. Resolve the requested series and dates inside each stored receipt."""
from __future__ import annotations

import base64
import csv
from datetime import datetime
from io import BytesIO, StringIO
import json
import math
import re
from zipfile import BadZipFile, ZipFile
import zlib
from zoneinfo import ZoneInfo

from .codec import millis, utc


RATE_ORIGINALS = {
    'EFFR': 'https://markets.newyorkfed.org/api/rates/unsecured/effr/last/10.json',
    'CME_FED_FUNDS': 'https://www.cmegroup.com/daily_bulletin/current/Section10_Interest_Rate_Futures_Continued.pdf',
}


def rate_review(valuations, rate):
    """Identify cash-equity exposures still missing the shared policy baseline."""
    equity = sorted({a for name, value in valuations.items()
                     for a in value.get('assets', [name]) if a in {'VOO', 'QQQ'}})
    covered = set((rate or {}).get('assets', ()))
    missing = [a for a in equity if a not in covered]
    if not missing:
        return {}
    return {'rate_expectation_to_check': {
        'assets': equity, 'missing_assets': missing,
        'question': 'At the dated US equity buy price, how much of the next Fed move was already priced? '
                    'Reconstruct the relevant outcome price as_of the cash close. Use the last available '
                    '30-Day Fed Funds futures price, EFFR and effective date, distinguish later confirmation, '
                    'and freeze one rate_expectation for both equity valuations. State any actual source limitation.',
        'macro': [{'source': name} for name in RATE_ORIGINALS],
        'sources': list(RATE_ORIGINALS.values())}}


def real_yield(projection, source, known_at):
    """Only the last published observation of this series in the selected receipt."""
    day = (projection.get('last_reported') or {}).get('DFII10')
    value = ((projection.get('series') or {}).get('DFII10') or {}).get(day)
    if day and value is not None and projection.get('status') in ('OBSERVED', 'PARTIAL_COVERAGE'):
        return {'metric': 'DFII10', 'unit': 'PERCENT', 'value': value, 'source': source,
                'inputs': {'day': day, 'known_at': known_at}}


def checked_real_yield(db, observation, at):
    source = observation.get('source') or {}
    digest = str(source.get('digest', '')).removeprefix('sha256:')
    if (source.get('type') != 'BLOB' or set(source) != {'type', 'digest'}
            or not re.fullmatch('[0-9a-f]{64}', digest)):
        raise ValueError('cite the registered real yield receipt')
    meta = db.metadata('trading.public.' + digest) or {}
    if (meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL' or meta.get('digest') != digest
            or not meta.get('known_at') or millis(meta['known_at']) > millis(at)):
        raise ValueError('use real yields known by the market assessment')
    original = db.value(digest)
    if (not isinstance(original, dict) or original.get('source') != 'FRED direct original'
            or any(not meta.get(k) or original.get(k) != meta[k] for k in ('observed_at', 'known_at'))
            or millis(meta['observed_at']) > millis(meta['known_at'])):
        raise ValueError('use the exact FRED source and its original receipt time')
    query = original_query(original)
    measured = real_yield(project(original, query), source, meta['known_at'])
    # The author must cite the receipt and its exact reading. The unit
    # and both clocks are deterministic metadata from that same receipt.
    # Never repair a supplied mismatch or select another observation.
    if (not measured or not {'metric', 'source', 'value'} <= observation.keys()
            or not observation.keys() <= measured.keys()
            or any(value != measured[key] for key, value in observation.items())):
        raise ValueError('核原件 real_yield 的 DFII10 数值、单位、实际日期和取得时点。不要用请求结束日补缺')
    return measured


def check_rate_quote(db, terms):
    """Do not turn a later settlement, release or receipt into an earlier known price."""
    future = terms.get('fed_funds') if isinstance(terms, dict) else None
    if not isinstance(future, dict):
        return
    for field, cutoff in (('price_source', future.get('known_at')), ('effr_source', terms.get('as_of'))):
        ref = future.get(field)
        if (not isinstance(ref, dict) or ref.get('type') != 'BLOB' or not isinstance(ref.get('digest'), str)
                or ref not in (terms.get('evidence') or ()) or not cutoff):
            raise ValueError('bind fed_funds.' + field + ' to its cited public BLOB or omit fed_funds '
                             'and explain the unavailable historical price in baseline')
        data = db.metadata('trading.public.' + ref['digest'].removeprefix('sha256:')) or {}
        seen = data.get('known_at')
        if not seen or millis(seen) > millis(cutoff):
            raise ValueError(field + ' has no receipt by the stated time. Use later evidence only '
                             'as an explicitly dated sensitivity in baseline, without fed_funds')


def rate_clocks(db, prior):
    """Show the author the times of the cited originals, never a synthetic publication time."""
    cutoff = millis(prior['as_of'])
    quote_time = (prior.get('fed_funds') or {}).get('known_at')
    rows = []
    for ref in prior['evidence']:
        if ref['type'] != 'BLOB':
            rows.append({'source': ref, 'status': 'CHECK_ORIGINAL'})
            continue
        meta = db.metadata('trading.public.' + ref['digest'].removeprefix('sha256:')) or {}
        seen, observed = meta.get('known_at'), meta.get('observed_at')
        rows.append({'source': ref, 'observed_at': observed, 'received_at': seen,
                     'status': ('CHECK_ORIGINAL' if not seen else
                                'RECEIVED_BY_CUTOFF' if millis(seen) <= cutoff else 'LATER_RECEIPT'),
                     'observed_after_quote': millis(observed) > millis(quote_time) if observed and quote_time else None})
    return {'as_of': prior['as_of'], 'quote_known_at': quote_time, 'sources': rows,
            'review': 'An effective date, trade date or later receipt alone does not prove a price was known '
                      'at the asset cutoff. Verify the original publication or limit it to a later sensitivity.'}


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d\d-\d\d', value):
        raise ValueError('use YYYY-MM-DD')
    return datetime.fromisoformat(value).date()


def endpoint(query):
    if not isinstance(query, dict):
        raise ValueError('select the original release or dated series')
    if set(query) == {'source'} and isinstance(query['source'], str) and query['source'] in RATE_ORIGINALS:
        return RATE_ORIGINALS[query['source']]
    if query.get('source') == 'FOMC' and set(query) == {'source', 'date'}:
        day = _day(query['date']).strftime('%Y%m%d')
        return 'https://www.federalreserve.gov/mediacenter/files/FOMCpresconf' + day + '.pdf'
    if query.get('source') == 'FRED' and set(query) == {'source', 'series', 'start', 'end'}:
        codes = query['series']
        if (not isinstance(codes, list) or not 1 <= len(codes) <= 20
                or not all(isinstance(k, str) and re.fullmatch('[A-Z][A-Z0-9_]{0,63}', k) for k in codes)
                or len(set(codes)) != len(codes) or _day(query['start']) > _day(query['end'])):
            raise ValueError('use distinct FRED series IDs and an ordered date range')
        return ('https://fred.stlouisfed.org/graph/fredgraph.csv?id=' + ','.join(codes)
                + '&cosd=' + query['start'] + '&coed=' + query['end'])
    raise ValueError('use EFFR, CME_FED_FUNDS, FOMC with date, or FRED with series, start and end')


def _exports(data):
    if not data.startswith(b'PK'):
        yield data.decode('utf-8-sig')
        return
    with ZipFile(BytesIO(data)) as archive:
        # Treat names as labels only. Never unpack a path on the host.
        parts = [p for p in archive.infolist() if p.filename.lower().endswith('.csv')]
        if not parts or len(parts) > 20 or sum(p.file_size for p in parts) > 4_000_000:
            raise ValueError('missing or oversized FRED tables')
        for part in parts:
            yield archive.read(part).decode('utf-8-sig')


def _series(data, query, known):
    latest = utc(known).astimezone(ZoneInfo('America/New_York')).date()
    rows = {code: {} for code in query['series']}
    found, later = set(), set()
    for text in _exports(data):
        reader = csv.reader(StringIO(text), strict=True)
        keys = next(reader, [])
        if (len(keys) < 2 or keys[0] not in ('observation_date', 'DATE') or len(keys) != len(set(keys))
                or not set(keys[1:]) <= rows.keys() or found.intersection(keys[1:])):
            raise ValueError('ambiguous FRED columns')
        found.update(keys[1:])
        for row in reader:
            if not row:
                continue
            if len(row) != len(keys):
                raise ValueError('unexpected FRED row width')
            day = _day(row[0])
            if not query['start'] <= row[0] <= query['end']:
                continue  # Some ZIP members carry a longer history.
            if day > latest:
                # Some series include scheduled effective dates. They neither
                # establish a current rate nor invalidate earlier observations
                # in another table of the very same receipt.
                later.update(keys[1:])
                continue
            for code, value in zip(keys[1:], row[1:]):
                if row[0] in rows[code] or (value not in ('', '.') and not re.fullmatch(r'-?\d+(?:\.\d+)?', value)):
                    raise ValueError('ambiguous FRED observation')
                rows[code][row[0]] = value if value not in ('', '.') else None
    if later and not any(v is not None for series in rows.values() for v in series.values()):
        raise ValueError('no observation by the receipt date')
    missing = [k for k, values in rows.items() if values.get(query['end']) is None]
    return {'status': 'PARTIAL_COVERAGE' if missing else 'OBSERVED', 'series': rows,
            'not_reported_at_end': missing, 'missing_columns': sorted(rows.keys() - found),
            **({'excluded_after': latest.isoformat(), 'affected_series': sorted(later)} if later else {}),
            'last_reported': {k: max((d for d, v in values.items() if v is not None), default=None)
                              for k, values in rows.items()}}


def _transcript(data, day):
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError
    if not data.startswith(b'%PDF-'):
        raise ValueError('expected a transcript PDF')
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 100:
            raise ValueError('unreadable transcript')
        pages = [p.extract_text() or '' for p in reader.pages]
    except (PyPdfError, TypeError, IndexError, KeyError, RecursionError) as exc:
        raise ValueError('unreadable transcript') from exc
    title = ' '.join(pages[0].split())[:600]
    date = day.strftime('%B ') + str(day.day) + day.strftime(', %Y')
    if date not in title or 'press conference' not in title.lower() or not all(p.strip() for p in pages):
        raise ValueError('check transcript identity and completeness')
    return {'status': 'OBSERVED', 'event_date': day.isoformat(), 'pages': pages}


def _effr(data, known):
    source = json.loads(data)
    rows = source.get('refRates') if isinstance(source, dict) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 10:
        raise ValueError('missing the New York Fed rate table')
    latest = utc(known).astimezone(ZoneInfo('America/New_York')).date()
    dates = set()
    for row in rows:
        if not isinstance(row, dict) or row.get('type') != 'EFFR':
            raise ValueError('require an EFFR row')
        day = _day(row.get('effectiveDate'))
        value = row.get('percentRate')
        if day in dates or day > latest or type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError('check EFFR date, duplicates and rate')
        dates.add(day)
    return {'status': 'OBSERVED', 'rows': sorted(rows, key=lambda r: r['effectiveDate'], reverse=True),
            'clock': 'Effective date only. The table does not establish a historical publication time.'}


def _bulletin(data, known):
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError
    if not data.startswith(b'%PDF-'):
        raise ValueError('expected the CME interest rate bulletin PDF')
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 30:
            raise ValueError('unreadable bulletin')
        first = reader.pages[0].extract_text() or ''
    except (PyPdfError, TypeError, IndexError, KeyError, RecursionError) as exc:
        raise ValueError('unreadable bulletin') from exc
    text = ' '.join(first.upper().split())
    date = re.search(r'\b([A-Z]{3},? \d{1,2}, \d{4})\b', text)
    if not date or 'DAILY INFORMATION BULLETIN' not in text or '30D FED FD FUT' not in text:
        raise ValueError('unverified Federal Funds futures table')
    day = datetime.strptime(date[1].replace(',', ''), '%b %d %Y').date()
    if day > utc(known).astimezone(ZoneInfo('America/Chicago')).date():
        raise ValueError('future bulletin')
    # Hand over the original page and headers. Do not guess a contract,
    # settlement column, or a publication time from a trade date.
    return {'status': 'OBSERVED', 'trade_date': day.isoformat(), 'page': first,
            'clock': 'Trade date only. Verify publication at the valuation cutoff separately.'}


def original_query(original):
    """Derive the exact request for an already recorded binary macro original."""
    name = original.get('source') if isinstance(original, dict) else None
    if name not in ('FRED direct original', 'FOMC direct original', 'CME_FED_FUNDS direct original',
                    'EFFR direct original'):
        return None
    query = {'source': name.split()[0]}
    url = original.get('url') or ''
    if query['source'] == 'FRED':
        parts = re.fullmatch(r'https://fred\.stlouisfed\.org/graph/fredgraph\.csv\?id=([A-Z0-9_,]+)'
                             r'&cosd=([0-9-]+)&coed=([0-9-]+)', url)
        if not parts:
            raise ValueError('check the recorded FRED request')
        query.update(series=parts[1].split(','), start=parts[2], end=parts[3])
    elif query['source'] == 'FOMC':
        event = re.fullmatch(r'https://www\.federalreserve\.gov/mediacenter/files/FOMCpresconf'
                             r'(\d{4})(\d\d)(\d\d)\.pdf', url)
        if not event:
            raise ValueError('check the recorded FOMC request')
        query['date'] = '-'.join(event.groups())
    if endpoint(query) != url:
        raise ValueError('select the exact released macro request')
    return query


def project(original, query):
    if endpoint(query) != original.get('url') or not original.get('content', '').startswith('base64:'):
        raise ValueError('select the exact direct macro receipt')
    try:
        data = base64.b64decode(original['content'][7:], validate=True)
        if query['source'] == 'EFFR':
            return _effr(data, original['known_at'])
        if query['source'] == 'CME_FED_FUNDS':
            return _bulletin(data, original['known_at'])
        if query['source'] == 'FOMC':
            day = _day(query['date'])
            if day > utc(original['known_at']).date():
                raise ValueError('future event')
            return _transcript(data, day)
        return _series(data, query, original['known_at'])
    except (BadZipFile, csv.Error, ValueError, OverflowError, NotImplementedError, RuntimeError, zlib.error, EOFError):
        return {'status': 'UNUSABLE_RECEIPT', 'next': 'CHECK_ORIGINAL'}
