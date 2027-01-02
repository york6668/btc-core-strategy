"""Record report obligations and native delivery under the node's writer transaction."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import PurePosixPath
import json
import re
from zoneinfo import ZoneInfo

from .codec import Conflict, encode, fingerprint, identity, millis, stamp, utc
from .entities import Entities, key as entity_key
from . import trading_accounts, trading_decisions, trading_hedge, trading_policy, trading_portfolio, trading_report
from .binance_costs import REALTIME_REWARD
from . import trading_publication as publication


REPORT = 'trading/report/'
OBLIGATION = 'trading/feedback/'
PERSONAL_FEEDBACK = 'trading-personal-feedback'
DAY = ZoneInfo('Asia/Tokyo')
HASH = re.compile(r'[a-f0-9]{64}')
MATCHED_DISPLAYS = ('EXACT', 'TERMINAL_LF_ONLY', 'PLATFORM_URL_MARKUP')
URL_TOKEN = re.compile(r'\ue200url\ue202([^\ue200\ue201\ue202]+)\ue202(https?://[^\ue200\ue201\ue202]+)\ue201')
SECRET = re.compile(r'(?i)authorization\s*:|cookie\s*:|(?:api[_-]?key|password|access[_-]?token)\s*[:=]|钱包助记词')


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + ' is required')
    return value


def _exact(value, fields, label):
    if not isinstance(value, dict) or set(value) != set(fields.split()):
        raise ValueError(label + ' has invalid fields')


def validate_destination(value):
    fields = 'thread_id project_id' if isinstance(value, dict) and 'project_id' in value else 'thread_id'
    _exact(value, fields, 'configured report destination')
    for key, val in value.items():
        _text(val, key)
    return value


def _channel(destination):
    return identity('trading-report-destination', validate_destination(destination)['thread_id'])


def _receiver(report):
    # The original channel owns the baseline and obligations. Each frozen
    # edition and its native attempt own a separate, immutable physical target.
    return report.get('receiver', report.get('destination'))


def _route_key(destination):
    return 'trading.receiver.' + _channel(destination)


def receiver(db, destination):
    route = db.metadata(_route_key(destination)) or {}
    return {'receiver': route.get('receiver', destination), 'receiver_generation': route.get('generation', 1),
            'first_report_due': bool(route.get('first_report_due'))}


def _private_thread(row):
    _exact(row, 'id kind isWork projectId', 'native personal chat metadata')
    if (row['kind'] != 'chatgpt' or row['isWork'] is not False or row['projectId'] is not None
            or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', _text(row['id'], 'native chat id'))):
        raise Conflict('require a normal private ChatGPT chat outside projects in the original account')
    return {'thread_id': row['id']}


def rotate_receiver(db, destination, *, run_ref, report_id, attempt_id, proof=None, creation_marker=None, initial_marker=None):
    """Reserve one creation per verified full receiver, or bind an actual native readback.

    Called inside the original writer transaction. No prompt or account
    contents are copied to a chat until its new identity has been verified.
    """
    from secrets import token_hex
    key = _route_key(destination)
    route = db.metadata(key) or {'generation': 1, 'receiver': destination, 'retired': []}
    current = route['receiver']
    if 'project_id' in current or 'project_id' in destination:
        raise Conflict('cannot move a project-bound report to a personal chat')
    block = capacity_block(db, destination)
    if not block or (block['report_id'], block['attempt_id']) != (report_id, attempt_id):
        raise Conflict('this full-conversation receipt is no longer the current one')
    row = _by_id(db, report_id, REPORT)
    report = row['payload']
    if not row['active'] or _receiver(report) != current or report['destination'] != destination:
        raise Conflict('full-chat receipt belongs to another physical or logical destination')
    pending = route.get('pending')
    if pending and (pending['attempt_id'] != attempt_id or pending['report_id'] != report_id):
        raise Conflict('reconcile the original pending receiver creation')
    if proof is not None and creation_marker is not None:
        raise Conflict('a creation authorization is separate from a native readback')
    if not pending:
        if proof is not None or creation_marker is not None:
            raise Conflict('reserve the new private receiver before binding')
        if initial_marker is not None and route['generation'] != 1:
            raise Conflict('initial receiver was already replaced')
        marker = initial_marker or ('正式日报接收 ' + token_hex(8).upper() + '，请只回复收到')
        pending = {'attempt_id': attempt_id, 'report_id': report_id, 'marker': marker,
                   'run_ref': run_ref, 'reserved_at': stamp()}
        db.metadata(key, {**route, 'pending': pending}, write=True)
    job = {'marker': pending['marker'], 'previous': current, 'generation': route['generation'] + 1,
           'reserved_at': pending['reserved_at']}
    if 'after' not in pending:
        if proof is not None:
            raise Conflict('verify the original receiver and prepare the empty page first')
        if initial_marker is None and creation_marker is None:
            return {'action': 'PREPARE', **job}
        if (initial_marker or creation_marker) != pending['marker']:
            raise Conflict('use the original private receiver marker')
        # Only this transition can authorize a submit. A browser that fails
        # to open or sign in leaves PREPARE freely resumable.
        pending = {**pending, 'after': block['checked_at'] if initial_marker else stamp()}
        db.metadata(key, {**route, 'pending': pending}, write=True)
        return {'action': 'CREATE' if not initial_marker else 'VERIFY', **job, 'reserved_at': pending['after']}
    if proof is None:
        return {'action': 'RECONCILE', **job, 'reserved_at': pending['after']}
    _exact(proof, 'previous next created_ms completed_ms checked_at marker reply request_ref reply_ref',
           'private receiver confirmation')
    new = _private_thread(proof['next'])
    refs = [proof['request_ref'], proof['reply_ref']]
    if (_private_thread(proof['previous']) != current or new == current or new == destination
            or _channel(new) in route['retired'] or proof['marker'] != pending['marker']
            or proof['reply'] != '收到' or any(not isinstance(r, str) or not r.strip() for r in refs)
            or refs[0] == refs[1] or type(proof['created_ms']) is not int or type(proof['completed_ms']) is not int
            or not millis(pending['after']) <= proof['created_ms'] <= proof['completed_ms']
            <= millis(proof['checked_at']) <= millis()):
        raise Conflict('verify the original recipient and the one matching new private chat before binding')
    for other in _records(db, destination):
        if (other.get('report_id') != report_id and other.get('status') in ('SENDING', 'UNKNOWN')
                and set(other.get('obligation_ids', ())) & set(report['obligation_ids'])):
            raise Conflict('resolve the overlapping original send before changing receivers')
    # Only a positive non-dispatch allows an existing notice to be released.
    # A revised or delivered notice must never be reopened.
    for identifier in report['obligation_ids']:
        notice = _by_id(db, identifier, OBLIGATION)
        value = notice['payload']
        if notice['active'] and value['status'] == 'OPEN' and value['report_id'] == report_id:
            released = {**value, 'report_id': None}
            if (value.get('subject') == 'spot' and (value.get('change') or {}).get('impact') == 'PLAN'
                    and (value.get('decision') or {}).get('object_id') == trading_portfolio.OBJECT_ID):
                # Once this edition is retired it will no longer be in the active outbox.
                # Preserve the exact verified comparison, never a guessed receipt.
                try:
                    plan = trading_portfolio.bound(Entities(db), value['decision'])
                    if _unsent_spot(db, value, plan, [report]):
                        released['unserved_comparison'] = _comparison_identity(value)
                except (Conflict, FileNotFoundError, KeyError, ValueError, TypeError):
                    pass  # Release the notice, but keep the original feedback due.
            _put(db, identifier, notice, released, 'Reassess unserved feedback on the new chat')
    _put(db, report_id, row, report, 'Retire the proven non-dispatch on a full receiver',
         active=False, dependencies=_body_dependency(report))
    db.metadata(key, {'generation': route['generation'] + 1, 'receiver': new, 'first_report_due': True,
                      'retired': [*route['retired'], _channel(current)], 'bound_at': stamp(),
                      'evidence': {'attempt_id': attempt_id, 'proof_digest': fingerprint(encode(proof)),
                                   'request_ref': refs[0], 'reply_ref': refs[1]}}, write=True)
    return {'action': 'BOUND', **receiver(db, destination)}


def _identifier(value, prefix):
    value = _text(value, 'business record identity')
    if not value.startswith(prefix) or not HASH.fullmatch(value[len(prefix):]):
        raise ValueError('invalid report or feedback identity')
    return value


def _by_id(db, value, prefix):
    row = Entities(db).get('DELIVERY', _identifier(value, prefix))
    if row is None:
        raise Conflict('report or feedback record does not exist')
    return row


def _put(db, key, original, payload, reason, *, active=True, dependencies=()):
    moment = stamp()
    if payload.get('status') == 'DELIVERED' and payload.get('decisions'):
        from .trading_outcomes import report_evaluations
        payload = {**payload, 'evaluation': report_evaluations(db, payload)}
    return Entities(db).put({
        'kind': 'DELIVERY', 'object_id': key, 'scope': 'PERSONAL',
        'product': _channel(payload['destination']) if 'destination' in payload else PERSONAL_FEEDBACK,
        'active': active,
        'known_at': moment, 'observed_at': moment, 'payload': payload,
        'change_reason': reason, 'source_ref': payload.get('trigger_ref', key),
        'method_version': db.settings.get('release_id', 'transactional-delivery'),
        'dependencies': list(dependencies),
    }, expected_version=original['version'] if original else 0)


def _body_dependency(value):
    evidence = value.get('feedback_assessment', {}).get('evidence', [])
    return [{'type': 'BLOB', 'digest': value['body_hash'], 'relation': 'FROZEN_REPORT'},
            *({**ref, 'relation': 'FEEDBACK_BASIS'} for ref in evidence)]


def _body(db, value):
    return db.blobs.get(value['body_hash']).decode('utf-8')


def _records(db, destination, *, recorded_through=None):
    channel = _channel(destination)
    rows = db.rows('SELECT object_id FROM entities WHERE kind=%s AND scope=%s AND product IN (%s,%s) AND active=1',
                   ('DELIVERY', 'PERSONAL', channel, PERSONAL_FEEDBACK))
    for row in rows:
        item = Entities(db).get('DELIVERY', row['object_id'])
        if item is not None and (recorded_through is None or item['recorded_ms'] <= recorded_through):
            yield item['payload']


def _last_key(destination):
    return 'trading.reported.' + _channel(destination)


def _edition_key(destination):
    return 'trading.report.edition.' + _channel(destination)


def delayed_readback(report):
    """Keep the native timestamp, but do not backdate a recovered, streamed answer."""
    pending = report.get('unconfirmed')
    receipt = report['receipt']
    if report.get('publication'):
        return {}  # The time is already the actual Page readback.
    native = receipt['assistant']['completed_at']
    if not pending or pending['attempt_id'] != receipt['attempt_id']:
        return {}
    # The platform can replace its completion timestamp as a reply grows.
    # A readback tied to this request or answer remains evidence of a gap,
    # even if the final timestamp moved past the incomplete observation.
    refs = pending.get('record_refs', ())
    if (utc(pending['checked_at']) < utc(native)
            and receipt['request_ref'] not in refs and receipt['assistant']['record_ref'] not in refs):
        return {}
    if utc(receipt['checked_at']) < utc(pending['checked_at']):
        raise Conflict('the completed readback predates the last unconfirmed observation')
    return {'native_completed_at': native, 'last_unconfirmed_at': pending['checked_at'],
            'full_readback_at': receipt['checked_at']}


def _readback_times(report):
    return {'receipt_checked_at': report['receipt']['checked_at'], **delayed_readback(report)}


def receipt_link(report, run_ref, destination):
    """Cite the confirmed reply itself, never its anchor, previous edition or correction target."""
    receipt = report.get('receipt') or {}
    if report.get('publication'):
        return publication.link(report, run_ref, destination)
    reply = receipt.get('assistant') or {}
    target = receipt.get('destination') or {}
    thread = target.get('thread_id')
    message = reply.get('record_ref')
    request = receipt.get('request_ref')
    attempt = report.get('attempt') or {}
    archived = 'artifact_digest' in report
    if (report.get('status') != 'DELIVERED' or report.get('text_match') not in MATCHED_DISPLAYS
            or not thread or (archived and thread != destination['thread_id'])
            or not message or not request or request == message
            or receipt.get('schema') != 'BTC_CLOUD_READBACK_V5' or receipt.get('absence_confirmed') is not False
            or not receipt.get('attempt_id') or reply.get('parent_request_ref') != request
            or reply.get('role') != 'assistant' or reply.get('completed') is not True
            or any(ref not in receipt.get('record_refs', ()) for ref in (request, message))):
        return None
    if archived:
        if receipt['attempt_id'] != report['attempt_id']:
            return None
    else:
        binding = attempt.get('request') or {}
        if (not report.get('run_ref') or message == attempt.get('anchor_ref')
                or report.get('destination') != destination or target != _receiver(report) or binding.get('request_ref') != request
                or any(obj.get('attempt_id') != receipt['attempt_id'] or obj.get('destination') != target
                       for obj in (attempt, binding))):
            return None
    # A non-native reference can still be evidence. Never interpolate it into a URL.
    native = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
    if not all(isinstance(ref, str) and re.fullmatch(native, ref) for ref in (thread, message)):
        return None
    document = report.get('document') or {}
    scope = 'ARCHIVED' if archived else ('CURRENT' if report['run_ref'] == run_ref else 'EARLIER')
    prefix = {'CURRENT': '本轮', 'EARLIER': '早前', 'ARCHIVED': '归档'}[scope]
    kind = {'CORRECTION': '更正稿', 'RISK': '风险稿', 'DAILY': '日报', 'UPDATE': '更新稿'}.get(document.get('purpose'), '报告')
    checked = receipt['checked_at']

    def local(value):
        return utc(value).astimezone(DAY).strftime('%Y-%m-%d %H:%M:%S JST')

    created = '，冻结于 ' + local(report['created_at']) if report.get('created_at') else ''
    url = f'https://chatgpt.com/c/{thread}?messageId={message}'
    return {'report_id': report['report_id'], 'scope': scope, 'run_ref': report.get('run_ref'),
            'request_ref': request, 'record_ref': message, 'checked_at': checked,
            'corrects': document.get('corrects'), 'url': url,
            'markdown': f'[{prefix}{kind}]({url}){created}，核收于 {local(checked)}'}


def confirmed_links(db, refs, run_ref, destination):
    """Resolve only exact attempts confirmed by this run, even when the latest edition changes."""
    links, missing, seen = [], [], set()
    for ref in refs:
        key, attempt = ref['report_id'], ref['attempt_id']
        if key.startswith(REPORT):
            row = Entities(db).get('DELIVERY', key)
            report = row and row['payload']
        else:
            report = db.metadata(_archive_confirmation_key(key, attempt))
        if (not report or report.get('report_id') != key
                or (report.get('receipt') or {}).get('attempt_id') != attempt
                or not (link := receipt_link(report, run_ref, destination))):
            missing.append(key)
        elif link['record_ref'] not in seen:
            links.append(link)
            seen.add(link['record_ref'])
    return {'receipt_links': links, 'unlinked_report_ids': missing}


def displayed_spot_terms(document, report):
    """Recover omitted comparison fields only from this exact, visible holding decision.

    Feedback and later outcome reviews must see the same adopted choice,
    even when its action is in the lead and the reason in the allocation.
    Leave the stored receipt and every already present term unchanged.
    """
    spot = (document.get('allocation_terms') or {}).get('spot') or {}
    joint = document.get('portfolio_conclusion') or {}
    choice = (joint.get('choice') or {}).get('spot') or {}
    if (not choice.get('release_preferences') or document.get('limited') or spot.get('kind') != 'SPOT'
            or 'allocation.spot' in (document.get('pending_review') or {})
            or spot.get('decision') != choice.get('decision')):
        return spot
    missing = {key: choice[key] for key in ('release_preferences', 'also_holding')
               if key not in spot and key in choice}
    if not missing:
        return spot
    refs = [ref for ref in report.get('decisions', ()) if ref.get('object_id') == trading_portfolio.OBJECT_ID]
    if refs != [joint.get('source')] or any(key in spot and spot[key] != value for key, value in choice.items()):
        return spot
    assessments = spot.get('assessments') or {}
    releases = {row['assets'][0]: row['release'] for row in assessments.values()
                if row.get('release') and len(row.get('assets', ())) == 1}
    if releases != choice['release_preferences']:
        return spot
    restored = {**spot, **missing}
    action = trading_portfolio.spot_action(restored)
    section = trading_report.displayed_modules(document).get('allocation', {}).get('spot', '')
    lead = trading_report.portfolio_lead(joint) if joint.get('placement') == 'lead' else ''
    if (not report.get('receipt') or not any(trading_report.exact_passage(s, action) for s in (section, lead))
            or action not in _restore_links(publication.display(report['receipt'])['body'])):
        return spot
    return restored


def publication_notices(db, refs, run_ref, destination, at):
    """A verified page does not depend on authoring the next edition.

    Return only its original notices. Keep unrelated attempts as constraints,
    without exposing report text or granting permission to retry anything.
    """
    links = confirmed_links(db, refs, run_ref, destination)['receipt_links']
    pages = {(link['report_id'], link['request_ref'], link['record_ref']) for link in links
             if link.get('channel') == 'PRIVATE_PAGE'}
    entries = publication.pending(db, destination)
    notices = [item for item in entries if (item['report_id'], item['attempt_id'], item['page_ref']) in pages]
    reconcile = [item for item in _records(db, destination)
                 if 'obligation_id' not in item and item.get('status') not in ('PENDING', 'NOT_SENT_CONFIRMED')]
    return {'receiver': receiver(db, destination)['receiver'], 'notifications': notices,
            'notice_busy': any(item not in notices and item['state'] != 'PENDING' for item in entries),
            'reconcile_report_ids': [item['report_id'] for item in reconcile],
            **_dispatch_constraints(reconcile, destination, at)}


def report_base(db, destination, *, identity_only=False, stored=False):
    """The last modular edition actually displayed at this destination."""
    displayed = db.metadata(_edition_key(destination))
    if displayed is None:
        return None
    if identity_only:
        return {'report_id': displayed['report_id']}
    record = _by_id(db, displayed['report_id'], REPORT)['payload']
    base = {**record['document'], **displayed, **_readback_times(record), 'decisions': record['decisions']}
    if not stored and (edits := trading_report.display_edits(base)):
        base['modules'] = trading_report.displayed_modules(base)
        base['_excerpted_items'] = list(edits)
        base['presentation'] = {k: v for k, v in base['presentation'].items()
                                if k not in ('shorten', 'deduplicated')}
    if 'feedback_assessment' in record:
        base['feedback_assessment'] = record['feedback_assessment']
    if not stored:
        spot = displayed_spot_terms(base, record)
        terms = base.get('allocation_terms') or {}
        if spot and spot != terms.get('spot'):
            base['allocation_terms'] = {**terms, 'spot': spot}
    # The receipt preceding a cutover may have shown the constraints
    # without storing their comparison keys. Recover those facts solely
    # from the exact adopted decision behind the actual display.
    if not stored and base.get('seeded'):
        for subject, terms in base.get('allocation_terms', {}).items():
            if terms.get('kind') != 'TOPUP' or not terms.get('groups') or 'payment' in terms:
                continue
            from .trading_proportional import payment_terms
            for ref in _carried_plans(db, destination, base):
                if ref['object_id'] != trading_decisions.PERSONAL_PREFIX + subject:
                    continue
                shown = Entities(db).get('PLAN', ref['object_id'], version=ref['version'])
                if shown and trading_decisions.binding(shown) == ref:
                    plan = shown['payload']['result'].get('topup') or {}
                    if plan.get('decision_version') == 3 and plan.get('groups', {}).keys() == terms['groups'].keys():
                        base['allocation_terms'] = {**base['allocation_terms'],
                                                    subject: {**terms, 'payment': payment_terms(plan)}}
                break
    return base


def _carried_plans(db, destination, base):
    """Risk-only editions adopt no personal decisions. Follow their actual displayed source."""
    seen = set()
    while not base.get('decisions'):
        seed = base.get('seed_sources')
        if seed:
            refs = []
            if seed.get('portfolio'):
                portfolio = trading_portfolio.bound(Entities(db), seed['portfolio'])
                refs.append(seed['portfolio'])
                refs.extend(portfolio['payload']['decisions'].values())
            if seed.get('hedge_advice'):
                refs.append(seed['hedge_advice'])
            return refs
        key = base.get('base_report_id')
        if not base.get('limited') or not key or key in seen:
            return ()
        seen.add(key)
        prior = _by_id(db, key, REPORT)['payload']
        if prior['status'] != 'DELIVERED' or prior['destination'] != destination:
            return ()
        base = {**prior['document'], 'decisions': prior['decisions']}
    return base['decisions']


def revised_allocations(db, destination, base, review_ref, at):
    """Find retained passages that used the earlier version of this exact valuation condition."""
    objects = Entities(db)
    review = objects.get('REVIEW', review_ref['object_id'], version=review_ref['version'])
    if (not review or trading_decisions.binding(review) != review_ref or review['scope'] != 'PUBLIC'
            or review['known_ms'] > millis(at)):
        raise Conflict('bind the public risk to its original review at the assessment time')
    changed = review['payload']
    if changed.get('impact') != 'REVISE' or not changed.get('revision_required'):
        return []
    def relies_on_prior(terms):
        condition = terms.get('conditions', {}).get(changed['condition_id'])
        if not condition or condition.get('origin') != changed['subject']:
            return False
        previous = condition.get('review_ref')
        return not previous or (previous['object_id'] == review_ref['object_id']
                                and previous['version'] < review_ref['version'])

    # Traverse the links adopted by the displayed edition, not today's portfolio.
    # A source can itself be marked pending while stale dependent passages remain.
    impacted, displayed, portfolio = set(), {}, None
    for ref in _carried_plans(db, destination, base):
        if ref['kind'] == 'PLAN' and ref['object_id'] == trading_portfolio.OBJECT_ID:
            portfolio = trading_portfolio.bound(objects, ref)
            continue
        if ref['kind'] != 'PLAN' or not ref['object_id'].startswith(trading_decisions.PERSONAL_PREFIX):
            continue
        subject = ref['object_id'].removeprefix(trading_decisions.PERSONAL_PREFIX)
        plan = trading_decisions._bound_record(objects, ref)
        displayed[subject] = plan
        if plan['known_ms'] < review['known_ms'] and any(
                relies_on_prior(terms) for name, terms in plan['payload'].get('market_inputs', {}).items()
                if name.startswith('valuation/') and isinstance(terms, dict)):
            impacted.add(subject)
    if portfolio and portfolio['known_ms'] < review['known_ms']:
        adopted = portfolio['payload']
        members = {s for s, plan in displayed.items() if adopted['decisions'].get(s) == trading_decisions.binding(plan)}
        links = [edge for edge in adopted.get('interactions', ())
                 if edge['subject'] in members and edge['depends_on'] in members]
        impacted.update(s for s in members if impacted.intersection(trading_portfolio.linked_sources(links, {s})))
        spot = adopted.get('spot_discipline', {})
        held = {asset for a in spot.get('assessments', {}).values() for asset in a['assets']}
        if held and 'spot' in base['modules']['allocation']:
            for group in trading_accounts.COMMON_EXPOSURES.values():
                if held.intersection(group):
                    held.update(group)
            market = trading_decisions._bound_record(objects, adopted['market'])
            inputs = trading_decisions.market_inputs(db, market, at=datetime.fromtimestamp(portfolio['known_ms'] / 1000, timezone.utc))
            if any(held.intersection(v.get('assets', ())) and relies_on_prior(v)
                   for key, v in inputs.items() if key.startswith('valuation/')):
                impacted.add('spot')
    paths = []
    for subject in base['modules']['allocation']:
        path = 'allocation.' + subject
        if subject not in impacted or path in base['pending_review']:
            continue
        adopted_at = base.get('judgement_times', {}).get(path)
        if not adopted_at or millis(adopted_at) < review['known_ms']:
            paths.append(path)
    return paths


def _check_report_base(db, destination, expected):
    latest = report_base(db, destination, identity_only=True)
    if (latest and latest['report_id']) != expected:
        raise Conflict('a different complete edition was displayed; rebase the changes before dispatch')


def economic_edition(base):
    if not base or not base.get('seeded') or base.get('allocation_method') != trading_decisions.ALLOCATION_METHOD:
        return False
    displayed = trading_report.displayed_modules(base)['allocation']
    measured = base.get('account_assessed_members', ())
    return not any(trading_decisions.account_premise(text, measured=subject in measured)
                   for subject, text in displayed.items()) and not any(
        trading_decisions.policy_reason_gap(terms.get('kind'), {**terms, 'reason': displayed.get(s, '')}, s)
        for s, terms in base.get('allocation_terms', {}).items() if terms.get('kind') in ('MONTHLY', 'POSITION'))


def recovered_account_quotes(db, old, now):
    before = old.get('account_basis') or {}
    prior = (before.get('planning_funds', {}).get('cost_account') or {}).get('positions', {})
    current = (now.get('account_basis', {}).get('planning_funds', {}).get('cost_account') or {}).get('positions', {})
    if not before.get('snapshot') or not (old['result'].get('size_review') or {}):
        return {}
    added = [a for a, r in prior.items() if r.get('priced_cost_quantity') not in (None, '0')
             and r.get('known_unrealized_usd') is None and current.get(a, {}).get('known_unrealized_usd') is not None]
    if not added:
        return {}
    marks = trading_accounts.snapshot(db, before['snapshot']).get('valuation_marks', {})
    recovered = {}
    for asset in added:
        currency = (marks.get(asset) or {}).get('currency')
        if currency and currency != 'USD' and currency not in marks:
            recovered.setdefault(currency + '/USD', []).append(asset)
    return recovered


def corrected_cash_shortfall(db, old, now):
    prior, current = (p['result'].get('size_review') or {} for p in (old, now))
    unit = prior.get('currency')
    if not unit or unit != current.get('currency'):
        return None
    def shortfalls(review):
        return {(s['amount'], f['date']): Decimal(f['balance']) for s in review.get('scenarios', ())
                for f in s.get('after_contributions') or []}
    after = shortfalls(current)
    cleared = any(q < 0 <= after[key] for key, q in shortfalls(prior).items() if key in after)
    pool = current.get('cash_pool')
    if cleared and pool and pool['eligible'] is not None and not prior.get('cash_pool'):
        line = (f"前次资金测算只采用了 {unit} 余额。本次把可调配的 USDC 和 USDT 按 1:1 合计，"
                f"已核可调配资金为 {Decimal(pool['eligible']):,.2f}。")
        return line + '前次据此预计的定投资金缺口应撤回。'
    if not cleared:
        return None
    basis = old.get('account_basis') or {}
    funds = basis.get('planning_funds', {})
    eligible = funds.get('eligible', {}).get(unit)
    if eligible is None or not basis.get('snapshot'):
        return None
    spot = trading_accounts.snapshot(db, basis['snapshot']).get('scopes', {}).get('main_spot', {})
    token = spot.get('view', {}).get('balances', {}).get('LD' + unit) or {}
    if (spot.get('status') != 'CURRENT' or Decimal(token.get('free', '0')) <= Decimal(eligible)
            or not funds.get('eligible_as_of', {}).get(unit)
            or millis(spot['as_of']) <= millis(funds['eligible_as_of'][unit])):
        return None
    return '前次测出的定投资金缺口沿用了较早的活期余额。当时已确认的可赎回份额已超过该数，本次已按更新后的可调配资金重算。'


def _planning_correction(base, portfolio, original, visible):
    """Correct a payment gate in the actual edition, once a new decision has superseded it."""
    old = original['payload']
    current = portfolio['payload']['choice']['members']
    prior = old.get('choice', {}).get('members', {})
    pool = old.get('cash_pool', {})
    members = [s for s, row in current.items() if row.get('kind') == 'MONTHLY'
               and row.get('planning_status') and prior.get(s, {}).get('kind') == 'MONTHLY'
               and 'planning_status' not in prior[s] and prior[s].get('planned_date') == row.get('planned_date')]
    if not members:
        return None
    lead = trading_report.portfolio_lead(base['portfolio_conclusion'])
    affected = [s for s in members if trading_decisions.payment_gate(visible.get(s))]
    if trading_decisions.payment_gate(lead):
        affected = members
    elif affected:
        # A common restriction may appear once after repeated member text
        # is merged. Include the affected peers sharing that dated premise.
        days = {prior[s].get('planned_date') for s in affected}
        affected = [s for s in members if s in affected or
                    (prior[s].get('planned_date') in days and prior[s].get('funding_unverified'))]
    else:
        # Distinguish genuine uncertainty about the capital source from
        # an older decision that discarded identified planning principal.
        principal = pool.get('planning_eligible')
        if principal is None:
            return None
        left = Decimal(principal) - Decimal(pool.get('outstanding', '0'))
        for day, amount in sorted((pool.get('scheduled_dates') or {}).items()):
            left -= Decimal(amount)
            if left >= 0:
                affected.extend(s for s in members if prior[s].get('planned_date') == day
                                and prior[s].get('funding_unverified') and visible.get(s)
                                and re.search('到账|到款|可赎', visible[s]))
        if not affected:
            return None
    return {'report_id': base['report_id'], 'subjects': affected or members, 'policy_scope': True,
            'planning_correction': True, 'joint_conclusion': True,
            'reason': '此前将原币到账当成定投规划的前提，现撤回这一限制。按政策和现有资金规划各组金额，'
                      '不推断此前建议是否执行。实际付款时再核赎回、换汇和到账条件。'}


def _wallet_correction(db, base, portfolio, original, visible):
    """Correct the original display using only the snapshot cited on that edition."""
    from .trading_quality import wallet_conflicts
    objects = Entities(db)
    old = original['payload']
    current = (portfolio['payload'].get('spot_discipline') or {}).get('assessments') or {}
    covered = {a for row in current.values() for a in row.get('assets', ())}
    if not covered or not old.get('spot_discipline'):
        return None
    members = {}
    for subject, ref in old.get('decisions', {}).items():
        record = objects.get('PLAN', ref['object_id'], version=ref['version'])
        if record and trading_decisions.binding(record) == ref:
            members[subject] = record['payload']
    problems = wallet_conflicts(old, members)
    passages = (visible.get('spot') or '', *trading_report.spot_lead_passages(base))
    affected = [asset for asset, row in problems.items() if asset in covered and
                any(text and trading_report.exact_passage(passage, text) for passage in passages
                    for text in (row.get('report_impact'), row.get('reason')))]
    if not affected:
        return None
    return {'report_id': base['report_id'], 'subjects': [], 'joint_conclusion': True,
            'policy_scope': True, 'wallet_correction': sorted(affected),
            'reason': '此前对 ' + '、'.join(sorted(affected)) + ' 的判断误用了钱包分布，撤回该依据。'
                      '原报告所引账户快照显示全部余额在现货账户且可用。可用量不代表可按当时价格全部卖出或已成交。'}


def _financing_correction(db, base, portfolio, original, visible):
    """Only correct a displayed comparison whose own interim PDF already contained the issue."""
    old, new = original['payload'], portfolio['payload']
    if not old.get('market') or old['market'] != base.get('public_market') or old['market'] == new.get('market'):
        return
    objects = Entities(db)

    def products(ref):
        record = objects.get('DECISION', ref['object_id'], version=ref['version'])
        if not record or trading_decisions.binding(record) != ref:
            return {}
        values = record['payload']['result'].get('valuations') or {}
        result = {}
        for item in values.values():
            assets = item.get('assets') or []
            if len(assets) != 1 or assets[0] not in ('MINIMAXB', 'ZHIPUB'):
                continue
            test = (item.get('value_drivers') or {}).get('operating_test') or {}
            source = (test.get('statement') or {}).get('source')
            if source and source in item.get('evidence', ()):
                result[assets[0]] = test
        return result

    before, after = products(old['market']), products(new['market'])
    changed = {}
    for asset in before.keys() & after.keys():
        a, b = before[asset], after[asset]
        cash = b.get('post_period')
        if (not cash or a.get('post_period') or a.get('period_end') != b.get('period_end')
                or not a.get('balance_stress') or a.get('source') != b.get('source')):
            continue
        # A later disclosure or an amendment is new research. Only an
        # omission from the identical original calls for a correction.
        digests = [t['statement']['source'].get('digest', '').removeprefix('sha256:') for t in (a, b)]
        if any(not HASH.fullmatch(d) or not db.one('SELECT digest FROM blobs WHERE digest=%s', (d,))
               for d in digests):
            continue
        x, y = map(db.value, digests)
        if (x['url'] != y['url'] or json.loads(x['content'])['pdf_sha256'] != json.loads(y['content'])['pdf_sha256']):
            continue
        changed[asset] = cash
    if not changed:
        return
    affected, covered = [], set()
    for subject, ref in old.get('decisions', {}).items():
        displayed = visible.get(subject, '')
        if (subject not in new.get('decisions', {}) or ref not in base.get('decisions', ())
                or not re.search('融资|稀释|续航|资金缺口|现金缺口|现金消耗', displayed)
                or re.search('配售|可转债|转股', displayed)):
            continue
        member = objects.get('PLAN', ref['object_id'], version=ref['version'])
        if not member or trading_decisions.binding(member) != ref:
            continue
        policy = member['payload']['policy']
        names = set(policy.get('weights') or {}) & changed.keys()
        if policy.get('kind') == 'MONTHLY' and names:
            covered.update(names)
            affected.append(subject)
    if not covered:
        return
    details = []
    for asset in sorted(covered):
        row = changed[asset]
        label = 'MiniMax' if asset == 'MINIMAXB' else '智谱'
        dilution = Decimal(row['ownership_reduction_pct'])
        net = Decimal(row['placement_net_hkd']) / 100000000
        details.append(f"{label}配售净募约 {net:.2f} 亿港元，原股东持股比例相对下降约 {dilution:.2f}%")
    note = 'MiniMax 的可转债另按预留本金与转股分别比较。' if 'MINIMAXB' in covered else ''
    return {'report_id': base['report_id'], 'subjects': sorted(affected), 'policy_scope': True,
            'joint_conclusion': True, 'financing_correction': sorted(covered),
            'reason': '上份对融资压力的比较漏计了同份披露内期后已完成的融资。' + '。'.join(details) + '。' + note +
                      '期末静态缺口不能直接当作当前资金缺口，融资也不等于经营回款。'}


def _edition_correction(db, base, portfolio, market):
    if not base or not portfolio or portfolio['payload']['market'] != market:
        return None
    visible = trading_report.displayed_modules(base)['allocation']
    earlier = {r['object_id']: r for r in base.get('decisions', ())}
    objects = Entities(db)
    affected = []
    account_corrections = []
    unconfirmed = set()
    for subject, ref in portfolio['payload']['decisions'].items():
        terms = base.get('allocation_terms', {}).get(subject, {})
        kind = terms.get('kind')
        passage = visible.get(subject, '')
        policy_gap = trading_decisions.policy_reason_gap(kind, {**terms, 'reason': passage}, subject)
        scoped_spot = subject in base.get('account_assessed_members', ()) and kind in {'MONTHLY', 'OPPORTUNITY'}
        check_cost = bool(kind == 'TOPUP' and passage)
        if not (policy_gap or scoped_spot or check_cost):
            continue
        old_ref = earlier.get(ref['object_id'])
        if not old_ref:
            continue
        prior = objects.get('PLAN', ref['object_id'], version=old_ref['version'])
        current = objects.get('PLAN', ref['object_id'], version=ref['version'])
        if not prior or trading_decisions.binding(prior) != old_ref or not current or trading_decisions.binding(current) != ref:
            continue
        old, now = prior['payload'], current['payload']
        if trading_decisions.assessment_gap(now) or old['policy']['kind'] != kind:
            continue
        if check_cost:
            old_funds = old.get('account_basis', {}).get('planning_funds', {})
            account_ref = old.get('account_basis', {}).get('snapshot')
            old_pool = old_funds.get('pool') or {}
            if account_ref:
                original = trading_accounts.snapshot(db, account_ref)
                from .binance_ledger import portfolio_holding
                prior_positions = old_funds.get('cost_account', {}).get('positions', {})
                invalid = [asset for asset, row in original.get('web', {}).get('overview', {}).get('assets', {}).items()
                           if asset not in trading_accounts.STABLECOINS
                           and prior_positions.get(asset, {}).get('quantity') is not None
                           and (original.get('bot_holdings', {}).get(asset) or
                                portfolio_holding(asset, row, original['scopes'].get('main_spot', {})))['quantity'] is None]
                if invalid:
                    return {'report_id': base['report_id'], 'subjects': [subject], 'policy_scope': True,
                            'accounting_correction': True, 'joint_conclusion': True,
                            'reason': '上份实收所绑定的账户已有更新组件与旧总量冲突，但仍按旧 '
                                      + '、'.join(sorted(invalid)) + ' 数量计算持仓及风险。须撤回受影响的数量和情景金额，'
                                      '按当前已核总量及成交重新比较持有、减持与保护；未对齐部分明确待核，不能把旧数继续当当前持仓。'}
            if account_ref and old_pool.get('observation_basis') != 'AVAILABLE_WALLETS_V2':
                original = trading_accounts.snapshot(db, account_ref)
                corrected = trading_accounts.planning_funds(original, {}).get('pool', {})
                before, after = old_pool.get('eligible'), corrected.get('eligible')
                if before is not None and after is not None and Decimal(before) > Decimal(after):
                    return {'report_id': base['report_id'], 'subjects': [subject], 'policy_scope': True,
                            'accounting_correction': True,
                            'reason': '此前可调配金额包含可赎额度待核的份额或过时余额。按原账户快照重算，'
                                      '同一观察批次可确认的 USDC+USDT 为 ' + after + '，原列 ' + before +
                                      '。须撤回原下限，按当前已核资金重新说明预留和追加；历史完整余额仅作对照。'}
            review = now['result'].get('size_review') or {}
            if (old_funds.get('floating_pnl_usd') and 'cost_account' not in old_funds
                    and review.get('account_known_unrealized_usd') is not None):
                return {'report_id': base['report_id'], 'subjects': [subject], 'policy_scope': True,
                        'reason': '上份实收补仓决定使用了资产页显示的盈亏。本次已按实际成交、费用和可核实的存量成本重新评估金额。'}
            from .trading_proportional import value_corrections
            recovered = recovered_account_quotes(db, old, now)
            corrections = value_corrections(terms.get('groups') or {}, old['result'].get('topup') or {},
                                            now['result'].get('topup') or {}, passage)
            old_cost = old_funds.get('cost_account') or {}
            new_cost = (now.get('account_basis') or {}).get('planning_funds', {}).get('cost_account') or {}
            reward = new_cost.get('booked_cash_results', {}).get(REALTIME_REWARD) or {}
            old_rwusd = old_cost.get('booked_cash_results', {}).get('RWUSD - Distribution') or {}
            new_rwusd = new_cost.get('booked_cash_results', {}).get('RWUSD - Distribution') or {}
            if ('已核利息、分红' in visible.get('cash', '') and old_rwusd.get('unpriced') and new_rwusd.get('original') == old_rwusd.get('original')
                    and new_rwusd.get('unpriced') == 0):
                corrections.append('上份实收的收益净额未含可折算的 RWUSD 派息。本次按当时每份可赎 1 USDC '
                                   '及同期美元汇率补计。')
            if ('已核利息、分红' in visible.get('cash', '') and old_cost.get('as_of') and reward.get('first_at')
                    and utc(reward['first_at']) <= utc(old_cost['as_of'])
                    and REALTIME_REWARD not in old_cost.get('booked_cash_results', {})):
                corrections.append('上份实收的收益合计遗漏了直接累积在活期持仓里的实时收益。本次按逐日原件补计，并与发至现货的阶梯奖励核重。')
            if recovered and ('浮盈亏' in visible.get('cash', '') or '净浮' in passage):
                details = '，'.join(pair + ' 涉及的' + '、'.join(sorted(assets)) for pair, assets in sorted(recovered.items()))
                corrections.append('上份实收的已核浮盈亏缺少美元折算。本次补齐 ' + details + ' 持仓估值，并重新比较了补仓金额。')
            cash_change = corrected_cash_shortfall(db, old, now)
            shown_funding = passage + visible.get('cash', '') + (base.get('portfolio_conclusion') or {}).get('text', '')
            if cash_change and re.search(r'缺口|不足|不够|短缺', shown_funding):
                corrections.append(cash_change)
            old_size = old['result'].get('size_review') or {}
            if old_size.get('scenarios'):
                from .trading_topup import check_cash_claim
                try:
                    check_cash_claim(passage, old_size)
                    headline = base.get('portfolio_conclusion') or {}
                    if headline.get('placement') != 'members':
                        check_cash_claim(headline.get('text'), old_size, joint=True)
                except Conflict:
                    corrections.append('上份实收对整组补仓相对持币的回报方向表述有误。请按原轮同期限净差额说明正确的排序及本轮安排。')
            if ('需对齐' in passage and old_size.get('common_horizon') and old_size.get('horizon_days') and not old_size.get('valuation_gaps')
                    and old_size.get('cash_rate_type') == 'MARGINAL' and old_size.get('cost_pct') is not None
                    and old_size.get('cash_comparison_gap') and not review.get('cash_comparison_gap')
                    and any(s.get('advantage_vs_cash') is not None and Decimal(s['amount']) > 0
                            for s in review.get('scenarios', ()))):
                corrections.append('上份实收的方案比较漏列了缩额和原额相对持币的金额差。本轮把现金与整组估值绑定到同一个冻结持有期，列出各档净差额。')
            if (re.search('年利率|年化|持币收益|活期收益', passage) and old_size.get('cash_rate_type') == 'UPPER_BOUND' and old_size.get('cash_return_pct') is not None
                    and 'cash_return_upper_pct' in review):
                corrections.append('上份实收把活期展示的最高年利率用于整笔补仓金额。该数只表示上限，本次按可赎本金所在档位重新比较持币收益。'
                                   if review.get('cash_rate_type') == 'MARGINAL' else
                                   '上份实收把活期展示的最高年利率用于整笔补仓金额。实际档位尚待核实，原文的持币收益和净差额须按上限情景理解。')
            if corrections:
                affected.append(subject)
                account_corrections.extend(corrections)
        # Correct the original statement against the assets observable when the recipient first saw it.
        if scoped_spot:
            original = trading_accounts.adopted_spot_view(db, old)
            asset = trading_accounts.unbacked_spot(original, [passage])
            if asset:
                present = trading_accounts.adopted_spot_view(db, now)
                claims = trading_accounts.member_claims(now['result'], now.get('account_basis', {}).get('assessment'))
                if trading_accounts.unbacked_spot(present, claims) is None:
                    unconfirmed.add(asset)
                    affected.append(subject)
                continue
        if not policy_gap:
            continue
        same_scope = (old['result'].get('planned_date') and old['result']['planned_date'] == now['result'].get('planned_date')
                      if kind == 'MONTHLY' else old['result'].get('unit_assessment'))
        if same_scope:
            affected.append(subject)
    conclusion = base.get('portfolio_conclusion') or {}
    joint_ref = conclusion.get('source')
    joint_error = False
    if (not base.get('limited') and joint_ref and joint_ref in base.get('decisions', ())
            and trading_decisions.binding(portfolio) != joint_ref and joint_ref['object_id'] == portfolio['object_id']):
        original = objects.get('PLAN', joint_ref['object_id'], version=joint_ref['version'])
        if original and trading_decisions.binding(original) == joint_ref and original['version'] < portfolio['version']:
            wallet = _wallet_correction(db, base, portfolio, original, visible)
            financing = _financing_correction(db, base, portfolio, original, visible)
            if wallet and financing:
                return {**wallet, **financing, 'reason': wallet['reason'] + financing['reason']}
            if wallet or financing:
                return wallet or financing
    if (not base.get('limited') and portfolio['payload'].get('cash_pool') and joint_ref
            and joint_ref in base.get('decisions', ()) and trading_decisions.binding(portfolio) != joint_ref
            and not trading_decisions.single_currency_funding(portfolio['payload']['conclusion'])):
        original = objects.get('PLAN', joint_ref['object_id'], version=joint_ref['version'])
        if original and trading_decisions.binding(original) == joint_ref and original['payload'].get('cash_pool'):
            if correction := _planning_correction(base, portfolio, original, visible):
                return correction
            wrong_lead = trading_decisions.single_currency_funding(trading_report.portfolio_lead(conclusion))
            wrong_members = [s for s, v in base.get('allocation_terms', {}).items() if v.get('kind') in ('MONTHLY','TOPUP')
                             and trading_decisions.single_currency_funding(visible.get(s))]
            if wrong_lead or wrong_members:
                return {'report_id': base['report_id'], 'subjects': list(dict.fromkeys(wrong_members + affected)),
                        'joint_conclusion': wrong_lead, 'policy_scope': True,
                        'reason': '上份实收把资金覆盖写成了同币要求。定投和补仓共用可调配的 USDC 与 USDT，按面额 1:1 合计后统一预留。' +
                                  ''.join(account_corrections)}
    if account_corrections:
        return {'report_id': base['report_id'], 'subjects': list(dict.fromkeys(affected)), 'policy_scope': True,
                'reason': ''.join(account_corrections)}
    if not affected and not base.get('limited') and joint_ref and joint_ref in base.get('decisions', ()):
        # Judge a displayed joint claim against the members it cited, within the same scheduled period.
        same_period = True
        past = {}
        for subject, ref in portfolio['payload']['decisions'].items():
            origin = earlier.get(ref['object_id'])
            record = objects.get('PLAN', ref['object_id'], version=origin['version']) if origin else None
            if not record or trading_decisions.binding(record) != origin:
                same_period = False
                break
            if record['payload']['policy']['kind'] == 'MONTHLY':
                now = objects.get('PLAN', ref['object_id'], version=ref['version'])
                if not now or record['payload']['result'].get('planned_date') != now['payload']['result'].get('planned_date'):
                    same_period = False
                    break
            past[subject] = record
        if same_period and past:
            gap = trading_decisions.joint_reason_gap(conclusion['text'], past)
            joint_error = bool(gap and gap != trading_decisions.SHARED_FUNDING_REASON)
    if affected or joint_error:
        reason = ('上份实收把计划配置或产品单位写成已有的 ' + '、'.join(sorted(unconfirmed)) +
                  ' 持仓或占比。请按原快照核实同一底层资产的合计敞口、估值分母及计划新增。' if unconfirmed else
                  '上份实收的配置说明写入了该项政策和正式决定未采纳的安排。请按当前决定向原目的地更正。')
        return {'report_id': base['report_id'], 'subjects': affected, 'policy_scope': True,
                'joint_conclusion': joint_error, 'reason': reason,
                **({'unconfirmed_spot': sorted(unconfirmed)} if unconfirmed else {})}
    # An earlier edition appended the full internal scenario to the reader's adopted conclusion.
    # Check the actual delivered source and its recorded presentation before requesting a correction.
    topups = [s for s, term in base.get('allocation_terms', {}).items() if term.get('kind') == 'TOPUP' and s in visible]
    if topups and joint_ref and joint_ref in base.get('decisions', ()) and conclusion.get('reason'):
        original = objects.get('PLAN', joint_ref['object_id'], version=joint_ref['version'])
        if (original and trading_decisions.binding(original) == joint_ref
                and original['payload']['primary'] == conclusion['reason']
                and conclusion['reason'] not in conclusion['text']):
            return {'report_id': base['report_id'], 'subjects': topups, 'policy_scope': True, 'joint_conclusion': True,
                    'reason': '上份实收将用于复评整组补仓的内部情景附在了首屏。请按正式组合结论交付当前安排。'}
    return missing_monthly_comparison(db, base, portfolio, market)


def _spot_timing_correction(db, base):
    """Recheck a claimed *first* alignment against its exact earlier closed interval."""
    from datetime import timedelta
    from . import trading
    text = base.get('correction_reason') or ''
    if not base.get('corrects') or base.get('corrects') != base.get('base_report_id') or 'JST' not in text:
        return
    compact = re.sub(r'\s+', '', text)
    claim = re.search(r'(?<!\d)(\d{1,2})[:：](\d\d)(?:JST)?(?:之|以)?后(?:的)?'
                      r'(?:短窗|最后)?(?:5分钟|五分钟)?才(?:首次|出现|开始)?(?:双计价|两计价)?'
                      r'(?:同向|共同|同步|均)(净买|净卖|转正|转负)?', compact)
    if not claim or 'USDC' not in compact or 'USDT' not in compact or 'UTC' in compact:
        return
    source = Entities(db).get('DELIVERY', base['corrects'])
    if not source:
        return
    report = source['payload']
    if (report.get('status') != 'DELIVERED' or report.get('text_match') not in MATCHED_DISPLAYS
            or not report.get('run_ref')):
        return
    snap = db.metadata(trading.material_key(report['run_ref'])) or {}
    review = snap.get('market_review') or {}
    market = (report.get('document') or {}).get('public_market')
    if (not market or market != review.get('public_market') or market != snap.get('market_binding')
            or not snap.get('public_cutoff') or not review.get('assessed_at') or not review.get('evidence')):
        return
    end = utc(snap['public_cutoff']).astimezone(DAY)
    if (int(claim[1]), int(claim[2])) != (end.hour, end.minute):
        return
    # Do not import a later price, another run's source, or an unbound retrieval.
    verdict = db.value(market['digest'])['payload']['result']
    _, pairs = trading.spot_claim_check(db, snap, review['evidence'], verdict, review['assessed_at'])
    if not all(key in pairs for key in ('60m', '5m')):
        return
    hour, last = ([Decimal(pairs[key][q]) for q in ('USDT', 'USDC')] for key in ('60m', '5m'))
    if (last[0] * last[1] <= 0 or hour[0] * hour[1] >= 0
            or (claim[3] and (claim[3] in ('净买', '转正')) != (last[0] > 0))):
        return
    start, short = end - timedelta(hours=1), end - timedelta(minutes=5)
    # A bare clock can refer to another day. Require the actual full hour
    # beside the correction, not a time mentioned elsewhere in the note.
    named = rf'(?<!\d)0?{start.hour}(?::00)?[–—至到-]0?{end.hour}(?::00)?JST'
    if end.minute or not re.search(named, re.split(r'[。；]', compact[:claim.start()])[-1]):
        return
    direction = '净买' if last[0] > 0 else '净卖'
    return {'report_id': base['report_id'], 'subjects': [], 'policy_scope': True, 'spot_timing': True,
            'reason': f'上一版把两种计价同向的时间写晚了。{short:%m月%d日 %H:%M}–{end:%H:%M} JST '
                      f'已同为{direction}，主动净额分别为 {last[0]:+,.2f} USDT、{last[1]:+,.2f} USDC。'
                      f'{start:%H:%M}–{end:%H:%M} JST 整小时仍一买一卖。短窗不能代表整小时。'}


_RATE_OMISSION = '上份实收缺少当时的政策定价对现买与留存排序的影响。'
_CORRECTION_REQUEST = '请向原目的地交付更正。'


def _same_rate_cutoff(prior, rate):
    """The later analysis must concern an actual price in the earlier basket."""
    inputs = prior['payload'].get('market_inputs', {})
    if not rate or 'rate_expectation' in inputs:
        return False
    cutoff = millis(rate['as_of'])
    assets = set(prior['payload']['policy'].get('weights', ())).intersection(rate['assets'])
    return cutoff <= prior['known_ms'] and any(
        key.startswith('valuation/') and assets.intersection(value.get('assets', ()))
        and (value.get('reference_mark') or {}).get('observed_ms') == cutoff
        for key, value in inputs.items())


def _priced_at_cutoff(db, prior, rate):
    # A dated sensitivity, a failed lookup or a policy effective date cannot
    # establish that an earlier decision omitted a known market price.
    from . import trading_macro
    if not _same_rate_cutoff(prior, rate) or not rate.get('fed_funds'):
        return False
    future = rate['fed_funds']
    if not future.get('known_at') or millis(future['known_at']) > millis(rate['as_of']):
        return False
    try:
        trading_macro.check_rate_quote(db, rate)
    except ValueError:
        return False
    for row in trading_macro.rate_clocks(db, rate)['sources']:
        if row['source'] not in (future['price_source'], future['effr_source']):
            continue
        if (row['status'] != 'RECEIVED_BY_CUTOFF'
                or (row.get('observed_at') and millis(row['observed_at']) > millis(rate['as_of']))
                or (row['source'] == future['price_source'] and row['observed_after_quote'])):
            return False
    return True


def _rate_timing_correction(db, base):
    """Retract a confirmed false attribution without rolling back the current decision."""
    from . import trading_macro
    original = base.get('corrects')
    proof = base.get('feedback_assessment') or {}
    claim = re.sub(r'\s+', '', base.get('correction_reason') or '')
    if (not original or original != base.get('base_report_id') or base.get('purpose') != 'CORRECTION'
            or proof.get('recorded_by') != 'ASSESS_FEEDBACK' or proof.get('purpose') != 'CORRECTION'
            or proof.get('reason') != _RATE_OMISSION + _CORRECTION_REQUEST
            or proof.get('report_id') != base.get('report_id')
            or any(proof.get(k) != original for k in ('event_ref', 'base_report_id', 'correction_of'))
            or not re.search(r'(?:^|[。；])(?:第\d+版|上(?:一)?(?:份|版)|前稿)(?:遗漏|漏写|漏报|缺少)'
                             r'[^。；，]{0,48}政策(?:计价|定价)', claim)):
        return
    objects = Entities(db)
    editions = []
    for rid in (original, base['report_id']):
        row = objects.get('DELIVERY', rid)
        item = row and row['payload']
        if (not item or item.get('status') != 'DELIVERED' or item.get('text_match') not in MATCHED_DISPLAYS):
            return
        editions.append(item)
    first, second = editions
    if (first['destination'] != second['destination'] or second.get('feedback_assessment') != proof
            or second['document'].get('correction_reason') != base['correction_reason']
            or second['document'].get('corrects') != original):
        return

    def member(edition, subject):
        oid = trading_decisions.PERSONAL_PREFIX + subject
        ref = next((r for r in edition['decisions'] if r['object_id'] == oid and r['kind'] == 'PLAN'), None)
        plan = ref and objects.get('PLAN', oid, version=ref['version'])
        if (plan and trading_decisions.binding(plan) == ref and plan['payload']['policy']['kind'] == 'MONTHLY'
                and plan['payload']['market'] == edition['document']['public_market']):
            return plan

    affected, receipts, prior_times = [], [], []
    for subject, terms in second['document'].get('allocation_terms', {}).items():
        if terms.get('kind') != 'MONTHLY':
            continue
        before, after = member(first, subject), member(second, subject)
        if not before or not after:
            return
        old, new = before['payload']['result'], after['payload']['result']
        rate = after['payload'].get('market_inputs', {}).get('rate_expectation')
        if (not _same_rate_cutoff(before, rate) or not new.get('comparison_at_price')
                or old.get('decision') == 'UNRESOLVED' or not old.get('planned_date')
                or old['planned_date'] != new.get('planned_date') or old.get('month') != new.get('month')):
            continue
        clocks = trading_macro.rate_clocks(db, rate)['sources']
        if (rate.get('fed_funds') or not clocks or any(
                row['status'] != 'LATER_RECEIPT' or millis(row['received_at']) <= before['known_ms']
                for row in clocks)):
            return
        affected.append(subject)
        receipts.extend(utc(row['received_at']) for row in clocks)
        prior_times.append(before['known_ms'])
    if not affected or int(min(receipts).timestamp() * 1000) <= max(prior_times):
        return
    first_seen = min(receipts).astimezone(DAY)
    prior_at = datetime.fromtimestamp(max(prior_times) / 1000, DAY)
    return {'report_id': base['report_id'], 'subjects': affected, 'policy_scope': True, 'rate_timing': True,
            'reason': '撤回上一版对前稿遗漏政策计价的认定。'
                      f'前稿在{prior_at:%m月%d日 %H:%M} JST作出判断，'
                      f'上一版所引利率资料最早于{first_seen:%m月%d日 %H:%M} JST取得。'
                      '这些资料无法还原估值时市场已计入的政策变化。本次仅纠正这项归因。'}


def _scenario_scope_correction(db, base):
    """A valuation note never proves which legs produced a displayed delta."""
    if not base.get('report_id') or not base.get('public_market') or base.get('limited'):
        return
    lines = trading_report.displayed_modules(base)['allocation']
    if not any('只比较可估值部分。' in line for line in lines.values()):
        return
    from .trading import destination
    objects = Entities(db)
    row = objects.get('DELIVERY', base['report_id'])
    report = row and row['payload']
    if (not report or report.get('status') != 'DELIVERED' or report.get('text_match') not in MATCHED_DISPLAYS
            or report.get('destination') != destination(db) or report.get('decisions') != base.get('decisions')
            or report.get('document', {}).get('public_market') != base['public_market']
            or trading_report.displayed_modules(report['document'])['allocation'] != lines):
        return
    members = []
    for ref in report['decisions']:
        if ref['kind'] != 'PLAN' or not ref['object_id'].startswith(trading_decisions.PERSONAL_PREFIX):
            continue
        name = ref['object_id'].removeprefix(trading_decisions.PERSONAL_PREFIX)
        if '只比较可估值部分。' not in lines.get(name, ''):
            continue
        record = objects.get('PLAN', ref['object_id'], version=ref['version'])
        if (record and trading_decisions.binding(record) == ref and record['payload'].get('subject') == name
                and record['payload'].get('market') == base['public_market']):
            members.append(record['payload'])
    issues = trading_report.monthly_scope_issues(report['document'], members)
    if issues:
        return {'report_id': base['report_id'], 'subjects': list(issues), 'policy_scope': True,
                'scenario_scope': True, 'reason': ''.join(issues.values())}


def allocation_correction(db, base, portfolio, market):
    due = _edition_correction(db, base, portfolio, market)
    if not base or not portfolio or portfolio['payload']['market'] != market:
        return due
    if base.get('public_market') != market:
        for check in (_spot_timing_correction, _rate_timing_correction, _scenario_scope_correction):
            timing = check(db, base)
            if not timing:
                continue
            if not due:
                due = timing
            elif due.get('report_id') == timing['report_id']:
                due = {**timing, **due, 'subjects': list(dict.fromkeys(due['subjects'] + timing['subjects'])),
                       'reason': timing['reason'] + due['reason'].removesuffix(_CORRECTION_REQUEST)}
    if due:
        return due
    prior_id = base.get('base_report_id')
    if (not base.get('account_assessed_members') or not isinstance(prior_id, str) or not prior_id.startswith(REPORT)
            or base.get('corrects') == prior_id):
        return None
    # An ordinary update can contain repaired wording without ever notifying the reader of the original error.
    # Recover the omitted notice from the actual parent edition, keeping the latest receipt as the editing baseline.
    prior = Entities(db).get('DELIVERY', prior_id)
    if not prior or prior['payload']['status'] != 'DELIVERED':
        return None
    original = prior['payload']
    document = original.get('document') or {}
    if not document.get('account_assessed_members'):
        return None
    previous = {**document, 'report_id': prior_id, 'decisions': original['decisions']}
    missed = _edition_correction(db, previous, portfolio, market)
    if missed and (missed.get('accounting_correction') or missed.get('planning_correction')
                   or missed.get('wallet_correction') or missed.get('financing_correction')):
        return missed
    if missed and missed.get('unconfirmed_spot'):
        return {**missed, 'reason': '此前实收将计划配置或产品单位表述为已有的 ' + '、'.join(missed['unconfirmed_spot']) +
                ' 持仓或占比。请向原收件方说明所引快照支持的合计敞口、估值范围和该组计划新增。'}
    return None


def matches_spot_risk_review(review, base, portfolio):
    return bool(review and base and portfolio
                and review['base_report_id'] == base['report_id']
                and review['portfolio'] == trading_decisions.binding(portfolio))


PORTFOLIO_RISK = 'portfolio-risk'


def response_update(db, target, base, portfolio, market):
    """Only a change of the actual published risk judgement mandates an update here."""
    seen = set()
    while base and base.get('limited'):
        key = base.get('base_report_id')
        if not key or key in seen:
            return None
        seen.add(key)
        prior = _by_id(db, key, REPORT)['payload']
        if prior['status'] != 'DELIVERED' or prior['destination'] != target:
            return None
        base = {**prior['document'], 'report_id': key, 'decisions': prior['decisions']}
    if (not base or not portfolio or not base.get('report_id')
            or portfolio['payload']['market'] != market
            or portfolio['payload'].get('allocation_method') != trading_decisions.ALLOCATION_METHOD):
        return None
    joint = base.get('portfolio_conclusion') or {}
    old, new = joint.get('choice') or {}, portfolio['payload'].get('choice') or {}
    if ('response_needed' not in old or 'response_needed' not in new
            or old['response_needed'] is new['response_needed']
            or joint.get('source') not in base.get('decisions', ())
            or trading_report.response_text(old) not in trading_report.portfolio_lead(joint)):
        return None
    return {'base_report_id': base['report_id'], 'portfolio': trading_decisions.binding(portfolio),
            'before': old['response_needed'], 'after': new['response_needed'],
            'impact': trading_report.response_text(new)}


def _monthly_premise(result):
    # Ignore a fresh quotation or a rewording of the very same premise.
    case = result.get('case_basis') or {}
    priced = result.get('comparison_at_price') or result.get('unranked_comparison') or {}
    mix = priced.get('paths', {}).get('research', {}).get('assets', {})
    ranked = trading_decisions.monthly_alternatives(result)
    # A cost or settlement caveat may be repeated or omitted without
    # changing the legs we can value. Retain its text for risk review.
    study = priced.get('reference_scenarios') or {}
    unpriced = None
    if (study.get('period') and not study.get('gap') and isinstance(study.get('unpriced'), list)
            and study.get('covered_weight_pct') is not None):
        unpriced = sorted(study['unpriced'])
    gap = bool(priced.get('gap') or study.get('gap')) if unpriced is None else bool(unpriced)
    return {'source': case.get('source'), 'state': case.get('state'),
            'account_constraint': (result.get('account_constraint') or {}).get('kind'),
            'has_gap': gap, 'unpriced': unpriced, 'research_mix': mix, **ranked}


def displayed_basket_terms(base, subject):
    """The comparison side of a notice. Never an input for sizing, watch renewal or reuse."""
    if not base or not base.get('seeded'):
        return None
    groups = ((base.get('allocation_terms') or {}).get(subject) or {}).get('groups')
    if not groups or not trading_report.displayed_modules(base)['allocation'].get(subject):
        return None
    from .trading_proportional import comparable_group
    fields = ('label', 'thesis', 'direction', 'value', 'execution', 'constraints')
    return {'report_id': base['report_id'], 'receipt_checked_at': base['receipt_checked_at'],
            'groups': {k: {f: x for f, x in comparable_group(v).items() if f in fields}
                       for k, v in groups.items()}}


def basket_change(base, member):
    payload = member['payload']
    update = trading_decisions.basket_update(base, payload)
    if not update or not base.get('report_id'):
        return None
    subject = payload['subject']
    before = trading_report.displayed_modules(base)['allocation'].get(subject)
    if not before:
        return None
    impact, after = update
    return {'impact': impact, 'base_report_id': base['report_id'], 'path': 'allocation.' + subject,
            'before': before, 'after': after}


def spot_risk_comparison(base, portfolio):
    """All changed reasons, including withdrawn ones, for a manual risk review."""
    prior = trading_portfolio.spot_impacts(base['allocation_terms']['spot'])
    spot = portfolio['payload']['spot_discipline']
    current = trading_portfolio.spot_impacts(spot)
    withdrawn = spot.get('withdrawn_impacts') or {}
    changes = {}
    for asset in sorted(prior.keys() | current.keys()):
        pair = prior.get(asset), current.get(asset)
        if pair[0] != pair[1]:
            changes.setdefault(pair, []).append(asset)
    result = []
    for (before, after), assets in changes.items():
        row = {'assets': assets, 'prior': before, 'current': after}
        if reasons := {a: withdrawn[a] for a in assets if a in withdrawn and not after}:
            row['withdrawn_impacts'] = reasons
        result.append(row)
    return result


def _spot_change(base, portfolio, displayed, unchanged_spot_risk=None):
    spot = portfolio['payload'].get('spot_discipline')
    prior_spot = base.get('allocation_terms', {}).get('spot') or {}

    def sale_terms(item):
        return {asset: (term['currency'], term['limit_price'], term['minimum_net'])
                for asset, term in item.get('sale_terms', {}).items()}

    plan_changed = bool(spot and prior_spot and (
        any(spot.get(k) != prior_spot.get(k) for k in ('decision', 'reductions', 'unresolved_assets', 'release_preferences', 'unit_preferences', 'also_holding'))
        or sale_terms(spot) != sale_terms(prior_spot)))
    prior_impact = trading_portfolio.spot_impacts(prior_spot)
    current_impact = trading_portfolio.spot_impacts(spot or {})
    risk_changed = (current_impact != prior_impact
                    and not matches_spot_risk_review(unchanged_spot_risk, base, portfolio))
    if (spot and prior_spot and displayed.get('spot') and
            (plan_changed or risk_changed)):
        if plan_changed:
            sources = [trading_portfolio.spot_action(spot), spot['reason'], *current_impact.values()]
        else:
            sources = [text for name, text in current_impact.items() if text != prior_impact.get(name)]
            sources.append(spot['reason'])
        visible = (displayed['spot'], *trading_report.spot_lead_passages(base))
        after = next((line for source in sources for line in trading_report.sentences(source)
                      if not any(line in text for text in visible)), None)
        if not after:
            raise Conflict('explain the changed holding action or risk in the adopted holding assessment')
        return {'impact': 'PLAN' if plan_changed else 'RISK', 'base_report_id': base['report_id'],
                'path': 'allocation.spot', 'before': displayed['spot'], 'after': after}
    return None


def _spot_directions(base, portfolio):
    """Which actual instruments changed direction, independent of the assessment grouping."""
    def by_asset(spot):
        return {asset: assessment for assessment in (spot.get('assessments') or {}).values()
                for asset in assessment.get('assets', ())}

    prior = by_asset(base['allocation_terms']['spot'])
    current = by_asset(portfolio['payload']['spot_discipline'])
    changes = {}
    for asset in sorted(prior.keys() & current.keys()):
        before, after = prior[asset].get('decision'), current[asset].get('decision')
        if before and after and before != after:
            row = current[asset]
            changes[asset] = {'before': before, 'after': after,
                              'basis': row.get('report_impact') or row.get('reason')}
    return changes


def _monthly_change(previous, current):
    """Use the same economic comparison for detection and the author's inspection."""
    before, after = _monthly_premise(previous), _monthly_premise(current)
    return {key: {'before': before[key], 'after': value}
            for key, value in after.items() if value != before[key]}


