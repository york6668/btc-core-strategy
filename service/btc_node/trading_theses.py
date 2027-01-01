"""Public cycle theses, their hourly tests and retrospective results on the node's entity history."""
from __future__ import annotations

from .codec import Conflict, encode, fingerprint, millis
from .contracts import THESIS_OUTCOMES
from .entities import Entities

PREFIX = 'trading/cycle/'
THESIS_FIELDS = ('claim', 'driver', 'expected_response', 'alternative', 'priced_in', 'invalidation')
OUTCOMES = frozenset(THESIS_OUTCOMES)


def text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + ' is required')
    return value


def subject_id(key):
    text(key, 'stable cycle thesis key')
    if '/' in key or len(key) > 160 or key.strip() != key:
        raise ValueError('invalid cycle thesis key')
    return PREFIX + key


def bindings(market):
    return market['payload']['result'].get('theses', {}) if market else {}


def reference(record):
    return {key: record[key] for key in ('kind', 'object_id', 'version', 'digest')}


def dependency(ref):
    return {'type': 'ENTITY', **ref}


def bound(db, ref, at):
    if not isinstance(ref, dict) or ref.get('kind') != 'HYPOTHESIS' or not str(ref.get('object_id', '')).startswith(PREFIX):
        raise ValueError('an exact public cycle thesis is required')
    row = Entities(db).get('HYPOTHESIS', ref['object_id'], version=ref.get('version'))
    if not row or row['scope'] != 'PUBLIC' or reference(row) != ref or row['known_ms'] > millis(at):
        raise Conflict('cycle thesis is unknown at this time or binding has changed')
    return row


def field_sources(db, market, at):
    sources = {}
    for key, ref in bindings(market).items():
        thesis = bound(db, ref, at)['payload']
        sources.update({'thesis/' + key + '/' + field: thesis[field]
                        for field in THESIS_FIELDS if thesis.get(field)})
    return sources


def put(db, kind, object_id, payload, refs, reason, run, version):
    objects = Entities(db)
    spec = {'kind': kind, 'object_id': object_id, 'scope': 'PUBLIC', 'payload': payload,
            'dependencies': refs, 'observed_at': run['known_at'], 'known_at': run['known_at'],
            'source_ref': run['ref'], 'method_version': run['method_version'], 'change_reason': reason}
    saved = objects.put(spec, expected_version=version)
    return objects.get(kind, object_id, version=saved['version'])


def packet_observation(db, ref, meta):
    selector = ref.get('sample')
    if (meta['provider'] != 'ANONYMOUS_MARKET_COLLECTION' or not isinstance(selector, dict)
            or set(selector) != {'dataset', 'time'}):
        raise ValueError('a packet observation needs its frozen dataset and original row time')
    packet = db.value(meta['digest'])
    dataset = packet['datasets'].get(selector['dataset'])
    start = millis(selector['time'])
    row = next((item for item in dataset['rows'] if millis(item['time']) == start), None) if dataset else None
    if not row:
        raise ValueError('the named observation is missing from the frozen public packet')
    receipt = packet['retrievals'][selector['dataset']]
    observed = millis(row.get('end', row['time']))
    known = millis(receipt['retrieved_at'])
    if receipt['status'] != 'RECEIVED' or not observed <= known <= millis(meta['known_at']):
        raise ValueError('the named packet observation lacks a dated completed public retrieval')
    unit = (dataset['source'], dataset['instrument'], dataset['kind'], dataset['interval_seconds'], start)
    return unit, row, {'observed_ms': observed, 'known_ms': known}


def packet_sample(db, ref, meta):
    unit, row, timing = packet_observation(db, ref, meta)
    return unit, fingerprint(encode(row)), timing


