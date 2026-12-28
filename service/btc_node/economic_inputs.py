"""Resolve observed drivers from bound public originals, separate from forward estimates."""
from __future__ import annotations

import calendar
from datetime import datetime, timezone
from decimal import Decimal
import json
import re
from urllib.parse import urlsplit

from .codec import Conflict, millis, stamp, encode
from . import binance_prices

# Only parse supported, attributed issuer extracts. The accounting period is
# part of the datum. A disclosure's retrieval date cannot advance its period.
ISSUERS = {'MINIMAXB': ('MiniMax', 'USD'), 'ZHIPUB': ('Z.AI', 'RMB')}
MONTHS = {name: n for n, name in enumerate(calendar.month_name) if name}


def _issuer(asset, ref, document):
    if (document.get('source') != 'Official issuer disclosure'
            or urlsplit(document.get('url', '')).hostname != 'www1.hkexnews.hk'):
        return None
    body = document.get('content', '')
    name, unit = ISSUERS[asset]
    header = re.match(re.escape(name) + r' ([A-Z][a-z]+)-([A-Z][a-z]+) (\d{4}) \(' + unit + r' thousands\): ', body)
    if not header or any(m not in MONTHS for m in header.group(1, 2)):
        return None
    first, last = map(MONTHS.get, header.group(1, 2))
    year = int(header[3])
    if not 1900 <= year <= 9999 or first > last:
        return None
    end = datetime(year, last, calendar.monthrange(year, last)[1], tzinfo=timezone.utc)
    if millis(end) > millis(document['observed_at']):
        return None
    fields = {
        'gross_margin': (r'\bgross margin (-?\d+(?:\.\d+)?)%', 'PERCENT'),
        'capex': (r'\bPPE purchases (\d{1,3}(?:,\d{3})*|\d+)(?![\d,]|\.\d)', unit + '_THOUSANDS'),
    }
    found = {}
    for field, (pattern, currency) in fields.items():
        matches = list(re.finditer(pattern, body, re.IGNORECASE))
        if len(matches) != 1:
            continue
        match, = matches
        found[field] = {'source': ref, 'quote': match[0], 'value': match[1].replace(',', ''), 'unit': currency,
                        'period_start': f'{year:04d}-{first:02d}-01', 'period_end': end.date().isoformat(),
                        'basis': 'HISTORICAL_PPE_PURCHASES' if field == 'capex' else 'REPORTED_GROSS_MARGIN',
                        'known_at': document['known_at']}
    return found


def _original(db, run, snapshot, ref):
    from .trading import source_available
    if not isinstance(ref, dict) or ref.get('type') != 'BLOB' or 'sample' in ref:
        return None
    digest = ref['digest'].removeprefix('sha256:')
    meta = db.metadata('trading.public.' + digest)
    if (not meta or meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL' or meta.get('direct_book_receipt')
            or not source_available(db, run, digest, meta, snapshot=snapshot)):
        return None
    length = db.one('SELECT byte_length FROM blobs WHERE digest=%s', (digest,))
    if not length or length['byte_length'] > 1024 * 1024:
        return None
    row = db.value(digest)
    if (not isinstance(row, dict) or row.get('known_at') != meta.get('known_at')
            or row.get('observed_at') != meta.get('observed_at')
            or not row.get('observed_at') or millis(row['observed_at']) > millis(row['known_at'])):
        return None
    return row


def _stake(doc):
    if doc.get('url') != binance_prices.BSC_RPC or doc.get('source') != 'BNB staking':
        raise Conflict('use the original finalized BNB observations')
    row = binance_prices.staking_snapshot({**doc, 'retrieved_at': doc['known_at']}, doc['observed_at'])
    if millis(row['chain_as_of']) != millis(doc['observed_at']):
        raise Conflict('staking balance is not from the referenced block')
    return row


def stake_change(current, before, source, prior):
    now, then = _stake(current), _stake(before)
    if (millis(then['chain_as_of']) >= millis(now['chain_as_of']) or
            int(then['block'], 16) >= int(now['block'], 16) or then['metric'] != now['metric']):
        raise Conflict('require two ordered, comparable finalized staking receipts')
    change = Decimal(now['balance_bnb']) - Decimal(then['balance_bnb'])
    return {'source': source, 'prior': prior, 'quote': now['quote'], 'prior_quote': then['quote'],
            'basis': 'FINALIZED_POOL_DELTA_INCLUDING_REWARDS', 'unit': 'BNB', 'value': format(change, 'f'),
            'period_start': then['chain_as_of'], 'period_end': now['chain_as_of'],
            'known_at': max((current['known_at'], before['known_at']), key=millis)}