def _contribution_comparison(prior, current, old_ref, previous, changes):
    fields = ('planned_date', 'decision', 'amount', 'currency')
    comparison = {'displayed': {k: prior.get(k) for k in fields},
                  'current': {k: current.get(k) for k in fields}}
    if previous:
        comparison['previous_member'] = old_ref
        if changes:
            comparison['changed_terms'] = changes
            if 'source' in changes or 'state' in changes:
                comparison['current_basis'] = (current.get('case_basis') or {}).get('quote')
    return comparison


def _monthly_review_terms(result):
    """Keep the adopted comparison next to, and distinct from, the frozen reference."""
    study = result['comparison_at_price']
    terms = {key: result[key] for key in ('amount', 'runner_up_amount') if key in result}
    terms.update({key: study[key] for key in ('holding_period', 'horizon', 'switch_when', 'checkpoint', 'gap')
                  if key in study})
    cases = []
    for case in study.get('cases', ()):
        if case.get('report_as') not in ('BASE', 'STRESS'):
            continue
        row = {key: case[key] for key in ('report_as', 'assumption', 'price_window', 'returns_pct', 'cash_pct',
                                         'net_returns', 'cost_basis', 'costs') if key in case}
        row['selected_minus'] = {amount: {k: values[k] for k in ('net', 'extra_cost') if k in values}
                                 for amount, values in case.get('selected_minus', {}).items()}
        cases.append(row)
    return {**terms, 'cases': cases}


def _monthly_source_pair(previous, current):
    """Allow review of a changed citation, never infer that its risk is unchanged."""
    # Only genuinely comparable published alternatives. Retain the normal
    # notice on any gap, changed switch, horizon, cash ranking or reversal.
    if (previous.get('decision') != 'CONTINUE' or current.get('decision') != 'CONTINUE'
            or not current.get('amount') or not current.get('planned_date')
            or any(previous.get(k) != current.get(k) for k in ('amount', 'planned_date', 'month'))
            or any((r.get('case_basis') or {}).get('state') != 'INTACT' for r in (previous, current))):
        return None
    first, second = (r.get('comparison_at_price') or {} for r in (previous, current))
    if not first.get('branches') or first['branches'] != second.get('branches'):
        return None
    data = [p.get('reference_scenarios') or {} for p in (first, second)]
    if (any(s.get('gap') or s.get('unpriced') != [] or str(s.get('covered_weight_pct')) != '100'
            or not s.get('period') or not s.get('currency') or not s.get('cash') for s in data)
            or any(data[0].get(k) != data[1].get(k) for k in ('period', 'currency', 'cash'))
            or set(data[0].get('legs') or {}) != set(data[1].get('legs') or {})):
        return None
    details = {}
    order = []
    for key, result, study in zip(('before', 'after'), (previous, current), data):
        source = result['case_basis'].get('source') or ''
        if not source.startswith('valuation/') or source.removeprefix('valuation/') not in study.get('legs', {}):
            return None
        rows = study.get('by_amount') or {}
        if (current['amount'] not in rows or '0' not in rows or not result.get('material_risk')
                or not result['case_basis'].get('quote')):
            return None
        values = {}
        for amount, scenarios in rows.items():
            values[amount] = {}
            for case in ('base', 'adverse'):
                item = scenarios.get(case) or {}
                side = item.get('vs_par')
                if side not in ('ABOVE', 'BELOW', 'EVEN') or item.get('gross_vs_cash') is None:
                    return None
                values[amount][case] = side
        order.append(values)
        row = rows[current['amount']]
        details[key] = {'risk': result['material_risk'], 'quote': result['case_basis'].get('quote'),
                        'gross_vs_cash': {k: row[k].get('gross_vs_cash') for k in ('base', 'adverse')},
                        'decision_terms': _monthly_review_terms(result)}
    if order[0] == order[1]:
        return {'period': data[0]['period'], 'currency': data[0]['currency'],
                'branches': first['branches'], **details}