def source_index(db, refs, at, *, individual=False):
    """One underlying observation can appear in more than one retrieval or reference."""
    from .trading import public_evidence

    index = {}
    for ref in public_evidence(db, refs):
        if ref['type'] == 'BLOB':
            digest = ref['digest'].removeprefix('sha256:')
            meta = db.metadata('trading.public.' + digest)
            if millis(meta['known_at']) > millis(at):
                raise ValueError('cycle evidence was unavailable at assessment time')
            revision = digest
            if 'sample' in ref:
                key, revision, _ = packet_sample(db, ref, meta)
            elif meta['provider'] == 'PUBLIC_SOURCE_RETRIEVAL':
                original = db.value(digest)
                revision = fingerprint(original['content'].encode())
                if meta.get('clock') == 'RETRIEVAL_ONLY':
                    # A new download does not date an economic event or roll the observation forward.
                    key = (original['url'], 'RETRIEVAL_ONLY')
                else:
                    key = (original['url'], millis(original['observed_at']))
            elif meta['provider'] == 'ANONYMOUS_MARKET_COLLECTION':
                if individual:
                    raise ValueError('cite a particular frozen sample for an individual counterevidence event')
                revision = db.value(digest)['evidence_id']
                key = (meta['provider'], revision)
            else:
                key = ('BLOB', digest)
        elif ref['type'] == 'OBSERVATION':
            row = db.one('SELECT known_ms,digest FROM observations WHERE product=%s AND series=%s AND item_key=%s '
                         'AND observation_key=%s', tuple(ref[k] for k in ('product', 'series', 'item_key', 'observation_key')))
            if not row or row['known_ms'] > millis(at):
                raise ValueError('cycle evidence needs an observation revision known at assessment')
            key = ('OBSERVATION', ref['product'], ref['series'], ref['item_key'])
            revision = row['digest']
        else:
            if type(ref.get('version')) is not int:
                raise ValueError('cycle evidence needs an exact public entity version')
            record = Entities(db).get(ref['kind'], ref['object_id'], version=ref['version'])
            if not record or record['known_ms'] > millis(at) or record['digest'] != ref.get('digest', record['digest']):
                raise ValueError('cycle evidence needs a matching known public entity')
            key = ('ENTITY', ref['kind'], ref['object_id'])
            revision = record['digest']
        index.setdefault((key, revision), ref)
    return index


def revisions(db, current, changes, reviews, refs, run):
    previous = bindings(current)
    next_bindings = dict(previous)
    if not isinstance(changes, dict) or not isinstance(reviews, dict):
        raise ValueError('cycle theses and hourly reviews must be keyed by their stable subjects')
    if changes:
        source_index(db, refs, run['known_at'])
    for key, definition in changes.items():
        object_id = subject_id(key)
        prior = bound(db, previous[key], run['known_at']) if key in previous else None
        if prior and definition == previous[key]:
            continue
        if not isinstance(definition, dict) or definition.get('status') not in {'ESTABLISHED', 'UNRESOLVED'}:
            raise ValueError('a cycle thesis needs an established or unresolved assessment')
        fields = {field: text(definition.get(field), 'cycle thesis ' + field) for field in THESIS_FIELDS
                  if field == 'claim' or definition['status'] == 'ESTABLISHED' or definition.get(field) is not None}
        fields['status'] = definition['status']
        why = text(definition.get('reason'), 'why this cycle thesis is adopted')
        if prior and {k: v for k, v in prior['payload'].items() if k != 'replaces'} == fields:
            continue
        if prior and key not in reviews:
            raise ValueError('revising a cycle thesis requires assessing its original expectation')
        dependencies = refs
        if prior:
            fields['replaces'] = previous[key]
        next_bindings[key] = reference(put(db, 'HYPOTHESIS', object_id, fields, dependencies, why, run,
                                           prior['version'] if prior else 0))
    return next_bindings


