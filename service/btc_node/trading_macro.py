"""Direct public macro originals. Resolve the requested series and dates inside each stored receipt."""
from __future__ import annotations

import base64
import csv
from datetime import datetime
from io import BytesIO, StringIO
import re
from zipfile import BadZipFile, ZipFile
import zlib

from .codec import utc


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d\d-\d\d', value):
        raise ValueError('use YYYY-MM-DD')
    return datetime.strptime(value, '%Y-%m-%d').date()


def endpoint(query):
    if not isinstance(query, dict):
        raise ValueError('select the original release or dated series')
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
    raise ValueError('use FOMC with date or FRED with series, start and end')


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
    from zoneinfo import ZoneInfo
    latest = utc(known).astimezone(ZoneInfo('America/New_York')).date()
    rows = {code: {} for code in query['series']}
    found = set()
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
                raise ValueError('future economic date')
            for code, value in zip(keys[1:], row[1:]):
                if row[0] in rows[code] or (value not in ('', '.') and not re.fullmatch(r'-?\d+(?:\.\d+)?', value)):
                    raise ValueError('ambiguous FRED observation')
                rows[code][row[0]] = value if value not in ('', '.') else None
    missing = [k for k, values in rows.items() if values.get(query['end']) is None]
    return {'status': 'PARTIAL_COVERAGE' if missing else 'OBSERVED', 'series': rows,
            'not_reported_at_end': missing, 'missing_columns': sorted(rows.keys() - found),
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


def project(original, query):
    if endpoint(query) != original.get('url') or not original.get('content', '').startswith('base64:'):
        raise ValueError('select the exact direct macro receipt')
    try:
        data = base64.b64decode(original['content'][7:], validate=True)
        if query['source'] == 'FOMC':
            day = _day(query['date'])
            if day > utc(original['known_at']).date():
                raise ValueError('future event')
            return _transcript(data, day)
        return _series(data, query, original['known_at'])
    except (BadZipFile, csv.Error, ValueError, OverflowError, NotImplementedError, RuntimeError, zlib.error, EOFError):
        return {'status': 'UNUSABLE_RECEIPT', 'next': 'CHECK_ORIGINAL'}