def reviewed_monthly_updates(updates, reviews, *, strict=False):
    """One explicit judgement per exact cited pair. A stale read never removes an update."""
    if reviews is None:
        return updates
    remaining = list(updates)
    for review in reviews:
        proof = review.get('basis')
        matched = next((row for row in remaining if proof and
                        (row.get('source_review') or {}).get('binding') == proof), None)
        if not matched or not isinstance(review.get('reason'), str) or not review['reason'].strip():
            if strict:
                raise Conflict('compare the same dated amount, basis and risk on the current portfolio and last display')
            continue
        remaining.remove(matched)
    return remaining


def allocation_updates(db, base, portfolio, market, *, unchanged_spot_risk=None, compare=False):
    """Include decision changes only on request. Registration still uses the original notice contract."""
    if (not base or not portfolio or portfolio['payload']['market'] != market
            or portfolio['payload'].get('allocation_method') != trading_decisions.ALLOCATION_METHOD):
        return []
    displayed = trading_report.displayed_modules(base)['allocation']
    previously_shown = {r['object_id']: r for r in base.get('decisions', ())}
    objects = Entities(db)
    changes = []
    update = _spot_change(base, portfolio, displayed, unchanged_spot_risk)
    if update:
        row = {'member': trading_decisions.binding(portfolio), 'change': update}
        if compare and update['impact'] == 'PLAN' and (directions := _spot_directions(base, portfolio)):
            row['changed_directions'] = directions
        changes.append(row)
    for subject, ref in portfolio['payload']['decisions'].items():
        prior = base.get('allocation_terms', {}).get(subject)
        before = displayed.get(subject)
        if not prior or not before:
            continue
        member = objects.get('PLAN', ref['object_id'], version=ref['version'])
        if trading_decisions.assessment_gap(member['payload']):
            continue
        result = member['payload']['result']
        changed = any(prior.get(k) != result.get(k) for k in ('decision', 'amount'))
        if group_change := basket_change(base, member):
            changes.append({'member': ref, 'change': group_change})
            continue
        date_changed = 'planned_date' in result and result['planned_date'] != prior.get('planned_date')
        retired_premise = trading_decisions.account_premise(before, measured=subject in base.get('account_assessed_members', ()))
        prior_ref = previously_shown.get(ref['object_id'])
        old = objects.get('PLAN', ref['object_id'], version=prior_ref['version']) if prior_ref and prior_ref != ref else None
        previous = old['payload']['result'] if old and trading_decisions.binding(old) == prior_ref else {}
        risk_explained = bool(previous and member['payload']['policy']['kind'] in {'MONTHLY', 'POSITION'} and
                              any(result.get(k) and not previous.get(k) for k in ('risk_acceptance', 'case_basis', 'unit_assessment')))
        monthly = member['payload']['policy']['kind'] == 'MONTHLY'
        terms = _monthly_change(previous, result) if previous and monthly else {}
        value_changed = bool(terms)
        if not (changed or date_changed or retired_premise or risk_explained or value_changed):
            continue
        reader = trading_decisions.allocation_decision_text(member['payload']) or result['reason']
        comparison = before
        if previous:
            # The same action can have different wording in an older edition.
            comparison += '\n' + (trading_decisions.allocation_decision_text(old['payload']) or previous['reason'])
        after = next((s for s in trading_report.sentences(reader) if s not in comparison), None)
        if after:
            impact = 'PLAN' if changed or date_changed else 'VALUE' if value_changed else 'RISK'
            row = {'member': ref, 'change': {'impact': impact, 'base_report_id': base['report_id'],
                                            'path': 'allocation.' + subject, 'before': before, 'after': after}}
            if compare and monthly:
                currency = member['payload']['policy'].get('currency')
                contribution = _contribution_comparison(prior, {**result, 'currency': currency}, prior_ref, previous, terms)
                row['contribution'] = contribution
                if (impact == 'VALUE' and not retired_premise and not risk_explained and set(terms) == {'source'}
                        and contribution['current'] == contribution['displayed']
                        and (pair := _monthly_source_pair(previous, result)) and pair['currency'] == currency):
                    row['source_review'] = {'binding': {'subject': subject, 'base_report_id': base['report_id'],
                        'portfolio': trading_decisions.binding(portfolio), 'previous': prior_ref,
                        'current': ref, 'source': terms['source']}, **pair}
            changes.append(row)
    return changes


def missing_monthly_comparison(db, base, portfolio, market):
    """Find a first substantive tranche comparison that never reached the last confirmed edition."""
    if not base or not portfolio or portfolio['payload']['market'] != market:
        return None
    objects = Entities(db)
    displayed = {r['object_id']: r for r in base.get('decisions', ())}
    visible = trading_report.displayed_modules(base)['allocation']
    affected = []
    rate_update = False
    for subject, ref in portfolio['payload']['decisions'].items():
        terms = base.get('allocation_terms', {}).get(subject, {})
        before = displayed.get(ref['object_id'])
        if terms.get('kind') != 'MONTHLY' or not before:
            continue
        current = objects.get(ref['kind'], ref['object_id'], version=ref['version'])
        if not current or current['digest'] != ref['digest']:
            continue
        choice = current['payload']['result']
        comparison = choice.get('comparison_at_price')
        if not comparison or terms.get('month') != choice.get('month'):
            continue
        prior = objects.get(before['kind'], before['object_id'], version=before['version'])
        if not prior or prior['digest'] != before['digest']:
            continue
        rate = current['payload'].get('market_inputs', {}).get('rate_expectation')
        prior_result = prior['payload']['result']
        if choice.get('planned_date') != prior_result.get('planned_date'):
            continue
        if prior_result['decision'] == 'UNRESOLVED' or 'allocation.' + subject in base.get('pending_review', {}):
            continue
        if _priced_at_cutoff(db, prior, rate):
            affected.append(subject)
            rate_update = True
            continue
        leads = [lead['quote'] for lead in trading_report.lead_excerpts(base.get('presentation') or {})
                 if lead['path'] == 'allocation.' + subject]
        shown = '\n'.join([*leads, visible.get(subject, '')])
        prior_policy = prior['payload']['policy']
        adopted_terms = {key: prior_result.get(key) for key in ('decision', 'amount', 'runner_up_amount', 'month')}
        adopted_terms.update(currency=prior_policy.get('currency'), budget=prior_policy.get('budget'))
        if any(terms.get(key) != value for key, value in adopted_terms.items()):
            affected.append(subject)
            continue
        try:
            trading_report.check_allocation_amounts(subject, shown, terms)
        except Conflict:
            affected.append(subject)
            continue
        # Both structured formats display the original author's reason. The old
        # format also appended working notes. Earlier free-form copy needs review
        # by its author when the monetary terms alone cannot establish an omission.
        if (not base.get('decision_display') and prior_result.get('comparison_at_price')
                and ' '.join(prior_result['reason'].split()) not in ' '.join(shown.split())):
            affected.append(subject)
    if affected:
        reason = (_RATE_OMISSION if rate_update else
                  '上份实收的月度段落缺少已核定的分批与留存取舍或本月安排。')
        return {'report_id': base['report_id'], 'subjects': affected, 'reason': reason + _CORRECTION_REQUEST}


def _later_display(displayed, previous):
    return not previous or (utc(displayed['completed_at']), displayed['report_id']) > (
        utc(previous['completed_at']), previous['report_id'])


def _day_key(destination, day):
    return 'trading.report.day.' + _channel(destination) + '.' + day


def _archive_confirmation_key(report_id, attempt_id):
    return 'trading.archive.confirmation.' + identity(report_id, attempt_id)


def _message_text(value):
    return value[:-1] if value.endswith('\n') and not value.endswith(('\n\n', '\r\n')) else value


def position_action(record):
    return trading_decisions.position_choice(record['payload']['result'])['decision']


def position_transition(record, previous):
    if not previous or previous.get('position_pending_review'):
        return None
    before = previous.get('action')
    if before == position_action(record):
        return None
    labels = {'REDUCE': '减持', 'KEEP': '维持规模', 'INCREASE': '增持', 'EXIT': '平仓'}
    return '上次建议' + labels[before] if before in labels else None


def _hedge_tradeoff(unit, status, *, assumptions=False):
    if not unit.get('decision_quote'):
        return ''
    roles = {s.get('role'): s for s in unit.get('scenarios', [])}
    if not {'CONTINUATION', 'REBOUND'} <= roles.keys():
        return '保护净额待核。'
    paths = [('跌至', roles['CONTINUATION']), ('反弹至', roles['REBOUND'])]
    legs = [('ABSENT', '新开', 'net_per_btc', 'open_before_funding_per_btc'),
            ('PRESENT', '续持相对现在回补', 'hold_minus_cover_per_btc', 'hold_before_funding_per_btc')]
    active = [(label, net, subtotal) for state, label, net, subtotal in legs if status in ('UNKNOWN', 'LAST_VERIFIED', state)]
    if not active:
        return '保护净额待核。'
    reference = ((unit.get('protection') or {}).get('btc_sensitivity') or {}).get('taker_reference_per_btc', {})
    estimate = reference.get({'ABSENT': 'open', 'PRESENT': 'hold'}.get(status), {})
    if 'RETEST' in roles and ('RETEST' in estimate or any(
            roles['RETEST'].get(subtotal) is not None for _, _, subtotal in active)):
        paths.insert(0, ('复测', roles['RETEST']))
    prices = '／'.join(label + ' ' + s['exit_price'] for label, s in paths)
    if estimate:
        label, net, subtotal = active[0]
        values = []
        for _, s in paths:
            value = next((v for v in (s.get(net), s.get(subtotal), estimate.get(s['role'])) if v is not None), None)
            values.append(f"{Decimal(value):+.2f}" if value is not None else '待核')
        missing = [s.get('funding') is None for _, s in paths]
        costs = '未计滑点和资金费'
        if not all(missing):
            costs = '仅计已知情景资金费，未计滑点' if any(missing) else '含情景资金费，未计滑点'
        basis = '按主账户吃单费率估算' if all(s['role'] in estimate for _, s in paths) else '缺成本的情景按主账户吃单费率估算'
        return (f"{prices} 时，每 BTC {label}约 {'／'.join(values)} USDT。"
                f"{basis}，{costs}" + ("。" if assumptions else "，实际净额待核。"))
    effects = []
    before_funding = all(s.get(subtotal) is not None for _, _, subtotal in active for _, s in paths)
    for label, net, subtotal in active:
        if before_funding:
            effects.append(label + ' ' + '／'.join(f"{Decimal(s[subtotal]):+.2f}" for _, s in paths))
        elif all(s.get(net) is not None for _, s in paths) or any(s.get(subtotal) is not None for _, s in paths):
            values = [f"{Decimal(s[net]):+.2f}" if s.get(net) is not None else
                      f"{Decimal(s[subtotal]):+.2f}（未计资金费）" if s.get(subtotal) is not None else '待核'
                      for _, s in paths]
            effects.append(label + ' ' + '／'.join(values))
        else:
            effects.append(label + '的净额待核')
    qualifier = (('已计情景交易成本，未计资金费，' if assumptions else '已计情景交易成本，未计待核的资金费，')
                 if before_funding else '')
    return f'按{prices} 估算，{qualifier}每 BTC ' + '，'.join(effects) + '（USDT）。'


def _pending_contracts(api):
    counts, effects = [], set()
    for key, title in (('open', '普通委托'), ('conditional', '条件委托')):
        data = api.get(key) or {}
        if not trading_accounts.orders_verified(data):
            counts.append(title + '待核')
            continue
        clock = utc(data['as_of']).astimezone(DAY).strftime('%H:%M:%S')
        counts.append(f"{title} {data['target_count']} 条（{clock} JST）")
        for order in data.get('pending', ()):
            if order['leg'] == 'LONG':
                effects.add('改变多头敞口')
            elif order['leg'] == 'SHORT':
                effects.add('回补空单' if order['side'] == 'BUY' else '增加空单')
            else:
                effects.add('改变净敞口')
    text = 'BTCUSDT ' + '、'.join(counts) + '，挂单未计入仓位。'
    if effects:
        text += '若成交可能' + '或'.join(sorted(effects)) + '，调整前先核未成交余量。'
    return text


def _futures_observation(policy, *, brief=False):
    check = policy['futures_refresh']
    current = policy.get('position_confirmation') if policy['position_status'] in ('ABSENT', 'PRESENT') else None
    observation = current or policy.get('last_verified_position')
    text = ''
    if observation:
        when = utc(observation['as_of']).astimezone(DAY).strftime('%m/%d %H:%M JST')
        state = '无 BTCUSDT 空单'
        if observation['status'] == 'PRESENT':
            state = f"持 BTCUSDT 空单 {observation['quantity']} BTC，均价 {observation['entry_price']} USDT"
        source = '（只读接口）' if observation.get('source') == 'BINANCE_API_READONLY' else ''
        if source:
            api = check.get('readonly_api') or check.get('prior_readonly_api') or {}
            if api.get('positions', {}).get('as_of') == observation['as_of']:
                source = {'GITHUB_MANUAL': '（手动只读核对）',
                          'MACOS_KEYCHAIN': '（本机只读核对）'}.get(api.get('channel'), source)
        text = f'币安主账户{source} {when} {state}。'
    if current:
        if current.get('source') == 'BINANCE_API_READONLY':
            api = check.get('readonly_api') or {}
            if api.get('positions', {}).get('as_of') == current['as_of'] and not api['positions'].get('gap'):
                if brief and all(trading_accounts.orders_verified(api.get(k)) and api[k]['target_count'] == 0
                                 and millis(api[k]['as_of']) // 60000 == millis(current['as_of']) // 60000
                                 for k in ('open', 'conditional')):
                    return text + 'BTCUSDT 普通委托和条件委托均为 0。'
                text += _pending_contracts(api)
                pending = check.get('pending_short') or {}
                if pending.get('gap'):
                    text += '未结数量或关联委托待核。'
                elif pending and any((api.get(k) or {}).get('target_count') for k in ('open', 'conditional')):
                    text += (f"若相应委托成交，空单可能为 {pending['minimum_short_btc']}–"
                             f"{pending['maximum_short_btc']} BTC，另可回补最多 {pending['coverable_btc']} BTC。")
            else:
                text += '同期委托待核。'
            return text
        pending = check.get('open_order_tab') or {}
        if (pending.get('count') or (brief and pending.get('count') == 0)) and pending.get('as_of') == observation['as_of']:
            text += f"同页显示当前委托 {pending['count']} 条，未计入仓位。"
        if brief:
            text += '本次网页记录未分列普通委托和条件委托。'
        return text
    gap = check.get('gap')
    api = check.get('readonly_api')
    local_issue = ''
    if api and api['positions'].get('gap'):
        local_issue = '主账户只读接口本轮未能核清仓位。'
    elif check.get('local_check') not in (None, 'IMPORTED'):
        local = check['local_check']
        local_issue = {
            'NOT_CONFIGURED': 'Mac 钥匙串尚未配置主账户只读密钥。',
            'ACCOUNT_MISMATCH': '本机只读密钥所属账户不符。',
            'READ_ONLY_NOT_VERIFIED': '本机密钥未通过只读权限核验。',
            'KEYCHAIN_LOCKED': '本机钥匙串暂不可读。',
            'IMPORT_UNCONFIRMED': '本机未确认只读回执入库。'
        }.get(local, '本机只读查询本轮未完成。')
    if api and (brief or any((api.get(key) or {}).get('target_count') for key in ('open', 'conditional'))):
        text += _pending_contracts(api)
    if gap in ('LATER_TRADE', 'POSITION_CONFLICT'):
        reason = '仓位取数期间或之后还有成交' if gap == 'LATER_TRADE' else '同一时点的两份仓位记录不一致'
        issue = trading_accounts.WEB_GAPS.get(check.get('browser_gap'))
        return text + local_issue + reason + ('，' + issue if issue else '') + '，需重核当前仓位。'
    if gap == 'UNRESOLVED_FILLS':
        return text + local_issue + '后续成交无法唯一还原仓位，需重核主账户实仓与成交截止时间。'
    issue = trading_accounts.WEB_GAPS.get(gap, '本轮没有新的主账户仓位核对记录')
    if policy['position_status'] == 'LAST_VERIFIED' and observation:
        prior = check.get('prior_readonly_api') or {}
        if (prior.get('symbol') == 'BTCUSDT' and observation.get('source') == prior.get('source')
                and prior['positions'].get('as_of') == observation['as_of'] and not prior['positions'].get('gap')):
            counts = []
            for key, label in (('open', '普通委托'), ('conditional', '条件委托')):
                data = prior.get(key) or {}
                if 'target_count' in data and not data.get('gap'):
                    when = utc(data['as_of']).astimezone(DAY).strftime('%m/%d %H:%M:%S')
                    counts.append(f"{label} {data['target_count']} 条（{when} JST）")
            minute = millis(observation['as_of']) // 60000
            if len(counts) == 2 and all(prior[k]['target_count'] == 0 and millis(prior[k]['as_of']) // 60000 == minute
                                        for k in ('open', 'conditional')):
                text += '同次核对普通委托和条件委托均为 0。'
            elif counts:
                text += '同次核对' + '、'.join(counts) + '。'
        return text + local_issue + '此后变化待核，' + issue + '。'
    recovery = ('验证后同步仓位与成交' if gap in ('LOGIN_REQUIRED', 'VERIFICATION_REQUIRED')
                else '需补核主账户实仓与成交')
    return text + local_issue + issue + '，' + recovery + '。'


def silent_hedge_review(record, *, at, current):
    """A private run conclusion for review, never a new display or a renewed delivery deadline."""
    payload = record['payload']
    policy, result = payload['policy'], payload['result']
    if (policy.get('position_account') != 'MAIN' or not policy.get('futures_refresh')
            or policy.get('review_focus') != trading_decisions.SHORT_REVIEW):
        return None
    unit = result.get('unit_assessment') or {}
    if (not current or result['decision'] == 'UNRESOLVED' or 'research_price' not in unit
            or not (unit.get('protection') or {}).get('until') or not result.get('valid_until')
            or utc(at) >= trading_hedge.advice_deadline(result)):
        return _futures_observation(policy, brief=True) + '本轮保护方向待复评。'
    return _main_hedge_line(payload, position_action(record), None, brief=True)


_NO_OPEN = '暂不开保护'


def states_flat_action(record, reason):
    # Only this exact standalone decision repeats the full current action.
    # Retain qualified explanations, both branches and account uncertainty.
    payload = record['payload']
    policy, result = payload['policy'], payload['result']
    return (reason.startswith(_NO_OPEN + '。') and reason.endswith(('。', '！', '？'))
            and policy.get('position_account') == 'MAIN' and policy.get('position_status') == 'ABSENT'
            and policy.get('review_focus') == trading_decisions.SHORT_REVIEW and bool(policy.get('futures_refresh'))
            and (payload.get('account_basis') or {}).get('basis_revision', 0) >= 3
            and not result.get('conditional_actions') and 'research_price' in (result.get('unit_assessment') or {})
            and position_action(record) == 'KEEP')


def _main_hedge_line(payload, choice, transition, *, brief=False, legacy_scenario_notice=False):
    status = payload['policy']['position_status']
    unit = payload['result'].get('unit_assessment') or {}
    executable = (status == 'PRESENT'
                  and trading_hedge.can_cover_now(payload['policy'].get('futures_refresh'), unit))
    pending_cover = '先核实余仓、两类委托和可成交报价，再定首次回补时点与数量'
    if payload['policy'].get('review_focus') == trading_decisions.SHORT_REVIEW:
        result = payload['result']
        branches = result.get('conditional_actions')
        if 'research_price' in unit:
            quote = unit.get('decision_quote')
            if quote:
                when = utc(quote['observed_at']).astimezone(DAY).strftime('%H:%M JST')
                price = f"BTCUSDT 永续 {when} 买一／卖一 {quote['bidPrice']}／{quote['askPrice']} USDT。"
            else:
                price = f"永续研究价 {unit['research_price']} USDT 仅供参考，以下为条件判断。{unit['quote_gap']}"
            prefix = ''
            refreshed = payload['policy'].get('futures_refresh')
            if refreshed:
                prefix = _futures_observation(payload['policy'], brief=brief)
            last = payload['policy'].get('last_verified_position') or {}
            prior = last.get('status') if status == 'LAST_VERIFIED' else None
            alternative = ''
            if branches:
                if last and not refreshed:
                    when = utc(last['as_of']).astimezone(DAY).strftime('%m/%d %H:%M JST')
                    state = '空仓' if last['status'] == 'ABSENT' else '有空单'
                    prefix = f'主账户 {when} 核为{state}，当前仓位待核。'
                elif not refreshed:
                    prefix = '主账户当前仓位待核。'
                flat = branches['ABSENT']
                opening = '考虑新开保护' if flat['decision'] == 'INCREASE' else '暂不开保护'
                premise = '若仍为空仓' if prior == 'ABSENT' else '空仓时'
                flat_text = f"{premise}，{opening}。" + ('' if brief else flat['reason'])
                if prior == 'PRESENT':
                    alternative = flat_text
                else:
                    prefix += flat_text + ' '
            elif not refreshed and status in ('ABSENT', 'PRESENT'):
                confirmation = payload['policy']['position_confirmation']
                when = utc(confirmation['as_of']).astimezone(DAY).strftime('%m/%d %H:%M JST')
                prefix = f"主账户 {when} 核为" + ('空仓。' if status == 'ABSENT' else '有空单。')
            if status == 'ABSENT':
                action = '考虑新开保护' if choice == 'INCREASE' else _NO_OPEN
            else:
                premise = '若仍持有空单，' if prior == 'PRESENT' else '有空单时，'
                action = (premise if branches else '') + {
                    'KEEP': '保留现有保护', 'INCREASE': '考虑加强保护', 'REDUCE': '考虑减弱保护', 'EXIT': '考虑解除保护'}[choice]
                if choice == 'REDUCE':
                    zone = result.get('value_zone', {})
                    action += {'NOW': '，现价先回补部分' if executable else '，' + pending_cover,
                               'ON_SIGNAL': '，首次回补等下述信号',
                               'AT_ZONE': f"，首次回补看 {zone.get('lower')}–{zone.get('upper')} USDT"}[result['cover_timing']]
            sensitivity = unit.get('protection', {}).get('btc_sensitivity') or {}
            if choice == 'INCREASE' and (not sensitivity or sensitivity.get('opening_limit', {}).get('gaps')):
                action += '，仅作方向判断，敞口或保证金与费用条件核清后再定量'
            if choice == 'REDUCE' and executable:
                action += f"（以首次回补 {sensitivity['partial_cover_btc']} BTC 作比较）"
            if choice == 'EXIT' and sensitivity and not sensitivity.get('exit_depth_covers_short'):
                action += '，已有委托或卖一深度限制一次性回补'
            limits = unit.get('readback_limits')
            if refreshed or limits is not None:
                end = trading_hedge.advice_deadline(result).astimezone(DAY)
                when = end.strftime('%m/%d %H:%M:%S' if end.second or end.microsecond else '%m/%d %H:%M')
                if legacy_scenario_notice and limits is not None and 'CONTINUATION' in limits and 'REBOUND' in limits:
                    action += f'。本轮保护判断最迟至 {when} JST，永续触及续跌或反弹情景价须提前重评'
                else:
                    action += f'。本轮保护判断仅在 {when} JST 前有效'
            if brief:
                limit = '' if quote else '缺本轮可成交报价，仅作条件判断。'
                trigger = (result.get('report_focus') or {}).get('reassess_when') or unit.get('reassess_when', '')
                return limit + prefix + action + '。' + alternative + trigger
            terms = _hedge_tradeoff(unit, status, assumptions=payload.get('scenario_cost_display') == 'ASSUMPTIONS')
            return prefix + action + '。' + alternative + price + terms + (transition + '。' if transition else '')
        protection = (payload['result'].get('unit_assessment') or {}).get('protection')
        confirmation = payload['policy'].get('position_confirmation') or {}
        closed = confirmation.get('status') == 'ABSENT'
        web = confirmation.get('source') in trading_accounts.MAIN_POSITION_SOURCES
        prefix = '原 BTCUSDT 空单已全部平仓（用户确认）。' if closed else ''
        if web:
            when = utc(confirmation['as_of']).astimezone(DAY).strftime('%m/%d %H:%M JST')
            position = ('空仓' if closed else '空单余量 ' + confirmation['quantity'] + ' BTC'
                        if status == 'PRESENT' else '仓位待核')
            prefix = f'币安主账户上次核对（{when}）为{position}。'
            if closed and choice in {'KEEP', 'NO_POSITION', 'INCREASE'}:
                opening = '建议重新建立 BTC 保护。' if protection else '评估重新建立 BTC 保护。'
                action = opening if choice == 'INCREASE' else '维持零保护，暂不开新仓。'
                return prefix + action
        if choice == 'UNRESOLVED':
            return prefix + 'BTC 对冲参考待核。' + payload['result'].get('gap', '')
        if choice == 'NO_POSITION':
            return prefix or '主账户已确认没有这笔 BTCUSDT 空单。'
        action = {'INCREASE': '可加强保护', 'KEEP': '可维持保护', 'REDUCE': '可减弱保护', 'EXIT': '建议退出剩余保护'}[choice]
        if choice == 'REDUCE' and not closed:
            result = payload['result']
            timing = result.get('cover_timing')
            if timing == 'NOW':
                action += '，现价可先回补部分' if executable else '，' + pending_cover
            elif timing == 'AT_ZONE':
                zone = result['value_zone']
                action += ('，可在 ' if web else '，若原空单仍在，可在 ') + f"{zone['lower']}–{zone['upper']} {zone['quote_unit']} 区间先回补"
            else:
                action += '，首次回补等待下述市场信号'
        result = payload['result']
        assets = '、'.join(result['hedged_assets']) or '无已确认的相关非零敞口'
        price = result['unit_assessment']['current_price']
        condition = '，若原空单仍在' if status in ('UNKNOWN', 'LAST_VERIFIED') and choice == 'KEEP' else ''
        if status in ('UNKNOWN', 'LAST_VERIFIED') and choice == 'INCREASE' and protection:
            condition = '，核实净敞口和现有保护后'
            action = '按未覆盖的敞口考虑增加保护'
        return prefix + f'币安现货对冲（{assets}），BTCUSDT 永续参考 {price} USDT{condition}，' + action + (
            '（' + transition + '）' if transition else '') + '。'
    conditional = status in ('UNKNOWN', 'LAST_VERIFIED')
    subject = ('若主账户的原 BTCUSDT 保护空单仍在，' if conditional else '主账户 BTCUSDT 保护空单，')
    result = payload['result']
    if choice == 'NO_POSITION':
        return '主账户已确认没有这笔 BTCUSDT 保护空单。'
    if choice == 'UNRESOLVED':
        return subject + '调整方向待复评。'
    if choice == 'REDUCE':
        timing = result['cover_timing']
        if timing == 'AT_ZONE':
            zone = result['value_zone']
            action = f"等永续合约进入 {zone['lower']}–{zone['upper']} {zone['quote_unit']} 后再考虑首次回补"
        elif timing == 'ON_SIGNAL':
            action = '先等待下述市场信号，再复评首次回补'
        else:
            action = '建议按当前合约价先回补一部分' if executable else pending_cover
    else:
        action = {'KEEP': '建议保留现有保护，目前无需调整',
                  'INCREASE': '建议增加保护', 'EXIT': '建议退出这笔保护'}[choice]
    if conditional and choice in ('EXIT', 'INCREASE'):
        action += '，操作前先核实主账户合约余仓'
    line = subject + action + ('（' + transition + '）' if transition else '') + '。'
    unit = result['unit_assessment']
    price = unit['current_price']
    entry = payload['policy'].get('entry_reference')
    if entry:
        return line + f"本轮永续参考 {price} USDT，原开仓参考 {entry['price']} {entry['currency']}。"
    return line + f'本轮永续参考 {price} USDT。'


def position_line(record, reason=None, *, transition=None, legacy=False, legacy_scenario_notice=False):
    payload = record['payload']
    choice = position_action(record)
    policy = payload.get('policy', {})
    account = payload.get('account_basis')
    standalone = account is None and (choice in ('UNRESOLVED', 'NO_POSITION')
                                      or 'current_price' in (payload['result'].get('unit_assessment') or {}))
    if policy.get('position_account') == 'MAIN' and (standalone or (account or {}).get('basis_revision', 0) >= 3):
        line = _main_hedge_line(payload, choice, transition, legacy_scenario_notice=legacy_scenario_notice)
        return line if reason is None else line + ' ' + _text(reason, 'reviewed position explanation').strip()
    # Old frozen reports are compared with their original rendering on recovery.
    labels = {'REDUCE': '建议减持空单', 'KEEP': '建议维持空头保护规模', 'INCREASE': '建议增持空单',
              'EXIT': '建议平掉空单', 'NO_POSITION': '原单已平', 'UNRESOLVED': '调整方向待定'}
    if choice == 'NO_POSITION' and payload.get('account_basis'):
        labels['NO_POSITION'] = '当前没有这笔保护'
    if legacy:
        labels.update(KEEP='建议不变（维持现有空单规模）', EXIT='建议平掉剩余空单')
    if choice not in labels:
        raise Conflict('reassess the original short before displaying its direction')
    conditional = ('PRESENT' in payload['result'].get('conditional_actions', {}) or
                   (policy.get('position_status') in ('UNKNOWN', 'LAST_VERIFIED') and policy.get('entry_reference') is not None))
    premise = '（若原单仍在）' if legacy and conditional else ''
    label = labels[choice]
    if transition:
        action = '维持现有空单规模' if legacy and choice == 'KEEP' else label
        label = action + '，' + transition
    line = '原 BTCUSDT 保护性空单' + premise + '：' + label + '。'
    if payload.get('account_basis') and policy.get('position_status') in ('UNKNOWN', 'LAST_VERIFIED'):
        account = {'MAIN': '主账户', 'AGENTIC': '子账户'}.get(policy.get('position_account'), '所属账户')
        line += account + '合约的实际保护量待核，方向按每单位保护价值评估。'
    return line if reason is None else line + ' ' + _text(reason, 'reviewed position explanation').strip()


def explained_position(record, explanation):
    """Render the current reason together with the comparison adopted for this edition."""
    if not explanation:
        return position_line(record)
    text = ' '.join(explanation[key] for key in ('reason', 'comparison') if key in explanation)
    # Older frozen editions must still match their original position paragraph on readback.
    legacy_scenario_notice = not explanation.get('authored_reassessment')
    if explanation.get('action_in_reason'):
        # Preserve the signed reason as one contiguous passage. A saved
        # explanation without this layout keeps its historical rendering.
        if not states_flat_action(record, explanation['reason']):
            raise Conflict('verify the adopted direction before combining the position action and reason')
        line = position_line(record, transition=explanation.get('transition'),
                             legacy_scenario_notice=legacy_scenario_notice)
        prefix = _futures_observation(record['payload']['policy'])
        opening = prefix + _NO_OPEN + '。'
        if not line.startswith(opening):
            raise Conflict('the displayed account premise or action differs from the adopted reason')
        return prefix + _text(text, 'reviewed position explanation').strip() + ' ' + line[len(opening):]
    return position_line(record, text, transition=explanation.get('transition'), legacy='market' not in explanation,
                         legacy_scenario_notice=legacy_scenario_notice)


def _request_body(body):
    return ('VERBATIM：请将下方正文逐字作为唯一回复，保留所有 Markdown、换行、空格和顺序。'
            '不要整理、润色、压缩、补充解释、加前后缀或代码围栏；不要调用工具或重新分析。'
            '正文从下一空行开始直至消息结束。\n\n' + _message_text(body))


def _restore_links(text):
    return URL_TOKEN.sub(lambda match: '[' + match[1] + '](' + match[2] + ')', text)


def _display_match(body, displayed):
    if body == displayed:
        return 'EXACT'
    if _message_text(body) == _message_text(displayed):
        return 'TERMINAL_LF_ONLY'
    restored = _restore_links(displayed)
    if restored != displayed and _message_text(restored) == _message_text(body):
        return 'PLATFORM_URL_MARKUP'
    return 'MISMATCH'


def _pending_prefix(body, receipt):
    """A native completion flag can precede most of the streamed answer."""
    assistant = receipt['assistant']
    displayed = _restore_links(assistant['body'])
    if (assistant['tool_calls'] or SECRET.search(displayed)
            or _display_match(body, assistant['body']) != 'MISMATCH'):
        return False
    # A read may also stop inside a platform URL token.
    before, marker, tail = displayed.rpartition('\ue200')
    if marker and '\ue201' not in tail:
        if 'url\ue202'.startswith(tail):
            displayed = before + '['
        elif tail.startswith('url\ue202'):
            label, separator, target = tail[4:].partition('\ue202')
            displayed = before + '[' + label + ('](' + target if separator else '')
    if not displayed or len(displayed) >= len(body) or not body.startswith(displayed):
        return False
    # A terminal interruption is a real mismatch. A second read of the
    # same prefix, by itself, is not evidence that generation stopped.
    return not any(isinstance(issue, dict) and issue.get('kind') == 'FINAL_TRUNCATION'
                   and issue.get('record_ref') == assistant['record_ref']
                   and isinstance(issue.get('evidence'), str) and issue['evidence'].strip()
                   for issue in receipt['review']['unresolved_issues'])


def spot_display_review(db, attempts):
    """Point the private author to missing per-holding passages without accepting a partial display."""
    review = []
    for item in attempts:
        if (item.get('status') != 'CORRECTION_REQUIRED' or item.get('text_match') != 'MISMATCH'
                or item.get('superseded_by')):
            continue
        terms = (item.get('document') or {}).get('allocation_terms') or {}
        impacts = (terms.get('spot') or {}).get('assessments') or {}
        if not impacts:
            continue
        displayed = _restore_links(publication.display(item['receipt'])['body'])
        source = _body(db, item)
        missing = [name for name, entry in impacts.items()
                   if (text := entry.get('report_impact')) and text in source and text not in displayed]
        if missing:
            review.append({'report_id': item['report_id'], 'assessments': sorted(missing)})
    return review


def _archive(db, path):
    item = db.one('SELECT digest FROM documents WHERE document_key=%s AND kind=%s',
                  (identity('strategy', path), 'FILE'))
    return db.value(item['digest']) if item else None


def _archived_receipt(db, original_id, name):
    if not isinstance(name, str) or PurePosixPath(name).name != name or name.startswith('.'):
        return None
    return _archive(db, 'v4/outbox/' + original_id + '/' + name)


def _archive_credited_day(artifact, completed_at):
    review = artifact.get('source', {}).get('report_review', {})
    maintenance = review.get('maintenance') or {}
    results = review.get('result_binding') or {}
    quality = (review.get('layout') or {}).get('quality_review') or {}
    complete_report = (review.get('action') == 'REPORT' and results.get('market_result_hash')
                       and results.get('investment_decision_hash') and quality.get('upstream_completeness')
                       and quality.get('decision_delivery'))
    day = utc(completed_at).astimezone(DAY).date().isoformat()
    daily_valid = (complete_report and maintenance.get('kind') not in {None, 'EXPRESSION_ONLY'} and review.get('created_at')
                   and utc(review['created_at']).astimezone(DAY).date().isoformat() == day
                   and maintenance.get('recheck_at') and millis(completed_at) < millis(maintenance['recheck_at']))
    return day if daily_valid else None