def reviewed_evidence(db, latest, checked, original, at):
    from .trading_decisions import _later_evidence

    additions = checked.get('counterevidence', [])
    resolved = checked.get('resolved', {})
    if not isinstance(additions, list) or not isinstance(resolved, dict):
        raise ValueError('provide observed counterevidence and reasons for resolving previous items')
    pending = open_events(latest, at)
    for key, why in resolved.items():
        if key not in pending:
            raise Conflict('resolve only a live and decision-relevant counterevidence id')
        text(why, 'why this counterevidence is resolved')
        pending.pop(key)
    used = {key: {tuple(item) for item in row['sources']} for key, row in pending.items()}
    new_ids = set()
    for item in additions:
        key = text(item.get('id'), 'independent event id')
        if key in resolved or key in new_ids:
            raise ValueError('submit a counterevidence item once per assessment')
        new_ids.add(key)
        finding = text(item.get('finding'), 'actual counterevidence')
        refs = item['evidence']
        cited = source_index(db, refs, at, individual=True)
        sources = {unit for unit, _ in cited}
        if not _later_evidence(db, Entities(db), refs, original=original, cutoff=millis(at), observation_end=None):
            raise ValueError('new counterevidence requires a dated market observation after the original expectation')
        if any(key != other and sources <= known for other, known in used.items()):
            raise ValueError('carry repeated evidence under its existing independent event id')
        previous = pending.get(key) or {}
        clocks = {k: item.get(k) for k in ('review_at', 'observation_end', 'close_at')}
        if not all(clocks.values()) or not (millis(clocks['review_at']) < millis(clocks['close_at'])
                and millis(clocks['observation_end']) <= millis(clocks['close_at'])
                and millis(at) < millis(clocks['close_at'])):
            raise ValueError('counterevidence needs its own review_at, observation_end and close_at')
        if previous and any(previous.get(k) != v for k,v in clocks.items()):
            raise Conflict('the original counterevidence window cannot be extended')
        if not previous and millis(clocks['review_at']) <= millis(at):
            raise ValueError('a new countercase requires a future verification opportunity')
        originals = source_index(db, previous['evidence'], at) if previous else {}
        for signature, ref in cited.items():
            originals.setdefault(signature, ref)
        evidence = list(originals.values())
        used[key] = used.get(key, set()) | sources
        pending[key] = {'finding': finding, 'sources': sorted(used[key]), 'evidence': evidence,
                        'first_known_at': previous.get('first_known_at', at), **clocks,
                        'impact': text(item.get('impact'), 'which current judgement changes')}
    return pending


def open_events(latest, at):
    return {k: v for k, v in latest.get('pending', {}).items() if v.get('observation_end')
            and v.get('close_at') and millis(v['close_at']) > millis(at) and v.get('impact')}


def review_view(row, at):
    if row:
        payload = row['payload']
        return {**reference(row), 'known_ms': row['known_ms'],
                'payload': {**{k: v for k,v in payload.items() if k not in ('settled_sources','resolved')},
                            'pending': open_events(payload, at)}}


def hourly(db, previous, following, reviews, refs, run, *, opened_at):
    from .trading_decisions import _later_evidence

    objects = Entities(db)
    if reviews:
        source_index(db, refs, run['known_at'])
    for key, checked in reviews.items():
        if key not in previous or not isinstance(checked, dict) or checked.get('target') != previous[key]:
            raise Conflict('review the exact cycle thesis in effect before this market assessment')
        outcome = checked.get('outcome')
        if not isinstance(outcome, str) or outcome not in OUTCOMES:
            raise ValueError('thesis_reviews.' + key + '.outcome must be one of ' + ', '.join(THESIS_OUTCOMES))
        reason = text(checked.get('reason'), 'meaning of the observed response for the cycle thesis')
        observed = text(checked.get('observed_response'), 'observed market response')
        review_id = subject_id(key) + '/hourly'
        latest = objects.get('REVIEW', review_id)
        prior_ref = checked.get('prior_review')
        if prior_ref is not None and (not latest or prior_ref != reference(latest)):
            raise Conflict('the independent review head changed; read its latest public evidence')
        if latest and latest['known_ms'] > millis(opened_at) and prior_ref != reference(latest):
            raise Conflict('another hourly assessment arrived after open; read thesis_history at the actual current '
                           'as_of and cite the latest prior_review after assessing it')
        original = bound(db, previous[key], run['known_at'])
        if outcome == 'REFUTED' and previous[key] == following[key]:
            raise ValueError('a refuted cycle thesis must be revised or marked unresolved')
        if (outcome != 'UNRESOLVED' and not _later_evidence(
                db, objects, refs, original=original['known_ms'], cutoff=millis(run['known_at']), observation_end=None)):
            raise ValueError('testing a cycle expectation needs a later dated public observation')
        pending = reviewed_evidence(db, latest['payload'] if latest else {'pending': {}},
                                            checked, original['known_ms'], run['known_at'])
        dependencies = [dependency(previous[key]), *refs]
        if following[key] != previous[key]:
            dependencies.append(dependency(following[key]))
        for entry in pending.values():
            for ref in entry['evidence']:
                if ref not in dependencies:
                    dependencies.append(ref)
        payload = {'target': previous[key], 'resulting_thesis': following[key], 'outcome': outcome,
                   'observed_response': observed, 'reason': reason, 'pending': pending,
                   'resolved': checked.get('resolved', {}), 'opened_at': opened_at,
                   'assessed_at': run['known_at']}
        put(db, 'REVIEW', review_id, payload, dependencies, reason, run, latest['version'] if latest else 0)


