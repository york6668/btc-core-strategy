"""Prospective, per-contract comparisons using the existing public entity history."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from . import market_events as events
from . import trading_theses as theses
from .codec import Conflict, millis, stamp
from .entities import Entities

PREFIX = 'trading/forecast/'


def note_exposure(db, url, content, at):
    if urlsplit(url).hostname != 'gamma-api.polymarket.com':
        return
    try:
        body = json.loads(content)
    except ValueError:
        return
    if isinstance(body, dict):
        rows = [body] if 'conditionId' in body or 'markets' in body else body.get('events')
    else:
        rows = body
    if not isinstance(rows, list):
        return
    for item in rows:
        if not isinstance(item, dict):
            continue
        for market in item['markets'] if isinstance(item.get('markets'), list) else [item]:
            if not isinstance(market, dict):
                continue
            condition = str(market.get('conditionId', ''))
            if (re.fullmatch(r'0x[0-9a-fA-F]{64}', condition)
                    and any(market.get(k) is not None for k in ('outcomePrices', 'bestBid', 'bestAsk'))):
                parents = market.get('events') or ([item] if isinstance(item.get('markets'), list) else [])
                subjects = [condition, *('event.' + str(e['id']) for e in parents if isinstance(e, dict) and e.get('id'))]
                for subject in subjects:
                    key = 'trading.forecast.seen.' + subject
                    if db.metadata(key) is None:
                        db.metadata(key, {'at': at}, write=True)


def interval(value):
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError('probability uses [lower,upper], equal for a point forecast')
    lo, hi = (events.price(v) for v in value)
    if lo is None or hi is None or lo > hi:
        raise ValueError('probabilities must be ordered between zero and one')
    return [str(lo.normalize()), str(hi.normalize())]


def forecast_record(db, ref):
    if not isinstance(ref, dict) or ref.get('kind') != 'HYPOTHESIS' or not ref.get('object_id', '').startswith(PREFIX):
        raise ValueError('cite the registered event forecast')
    row = Entities(db).get('HYPOTHESIS', ref['object_id'], version=ref.get('version'))
    if not row or theses.reference(row) != ref:
        raise Conflict('event forecast version or digest differs')
    window = row['payload'].get('window')
    if not window or millis(window['close_at']) <= millis():
        raise Conflict('the prospective resolution window has ended')
    return row


def comparison_at(db, row, *, at=None, version=None):
    record = Entities(db).get('REVIEW', row['object_id'] + '/comparison', as_of=at, version=version)
    if not record or (at is not None and record['known_ms'] > millis(at)):
        return None
    return {**record['payload'], 'review': theses.reference(record)}


def pending(db, at=None):
    at = at or stamp()
    rows = db.rows("SELECT f.object_id FROM entities f LEFT JOIN entities r ON r.kind='REVIEW' "
                   "AND r.object_id=CONCAT(f.object_id,'/settlement') AND r.first_identified_ms<=%s "
                   "WHERE f.kind='HYPOTHESIS' AND f.first_identified_ms<=%s "
                   "AND f.object_id LIKE %s AND r.entity_key IS NULL AND EXISTS ("
                   "SELECT 1 FROM revision_index i WHERE i.entity_key=f.entity_key AND i.version=f.current_version "
                   "AND i.required_until_ms>%s) ORDER BY f.valid_until_ms,f.object_id",
                   (millis(at), millis(at), PREFIX + '%', max(millis(at), millis())))
    items = []
    for item in rows:
        row = Entities(db).get('HYPOTHESIS', item['object_id'])
        data = row['payload']
        result = result_of(db, row, at=at)
        last = result['last_decision'] if result else comparison_at(db, row, at=at)
        items.append({'forecast': theses.reference(row), 'slug': data['terms']['slug'], 'outcome': data['outcome'],
                      'cutoff': data['cutoff'], 'window': data['window'], 'prediction': data['prediction'], 'basis_mode': data['basis_mode'],
                      'settlement_status': result['status'] if result else None,
                      'latest_decision': last and {'review': last['review'], **{
                          k: last['comparison'][k] for k in ('assessed_at', 'conclusion', 'probability')}}})
    return items


def save_run(db, run, snapshot, row, entry):
    from .trading import material_key
    entries = dict(snapshot.get('event_forecasts', {}))
    entries[row['payload']['terms']['slug']] = entry
    db.metadata(material_key(run['ref']), {**snapshot, 'event_forecasts': entries}, write=True)
    return entry


def odds_exposed(db, terms, evidence):
    subjects = [terms['condition_id'], *('event.' + i for i in terms['event_ids'])]
    if any(db.metadata('trading.forecast.seen.' + k) for k in subjects):
        return True
    for ref in evidence:
        if ref['type'] == 'BLOB':
            stored = db.value(ref['digest'].removeprefix('sha256:'))
            host = urlsplit(stored.get('url', '')).hostname if isinstance(stored, dict) else None
            if host and (host == 'polymarket.com' or host.endswith('.polymarket.com')):
                return True
    return False


def register(db, run, snapshot, *, terms, outcome, prediction, basis, invalidation, evidence, seen_odds,
             review_at, close_at, impact, cutoff=None, probability=None):
    from .trading import plain
    if snapshot.get('market_binding'):
        raise Conflict('record the initial forecast in the public phase before final adoption')
    canonical = events.terms({'slug': terms['slug'], 'conditionId': terms['condition_id'], 'question': terms['question'],
                              'outcomes': terms['outcomes'], 'description': terms['rules'], 'endDate': terms['end_at'],
                              'resolutionSource': terms['resolution_source'], 'groupItemTitle': terms['bracket'],
                              'events': [{'id': i} for i in terms['event_ids']]})
    if canonical != terms or outcome not in terms['outcomes'] or type(seen_odds) is not bool:
        raise ValueError('use the published terms, a named outcome and actual prior odds exposure')
    deadline = stamp(cutoff or terms['end_at'])
    if not millis(run['known_at']) < millis(deadline) <= millis(terms['end_at']):
        raise ValueError('the forecast must precede the effective outcome cutoff')
    if not millis(deadline) <= millis(review_at) < millis(close_at):
        raise ValueError('forecast review begins at or after the event and closes at the last useful publication')
    theses.source_index(db, evidence, run['known_at'])
    seen_odds = seen_odds or odds_exposed(db, terms, evidence)
    row_id = PREFIX + terms['condition_id']
    existing = Entities(db).get('HYPOTHESIS', row_id)
    data = {'terms': terms, 'outcome': outcome, 'prediction': plain(prediction, 'initial prediction'),
            'basis': plain(basis, 'initial evidence and reasoning'), 'invalidation': plain(invalidation, 'invalidation'),
            'cutoff': deadline, 'probability': interval(probability),
            'window': {'observation_end': deadline, 'review_at': stamp(review_at), 'close_at': stamp(close_at),
                       'impact': plain(impact, 'decision affected by this event')},
            'basis_mode': 'MARKET_AWARE' if seen_odds else 'PRE_QUOTE'}
    if existing:
        if any(existing['payload'].get(key) != value for key, value in data.items() if key != 'basis_mode'):
            raise Conflict('the original is already recorded; use its exact forecast reference for reassessment')
        row = existing
    else:
        data['registered_at'] = run['known_at']
        spec = {'kind': 'HYPOTHESIS', 'object_id': row_id, 'scope': 'PUBLIC', 'active': False,
                'known_at': run['known_at'], 'observed_at': run['known_at'], 'valid_until': deadline,
                'source_ref': run['ref'], 'method_version': run['method_version'], 'dependencies': evidence,
                'change_reason': 'Forecast registered before the comparison', 'payload': data}
        Entities(db).put(spec, expected_version=0)
        row = Entities(db).get('HYPOTHESIS', row_id)
    ref = theses.reference(row)
    entry = snapshot.get('event_forecasts', {}).get(terms['slug'], {'forecast': ref})
    return save_run(db, run, snapshot, row, entry)


def detail(db, snapshot, ref, at, comparison_version=None):
    row = forecast_record(db, ref)
    if row['known_ms'] > millis(at):
        raise Conflict('this prediction was not yet known at the assessment time')
    if isinstance(comparison_version, str):
        from .business_versions import resolve
        comparison_version = resolve(db, 'REVIEW', row['object_id'] + '/comparison', comparison_version)
    if comparison_version is not None and (type(comparison_version) is not int or comparison_version < 1):
        raise ValueError('comparison_version must be a positive version number')
    selected = comparison_at(db, row, at=at, version=comparison_version)
    if comparison_version is not None and not selected:
        raise ValueError('comparison version is unavailable at this assessment time')
    settlement = result_of(db, row, at=at)
    if comparison_version is None and settlement:
        selected = settlement['last_decision']
    return {'forecast': ref, 'registered_at': row['known_ms'], **row['payload'],
            'this_run': snapshot.get('event_forecasts', {}).get(row['payload']['terms']['slug'], {}),
            'comparison': selected, 'settlement': settlement}


def result_of(db, row, *, at=None):
    objects = Entities(db)
    review = (objects.get('REVIEW', row['object_id'] + '/settlement', as_of=at)
              or objects.get('REVIEW', row['object_id'] + '/dispute', as_of=at)
              or objects.get('REVIEW', row['object_id'] + '/resolution', as_of=at))
    if review:
        result = dict(review['payload'])
        # Earlier releases stored just the first comparison. Keep its actual clock and provenance.
        if 'last_decision' not in result:
            last = comparison_at(db, row, at=at, version=1) if result.get('first_decision') else None
            end = millis(row['payload']['cutoff'])
            if result.get('official_source'):
                source = db.value(result['official_source']['digest'].removeprefix('sha256:'))
                end = min(end, millis(source['observed_at']))
            result['last_decision'] = last if last and millis(last['comparison']['assessed_at']) < end else None
            if result['last_decision'] and result.get('brier'):
                result['last_brier'] = {k: result['brier'][k] for k in ('final', 'market_midpoint')}
        return {'review': theses.reference(review), **result}


def history(db, *, after='', limit=50, at=None):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('use a history page of 1 to 100 closed forecasts')
    at = at or stamp()
    rows = db.rows("SELECT f.object_id FROM entities f JOIN entities r ON r.kind='REVIEW' "
                   "AND r.object_id=CONCAT(f.object_id,'/settlement') WHERE f.kind='HYPOTHESIS' "
                   "AND r.first_identified_ms<=%s AND f.object_id LIKE %s AND f.object_id>%s AND EXISTS ("
                   "SELECT 1 FROM revision_index i WHERE i.entity_key=f.entity_key AND i.version=f.current_version "
                   "AND i.required_until_ms>%s) ORDER BY f.object_id LIMIT %s",
                   (millis(at), PREFIX + '%', after, max(millis(at), millis()), limit + 1))
    records = []
    for item in rows[:limit]:
        forecast = Entities(db).get('HYPOTHESIS', item['object_id'])
        decision = forecast['payload']
        review = result_of(db, forecast, at=at)
        records.append({'forecast': theses.reference(forecast), 'slug': decision['terms']['slug'],
                        'event_ids': decision['terms']['event_ids'], 'cutoff': decision['cutoff'],
                        'basis_mode': decision['basis_mode'], 'review': review['review'],
                        'status': review['status'], 'brier': review.get('brier'), 'last_brier': review.get('last_brier')})
    return {'records': records, 'next_after': rows[limit-1]['object_id'] if len(rows) > limit else None}


def from_receipt(db, run, row, receipt):
    from .trading import register_evidence
    expected = row['payload']['terms']
    if receipt['url'] != events.GAMMA + '/markets/slug/' + expected['slug']:
        raise ValueError('use the original condition-specific Gamma response')
    raw = json.loads(receipt['content'])
    if (raw['slug'] != expected['slug'] or raw['conditionId'] != expected['condition_id']
            or millis(receipt['observed_at']) != millis(raw['updatedAt'])):
        raise ValueError('wrong contract or source update time')
    if events.utc(receipt['retrieved_at']) <= events.utc(row['payload']['registered_at']):
        raise ValueError('use a retrieval made after forecast registration')
    source = register_evidence(db, run, **receipt)
    current = events.terms(raw)
    # Parent group membership is useful for identifying related forecasts. It is not a settlement term.
    changes = {}
    for key in ('question', 'rules', 'end_at', 'outcomes', 'resolution_source', 'bracket'):
        old, new = expected[key], current[key]
        if old != new and not (isinstance(old, str) and isinstance(new, str) and old.split() == new.split()):
            changes[key] = {'original': old, 'current': new}
    if changes:
        return {'status': 'TERMS_CHANGED', 'source': source, 'updated_at': receipt['observed_at'], 'changes': changes}
    quote = events.pricing(raw, row['payload']['outcome'], receipt['retrieved_at'])
    return {**quote, 'source': source, 'updated_at': receipt['observed_at'], 'retrieved_at': receipt['retrieved_at']}


def quote(db, run, snapshot, *, forecast, receipt=None, failure=None):
    if snapshot.get('market_binding'):
        raise Conflict('record the comparison quote before final market adoption')
    row = forecast_record(db, forecast)
    if millis(run['known_at']) >= millis(row['payload']['cutoff']):
        raise Conflict('the event has passed its prospective comparison cutoff')
    entry = snapshot.get('event_forecasts', {}).get(row['payload']['terms']['slug'], {'forecast': forecast})
    if entry.get('quote', {}).get('status') not in (None, 'UNAVAILABLE'):
        return entry
    if failure and receipt is None:
        return save_run(db, run, snapshot, row, {**entry, 'quote': {'status': 'UNAVAILABLE', 'reason': str(failure),
                                                                   'checked_at': run['known_at']}})
    if not isinstance(receipt, dict) or failure:
        raise ValueError('supply the actual quote receipt or its retrieval failure')
    data = from_receipt(db, run, row, receipt)
    if data['status'] in {'RESOLVED', 'TERMS_CHANGED'}:
        record_resolution(db, run, row, data)
    if millis(run['known_at']) >= millis(row['payload']['cutoff']) and data['status'] in ('QUOTED', 'WIDE'):
        data['status'] = 'AFTER_CUTOFF'
    return save_run(db, run, snapshot, row, {**entry, 'quote': data})


def adjudicate(db, run, snapshot, submitted, evidence):
    from .trading import plain
    entries = dict(snapshot.get('event_forecasts', {}))
    if not isinstance(submitted, dict):
        raise ValueError('key the event comparisons by their original market slugs')
    for slug, answer in submitted.items():
        if isinstance(answer, dict) and 'forecast' in answer:
            entry = entries.setdefault(slug, {'forecast': answer['forecast']})
            if entry['forecast'] != answer['forecast']:
                raise ValueError('this comparison names a different forecast')
        elif slug not in entries:
            raise ValueError('cite the original forecast when revising without a fresh quote')
    comparisons, dependencies = {}, []
    for slug, entry in entries.items():
        row = forecast_record(db, entry['forecast'])
        original = row['payload']
        if original['terms']['slug'] != slug or row['known_ms'] > millis(run['known_at']):
            raise ValueError('use the known forecast for the same question')
        side = entry.get('quote', {'status': 'UNAVAILABLE'})
        if (millis(run['known_at']) >= millis(original['cutoff']) or result_of(db, row)
                or side['status'] in {'PENDING', 'RESOLVED', 'TERMS_CHANGED', 'AFTER_CUTOFF'}):
            continue  # Keep the retrieval, never turn an outcome or expired question into a new forecast.
        answer = submitted.get(slug)
        if not isinstance(answer, dict) or type(answer.get('same_information')) is not bool:
            raise ValueError('conclude each open forecast and assess whether the information windows match')
        sources = answer.get('evidence', evidence)
        theses.source_index(db, sources, run['known_at'])
        comparable = answer['same_information'] and side['status'] == 'QUOTED'
        exposed = side.get('bid') is not None or odds_exposed(db, original['terms'], sources)
        comparison = {'forecast': entry['forecast'], 'initial_basis_mode': original['basis_mode'],
                      'basis_mode': 'MARKET_AWARE' if exposed else original['basis_mode'],
                      'evidence': sources,
                      'quote': side, 'same_information': answer['same_information'],
                      'comparable': comparable, 'assessed_at': run['known_at'], 'probability': interval(answer.get('probability')),
                      'conclusion': plain(answer.get('conclusion'), 'final event forecast'),
                      'reason': plain(answer.get('reason'), 'what the comparison changes or preserves')}
        if comparable:
            probabilities = {'revised_relative_to_quote': comparison['probability']}
            if row['source_ref'] == run['ref']:
                probabilities['relative_to_quote'] = original['probability']
            for key, probability in probabilities.items():
                if probability:
                    low, high = map(events.price, probability)
                    comparison[key] = ('BELOW' if high < events.price(side['bid']) else
                                       'ABOVE' if low > events.price(side['ask']) else 'OVERLAP')
        comparisons[slug] = comparison
        dependencies.append(theses.dependency(entry['forecast']))
        dependencies.extend(ref for ref in sources if ref not in dependencies)
        if side.get('source'):
            dependencies.append(side['source'])
    return comparisons, dependencies


def save_decisions(db, run, market, comparisons):
    for comparison in comparisons.values():
        forecast = comparison['forecast']
        prior = comparison_at(db, forecast)
        refs = [theses.dependency(forecast), theses.dependency(market), *comparison['evidence']]
        quote_source = comparison['quote'].get('source')
        if quote_source and quote_source not in refs:
            refs.append(quote_source)
        payload = {'market': market, 'comparison': comparison}
        if prior:
            payload['previous'] = prior['review']
        theses.put(db, 'REVIEW', forecast['object_id'] + '/comparison', payload, refs,
                   comparison['reason'], run, prior['review']['version'] if prior else 0)


def prospective_decisions(db, row, end):
    # Knowledge times are stored in milliseconds. A judgement at the first knowable instant is too late.
    before = datetime.fromtimestamp((end - 1) / 1000, timezone.utc)
    return (comparison_at(db, row, at=before, version=1), comparison_at(db, row, at=before))


def comparison_score(decision, actual, *, initial=None):
    if not decision or not decision['comparison']['comparable']:
        return None
    comparison = decision['comparison']
    scores = {}
    for key, probability in (('initial', initial), ('final', comparison['probability'])):
        if probability and probability[0] == probability[1]:
            scores[key] = str((events.price(probability[0]) - actual) ** 2)
    if not scores:
        return None
    quote = comparison['quote']
    midpoint = (events.price(quote['bid']) + events.price(quote['ask'])) / 2
    return {**scores, 'market_midpoint': str((midpoint - actual) ** 2)}


def official_observation(db, run, row, evidence, observed_value, official_outcome, reason):
    from .trading import plain
    terms = row['payload']['terms']
    if evidence.get('type') != 'BLOB' or official_outcome not in terms['outcomes']:
        raise ValueError('cite the observed settlement source and its corresponding outcome label')
    theses.source_index(db, [evidence], run['known_at'])
    source = db.value(evidence['digest'].removeprefix('sha256:'))
    if events.binance_close_url(terms) and events.binance_result(terms, source) != (observed_value, official_outcome):
        raise ValueError('settlement differs from the exact terminal candle and bracket')
    host = urlsplit(source.get('url', '')).hostname
    hosts = {urlsplit(url).hostname for url in [terms['resolution_source'], *re.findall(r'https?://[^\s)]+', terms['rules'])]}
    hosts.discard(None)
    if hosts & {'www.binance.com', 'binance.com', 'api.binance.com'}:
        hosts.update({'data-api.binance.vision', 'api.binance.com'})
    if (not host or host not in hosts or not source.get('observed_at') or millis(source['observed_at']) < row['known_ms']
            or plain(observed_value, 'actual settlement observation') not in source.get('content', '')):
        raise ValueError('use a later original observation from the resolution source named in the contract')
    return {'official_source': evidence, 'observed_value': observed_value, 'official_outcome': official_outcome,
            'official_observed_at': source['observed_at'], 'reason': plain(reason, 'how the terms apply to this observation')}


def settle(db, run, snapshot, *, forecast, receipt, evidence=None, observed_value=None, official_outcome=None, reason=None,
           official_receipt=None):
    if snapshot.get('market_binding'):
        raise Conflict('settle the original public question before adopting the next market decision')
    row = forecast_record(db, forecast)
    if millis(run['known_at']) < millis(row['payload']['window']['review_at']):
        raise Conflict('forecast resolution has not reached its scheduled publication check')
    prior = result_of(db, row)
    if prior and prior['status'] in events.FINAL_SETTLEMENTS:
        return prior
    state = from_receipt(db, run, row, receipt)
    return record_resolution(db, run, row, state, evidence=evidence, observed_value=observed_value,
                             official_outcome=official_outcome, reason=reason, official_receipt=official_receipt)


def record_resolution(db, run, row, state, *, evidence=None, observed_value=None, official_outcome=None,
                      reason=None, official_receipt=None):
    from .trading import register_evidence
    prior = result_of(db, row)
    if prior and prior['status'] in events.FINAL_SETTLEMENTS:
        return prior
    terms = row['payload']['terms']
    status = state['status']
    end = millis(row['payload']['cutoff'])
    if prior and prior.get('outcome_cutoff'):
        end = min(end, millis(prior['outcome_cutoff']))
    if status in {'RESOLVED', 'TERMS_CHANGED'}:
        end = min(end, millis(state['updated_at']))
    observation = {}
    if status == 'RESOLVED' and state.get('winner') is None:
        status = 'VOID'
    if status not in {'VOID', 'TERMS_CHANGED'}:
        if official_receipt is not None:
            observed_value, official_outcome = events.binance_result(terms, official_receipt)
            evidence = register_evidence(db, run, **official_receipt)
            reason = 'Binance BTCUSDT terminal minute close and the published higher-bracket boundary rule.'
        if evidence is not None:
            observation = official_observation(db, run, row, evidence, observed_value, official_outcome, reason)
        elif prior and prior.get('official_source'):
            observation = official_observation(db, run, row, prior['official_source'], prior['observed_value'],
                                               prior['official_outcome'], prior['reason'])
        if observation:
            end = min(end, millis(observation['official_observed_at']))
        if status == 'RESOLVED':
            if not observation:
                status = 'AWAITING_OFFICIAL_SOURCE'
            else:
                status = 'CONFIRMED' if observation['official_outcome'] == state['winner'] else 'DISPUTED'
        elif prior and prior['status'] == 'DISPUTED':
            return prior
        elif observation:
            status = 'AWAITING_PLATFORM'
        else:
            return prior or state
    if (prior and prior['status'] == status and prior.get('official_source') == observation.get('official_source')
            and prior['platform'].get('winner') == state.get('winner')
            and prior.get('outcome_cutoff') and millis(prior['outcome_cutoff']) == end):
        return prior
    first, last = prospective_decisions(db, row, end)
    forecast = theses.reference(row)
    result = {'forecast': forecast, 'status': status, 'platform': state, 'first_decision': first, 'last_decision': last,
              'outcome_cutoff': stamp(datetime.fromtimestamp(end / 1000, timezone.utc)), **observation}
    refs = [theses.dependency(forecast), state['source']]
    if observation:
        refs.append(observation['official_source'])
    if status == 'CONFIRMED':
        actual = int(observation['official_outcome'] == row['payload']['outcome'])
        result['last_brier'] = comparison_score(last, actual)
        if (first and row['payload']['basis_mode'] == 'PRE_QUOTE'
                and Entities(db).get('REVIEW', first['review']['object_id'], version=1)['source_ref'] == row['source_ref']):
            result['brier'] = comparison_score(first, actual, initial=row['payload']['probability'])
    for decision in (first, last):
        if decision and theses.dependency(decision['review']) not in refs:
            refs.append(theses.dependency(decision['review']))
    suffix = '/settlement' if status in events.FINAL_SETTLEMENTS else '/dispute' if status == 'DISPUTED' else '/resolution'
    object_id = row['object_id'] + suffix
    version = prior['review']['version'] if prior and prior['review']['object_id'] == object_id else 0
    review = theses.put(db, 'REVIEW', object_id, result, refs, 'Event settlement review', run, version)
    return {'review': theses.reference(review), **result}