def _archived_attempts(db, destination):
    rows = db.rows('SELECT object_id FROM entities WHERE kind=%s AND scope=%s AND product IS NULL AND active=1',
                   ('DELIVERY', 'PERSONAL'))
    result = []
    for row in rows:
        original_id = row['object_id']
        if not HASH.fullmatch(original_id):
            continue
        record = Entities(db).get('DELIVERY', original_id)
        original = record['payload']
        status = original.get('status') or {}
        if status.get('state') not in {'UNKNOWN', 'SENDING', 'CORRECTION_REQUIRED'}:
            continue
        artifact = db.value(original['artifact_digest'])
        if artifact.get('destination', {}).get('thread_id') != destination['thread_id']:
            continue
        attempt = status.get('attempt') or {}
        if db.metadata(_archive_confirmation_key(original_id, attempt.get('attempt_id'))):
            continue
        result.append({'report_id': original_id, 'destination': artifact['destination'], 'status': status['state'],
                       'attempt': status.get('attempt'), 'recovery': original.get('recovery'),
                       'original_binding': _archived_receipt(db, original_id, status.get('request_binding')),
                       'projected_by_release': record['method_version']})
    return result


def _closed_reports(db, destination):
    query = ('SELECT e.object_id,e.last_checked_ms,v.digest FROM entities e JOIN entity_versions v '
             'ON e.entity_key=v.entity_key AND e.current_version=v.version '
             'WHERE e.kind=%s AND e.scope=%s AND e.product=%s AND e.active=0 AND e.object_id LIKE %s ')
    params = ('DELIVERY', 'PERSONAL', _channel(destination), REPORT + '%')
    cursor = ()
    while True:
        continuation = 'AND (e.last_checked_ms,e.object_id)<(%s,%s) ' if cursor else ''
        rows = db.rows(query + continuation + 'ORDER BY e.last_checked_ms DESC,e.object_id DESC LIMIT 64',
                       params + cursor)
        yield from rows
        if len(rows) < 64:
            return
        cursor = (rows[-1]['last_checked_ms'], rows[-1]['object_id'])


def _report_position_line(report):
    document = report.get('document') or {}
    if 'modules' in document:
        return trading_report.displayed_modules(document).get('allocation', {}).get(trading_policy.POSITION_SUBJECT)
    return report.get('position_line')


def allocation_shown(report, subject):
    """Verify the actual item, including a passage split between the lead and its own module."""
    document = report.get('document') or {}
    if subject == trading_policy.POSITION_SUBJECT:
        line = _report_position_line(report)
    elif document.get('modules'):
        line = trading_report.displayed_modules(document).get('allocation', {}).get(subject)
    else:
        return False
    if not line:
        return False
    body = _restore_links(publication.display(report['receipt'])['body'])
    return _visible_allocation(document, subject, line, body)


def _visible_allocation(document, subject, line, body):
    if f'\n\n{line}\n\n' in f'\n\n{body}\n\n':
        return True
    # A matching sentence elsewhere (or a stored full copy) is insufficient.
    # Reconstruct only a specifically bound excerpt and verify the entire edition.
    leads = [*document.get('change_leads', ()),
             *trading_report.lead_excerpts(document.get('presentation', {}))]
    if subject not in document.get('member_order', ()) or not any(
            lead.get('path') == 'allocation.' + subject and lead.get('quote')
            and lead['quote'] in line and lead['quote'] in body for lead in leads):
        return False
    return _message_text(trading_report.render(document)) == _message_text(body)


def _displayed_member(db, report, decision_id):
    ref = next((r for r in report['decisions'] if r['object_id'] == decision_id), None)
    if decision_id != trading_decisions.PERSONAL_PREFIX + trading_policy.POSITION_SUBJECT:
        return {'decision': ref} if ref else None

    line = _report_position_line(report)
    if not line and ref is None:
        return None
    if not allocation_shown(report, trading_policy.POSITION_SUBJECT):
        return {'decision': None}
    document = report.get('document') or {}
    explanation = document.get('position_explanation') or {}
    source = explanation.get('decision') or {}
    # A limited risk report may show an inherited position without adopting personal decisions.
    if (ref is None and document.get('limited') and source.get('kind') == 'PLAN'
            and source.get('object_id') == decision_id and type(source.get('version')) is int
            and explanation.get('reason')):
        origin = Entities(db).get('PLAN', decision_id, version=source['version'])
        if origin and trading_decisions.binding(origin) == source and explained_position(origin, explanation) == line:
            ref = source
    shown = {'decision': ref, 'position_line': line}
    if ref and source == ref and explanation.get('reason'):
        shown['position_explanation'] = explanation
    if 'allocation.' + trading_policy.POSITION_SUBJECT in document.get('pending_review', {}):
        shown['position_pending_review'] = True
    return shown


def _spot_readback(report):
    """Quote only the visible condition and holding passage of this exact confirmed edition."""
    doc = report.get('document') or {}
    if (report.get('status') != 'DELIVERED' or not report.get('receipt') or not doc.get('modules')
            or doc.get('limited') or 'allocation.spot' in (doc.get('pending_review') or {})
            or not allocation_shown(report, 'spot')):
        return {}
    body = _restore_links(publication.display(report['receipt'])['body'])
    section = trading_report.displayed_modules(doc)['allocation']['spot']
    visible = {'section': section} if section in body else {}
    terms = displayed_spot_terms(doc, report)
    if terms.get('kind') == 'SPOT' and (terms.get('release_preferences') or terms.get('unit_preferences')):
        try:
            action = trading_portfolio.spot_action(terms)
        except (KeyError, ValueError, Conflict):
            return visible
        if action and action in body and action not in visible.get('section', ''):
            visible['condition'] = action
    return visible


def report_reviews(db, destination, run):
    """Latest actual reply and the prior Japan day's last comparable edition."""
    from datetime import timedelta
    now = utc(run['known_at'])
    today = now.astimezone(DAY).date()
    start = datetime.combine(today - timedelta(days=1), datetime.min.time(), tzinfo=DAY)
    end = start + timedelta(days=1)
    source = report_base(db, destination, identity_only=True)
    result = {'day': today.isoformat(), 'latest': None, 'yesterday': None, 'changes': {}}
    # Report reviews run after market freeze and account binding. Identify
    # unresolved attempts separately from the editions that were received.
    active = _records(db, destination, recorded_through=millis(now))
    waiting = _dispatch_constraints(active, destination, now).get('readback_required')
    if waiting:
        result['readback_required'] = waiting
    credited = db.metadata(_day_key(destination, result['day']))
    if not credited or millis(credited['completed_at']) > millis(now):
        from .trading_outcomes import daily_outcomes
        result['outcomes'] = daily_outcomes(db, run['known_at'], start, end)
    if not source:
        return result

    def edition(report):
        link = receipt_link(report, run['ref'], destination)
        if not link or utc(link['checked_at']) > now:
            return None
        document = report.get('document') or {}
        terms = {}
        for subject, term in document.get('allocation_terms', {}).items():
            if not isinstance(term, dict) or not term.get('kind'):
                continue
            fields = ('kind', 'planned_date', 'decision', 'amount', 'budget', 'currency', 'direction')
            terms[subject] = {k: term[k] for k in fields if k in term}
            if term.get('groups'):
                terms[subject]['groups'] = {k: {f: v[f] for f in ('decision', 'amount', 'currency') if f in v}
                                            for k, v in term['groups'].items() if isinstance(v, dict)}
        assistant = publication.display(report['receipt'])
        if utc(assistant['completed_at']) > now:
            return None
        return {'report_id': report['report_id'], 'record_ref': link['record_ref'],
                'receipt_checked_at': link['checked_at'],
                **({'channel': link['channel']} if link.get('channel') else {}),
                'completed_at': assistant['completed_at'], 'terms': terms,
                'conclusion': document.get('portfolio_conclusion'), 'policy': document.get('policy_version'),
                'body': assistant['body']}

    row = _by_id(db, source['report_id'], REPORT)
    if row['recorded_ms'] > millis(now):
        return result
    current_report = row['payload']
    latest = edition(current_report)
    if latest is None:
        return result
    result['latest'] = latest
    if start <= utc(latest['completed_at']) < end:
        result['yesterday'] = {k: v for k, v in latest.items() if k != 'body'}
    else:
        best = None
        for row in _closed_reports(db, destination):
            if row['last_checked_ms'] < millis(best or start):
                break
            if row['last_checked_ms'] > millis(now):
                continue
            report = db.value(row['digest'])['payload']
            if report.get('status') != 'DELIVERED' or not report.get('document', {}).get('allocation_terms'):
                continue
            at = utc(publication.display(report['receipt'])['completed_at'])
            if not start <= at < end or best and at <= best:
                continue
            prior = edition(report)
            if prior:
                best, result['yesterday'] = at, prior
    if result['yesterday']:
        prior = result['yesterday']['terms']
        current = latest['terms']
        result['changes'] = {k: {'before': prior.get(k), 'after': current.get(k)}
                             for k in sorted(prior.keys() | current.keys()) if prior.get(k) != current.get(k)}
    if shown := _spot_readback(current_report):
        latest['spot_readback'] = shown
    return result


def previous_display(db, *, destination, decision_id, at, before_report_id=None):
    """Find a confirmed display of this decision, using display time rather than acknowledgement order."""
    _text(decision_id, 'decision object identity')
    before = None
    if before_report_id is not None:
        anchor = _by_id(db, before_report_id, REPORT)['payload']
        if (anchor['status'] != 'DELIVERED' or _channel(anchor['destination']) != _channel(destination)
                or not (_displayed_member(db, anchor, decision_id) or {}).get('decision')):
            raise Conflict('the comparison cursor must be a delivered report citing this decision at this destination')
        before = (utc(publication.display(anchor['receipt'])['completed_at']), before_report_id)

    cutoff = utc(at)
    best = None
    found = None
    for row in _closed_reports(db, destination):
        # A receipt cannot confirm a display later than the recording time.
        if best and row['last_checked_ms'] < millis(best[0]):
            break
        report = db.value(row['digest'])['payload']
        # Preserve the native ordering, but never use a later confirmation in an earlier review.
        if report['status'] != 'DELIVERED' or utc(report['receipt']['checked_at']) > cutoff:
            continue
        assistant = publication.display(report['receipt'])
        order = (utc(assistant['completed_at']), report['report_id'])
        if order[0] > cutoff or (before and order >= before) or (best and order <= best):
            continue
        member = _displayed_member(db, report, decision_id)
        if member is None:
            continue
        best = order
        # A more recent visible position with no verifiable binding breaks the comparison.
        found = ({'report_id': report['report_id'], 'completed_at': assistant['completed_at'],
                  'receipt_ref': assistant['record_ref'], 'body': assistant['body'], 'source': 'NATIVE_READBACK',
                  **_readback_times(report), **member} if member['decision'] else None)
        check = report.get('hedge_readback')
        if found and check and check['decision'] == member['decision'] and utc(check['checked_at']) <= cutoff:
            found['hedge_readback'] = check
    return found


DEFAULT_DIRECTION_REASON = '本轮实际币安现货所需的保护方向有更新。'
DEFAULT_TOPUP_REASON = '整组低点补仓安排已更新。'
TOPUP_TERMS = ('decision', 'amount', 'groups', 'payment')


def topup_trigger(base_id, subject, record):
    terms = trading_portfolio._choice(record)
    return identity(base_id, subject, {k: terms.get(k) for k in TOPUP_TERMS})


def direction_change(previous, record):
    """Classify an ordinary automatic hedge notice, separately from an explicit risk update."""
    from .binance_ledger import position_effect
    before, after = trading_portfolio._choice(previous), trading_portfolio._choice(record)
    terms = ('decision', 'amount', 'currency', 'conditional_actions', 'cover_timing', 'value_zone')
    left, right = previous['payload'], record['payload']
    lp, rp = left['policy'], right['policy']
    old = left['result'].get('unit_assessment') or {}
    new = right['result'].get('unit_assessment') or {}
    if (any(before.get(k) != after.get(k) for k in terms)
            or position_effect(lp) != position_effect(rp)
            or bool(old.get('quote_gap')) != bool(new.get('quote_gap'))):
        return 'CHANGED'
    earlier, current = lp.get('futures_refresh') or {}, rp.get('futures_refresh') or {}

    def pending_effect(refresh):
        pending = refresh.get('pending_short') or {}
        api = refresh.get('readonly_api') or {}
        scopes = []
        for field in ('open', 'conditional'):
            part = api.get(field)
            # Retain the other scope's terms when one side is missing. Ignore sampling clocks.
            scopes.append(sorted(encode(order) for order in part.get('pending', ()))
                          if trading_accounts.orders_verified(part) else None)
        bounds = tuple(pending.get(key) for key in ('possible_increase_btc', 'possible_cover_btc',
                       'minimum_short_btc', 'maximum_short_btc', 'coverable_btc', 'may_reverse', 'close_all'))
        return scopes, bool(pending.get('gap')), bounds

    if (pending_effect(earlier) != pending_effect(current) or any(
            earlier[k] != current[k] for k in ('instrument', 'product', 'leg') if k in earlier and k in current)):
        return 'CHANGED'
    if trading_hedge.taker_reversal(old, lp, successor=right):
        return 'CHANGED'
    if (trading_hedge.sensitivities(old.get('scenarios', []), policy=lp)
            == trading_hedge.sensitivities(new.get('scenarios', []), policy=rp)):
        return 'SAME'
    if (earlier.get('pending_short') and current.get('pending_short')
            and trading_hedge.same_before_funding(left, right)):
        return 'FUNDING_BASIS_ONLY'
    if trading_hedge.same_taker_direction(left, right):
        return 'TAKER_BASIS_ONLY'
    return 'CHANGED'


def hedge_comparison(db, target, base, ref, market, at):
    """Show the last verified passage and the present choice together. Risk remains a separate judgement."""
    if not base or not ref:
        return None
    record = Entities(db).get(ref['kind'], ref['object_id'], version=ref['version'])
    if not record or trading_decisions.binding(record) != ref or record['payload'].get('market') != market:
        return None
    report = _by_id(db, base['report_id'], REPORT)['payload']
    prior = _confirmed_direction(db, report, target, at)
    if not prior or prior['object_id'] != ref['object_id'] or prior['version'] >= ref['version']:
        return None
    result = record['payload']['result']
    return {'base_report_id': base['report_id'], 'previous': trading_decisions.binding(prior),
            'displayed': report['position_line'], 'displayed_until': prior['payload']['result'].get('valid_until'),
            'current': ref, 'direction_change': direction_change(prior, record),
            'terms': {k: result[k] for k in ('decision', 'reason', 'risk', 'valid_until', 'gap',
                                              'cover_timing', 'value_zone', 'conditional_actions') if k in result},
            'risk_review': 'check for a material change beyond the direction, rolling time and price refresh'}


def position_update_basis(db, target, base, record, at):
    """Describe a fee-adjusted crossing only on comparable, actually displayed hedge scenarios."""
    previous = _by_id(db, base['report_id'], REPORT)['payload']
    prior = _confirmed_direction(db, previous, target, at)
    if not prior or prior['object_id'] != record['object_id'] or prior['version'] >= record['version']:
        return ''
    left, right = prior['payload'], record['payload']
    lp, rp = left['policy'], right['policy']
    status = lp.get('position_status')
    if (status not in ('ABSENT', 'PRESENT') or rp.get('position_status') != status
            or left['market'] != right['market']
            or left['result'].get('valid_until') != right['result'].get('valid_until')):
        return ''
    side = 'open' if status == 'ABSENT' else 'hold'
    cases = ('CONTINUATION', 'REBOUND')
    boundaries, margins = [], []
    for payload in (left, right):
        policy = payload['policy']
        unit = payload['result'].get('unit_assessment') or {}
        quote = unit.get('decision_quote') or {}
        rows = unit.get('scenarios', [])
        selected = {s.get('role'): s for s in rows}
        if (policy.get('position_account') != 'MAIN' or quote.get('instrument') != 'BTCUSDT-PERP'
                or not unit.get('horizon') or any(k not in selected or selected[k].get('funding') is not None for k in cases)):
            return ''
        view = (unit.get('protection') or {}).get('btc_sensitivity') or {}
        shown = (view.get('taker_reference_per_btc') or {}).get(side, {})
        calculated = trading_hedge._taker_reference(policy.get('futures_refresh') or {}, quote, rows).get(side, {})
        if any(k not in calculated or calculated[k] != shown.get(k) for k in cases):
            return ''
        boundaries.append((unit['horizon'], *(Decimal(selected[k]['exit_price']) for k in cases)))
        margins.append({k: Decimal(calculated[k]) for k in cases})
    if boundaries[0] != boundaries[1]:
        return ''
    action = '新开保护' if side == 'open' else '续持相对立即回补'
    # Never display a sign change as two rounded zeroes.
    def signed(value):
        return f"{value:+,.2f}" if abs(value) >= Decimal('0.005') or not value else f"{value:+f}"

    crossings = []
    for role, label in (('CONTINUATION', '续跌至'), ('REBOUND', '反弹至')):
        before, after = (recorded[role] for recorded in margins)
        if trading_hedge._sign(before) == trading_hedge._sign(after):
            continue
        crossings.append(f"{label} {selected[role]['exit_price']} USDT 时，每 BTC {action}的参考差额"
                         f"从 {signed(before)} 变为 {signed(after)} USDT。")
    return (''.join(crossings) + '按主账户吃单费率估算，未计滑点和资金费。') if crossings else ''


def _unassigned_direction(item):
    return item.get('report_id') is None and _automatic_direction(item)


def _automatic_direction(item):
    ref = item.get('decision') or {}
    return (item.get('kind') == 'UPDATE' and item.get('scope') == 'DIRECTION'
            and item.get('subject') == trading_policy.POSITION_SUBJECT
            and item.get('status') == 'OPEN' and item.get('reason') == DEFAULT_DIRECTION_REASON
            and item.get('due_at') is None
            and not any(k in item for k in ('change', 'legacy', 'public_risk', 'destination'))
            and ref.get('kind') == 'PLAN'
            and ref.get('object_id') == trading_decisions.PERSONAL_PREFIX + trading_policy.POSITION_SUBJECT
            and type(ref.get('version')) is int and ref['version'] > 0
            and bool(ref.get('digest')) and item.get('trigger_ref') == ref['digest']
            and item.get('obligation_id') == _obligation_id(item))


def _late_position_base(db, item, draft, current, base_id):
    """A full answer to an earlier request arrived after this unsent risk was recorded."""
    destination = item['destination']
    change = item['change']
    if report_base(db, destination, identity_only=True) != {'report_id': base_id}:
        return None
    received = _by_id(db, base_id, REPORT)['payload']
    if (received.get('status') != 'DELIVERED' or _receiver(received) != _receiver(draft)
            or received['document'].get('base_report_id') != change['base_report_id']
            or not _intact_edition(db, received)):
        return None
    prior = _confirmed_direction(db, received, destination, stamp())
    if (not prior or prior['object_id'] != current['object_id'] or prior['version'] >= item['decision']['version']
            or prior['payload']['policy'].get('basis') != current['payload']['policy'].get('basis')):
        return None
    # A different delivery, even to this user, cannot silently take the
    # place of the original comparison. Verify the overlap on the request.
    late = delayed_readback(received)
    if not late or not (utc(received['attempt']['started_at']) <= utc(item['created_at'])
                        < utc(late['full_readback_at'])):
        return None
    if (draft['document'].get('base_report_id') == change['base_report_id']
            and not utc(item['created_at']) <= utc(draft['created_at']) < utc(late['full_readback_at'])):
        return None
    before = trading_decisions.position_choice(prior['payload']['result']).get('risk')
    if (not before or before not in received['position_line']
            or before in (change['after'], trading_decisions.position_choice(current['payload']['result']).get('risk'))):
        return None
    return {**change, 'before': before, 'base_report_id': base_id}


def revised_position_risk(db, item, draft_id, current, base_id, *, frozen=None):
    """Re-evaluate the complete risk or rationale of a replaced, never-sent edition."""
    subject = trading_policy.POSITION_SUBJECT
    origin = item.get('decision') or {}
    change = item.get('change') or {}
    if (not draft_id or not base_id or not current or item.get('status') != 'OPEN'
            or item.get('kind') != 'UPDATE' or item.get('scope') != 'DIRECTION'
            or item.get('subject') != subject or change.get('impact') != 'RISK'
            or change.get('path') != 'allocation.' + subject or not change.get('base_report_id')
            or origin.get('object_id') != trading_decisions.PERSONAL_PREFIX + subject
            or origin.get('kind') != 'PLAN' or origin.get('digest') != item.get('trigger_ref')
            or current['object_id'] != origin['object_id'] or current['version'] <= origin['version']
            or item['obligation_id'] != _obligation_id(item)):
        return None
    new = trading_decisions.position_choice(current['payload']['result'])
    if not new.get('risk') or new['risk'] == change['after']:
        return None
    if frozen is not None:
        # The sealed replacement carries the original obligation and the
        # verified substitution. An inactive unsent draft may have expired
        # from a recovery set. Never restore its text or infer a dispatch.
        if (item.get('report_id') != frozen['report_id'] or frozen['destination'] != item['destination']
                or (frozen.get('supersedes') or {}).get('report_id') != draft_id
                or frozen['document'].get('base_report_id') != base_id
                or item['obligation_id'] not in frozen['obligation_ids'] or not _intact_edition(db, frozen)):
            return None
        if change['base_report_id'] != base_id:
            change = _late_position_base(db, item, frozen, current, base_id)
            if not change:
                return None
        # Only a service-sealed substitution can carry a new rationale.
        # Do not reinterpret a prior risk substitution or consult an
        # inactive draft after recovery.
        link = (frozen.get('decision_coverage') or {}).get(item['obligation_id']) or {}
        reason = new.get('reason')
        if (link.get('replaces_draft') == draft_id and reason and reason != new['risk']
                and link.get('excerpt') == reason and reason == (new.get('report_focus') or {}).get('reason')
                and change['after'] not in reason and change['base_report_id'] == item['change']['base_report_id']
                and current['source_ref'] == frozen['run_ref'] and trading_decisions.binding(current) in frozen['decisions']):
            return {**change, 'after': reason}
        return {**change, 'after': new['risk']}
    draft = _by_id(db, draft_id, REPORT)['payload']
    if (draft['status'] != 'PENDING' or draft.get('superseded_by') or item.get('report_id') != draft_id
            or draft['attempt_count'] != 0 or draft['attempt'] is not None
            or draft.get('transport') or draft.get('unconfirmed') or draft.get('partial_readback')
            or draft['report_id'] != draft_id or draft['destination'] != item['destination']
            or item['obligation_id'] not in draft['obligation_ids'] or draft['document'].get('limited')
            or not _intact_edition(db, draft)):
        return None
    previous_base = draft['document'].get('base_report_id')
    if previous_base != change['base_report_id']:
        # A later reprice may replace a draft already checked against the
        # recovered base. Require the earlier server-bound substitution.
        link = draft.get('decision_coverage', {}).get(item['obligation_id']) or {}
        if (previous_base != base_id or not link.get('replaces_draft')
                or link['replaces_draft'] != (draft.get('supersedes') or {}).get('report_id')):
            return None
    position = (draft['document'].get('position_explanation') or {}).get('decision')
    if (not position or position not in draft['decisions'] or position['object_id'] != current['object_id']
            or not origin['version'] <= position['version'] < current['version']):
        return None
    prior = trading_decisions._bound_record(Entities(db), origin)
    old = trading_decisions.position_choice(prior['payload']['result'])
    if (not prior['payload']['policy'].get('basis')
            or prior['payload']['policy']['basis'] != current['payload']['policy']['basis']):
        return None
    if old.get('risk') != change['after']:
        # A risk notice may identify the whole explanation rather than
        # the trigger. Only replace like with like on a same-run reprice.
        # An excerpt, a different direction or a new account needs a review.
        left, right = prior['payload'], current['payload']
        reason = new.get('reason')
        snapshot = (left.get('account_basis') or {}).get('snapshot')
        if (position != origin or previous_base != base_id or change['base_report_id'] != base_id
                or old.get('reason') != change['after']
                or old.get('reason') != (old.get('report_focus') or {}).get('reason')
                or not reason or (new.get('report_focus') or {}).get('reason') != reason
                or change['after'] in reason or reason == new['risk']
                or not snapshot or (right.get('account_basis') or {}).get('snapshot') != snapshot
                or not prior.get('source_ref') or not prior['source_ref'] == current['source_ref'] == draft['run_ref']
                or not left['market'] == right['market'] == draft['document'].get('public_market')
                or left['policy'] != right['policy'] or old['decision'] != new['decision']
                or direction_change(prior, current) != 'SAME' or not draft.get('position_line')
                or change['after'] not in draft['position_line']):
            return None
        return {**change, 'after': reason}
    if change['base_report_id'] != base_id:
        change = _late_position_base(db, item, draft, current, base_id)
        if not change:
            return None
    return {**change, 'after': new['risk']}


def repriced_coverage(db, run_ref, notices, decisions, document, body, line):
    """Link explicitly selected same-round price updates to the freshly composed line.

    This derives the excerpt only. Selection, supersession, actual sending,
    readback and discharge still use their original independent checks.
    """
    subject = trading_policy.POSITION_SUBJECT
    explanation = document.get('position_explanation') or {}
    current = explanation.get('decision')
    market = document.get('public_market')
    if (not line or not market or document.get('limited') is not False or document.get('purpose') != 'UPDATE'
            or not current or current not in decisions or explanation.get('market') != market
            or current.get('object_id') != trading_decisions.PERSONAL_PREFIX + subject
            or current.get('kind') != 'PLAN'):
        return {}
    candidates = [item for item in notices if _automatic_direction(item)
                  and item['decision']['version'] < current['version']]
    if (not candidates or _report_position_line({'document': document}) != line
            or not _visible_allocation(document, subject, line, body)):
        return {}
    objects = Entities(db)

    def read(ref):
        row = objects.get('PLAN', ref['object_id'], version=ref['version'])
        if (row and trading_decisions.binding(row) == ref and row['source_ref'] == run_ref
                and row['payload']['market'] == market):
            return row
        return None

    record = read(current)
    if not record or explained_position(record, explanation) != line:
        return {}
    plan = record['payload']
    coverage = {}
    for item in candidates:
        old = read(item['decision'])
        if not old or old['known_ms'] > millis(item['created_at']):
            continue
        prior = old['payload']
        snapshot = (plan.get('account_basis') or {}).get('snapshot')
        if (snapshot and (prior.get('account_basis') or {}).get('snapshot') == snapshot
                and prior['policy'] == plan['policy'] and direction_change(old, record) == 'SAME'
                and prior['result']['decision'] == plan['result']['decision']):
            coverage[item['obligation_id']] = {'excerpt': line}
    return coverage


def reconcile_direction_basis(db, destination, previous, prior, record):
    """Retire an unassigned automatic notice only after its own round corrected the basis."""
    if (previous.get('source') != 'NATIVE_READBACK' or not previous.get('position_line')
            or previous.get('position_pending_review') or not previous.get('receipt_ref')):
        return
    if (trading_decisions.binding(prior) != previous['decision'] or direction_change(prior, record) != 'SAME'
            or record['payload']['policy'].get('source') != prior['payload']['policy'].get('source')):
        return
    active = list(_records(db, destination))
    if any('obligation_id' not in v for v in active):
        return  # Do not interfere with a draft, an unresolved send or a correction.
    objects = Entities(db)
    for item in active:
        ref = item.get('decision') or {}
        if (not _unassigned_direction(item) or ref['object_id'] != record['object_id']
                or not prior['version'] < ref['version'] < record['version']):
            continue
        origin = objects.get('PLAN', ref['object_id'], version=ref['version'])
        revised = objects.adjacent('PLAN', ref['object_id'], ref['version'], successor=True)
        if (not origin or not revised or trading_decisions.binding(origin) != ref
                or origin['source_ref'] != revised['source_ref']
                or origin['payload'].get('market') != revised['payload'].get('market')
                or not (origin['payload'].get('account_basis') or {}).get('snapshot')
                or origin['payload']['account_basis']['snapshot'] != (revised['payload'].get('account_basis') or {}).get('snapshot')
                or direction_change(prior, origin) != 'FUNDING_BASIS_ONLY'
                or direction_change(origin, revised) != 'FUNDING_BASIS_ONLY'
                or direction_change(prior, revised) != 'SAME'):
            continue
        shown = previous_display(db, destination=destination, decision_id=ref['object_id'], at=item['created_at'])
        if not shown or any(shown.get(k) != previous[k] for k in ('report_id', 'receipt_ref', 'decision')):
            continue
        displayed = objects.get('DELIVERY', shown['report_id'])
        report = (displayed or {}).get('payload') or {}
        checked = (report.get('receipt') or {}).get('checked_at')
        if (report.get('destination') != destination or report.get('status') != 'DELIVERED'
                or report.get('text_match') != 'EXACT' or report.get('superseded_by')
                or not checked or millis(checked) > millis(item['created_at'])):
            continue
        notice = _by_id(db, item['obligation_id'], OBLIGATION)
        if notice['active'] and notice['version'] == 1 and notice['payload'] == item:
            proof = {'reason': 'FUNDING_BASIS_ONLY', 'report_id': previous['report_id'],
                     'receipt_ref': previous['receipt_ref'], 'displayed': previous['decision'],
                     'corrected': trading_decisions.binding(revised), 'reviewed': trading_decisions.binding(record)}
            _put(db, item['obligation_id'], notice, {**item, 'status': 'SUPERSEDED', 'resolution': proof},
                 'Same direction after funding basis correction; no display or delivery credit', active=False)


def position_already_displayed(db, destination, record, at):
    decision_id = record['object_id']
    ref = trading_decisions.binding(record)
    previous = previous_display(db, destination=destination, decision_id=decision_id, at=at)
    if not previous or previous['decision'] != ref or previous.get('position_pending_review'):
        return False
    explanation = previous.get('position_explanation') or {}
    confirmed_closed = (position_action(record) == 'NO_POSITION'
                        and record['payload'].get('policy', {}).get('position_status') == 'ABSENT')
    if not explanation.get('reason') and not confirmed_closed:
        return False
    line = explained_position(record, explanation)
    if previous['position_line'] != line:
        return False
    # An unresolved send may show an older decision or its older explanation, including in a risk edition.
    for report in _records(db, destination):
        if report.get('status') not in {'SENDING', 'UNKNOWN'}:
            continue
        visible = _report_position_line(report)
        binding = next((r for r in report.get('decisions', []) if r['object_id'] == decision_id), None)
        if visible is None and binding is None:
            continue
        document = report.get('document') or {}
        inherited = binding is None and document.get('limited') and explanation.get('decision') == ref
        if (visible != line or (document.get('position_explanation') or {}) != explanation
                or (binding != ref and not inherited)
                or 'allocation.' + trading_policy.POSITION_SUBJECT in document.get('pending_review', {})):
            return False
    return True


def _capacity_block(record, at):
    # A full conversation is terminal for the destination. A generic failure,
    # an uncertain send, and a rejection of one report have different scopes.
    if record.get('status') != 'BLOCKED' or not record.get('report_id'):
        return None
    receipt = record.get('receipt') or {}
    proof = receipt.get('dispatch_evidence') or {}
    attempt = record.get('attempt') or {}
    code = proof.get('code')
    if not code:
        # The original non-dispatch receipt quotes the native error verbatim.
        if not re.search(r'\bisError=true[、, ]+detail\.code=conversation_too_large\b', proof.get('detail') or ''):
            return None
        code = 'conversation_too_large'
    if (code != 'conversation_too_large' or attempt.get('request_ref') or attempt.get('request')
            or (record.get('transport') or {}).get('status') in ('ACCEPTED', 'PROCESSING')
            or attempt.get('destination') != _receiver(record)
            or not receipt.get('checked_at') or millis(receipt['checked_at']) > millis(at)):
        return None
    _non_dispatch(record, receipt)
    return {'code': code, 'ready_to_send': False, 'report_id': record['report_id'],
            'attempt_id': attempt['attempt_id'], 'checked_at': receipt['checked_at']}


def _dispatch_constraints(records, destination, at):
    """An uncertain display can only be read back. It is not a capacity refusal."""
    channel = _channel(destination)
    out, waiting = {}, []
    for item in records:
        if not item.get('destination') or _channel(item['destination']) != channel:
            continue
        if item.get('status') in ('SENDING', 'UNKNOWN') and item.get('report_id'):
            attempt = item.get('attempt') or {}
            waiting.append({'report_id': item['report_id'], 'attempt_id': attempt.get('attempt_id'),
                            'status': item['status'], 'partial': bool(item.get('partial_readback'))})
        elif block := _capacity_block(item, at):
            out.setdefault('dispatch_blocked', block)
    if waiting:
        out['readback_required'] = {'ready_to_send': False, 'attempts': sorted(waiting, key=lambda x: x['report_id'])}
    return out


def dispatch_constraints(db, destination, *, at=None):
    return _dispatch_constraints(_records(db, destination), destination, at)


def capacity_block(db, destination, *, at=None):
    return dispatch_constraints(db, destination, at=at).get('dispatch_blocked')


def _require_dispatchable(db, destination):
    if capacity_block(db, destination):
        raise Conflict('conversation_too_large. Delivery to the full conversation is blocked. '
                       'Keep feedback due and continue decision review without a new dispatch')


def context(db, *, destination, at=None, readback=False):
    at = utc(at)
    day = at.astimezone(DAY).date().isoformat()
    last = db.metadata(_last_key(destination))
    credited = db.metadata(_day_key(destination, day))
    if last and millis(last['completed_at']) <= millis(at):
        if last.get('archived_confirmation'):
            report = db.metadata(last['archived_confirmation'])
            last = {**last, 'body': publication.display(report['receipt'])['body'], 'source': 'ARCHIVED_NATIVE_READBACK'}
        else:
            report = _by_id(db, last['report_id'], REPORT)['payload']
            last = ({**last, **_readback_times(report), 'body': publication.display(report['receipt'])['body'],
                     'source': 'NATIVE_READBACK'} if utc(report['receipt']['checked_at']) <= at else None)
    else:
        last = None
    obligations, pending, reconcile = [], [], []
    for record in _records(db, destination):
        if 'obligation_id' in record:
            obligations.append(record)
        elif record.get('status') in {'PENDING', 'NOT_SENT_CONFIRMED'}:
            pending.append({**record, 'body': _body(db, record)})
        else:
            if readback and record.get('status') in ('SENDING', 'UNKNOWN', 'CORRECTION_REQUIRED'):
                record = {**record, 'body': _body(db, record)}
            reconcile.append(record)
    route = receiver(db, destination)
    delivered_today = bool(credited and millis(credited['completed_at']) <= millis(at) and not route['first_report_due'])
    constraints = _dispatch_constraints(reconcile, destination, at)
    return {**route, 'day': day, 'daily_due': not delivered_today, 'last_delivered': last,
            'notifications': publication.pending(db, destination),
            **constraints,
            'obligations': obligations, 'pending': pending, 'reconcile': reconcile,
            'due_obligation_ids': [item['obligation_id'] for item in obligations if item['status'] == 'OPEN'
                                   and (item['due_at'] is None or utc(item['due_at']) <= at)],
            'archived_attempts': _archived_attempts(db, destination)}