def _bnb(db, run, snapshot):
    result = {}
    bnb = snapshot.get('holding_inputs', {}).get('BNB', {})
    market = bnb.get('open_interest') or {}
    source = market.get('source')
    original = _original(db, run, snapshot, source)
    data = market.get('circulating_supply') or {}
    if (original and original.get('source') == 'BNB open_interest' and data.get('unit') == 'BNB'
            and data.get('metric') == 'CMCCirculatingSupply' and data.get('observations')
            and urlsplit(original.get('url', '')).hostname == 'fapi.binance.com'):
        point, value = data['observations'][-1]
        rows = json.loads(original['content'])
        quotes = {r['CMCCirculatingSupply'] for r in rows
                  if r.get('symbol') == 'BNBUSDT' and r.get('timestamp') == point and r.get('CMCCirculatingSupply')}
        if (quotes == {value} and Decimal(value) > 0
                and point <= min(millis(snapshot['public_cutoff']), millis(original['known_at']))):
            result['circulating'] = {'source': source, 'quote': value, 'unit': 'BNB', 'value': value,
                                     'observed_at': stamp(datetime.fromtimestamp(point / 1000, timezone.utc)),
                                     'known_at': original['known_at'], 'basis': 'CMCCirculatingSupply'}
    stake = bnb.get('staking') or {}
    source, prior = stake.get('source'), (stake.get('prior') or {}).get('source')
    if source and prior:
        now, then = _original(db, run, snapshot, source), _original(db, run, snapshot, prior)
        if now and then:
            change = stake_change(now, then, source, prior)
            if Decimal(change['value']) != Decimal(stake['balance_change_bnb']):
                raise Conflict('the projected staking change differs from the finalized pools')
            result['staking_net'] = change
    return result


def observations(db, run, snapshot, current, additions=None):
    series = {'BNB': _bnb(db, run, snapshot)}
    previous = (current or {}).get('payload', {}).get('result', {}).get('valuations', {})
    for asset in ISSUERS:
        versions = {}
        sources = [term for name, term in [*previous.items(), *(additions or {}).items()]
                   if isinstance(term, dict) and asset in term.get('assets', [name])]
        originals = {encode(r): r for v in sources for r in v.get('evidence', ()) if isinstance(r, dict)}
        for ref in originals.values():
            doc = _original(db, run, snapshot, ref)
            fields = _issuer(asset, ref, doc) if doc else None
            for field, datum in (fields or {}).items():
                versions.setdefault(field, {}).setdefault(datum['period_end'], []).append(datum)
        series[asset] = {}
        for field, periods in versions.items():
            rows = periods[max(periods)]
            # Disagreement about the same reporting period needs resolution,
            # even when one excerpt was retrieved later than the other.
            if len({(x['value'], x['unit'], x['period_start']) for x in rows}) == 1:
                series[asset][field] = max(rows, key=lambda x: millis(x['known_at']))
    return series


def attach(db, run, snapshot, current, result, refs):
    """Bind available observations and retain the analyst's qualifications separately."""
    values = result.get('valuations') or {}
    series = observations(db, run, snapshot, current, values)
    evidence = list(refs)
    terms = {}
    for key, value in values.items():
        raw = value.get('value_drivers') if isinstance(value, dict) else None
        assets = value.get('assets', [key]) if isinstance(value, dict) else []
        if not isinstance(raw, dict) or len(assets) != 1 or not series.get(assets[0]):
            terms[key] = value
            continue
        facts, gaps = dict(raw.get('facts', {})), dict(raw.get('gaps', {}))
        limits = {}
        local = list(value.get('evidence', []))
        for field, observed in series[assets[0]].items():
            if field in facts and facts[field] != observed:
                # A separate, directly cited observation may have a different
                # reporting basis. Do not overwrite it with a historical proxy.
                if assets[0] == 'BNB':
                    raise Conflict('use driver_requests.BNB.observed.' + field + ' from this collection')
                continue
            if field in gaps:
                limits[field] = gaps.pop(field)
            facts[field] = observed
            for ref in (observed['source'], observed.get('prior')):
                if ref:
                    if ref not in local:
                        local.append(ref)
                    if ref not in evidence:
                        evidence.append(ref)
        terms[key] = {**value, 'evidence': local,
                      'value_drivers': {**raw, 'facts': facts, 'gaps': gaps, 'limitations': limits}}
    return {**result, 'valuations': terms}, evidence