def context(db, market, at):
    objects = Entities(db)
    result = {}
    for key, ref in bindings(market).items():
        name = subject_id(key)
        thesis = bound(db, ref, at)
        result[key] = {'thesis': thesis, 'review': review_view(objects.get('REVIEW', name + '/hourly', as_of=at), at),
                       'recap': objects.get('REVIEW', recap_id(thesis), as_of=at)}
    return result


def recap_id(row):
    return row['object_id'] + '/recap/' + str(row['version'])


def recap(db, run, *, target, expected_version, direction, mechanism, timing, lesson, evidence):
    from .trading_decisions import _later_evidence

    original = bound(db, target, run['known_at'])
    _current(db, original, run['known_at'])
    assessments = {'direction': direction, 'mechanism': mechanism, 'timing': timing}
    for item in assessments.values():
        if not isinstance(item, dict) or item.get('outcome') not in {'SUPPORTED', 'REFUTED', 'UNRESOLVED'}:
            raise ValueError('review the original direction, mechanism and timing separately')
        text(item.get('reason'), 'basis for the retrospective outcome')
    source_index(db, evidence, run['known_at'])
    if (any(item['outcome'] != 'UNRESOLVED' for item in assessments.values())
            and not _later_evidence(db, Entities(db), evidence, original=original['known_ms'],
                                    cutoff=millis(run['known_at']), observation_end=None)):
        raise ValueError('a realized or refuted expectation needs a later dated public observation')
    lesson = text(lesson, 'conditions under which this comparison applies again')
    return put(db, 'REVIEW', recap_id(original), {'target': target, **assessments, 'lesson': lesson},
               [dependency(target), *evidence], lesson, run, expected_version)


def _current(db, original, at):
    from .trading import MARKET
    from .trading_decisions import current_market
    market = current_market(db, MARKET, as_of=at)
    if (not original or not Entities(db).available(market)
            or reference(original) not in bindings(market).values()):
        raise Conflict('only a current cycle thesis in the effective market can be used')
    return market


def history(db, at, *, key, version=None, stream='REVIEWS', after=0, limit=20):
    from .business_versions import resolve
    object_id = subject_id(key)
    objects = Entities(db)
    if isinstance(version, str):
        version = resolve(db, 'HYPOTHESIS', object_id, version)
    if version is not None and (type(version) is not int or version < 1):
        raise ValueError('positive current cycle thesis version required')
    original = objects.get('HYPOTHESIS', object_id, version=version, as_of=at)
    market = _current(db, original, at)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('bounded cycle range required')
    latest = objects.get('REVIEW', object_id + '/hourly', as_of=at)
    if latest and latest['payload']['resulting_thesis'] != reference(original):
        latest = None
    recap = objects.get('REVIEW', recap_id(original), as_of=at)
    rows = {'REVIEWS': review_view(latest, at), 'THESES': original, 'RECAPS': recap}
    if stream not in rows:
        raise ValueError('unknown cycle stream')
    entry = rows[stream]
    if isinstance(after, str) and entry:
        after = resolve(db, entry['kind'], entry['object_id'], after)
    if type(after) is not int or after < 0:
        raise ValueError('invalid cycle cursor')
    return {'as_of': at, 'market': reference(market), 'thesis': original, 'latest_review': rows['REVIEWS'],
            'recap': recap, 'stream': stream, 'history': [entry] if entry and entry['version'] > after else [],
            'next': None}