def require_report(db, *, subject, trigger_ref, reason, kind='UPDATE', due_at=None, legacy_destination=None,
                   decision=None, scope=None, change=None, assessed_change=False):
    _text(subject, 'feedback subject')
    _text(trigger_ref, 'original feedback trigger')
    _text(reason, 'why feedback is needed')
    if kind not in {'UPDATE', 'DAILY', 'RISK', 'CORRECTION'}:
        raise ValueError('invalid feedback purpose')
    due_at = stamp(due_at) if due_at is not None else None
    return _require_obligation(db, kind=kind, subject=subject, trigger_ref=trigger_ref,
                               reason=reason, due_at=due_at, legacy_destination=legacy_destination, decision=decision,
                               scope=scope, change=change, assessed_change=assessed_change)


def _obligation_id(value):
    change = value.get('change')
    if change:
        if change['impact'] == 'PLAN_READY':
            return OBLIGATION + identity(_channel(value['destination']), value['kind'], value['subject'],
                                         change['impact'], value['trigger_ref'])
        # Another market version or portfolio binding can adopt exactly the same unsent change.
        parts = [_channel(value['destination']), value['kind'], value['subject'], change['base_report_id'],
                 change['path'], change['impact'], change['before'], change['after']]
        if value.get('recurrence_of'):
            parts.extend(('RECURRENCE', value['decision']['version'], value['trigger_ref']))
        return OBLIGATION + identity(*parts)
    parts = [value['kind'], value['subject'], value['trigger_ref']]
    if 'scope' in value:
        parts.extend((value['scope'], value['decision']['version']))
    return OBLIGATION + identity(*parts)


def pending_public_risks(db, destination):
    return [{'obligation_id': item['obligation_id'], **item['public_risk']} for item in _records(db, destination)
            if item.get('public_risk') and item.get('destination') == destination
            and item['status'] == 'OPEN' and not item['report_id']]


def risk_note(db, destination, event_ref):
    key = _obligation_id({'kind': 'RISK', 'subject': 'material-feedback', 'trigger_ref': identity([], event_ref)})
    record = Entities(db).get('DELIVERY', key)
    if record and record['payload'].get('public_risk'):
        if record['payload'].get('destination') != destination:
            raise Conflict('recover the original risk feedback at its bound destination')
        return record['payload']['public_risk']


def defer_public_risk(db, destination, support, params, missing, *, review_ref=None):
    event = support['event_ref']
    note = {'event_ref': event, 'valid_until': support['valid_until'], 'assessed_at': params['assessed_at'],
            'text': params['changes']['risks']['conditions'], 'pending_review': params.get('pending_review', [])}
    if review_ref:
        note['review_ref'] = review_ref
    if not isinstance(note['text'], str) or not note['text'].strip() or SECRET.search(note['text']):
        raise ValueError('provide the verified public risk text to retain it until a complete edition is available')
    if not isinstance(note['pending_review'], list) or not all(isinstance(p, str) and p for p in note['pending_review']):
        raise ValueError('pending risk review items must be report paths')
    value = require_report(db, subject='material-feedback', trigger_ref=identity([], event), reason=params['reason'],
                           kind='RISK', legacy_destination=destination)
    original = risk_note(db, destination, event)
    if original and (original['valid_until'] != note['valid_until'] or original['text'] != note['text']):
        raise Conflict('the original public risk wording and its validity are already retained')
    if not original and value['status'] == 'OPEN' and not value['report_id']:
        row = _by_id(db, value['obligation_id'], OBLIGATION)
        _put(db, value['obligation_id'], row, {**value, 'destination': destination, 'public_risk': note},
             'Keep the verified public event until its complete source edition is ready')
    return {'status': 'AWAITING_REPORT_BASIS' if not value['report_id'] else value['status'],
            'obligation_id': value['obligation_id'], 'report_id': value['report_id'], 'missing': missing}


def _existing_obligation(db, value, legacy_destination):
    objects = Entities(db)
    prior = objects.get('DELIVERY', _obligation_id(value))
    if prior is None and 'change' in value:
        original = {k: v for k, v in value.items() if k not in {'change', 'destination'}}
        prior = objects.get('DELIVERY', _obligation_id(original))
        if prior and prior['payload'].get('destination') not in (None, legacy_destination):
            prior = None
    if prior is not None or legacy_destination is None or 'scope' in value:
        return prior
    channel = _channel(legacy_destination)
    kind, subject, trigger_ref = (value[field] for field in ('kind', 'subject', 'trigger_ref'))
    legacy_identity = (channel, kind, trigger_ref) if kind == 'ARCHIVED' else (channel, kind, subject, trigger_ref)
    return objects.get('DELIVERY', OBLIGATION + identity(*legacy_identity))


def _recurring_basket_change(db, prior, payload, identifier):
    """A real A -> B after an unseen A -> B -> A needs its own new open revision."""
    old = prior['payload']
    proof = old.get('resolution') or {}
    ref = payload.get('decision') or {}
    restored = proof.get('restored_by') or {}
    if (prior['active'] or prior['object_id'] != identifier or old.get('status') != 'SUPERSEDED'
            or proof.get('kind') != 'REVERTED_BEFORE_DISPATCH' or payload.get('kind') != 'UPDATE'
            or not payload.get('change') or payload['change'] != old.get('change')
            or payload.get('destination') != old.get('destination') or ref.get('kind') != 'PLAN'
            or ref.get('object_id') != restored.get('object_id') or ref.get('digest') != payload['trigger_ref']
            or ref.get('version', 0) <= restored.get('version', 0)):
        return False
    member = trading_decisions.current_decision(db, payload['subject'])
    return bool(member and member['active'] and trading_decisions.binding(member) == ref
                and basket_change(report_base(db, payload['destination']), member) == payload['change'])


def _recurring_spot_change(db, prior, payload, identifier):
    old = prior['payload']
    resolution = old.get('resolution') or {}
    if (payload.get('subject') != 'spot' or payload['decision'].get('object_id') != trading_portfolio.OBJECT_ID
            or prior['active'] or prior['object_id'] != identifier
            or old.get('status') != 'SUPERSEDED' or old.get('change') != payload['change']
            or old.get('destination') != payload['destination']
            or resolution.get('kind') not in ('SPOT_REPLACED_BEFORE_DISPATCH', 'SPOT_REVERTED_BEFORE_DISPATCH')
            or payload['decision']['version'] <= resolution['portfolio']['version']):
        return False
    current = trading_portfolio.current(db)
    base = report_base(db, payload['destination'])
    return bool(base and trading_portfolio.effective(current, stamp()) and current['digest'] == payload['trigger_ref']
                and trading_decisions.binding(current) == payload['decision']
                and _spot_change(base, current, trading_report.displayed_modules(base)['allocation']) == payload['change'])


def _notice_identity(db, payload, target):
    identifier = _obligation_id(payload)
    prior = _existing_obligation(db, payload, target)
    if (payload.get('kind') != 'UPDATE' or not payload.get('change')
            or (payload.get('decision') or {}).get('kind') != 'PLAN' or (prior and prior['active'])):
        return identifier, prior
    # A retired entity stays retired. A later occurrence has an independent
    # identity. Deduplicate that occurrence even after the first one expires.
    for item in _records(db, target):
        if item.get('recurrence_of') == identifier and item.get('destination') == target:
            current = _by_id(db, item['obligation_id'], OBLIGATION)
            return current['object_id'], current
    if prior and (_recurring_basket_change(db, prior, payload, identifier)
                  or _recurring_spot_change(db, prior, payload, identifier)):
        payload['recurrence_of'] = identifier
        identifier = _obligation_id(payload)
        prior = Entities(db).get('DELIVERY', identifier)
    return identifier, prior


def _require_obligation(db, *, kind, subject, trigger_ref, reason, due_at, legacy=None, legacy_destination=None,
                        decision=None, scope=None, change=None, assessed_change=False):
    payload = {'subject': subject, 'trigger_ref': trigger_ref, 'reason': reason, 'kind': kind, 'due_at': due_at,
               'created_at': stamp(), 'report_id': None, 'status': 'OPEN'}
    if decision is not None:
        payload['decision'] = decision
    if scope is not None:
        payload['scope'] = scope
    if change is not None:
        payload.update(change=change, destination=validate_destination(legacy_destination))
    elif subject == PORTFOLIO_RISK:
        payload['destination'] = validate_destination(legacy_destination)
    identifier, prior = _notice_identity(db, payload, legacy_destination)
    if prior:
        return prior['payload']
    restriction = db.metadata('trading.display.notice.' + identity(identifier))
    if restriction:
        return {**payload, 'obligation_id': identifier, 'status': 'DISPLAY_RESTRICTED',
                'report_id': restriction['report_id']}
    payload['obligation_id'] = identifier
    if assessed_change and subject == 'spot' and change and change['impact'] == 'PLAN':
        payload['unserved_comparison'] = _comparison_identity(payload)
    if legacy is not None:
        payload['legacy'] = legacy
    _put(db, identifier, None, payload, 'Record required feedback')
    return payload


def get(db, *, report_id):
    value = _by_id(db, report_id, REPORT)['payload']
    return {**value, 'body': _body(db, value)}


def attempt_review(db, *, destination, run_ref, attempt):
    """Read one original attempt without beginning a send or rebuilding today's report."""
    _exact(attempt, 'report_id attempt_id', 'report attempt')
    row = _by_id(db, attempt['report_id'], REPORT)
    report = row['payload']
    sent = report.get('attempt') or {}
    state = report['status']
    # A new run owns its own work, but can reconcile an outstanding
    # display in the original channel. Never use today's route in its place.
    recoverable = row['active'] and state in ('SENDING', 'UNKNOWN') and sent.get('run_ref')
    if (report['report_id'] != attempt['report_id'] or report['destination'] != destination
            or sent.get('destination') != _receiver(report)
            or (sent.get('run_ref') != run_ref and not recoverable)
            or sent.get('attempt_id') != _text(attempt['attempt_id'], 'original attempt id')):
        raise Conflict('match the original channel, report and exact outstanding or current send attempt')
    result = {**attempt, 'status': state, 'ready_to_send': False}
    if state == 'DELIVERED':
        receipt = report['receipt']
        if receipt['attempt_id'] != sent['attempt_id']:
            raise Conflict('the final receipt belongs to a different attempt')
        if report.get('publication'):
            notice = publication.notification(db, report['report_id'])
            # Only the notification for this exact private page revision
            # can establish visibility. An empty queue establishes nothing.
            if (notice and notice.get('attempt_id') == sent['attempt_id']
                    and notice.get('report_id') == report['report_id'] and notice.get('run_ref') == run_ref
                    and notice.get('receiver') == sent.get('destination')
                    and notice.get('page_ref') == (receipt.get('page') or {}).get('record_ref')
                    and (notice['state'] != 'VISIBLE' or (notice.get('message_ref') and notice.get('checked_at')
                         and db.metadata('trading.notice.message.' + identity(
                             notice['receiver']['thread_id'], notice['message_ref'])) == report['report_id']))):
                result['notification'] = {k: notice[k] for k in ('state', 'checked_at', 'message_ref', 'page_ref') if k in notice}
        return {**result, 'checked_at': receipt['checked_at'], 'completed_at': publication.display(receipt)['completed_at'],
                'receipt_link': receipt_link(report, run_ref, destination), 'text_match': report['text_match']}
    if not row['active'] or state not in ('SENDING', 'UNKNOWN', 'CORRECTION_REQUIRED'):
        return result
    if report.get('publication'):
        return {**result, 'publication': report['publication'], 'body': _body(db, report),
                'body_hash': report['body_hash'], 'attempt': sent}
    original = sent.get('request')
    binding = {k: sent[k] for k in ('attempt_id', 'anchor_ref', 'started_at')}
    if original:
        binding['request'] = {k: original[k] for k in ('request_ref', 'request_started_at')}
    return {**result, 'destination': _receiver(report), 'attempt': binding,
            'body_hash': report['body_hash'], 'body': _body(db, report), 'request_prefix': _request_body(''),
            'transport': report.get('transport'), 'unconfirmed': report.get('unconfirmed'),
            **({'observed_prefix': report['partial_readback']['assistant']} if report.get('partial_readback') else {})}


def check_displayed_correction(db, destination, original, event):
    report = _by_id(db, event, REPORT)['payload']
    if (report['status'] != 'DELIVERED' or _channel(report['destination']) != _channel(destination)
            or _confirmed_display(db, report, report['receipt']) == 'MISMATCH'):
        raise Conflict('the correction must refer to a confirmed display at this destination')
    if original is not None:
        _exact(original, 'report_id reason', 'report replacement')
        if original['report_id'] != event:
            draft = _by_id(db, original['report_id'], REPORT)['payload']
            if draft.get('document', {}).get('corrects') != event:
                raise Conflict('replace the outstanding draft of this correction')


def spot_in_lead(document, decision, passage, body):
    """Require a complete unique sentence inside a whole adopted passage in this decision's actual lead."""
    joint = (document or {}).get('portfolio_conclusion') or {}
    return bool(decision and decision.get('kind') == 'PLAN'
                and decision.get('object_id') == trading_portfolio.OBJECT_ID
                and joint.get('source') == decision and passage
                and any(passage == source or trading_report.exact_passage(source, passage)
                        for source in trading_report.spot_lead_passages(document))
                and trading_report.portfolio_lead(joint) in body)


def absorbed_spot_changes(db, document, notices, refs, body):
    """Keep explicit excerpts. Only the current lead may carry an entire adopted spot change."""
    if (document.get('purpose') not in ('DAILY', 'UPDATE') or document.get('limited')
            or document.get('pending_review') or document.get('correction_reason')):
        return notices
    protected, covered = [], set()
    for notice in notices:
        change = notice.get('change') or {}
        origin = notice.get('decision')
        current = (document.get('portfolio_conclusion') or {}).get('source')
        if (notice.get('subject') != 'spot' or change.get('path') != 'allocation.spot' or not origin
                or current not in refs or not spot_in_lead(document, current, change.get('after'), body)):
            protected.append(notice)
            continue
        if current != origin:
            # A second adoption can change only the lead wording. Preserve the
            # notice unless the very same run retained the entire spot decision.
            try:
                old = trading_portfolio.bound(Entities(db), origin)
                new = trading_portfolio.bound(Entities(db), current)
                if (old['object_id'] != new['object_id'] or old['version'] >= new['version']
                        or old['source_ref'] != new['source_ref']
                        or old['payload']['market'] != new['payload']['market']
                        or old['payload']['spot_discipline'] != new['payload']['spot_discipline']):
                    protected.append(notice)
                    continue
            except (Conflict, KeyError, FileNotFoundError, ValueError, TypeError):
                protected.append(notice)
                continue
        covered.add(change['after'])
    if covered and document.get('change_leads'):
        document['change_leads'] = [line for line in document['change_leads']
                                    if line['path'] != 'allocation.spot' or line['quote'] not in covered]
    return protected


def _check_decision_coverage(db, obligation, decisions, body, coverage, position_line=None, document=None, *, frozen=None):
    # Event and daily notifications also have trigger references. Only an actual
    # decision version under the original subject establishes a decision binding.
    event = obligation.get('public_risk')
    if event:
        expired = millis(event['valid_until']) <= millis()
        if not expired and coverage is None and event['text'] in body:
            return
        _exact(coverage, 'excerpt', 'review of the retained public risk')
        excerpt = _text(coverage['excerpt'], 'current impact of the original public risk')
        if excerpt not in body or (expired and excerpt == event['text']):
            raise Conflict('explain the reviewed effect of the retained public risk in this edition')
        return
    subject = obligation['subject']
    origin = obligation.get('decision')
    if origin is None and HASH.fullmatch(obligation['trigger_ref']) and len(subject) <= 240:
        possible = (entity_key('DECISION', trading_decisions.MARKET_PREFIX + subject),
                    entity_key('PLAN', trading_decisions.PERSONAL_PREFIX + subject))
        origin = db.one('SELECT e.kind,e.object_id,v.version,v.digest FROM entities e JOIN entity_versions v '
                        'ON e.entity_key=v.entity_key WHERE v.entity_key IN (%s,%s) AND v.digest=%s '
                        'AND v.known_ms<=%s ORDER BY v.version DESC LIMIT 1',
                        (*possible, obligation['trigger_ref'], millis(obligation['created_at'])))
    ref = next((r for r in decisions if origin and r['kind'] == origin['kind']
                and r['object_id'] == origin['object_id']), None)
    if subject == PORTFOLIO_RISK:
        lead = (document or {}).get('portfolio_conclusion') or {}
        choice = lead.get('choice') or {}
        if (not ref or ref['kind'] != 'PLAN' or ref['object_id'] != trading_portfolio.OBJECT_ID
                or lead.get('source') != ref or 'response_needed' not in choice or document.get('limited')
                or ref['version'] < origin['version'] or (ref['version'] == origin['version'] and ref != origin)):
            raise Conflict('bind the actual portfolio risk judgement to the full current decision')
        shown = trading_report.response_text(choice)
        if shown not in trading_report.portfolio_lead(lead) or shown not in body:
            raise Conflict('show the adopted portfolio risk and its effect')
        if ref != origin or coverage is not None:
            _exact(coverage, 'excerpt', 'successor portfolio risk judgement')
            if coverage['excerpt'] != shown:
                raise Conflict('cite the full successor risk statement including the need to respond')
        return
    change = obligation.get('change')
    if change and change['impact'] == 'PLAN_READY' and subject in document.get('member_order', []):
        updates = document.get('execution_updates', [])
        if not any(update['obligation_id'] == obligation['obligation_id'] and update['decision'] == origin
                   and update['subject'] == subject and update['judgement'] == change['after'] for update in updates):
            raise Conflict('show the original user-accepted plan and its verified execution condition')
        return
    if change and ref and not (coverage or {}).get('policy'):
        if ref['version'] < origin['version'] or (ref['version'] == origin['version'] and ref != origin):
            raise Conflict('cite the original material decision or its reviewed successor')
        section, item = change['path'].split('.', 1)
        visible = [trading_report.displayed_modules(document)[section].get(item, '')]
        visible.extend(lead['quote'] for lead in trading_report.lead_excerpts(document.get('presentation', {}))
                       if lead['path'] == change['path'])
        if coverage and 'reviewed_position' in coverage:
            _exact(coverage, 'reviewed_position', 'current risk for an unassigned alert')
            current = trading_decisions._bound_record(Entities(db), ref, current=True)
            key = obligation['obligation_id']
            first = Entities(db).get('DELIVERY', key, version=1)
            original = first['payload']
            if frozen is not None:
                if (key not in frozen['obligation_ids'] or frozen['destination'] != original['destination']
                        or frozen['decision_coverage'].get(key) != coverage or not _intact_edition(db, frozen)):
                    raise Conflict('the displayed revision needs its original sealed edition')
                original = {**original, 'report_id': frozen['report_id']}
            proof = _risk_revision(db, first, obligation['destination'], current, document['assessed_at'])
            if (not proof or coverage['reviewed_position'] != proof or original != obligation
                    or not _risk_shown(current, document, position_line, body, proof)):
                raise Conflict('display the complete, independently reviewed position risk and current trigger')
            return
        if coverage and 'replaces_draft' in coverage:
            _exact(coverage, 'replaces_draft excerpt', 'reassessed position risk')
            record = trading_decisions._bound_record(Entities(db), ref, current=True)
            revised = revised_position_risk(db, obligation, coverage['replaces_draft'], record,
                                            document.get('base_report_id'), frozen=frozen)
            explanation = document.get('position_explanation') or {}
            if (not revised or document.get('limited') or document.get('purpose') not in {'DAILY', 'UPDATE'}
                    or explanation.get('decision') != ref or explanation.get('market') != record['payload']['market']
                    or coverage['excerpt'] != revised['after'] or not position_line
                    or explained_position(record, explanation) != position_line
                    or revised['after'] not in position_line or change['after'] in position_line.replace(revised['after'], '')
                    or not _visible_allocation(document, subject, position_line, body)):
                raise Conflict('the current position must display its reassessed risk in place of the unsent clause')
            return
        excerpt = change['after']
        if coverage is not None:
            _exact(coverage, 'excerpt', 'displayed investment change')
            excerpt = _text(coverage['excerpt'], 'displayed investment change')
        in_lead = (subject == 'spot' and change['path'] == 'allocation.spot'
                   and spot_in_lead(document, ref, excerpt, body))
        if change['after'] not in excerpt or not (in_lead or any(excerpt in text for text in visible)):
            if subject == trading_policy.POSITION_SUBJECT:
                raise Conflict('保护段未覆盖原变更。核原义务 change.after、已采用的整段理由及改判条件。'
                               '替换未发稿须按原 report_id 给 supersedes。同轮同账户同方向重评可替换完整理由。'
                               '片段、已发稿和方向改变须独立复核，不照抄失效原句')
            raise Conflict('show the material judgement or its reviewed excerpt in the affected report item')
        return
    if subject == trading_policy.POSITION_SUBJECT and origin and position_line and ref:
        if ref['version'] < origin['version'] or (ref['version'] == origin['version'] and ref != origin):
            raise Conflict('cite the adopted original position decision or its actual successor')
        if coverage is not None:
            _exact(coverage, 'excerpt', 'position direction coverage')
            if coverage['excerpt'] != position_line:
                raise Conflict('the original position obligation is displayed only through its adopted direction')
        elif ref != origin:
            raise Conflict('identify the successor direction displayed in the original position allocation item')
        return
    if coverage is None:
        if origin and ref != origin:
            raise Conflict('cite the original decision or explain its successor in the report: ' + subject)
        return
    if not origin:
        raise Conflict('decision coverage needs an identifiable original decision')
    if 'policy' not in coverage:
        _exact(coverage, 'excerpt', 'successor decision coverage')
        excerpt = _text(coverage['excerpt'], 'displayed explanation of the decision')
        shown = body
        if document and document.get('modules'):
            modules = trading_report.displayed_modules(document)
            if origin['kind'] == 'PLAN':
                shown = modules['allocation'].get(subject, '')
            else:
                shown = '\n\n'.join(text for section, items in modules.items() if section != 'allocation'
                                      for text in items.values())
        if not ref or ref['version'] < origin['version'] or (ref['version'] == origin['version'] and ref != origin) or excerpt not in shown:
            raise Conflict('the cited decision and its owed explanation must appear in the appropriate report item')
        return
    _exact(coverage, 'policy excerpt', 'retired decision coverage')
    excerpt = _text(coverage['excerpt'], 'displayed explanation of the retired decision')
    owner = trading_policy.confirmed_scope_end(db, subject) if origin['kind'] == 'PLAN' else None
    if not owner or trading_decisions.binding(owner) != coverage['policy'] or excerpt not in body:
        raise Conflict('retired decision coverage needs the confirmed scope ending and its displayed explanation')


def covered_updates(notices, destination, decisions, document, body):
    """Include an unassigned allocation change only when this edition shows its exact decision and text."""
    if (document.get('purpose') not in ('DAILY', 'UPDATE') or not document.get('base_report_id')
            or 'allocation' not in document.get('modules', {})):
        return
    allocation = trading_report.displayed_modules(document)['allocation']
    for item in notices:
        change = item.get('change') or {}
        decision = item.get('decision') or {}
        subject = item['subject']
        path = 'allocation.' + subject
        if (item['kind'] == 'UPDATE' and item['status'] == 'OPEN' and item['report_id'] is None
                and item.get('destination') == destination and decision.get('kind') == 'PLAN'
                and decision in decisions and change.get('impact') in {'PLAN', 'RISK', 'VALUE'}
                and change.get('base_report_id') == document['base_report_id'] and change.get('path') == path
                and path not in document.get('pending_review', {}) and change.get('after')
                and (change['after'] in allocation.get(subject, '') or
                     subject == 'spot' and spot_in_lead(document, decision, change['after'], body))
                and change['after'] in body):
            yield item


def _frozen_id(destination, body_hash, document, obligation_ids, decisions, complete, support,
               supersedes, decision_coverage, position_line, receiving=None, page=None):
    parts = [destination, body_hash, document, sorted(obligation_ids), decisions, complete, support,
             supersedes['report_id'] if supersedes else None]
    if decision_coverage:
        parts.append(decision_coverage)
    if position_line:
        parts.append(position_line)
    if receiving is not None and receiving != destination:
        parts.append({'receiver': receiving})
    if page:
        parts.append({'publication': page})
    return REPORT + identity(*parts)


def _intact_edition(db, report):
    key = _frozen_id(report['destination'], report['body_hash'], report['document'], report['obligation_ids'],
                     report['decisions'], report['complete'], report.get('support'), report.get('supersedes'),
                     report.get('decision_coverage'), report.get('position_line'), _receiver(report), report.get('publication'))
    return key == report['report_id'] and trading_report.render(report['document']) == _body(db, report)


def check_receiver_edition(route, document, complete):
    if route['first_report_due'] and (not complete or document.get('limited')
                                      or (document.get('presentation') or {}).get('shorten')):
        raise Conflict('send the complete current edition to the new receiver before intraday excerpts')


def check_replacement(prior_report, destination, document, decisions, obligation_ids):
    """Compare the proposed edition to its actual predecessor using canonical decision order."""
    if (_channel(prior_report['destination']) != _channel(destination)
            or (prior_report.get('superseded_by') and prior_report['status'] != 'DELIVERED')):
        raise Conflict('replacement requires the active original report and destination')
    if prior_report['status'] in {'SENDING', 'UNKNOWN'}:
        raise Conflict('verify the original delivery before replacing its report or moving its feedback')
    if prior_report['status'] == 'DISPLAY_RESTRICTED':
        raise Conflict('do not replace a restricted display')
    if prior_report['status'] == 'BLOCKED':
        raise Conflict('the rejected original delivery needs recovery in its original authorization scope')
    corrected_display = (prior_report['status'] == 'DELIVERED' and document['purpose'] == 'CORRECTION'
                         and document.get('corrects') == prior_report['report_id'])
    if prior_report['status'] == 'DELIVERED' and not corrected_display:
        raise Conflict('use a correction to address a report already displayed')
    if not corrected_display and not set(prior_report['obligation_ids']) <= set(obligation_ids):
        raise Conflict('replacement must explicitly cover the prior feedback obligations')
    old_document = prior_report.get('document')
    needs_recomposition = (prior_report['status'] in {'PENDING', 'NOT_SENT_CONFIRMED'}
                           and (old_document is None or not old_document.get('seeded')
                                or not old_document.get('public_market')
                                or old_document.get('public_copy_id') != document.get('public_copy_id')
                                or old_document.get('risk_public_copy') != document.get('risk_public_copy')
                                or old_document.get('legacy_public_review') != document.get('legacy_public_review')
                                or old_document.get('seed_sources') != document.get('seed_sources')
                                or old_document['base_report_id'] != document['base_report_id']
                                or _risk_window_changed(old_document, document['assessed_at'])))
    if (not needs_recomposition and prior_report['decisions'] == decisions
            and set(prior_report['obligation_ids']) == set(obligation_ids)
            and prior_report['status'] != 'CORRECTION_REQUIRED'):
        raise Conflict('replacement requires changed related decisions or a documented communication correction. '
                       '仅改写理由不能替换原稿。核原决定、义务、实收底稿和实际风险变化。勿为替稿重复采用或只刷新价格。')


def prepare(db, *, destination, body, document, decisions, obligation_ids, reason, run_ref, complete,
            supersedes=None, support=None, legacy_coverage=None, decision_coverage=None, position_line=None,
            feedback_assessment=None):
    destination = validate_destination(destination)
    _require_dispatchable(db, destination)
    for value, name in ((body, 'frozen report body'), (reason, 'report reason'), (run_ref, 'original run')):
        _text(value, name)
    if type(complete) is not bool:
        raise ValueError('report coverage must state whether it is complete')
    if SECRET.search(body):
        raise ValueError('report contains private credential material')
    if body != trading_report.render(document):
        raise Conflict('the frozen body must be the rendered complete report edition')
    body_bytes = body.encode('utf-8')
    body_hash = fingerprint(body_bytes)
    if support is not None:
        _exact(support, 'event_ref valid_until', 'limited public report evidence')
        if (complete or decisions
                or not HASH.fullmatch(_text(support['event_ref'], 'verified material event reference').removeprefix('sha256:'))
                or millis(support['valid_until']) <= millis()):
            raise Conflict('the verified public evidence needs a live report window')
    if (not isinstance(decisions, list) or (not decisions and (complete or support is None))
            or len({encode(v) for v in decisions}) != len(decisions)):
        raise ValueError('report requires distinct approved decision references')
    if not isinstance(obligation_ids, list) or not obligation_ids or len(set(obligation_ids)) != len(obligation_ids):
        raise ValueError('report requires distinct open feedback obligations')
    decisions = sorted(decisions, key=encode)
    if supersedes is not None:
        _exact(supersedes, 'report_id reason', 'report replacement')
        _text(supersedes['reason'], 'material reason for replacement')
    if legacy_coverage is None:
        legacy_coverage = {}
    if not isinstance(legacy_coverage, dict) or not set(legacy_coverage) <= set(obligation_ids):
        raise ValueError('coverage must name the actual original outstanding feedback')
    if decision_coverage is None:
        decision_coverage = {}
    if (not isinstance(decision_coverage, dict) or not decision_coverage.keys() <= set(obligation_ids)
            or any(not isinstance(value, dict) for value in decision_coverage.values())):
        raise ValueError('decision coverage requires an original obligation and its exact displayed explanation')
    route = receiver(db, destination)
    if not support:
        check_receiver_edition(route, document, complete)
    if db.metadata('trading.display.restriction.' + identity(body_hash)):
        raise Conflict('a restricted display cannot be submitted again or routed to another conversation')
    page = publication.target(db)
    key = _frozen_id(destination, body_hash, document, obligation_ids, decisions, complete, support,
                     supersedes, decision_coverage, position_line, route['receiver'], page)
    prior = Entities(db).get('DELIVERY', key)
    if prior:
        return {**prior['payload'], 'body': body}
    _check_report_base(db, destination, document['base_report_id'])
    obligations = [_by_id(db, item, OBLIGATION) for item in obligation_ids]
    old = _by_id(db, supersedes['report_id'], REPORT) if supersedes else None
    for row in obligations:
        entry = row['payload']
        _check_decision_coverage(db, entry, decisions, body, decision_coverage.get(entry['obligation_id']),
                                 position_line, document)
        bound = entry.get('destination')
        if not row['active'] or (bound is not None and _channel(bound) != _channel(destination)):
            raise Conflict('only open obligations for the original approved destination may be covered')
        if entry['kind'] == 'DAILY' and not complete:
            raise Conflict('a limited update cannot satisfy the complete daily report')
        if entry['kind'] == 'ARCHIVED':
            _text(legacy_coverage.get(entry['obligation_id']), 'how this new report covers the original meaning')
        elif entry['obligation_id'] in legacy_coverage:
            raise ValueError('legacy coverage must address a retained original review')
        if entry['report_id'] is not None and (old is None or entry['report_id'] != old['object_id']):
            raise Conflict('an active report already owns this feedback; review its replacement explicitly')
    if old:
        check_replacement(old['payload'], destination, document, decisions, obligation_ids)
    if db.put_blob(body_bytes) != body_hash:
        raise Conflict('stored report bytes differ from the submitted body')
    payload = {'report_id': key, 'destination': destination, 'body_hash': body_hash, 'publication': page,
               'document': document,
               'decisions': decisions, 'obligation_ids': obligation_ids, 'reason': reason,
               'run_ref': run_ref, 'complete': complete, 'status': 'PENDING', 'created_at': stamp(), 'attempt': None,
               'attempt_count': 0, 'supersedes': supersedes}
    if route['receiver'] != destination:
        payload['receiver'] = route['receiver']
    if feedback_assessment is not None:
        payload['feedback_assessment'] = {**feedback_assessment, 'report_id': key}
    if support is not None:
        payload['support'] = support
    if legacy_coverage:
        payload['legacy_coverage'] = legacy_coverage
    payload['decision_coverage'] = decision_coverage
    if position_line:
        payload['position_line'] = position_line
    _put(db, key, None, payload, 'Freeze reviewed report', dependencies=_body_dependency(payload))
    if old and old['payload']['status'] != 'DELIVERED':
        prior_report = {**old['payload'], 'superseded_by': key}
        if prior_report['status'] in {'PENDING', 'NOT_SENT_CONFIRMED'}:
            prior_report['status'] = 'SUPERSEDED'
        _put(db, old['object_id'], old, prior_report, supersedes['reason'],
             active=False, dependencies=_body_dependency(prior_report))
    for row in obligations:
        _put(db, row['object_id'], row, {**row['payload'], 'report_id': key}, 'Attach reviewed report')
    return {**payload, 'body': body}


def _risk_window_changed(document, at):
    return (trading_report.expired_risks(document, document['assessed_at'])
            != trading_report.expired_risks(document, at))


def _visible_prefix(db, destination, status, at):
    """The request's position can be known while its display remains unconfirmed."""
    if (status.get('dispatch_blocked') or status.get('first_report_due')
            or len(status['reconcile']) != 1 or not status.get('last_delivered')):
        return
    old, = status['reconcile']
    sent = old.get('attempt') or {}
    request = sent.get('request') or {}
    partial = old.get('partial_readback') or {}
    reply = partial.get('assistant') or {}
    seen = old.get('unconfirmed') or {}
    transport = old.get('transport') or {}
    last = status['last_delivered']
    if (old.get('status') != 'UNKNOWN' or not request or not reply or old.get('superseded_by')
            or old['destination'] != destination or _receiver(old) != status['receiver']
            or old.get('attempt_count') != 1 or old.get('support')
            or old['document']['purpose'] not in ('UPDATE', 'DAILY') or old['document'].get('limited')
            or sent['attempt_id'] != 'sha256:' + identity(old['report_id'], old['attempt_count'])
            or transport.get('status') != 'ACCEPTED' or _acknowledge(old, transport) != 'SENDING'
            or request['schema'] != 'BTC_SENT_REQUEST_V1' or seen.get('schema') != 'BTC_UNCONFIRMED_READBACK_V1'
            or millis(request['request_started_at']) < millis(sent['started_at'])
            or request['attempt_id'] != sent['attempt_id'] or request['destination'] != status['receiver']
            or request['anchor_ref'] != sent['anchor_ref'] or request['request_ref'] == sent['anchor_ref']
            or request['request_ref'] not in request['record_refs']
            or seen.get('attempt_id') != sent['attempt_id'] or seen.get('record_refs') != partial['record_refs']
            or seen.get('checked_at') != partial['checked_at'] or millis(partial['checked_at']) > millis(at)
            or partial['review']['unresolved_issues'] != [{'kind': 'INCOMPLETE_PREFIX', 'record_ref': reply['record_ref']}]
            or db.metadata('trading.request.' + identity(_channel(status['receiver']), request['request_ref'])) != sent['attempt_id']
            or (db.metadata(_route_key(destination)) or {}).get('pending')):
        return
    body = _body(db, old)
    if (not _intact_edition(db, old) or _message_text(request['request_body']) != _message_text(_request_body(body))
            or _confirmed_display(db, old, partial, body=body) != 'MISMATCH' or not _pending_prefix(body, partial)):
        return
    delivered = _by_id(db, last['report_id'], REPORT)['payload']
    if (not _confirmed_edition(db, delivered, destination, at) or _receiver(delivered) != status['receiver']
            or last['receipt_ref'] != publication.display(delivered['receipt'])['record_ref']
            or (db.metadata(_edition_key(destination)) or {}).get('report_id') != last['report_id']):
        return
    link = {'report_id': old['report_id'], 'attempt_id': sent['attempt_id'],
            'request_ref': request['request_ref'], 'record_ref': reply['record_ref']}
    if old['document']['base_report_id'] == last['report_id']:
        if sent['anchor_ref'] != last['receipt_ref'] or millis(last['completed_at']) > millis(sent['started_at']):
            return
        head = reply['record_ref']
    elif ((delivered['attempt'].get('following') or {}).get('original') == link
          and delivered['attempt']['destination'] == status['receiver']):
        head = last['receipt_ref']
    else:
        return
    return old, link, head


def _separate_direction(db, item, old, last_id, at):
    """An ordinary direction notice has no textual change or physical receiver of its own.
    Bind it to a new, still-current decision and the last real edition on the same channel.
    """
    identifier = item['obligation_id']
    notice = _by_id(db, identifier, OBLIGATION)
    ref = item['decision']
    if (not notice['active'] or notice['payload'] != item or notice['product'] != PERSONAL_FEEDBACK
            or identifier in old['obligation_ids'] or item.get('report_id') == old['report_id']
            or notice['version'] != (2 if item.get('report_id') else 1)):
        return False
    prior = next((x for x in old['decisions'] if x['object_id'] == ref['object_id'] and x['kind'] == 'PLAN'), None)
    end = old['document']['valid_until'].get('allocation.' + item['subject'])
    if not prior or prior['version'] >= ref['version'] or not end:
        return False
    objects = Entities(db)
    record = objects.get(ref['kind'], ref['object_id'])
    if not record or not record['active'] or trading_decisions.binding(record) != ref:
        return False
    first = old['document']['public_market']
    market = objects.get('DECISION', first['object_id'])
    if not market or not market['active'] or trading_decisions.binding(market) != record['payload'].get('market'):
        return False
    if (market['kind'] != 'DECISION' or first['object_id'] != market['object_id']
            or first['version'] >= market['version'] or not record['source_ref']
            or market['source_ref'] != record['source_ref'] or record['source_ref'] == old['run_ref']
            or not millis(old['partial_readback']['checked_at']) < market['known_ms'] <= record['known_ms']
            or not millis(end) <= record['known_ms'] <= millis(item['created_at']) <= millis(at)
            or utc(at) >= trading_hedge.advice_deadline(record['payload']['result'])):
        return False
    last = _by_id(db, last_id, REPORT)['payload']
    previous = _confirmed_direction(db, last, old['destination'], at)
    return bool(previous and previous['version'] < record['version'] and _receiver(last) == _receiver(old)
                and millis(last['receipt']['checked_at']) <= record['known_ms']
                and direction_change(previous, record) == 'CHANGED')


def _separate_display(db, notice, report, before, after):
    if _automatic_direction(notice):
        doc = report['document']
        ref = notice['decision']
        explanation = doc.get('position_explanation') or {}
        if (notice.get('report_id') != report['report_id'] or ref not in report['decisions']
                or explanation.get('decision') != ref or explanation.get('market') != doc['public_market']):
            return False
        record = trading_decisions._bound_record(Entities(db), ref, current=True)
        line = report.get('position_line')
        return bool(line and line not in before and record['source_ref'] == report['run_ref']
                    and record['payload']['market'] == doc['public_market']
                    and explained_position(record, explanation) == line
                    and _visible_allocation(doc, notice['subject'], line, after))
    excerpt = ((report['decision_coverage'].get(notice['obligation_id']) or {}).get('excerpt')
               or notice['change']['after'])
    return bool(excerpt and excerpt in after and excerpt not in before)


def _separate_change(db, item, old, last_id, at):
    """Require an existing, different notice supported by a newer decision, not a new price or run id."""
    if _automatic_direction(item):
        return _separate_direction(db, item, old, last_id, at)
    change = item.get('change') or {}
    ref = item.get('decision') or {}
    if (item.get('status') != 'OPEN' or item.get('kind') != 'UPDATE'
            or item.get('destination') != old['destination'] or not ref
            or item['obligation_id'] in old['obligation_ids'] or item['report_id'] == old['report_id']
            or item['obligation_id'] != _obligation_id(item) or change.get('base_report_id') != last_id
            or change.get('impact') not in ('RISK', 'PLAN', 'VALUE') or not change.get('after')
            or not millis(old['partial_readback']['checked_at']) < millis(item['created_at']) <= millis(at)
            or item.get('due_at') and millis(item['due_at']) > millis(at)):
        return False
    before = next((v for v in old['decisions'] if v['kind'] == ref['kind'] and v['object_id'] == ref['object_id']), None)
    if not before or before['version'] >= ref['version'] or change['after'] in _body(db, old):
        return False
    objects = Entities(db)
    member = (trading_portfolio.bound(objects, ref) if ref['object_id'] == trading_portfolio.OBJECT_ID
              else trading_decisions._bound_record(objects, ref))
    market = member['payload'].get('market') or ref
    prior = old['document']['public_market']
    if (prior['object_id'] != market['object_id'] or prior['version'] >= market['version']
            or not millis(old['partial_readback']['checked_at']) < member['known_ms'] <= millis(item['created_at'])):
        return False
    # A replacement of the very same watch condition must be for a new
    # window. An elapsed clock alone never supplies a new notice.
    path = change['path']
    if any((_by_id(db, key, OBLIGATION)['payload'].get('change') or {}).get('path') == path
           for key in old['obligation_ids']):
        end = old['document']['valid_until'].get(path)
        if change['impact'] == 'RISK' and (not end or millis(end) > member['known_ms']):
            return False
    return True


def separate_report(db, destination, status, at):
    """Describe a distinct obligation, never a retry or a grant to send."""
    if not status.get('readback_required'):
        return
    try:
        prior = _visible_prefix(db, destination, status, at)
        if not prior:
            return
        old, original, head = prior
        last = status['last_delivered']['report_id']
        daily = status['daily_due'] and utc(old['attempt']['request']['request_started_at']).astimezone(DAY).date().isoformat() < status['day']
        changes = [v['obligation_id'] for v in status['obligations'] if _separate_change(db, v, old, last, at)]
        if daily or changes:
            return {'original': original, 'anchor_ref': head, 'base_report_id': last,
                    'daily': daily, 'changes': sorted(changes), 'ready_to_send': False}
    except (Conflict, FileNotFoundError, KeyError, TypeError, ValueError):
        return  # Ambiguous evidence never permits a second dispatch.


def _check_inflight_editions(db, destination, report, *, run_ref, anchor_ref, order):
    # An unlocated request can still arrive after a newer edition. A request
    # with a verified position in this very chat is different: its display
    # can be incomplete while a later, independent duty becomes due.
    if not any(v.get('status') in {'SENDING', 'UNKNOWN'} and v.get('report_id') != report['report_id']
               for v in _records(db, destination)):
        if order is not None:
            raise Conflict('the earlier display changed; review the latest receipt before sending')
        return
    now = stamp()
    status = context(db, destination=destination, at=now)
    candidate = separate_report(db, destination, status, now)
    if not candidate or order is None:
        raise Conflict('resolve the outstanding display before sending a different report edition')
    _exact(order, 'original receiver checked_at completed_at display_hash', 'current native order')
    old, = status['reconcile']
    partial = old['partial_readback']
    reply = partial['assistant']
    if (order['original'] != candidate['original'] or order['receiver'] != status['receiver']
            or order['display_hash'] != partial['review']['display_hash'] or order['completed_at'] != reply['completed_at']
            or anchor_ref != candidate['anchor_ref']
            or not millis(partial['checked_at']) < millis(report['created_at']) <= millis(order['checked_at']) <= millis(now)):
        raise Conflict('verify the original bound request, exact reply and current native head after freezing')
    doc = report['document']
    current = doc['public_market']
    previous = old['document']['public_market']
    ids = set(report['obligation_ids'])
    assessment = report.get('feedback_assessment') or {}
    if (report['run_ref'] != run_ref or run_ref == old['run_ref'] or report['attempt_count'] or report.get('attempt')
            or report.get('support') or doc.get('limited') or report['body_hash'] == old['body_hash']
            or not _intact_edition(db, report) or doc['base_report_id'] != candidate['base_report_id']
            or assessment.get('outcome') != 'REPORT_REQUIRED' or assessment.get('report_id') != report['report_id']
            or assessment.get('purpose') != doc['purpose'] or sorted(assessment.get('decisions') or [], key=encode) != report['decisions']
            or assessment.get('base_report_id') != doc['base_report_id'] or set(assessment.get('obligation_ids', [])) != ids
            or not millis(partial['checked_at']) < millis(doc['assessed_at']) <= millis(report['created_at'])
            or current['object_id'] != previous['object_id'] or current['version'] <= previous['version']
            or ids.intersection(old['obligation_ids']) or (report.get('supersedes') or {}).get('report_id') == old['report_id']):
        raise Conflict('reassess a new edition with its own market, decisions and obligations')
    if doc['purpose'] == 'DAILY' and candidate['daily'] and report['complete']:
        day = status['day']
        if (not any(v['kind'] == 'DAILY' and v['subject'] == 'daily-feedback' and v['trigger_ref'] == day
                    and v['obligation_id'] in ids and v['report_id'] == report['report_id'] for v in status['obligations'])
                or any(utc(t).astimezone(DAY).date().isoformat() != day
                       for t in (report['created_at'], doc['assessed_at']))):
            raise Conflict('bind the new full edition to its own due calendar day')
    elif doc['purpose'] == 'UPDATE' and ids.intersection(candidate['changes']):
        # For an unsent draft with a repriced risk use the *new* bound
        # excerpt. Original text is never a reason to repeat that update.
        before, after = _body(db, old), _body(db, report)
        if not any(_separate_display(db, v, report, before, after)
                   for v in status['obligations'] if v['obligation_id'] in ids.intersection(candidate['changes'])):
            raise Conflict('require a new, independently reviewed material decision in the actual display')
    else:
        raise Conflict('the new daily or independent material notice is not part of this report')
    return {'original': candidate['original'], 'checked_at': order['checked_at']}


def begin(db, *, destination, report_id, anchor_ref, run_ref, hedge_check=None, spot_check=None, order=None):
    row = _by_id(db, report_id, REPORT)
    value = row['payload']
    if _channel(value['destination']) != _channel(destination):
        raise Conflict('the configured target differs from the report’s original destination')
    if value['status'] not in {'PENDING', 'NOT_SENT_CONFIRMED'} or value.get('superseded_by'):
        return {'report_id': report_id, 'ready_to_send': False, 'status': value['status'],
                'attempt_id': (value.get('attempt') or {}).get('attempt_id')}
    if db.metadata('trading.display.restriction.' + identity(value['body_hash'])):
        raise Conflict('the original display is restricted')
    _require_dispatchable(db, destination)
    if _receiver(value) != receiver(db, destination)['receiver']:
        raise Conflict('recompose the previous receiver draft using current decisions and verified obligations')
    if not value.get('document', {}).get('public_market'):
        raise Conflict('recompose this unsent draft with independently frozen public sections and its original obligations')
    _check_report_base(db, destination, value['document']['base_report_id'])
    if _risk_window_changed(value['document'], None):
        raise Conflict('an earlier risk note reached its review boundary; recompose before sending')
    following = _check_inflight_editions(db, destination, value, run_ref=run_ref, anchor_ref=anchor_ref, order=order)
    if value.get('support') and millis(value['support']['valid_until']) <= millis():
        raise Conflict('review the now-expired public report before sending')
    # The lead may carry the only full occurrence of an adopted change.
    # Validate the same frozen bytes that will be handed to the transport.
    body = _body(db, value)
    for identifier in value['obligation_ids']:
        obligation = _by_id(db, identifier, OBLIGATION)
        if not obligation['active'] or obligation['payload']['report_id'] != report_id:
            raise Conflict('this report no longer owns its outstanding feedback')
        if 'decision_coverage' in value:
            coverage = value['decision_coverage'].get(identifier)
            _check_decision_coverage(db, obligation['payload'], value['decisions'], body,
                                     coverage, value.get('position_line'), value.get('document'), frozen=value)
    _text(anchor_ref, 'actual target readback cursor')
    _text(run_ref, 'actual sending run')
    # Recheck after all dependent reads. Pricing another leg or resolving
    # feedback must not extend the first leg's permitted dispatch window.
    now = millis()
    for check in (hedge_check, spot_check):
        if check and now >= check['dispatch_before_ms']:
            raise Conflict('refresh the expired dispatch comparison before reserving a send attempt')
    number = value['attempt_count'] + 1
    if number > 1:
        recovery_key = 'trading.send.recovery.' + identity(_channel(destination), run_ref)
        if db.metadata(recovery_key):
            raise Conflict('this run already began one recovery send for the original destination')
        db.metadata(recovery_key, report_id, write=True)
    page = publication.target(db)
    if (page != value.get('publication') or anchor_ref != publication.anchor(page)
            or not _intact_edition(db, value)):
        raise Conflict('review the current verified private Page and this frozen edition before publication')
    # Earlier attempts and their readbacks remain in entity history. This
    # attempt's state only contains evidence actually observed for this attempt.
    value = {key: item for key, item in value.items()
             if key not in {'transport', 'unconfirmed', 'partial_readback', 'receipt', 'text_match'}}
    attempt_id = 'sha256:' + identity(report_id, number)
    attempt = {'attempt_id': attempt_id, 'destination': _receiver(value), 'publication': page, 'anchor_ref': anchor_ref,
               'run_ref': run_ref, 'started_at': stamp()}
    if following:
        attempt['following'] = following
    if hedge_check:
        attempt['hedge_check'] = hedge_check
    if spot_check:
        attempt['spot_check'] = spot_check
    value = {**value, 'attempt': attempt, 'attempt_count': number, 'status': 'SENDING'}
    _put(db, report_id, row, value, 'Reserve one native send attempt', dependencies=_body_dependency(value))
    return {'report_id': report_id, 'attempt_id': attempt_id, 'ready_to_send': True, 'status': 'SENDING',
            'destination': _receiver(value), 'publication': page, 'body_hash': value['body_hash'],
            'started_at': attempt['started_at']}


def _readback_references(value):
    if not isinstance(value, list) or not value or any(not isinstance(ref, str) or not ref.strip() for ref in value):
        raise ValueError('actual native record references are required')
    return value


def _attempt_receipt(receipt, value, *, checked):
    attempt = value['attempt']
    if attempt is None or receipt.get('attempt_id') != attempt['attempt_id']:
        raise Conflict('readback belongs to another send attempt')
    if (attempt.get('destination') != _receiver(value)
            or ('destination' in receipt and receipt['destination'] != attempt['destination'])):
        raise Conflict('readback belongs to another destination')
    if not millis(attempt['started_at']) <= millis(receipt[checked]) <= millis():
        raise Conflict('readback time is outside its original attempt')
    return _readback_references(receipt['record_refs'])


def _request_binding(db, value, receipt, *, body=None):
    _exact(receipt, 'schema attempt_id destination request_ref record_refs request_body anchor_ref request_started_at',
           'native sent request')
    refs = _attempt_receipt(receipt, value, checked='request_started_at')
    attempt = value['attempt']
    request_ref = _text(receipt['request_ref'], 'actual native request')
    if body is None:
        body = _body(db, value)
    if (receipt['schema'] != 'BTC_SENT_REQUEST_V1' or request_ref not in refs
            or receipt['anchor_ref'] != attempt['anchor_ref'] or request_ref == attempt['anchor_ref']
            or _message_text(_text(receipt['request_body'], 'actual native request body')) != _message_text(_request_body(body))):
        raise Conflict('native request does not match the original frozen send')
    owner_key = 'trading.request.' + identity(_channel(_receiver(value)), request_ref)
    existing = db.metadata(owner_key)
    if existing and existing != attempt['attempt_id']:
        raise Conflict('native request is already bound to a different send attempt')
    previous = attempt.get('request')
    if previous and previous != receipt:
        raise Conflict('the actual native request binding is immutable')
    if not existing:
        db.metadata(owner_key, attempt['attempt_id'], write=True)
    return {**attempt, 'request': receipt}


def _confirmed_display(db, value, receipt, *, body=None):
    if value.get('publication'):
        if body is None:
            body = _body(db, value)
        return publication.validate(value, receipt, body)
    _exact(receipt, 'schema destination checked_at attempt_id request_ref assistant record_refs absence_confirmed review',
           'actual native display')
    refs = _attempt_receipt(receipt, value, checked='checked_at')
    binding = value['attempt'].get('request')
    if (receipt['schema'] != 'BTC_CLOUD_READBACK_V5' or receipt['absence_confirmed'] is not False
            or not binding or receipt['request_ref'] != binding['request_ref'] or receipt['request_ref'] not in refs):
        raise Conflict('native display does not identify the actual sent request')
    assistant = receipt['assistant']
    _exact(assistant, 'record_ref parent_request_ref role body completed tool_calls completed_at', 'actual assistant message')
    if not isinstance(assistant['tool_calls'], list):
        raise ValueError('assistant.tool_calls must be the actual list, not a count. Re-read the same completed turn '
                         'and confirm this request again, using [] only if no tools were called. Do not send again.')
    if (assistant['role'] != 'assistant' or assistant['completed'] is not True
            or assistant['record_ref'] not in refs or assistant['record_ref'] == receipt['request_ref']
            or assistant['record_ref'] == value['attempt'].get('anchor_ref')
            or assistant['parent_request_ref'] != receipt['request_ref']
            or not millis(binding['request_started_at']) <= millis(assistant['completed_at']) <= millis(receipt['checked_at'])):
        raise Conflict('display is unfinished or unrelated to the original request')
    review = receipt['review']
    _exact(review, 'reviewer_role agent_id source_hash display_hash bindings checks unresolved_issues', 'readback verification')
    _text(review['agent_id'], 'actual readback verifier')
    displayed = _text(assistant['body'], 'actual displayed body')
    invalid = [key for key, good in (
        ('reviewer_role=MAIN', review['reviewer_role'] == 'MAIN'),
        ('source_hash=frozen body_hash', isinstance(review['source_hash'], str)
         and review['source_hash'].removeprefix('sha256:') == value['body_hash']),
        ('display_hash=sha256(displayed UTF-8)', isinstance(review['display_hash'], str)
         and review['display_hash'].removeprefix('sha256:') == fingerprint(displayed.encode('utf-8'))),
        ('bindings=[]', review['bindings'] == []), ('checks={}', review['checks'] == {}),
        ('unresolved_issues=list', isinstance(review['unresolved_issues'], list))) if not good]
    if invalid:
        raise Conflict('readback verification does not match the actual source and display: ' + ', '.join(invalid))
    match = _display_match(_body(db, value) if body is None else body, displayed)
    if assistant['tool_calls'] != [] or review['unresolved_issues'] or SECRET.search(displayed):
        return 'MISMATCH'
    return match


def _acknowledge(value, receipt):
    _exact(receipt, 'schema attempt_id recorded_at status record_refs detail', 'native transport receipt')
    if receipt['schema'] != 'BTC_TRANSPORT_RECEIPT_V1' or receipt['status'] not in {'ACCEPTED', 'PROCESSING', 'FAILED'}:
        raise ValueError('unsupported transport status')
    _attempt_receipt(receipt, value, checked='recorded_at')
    detail = receipt['detail']
    if isinstance(detail, dict):
        # A native thread reference proves acceptance only. Message binding
        # and content confirmation still require two independent readbacks.
        _exact(detail, 'threadId', 'native acceptance')
        if (receipt['status'] != 'ACCEPTED' or
                _text(detail['threadId'], 'accepted thread') != _receiver(value)['thread_id']):
            raise Conflict('native acceptance must name the original destination')
    else:
        _text(detail, 'actual transport result')
    return 'UNKNOWN' if receipt['status'] == 'FAILED' else 'SENDING'


def _non_dispatch(value, receipt):
    _exact(receipt, 'schema destination checked_at attempt_id request_ref assistant record_refs absence_confirmed review dispatch_evidence',
           'authoritative non-dispatch record')
    refs = _attempt_receipt(receipt, value, checked='checked_at')
    proof = receipt['dispatch_evidence']
    code = isinstance(proof, dict) and 'code' in proof
    _exact(proof, 'outcome record_ref detail' + (' code' if code else ''), 'non-dispatch evidence')
    if code and proof['code'] != 'conversation_too_large':
        raise ValueError('only an explicit native full-conversation error is a destination capacity limit')
    _text(proof['detail'], 'actual non-dispatch explanation')
    if (receipt['schema'] != 'BTC_CLOUD_READBACK_V5' or receipt['absence_confirmed'] is not True
            or any(receipt[key] is not None for key in ('request_ref', 'assistant', 'review'))
            or proof['outcome'] != 'NOT_DISPATCHED' or proof['record_ref'] not in refs
            or value['attempt'].get('request') or value['attempt'].get('request_ref')
            or (value.get('transport') or {}).get('status') in ('ACCEPTED', 'PROCESSING')):
        raise Conflict('a missing readback or an accepted or bound request does not establish non-dispatch')


def _finalize_feedback(db, value, receipt):
    report_id = value['report_id']
    assistant = publication.display(receipt)
    destination = value['destination']
    delivered = {'report_id': report_id, 'completed_at': assistant['completed_at'],
                 'receipt_ref': assistant['record_ref']}
    route = db.metadata(_route_key(destination))
    if (route and route.get('first_report_due') and value['complete'] and _receiver(value) == route['receiver']):
        db.metadata(_route_key(destination), {**route, 'first_report_due': False}, write=True)
    # Completing the older display can change its native timestamp. A
    # subsequent verified answer still follows it in the original chat.
    for key in (_last_key(destination), _edition_key(destination)):
        if key == _edition_key(destination) and 'document' not in value:
            continue
        previous = db.metadata(key)
        original = (value['attempt'].get('following') or {}).get('original') or {}
        follows_previous = bool(previous and original.get('report_id') == previous['report_id'])
        if not follows_previous and not _later_display(delivered, previous):
            continue
        if previous and value.get('partial_readback') and not previous.get('archived_confirmation'):
            later = _by_id(db, previous['report_id'], REPORT)['payload']
            preceding = ((later.get('attempt') or {}).get('following') or {}).get('original') or {}
            if preceding.get('report_id') == report_id and preceding.get('attempt_id') == receipt['attempt_id']:
                continue
        db.metadata(key, delivered, write=True)
    day = utc(assistant['completed_at']).astimezone(DAY).date().isoformat()
    daily_key = _day_key(destination, day)
    credited = db.metadata(daily_key)
    if (value['complete'] and utc(value['created_at']).astimezone(DAY).date().isoformat() == day
            and (not credited or millis(delivered['completed_at']) < millis(credited['completed_at']))):
        db.metadata(daily_key, delivered, write=True)
    for identifier in value['obligation_ids']:
        obligation = _by_id(db, identifier, OBLIGATION)
        payload = obligation['payload']
        if obligation['active'] and payload['report_id'] == report_id:
            _close_obligation(db, obligation, assistant['completed_at'], report_id)


def _close_obligation(db, obligation, completed_at, report_id, *, coverage=None):
    payload = obligation['payload']
    late = payload['due_at'] is not None and millis(completed_at) > millis(payload['due_at'])
    _put(db, obligation['object_id'], obligation,
         {**payload, 'report_id': report_id, 'status': 'DELIVERED', 'completed_at': completed_at,
          'delivered_after_due': late, **({'display_coverage': coverage} if coverage else {})},
         'Close feedback from actual displayed report', active=False)


def _confirmed_edition(db, report, destination, at):
    receipt = report.get('receipt') or {}
    attempt = report.get('attempt') or {}
    return (report.get('destination') == destination and not report.get('superseded_by')
            and receipt_link(report, report['run_ref'], destination)
            and utc(report['created_at']) <= utc(attempt['started_at'])
            <= utc(attempt['started_at'] if report.get('publication') else attempt['request']['request_started_at'])
            <= utc(publication.display(receipt)['completed_at']) <= utc(receipt['checked_at']) <= utc(at)
            and _confirmed_display(db, report, receipt) == report['text_match'])


def _confirmed_direction(db, report, destination, at):
    """Only a complete readback of the adopted personal passage can cover its direction."""
    document = report.get('document') or {}
    if (document.get('limited') is not False or document.get('purpose') not in {'DAILY', 'UPDATE', 'CORRECTION'}
            or not _confirmed_edition(db, report, destination, at)):
        return None
    key = trading_decisions.PERSONAL_PREFIX + trading_policy.POSITION_SUBJECT
    shown = _displayed_member(db, report, key) or {}
    ref = shown.get('decision')
    explanation = shown.get('position_explanation')
    if (not ref or not explanation or shown.get('position_pending_review')
            or not shown.get('position_line') or shown['position_line'] != report.get('position_line')):
        return None
    record = Entities(db).get('PLAN', key, version=ref['version'])
    if (not record or trading_decisions.binding(record) != ref or record['source_ref'] != report['run_ref']
            or record['known_ms'] > millis(report['created_at'])
            or record['payload']['market'] != document['public_market']
            or explanation.get('market') != document['public_market']
            or explained_position(record, explanation) != shown['position_line']):
        return None
    return record


def _same_direction_basis(origin, adopted):
    # Quotes and their comparisons can move within a single round. Do not extend
    # this to a different trade, position, pending order, condition or risk.
    def terms(result):
        unit = result.get('unit_assessment') or {}
        contract = (unit.get('decision_quote') or {}).get('instrument')
        scenarios = [[row.get(k) for k in ('role', 'case', 'exit_price', 'funding', 'fees_slippage')]
                     for row in unit.get('scenarios') or ()]
        protection = {k: v for k, v in (unit.get('protection') or {}).items()
                      if k not in ('hedge', 'btc_sensitivity')}
        basis = {k: v for k, v in unit.items() if k not in ('current_price', 'decision_quote', 'scenarios', 'protection')}
        action = {k: v for k, v in result.items()
                  if k not in ('reason', 'report_focus', 'direction_comparison', 'unit_assessment')}
        return action, basis, contract, scenarios, protection

    left, right = origin['payload'], adopted['payload']
    policy = left['policy']
    position = policy.get('position_confirmation') or {}
    return (origin['source_ref'] == adopted['source_ref'] and origin['version'] <= adopted['version']
            and left['market'] == right['market'] and policy == right['policy']
            and policy.get('position_account') == 'MAIN' and policy.get('position_status') in {'ABSENT', 'PRESENT'}
            and position.get('status') == policy['position_status']
            and position.get('source') in trading_decisions.MAIN_POSITION_SOURCES
            and bool((left.get('account_basis') or {}).get('snapshot'))
            and left['account_basis'] == right.get('account_basis')
            and terms(left['result']) == terms(right['result']))


def _unassigned_reprice(item, destination):
    change = item.get('change') or {}
    ref = item.get('decision') or {}
    return (item.get('status') == 'OPEN' and item.get('scope') == 'DIRECTION' and item.get('kind') == 'UPDATE'
            and item.get('subject') == trading_policy.POSITION_SUBJECT and item.get('destination') == destination
            and not any(item.get(k) for k in ('due_at', 'report_id', 'legacy', 'public_risk', 'recurrence_of'))
            and set(change) == {'base_report_id', 'path', 'impact', 'before', 'after'}
            and change['impact'] == 'RISK' and change['path'] == 'allocation.' + item['subject']
            and ref.get('kind') == 'PLAN' and ref.get('object_id') == trading_decisions.PERSONAL_PREFIX + item['subject']
            and type(ref.get('version')) is int and ref['version'] > 0 and ref.get('digest')
            and item.get('trigger_ref') == ref['digest'] and item.get('obligation_id') == _obligation_id(item))


def _same_reprice(item, origin, adopted, base_id, line):
    """Anchor a revision to adjacent decisions in one authoring round."""
    left, right = origin['payload'], adopted['payload']
    earlier = item['change']
    policy = left['policy']

    def basis(p):
        return {k: v for k, v in (p.get('account_basis') or {}).items() if k != 'assessment'}

    if (origin['source_ref'] != adopted['source_ref'] or origin['version'] + 1 != adopted['version']
            or origin['object_id'] != adopted['object_id'] or adopted['known_ms'] < millis(item['created_at'])
            or not basis(left).get('snapshot') or basis(left) != basis(right)
            or left['market'] != right['market'] or policy != right['policy']
            or policy.get('position_account') != 'MAIN' or policy.get('position_status') != 'ABSENT'
            or (policy.get('position_confirmation') or {}).get('status') != 'ABSENT'
            or (policy.get('position_confirmation') or {}).get('source') not in trading_decisions.MAIN_POSITION_SOURCES
            or left['result']['decision'] != 'KEEP' or right['result']['decision'] != 'KEEP'
            or any(left['result'].get(k) != right['result'].get(k) for k in ('hedged_assets', 'plan_steps', 'valid_until'))
            or earlier['base_report_id'] != base_id or earlier['after'] not in left['result']['reason']
            or earlier['after'] in line):
        return False
    return True


def _reprice_pair(item, origin, adopted, row, base_id, line):
    if not _same_reprice(item, origin, adopted, base_id, line):
        return False
    earlier, right = item['change'], adopted['payload']
    change = row.get('change') or {}
    return (row.get('decision') == trading_decisions.binding(adopted)
            and row.get('trigger_ref') == adopted['digest'] and row.get('obligation_id') == _obligation_id(row)
            and all(row.get(k) == item.get(k) for k in ('scope', 'subject', 'kind', 'destination', 'due_at'))
            and utc(item['created_at']) < utc(row['created_at']) and adopted['known_ms'] <= millis(row['created_at'])
            and set(change) == set(earlier) and all(change[k] == earlier[k] for k in earlier if k != 'after')
            and change['after'] and change['after'] in right['result']['reason'] and change['after'] in line)


def _revised_reason(db, item, origin, adopted, base_id):
    # A whole replaced rationale is distinguishable from an independent warning
    # or a cited fragment. Verify the exact previous display at the time it arose.
    earlier = item['change']
    left, right = origin['payload']['result'], adopted['payload']['result']
    if (not base_id or earlier['base_report_id'] != base_id or earlier['after'] != left.get('reason')
            or not all(r.get('reason') and r.get('risk') and (r.get('report_focus') or {}).get('reason') == r['reason']
                       and r['report_focus'].get('reassess_when') == r['risk'] for r in (left, right))
            or right['reason'] in earlier['before'] or direction_change(origin, adopted) != 'SAME'):
        return None
    from .trading_report_inputs import position_explanation
    explanation = position_explanation(adopted, None)
    line = explained_position(adopted, explanation)
    if (not _same_reprice(item, origin, adopted, base_id, line)
            or any(right[k] not in explanation['reason'] for k in ('reason', 'risk'))):
        return None
    base = _by_id(db, base_id, REPORT)['payload']
    # The original notice may cite one exact sentence of the received
    # position, while both replaced rationales must still be complete.
    shown = base.get('position_line')
    if (not base.get('publication') or not shown or right['reason'] in shown
            or not (shown == earlier['before'] or trading_report.exact_passage(shown, earlier['before']))
            or not _confirmed_edition(db, base, item['destination'], item['created_at'])
            or not _intact_edition(db, base)
            or trading_report.displayed_modules(base['document'])['allocation'].get(item['subject']) != shown):
        return None
    return base['publication'], explanation


def renewed_direction_change(db, destination, base, adopted):
    """Carry an existing report duty through a reprice, even if the action did not change."""
    rows = list(_records(db, destination))
    if any('obligation_id' not in o for o in rows):
        return None
    notices = [o for o in rows if o.get('subject') == trading_policy.POSITION_SUBJECT]
    if len(notices) != 1 or not _unassigned_reprice(notices[0], destination):
        return None
    item = notices[0]
    ref = item['decision']
    if ref['version'] + 1 != adopted['version'] or item['change']['base_report_id'] != base['report_id']:
        return None
    origin = Entities(db).get('PLAN', ref['object_id'], version=ref['version'])
    if (origin and origin['source_ref'] == adopted['source_ref'] and trading_decisions.binding(origin) == ref
            and origin['known_ms'] <= millis(item['created_at'])
            and _revised_reason(db, item, origin, adopted, base['report_id'])):
        return {**item['change'], 'after': adopted['payload']['result']['reason']}


def draft_revisions(db, destination, run_ref, status, base_id, position, prior):
    """Identify unassigned superseded clauses for drafting only. Keep both obligations open."""
    if (not base_id or status.get('pending') or status.get('reconcile') or status.get('readback_required')
            or not position or position.get('source_ref') != run_ref):
        return {}
    items = [o for o in status['obligations'] if _unassigned_reprice(o, destination)
             and o['change']['base_report_id'] == base_id]
    if len(items) < 2:
        return {}
    latest = [o for o in items if o['decision'] == trading_decisions.binding(position)]
    if len(latest) != 1:
        return {}
    new = latest[0]
    from .trading_report_inputs import position_explanation
    explanation = position_explanation(position, prior, material_quotes=[new['change']['after']])
    line = explained_position(position, explanation)
    objects = Entities(db)
    pairs = {}
    for old in items:
        ref = old['decision']
        if ref['version'] + 1 != position['version']:
            continue
        record = objects.get('PLAN', ref['object_id'], version=ref['version'])
        if (record and trading_decisions.binding(record) == ref and record['known_ms'] <= millis(old['created_at'])
                and _reprice_pair(old, record, position, new, base_id, line)):
            pairs[old['obligation_id']] = new['obligation_id']
    return pairs if len(pairs) == 1 else {}


def _repriced_notice(db, item, origin, adopted, report):
    """Only the real successor receipt can discharge a prior unassigned risk."""
    matches = []
    for identifier in report['obligation_ids']:
        found = _by_id(db, identifier, OBLIGATION)
        row = found['payload']
        if (not found['active'] and row.get('status') == 'DELIVERED' and row.get('report_id') == report['report_id']
                and utc(row['created_at']) <= utc(report['created_at'])
                and _reprice_pair(item, origin, adopted, row, report['document'].get('base_report_id'),
                                  report['position_line'])):
            matches.append(identifier)
    if len(matches) == 1:
        return matches[0]


def _read_back_revision(db, item, origin, adopted, report, body, active):
    """Recover a pre-draft revision that did not get its own notification."""
    page = report.get('publication') or {}
    doc = report['document']
    base_id = doc.get('base_report_id')
    feedback = report.get('feedback_assessment') or {}
    if (not page or report.get('text_match') != 'EXACT' or report.get('supersedes')
            or feedback.get('report_id') != report['report_id'] or feedback.get('base_report_id') != base_id
            or feedback.get('outcome') != 'REPORT_REQUIRED'
            or sorted(map(encode, feedback.get('decisions', ()))) != sorted(map(encode, report['decisions']))
            or feedback.get('obligation_ids') != sorted(report['obligation_ids'])
            or any(o.get('subject') == item['subject'] and o != item for o in active)
            or any(_by_id(db, key, OBLIGATION)['payload'].get('subject') == item['subject']
                   for key in report['obligation_ids'])
            or item['change']['after'] in body or not _intact_edition(db, report)):
        return False
    revised = _revised_reason(db, item, origin, adopted, base_id)
    if not revised:
        return False
    previous, explanation = revised
    return (all(previous.get(k) and page.get(k) == previous[k] for k in ('page_id', 'owner'))
            and page['sequence'] == previous['sequence'] + 1
            and doc.get('position_explanation') == explanation
            and _visible_allocation(doc, item['subject'], report['position_line'], body))


def reconcile_direction_updates(db, destination, at, *, confirmed=None):
    """Only a same-run confirmed direction can resolve an unassigned direction update."""
    from .trading import material_key
    active = list(_records(db, destination))
    if any('obligation_id' not in item for item in active):
        return  # An unresolved attempt, draft or correction can still own the passage.
    objects = Entities(db)
    groups = {}
    for item in active:
        if not (_unassigned_direction(item) or _unassigned_reprice(item, destination)):
            continue
        ref = item['decision']
        origin = objects.get('PLAN', ref['object_id'], version=ref['version'])
        if (origin and trading_decisions.binding(origin) == ref and origin.get('source_ref')
                and (confirmed is None or confirmed.get('run_ref') == origin['source_ref'])
                and origin['known_ms'] <= millis(item['created_at'])):
            groups.setdefault(origin['source_ref'], []).append((item, origin))
    for run_ref, group in groups.items():
        if confirmed is not None:
            refs = [{'report_id': confirmed['report_id'], 'attempt_id': confirmed['receipt']['attempt_id']}]
        else:
            refs = (db.metadata(material_key(run_ref)) or {}).get('confirmed_reports', ())
        for pointer in refs:
            key = pointer['report_id']
            if not key.startswith(REPORT):
                continue
            row = objects.get('DELIVERY', key)
            report = (row or {}).get('payload') or {}
            if (report.get('run_ref') != run_ref or report.get('report_id') != key or row['active']
                    or (report.get('receipt') or {}).get('attempt_id') != pointer['attempt_id']):
                continue
            try:
                adopted = _confirmed_direction(db, report, destination, at)
            except (Conflict, FileNotFoundError, KeyError, TypeError, ValueError):
                continue  # Incomplete historical evidence cannot discharge an obligation.
            if not adopted:
                continue
            receipt = report['receipt']
            assistant = publication.display(receipt)
            line = report['position_line']
            for item, origin in group:
                identifier = item['obligation_id']
                if identifier in report['obligation_ids'] or utc(item['created_at']) > utc(report['created_at']):
                    continue
                notice = _by_id(db, identifier, OBLIGATION)
                if not notice['active'] or notice['version'] != 1 or notice['payload'] != item:
                    continue
                if _unassigned_reprice(item, destination):
                    successor = _repriced_notice(db, item, origin, adopted, report)
                    if successor:
                        proof = {'source': 'REPRICED_BEFORE_DRAFT', 'superseded_by': successor}
                    else:
                        try:
                            if not _read_back_revision(db, item, origin, adopted, report,
                                                       _restore_links(assistant['body']), active):
                                continue
                        except (Conflict, FileNotFoundError, KeyError, TypeError, ValueError):
                            continue
                        proof = {'source': 'REASSESSED_BEFORE_DRAFT'}
                    proof.update(report_id=key, decision=trading_decisions.binding(adopted),
                                 receipt_ref=assistant['record_ref'], checked_at=receipt['checked_at'])
                    _put(db, identifier, notice, {**item, 'status': 'SUPERSEDED', 'resolution': proof},
                         'Same-run repricing replaced the unsent risk before drafting', active=False)
                    continue
                if not _same_direction_basis(origin, adopted):
                    continue
                _check_decision_coverage(db, item, report['decisions'], _restore_links(assistant['body']),
                                         {'excerpt': line}, line, report['document'])
                proof = {'source': 'CONFIRMED_DIRECTION', 'decision': trading_decisions.binding(adopted),
                         'receipt_ref': assistant['record_ref'], 'checked_at': receipt['checked_at']}
                _close_obligation(db, notice, assistant['completed_at'], key, coverage=proof)


def _reviewed_edition(db, market, destination, base_id, purposes, at):
    """Follow the deciding run's own confirmations, never a later body found by text search."""
    from .trading import material_key
    snapshot = db.metadata(material_key(market['source_ref'])) or {}
    if snapshot.get('market_binding') != trading_decisions.binding(market):
        raise Conflict('market was not adopted by the reporting run')
    reports = []
    for pointer in snapshot.get('confirmed_reports', ()):
        row = _by_id(db, pointer['report_id'], REPORT)
        report = row['payload']
        doc = report.get('document') or {}
        if doc.get('base_report_id') != base_id or doc.get('purpose') not in purposes:
            continue
        if (row['active'] or report['report_id'] != row['object_id'] or report['run_ref'] != market['source_ref']
                or report['receipt']['attempt_id'] != pointer['attempt_id']
                or not _confirmed_edition(db, report, destination, at) or not _intact_edition(db, report)):
            raise Conflict('incomplete review readback')
        reports.append(report)
    report, = reports
    return report, snapshot


def _revision(db, ref, market, run_ref):
    review = Entities(db).get('REVIEW', ref['object_id'], version=ref['version'])
    if (not review or review['scope'] != 'PUBLIC' or trading_decisions.binding(review) != ref
            or review['source_ref'] != run_ref):
        raise Conflict('missing original public review')
    result = review['payload']
    change = result['judgement_change']
    if (result['impact'] != 'REVISE' or result['revision_required'] is not True
            or result['subject'] != trading_decisions.binding(market) or change['target'] != result['subject']
            or change['source'] != 'conclusion' or change['before'] != market['payload']['result']['conclusion']
            or not change['after'] or change['after'] == change['before']):
        raise Conflict('review did not replace this conclusion')
    return review


def _revised_market(db, item, destination, at):
    """Prove a withdrawn risk judgement and its independent re-assessment in the next market."""
    from . import trading_public_report as public
    ref, change = item['decision'], item['change']
    path = change['path']
    asset = path.split('.', 1)[1]
    source = 'assessment/' + asset
    objects = Entities(db)
    origin = objects.get('DECISION', ref['object_id'], version=ref['version'])
    successor = objects.adjacent('DECISION', ref['object_id'], ref['version'], successor=True)
    if (not origin or not successor or trading_decisions.binding(origin) != ref or ref['digest'] != item['trigger_ref']
            or origin['scope'] != 'PUBLIC' or origin['payload']['subject'] != item['subject']
            or origin['source_ref'] == successor['source_ref']
            or not origin['known_ms'] <= millis(item['created_at']) < successor['known_ms'] <= millis(at)
            or change['after'] not in public.public_sources(db, origin)[source]):
        return
    risk, _ = _reviewed_edition(db, origin, destination, change['base_report_id'], {'RISK'}, at)
    doc = risk['document']
    note, = (n for n in doc['risk_updates'] if n['event_ref'] == risk['support']['event_ref'])
    review = _revision(db, note['review_ref'], origin, risk['run_ref'])
    quote = public.reviewed_risk(db, {'ref': risk['run_ref'], 'known_at': note['at']}, note['event_ref'], note['at'],
                                 {'review_ref': note['review_ref'], 'quote': review['payload']['explanation']})
    if (doc['limited'] is not True or doc['pending_review'].get(path) != note['at'] or doc['assessed_at'] != note['at']
            or note['text'] != quote or quote not in _restore_links(publication.display(risk['receipt'])['body'])
            or note['valid_until'] != risk['support']['valid_until']
            or millis(publication.display(risk['receipt'])['completed_at']) > millis(note['valid_until'])
            or change['before'] not in trading_report.displayed_modules(doc)['market'][asset]
            or not millis(item['created_at']) <= review['known_ms'] <= millis(note['at']) <= millis(risk['created_at'])
            or not millis(risk['receipt']['checked_at']) < successor['known_ms']):
        return
    report, snapshot = _reviewed_edition(db, successor, destination, risk['report_id'], {'UPDATE', 'DAILY'}, at)
    follow, = (r for r in snapshot['independent_condition_reviews'] if r['object_id'] == review['object_id'])
    revised = _revision(db, follow, origin, report['run_ref'])
    doc = report['document']
    current = trading_decisions.binding(successor)
    passage = public.public_sources(db, successor)[source]
    if (follow['version'] <= review['version'] or revised['payload']['condition_id'] != review['payload']['condition_id']
            or revised['known_ms'] != successor['known_ms']
            or revised['payload']['judgement_change']['after'] != successor['payload']['result']['conclusion']
            or doc['limited'] is not False or doc['public_market'] != current or current not in report['decisions']
            or path in doc['pending_review'] or source not in doc['market_sources'][path]
            or not successor['known_ms'] <= millis(doc['judgement_times'][path]) <= millis(report['created_at'])
            or not passage or change['after'] in passage
            or passage != trading_report.displayed_modules(doc)['market'][asset]
            or passage not in _restore_links(publication.display(report['receipt'])['body'])):
        return
    proof = {'source': 'REVISED_BEFORE_DELIVERY', 'risk_report_id': risk['report_id'],
             'risk_receipt_ref': publication.display(risk['receipt'])['record_ref'], 'review': note['review_ref'],
             'successor_review': follow, 'decision': current, 'report_id': report['report_id'],
             'receipt_ref': publication.display(report['receipt'])['record_ref'], 'checked_at': report['receipt']['checked_at']}
    return risk, review, report, proof


def _unattempted_draft(db, notice, risk, review):
    """A replacement chain cannot be retired while any original attempt might have reached the reader."""
    key = notice['report_id']
    if key is None:
        return None
    row = _by_id(db, key, REPORT)
    current = row
    replaced_by = None
    deadline = review['known_ms']
    while True:
        draft = current['payload']
        doc = draft['document']
        if (current['active'] != (replaced_by is None) or current['version'] != (1 if replaced_by is None else 2)
                or draft['status'] != ('PENDING' if replaced_by is None else 'SUPERSEDED')
                or draft.get('superseded_by') != replaced_by or current['object_id'] != draft['report_id']
                or draft['destination'] != risk['destination'] or draft['run_ref'] != risk['run_ref']
                or draft['attempt_count'] != 0 or draft['attempt'] is not None or draft.get('receipt')
                or doc['purpose'] != 'UPDATE' or doc['limited'] is not False or draft['complete']
                or notice['decision'] not in draft['decisions'] or draft.get('legacy_coverage')
                or doc['public_market'] != notice['decision'] or doc['base_report_id'] != notice['change']['base_report_id']
                or not millis(notice['created_at']) <= millis(draft['created_at']) < deadline
                or draft['obligation_ids'] != row['payload']['obligation_ids'] or not _intact_edition(db, draft)):
            raise Conflict('draft may already have been sent or covers other feedback')
        _check_decision_coverage(db, notice, draft['decisions'], _body(db, draft), None, document=doc)
        if not draft['supersedes']:
            return row
        replaced_by, deadline = current['object_id'], millis(draft['created_at'])
        current = _by_id(db, draft['supersedes']['report_id'], REPORT)


def _carried_allocation(db, item, draft, report):
    """Only the very same displayed change, or the same zero top-up with its original excerpt."""
    ref, subject = item['decision'], item['subject']
    path = 'allocation.' + subject
    doc = report['document']
    adopted, = (r for r in report['decisions'] if r['object_id'] == ref['object_id'])
    origin = Entities(db).get('PLAN', ref['object_id'], version=ref['version'])
    successor = Entities(db).get('PLAN', adopted['object_id'], version=adopted['version'])
    if (not origin or not successor or trading_decisions.binding(origin) != ref or trading_decisions.binding(successor) != adopted
            or origin['source_ref'] != draft['run_ref'] or successor['source_ref'] != report['run_ref']
            or origin['known_ms'] > millis(item['created_at']) or successor['known_ms'] > millis(report['created_at'])
            or origin['payload']['market'] != draft['document']['public_market']
            or successor['payload']['market'] != doc['public_market'] or path in doc['pending_review']
            or not allocation_shown(report, subject)):
        return
    coverage = draft['decision_coverage'].get(item['obligation_id'])
    base_id = draft['document']['base_report_id']
    change = item.get('change')
    if change:
        if (item.get('destination') != report['destination'] or item['trigger_ref'] != ref['digest']
                or change['base_report_id'] != base_id or change['path'] != path
                or change['impact'] not in {'RISK', 'PLAN', 'VALUE'} or 'review' in change):
            return
        excerpt = change['after']
    else:
        if (item.get('destination') is not None or item['reason'] != DEFAULT_TOPUP_REASON
                or origin['payload']['policy']['kind'] != 'TOPUP'
                or origin['payload']['subject'] != subject or origin['payload']['policy'] != successor['payload']['policy']
                or item['trigger_ref'] != topup_trigger(base_id, subject, origin)):
            return
        terms = trading_portfolio._choice(origin)
        if terms.get('decision') != 'WAIT' or terms.get('amount') != '0' or terms != trading_portfolio._choice(successor):
            return
        excerpt = coverage['excerpt']
    body = _restore_links(publication.display(report['receipt'])['body'])
    if not excerpt or excerpt not in body or excerpt not in trading_report.displayed_modules(doc)['allocation'][subject]:
        return
    _check_decision_coverage(db, item, draft['decisions'], _body(db, draft), coverage, document=draft['document'])
    _check_decision_coverage(db, item, report['decisions'], body, coverage, document=doc)
    return {'source': 'CONFIRMED_SUCCESSOR', 'original_report_id': draft['report_id'], 'decision': adopted,
            'excerpt': excerpt, 'receipt_ref': publication.display(report['receipt'])['record_ref'],
            'checked_at': report['receipt']['checked_at']}


def _revision_coverage(db, notice, destination, at):
    pair = _revised_market(db, notice, destination, at)
    if not pair:
        return
    risk, review, report, proof = pair
    draft = _unattempted_draft(db, notice, risk, review)
    identifiers = draft['payload']['obligation_ids'] if draft else [notice['obligation_id']]
    if (notice['obligation_id'] not in identifiers or len(set(identifiers)) != len(identifiers)
            or set(identifiers).intersection(risk['obligation_ids'] + report['obligation_ids'])):
        return
    allocations = []
    for key in identifiers:
        row = _by_id(db, key, OBLIGATION)
        item = row['payload']
        if (not row['active'] or item['status'] != 'OPEN' or item['kind'] != 'UPDATE' or item.get('due_at') is not None
                or item['report_id'] != notice['report_id'] or item['obligation_id'] != key or key != _obligation_id(item)
                or any(k in item for k in ('legacy', 'scope', 'public_risk'))):
            return
        if key == notice['obligation_id']:
            if item != notice or (not draft and row['version'] != 1):
                return
            original = row
        else:
            if item['decision']['kind'] != 'PLAN' or millis(item['created_at']) > millis(draft['payload']['created_at']):
                return
            coverage = _carried_allocation(db, item, draft['payload'], report)
            if not coverage:
                return
            allocations.append((row, coverage))
    return original, draft, report, proof, allocations


def _reverted_basket(objects, item, base, portfolio):
    from . import trading_proportional as proportional
    subject = item['subject']
    ref = portfolio['payload']['decisions'].get(subject)
    terms = base.get('allocation_terms', {}).get(subject, {})
    if (not ref or ref['object_id'] != item['decision']['object_id']
            or ref['version'] <= item['decision']['version'] or not terms.get('groups')
            or not terms.get('payment') or item['obligation_id'] != _obligation_id(item)):
        return None
    original = trading_decisions._bound_record(objects, item['decision'])
    current = trading_decisions._bound_record(objects, ref, current=True)
    if (original['payload']['policy']['kind'] != 'TOPUP' or original['payload']['subject'] != subject
            or current['payload']['subject'] != subject or current['payload']['policy'] != original['payload']['policy']
            or not objects.available(current) or original['digest'] != item['trigger_ref']
            or basket_change(base, original) != item['change'] or basket_change(base, current) is not None):
        return None
    plan = current['payload']['result']['topup']
    if (proportional.changed_groups(terms['groups'], proportional.actions(plan))
            or terms['payment'] != proportional.payment_terms(plan)):
        return None
    return {'kind': 'REVERTED_BEFORE_DISPATCH', 'base_report_id': base['report_id'],
            'original': item['decision'], 'restored_by': ref, 'portfolio': trading_decisions.binding(portfolio),
            'checked_at': stamp()}


def _comparison_identity(item):
    # Keep only the identity of an automatically assessed change for the
    # lifetime of its notice. The underlying run material can expire earlier.
    return identity('ASSESSED_SPOT', item['obligation_id'], item['decision'], item['change'],
                    item['trigger_ref'], item['reason'], item['created_at'], item['destination'])


def _unsent_spot(db, item, original, reports):
    """A blocked attempt remains the channel's evidence, even after its action changes."""
    from .trading import material_key
    if not item['report_id']:
        if item.get('unserved_comparison'):
            return not reports and item['unserved_comparison'] == _comparison_identity(item)
        assessment = (db.metadata(material_key(original['source_ref'])) or {}).get('feedback_assessment') or {}
        return (not reports and assessment.get('recorded_by') == 'ASSESS_FEEDBACK'
                and assessment.get('outcome') == 'REPORT_REQUIRED' and assessment.get('reason') == item['reason'])
    if len(reports) != 1:
        return False
    report = reports[0]
    doc = report['document']
    assessment = report.get('feedback_assessment') or {}
    if (report['report_id'] != item['report_id'] or report['destination'] != item['destination']
            or report['obligation_ids'] != [item['obligation_id']] or report['run_ref'] != original['source_ref']
            or item['decision'] not in report['decisions'] or report['complete'] or report.get('supersedes')
            or report.get('superseded_by') or report.get('unconfirmed') or report.get('partial_readback')
            or report['attempt_count'] != 1 or not _capacity_block(report, stamp())
            or report['attempt']['run_ref'] != report['run_ref']
            or doc['purpose'] != 'UPDATE' or doc['limited'] or doc['base_report_id'] != item['change']['base_report_id']
            or assessment.get('report_id') != report['report_id'] or assessment.get('outcome') != 'REPORT_REQUIRED'
            or assessment.get('obligation_ids') != report['obligation_ids'] or assessment.get('reason') != item['reason']
            or not _intact_edition(db, report)):
        return False
    _check_decision_coverage(db, item, report['decisions'], _body(db, report),
                             report.get('decision_coverage', {}).get(item['obligation_id']), document=doc)
    return True


def _superseded_spot(db, objects, item, base, portfolio, candidates, reports, *, unchanged_spot_risk=None):
    # Only the automatically compared action is replaceable. Separate risk
    # judgements, manual excerpts and uncertain attempts remain outstanding.
    if (item['change']['impact'] != 'PLAN' or item['decision']['version'] >= portfolio['version']
            or item['change']['base_report_id'] != base['report_id']
            or item['trigger_ref'] != item['decision']['digest'] or item['obligation_id'] != _obligation_id(item)
            or not portfolio['payload'].get('spot_discipline') or not trading_portfolio.effective(portfolio, stamp())):
        return None
    displayed = trading_report.displayed_modules(base)['allocation']
    # Use the same comparison as the assessment that creates a replacement.
    # A reviewed wording difference cannot keep an unsent, reverted plan alive.
    review = unchanged_spot_risk
    if review is not None and (not matches_spot_risk_review(review, base, portfolio)
                               or not isinstance(review.get('reason'), str) or not review['reason'].strip()):
        return None
    change = _spot_change(base, portfolio, displayed, review)
    if change == item['change']:
        return None
    proof = {'kind': 'SPOT_REVERTED_BEFORE_DISPATCH', 'base_report_id': base['report_id'],
             'original': item['decision'], 'portfolio': trading_decisions.binding(portfolio), 'checked_at': stamp()}
    if review and not change:
        proof['unchanged_spot_risk'] = review
    if change:
        # The same open change has a stable identity across adoptions. When
        # A -> B -> A was never sent, the current adoption can point back to
        # the first A. Verify the still-open A and its original comparison.
        new = next((v for v in candidates if v['subject'] == 'spot' and v['change'] == change
                    and not v['report_id'] and v['obligation_id'] not in reports
                    and v['obligation_id'] == _obligation_id(v) and v['trigger_ref'] == v['decision']['digest']
                    and v['decision']['object_id'] == trading_portfolio.OBJECT_ID
                    and v['decision']['version'] <= portfolio['version']), None)
        if not new:
            return None
        if new['decision'] != proof['portfolio']:
            source = trading_portfolio.bound(objects, new['decision'])
            if (_spot_change(base, source, displayed) != change
                    or not _unsent_spot(db, new, source, reports.get(new['obligation_id'], []))):
                return None
        proof.update(kind='SPOT_REPLACED_BEFORE_DISPATCH', replacement=new['obligation_id'])
    original = trading_portfolio.bound(objects, item['decision'])
    if (_spot_change(base, original, displayed) != item['change']
            or not _unsent_spot(db, item, original, reports.get(item['obligation_id'], []))):
        return None
    return proof


def reconcile_reverted_updates(db, destination, *, base=None, portfolio=None, unchanged_spot_risk=None):
    """Withdraw obsolete, provably unsent changes against the same actual display."""
    from .trading import MARKET
    entries = list(_records(db, destination))
    reports = {}
    for report in entries:
        for key in report.get('obligation_ids', ()):
            reports.setdefault(key, []).append(report)
    candidates = [item for item in entries if item.get('kind') == 'UPDATE' and item.get('status') == 'OPEN'
                  and item.get('destination') == destination
                  and item.get('due_at') is None and not {'scope', 'legacy', 'public_risk', 'original_obligation'} & item.keys()
                  and (item.get('decision') or {}).get('kind') == 'PLAN'
                  and item.get('change')
                  and item['change'].get('path') == 'allocation.' + item.get('subject', '')
                  and item['change'].get('impact') in ('PLAN', 'RISK', 'VALUE')
                  and (item.get('subject') == 'spot' or (item.get('report_id') is None
                       and item.get('obligation_id') not in reports and item['reason'] == item['change'].get('after')))]
    if not candidates:
        return
    objects = Entities(db)
    portfolio = portfolio or trading_portfolio.current(db)
    market = trading_decisions.current_market(db, MARKET)
    if (not objects.available(portfolio) or not objects.available(market)
            or portfolio['payload']['market'] != trading_decisions.binding(market)):
        return
    base = base or report_base(db, destination)
    if not base or not base.get('seeded'):
        return
    for item in candidates:
        try:
            if item['subject'] == 'spot':
                proof = _superseded_spot(db, objects, item, base, portfolio, candidates, reports,
                                         unchanged_spot_risk=unchanged_spot_risk)
            else:
                proof = _reverted_basket(objects, item, base, portfolio)
        except (Conflict, FileNotFoundError, KeyError, TypeError, ValueError):
            continue  # Missing bindings and incomplete terms cannot prove a reversion.
        if proof:
            key = item['obligation_id']
            notice = _by_id(db, key, OBLIGATION)
            _put(db, key, notice, {**item, 'status': 'SUPERSEDED', 'resolution': proof},
                 'Unsent allocation change superseded against the last confirmed display', active=False)


def pending_position_risk(db, item, destination):
    """Find only an active, unattempted draft for one complete hedge risk."""
    ref = item.get('decision') or {}
    change = item.get('change') or {}
    subject = trading_policy.POSITION_SUBJECT
    path = 'allocation.' + subject
    if (item.get('status') != 'OPEN' or item.get('kind') != 'UPDATE' or item.get('destination') != destination
            or change.get('impact') != 'RISK' or item.get('scope') != 'DIRECTION' or item.get('subject') != subject or not item.get('report_id')
            or item.get('due_at') or item.get('public_risk') or item.get('legacy')
            or ref.get('object_id') != trading_decisions.PERSONAL_PREFIX + subject
            or ref.get('kind') != 'PLAN' or ref.get('digest') != item['trigger_ref']
            or item['obligation_id'] != _obligation_id(item) or change.get('path') != path
            or set(change) != {'base_report_id', 'path', 'before', 'after', 'impact'}):
        return
    row = _by_id(db, item['report_id'], REPORT)
    draft = row['payload']
    doc = draft['document']
    if (not row['active'] or row['version'] != 1 or draft['report_id'] != row['object_id']
            or draft['status'] != 'PENDING' or draft['destination'] != destination
            or draft['attempt_count'] != 0 or draft['attempt'] is not None
            or any(draft.get(k) for k in ('supersedes','superseded_by','transport','receipt','unconfirmed',
                                          'partial_readback','support','decision_coverage','legacy_coverage'))
            or doc['purpose'] != 'UPDATE' or doc['limited'] is not False or draft['complete']
            or draft['obligation_ids'] != [item['obligation_id']] or ref not in draft['decisions']
            or doc['position_explanation']['decision'] != ref or doc['base_report_id'] != change['base_report_id']
            or not _intact_edition(db, draft)):
        return
    notice = _by_id(db, item['obligation_id'], OBLIGATION)
    if not notice['active'] or notice['version'] != 2 or notice['payload'] != item:
        return
    objects = Entities(db)
    original = trading_decisions._bound_record(objects, ref)
    old = trading_decisions.position_choice(original['payload']['result'])
    end = millis(old['valid_until'])
    if (original['source_ref'] != draft['run_ref'] or original['payload']['market'] != doc['public_market']
            or old['valid_until'] != doc['valid_until'][path] or not old.get('conditions')
            or not original['known_ms'] <= millis(item['created_at']) <= millis(draft['created_at']) < end
            or change['after'] != old['risk'] or old['risk'] not in draft['position_line']
            or explained_position(original, doc['position_explanation']) != draft['position_line']
            or not _visible_allocation(doc, subject, draft['position_line'], _body(db, draft))):
        return

    return notice, row, original


def _closed_position_windows(objects, original, at, *, reviewed_by):
    refs = []
    for condition in trading_decisions.position_choice(original['payload']['result']).get('conditions') or ():
        check = trading_decisions._condition_check(objects, original, condition, at=at, versions={})
        review = check.get('review') or {}
        if (check['pending'] or check['due'] or check['prior_due_unchecked'] or not check['observation_closed']
                or not check['review_ref'] or review.get('impact') != 'KEEP' or review.get('revision_required') is not False
                or review.get('next_review_at') or not millis(condition['observation_end']) <= check['review_known_ms']
                <= min(millis(condition['close_at']), reviewed_by)):
            return
        refs.append(check['review_ref'])
    return refs


def _taker_notice_proof(db, destination, base, notice, current, at):
    # No textual risk change, draft, original attempt, third-party judgement
    # or corrected recommendation can be withdrawn by this comparison.
    item = notice['payload']
    ref = item['decision']
    if (not notice['active'] or notice['version'] != 1 or notice['product'] != PERSONAL_FEEDBACK
            or not _unassigned_direction(item) or notice['object_id'] != item['obligation_id']
            or current['object_id'] != ref['object_id'] or current['version'] <= ref['version']):
        return
    objects = Entities(db)
    origin = trading_decisions._bound_record(objects, ref)
    before = _by_id(db, base['report_id'], REPORT)['payload']
    prior = _confirmed_direction(db, before, destination, at)
    if (not prior or prior['version'] >= origin['version'] or not _intact_edition(db, before)
            or publication.display(before['receipt'])['record_ref'] != base['receipt_ref']
            or _receiver(before) != receiver(db, destination)['receiver']
            or not origin['source_ref'] or origin['source_ref'] == current['source_ref']
            or not millis(before['receipt']['checked_at']) <= origin['known_ms'] <= millis(item['created_at'])
            < millis(origin['payload']['result']['valid_until']) <= current['known_ms'] <= millis(at)
            or utc(at) >= trading_hedge.advice_deadline(current['payload']['result'])
            or direction_change(prior, origin) != 'TAKER_BASIS_ONLY'):
        return
    # A new book must agree on the actual actions and all three scenarios.
    # Require a positive comparison to the opposite cost representation.
    effects = {direction_change(original, current) for original in (prior, origin)}
    if 'TAKER_BASIS_ONLY' not in effects or not effects <= {'SAME', 'TAKER_BASIS_ONLY'}:
        return
    reviews = _closed_position_windows(objects, origin, at, reviewed_by=current['known_ms'])
    if not reviews:
        return
    return {'kind': 'TAKER_BASIS_ONLY', 'report_id': base['report_id'], 'receipt_ref': base['receipt_ref'],
            'displayed': trading_decisions.binding(prior), 'original': ref, 'reviews': reviews,
            'reviewed': trading_decisions.binding(current), 'checked_at': at}


def reconcile_taker_notices(db, destination, base, market, at):
    """Only a real successor and the original closed observations can clear this automatic notice."""
    if not base or not base.get('receipt_ref') or not market:
        return
    rows = list(_records(db, destination))
    pending = [item for item in rows if _unassigned_direction(item)]
    if not pending:
        return
    current = trading_decisions.current_decision(db, trading_policy.POSITION_SUBJECT)
    if (not current or not current['active'] or current['payload'].get('market') != market
            or not current.get('source_ref')):
        return
    observed = trading_decisions._bound_record(Entities(db), market, current=True)
    if observed['source_ref'] != current['source_ref'] or observed['known_ms'] > current['known_ms']:
        return
    for item in pending:
        if any(item['obligation_id'] in row.get('obligation_ids', ()) or item['decision'] in row.get('decisions', ())
               for row in rows):
            continue
        try:
            notice = _by_id(db, item['obligation_id'], OBLIGATION)
            proof = _taker_notice_proof(db, destination, base, notice, current, at)
        except (Conflict, FileNotFoundError, KeyError, TypeError, ValueError):
            continue
        if proof and item == notice['payload']:
            _put(db, notice['object_id'], notice, {**item, 'status': 'SUPERSEDED', 'resolution': proof},
                 'One signed commission estimate, closed review and unchanged direction. No delivery credit.', active=False)


def _risk_revision(db, original, destination, current, at):
    """Carry an unassigned alert through an independently checked flat-position reprice."""
    item = original['payload']
    if original['version'] != 1 or not original['active'] or not _unassigned_reprice(item, destination):
        return
    ref, change = item['decision'], item['change']
    if (current['object_id'] != ref['object_id'] or current['version'] <= ref['version']
            or not change.get('before') or not change.get('after')):
        return
    objects = Entities(db)
    old = trading_decisions._bound_record(objects, ref)
    left, right = old['payload'], current['payload']
    a, b = (trading_decisions.position_choice(p['result']) for p in (left, right))
    policy = left['policy']
    if (not old.get('source_ref') or not current.get('source_ref') or not policy.get('basis')
            or any(policy.get(k) != right['policy'].get(k) for k in ('basis','position_account','position_status'))
            or policy.get('position_account') != 'MAIN' or policy.get('position_status') != 'ABSENT'
            or not old['known_ms'] <= millis(item['created_at']) <= current['known_ms'] <= millis(at)
            or not trading_report.exact_passage(a.get('risk') or '', change['after'])
            or not b.get('risk') or change['after'] in b['risk'] or direction_change(old, current) != 'SAME'
            or a.get('decision') != 'KEEP' or b.get('decision') != 'KEEP'
            or any(a.get(k) != b.get(k) for k in ('hedged_assets','plan_steps'))):
        return
    for p, choice in ((left, a), (right, b)):
        confirmation = p['policy'].get('position_confirmation') or {}
        trigger = (choice.get('unit_assessment') or {}).get('reassess_when')
        if (confirmation.get('status') != 'ABSENT' or confirmation.get('source') not in trading_decisions.MAIN_POSITION_SOURCES
                or not (p.get('account_basis') or {}).get('snapshot') or not choice.get('conditions')
                or not trigger or not trading_report.exact_passage(choice['risk'], trigger)
                or any(c.get('market_condition') or c.get('criterion') != trading_decisions.position_review_criterion(trigger)
                       for c in choice['conditions'])):
            return
    base = _by_id(db, change['base_report_id'], REPORT)['payload']
    prior = _confirmed_direction(db, base, destination, item['created_at'])
    if (not prior or prior['version'] >= old['version'] or not _intact_edition(db, base)
            or not trading_report.exact_passage(base['position_line'], change['before'])):
        return
    if old['source_ref'] == current['source_ref']:
        def windows(choice):
            return [{k: c.get(k) for k in ('review_of','review_at','observation_end','close_at')}
                    for c in choice['conditions']]
        def facts(p):
            return {k:v for k,v in p['account_basis'].items() if k != 'assessment'}
        if (old['version'] + 1 != current['version'] or left['market'] != right['market']
                or policy != right['policy'] or facts(left) != facts(right) or windows(a) != windows(b)
                or a['valid_until'] != b['valid_until'] or millis(a['valid_until']) <= current['known_ms']):
            return
        reviews = []
    else:
        if millis(a['valid_until']) > current['known_ms']:
            return
        reviews = _closed_position_windows(objects, old, at, reviewed_by=current['known_ms'])
        if not reviews:
            return
    return {'original':ref, 'replacement':trading_decisions.binding(current), 'reviews':reviews,
            'base_report_id':base['report_id'], 'risk':b['risk']}


def reviewed_position(db, item, destination, current, at):
    if (not _unassigned_reprice(item, destination) or current['version'] <= item['decision']['version']):
        return
    row = _by_id(db, item['obligation_id'], OBLIGATION)
    if row['payload'] == item:
        return _risk_revision(db, row, destination, current, at)


def _risk_shown(current, document, line, body, proof):
    explanation = document.get('position_explanation') or {}
    quoted = trading_report.sentences(proof['risk'])
    return (line and quoted and not document.get('limited') and document.get('purpose') in ('DAILY','UPDATE')
            and explanation.get('decision') == proof['replacement']
            and explanation.get('market') == document.get('public_market') == current['payload']['market']
            and explained_position(current, explanation) == line
            and all(trading_report.exact_passage(line, part) for part in quoted)
            and _visible_allocation(document, trading_policy.POSITION_SUBJECT, line, body))


def _revised_position_display(db, original, destination, at, report):
    """Verify the adjacent display before withdrawing an alert. Never credit a send."""
    item = original['payload']
    doc = report['document']
    if (report.get('support') or doc.get('base_report_id') != item['change']['base_report_id']
            or item['obligation_id'] in report['obligation_ids'] or not _intact_edition(db, report)):
        return
    current = _confirmed_direction(db, report, destination, at)
    if not current:
        return
    proof = _risk_revision(db, original, destination, current, doc['assessed_at'])
    if not proof:
        return
    base = _by_id(db, proof['base_report_id'], REPORT)['payload']
    a, b = base.get('publication') or {}, report.get('publication') or {}
    receipt = publication.display(report['receipt'])
    choice = trading_decisions.position_choice(current['payload']['result'])
    if (not a.get('sequence') or b.get('sequence') != a['sequence'] + 1 or _receiver(base) != _receiver(report)
            or any(not a.get(k) or a[k] != b.get(k) for k in ('owner','page_id'))
            or not current['known_ms'] <= millis(doc['assessed_at']) <= millis(report['created_at'])
            <= millis(receipt['completed_at']) < millis(choice['valid_until'])
            or not _risk_shown(current, doc, report['position_line'], _restore_links(receipt['body']), proof)):
        return
    return {**proof, 'kind':'UNASSIGNED_RISK_REVISED_BEFORE_DISPLAY','report_id':report['report_id'],
            'receipt_ref':receipt['record_ref'], 'checked_at':report['receipt']['checked_at']}


def _unassigned_position_update(db, item, destination, at):
    if not _unassigned_reprice(item, destination):
        return
    original = _by_id(db, item['obligation_id'], OBLIGATION)
    base = report_base(db, destination, identity_only=True)
    if not base or base['report_id'] == item['change']['base_report_id'] or original['payload'] != item:
        return
    report = _by_id(db, base['report_id'], REPORT)['payload']
    proof = _revised_position_display(db, original, destination, at, report)
    if proof:
        return original, None, report, proof, []


def _expired_position_draft(db, item, destination, at):
    """Retire a never-sent risk window, not a missed action or an uncertain delivery."""
    pending = pending_position_risk(db, item, destination)
    if not pending:
        return
    notice, row, original = pending
    draft = row['payload']
    doc = draft['document']
    ref, change, subject = item['decision'], item['change'], item['subject']
    path = change['path']
    old = trading_decisions.position_choice(original['payload']['result'])
    end = millis(old['valid_until'])
    if end > millis(at):
        return

    # A new displayed hedge on the same baseline must independently replace
    # the expired window. Its receipt can never be credited to the old draft.
    base = report_base(db, destination, identity_only=True)
    if not base or base['report_id'] == doc['base_report_id']:
        return
    report = _by_id(db, base['report_id'], REPORT)['payload']
    before = _by_id(db, doc['base_report_id'], REPORT)['payload']
    if (report['document'].get('base_report_id') != doc['base_report_id']
            or report['document']['purpose'] not in ('DAILY', 'UPDATE') or report.get('support')
            or item['obligation_id'] in report['obligation_ids'] or not _intact_edition(db, report)
            or not _receiver(before) == _receiver(draft) == _receiver(report)
            or millis(before['receipt']['checked_at']) > original['known_ms']):
        return
    prior = _confirmed_direction(db, before, destination, at)
    current = _confirmed_direction(db, report, destination, at)
    if (not current or not prior or not prior['version'] < original['version'] < current['version']
            or trading_decisions.position_choice(prior['payload']['result'])['risk'] != change['before']
            or change['before'] not in before['position_line']):
        return
    new = trading_decisions.position_choice(current['payload']['result'])
    policy = original['payload']['policy']
    latest = current['payload']['policy']
    assessed = report['document']['assessed_at']
    if (not policy.get('basis') or any(policy.get(k) != latest.get(k)
                                      for k in ('basis', 'position_status', 'position_account'))
            or policy.get('position_account') != 'MAIN' or policy.get('position_status') not in ('ABSENT','PRESENT')
            or any(old.get(k) != new.get(k) for k in ('decision','plan_steps','hedged_assets'))
            or new['valid_until'] != report['document']['valid_until'][path]
            or not end <= current['known_ms'] <= millis(assessed) <= millis(report['created_at'])
            or millis(publication.display(report['receipt'])['completed_at']) >= millis(new['valid_until'])
            or new['risk'] == old['risk'] or new['risk'] not in report['position_line']
            or not _visible_allocation(report['document'], subject, report['position_line'],
                                       _restore_links(publication.display(report['receipt'])['body']))):
        return
    reviews = _closed_position_windows(Entities(db), original, assessed, reviewed_by=current['known_ms'])
    if not reviews or any(millis(c['close_at']) > current['known_ms'] for c in old['conditions']):
        return
    proof = {'kind':'POSITION_WINDOW_REPLACED_BEFORE_DISPATCH','original':ref,'reviews':reviews,
             'expired_at':old['valid_until'],'replacement':trading_decisions.binding(current),
             'report_id':report['report_id'],'receipt_ref':publication.display(report['receipt'])['record_ref'],
             'checked_at':report['receipt']['checked_at']}
    return notice, row, report, proof, []


def _unassigned_basket_notice(db, item):
    notice = _by_id(db, item['obligation_id'], OBLIGATION)
    return _original_basket_notice(notice, item)


def _original_basket_notice(notice, item):
    subject = item['subject']
    change = item['change']
    ref = item['decision']
    if (item['report_id'] is not None or item['due_at'] is not None
            or {'scope', 'legacy', 'public_risk', 'original_obligation'} & item.keys()
            or ref['object_id'] != trading_decisions.PERSONAL_PREFIX + subject
            or change.get('path') != 'allocation.' + subject
            or item['reason'] != change.get('after') or item['trigger_ref'] != ref['digest']
            or item['obligation_id'] != _obligation_id(item)):
        return None
    if not notice or not notice['active'] or notice['version'] != 1 or notice['payload'] != item:
        return None

    return notice


def _basket_alert_basis(db, item, destination):
    """Prove the original, unassigned alert against the actual prior edition."""
    return _basket_source(db, item, destination, _unassigned_basket_notice(db, item))


def _basket_source(db, item, destination, notice):
    if not notice:
        return None
    subject, change = item['subject'], item['change']
    original = trading_decisions._bound_record(Entities(db), item['decision'])
    prior = original['payload']
    if prior['policy']['kind'] != 'TOPUP' or prior['subject'] != subject:
        return None
    base_report = _by_id(db, change['base_report_id'], REPORT)['payload']
    if (base_report['status'] != 'DELIVERED' or base_report['text_match'] != 'EXACT'
            or not _confirmed_edition(db, base_report, destination, item['created_at'])):
        return None
    base = {**base_report['document'], 'report_id': base_report['report_id']}
    terms = base.get('allocation_terms', {}).get(subject, {})
    before = terms.get('groups')
    if not before or not terms.get('payment') or basket_change(base, original) != change:
        return None
    return notice, base, original


def _remaining_basket_change(base, original, successor):
    """Every surviving change must still have exactly its original value."""
    from .trading_proportional import actions, group_changes, payment_terms

    prior = original['payload']
    before = base['allocation_terms'][prior['subject']]['groups']
    original_plan = prior['result']['topup']
    original_groups = actions(original_plan)
    original_changes = group_changes(before, original_groups)
    if before.keys() != original_groups.keys() or not original_changes:
        return None

    current = successor['payload']
    if (successor['source_ref'] != original['source_ref'] or current['policy'] != prior['policy']
            or current['market'] != prior['market'] or current.get('account_basis') != prior.get('account_basis')):
        return None
    plan = current['result']['topup']
    groups = actions(plan)
    remaining = group_changes(before, groups)
    revised = group_changes(original_groups, groups)
    if (groups.keys() != before.keys() or not remaining or remaining == original_changes
            or payment_terms(plan) != payment_terms(original_plan)
            or any(not fields <= original_changes.get(group, set()) or fields & revised.get(group, set())
                   for group, fields in remaining.items())):
        return None
    return basket_change(base, successor)


def draft_basket_revisions(db, destination, run_ref, status, base_id, records):
    """Select the remaining part for drafting. Neither notice is discharged here."""
    if (not base_id or status.get('pending') or status.get('reconcile') or status.get('readback_required')
            or status.get('dispatch_blocked')):
        return {}
    due = set(status['due_obligation_ids'])
    if len(due) < 2:
        return {}
    pairs = {}
    for subject, successor in records.items():
        if successor['payload']['policy']['kind'] != 'TOPUP' or successor.get('source_ref') != run_ref:
            continue
        items = [o for o in status['obligations'] if o.get('subject') == subject and o['obligation_id'] in due
                 and o.get('destination') == destination and o.get('kind') == 'UPDATE' and o.get('status') == 'OPEN'
                 and (o.get('change') or {}).get('base_report_id') == base_id]
        if len(items) != 2:
            continue
        latest = trading_decisions.binding(successor)
        candidates = [o for o in items if o.get('decision') == latest]
        if len(candidates) != 1:
            continue
        new = candidates[0]
        old = next(o for o in items if o is not new)
        if (any(o['change'].get('impact') != 'RISK' or 'review' in o['change'] for o in items)
                or (old.get('decision') or {}).get('version') != successor['version'] - 1):
            continue
        try:
            prior = _basket_alert_basis(db, old, destination)
            if not prior:
                continue
            _, base, original = prior
            if not (original['known_ms'] <= millis(old['created_at']) <= successor['known_ms']
                    <= millis(new['created_at'])):
                continue
            expected = _remaining_basket_change(base, original, successor)
            if expected and expected == new['change'] and _unassigned_basket_notice(db, new):
                pairs[old['obligation_id']] = new['obligation_id']
        except (Conflict, FileNotFoundError, KeyError, TypeError, ValueError):
            continue
    return pairs


def _partially_reverted_basket(db, item, destination, at):
    """Withdraw an unsent basket alert after its remaining changes were displayed."""
    basis = _basket_alert_basis(db, item, destination)
    if not basis:
        return None
    first = millis(item['created_at'])
    for row in _closed_reports(db, destination):
        if row['last_checked_ms'] < first:
            break
        report = db.value(row['digest'])['payload']
        resolved = _basket_report_proof(db, item, destination, at, basis, row['object_id'], report)
        if resolved:
            return resolved
    return None


def _basket_report_proof(db, item, destination, at, basis, report_id, report):
    notice, base, original = basis
    subject, ref, change = item['subject'], item['decision'], item['change']
    objects = Entities(db)
    first = millis(item['created_at'])
    document = report['document']
    if (report_id != report['report_id'] or report['status'] != 'DELIVERED'
            or report['text_match'] != 'EXACT' or report['run_ref'] != original['source_ref']
            or millis(report['created_at']) < first or document.get('limited') is not False
            or document.get('purpose') not in ('DAILY', 'UPDATE')
            or document.get('base_report_id') != base['report_id']
            or item['obligation_id'] in report['obligation_ids']
            or not allocation_shown(report, subject)
            or not _confirmed_edition(db, report, destination, at)):
        return None
    successor_ref = next((r for r in report['decisions'] if r['kind'] == ref['kind']
                          and r['object_id'] == ref['object_id'] and r['version'] > ref['version']), None)
    if not successor_ref:
        return None
    successor = trading_decisions._bound_record(objects, successor_ref)
    expected = _remaining_basket_change(base, original, successor)
    if not expected:
        return None
    displayed = trading_report.displayed_modules(document)['allocation'].get(subject, '')
    if expected['after'] not in displayed or change['after'] in displayed:
        return None
    for key in report['obligation_ids']:
        replacement = _by_id(db, key, OBLIGATION)['payload']
        if (replacement.get('status') == 'DELIVERED' and replacement.get('report_id') == report['report_id']
                and replacement.get('destination') == destination and replacement.get('subject') == subject
                and replacement.get('decision') == successor_ref and replacement.get('change') == expected):
            receipt = report['receipt']
            proof = {'kind': 'BASKET_PARTLY_REVERTED_BEFORE_DISPATCH', 'base_report_id': base['report_id'],
                     'original': ref, 'replacement': successor_ref, 'replacement_obligation': key,
                     'report_id': report['report_id'], 'receipt_ref': publication.display(receipt)['record_ref'],
                     'checked_at': receipt['checked_at']}
            return notice, None, report, proof, []
    return None


def reconcile_revised_updates(db, destination, at):
    """Return references to withdrawals committed alongside their supporting evidence."""
    revisions = []
    for item in _records(db, destination):
        change = item.get('change') or {}
        if (item.get('kind') != 'UPDATE' or item.get('destination') != destination or item.get('status') != 'OPEN'
                or change.get('impact') != 'RISK' or 'review' in change):
            continue
        kind = (item.get('decision') or {}).get('kind')
        try:
            if kind == 'PLAN':
                if item['subject'] == trading_policy.POSITION_SUBJECT:
                    resolved = (_expired_position_draft(db, item, destination, at) if item.get('report_id') else
                                _unassigned_position_update(db, item, destination, at))
                else:
                    resolved = _partially_reverted_basket(db, item, destination, at)
            elif kind == 'DECISION' and isinstance(change.get('path'), str) and change['path'].startswith('market.'):
                resolved = _revision_coverage(db, item, destination, at)
            else:
                continue
        except (Conflict, FileNotFoundError, KeyError, TypeError, ValueError):
            continue  # Incomplete evidence keeps every member of the draft open.
        if not resolved:
            continue
        original, draft, report, proof, allocations = resolved
        reason = {
            'BASKET_PARTLY_REVERTED_BEFORE_DISPATCH': 'Unsent basket change partly reverted and its remaining changes were displayed',
            'UNASSIGNED_RISK_REVISED_BEFORE_DISPLAY': 'Unsent risk revised and the current risk displayed. No delivery credit.',
            'POSITION_WINDOW_REPLACED_BEFORE_DISPATCH': 'Unsent risk window ended, reviewed and replaced by a subsequent displayed hedge',
        }.get(proof.get('kind'), 'Risk revised before dispatch and independently reassessed in the next confirmed edition')
        closed = _put(db, original['object_id'], original, {**item, 'status': 'SUPERSEDED', 'resolution': proof},
                      reason, active=False)
        revisions.append({'obligation_id': closed['object_id'], 'version': closed['version']})
        for row, coverage in allocations:
            _close_obligation(db, row, publication.display(report['receipt'])['completed_at'], report['report_id'], coverage=coverage)
        if draft:
            value = {**draft['payload'], 'status': 'SUPERSEDED', 'superseded_by': report['report_id'], 'resolution': proof}
            _put(db, draft['object_id'], draft, value, reason, active=False, dependencies=_body_dependency(value))
    return revisions


def withdrawal_receipt(db, pointer, destination, pin):
    """Read the committed withdrawal and the exact replacement. Never count a new dispatch."""
    key = pointer['obligation_id']
    row = _by_id(db, key, OBLIGATION)
    item = row['payload']
    proof = item.get('resolution') or {}
    if (row['active'] or row['version'] != pointer['version'] or item['status'] != 'SUPERSEDED'
            or item['obligation_id'] != key or item['kind'] != 'UPDATE' or item.get('destination') != destination
            or not millis(pin['started_at']) <= row['known_ms'] <= row['recorded_ms'] <= millis(pin['finished_at'])):
        raise Conflict('withdrawal binding does not match this execution')
    kind = proof.get('kind') or proof.get('source')
    report_id = proof['report_id']
    edition = _by_id(db, report_id, REPORT)
    report = edition['payload']
    if (edition['active'] or report['report_id'] != report_id or report['status'] != 'DELIVERED'
            or key in report['obligation_ids'] or report['receipt']['checked_at'] != proof['checked_at']
            or publication.display(report['receipt'])['record_ref'] != proof['receipt_ref']):
        raise Conflict('withdrawal is not linked to the original replacement receipt')
    result = {'status': 'SUPERSEDED', 'subject': item['subject'], 'basis': kind,
              'replacement_report': report_id, 'readback': report['text_match']}
    if kind == 'BASKET_PARTLY_REVERTED_BEFORE_DISPATCH':
        first = Entities(db).get('DELIVERY', key, version=1)
        previous = first['payload']
        if (row['version'] != 2 or previous.get('status') != 'OPEN'
                or item != {**previous, 'status': 'SUPERSEDED', 'resolution': proof}):
            raise Conflict('original alert changed')
        basis = _basket_source(db, previous, destination, _original_basket_notice(first, previous))
        verified = basis and _basket_report_proof(db, previous, destination, pin['finished_at'],
                                                  basis, report_id, report)
        if not verified or verified[3] != proof:
            raise Conflict('unverified remainder of withdrawn change')
        result['replacement_obligation'] = proof['replacement_obligation']
    elif kind == 'UNASSIGNED_RISK_REVISED_BEFORE_DISPLAY':
        first = Entities(db).get('DELIVERY', key, version=1)
        if (row['version'] != 2 or item != {**first['payload'], 'status':'SUPERSEDED', 'resolution':proof}
                or _revised_position_display(db, first, destination, pin['finished_at'], report) != proof):
            raise Conflict('the unassigned alert lacks its independently verified replacement')
    elif (kind not in {'POSITION_WINDOW_REPLACED_BEFORE_DISPATCH', 'REVISED_BEFORE_DELIVERY'}
          or not _confirmed_edition(db, report, destination, pin['finished_at'])):
        raise Conflict('unverified replacement report')
    return result


def confirmed_updates(db, destination, at, *, confirmed=None):
    """Find unassigned obligations proven by an exact, visible, confirmed edition.

    A report may settle a change without qualifying for the daily credit.
    Search only editions that could have been created after the unassigned change.
    """
    pending = {n['obligation_id']: n for n in _records(db, destination)
               if n.get('obligation_id') and n.get('status') == 'OPEN' and n.get('kind') == 'UPDATE'
               and n.get('change') and (n.get('decision') or {}).get('kind') == 'PLAN'
               and n.get('destination') == destination and not n.get('report_id')}
    if not pending:
        return

    def editions():
        if confirmed is not None:
            yield confirmed
            return
        first = min(millis(n['created_at']) for n in pending.values())
        for row in _closed_reports(db, destination):
            if row['last_checked_ms'] < first:
                return
            value = db.value(row['digest'])['payload']
            if value.get('report_id') == row['object_id']:
                yield value

    for report in editions():
        doc = report.get('document') or {}
        if doc.get('purpose') not in ('DAILY', 'UPDATE') or report.get('status') != 'DELIVERED':
            continue
        try:
            if not _confirmed_edition(db, report, destination, at):
                continue
            receipt = report['receipt']
            assistant = publication.display(receipt)
            body = _restore_links(assistant['body'])
            candidates = list(covered_updates(pending.values(), destination, report['decisions'], doc, body))
        except (KeyError, TypeError, ValueError, FileNotFoundError):
            continue
        for notice in candidates:
            key = notice['obligation_id']
            try:
                if (utc(notice['created_at']) > utc(report['created_at']) or key in report['obligation_ids']
                        or not allocation_shown(report, notice['subject'])):
                    continue
                _check_decision_coverage(db, notice, report['decisions'], body, None, document=doc)
            except (KeyError, TypeError, ValueError, FileNotFoundError):
                continue
            del pending[key]
            yield notice, report
        if not pending:
            return


def reconcile_covered_updates(db, destination, at, *, confirmed=None):
    closed = 0
    for notice, report in confirmed_updates(db, destination, at, confirmed=confirmed):
        row = _by_id(db, notice['obligation_id'], OBLIGATION)
        if row['active'] and row['payload'] == notice:
            receipt = report['receipt']
            _close_obligation(db, row, publication.display(receipt)['completed_at'], report['report_id'],
                              coverage={'source': 'CONFIRMED_' + report['document']['purpose'],
                                        'receipt_ref': publication.display(receipt)['record_ref'],
                                        'checked_at': receipt['checked_at']})
            closed += 1
    return closed


def _verified_coverage(db, destination, original, obligation, proof):
    fields = 'obligation_digest report_id receipt_ref reason'
    exact = isinstance(proof, dict) and 'covered_by' in proof
    _exact(proof, fields + (' covered_by' if exact else ' excerpts'), 'review of actually displayed coverage')
    _text(proof['reason'], 'why the actual display covers the original obligation')
    if proof['obligation_digest'] != obligation['digest']:
        raise Conflict('the original feedback changed since its review')
    delivery = _by_id(db, proof['report_id'], REPORT)['payload']
    receipt = delivery.get('receipt') or {}
    assistant = publication.display(receipt)
    if (delivery['status'] != 'DELIVERED' or _channel(delivery['destination']) != _channel(destination)
            or not proof['receipt_ref'] or assistant.get('record_ref') != proof['receipt_ref']
            or _confirmed_display(db, delivery, receipt) == 'MISMATCH'):
        raise Conflict('the original obligation needs a real, completed display in the authorized destination')
    value = obligation['payload']
    if exact:
        covered = _by_id(db, proof['covered_by'], OBLIGATION)['payload']
        if (covered['status'] != 'DELIVERED' or covered['report_id'] != delivery['report_id']
                or covered['obligation_id'] not in delivery['obligation_ids']
                or _obligation_id(covered) != _obligation_id(value)):
            raise Conflict('the delivered obligation does not represent the original feedback')
    else:
        # A report can cover an earlier public market notification when its
        # later decision and actual displayed wording are both pinned.
        sources = db.rows('SELECT e.object_id,v.version FROM entity_versions v JOIN entities e '
                          'ON e.entity_key=v.entity_key WHERE e.kind=%s AND e.scope=%s AND v.digest=%s',
                          ('DECISION', 'PUBLIC', value['trigger_ref']))
        has_successor = any(ref['kind'] == 'DECISION' and ref['object_id'] == row['object_id']
                            and ref['version'] > row['version']
                            for row in sources for ref in delivery['decisions'])
        excerpts = proof['excerpts']
        if (value['kind'] != 'UPDATE' or delivery['run_ref'] != original['run_ref'] or not has_successor
                or not isinstance(excerpts, list) or not excerpts
                or any(_text(part, 'reviewed original display excerpt') not in assistant['body'] for part in excerpts)):
            raise Conflict('the coverage needs the actual successor public decision and displayed passages')
    return delivery['report_id']


def void_misbound(db, *, destination, report_id, expected_digest, evidence_ref, coverage):
    """Retire a proven wrong-destination draft that never began an attempt."""
    _text(expected_digest, 'original frozen report record digest')
    _text(evidence_ref, 'original wrong-binding evidence')
    if not isinstance(coverage, dict):
        raise ValueError('coverage must name the exact original feedback reviewed')
    row = _by_id(db, report_id, REPORT)
    original = row['payload']
    decision = {'original_digest': expected_digest, 'evidence_ref': evidence_ref, 'coverage': coverage}
    previous = original.get('retirement')
    if original['status'] == 'VOID_MISBOUND' and previous and all(previous.get(key) == value
                                                                for key, value in decision.items()):
        return {'report_id': report_id, 'status': original['status'], 'continuations': previous['continuations']}
    if (row['digest'] != expected_digest or not row['active'] or original['status'] != 'PENDING'
            or original['attempt_count'] != 0 or original.get('attempt') is not None or original.get('receipt')
            or original.get('superseded_by') or _channel(original['destination']) == _channel(destination)):
        raise Conflict('only the original unattempted wrong-destination report can be retired')
    if not set(coverage) <= set(original['obligation_ids']):
        raise Conflict('coverage includes unrelated feedback')
    continuations = {}
    for identifier in original['obligation_ids']:
        obligation = _by_id(db, identifier, OBLIGATION)
        value = obligation['payload']
        if (not obligation['active'] or value['status'] != 'OPEN' or value['report_id'] != report_id
                or value.get('destination') != original['destination']):
            raise Conflict('the wrong-destination draft no longer owns the original obligation')
        if identifier in coverage:
            matched_report = _verified_coverage(db, destination, original, obligation, coverage[identifier])
            result = {'outcome': 'COVERED_IN_AUTHORIZED_DESTINATION', 'report_id': matched_report}
        else:
            kept = {key: item for key, item in value.items() if key != 'destination'}
            replacement = _obligation_id(kept)
            if Entities(db).get('DELIVERY', replacement):
                raise Conflict('review the existing equivalent obligation before retiring the wrong destination')
            kept.update(obligation_id=replacement, report_id=None, original_obligation=identifier)
            _put(db, replacement, None, kept, 'Carry outstanding feedback from a wrong-destination draft')
            result = {'outcome': 'RETAINED', 'obligation_id': replacement}
        continuations[identifier] = result
        _put(db, identifier, obligation, {**value, 'status': 'VOID_MISBOUND', 'continuation': result},
             'Retire feedback bound to the unattempted wrong destination', active=False)
    retired = {**original, 'status': 'VOID_MISBOUND',
               'retirement': {**decision, 'continuations': continuations}}
    _put(db, report_id, row, retired, 'Retire the unattempted wrong-destination report',
         active=False, dependencies=_body_dependency(retired))
    return {'report_id': report_id, 'status': retired['status'], 'continuations': continuations}


def reconcile_archived(db, *, destination, report_id, receipt):
    """Attach actual readback to the original archived send without restarting it."""
    if not isinstance(report_id, str) or not HASH.fullmatch(report_id):
        raise ValueError('an original archived delivery identity is required')
    row = Entities(db).get('DELIVERY', report_id)
    if not row or not row['active']:
        raise Conflict('original archived attempt is not available for reconciliation')
    original = row['payload']
    status = original.get('status') or {}
    attempt = status.get('attempt') or {}
    if status.get('state') not in {'SENDING', 'UNKNOWN'} or not attempt.get('request_ref'):
        raise Conflict('archived delivery has no unresolved original bound request')
    artifact_digest = original.get('artifact_digest')
    if not isinstance(artifact_digest, str) or not HASH.fullmatch(artifact_digest):
        raise Conflict('archived delivery lacks its original frozen artifact')
    artifact = db.value(artifact_digest)
    if (fingerprint(encode(artifact)) != report_id or attempt.get('delivery_id') != report_id
            or artifact.get('presentation_mode') != 'VERBATIM'
            or (artifact.get('source') or {}).get('layout', {}).get('format') != 'AUTHORED_REPORT_V1'):
        raise Conflict('archived attempt does not match its original verbatim report')
    target = artifact.get('destination')
    if _channel(target) != _channel(destination) or target != attempt.get('destination'):
        raise Conflict('archived request was addressed to another destination')
    body = artifact.get('body')
    body_digest = fingerprint(_text(body, 'original archived report body').encode('utf-8'))
    if artifact.get('body_hash') != 'sha256:' + body_digest:
        raise Conflict('archived report body differs from its original digest')
    request = _archived_receipt(db, report_id, status.get('request_binding'))
    if not request or request.get('request_ref') != attempt['request_ref']:
        raise Conflict('original native request binding is missing from the archive')

    value = {'attempt': attempt, 'destination': target, 'body_hash': body_digest}
    value['attempt'] = _request_binding(db, value, request, body=body)
    match = _confirmed_display(db, value, receipt, body=body)
    if match == 'MISMATCH':
        raise Conflict('readback does not exactly present the original archived report')
    key = _archive_confirmation_key(report_id, attempt['attempt_id'])
    prior = db.metadata(key)
    if prior:
        if prior['receipt']['assistant'] != receipt['assistant']:
            raise Conflict('the confirmed original archived display is immutable')
        return prior
    result = {'report_id': report_id, 'attempt_id': attempt['attempt_id'], 'status': 'DELIVERED',
              'artifact_digest': artifact_digest, 'receipt': receipt, 'text_match': match}
    db.metadata(key, result, write=True)
    completed_at = receipt['assistant']['completed_at']
    displayed = {'report_id': report_id, 'completed_at': completed_at,
                 'receipt_ref': receipt['assistant']['record_ref'], 'archived_confirmation': key}
    last = db.metadata(_last_key(target))
    if _later_display(displayed, last):
        db.metadata(_last_key(target), displayed, write=True)
    day = _archive_credited_day(artifact, completed_at)
    if day:
        credited = db.metadata(_day_key(target, day))
        if not credited or millis(completed_at) < millis(credited['completed_at']):
            db.metadata(_day_key(target, day), displayed, write=True)
    review_id = artifact['source'].get('report_review', {}).get('review_id')
    if review_id:
        obligation = _existing_obligation(db, {'kind': 'ARCHIVED', 'subject': 'retained feedback',
                                               'trigger_ref': review_id}, target)
        if obligation and obligation['active'] and obligation['payload']['report_id'] is None:
            originals = obligation['payload']['legacy']['deliveries']
            if any(previous['delivery_id'] == report_id for previous in originals):
                _close_obligation(db, obligation, completed_at, report_id)
    return result


def _check_displayed_hedge(db, report):
    """Only price an actual display of the still-current, dispatch-checked main hedge."""
    ref = ((report.get('attempt') or {}).get('hedge_check') or {}).get('decision')
    subject = trading_policy.POSITION_SUBJECT
    if (not ref or report.get('superseded_by') or ref not in report.get('decisions', ())
            or ref['object_id'] != trading_decisions.PERSONAL_PREFIX + subject):
        return None
    record = trading_decisions.current_decision(db, subject)
    if not record or not record['active'] or trading_decisions.binding(record) != ref:
        return None
    shown = _displayed_member(db, report, ref['object_id'])
    if not shown or shown['decision'] != ref or shown.get('position_pending_review'):
        return None
    return trading_hedge.readback_check(record, report['receipt']['checked_at'])


def record_display_restriction(db, *, destination, report_id, receipt):
    """Close only an accepted, partially observed native request with an explicit UI restriction.

    Maintenance shares the node writer with delivery. This is neither a
    failed send nor a receipt. It changes no cursor, routing or daily credit.
    """
    row = _by_id(db, report_id, REPORT)
    value = row['payload']
    _exact(receipt, 'schema destination attempt_id request_ref assistant_ref checked_at record_refs '
           'display_notice evidence_ref', 'original native restriction')
    if value['destination'] != destination or receipt['destination'] != _receiver(value):
        raise Conflict('the original channel and physical receiver must both match')
    if value['status'] == 'DISPLAY_RESTRICTED' and value.get('restriction') == receipt:
        return {'status': value['status'], 'report_id': report_id, 'changed': False}
    partial = value.get('partial_readback') or {}
    assistant = partial.get('assistant') or {}
    refs = _attempt_receipt(receipt, value, checked='checked_at')
    transport = value.get('transport') or {}
    if (not row['active'] or value['status'] != 'UNKNOWN' or value.get('superseded_by')
            or receipt['schema'] != 'BTC_RESTRICTED_DISPLAY_V1'
            or receipt['display_notice'] != '出于安全原因，无法显示此内容'
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', _text(receipt['evidence_ref'], 'native observation digest'))
            or transport.get('status') != 'ACCEPTED' or transport.get('attempt_id') != receipt['attempt_id']
            or partial.get('attempt_id') != receipt['attempt_id']
            or receipt['request_ref'] != partial.get('request_ref')
            or receipt['assistant_ref'] != assistant.get('record_ref')
            or refs != [receipt['request_ref'], receipt['assistant_ref']]
            or len(set(refs)) != 2
            or millis(receipt['checked_at']) < max(millis(partial['checked_at']), millis(transport['recorded_at']),
                                                  millis(value['unconfirmed']['checked_at']))
            or _confirmed_display(db, value, partial) != 'MISMATCH' or not _pending_prefix(_body(db, value), partial)):
        raise Conflict('require the explicit restriction on the exact unconfirmed native response')
    notices = [_by_id(db, key, OBLIGATION) for key in value['obligation_ids']]
    if any(not entry['active'] or entry['payload'].get('report_id') != report_id
           or entry['payload'].get('status') != 'OPEN' for entry in notices):
        raise Conflict('feedback ownership changed. Reconcile the original record before closing')
    reason = 'Record explicit display restriction without granting delivery credit'
    # Content-free deduplication survives normal expiry of the report and its body.
    marker = {'report_id': report_id, 'status': 'DISPLAY_RESTRICTED', 'restriction': receipt}
    db.metadata('trading.display.restriction.' + identity(value['body_hash']), marker, write=True)
    for entry in notices:
        key = entry['object_id']
        db.metadata('trading.display.notice.' + identity(key), {'report_id': report_id}, write=True)
        _put(db, key, entry, {**entry['payload'], 'status': marker['status'],
                              'resolution': {'kind': marker['status'], 'attempt_id': receipt['attempt_id'],
                                             'checked_at': receipt['checked_at']}}, reason, active=False)
    _put(db, report_id, row, {**value, **marker}, reason, active=False, dependencies=_body_dependency(value))
    return {'status': marker['status'], 'report_id': report_id, 'changed': True, 'affected': len(notices)}


def record(db, *, report_id, action, receipt):
    row = _by_id(db, report_id, REPORT)
    value = row['payload']
    state = value['status']
    if value.get('publication') and action not in ('CONFIRM', 'UNKNOWN'):
        raise Conflict('only Page readback or an uncertain publication can update this attempt')
    if state == 'DELIVERED' and action == 'CONFIRM':
        if _confirmed_display(db, value, receipt) != 'MISMATCH' and publication.display(receipt) == publication.display(value['receipt']):
            return value
        raise Conflict('confirmed native display is immutable')
    if state not in {'SENDING', 'UNKNOWN', 'CORRECTION_REQUIRED'}:
        raise Conflict('this native attempt is not awaiting evidence')
    if state == 'CORRECTION_REQUIRED' and action != 'CONFIRM':
        raise Conflict('actual mismatched display is already recorded')
    if action == 'BIND_REQUEST':
        added = {'attempt': _request_binding(db, value, receipt)}
    elif action == 'CONFIRM':
        body = _body(db, value)
        match = _confirmed_display(db, value, receipt, body=body)
        if state == 'CORRECTION_REQUIRED' and receipt['assistant'] != value['receipt']['assistant']:
            raise Conflict('correction requires the original actual display or a new report')
        prior = value.get('unconfirmed')
        if (prior and prior['attempt_id'] == receipt['attempt_id']
                and utc(receipt['checked_at']) < utc(prior['checked_at'])):
            raise Conflict('re-read the original request after the latest unconfirmed observation')
        if state != 'CORRECTION_REQUIRED' and match == 'MISMATCH' and _pending_prefix(body, receipt):
            # Do not close the obligation or freeze a transient prefix as
            # an immutable correction. Keep the original attempt recoverable.
            observed = {key: receipt[key] for key in ('attempt_id', 'checked_at', 'record_refs')}
            observed.update(schema='BTC_UNCONFIRMED_READBACK_V1',
                            detail='仅回读到冻结正文的前段。沿原请求核对完整正文及实际结束状态。')
            added = {'status': 'UNKNOWN', 'unconfirmed': observed, 'partial_readback': receipt}
        else:
            added = {'status': 'CORRECTION_REQUIRED' if match == 'MISMATCH' else 'DELIVERED',
                     'receipt': receipt, 'text_match': match}
            if added['status'] == 'DELIVERED':
                if check := _check_displayed_hedge(db, {**value, **added}):
                    added['hedge_readback'] = check
                if value.get('publication'):
                    publication.publish(db, value, receipt)
                _finalize_feedback(db, value, receipt)
    elif action == 'ACKNOWLEDGE':
        new_status = _acknowledge(value, receipt)
        if value.get('transport') and millis(receipt['recorded_at']) < millis(value['transport']['recorded_at']):
            return value
        if value.get('unconfirmed') and utc(receipt['recorded_at']) < utc(value['unconfirmed']['checked_at']):
            return value
        added = {'status': new_status, 'transport': receipt}
    elif action == 'UNKNOWN':
        _exact(receipt, 'schema attempt_id checked_at record_refs detail', 'uncertain native attempt')
        if receipt['schema'] != 'BTC_UNCONFIRMED_READBACK_V1':
            raise ValueError('unsupported uncertain readback')
        _text(receipt['detail'], 'uncertain delivery detail')
        _attempt_receipt(receipt, value, checked='checked_at')
        if value.get('transport') and millis(receipt['checked_at']) < millis(value['transport']['recorded_at']):
            return value
        if value.get('unconfirmed') and utc(receipt['checked_at']) < utc(value['unconfirmed']['checked_at']):
            return value
        added = {'status': 'UNKNOWN', 'unconfirmed': receipt}
    elif action in {'NOT_SENT', 'BLOCKED'}:
        _non_dispatch(value, receipt)
        added = {'status': 'BLOCKED' if action == 'BLOCKED' else 'NOT_SENT_CONFIRMED', 'receipt': receipt}
        if receipt['dispatch_evidence'].get('code') and (action != 'BLOCKED'
                or not _capacity_block({**value, **added}, None)):
            raise Conflict('a conversation limit requires a verified BLOCKED attempt with no accepted request')
    else:
        raise ValueError('unsupported native delivery action')
    result = {**value, **added}
    if result['status'] in {'DELIVERED', 'CORRECTION_REQUIRED'}:
        # The original observation remains in entity history.
        result.pop('partial_readback', None)
    _put(db, report_id, row, result, 'Record native delivery evidence',
         active=(row['active'] and result['status'] != 'DELIVERED' and
                 (not result.get('superseded_by') or result['status'] in {'SENDING', 'UNKNOWN'})),
         dependencies=_body_dependency(result))
    return result
