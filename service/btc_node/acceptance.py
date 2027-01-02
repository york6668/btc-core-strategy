"""Evidence-bound acceptance windows; elapsed time never implies acceptance."""
from datetime import datetime, timedelta, time
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from .codec import Conflict, encode, identity, millis, stamp, utc
from .entities import Entities


JST = ZoneInfo('Asia/Tokyo')
CRITERIA = ('prices_history', 'regions_retests', 'forward_outcomes', 'personal_allocation',
            'research_corrections', 'cli_mcp_runtime', 'migration_recovery',
            'retention_capacity', 'report_delivery')


METHOD = 'NATIVE_HOURLY'
PHASES = {'trading.' + name for name in (
    'open', 'market', 'import_accounts', 'portfolio_decision', 'hedge_advice', 'assess_feedback',
    'report', 'begin_delivery', 'record_delivery', 'review')}


def start(db, *, release):
    if (db.metadata('writer') or {}).get('owner') != 'DOCKER':
        raise Conflict('natural acceptance begins only after actual writer cutover')
    root = Path(db.settings['release_root']).resolve()
    if not release or (root.parent / 'current').resolve() != root / release:
        raise Conflict('acceptance requires the current installed release')
    prior = db.metadata('acceptance') or {}
    if prior.get('method') == METHOD and 'maintenance' in prior:
        return status(db)
    # Keep open duties and their original indices. Completed legacy checks
    # neither prove the new method nor keep their historical snapshots live.
    defects = [item if item and not item.get('repair') else None for item in prior.get('defects', [])]
    transition = utc().astimezone(JST).date()
    first = transition + timedelta(days=1)
    # Preserve the interrupted day's receipt proofs, including activity on
    # the previous destination. It can never fill one of the three full days.
    prior_runs = prior.get('runs', {}).get(transition.isoformat(), {}) if prior.get('method') == METHOD else {}
    value = {'method': METHOD, 'cutover_ms': millis(), 'release': release,
             'first_full_day': first.isoformat(), 'required_days': 3,
             'days': {}, 'runs': {transition.isoformat(): prior_runs} if prior_runs else {},
             'maintenance': {}, 'defects': defects, 'criteria': list(CRITERIA)}
    db.metadata('acceptance', value, write=True)
    return status(db)


def _start_decision_window(state, release, day, at):
    """Retain all observations. Only full dates after real use count for this method."""
    if not state.get('decision_window'):
        state['decision_window'] = {'release': release, 'first_observation_ms': at,
                                    'first_full_day': (day + timedelta(days=1)).isoformat(), 'required_days': 3}


def _decision_span(state):
    """Keep the release dates fixed. After a failed day, measure a new consecutive sequence."""
    window = state['decision_window']
    first = start = due = datetime.fromisoformat(window['first_full_day']).date()
    span = timedelta(days=window['required_days'])
    while due < start + span:
        review = state.get('days', {}).get(due.isoformat())
        if not review or not review.get('valid'):
            break
        due += timedelta(days=1)
        if any(row['status'] in ('FAIL', 'REPLAY_ONLY') for row in review['checks'].values()):
            start = due
    return first, start, due, start + span


def _covers(state, day, *, include_transition=False, collecting=False):
    for window in (state, state.get('decision_window') or {}):
        if window.get('first_full_day'):
            first = datetime.fromisoformat(window['first_full_day']).date()
            if -int(include_transition) <= (day - first).days < window['required_days']:
                return True
    if state.get('decision_window'):
        first, _, due, end = _decision_span(state)
        # At midnight, the next run starts before the prior day's audit.
        # Preserve the boundary observations, never give them advance credit.
        return first <= day < end or (collecting and day == end and due < end)
    return False


def _open_finding(state, code, day, run_ref, release, criteria, proof):
    """Persist one problem through recurrence, without resetting unrelated windows."""
    index = next((i for i, item in enumerate(state['defects']) if item and item.get('finding') == code), None)
    if index is None:
        index = len(state['defects'])
        state['defects'].append({'reason': code, 'finding': code, 'affected_days': [], 'criteria': criteria,
                                 'recorded_at': stamp()})
    item = state['defects'][index]
    if item.get('repair'):
        item.setdefault('prior_repairs', []).append(item.pop('repair'))
        item['reopened_at'] = stamp()
    if day not in item['affected_days']:
        item['affected_days'].append(day)
    if day in state['days']:
        state['days'][day]['valid'] = False
    if item.get('last_run') != run_ref:
        item.pop('adoption_review', None)
        item.pop('review_checks', None)
        item.update(last_run=run_ref, latest_proof=proof, last_release=release,
                    occurrences=item.get('occurrences', 0) + 1)
    return index


def open_findings(db):
    state = db.metadata('acceptance') or {}
    return [{'index': index, 'issue': item['finding'], 'last_run': item['last_run'],
             'occurrences': item['occurrences'],
             **({'review_checks': list(item['review_checks'])} if item.get('review_checks') else {}),
             **({'adoption_review': {phase: {k: v for k, v in scope.items() if not k.endswith('_proof')}
                                     for phase, scope in item['adoption_review'].items()}}
                if item.get('adoption_review') else {}),
             'remaining': (item.get('repair_progress') or {}).get('remaining_scope', [])}
            for index, item in enumerate(state.get('defects', []))
            if item and item.get('finding') and not item.get('repair')]


def _decision_follow_up(portfolio):
    pending = portfolio.get('decision_review') or {}
    return {'reassess_method': [k for k, row in pending.items() if row.get('second_observation')],
            'stalled_checks': [k for k, row in pending.items() if row.get('investigate_process')]}


def _completed_stages(db, run_ref):
    """After the bounded acceptance window, read only this native run's committed decision operations."""
    stages = {}
    for phase in ('market', 'portfolio_decision', 'assess_feedback'):
        prefix = 'hourly:' + run_ref + ':' + phase + ':'
        rows = db.rows("SELECT operation_id,request_digest FROM operations WHERE operation_id LIKE %s "
                       "AND status='COMMITTED'", (prefix + '%',))
        for row in rows:
            if not row['operation_id'].startswith(prefix):
                continue
            request = db.value(row['request_digest'])
            if request.get('method') == 'trading.' + phase and request.get('params', {}).get('run_ref') == run_ref:
                stages.setdefault(phase, {'count': 0})['count'] += 1
    return stages


def _protection_evidence(db, plan, ref):
    """Read the exact decision and its original book, never the later current book."""
    from . import trading_decisions, trading_hedge
    row = trading_decisions._bound_record(Entities(db), ref)
    data = row['payload']
    basis = data['account_basis']
    if (row['source_ref'] != plan['source_ref'] or data['market'] != plan['payload']['market']
            or row['known_ms'] > plan['known_ms'] or not basis.get('snapshot') or not basis.get('basis')):
        return None
    result = data['result']
    quote = result['unit_assessment']['decision_quote']
    source = quote['source']
    digest = source['digest']
    if source.get('type') != 'BLOB' or not isinstance(digest, str) or len(digest) != 64:
        return None
    meta = db.metadata('trading.public.' + digest) or {}
    if (meta.get('execution_basis') != {'market': data['market'], 'run': row['source_ref']}
            or meta.get('digest') != digest or not meta.get('direct_book_receipt')):
        return None
    evidence = db.value(digest)
    book = trading_hedge.book(evidence['content'], meta['direct_book_receipt'])
    if (evidence['url'] != trading_hedge.binance_prices.BTC_PERPETUAL_BOOK or
            quote != {**book, 'source': source} or millis(book['received_at']) > row['known_ms']):
        return None
    return {'basis': (data['policy']['basis'], basis['basis'], basis['snapshot']),
            'result': result, 'policy': data['policy'], 'book': book}


def _spot_uses_same_actions(before, after, hedged_assets):
    """Allow the confirmed hedge observation to change only its spot risk explanation."""
    def comparable(scope):
        assessments = {}
        for name, row in scope['assessments'].items():
            if set(row['assets']) <= hedged_assets:
                row = {k: value for k, value in row.items() if k not in ('report_impact', 'reconsider_when')}
            assessments[name] = row
        return {**scope, 'assessments': assessments}

    return comparable(before) == comparable(after)


def _protection_boundary_reassessment(previous, current, old, new):
    from . import trading_hedge

    before, after = previous['payload'], current['payload']
    old_choice, new_choice = before['choice'], after['choice']
    old_result, new_result = old['result'], new['result']
    assets = set(old_result['hedged_assets'])
    if (not assets or assets != set(new_result['hedged_assets'])
            or old_choice['response_needed'] != new_choice['response_needed']
            or old_choice['preferred'] != new_choice['preferred']
            or old_choice.get('switch_when') == new_choice.get('switch_when')
            or old_result.get('risk') == new_result.get('risk')
            or millis(new['book']['observed_at']) >= millis(trading_hedge.advice_deadline(old_result))
            or not _spot_uses_same_actions(before['spot_discipline'], after['spot_discipline'], assets)):
        return False
    _, boundary = trading_hedge._reprice(old_result, new['book'], old['policy'])
    return bool(boundary and boundary['reason'] in ('PRICE_LEVEL', 'CONTINUATION', 'REBOUND'))


def _is_protection_reassessment(db, previous, current):
    before, after = previous['payload'], current['payload']
    revision = after.get('revision') or {}
    previous_ref = {key: previous.get(key) for key in ('kind', 'object_id', 'version', 'digest')}
    if (revision.get('kind') != 'NEW_EVIDENCE' or not previous_ref['digest']
            or revision.get('previous') != previous_ref
            or before['market'] != after['market'] or before['decisions'] != after['decisions']):
        return False
    old_review, new_review = before.get('protection_review') or {}, after.get('protection_review') or {}
    old_hedge, new_hedge = old_review.get('decision') or {}, new_review.get('decision') or {}
    old_choice, new_choice = before.get('choice') or {}, after.get('choice') or {}
    if (old_review.get('status') != 'CURRENT' or new_review.get('status') != 'CURRENT'
            or any(ref.get('kind') != 'PLAN' or ref.get('object_id') != 'trading/personal/existing-position'
                   or type(ref.get('version')) is not int or not ref.get('digest') for ref in (old_hedge, new_hedge))
            or old_hedge['version'] >= new_hedge['version'] or old_hedge['digest'] == new_hedge['digest']
            or not isinstance(old_choice.get('response_needed'), bool)
            or not isinstance(new_choice.get('response_needed'), bool)
            or not new_choice.get('risk') or old_choice.get('risk') == new_choice['risk']):
        return False
    try:
        old = _protection_evidence(db, previous, old_hedge)
        new = _protection_evidence(db, current, new_hedge)
        if (not old or not new or old['basis'] != new['basis']
                or old['book']['update_id'] == new['book']['update_id']
                or millis(new['book']['observed_at']) <= previous['known_ms']):
            return False
        if old['result']['decision'] == new['result']['decision']:
            return _protection_boundary_reassessment(previous, current, old, new)
        return (old_choice['response_needed'] != new_choice['response_needed']
                and bool(new_choice.get('preferred')) and old_choice.get('preferred') != new_choice['preferred']
                and before.get('spot_discipline') == after.get('spot_discipline'))
    except (Conflict, ValueError, KeyError, TypeError, AttributeError, FileNotFoundError, ArithmeticError):
        # A missing original is not proof of a legitimate second adoption.
        return False


def _repeated_adoption(db, run_ref, stages):
    """Compare this trigger before routine expiry. Retain scope and evidence fingerprints only."""
    result = {}
    for phase in ('market', 'portfolio_decision'):
        stage = stages.get(phase, {})
        count = stage.get('count', 0)
        if count < 2:
            continue
        prefix = 'hourly:' + run_ref + ':' + phase + ':'
        rows = db.rows("SELECT operation_id,request_digest,result_digest FROM operations "
                       "WHERE operation_id LIKE %s AND status='COMMITTED' ORDER BY started_ms,finished_ms,operation_id",
                       (prefix + '%',))
        chain, prior, prior_record, changed, fields = [], None, None, set(), set()
        protection_reassessments = 0
        for row in rows:
            if not row['operation_id'].startswith(prefix):
                continue
            req = db.value(row['request_digest'])
            if req.get('method') != 'trading.' + phase or req.get('params', {}).get('run_ref') != run_ref:
                continue
            item = db.value(row['result_digest'])
            if phase == 'market':
                binding = item.get('market_binding') or {}
                if not binding.get('digest') or binding.get('kind') != 'DECISION':
                    continue
                now = {'market': binding}
            else:
                now = item.get('payload') or {}
                if (item.get('source_ref') != run_ref or not now.get('market')
                        or not isinstance(now.get('decisions'), dict)):
                    continue
            chain.append(identity(req['method'], run_ref, row['request_digest'], row['result_digest']))
            if prior is not None:
                if phase == 'portfolio_decision' and _is_protection_reassessment(db, prior_record, item):
                    protection_reassessments += 1
                for key in ('market', 'decisions', 'choice', 'spot_discipline', 'decision_review',
                            'member_reviews', 'evaluation', 'primary', 'alternatives', 'interactions',
                            'compensation', 'conclusion', 'result', 'policy_status', 'revision', 'protection_review'):
                    if prior.get(key) != now.get(key):
                        changed.add(key)
                for k in ('reason', 'risk', 'alternative', 'opportunity_cost', 'switch_when', 'response_needed'):
                    if (prior.get('choice') or {}).get(k) != (now.get('choice') or {}).get(k):
                        fields.add(k)
            prior, prior_record = now, item
        # A missing or retired operation cannot prove two decisions were equivalent.
        if len(chain) != count or (stage.get('proof') and chain[-1] != stage['proof']):
            result[phase] = {'count': count, 'matched': len(chain), 'comparison': 'CHECK_ORIGINAL'}
            continue
        detail = {'count': count, 'first_proof': chain[0], 'last_proof': chain[-1],
                  'changed': sorted(changed)}
        if phase == 'portfolio_decision':
            detail['choice_fields'] = sorted(fields)
            detail['protection_reassessments'] = protection_reassessments
            detail['comparison'] = ('MARKET_CHANGED' if 'market' in changed else
                                    'MEMBERS_CHANGED' if 'decisions' in changed else 'SAME_MARKET_AND_MEMBERS')
        result[phase] = detail
    return result


def review_due(state, registration_day):
    """Only a later registration can review a whole day, never its own live model turn."""
    target = state.get('decision_window') or state
    if not target.get('first_full_day'):
        return None
    if state.get('decision_window'):
        _, _, due, end = _decision_span(state)
        return due.isoformat() if due < end and due.isoformat() < registration_day else None
    first = datetime.fromisoformat(target['first_full_day']).date()
    for n in range(target['required_days']):
        day = (first + timedelta(days=n)).isoformat()
        if day < registration_day and not state.get('days', {}).get(day, {}).get('valid'):
            return day


def _market_measures(params, result):
    public = params.get('result') or {}
    return {'binding':identity(result['market_binding']) if result.get('market_binding') else None,
            'references':sum(bool((v.get('reference') or {}).get('quote'))
                             for v in (public.get('valuations') or {}).values() if isinstance(v, dict)),
            'thesis_reviews':len(params.get('thesis_reviews') or {})}


def _review_measures(result, proof):
    payload = result.get('payload') or {}
    levels = (payload.get('perp_levels') or {}).get('levels') or {}
    compared = payload.get('benchmark_comparison') or {}
    return {'proof':proof, 'outcome':payload.get('outcome'), 'levels':len(levels),
            'touched':sum(bool(v.get('touch_bars')) for v in levels.values()),
            'benchmark':compared.get('kind') if compared.get('sample_digest') else None,
            'corrections':len(result.get('corrected_reviews') or [])}


def _allocation_measures(result, market):
    portfolio = result.get('payload') or {}
    return {'consumed_market':bool(portfolio.get('market') and identity(portfolio['market']) == market.get('binding')),
            'members':len(portfolio.get('decisions') or {}),
            'unresolved_holdings':sorted((portfolio.get('spot_discipline') or {}).get('unresolved_assets') or [])}


def _earlier_observations(db, runs, current):
    """Measure pre-upgrade decisions once while the original commitments still exist.

    Attach the comparison to today's first new inspection only. Never rewrite
    a historical phase, reconstruct a lost input or retroactively grant inspection.
    """
    if any('earlier' in v.get('open', {}).get('inspection', {}) for v in runs.values()):
        return None
    prior = {ref:stages for ref,stages in runs.items() if ref != current and 'open' in stages and 'market' in stages
             and 'portfolio_decision' in stages and 'consumed_market' not in stages['portfolio_decision']}
    if not prior:
        return {}
    measured = {}
    begin = min(v['open']['at_ms'] for v in prior.values())
    for row in db.rows("SELECT operation_id,request_digest,result_digest FROM operations "
                       "WHERE status='COMMITTED' AND started_ms BETWEEN %s AND %s AND "
                       "(operation_id LIKE 'hourly:%%:market:%%' OR operation_id LIKE 'hourly:%%:review:%%' "
                       "OR operation_id LIKE 'hourly:%%:portfolio_decision:%%') ORDER BY started_ms,operation_id",
                       (begin, millis())):
        parts = row['operation_id'].split(':', 3)
        if len(parts) != 4 or parts[1] not in prior:
            continue
        _, ref, phase, _ = parts
        method = 'trading.'+phase
        proof = identity(method, ref, row['request_digest'], row['result_digest'])
        if phase != 'review' and prior[ref].get(phase, {}).get('proof') != proof:
            continue
        req = db.value(row['request_digest'])
        if req.get('method') != method or req.get('params', {}).get('run_ref') != ref:
            continue
        result = db.value(row['result_digest'])
        trace = measured.setdefault(ref, {})
        if phase == 'market':
            trace['market'] = _market_measures(req['params'],result)
        elif phase == 'portfolio_decision' and trace.get('market'):
            trace['portfolio_decision'] = _allocation_measures(result,trace['market'])
        elif phase == 'review':
            trace.setdefault('review',[]).append(_review_measures(result,proof))
    return {ref:v for ref,v in measured.items() if 'portfolio_decision' in v}


def inspect_run(db, *, run_ref):
    """Post-finish check for this registered run. No dispatch or portfolio mutation."""
    from .trading import _registered_run
    pin = _registered_run(db, run_ref)
    source = json.loads(Path(db.settings['host_node_config']).read_bytes())
    registered = _trigger_ms(pin, run_ref, source.get('automation_id'))
    if not registered or pin.get('status') != 'FINISHED' or not pin.get('finished_at'):
        raise Conflict('inspect the original registered run only once it has finished')
    state = db.metadata('acceptance') or {}
    if state.get('method') != METHOD:
        raise Conflict('missing natural observation method')
    day = datetime.fromtimestamp(registered / 1000, JST).date().isoformat()
    stages = state.get('runs', {}).get(day, {}).get(run_ref, {})
    inspection = {}
    result = pipeline(db, run_ref=run_ref, inspection=inspection)
    if not stages:
        # Continue diagnostics without extending the observation window, copying
        # private material, or awarding this run retrospective acceptance credit.
        stages = _completed_stages(db, run_ref)
        if 'portfolio_decision' in stages:
            stages['portfolio_decision'].update(inspection)
    issues = list(result.get('errors', []))
    if not {'market', 'portfolio_decision', 'assess_feedback'} <= stages.keys():
        issues.append('INCOMPLETE_DECISION')
    adoption_review = _repeated_adoption(db, run_ref, stages)
    portfolio_adoption = adoption_review.get('portfolio_decision', {})
    if ('market' in adoption_review or
            portfolio_adoption.get('count', 1) - 1 > portfolio_adoption.get('protection_reassessments', 0)):
        issues.append('REPEATED_ADOPTION')
    # Rejections never become adopted operations. The pinned host counts
    # only distinct edits with the same on-sheet refusal before cleanup.
    rework = pin.get('decision_rework') or {}
    repeated = set()
    for phase in ('market', 'portfolio_decision', 'hedge_advice', 'preflight'):
        counts = rework.get(phase) or {}
        criteria = ('same_failure', 'same_check') if phase == 'preflight' else ('same_failure',)
        if any(2 <= counts.get(k, 0) <= counts.get('attempts', 0) for k in criteria):
            repeated.add('REPEATED_VALIDATION_' + phase.upper())
    issues.extend(sorted(repeated))
    # A repeated research failure warrants diagnosis. Market risk itself is
    # not a software failure. Recovery work remains scoped to that topic.
    compared = inspection or stages.get('portfolio_decision') or {}
    escalated = compared.get('reassess_method', [])
    if compared.get('stalled_checks'):
        issues.append('REPEATED_REVIEW_WITHOUT_PROGRESS')
    opened = []
    for problem in sorted(set(issues)):
        if problem in repeated:
            area = ['cli_mcp_runtime', 'research_corrections']
        elif problem in {'BTC_SPOT_WINDOW_MISMATCH', 'HEDGE_REVIEW_WINDOW_MISMATCH'}:
            area = ['prices_history', 'research_corrections']
        elif problem in {'DECISION_REVIEW_FAILED', 'ALTERNATIVE_REVIEW_FAILED', 'ISSUER_EVIDENCE_MISMATCH',
                       'FUND_HOLDING_SOURCE_MISMATCH', 'FUND_REFERENCE_NOT_APPLIED', 'STRESS_RULE_WITHOUT_BASIS',
                       'PORTFOLIO_BINDING_MISMATCH',
                       'REPEATED_ADOPTION', 'REPEATED_REVIEW_WITHOUT_PROGRESS'}:
            area = ['personal_allocation', 'research_corrections']
        elif problem in {'MARKET_BINDING_MISSING', 'PORTFOLIO_MISSING', 'INCOMPLETE_DECISION',
                         'ACCOUNT_BINDING_MISSING', 'FEEDBACK_ASSESSMENT_MISSING', 'MAINTENANCE_FAILED'}:
            area = ['cli_mcp_runtime']
        elif problem == 'NOTIFICATION_UNCONFIRMED':
            # A new request can still be propagating. Inspect it on the next
            # real opportunity, without assuming failure or repeating a send.
            from .trading_publication import pending
            from .trading import destination
            notices = pending(db, destination(db))
            if not any(n['state'] == 'BLOCKED' or
                       n.get('run_ref') and n['run_ref'] != run_ref for n in notices):
                continue
            area = ['report_delivery']
        elif problem in {'REPORT_NOT_CONFIRMED', 'DELIVERY_RECEIPT_MISMATCH', 'DAILY_REPORT_OVERDUE',
                         'FEEDBACK_OVERDUE', 'WITHDRAWAL_RECEIPT_MISMATCH', 'REPORT_COPY_REPEATED',
                         'REPORT_SCENARIO_SCOPE_MISMATCH'}:
            area = ['report_delivery']
        else:
            # Temporary in-flight work stays on its actual reconciliation path.
            continue
        facts = rework if problem in repeated else stages
        index = _open_finding(state, problem, day, run_ref, pin['commit'], area,
                              identity(run_ref, pin['commit'], facts, problem))
        opened.append(index)
        # Keep the specific failed checks with the finding past routine
        # operation expiry. These are rule diagnostics or path names, never
        # a draft, a holding rationale or the underlying evidence body.
        if problem in ('BTC_SPOT_WINDOW_MISMATCH', 'HEDGE_REVIEW_WINDOW_MISMATCH', 'DECISION_REVIEW_FAILED', 'ALTERNATIVE_REVIEW_FAILED', 'ISSUER_EVIDENCE_MISMATCH',
                       'FUND_HOLDING_SOURCE_MISMATCH', 'FUND_REFERENCE_NOT_APPLIED', 'STRESS_RULE_WITHOUT_BASIS', 'REPORT_COPY_REPEATED',
                       'REPORT_SCENARIO_SCOPE_MISMATCH', 'REPEATED_REVIEW_WITHOUT_PROGRESS'):
            checks = {'BTC_SPOT_WINDOW_MISMATCH': result.get('spot_issues'),
                      'HEDGE_REVIEW_WINDOW_MISMATCH': result.get('hedge_issues'),
                      'DECISION_REVIEW_FAILED': result.get('decision_issues'),
                      'ALTERNATIVE_REVIEW_FAILED': result.get('alternative_issues'),
                      'STRESS_RULE_WITHOUT_BASIS': result.get('pressure_issues'),
                      'REPORT_COPY_REPEATED': result.get('copy_issues'),
                      'REPORT_SCENARIO_SCOPE_MISMATCH': result.get('scenario_issues'),
                      'FUND_HOLDING_SOURCE_MISMATCH': result.get('fund_issues'),
                      'FUND_REFERENCE_NOT_APPLIED': result.get('price_issues'),
                      'ISSUER_EVIDENCE_MISMATCH': result.get('issuer_issues'),
                      'REPEATED_REVIEW_WITHOUT_PROGRESS': compared.get('stalled_checks')}[problem]
            if checks:
                state['defects'][index]['review_checks'] = list(dict.fromkeys(checks))
        if problem == 'REPEATED_ADOPTION' and not state['defects'][index].get('adoption_review'):
            state['defects'][index]['adoption_review'] = adoption_review
    # Keep a compact inspection with the original proofs. Operation bodies
    # can expire at 00:35 before the next native registration.
    observed = state.get('runs', {}).get(day, {}).get(run_ref, {}).get('open')
    if observed and 'inspection' not in observed:
        observed['inspection'] = {'errors': sorted(set(issues)), 'findings': opened,
                                  'checked_at': stamp(), 'release': pin['commit']}
        if adoption_review:
            observed['inspection']['adoption_review'] = adoption_review
        earlier = _earlier_observations(db, state['runs'][day], run_ref)
        if earlier is not None:
            observed['inspection']['earlier'] = earlier
    if opened or observed:
        db.metadata('acceptance', state, write=True)
    pending = open_findings(db)
    deferred = _deferred_scopes(db, pin, pending, state)
    due = review_due(state, day)
    return {**result, 'errors': sorted(set(issues)), 'reassess_method': escalated, 'open_findings': pending,
            **({'deferred_scopes': deferred} if deferred else {}),
            **({'review_day': due} if due else {}),
            **({'decision_rework': rework} if rework else {}),
            'handoff': ('本轮已结束。原通知由下一次原调度核对，保留本次页面回执，不重发。'
                        if 'NOTIFICATION_UNCONFIRMED' in issues else
                        '本轮已结束。复评和未结项由下一次原调度承接。'),
            'action': 'REPAIR' if opened or pending else 'REVIEW_METHOD' if escalated else
                      'RECONCILE' if issues else 'OBSERVED'}


def observe_maintenance(db, attempt, capacity):
    """Keep the measured result with the original acceptance day, even after midnight."""
    state = db.metadata('acceptance') or {}
    if state.get('method') != METHOD or 'maintenance' not in state:
        return
    day = attempt['day']
    if not _covers(state, datetime.fromisoformat(day).date(), collecting=True):
        return
    result = attempt['result']
    state['maintenance'][day] = {
        'day': day, 'format': attempt['format'], 'state': attempt['state'],
        'started_ms': attempt['started_ms'], 'finished_ms': attempt['finished_ms'],
        'recovery': attempt['recovery'], 'selection': attempt['preview']['manifest_sha256'],
        'verification': result['verification'], 'removed': result['removed'], 'held': result['held'],
        'capacity': capacity, 'memory': result.get('memory')}
    db.metadata('acceptance', state, write=True)


def _trigger_ms(pin, ref, automation):
    # The release's entry point obtained this time from the original
    # automation registration. Never move a late stage into another day.
    if not automation or pin.get('run_id') != ref:
        return None
    times = {c.get('registered_ms') for c in pin.get('native_contexts', ())
             if c.get('automation_id') == automation and c.get('root_thread_id') == ref
             and c.get('thread_id') == ref}
    if len(times) != 1:
        return None
    instant, = times
    if type(instant) is int and 0 < instant <= millis(pin['started_at']):
        return instant
    return None


def observe(db, method, params, result, request_digest, result_digest, at):
    """One bounded statement of consumption within the original operation transaction."""
    if method not in PHASES or not params.get('run_ref'):
        return
    state = db.metadata('acceptance')
    if not state or state.get('method') != METHOD:
        return
    run = params['run_ref']
    from .trading import _registered_run
    pin = _registered_run(db, run)
    source = Path(db.settings['host_node_config'])
    trigger = _trigger_ms(pin, run, json.loads(source.read_bytes()).get('automation_id'))
    if trigger is None or trigger > at:
        return
    day = datetime.fromtimestamp(trigger / 1000, JST).date()
    if method == 'trading.open' and 'maintenance' in state and not state.get('decision_window'):
        _start_decision_window(state, pin['commit'], datetime.fromtimestamp(at / 1000, JST).date(), at)
        db.metadata('acceptance', state, write=True)
    if not _covers(state, day, include_transition=True, collecting=True):
        return
    stages = state['runs'].setdefault(day.isoformat(), {}).setdefault(run, {})
    # The binding authenticates the pair without retaining the raw operation
    # or making a second archive of account, request or response contents.
    phase = method.split('.')[1]
    step = {'at_ms': at, 'proof': identity(method, run, request_digest, result_digest),
            'count': stages.get(phase, {}).get('count', 0) + 1}
    if phase == 'market':
        step.update(_market_measures(params, result))
    elif phase == 'review':
        step['observations'] = [*stages.get(phase, {}).get('observations', []),
                                _review_measures(result, step['proof'])]
    elif phase == 'portfolio_decision':
        from .trading_decisions import binding
        step.update(_allocation_measures(result, stages.get('market', {})))
        choice = (result.get('payload') or {}).get('choice') or {}
        pressure = []
        findings = check_decision(db, result.get('payload') or {}, at=stamp(datetime.fromtimestamp(at / 1000, JST)),
                                  pressure=pressure)
        if pressure:
            step['pressure_issues'] = pressure
        if findings:
            step['decision_issues'] = findings
        step.update(_decision_follow_up(result.get('payload') or {}))
        if 'response_needed' in choice:
            step['response_needed'] = choice['response_needed']
            step['response_source'] = identity(binding(result), choice['response_needed'], choice['risk'])
    elif phase == 'assess_feedback':
        # A correction or allocation comparison can override requested silence.
        step['outcome'] = result.get('outcome')
    elif phase == 'record_delivery' and params.get('action', '').endswith('_NOTICE'):
        stage = stages.setdefault('notification', {'reports': {}})
        stage.update(at_ms=at, count=stage.get('count', 0) + 1)
        stage['reports'][result['report_id']] = {'proof': step['proof'], 'at_ms': at, 'status': result.get('status')}
        db.metadata('acceptance', state, write=True)
        return
    elif phase in ('record_delivery', 'report', 'begin_delivery'):
        reports = dict(stages.get(phase, {}).get('reports', {}))
        report_id = result.get('report_id')
        if report_id and (phase != 'begin_delivery' or result.get('ready_to_send') is True):
            entry = {'at_ms': at, 'proof': step['proof'], 'status': result.get('status')}
            if phase == 'report':
                replaced = result.get('supersedes') or params.get('supersedes')
                if replaced:
                    entry['supersedes'] = replaced['report_id']
            elif phase == 'begin_delivery':
                entry['attempt'] = identity(result['attempt_id'])
            else:
                receipt = result.get('receipt') or {}
                attempt = receipt.get('attempt_id') or (result.get('attempt') or {}).get('attempt_id')
                if attempt:
                    entry['attempt'] = identity(attempt)
                if result.get('status') == 'DELIVERED' and result.get('receipt_link'):
                    from .trading import material_key
                    from .trading_delivery import MATCHED_DISPLAYS, publication
                    confirmed = (db.metadata(material_key(run)) or {}).get('confirmed_reports', ())
                    if {'report_id': report_id, 'attempt_id': attempt} in confirmed:
                        entry['link'] = identity(result['receipt_link'])
                        completed = publication.display(receipt).get('completed_at')
                        if result.get('complete') and completed and result.get('created_at'):
                            displayed = utc(completed).astimezone(JST).date()
                            if displayed == utc(result['created_at']).astimezone(JST).date():
                                entry['complete_day'] = displayed.isoformat()
                        # Preserve a small comparison proof only. Display of an
                        # older report must never certify this round's analysis.
                        document = result.get('document') or {}
                        lead = document.get('portfolio_conclusion') or {}
                        choice = lead.get('choice') or {}
                        if (not document.get('limited') and result.get('run_ref') == run
                                and 'response_needed' in choice and lead.get('source') in result.get('decisions', ())
                                and result.get('text_match') in MATCHED_DISPLAYS):
                            from .trading_report import response_text
                            visible = publication.display(receipt).get('body', '')
                            if response_text(choice) in visible:
                                entry['displayed_response'] = identity(lead['source'], choice['response_needed'], choice['risk'])
                    elif report_id not in reports:
                        # Looking up an already confirmed delivery is not a new display.
                        entry['prior_confirmation'] = True
            if not (reports.get(report_id, {}).get('link') and entry.get('status') == 'DELIVERED'
                    and not entry.get('link')):
                reports[report_id] = entry
        step['reports'] = reports
    stages[phase] = step
    db.metadata('acceptance', state, write=True)


def _receipt_gaps(ref, pin, stages):
    """Every actual display has its own original proof, including multiple sends in one run."""
    drafts = stages.get('report', {}).get('reports', {})
    sent = stages.get('begin_delivery', {}).get('reports', {})
    records = stages.get('record_delivery', {}).get('reports', {})
    superseded = {v['supersedes'] for v in drafts.values() if v.get('supersedes')}
    links = pin.get('receipt_links') or []
    actual = {x.get('report_id'): identity(x) for x in links}
    expected = {k: v['link'] for k, v in records.items() if v.get('link')}
    if (pin.get('receipt_links_status') != 'READ' or pin.get('unlinked_report_ids')
            or len(links) != len(actual) or len({x.get('record_ref') for x in links}) != len(links)
            or any(not x.get('record_ref') or not x.get('request_ref') for x in links)
            or actual != expected):
        yield 'UNVERIFIED_RECEIPTS'
    current = {x['report_id'] for x in links if x.get('run_ref') == ref and x.get('scope') == 'CURRENT'
               and x.get('report_id') in expected}
    assessment = stages.get('assess_feedback', {})
    if assessment.get('outcome') == 'REPORT_REQUIRED' and not any(
            records[key]['at_ms'] >= assessment['at_ms'] for key in current):
        yield 'REPORT_NOT_CONFIRMED'
        return
    for key in drafts.keys() | sent.keys() | records.keys():
        result = records.get(key, {})
        status = result.get('status')
        if key in sent and (sent[key].get('attempt') != result.get('attempt')
                            or sent[key]['at_ms'] > result.get('at_ms', 0)):
            yield 'REPORT_NOT_CONFIRMED'
            return
        if (key in superseded and (status == 'NOT_SENT_CONFIRMED'
                                  or key not in sent and key not in records)):
            continue
        if key not in sent and key not in drafts and (result.get('prior_confirmation') or status == 'NOT_SENT_CONFIRMED'):
            continue
        if status != 'DELIVERED' or key not in expected or (key in drafts and key not in current):
            yield 'REPORT_NOT_CONFIRMED'
            return


def _resolution_scope(portfolio):
    """One economic decision per use and subject. Conditional sizes do not commit cash."""
    members = (portfolio.get('choice') or {}).get('members') or {}
    spot = (portfolio.get('spot_discipline') or {}).get('assessments') or {}
    reviews = portfolio.get('decision_review')
    if not members or not isinstance(reviews, dict):
        return
    outcomes = {}
    for name, member in members.items():
        if member.get('kind') == 'MONTHLY':
            outcomes['monthly/' + name] = member.get('decision')
        if member.get('kind') == 'TOPUP':
            conditional = member.get('conditional_amounts') or {}
            for group, item in (member.get('groups') or {}).items():
                decision = item.get('decision')
                outcomes['topup/' + group] = ('CONDITIONAL' if decision == 'UNRESOLVED'
                                               and conditional.get(group) is not None else decision)
    for item in spot.values():
        for asset in item.get('assets', ()):
            outcomes['holding/' + asset] = item.get('decision')
    pending = {k for k, v in outcomes.items() if v == 'UNRESOLVED'}
    return {'outcomes': outcomes, 'issues': {k: v.get('issue') for k, v in reviews.items()},
            'mismatched': sorted(pending.symmetric_difference(reviews)),
            'changed_method': sorted(k for k, v in reviews.items() if v.get('method_changed'))}


def _bound_resolutions(db, runs):
    """Use the exact final signature even on silent runs or when old operation payloads have expired."""
    from .entities import key
    from .trading_portfolio import OBJECT_ID
    targets = {row['run_ref']: row for row in runs if row['natural']
               and row['stages'].get('portfolio_decision', {}).get('response_source')}
    if not targets:
        return
    marks = ','.join(['%s'] * len(targets))
    for record in db.rows("SELECT version,digest,source_ref,method_version,known_ms FROM entity_versions "
                          f"WHERE entity_key=%s AND source_ref IN ({marks}) ORDER BY version DESC",
                          (key('PLAN', OBJECT_ID), *targets)):
        row = targets.get(record['source_ref'])
        if not row or record['method_version'] != row['release']:
            continue
        try:
            portfolio = db.value(record['digest'])['payload']
        except (FileNotFoundError, Conflict):
            # This registration stays unverified, independently of its neighbours.
            continue
        choice = portfolio.get('choice') or {}
        bound = {'kind': 'PLAN', 'object_id': OBJECT_ID, 'version': record['version'], 'digest': record['digest']}
        stage = row['stages']['portfolio_decision']
        if ('response_needed' not in choice or 'risk' not in choice or
                identity(bound, choice['response_needed'], choice['risk']) != stage['response_source']):
            continue
        if scope := _resolution_scope(portfolio):
            row['resolution'] = scope
            if scope['issues'] and not row['stages'].get('open', {}).get('inspection'):
                # A retrospective comparison never replaces an original inspection.
                # Use only the decision's own members, market and knowledge time.
                pressure = []
                try:
                    checks = check_decision(db, portfolio, pressure=pressure,
                                            at=stamp(datetime.fromtimestamp(record['known_ms'] / 1000, JST)))
                except (FileNotFoundError, Conflict):
                    scope['recheck'] = {'unavailable': True}
                else:
                    scope['recheck'] = {'decision': checks, 'pressure': pressure}
        del targets[row['run_ref']]


def window(db, *, day):
    from .trading import _registered_run
    date = datetime.strptime(day, '%Y-%m-%d').date()
    begin = datetime.combine(date, time(), JST)
    end = begin + timedelta(days=1)
    if end > utc():
        raise ValueError('acceptance reads a complete Japanese calendar day')
    state = db.metadata('acceptance') or {}
    if state.get('method') != METHOD or not _covers(state, date):
        raise Conflict('outside the active natural acceptance window')
    source = Path(db.settings['host_node_config'])
    automation = json.loads(source.read_bytes()).get('automation_id')
    runs = []
    for ref, stages in state['runs'].get(day, {}).items():
        try:
            pin = _registered_run(db, ref)
        except FileNotFoundError:
            pin = {}
        trigger = _trigger_ms(pin, ref, automation)
        natural = bool(trigger and millis(begin) <= trigger < millis(end))
        complete = bool(natural and pin.get('status') == 'FINISHED' and pin.get('finished_at'))
        reasons = []
        if not complete:
            reasons.append('UNVERIFIED_OR_INCOMPLETE_RUN')
        elif any(not millis(pin['started_at']) <= stage['at_ms'] <= millis(pin['finished_at'])
                 for stage in stages.values()):
            reasons.append('STAGE_TIME_MISMATCH')
        required = {'open', 'market', 'import_accounts', 'portfolio_decision', 'assess_feedback'}
        if required - stages.keys():
            reasons.append('INCOMPLETE_DECISION')
        if stages.get('portfolio_decision', {}).get('decision_issues'):
            reasons.append('DECISION_REVIEW_FAILED')
        if stages.get('portfolio_decision', {}).get('pressure_issues'):
            reasons.append('STRESS_RULE_WITHOUT_BASIS')
        if stages.get('portfolio_decision', {}).get('stalled_checks'):
            reasons.append('REPEATED_REVIEW_WITHOUT_PROGRESS')
        outcome = stages.get('assess_feedback', {}).get('outcome')
        if outcome not in ('SILENT', 'REPORT_REQUIRED', 'EVIDENCE_LIMITED'):
            reasons.append('FEEDBACK_ASSESSMENT_MISSING')
        reasons.extend(_receipt_gaps(ref, pin, stages))
        from .trading_publication import notification
        # A late native trigger belongs to its registration day through
        # finish. Later reconciliations remain separate, even if now visible.
        visible_through = millis(end) - 1
        if complete:
            visible_through = max(visible_through, millis(pin['finished_at']))
        for item in pin.get('receipt_links', []):
            if item.get('channel') != 'PRIVATE_PAGE':
                continue
            notice = notification(db, item['report_id']) or {}
            if (notice.get('state') != 'VISIBLE' or not notice.get('checked_at')
                    or millis(notice['checked_at']) > visible_through):
                reasons.append('NOTIFICATION_UNCONFIRMED')
        runs.append({'run_ref': ref, 'release': pin.get('commit'), 'natural': natural and complete,
                     'registered_ms': trigger, 'finished_at': pin.get('finished_at'),
                     'active': pin.get('status') == 'ACTIVE', 'gaps': reasons, 'stages': stages})
    _bound_resolutions(db, runs)
    maintenance = state.get('maintenance', {}).get(day)
    measured = (maintenance or {}).get('capacity')
    # Trigger date and actual receipt date can differ at midnight.
    complete = sorted({entry['link'] for batch in state['runs'].values() for phases in batch.values()
                       for entry in phases.get('record_delivery', {}).get('reports', {}).values()
                       if entry.get('complete_day') == day and entry.get('link')})
    writer = db.metadata('writer') or {}
    change = writer.get('changed_ms')
    transition = ({'at_ms':change, 'owner':writer.get('owner'),
                   'adopted_after':any(r['natural'] and (r['stages'].get('portfolio_decision') or {}).get('at_ms',0)
                                       >= change for r in runs)}
                  if type(change) is int and millis(begin) <= change < millis(end) else None)
    findings = [{'index': n, 'criteria': item.get('criteria', []), 'code': item.get('finding'),
                 'repaired_at': (item.get('repair') or {}).get('verified_at')}
                for n, item in enumerate(state.get('defects', []))
                if item and day in item.get('affected_days', [])]
    return {'day': day, 'timezone': 'Asia/Tokyo', 'start': stamp(begin), 'end_exclusive': stamp(end),
            'findings': findings, 'writer_change': transition,
            'runs': runs, 'maintenance': maintenance, 'complete_receipts': complete,
            'host_capacity': next(({k:v for k,v in r.items() if k!='native_logs'}
                                   for r in (db.metadata('capacity.host.daily') or []) if r['day']==day), None),
            'capacity': measured or next((r for r in (db.metadata('capacity.daily') or []) if r['day'] == day), None),
            'pending_now': db.rows("SELECT operation_id,status FROM operations WHERE status<>'COMMITTED'"),
            'meaning': 'Verify actual decisions, delivery, gaps, and comparable usage independently of operation counts.'}


def evidence(db, refs):
    if not isinstance(refs, list) or not refs:
        raise ValueError('acceptance needs actual stored evidence')
    result = []
    for ref in refs:
        kind = ref['type']
        if kind == 'ENTITY':
            item = Entities(db).get(ref['kind'], ref['object_id'], version=ref['version'])
            if not item: raise ValueError('acceptance references a missing object version')
            result.append({**ref, 'digest': item['digest']})
        elif kind == 'OPERATION':
            item = db.one('SELECT status,result_digest FROM operations WHERE operation_id=%s', (ref['operation_id'],))
            if not item or item['status'] != 'COMMITTED': raise ValueError('operation result has not been reconciled')
            result.append({**ref, 'digest': item['result_digest']})
        elif kind == 'BLOB':
            db.blobs.get(ref['digest']); result.append(ref)
        elif kind == 'FILE':
            path = Path(ref['path']).resolve(strict=True)
            roots = [Path(db.settings['project']).resolve(), *[Path(p).resolve() for p in db.settings.get('capacity_paths', [])]]
            if not any(path.is_relative_to(root) for root in roots): raise ValueError('acceptance file is outside this node')
            result.append({**ref, 'digest': db.put_blob(path.read_bytes())})
        else:
            raise ValueError('unknown acceptance evidence type')
    return result


def roster(day, registered):
    """Bind the full native list to trigger times, including runs with no writes."""
    return {'day': day, 'registered': len(registered), 'digest': identity(day, registered)}


DAY_GAPS = {'UNVERIFIED_RECEIPTS', 'REPORT_NOT_CONFIRMED', 'NOTIFICATION_UNCONFIRMED'}
OCCASIONAL = {'regions_retests', 'forward_outcomes', 'migration_recovery'}


def _resolution_counts(ordered):
    """Count states, not research opportunities. A missing registration never proves recovery."""
    from collections import Counter
    by_use = {name: Counter(measured=0, unresolved=0, conditional=0, stalled=0)
              for name in ('monthly', 'topup', 'holding')}
    pending, streak, last, previous = {}, Counter(), {}, None
    missing, mismatches, measured = [], [], 0
    rechecked, signals, unavailable = 0, {}, []
    for row in ordered:
        at = row.get('registered_ms')
        stage = row['stages'].get('portfolio_decision') or {}
        scope = row.get('resolution') or {}
        last = scope.get('outcomes', {})
        if not last or not previous or not at or at - previous > 5400000:
            streak.clear()
        previous = at
        if not last:
            if stage:
                missing.append(at)
            continue
        measured += 1
        recheck = scope.get('recheck')
        if recheck and recheck.get('unavailable'):
            unavailable.append(at)
        elif recheck:
            rechecked += 1
            for kind, entries in recheck.items():
                for reason in entries:
                    signals.setdefault((kind, reason), []).append(at)
        if scope['mismatched']:
            mismatches.append({'registered_ms': at, 'different_review_keys': scope['mismatched']})
        streak = Counter({k: streak[k]+1 for k, v in last.items() if v == 'UNRESOLVED'})
        for name, status in last.items():
            counts = by_use[name.split('/', 1)[0]]
            counts['measured'] += 1
            if not status or status == 'UNKNOWN':
                counts['unknown'] += 1
                continue
            counts['conditional'] += int(status == 'CONDITIONAL')
            if status != 'UNRESOLVED':
                continue
            counts['unresolved'] += 1
            stalled = int(name in stage.get('stalled_checks', ()))
            counts['stalled'] += stalled
            item = pending.setdefault(name, {'observations': 0, 'longest_sequence': 0, 'issues': {},
                                             'stalled': 0, 'method_changes': 0})
            item['observations'] += 1
            item['longest_sequence'] = max(item['longest_sequence'], streak[name])
            issue = scope['issues'].get(name) or 'MISSING_REVIEW'
            item['issues'][issue] = item['issues'].get(issue, 0) + 1
            item['stalled'] += stalled
            item['method_changes'] += int(name in scope['changed_method'])
    for name, item in pending.items():
        item['unresolved_at_last_observation'] = (last[name] == 'UNRESOLVED'
                                                  if last.get(name) not in (None, 'UNKNOWN') else None)
    return {'bound_portfolios': measured, 'unverified_portfolios': missing,
            'missing_portfolios': [r.get('registered_ms') for r in ordered if not r['stages'].get('portfolio_decision')],
            'retrospective': {'checked': rechecked, 'unverified': unavailable,
                              'signals': [{'kind': key[0], 'reason': key[1], 'registered_ms': times}
                                          for key, times in sorted(signals.items())]},
            'by_use': {k: dict(v) for k, v in by_use.items()}, 'subjects': pending, 'mismatches': mismatches}


def daily_scope(snapshot, comparison):
    """Expose bounded facts for the original reviewer, never an automatic PASS."""
    from collections import Counter
    totals, outcomes, benchmarks = Counter(), Counter(), Counter()
    streak, longest, counts = Counter(), Counter(), Counter()
    exceptions = []
    last_measured = False
    blocked = {name for f in snapshot['findings'] for name in f['criteria'] if name in CRITERIA}
    rows = snapshot['runs']
    expected = roster(snapshot['day'], {r['run_ref']: r['registered_ms'] for r in rows})
    if not rows or comparison.get('native_roster') != expected:
        blocked.update(('cli_mcp_runtime', 'report_delivery'))
    earlier = {ref:trace for row in rows for ref,trace in
               row['stages'].get('open', {}).get('inspection', {}).get('earlier', {}).items()}
    ordered = sorted(rows, key=lambda r: r.get('registered_ms') or 0)
    resolutions = _resolution_counts(ordered)
    if resolutions['mismatches']:
        blocked.add('personal_allocation')
    for row in ordered:
        stages = row['stages']
        prior = earlier.get(row['run_ref'], {})
        market = {**prior.get('market', {}), **stages.get('market', {})}
        adopted = {**prior.get('portfolio_decision', {}), **stages.get('portfolio_decision', {})}
        if adopted.get('consumed_market') is False:
            blocked.add('personal_allocation')
        inspection = stages.get('open', {}).get('inspection')
        marks = stages.get('review', {}).get('observations', prior.get('review', []))
        # Keep legacy activity and inspection counts distinct from a
        # later read of the choice signed by the original registration.
        signed_choices = row.get('resolution', {}).get('outcomes', {})
        if any(k.startswith('holding/') for k in signed_choices):
            adopted['unresolved_holdings'] = [k.split('/', 1)[1] for k, v in signed_choices.items()
                                               if k.startswith('holding/') and v == 'UNRESOLVED']
        unresolved = adopted.get('unresolved_holdings', [])
        last_measured = 'unresolved_holdings' in adopted
        counts.update(unresolved)
        streak = Counter({key:streak[key]+1 for key in unresolved})
        longest |= streak
        gaps = set(row['gaps'])
        if gaps - DAY_GAPS:
            blocked.add('cli_mcp_runtime')
        if gaps & (DAY_GAPS | {'FEEDBACK_ASSESSMENT_MISSING'}):
            blocked.add('report_delivery')
        if 'STRESS_RULE_WITHOUT_BASIS' in gaps or 'DECISION_REVIEW_FAILED' in gaps:
            blocked.add('personal_allocation')
        if 'REPEATED_REVIEW_WITHOUT_PROGRESS' in gaps:
            blocked.add('research_corrections')
        totals.update({'market': int(bool(market)), 'accounts': int('import_accounts' in stages),
                       'portfolio': int(bool(adopted)), 'inspected': int(bool(inspection)),
                       'feedback': int('assess_feedback' in stages),
                       'primary_price_references': market.get('references', 0),
                       'thesis_reviews': market.get('thesis_reviews', 0),
                       'market_bound': int(adopted.get('consumed_market') is True),
                       'holding_reviews': int('unresolved_holdings' in adopted),
                       'unresolved_holdings': len(unresolved),
                       'reviews': len(marks), 'levels': sum(v['levels'] for v in marks),
                       'touched': sum(v['touched'] for v in marks),
                       'corrections': sum(v['corrections'] for v in marks),
                       'delivered': sum(bool(v.get('link')) for v in
                                        stages.get('record_delivery', {}).get('reports', {}).values())})
        outcomes.update(v['outcome'] for v in marks if v.get('outcome'))
        benchmarks.update(v['benchmark'] for v in marks if v.get('benchmark'))
        duplicates = [key for key in ('market', 'portfolio_decision') if stages.get(key, {}).get('count', 0) > 1]
        # Retain every duplicate count. A later daily review cannot reconstruct
        # a missing post-finish inspection or infer a cause from revision text.
        checked = (inspection or {}).get('adoption_review', {}).get('portfolio_decision', {})
        if duplicates:
            count = adopted.get('count', 0)
            if (duplicates != ['portfolio_decision'] or checked.get('count') != count
                    or checked.get('comparison') != 'SAME_MARKET_AND_MEMBERS'
                    or checked.get('protection_reassessments') != count - 1
                    or not adopted.get('proof') or checked.get('last_proof') != adopted['proof']
                    or 'REPEATED_ADOPTION' in (inspection or {}).get('errors', ())):
                blocked.add('personal_allocation')
        if gaps or duplicates or (inspection or {}).get('errors'):
            exceptions.append({'registered_ms': row['registered_ms'], 'gaps': sorted(gaps),
                               'duplicates': duplicates, 'inspection_errors': (inspection or {}).get('errors'),
                               **({'portfolio_adoptions': checked['count'],
                                   'protection_reassessments': checked['protection_reassessments']}
                                  if 'protection_reassessments' in checked else {})})
    if not snapshot['complete_receipts']:
        blocked.add('report_delivery')
    verified = snapshot.get('maintenance') or {}
    host = snapshot.get('host_capacity') or {}
    if (verified.get('state') != 'COMPLETE' or verified.get('verification') != 'REFERENCES_AND_FILES_CHECKED'
            or not verified.get('selection') or not verified.get('recovery')
            or (verified.get('capacity') or {}).get('allocated_file_bytes_status') != 'MEASURED'
            or host.get('growth_status') != 'COMPARABLE' or type(host.get('net_growth_bytes')) is not int):
        blocked.add('retention_capacity')
    change = snapshot.get('writer_change')
    if change and (not change.get('adopted_after') or change.get('owner') != 'DOCKER'
                   or not verified.get('recovery')):
        blocked.add('migration_recovery')
    needed = {'migration_recovery': change, 'regions_retests': totals['levels'], 'forward_outcomes': sum(benchmarks.values()),
              'prices_history': totals['primary_price_references'], 'personal_allocation': totals['market_bound'],
              'research_corrections': totals['inspected']}
    return {'prior_measured':len(earlier), 'totals': dict(totals), 'decision_review': resolutions,
            'review_outcomes': dict(outcomes), 'benchmarks': dict(benchmarks),
            'unresolved_holding_observations': {k:{'observations':v,'longest_sequence':longest[k],
                                                    'unresolved_at_last_observation':bool(streak[k]) if last_measured else None}
                                                for k,v in counts.items()},
            'writer_change': change, 'exceptions': exceptions, 'findings': snapshot['findings'], 'must_fail': sorted(blocked),
            'no_direct_coverage': sorted(k for k, n in needed.items() if not n),
            'criteria': list(CRITERIA), 'occasional': sorted(OCCASIONAL)}


def daily_revision(snapshot, comparison):
    # Unrelated operations in progress now cannot change yesterday's evidence.
    return identity({k:v for k,v in snapshot.items() if k != 'pending_now'}, comparison)


def _review_day(db, state, snapshot, review, checks):
    from .trading import _registered_run
    ref, day = review['run_ref'], snapshot['day']
    pin = _registered_run(db, ref)
    source = json.loads(Path(db.settings['host_node_config']).read_bytes())
    instant = _trigger_ms(pin, ref, source.get('automation_id'))
    registration = datetime.fromtimestamp(instant / 1000, JST).date().isoformat() if instant else ''
    if (pin.get('status') != 'FINISHED' or not pin.get('finished_at') or pin.get('commit') != review['release']
            or review_due(state, registration) != day or any(r.get('active') for r in snapshot['runs'])):
        raise Conflict('use the outstanding full day from a later completed native registration')
    comparison = review['comparison']
    if (comparison.get('day') != day or review['revision'] != daily_revision(snapshot, comparison)
            or not comparison.get('usage', {}).get('status')):
        raise Conflict('verify the same daily observations and usage before recording')
    facts = daily_scope(snapshot, comparison)
    for name, item in checks.items():
        if set(item) - {'status','actual_input','state_change','consumer_result','natural_gap'}:
            raise ValueError('use only the review findings, evidence is bound by the node')
        if name in facts['must_fail'] and item['status'] != 'FAIL':
            raise Conflict('preserve the observed daily failure for ' + name)
        if item['status'] == 'REPLAY_ONLY':
            raise ValueError('a native observation is not a reviewed replay')
        if item['status'] == 'PASS' and name in facts['no_direct_coverage']:
            raise Conflict('missing direct daily evidence for ' + name)
        if item['status'] == 'NO_OPPORTUNITY' and (name not in OCCASIONAL or
                name not in facts['no_direct_coverage']):
            raise ValueError('reserve missing opportunities for actually unobserved cases')
    return facts


def record(db, *, day, checks, review=None):
    state = db.metadata('acceptance')
    if not state: raise Conflict('acceptance has not started')
    snapshot = window(db, day=day)
    if day < state['first_full_day']:
        raise ValueError('partial cutover day is not a full observation day')
    if set(checks) != set(CRITERIA):
        raise ValueError('every planned acceptance criterion needs an explicit result')
    reviewed = {}
    if review is not None:
        _review_day(db, state, snapshot, review, checks)
        snapshot['review'] = review
    for name, check in checks.items():
        if check.get('status') not in {'PASS', 'FAIL', 'REPLAY_ONLY', 'NO_OPPORTUNITY'}:
            raise ValueError('explicit result required')
        if check['status'] == 'NO_OPPORTUNITY' and (review is None or name not in OCCASIONAL):
            raise ValueError('reserve missing opportunities for unobserved natural cases')
        for field in ('actual_input', 'state_change', 'consumer_result'):
            if not isinstance(check.get(field), str) or not check[field].strip():
                raise ValueError('acceptance must explain actual input, state change and consumed result')
        refs = [] if review is not None else evidence(db, check['evidence'])
        reviewed[name] = {**check, 'evidence': refs}
        if check['status'] in ('REPLAY_ONLY','NO_OPPORTUNITY') and not str(check.get('natural_gap') or '').strip():
            raise ValueError('name the missing natural coverage')
    if review is not None and review['comparison'].get('native_roster'):
        reviewed['cli_mcp_runtime']['native_roster'] = review['comparison']['native_roster']
    runs = snapshot['runs']
    runtime = reviewed['cli_mcp_runtime']
    if runtime['status'] == 'PASS' or reviewed['report_delivery']['status'] == 'PASS':
        expected = roster(day, {r['run_ref']: r['registered_ms'] for r in runs})
        if not runs or runtime.get('native_roster') != expected:
            raise Conflict('include the full registered trigger list digest from node_pipeline --day for this day')
        times = [millis(snapshot['start']), *sorted(r['registered_ms'] for r in runs if r['registered_ms']),
                 millis(snapshot['end_exclusive'])]
        if any(y - x > 5400000 for x, y in zip(times, times[1:])):
            raise Conflict('the native schedule has an unobserved interval')
    if reviewed['cli_mcp_runtime']['status'] != 'FAIL' and (not runs or any(
            set(row['gaps']) - DAY_GAPS for row in runs)):
        raise Conflict('verify every observed run for this full natural day, including partial runs')
    if reviewed['report_delivery']['status'] == 'PASS' and (not runs or not snapshot['complete_receipts'] or any(
            (DAY_GAPS | {'FEEDBACK_ASSESSMENT_MISSING'}).intersection(row['gaps'])
            for row in runs)):
        raise Conflict('an incomplete report or receipt cannot pass the delivery check')
    if reviewed['retention_capacity']['status'] == 'PASS':
        verified = snapshot.get('maintenance') or {}
        if (verified.get('state') != 'COMPLETE' or verified.get('verification') != 'REFERENCES_AND_FILES_CHECKED'
                or not verified.get('selection') or not verified.get('recovery')
                or (verified.get('capacity') or {}).get('allocated_file_bytes_status') != 'MEASURED'):
            raise Conflict('verify the original automatic collection, current references and measured file usage')
        host = snapshot.get('host_capacity') or {}
        if host.get('growth_status') != 'COMPARABLE' or type(host.get('net_growth_bytes')) is not int:
            raise Conflict('verify comparable daily host files, recovery, logs and database allocations')
    captured = db.put_blob(encode(snapshot))
    if review is not None:
        for item in reviewed.values():
            item['evidence'] = [{'type':'BLOB', 'digest':captured}]
    state['days'][day] = {'reviewed_at': stamp(), 'checks': reviewed,
                          'snapshot_digest': captured, 'valid': True}
    db.metadata('acceptance', state, write=True)
    result = status(db)
    if review is not None:
        result['recorded'] = {'day': day, 'revision': review['revision'], 'run_ref': review['run_ref'],
                              'snapshot_digest': captured,
                              'checks': {k:v['status'] for k,v in reviewed.items()}}
    return result


def defect(db, *, reason, affected_days, criteria):
    state = db.metadata('acceptance')
    if not state or not reason.strip() or not set(criteria) <= set(CRITERIA):
        raise ValueError('describe the defect and its affected criteria/windows')
    for day in affected_days:
        if day in state['days']: state['days'][day]['valid'] = False
    state['defects'].append({'reason': reason, 'affected_days': affected_days,
                             'criteria': criteria, 'recorded_at': stamp()})
    db.metadata('acceptance', state, write=True)
    return status(db)


def _scope(value, name, *, allow_empty=False):
    if (not isinstance(value, list) or (not value and not allow_empty) or
            any(not isinstance(part, str) or not part.strip() or part != part.strip() for part in value) or
            len(value) != len(set(value))):
        raise ValueError(name + ' must be a list of distinct non-empty scope names')
    return value


def _limited_risk(item):
    support = item.get('support') or {}
    assessment = item.get('feedback_assessment') or {}
    return (item.get('document', {}).get('limited') is True and item.get('publication')
            and item.get('complete') is False and item.get('decisions') == []
            and assessment.get('purpose') == 'RISK' and assessment.get('report_id') == item.get('report_id')
            and support.get('event_ref') and support['event_ref'] == assessment.get('event_ref'))


def _risk_delivery_scope(db, finding, progress, pin, stages):
    # A replacement of the unattempted risk report and a new standalone
    # risk delivery are different observations. Bind to the original freeze,
    # even if a later failure of the same kind changed the last run.
    if finding['issue'] != 'REPORT_NOT_CONFIRMED':
        return False
    for proof in progress['history'][0]['evidence']:
        if proof.get('type') != 'OPERATION':
            continue
        parts = proof['operation_id'].split(':')
        if len(parts) != 4 or parts[0] != 'hourly' or parts[2] != 'report':
            continue
        source = db.value(proof['digest'])
        store = Entities(db)
        original = store.get('DELIVERY', source['report_id'])
        if not original:
            raise Conflict('找不到原报告，不能确认交付修复。')
        old = original['payload']
        if not _limited_risk(old):
            continue
        if (old.get('attempt_count') != 0 or old['run_ref'] != parts[1] or source['body_hash'] != old['body_hash']
                or old['status'] != 'SUPERSEDED' or not old.get('superseded_by')):
            raise Conflict('原风险稿尚未核实替换。不能用无关整稿或静默轮代替。')
        replacement = (store.get('DELIVERY', old['superseded_by']) or {}).get('payload') or {}
        if ((replacement.get('supersedes') or {}).get('report_id') != old['report_id']
                or replacement.get('status') != 'DELIVERED' or replacement['destination'] != old['destination']):
            raise Conflict('先验证风险稿原替换关系和新稿实收。')
        links = {link['report_id'] for link in pin.get('receipt_links') or ()
                 if link.get('channel') == 'PRIVATE_PAGE' and link.get('scope') == 'CURRENT'
                 and link.get('run_ref') == pin['run_id']}
        if len(finding['remaining']) > 1:
            if replacement['report_id'] not in links or replacement.get('run_ref') != pin['run_id']:
                raise Conflict('核替换稿所属自然轮的原页回执和短通知。')
            return False
        from .trading import material_key
        assessment = (db.metadata(material_key(pin['run_id'])) or {}).get('feedback_assessment') or {}
        key = assessment.get('report_id')
        if key not in links or key in (old['report_id'], replacement['report_id']):
            raise Conflict('尚无新的独立风险稿实收。整稿实收和静默不能代替。')
        item = (store.get('DELIVERY', key) or {}).get('payload') or {}
        if (not _limited_risk(item) or item['run_ref'] != pin['run_id'] or item['status'] != 'DELIVERED'
                or item['feedback_assessment'] != assessment or item['destination'] != old['destination']
                or (stages and any(_receipt_gaps(pin['run_id'], pin, stages)))):
            raise Conflict('核本人页同轮独立风险稿、原事件、派发凭据及通知。')
        return True
    return False


def _run_operations(db, pin, stages, *, risk_only=False):
    """Resolve this observation's committed evidence, not a latest version or a guessed label."""
    ref = pin['run_id']
    keys = {'market', 'import_accounts', 'hedge_advice', 'portfolio_decision', 'assess_feedback',
            'review', 'report', 'begin_delivery', 'record_delivery'}
    expected = {k: stages[k]['proof'] for k in keys if (stages.get(k) or {}).get('proof')}
    required = ({'market', 'assess_feedback', 'report', 'begin_delivery', 'record_delivery'} if risk_only else
                {'market', 'import_accounts', 'portfolio_decision', 'assess_feedback'})
    if stages and not required <= expected.keys():
        raise Conflict('核原市场、评估、风险稿和派发回执。' if risk_only else
                       'check the original market, account, adoption and feedback')
    proofs, evidence = {}, []
    for row in db.rows("SELECT operation_id, request_digest, result_digest FROM operations "
                       "WHERE status='COMMITTED' AND started_ms BETWEEN %s AND %s "
                       "AND (operation_id LIKE %s OR operation_id LIKE 'trading-accounts:%%') ORDER BY started_ms",
                       (millis(pin['started_at']), millis(pin['finished_at']), 'hourly:' + ref + ':%')):
        request = db.value(row['request_digest'])
        method = request.get('method', '')
        phase = method.removeprefix('trading.')
        if (not method.startswith('trading.') or phase not in keys or
                request.get('params', {}).get('run_ref') != ref):
            continue
        proofs.setdefault(phase, set()).add(identity(method, ref, row['request_digest'], row['result_digest']))
        evidence.append({'type': 'OPERATION', 'operation_id': row['operation_id']})
    if not required <= proofs.keys() or any(proof not in proofs.get(k, ()) for k, proof in expected.items()):
        raise Conflict('original stage proof does not match the committed operation')
    return evidence


def _deferred_scopes(db, pin, findings, state):
    """Explain a missing predecessor without altering the recorded finding or signing a scope."""
    deferred = {}
    for finding in findings:
        if not finding['remaining']:
            continue
        index = finding['index']
        if finding.get('last_run') == pin['run_id']:
            deferred[str(index)] = 'FAILED_THIS_RUN'
            continue
        progress = state['defects'][index]['repair_progress']
        try:
            if _recurrence_refs(db, pin, finding, progress) is None:
                deferred[str(index)] = 'NEEDS_PRIOR_RECOVERY'
        except (FileNotFoundError, KeyError, ValueError):
            deferred[str(index)] = 'CHECK_ORIGINAL_RECEIPT'
    return deferred


def _recurrence_refs(db, pin, finding, progress):
    """A prior success before another repeat cannot establish sustained recovery."""
    if (len(finding['remaining']) != 1 or finding['issue'] not in
            {'REPEATED_ADOPTION', 'REPEATED_REVIEW_WITHOUT_PROGRESS'}):
        return []
    from .trading import _registered_run
    failure = _registered_run(db, finding['last_run'])
    failed = millis(failure['finished_at'])
    if millis(progress['verified_at']) >= failed:
        return []
    for row in db.rows("SELECT operation_id, result_digest FROM operations WHERE status='COMMITTED' "
                       "AND operation_id LIKE %s AND started_ms BETWEEN %s AND %s ORDER BY started_ms DESC",
                       ('acceptance:finished:%', failed, millis(pin['started_at']) - 1)):
        seen = db.value(row['result_digest'])
        if (row['operation_id'] != 'acceptance:finished:' + str(seen.get('run_ref'))
                or seen.get('run_ref') in (pin['run_id'], finding['last_run'])
                or seen.get('outcome') not in ('REPORT_REQUIRED', 'SILENT')
                or {'INCOMPLETE_DECISION', finding['issue']} & set(seen['errors'])
                or finding not in seen.get('open_findings', ())):
            continue
        other = _registered_run(db, seen['run_ref'])
        if failed < millis(other['started_at']) <= millis(other['finished_at']) < millis(pin['started_at']):
            return [{'type': 'OPERATION', 'operation_id': row['operation_id']}]
    return None


def _post_recurrence(db, pin, finding, progress):
    refs = _recurrence_refs(db, pin, finding, progress)
    if refs is None:
        raise Conflict('本轮只能证明复发后的首次恢复。保留原检查，后续独立自然轮再验。')
    return refs


def _corrected_review(db, prior, cutoff):
    """Absence of a fresh failure is not evidence that the original was amended."""
    from . import trading_decisions, trading_hedge
    if any(trading_hedge.review_conflicts(db, prior)):
        raise Conflict('original trade window still has an unresolved contradiction')
    refs = []
    objects = Entities(db)
    for row in db.rows("SELECT result_digest FROM operations WHERE status='COMMITTED' AND operation_id LIKE %s",
                       ('hourly:' + prior + ':review:%',)):
        original = db.value(row['result_digest'])
        if original.get('kind') != 'REVIEW' or original.get('source_ref') != prior:
            continue
        current = objects.get('REVIEW', original['object_id'])
        fix = current and current['payload'].get('trade_correction')
        if (fix and fix.get('issue') == 'TRADE_SWITCH_CONTRADICTION'
                and fix.get('original') == trading_decisions.binding(original)
                and current['recorded_ms'] <= cutoff and current['payload'].get('perp_levels')):
            refs.append({'type': 'ENTITY', 'kind': 'REVIEW', 'object_id': current['object_id'],
                         'version': current['version']})
    if not refs:
        raise Conflict('核原复评的实际更正，缺失原记录不能证明修复。')
    return refs


def _corrected_scenario(db, pin, prior):
    """A clean run or a different correction is not delivery of this amendment."""
    from . import trading, trading_delivery as delivery
    original = trading._registered_run(db, prior)
    affected = {link['report_id'] for link in original.get('receipt_links', ())
                if link.get('channel') == 'PRIVATE_PAGE'}
    objects = Entities(db)
    for link in pin.get('receipt_links', ()):
        if link.get('channel') != 'PRIVATE_PAGE':
            continue
        current = objects.get('DELIVERY', link['report_id'])
        report = (current or {}).get('payload') or {}
        doc = report.get('document') or {}
        if (report.get('run_ref') != pin['run_id'] or report.get('status') != 'DELIVERED'
                or report.get('text_match') not in delivery.MATCHED_DISPLAYS
                or report.get('destination') != trading.destination(db) or doc.get('purpose') != 'CORRECTION'
                or doc.get('corrects') not in affected):
            continue
        earlier = objects.get('DELIVERY', doc['corrects'])
        old = (earlier or {}).get('payload') or {}
        if old.get('run_ref') != prior or not old.get('document'):
            continue
        due = delivery._scenario_scope_correction(db, {**old['document'], 'report_id': doc['corrects'],
                                                       'decisions': old['decisions']})
        if due and due['reason'] in (doc.get('correction_reason') or ''):
            return [{'type': 'ENTITY', 'kind': 'DELIVERY', 'object_id': item['object_id'], 'version': item['version']}
                    for item in (earlier, current)]
    raise Conflict('核原定投测算范围和同一份实收的正式更正。静默、普通更新和其他更正均不能代替。')


def verify_scope(db, *, run_ref, defect_index, scope, reason):
    """Attach one independently assessed, pre-existing scope to a finished natural run.

    The caller supplies the actual finding and analysis. This narrow path cannot
    create criteria, mark all gaps fixed or advance a second time on one run.
    """
    from . import trading
    if (type(defect_index) is not int or defect_index < 0 or not isinstance(scope, str)
            or not isinstance(reason, str) or not reason.strip() or reason.strip() == scope):
        raise ValueError('identify one outstanding check and explain the observed result')
    pin = trading._registered_run(db, run_ref)
    config = json.loads(Path(db.settings['host_node_config']).read_bytes())
    trigger = _trigger_ms(pin, run_ref, config.get('automation_id'))
    root = Path(db.settings['release_root']).resolve()
    if (not trigger or pin.get('status') != 'FINISHED' or not pin.get('finished_at')
            or millis(pin['finished_at']) < millis(pin['started_at']) or not pin.get('commit')
            or (root.parent / 'current').resolve() != root / pin['commit']):
        raise Conflict('verify the original finished trigger on its installed release')
    operation = 'acceptance:finished:' + run_ref
    entry = db.one("SELECT request_digest,result_digest FROM operations WHERE operation_id=%s AND status='COMMITTED'",
                   (operation,))
    if not entry or db.value(entry['request_digest']) != {
            'method': 'acceptance.inspect_run', 'params': {'run_ref': run_ref}}:
        raise Conflict('read the original post-finish inspection first')
    receipt = db.value(entry['result_digest'])
    state = db.metadata('acceptance') or {}
    day = datetime.fromtimestamp(trigger / 1000, JST).date().isoformat()
    stages = state.get('runs', {}).get(day, {}).get(run_ref, {})
    finding = next((x for x in open_findings(db) if x['index'] == defect_index), None)
    if (not finding or finding not in receipt.get('open_findings', ()) or not finding['remaining']
            or finding['remaining'][0] != scope or finding.get('last_run') == run_ref
            or finding['issue'] in receipt['errors'] or receipt.get('run_ref') != run_ref
            or receipt.get('release') != pin['commit'] or state.get('method') != METHOD):
        raise Conflict('scope is no longer first, was absent at finish or failed again')
    item = state['defects'][defect_index]
    progress = item['repair_progress']
    if millis(progress['verified_at']) >= millis(pin['started_at']):
        raise Conflict('the next scope needs a distinct subsequent observation')
    if not stages and _covers(state, datetime.fromisoformat(day).date(), include_transition=True):
        raise Conflict('observation is missing from its original active window')
    risk_only = _risk_delivery_scope(db, finding, progress, pin, stages)
    # Verify only this delivery. Do not waive, remove or close the separate
    # portfolio, account or incomplete-run failures in the inspection.
    blockers = {'DELIVERY_RECEIPT_MISMATCH', 'MARKET_BINDING_MISSING', 'PORTFOLIO_BINDING_MISMATCH'}
    if risk_only:
        if receipt.get('outcome') != 'REPORT_REQUIRED' or not receipt['published']:
            raise Conflict('verify the delivered limited risk notification')
    else:
        blockers.update({'INCOMPLETE_DECISION', 'ACCOUNT_BINDING_MISSING'})
    if ((stages and receipt.get('outcome') != stages.get('assess_feedback', {}).get('outcome'))
            or receipt.get('outcome') not in ('REPORT_REQUIRED', 'SILENT')
            or receipt['confirmed'] != receipt['published'] or receipt['visible_notices'] != receipt['published']
            or (receipt['outcome'] == 'REPORT_REQUIRED' and not receipt['published'])
            or blockers & set(receipt['errors'])):
        raise Conflict('observe the actual complete feedback and applicable delivery first')
    refs = [{'type': 'OPERATION', 'operation_id': operation},
            *_post_recurrence(db, pin, finding, progress), *_run_operations(db, pin, stages, risk_only=risk_only)]
    if finding['issue'] == 'HEDGE_REVIEW_WINDOW_MISMATCH':
        refs.extend(_corrected_review(db, finding['last_run'], millis(pin['finished_at'])))
    if finding['issue'] == 'REPORT_SCENARIO_SCOPE_MISMATCH':
        refs.extend(_corrected_scenario(db, pin, finding['last_run']))
    remaining = finding['remaining'][1:]
    result = repair(db, defect_index=defect_index, release=pin['commit'], reason=reason,
                    evidence_refs=refs, preserve_window=True, verified_scope=[scope], remaining_scope=remaining)
    saved = db.metadata('acceptance')['defects'][defect_index]['repair_progress' if remaining else 'repair']
    if (saved['remaining_scope'] != remaining or saved['history'][-1]['verified_scope'] != [scope]
            or (defect_index in result['open_defects']) != bool(remaining)):
        raise Conflict('review the original acceptance result')
    return {'run_ref': run_ref, 'release': pin['commit'], 'defect_index': defect_index, 'scope': scope,
            'remaining': remaining, 'evidence_count': len(saved['evidence']), 'complete': not remaining}


def repair(db, *, defect_index, release, reason, evidence_refs, preserve_window=False,
           verified_scope=None, remaining_scope=None):
    """Record evidenced repair against the original defect without losing gaps.

    Content corrections can use reviewed locked real inputs and the complete
    consumed result. Adoption, delivery, natural execution and forward outcomes
    require their actual evidence when those are part of the claimed scope.
    A scoped repair keeps the shared window and leaves named gaps open.
    """
    state=db.metadata('acceptance')
    if not state or not isinstance(defect_index,int) or not 0<=defect_index<len(state['defects']):
        raise ValueError('repair must reference a recorded defect')
    item=state['defects'][defect_index]
    if not item:
        raise Conflict('this original defect no longer has outstanding work')
    if not reason.strip() or not release.strip():raise ValueError('describe the actual verified repair and release')
    if type(preserve_window) is not bool: raise ValueError('preserve_window must be boolean')
    scoped = verified_scope is not None or remaining_scope is not None
    if item.get('repair'):
        raise Conflict('defect already repaired; do not move the observation window again')
    prior = item.get('repair_progress')
    if scoped:
        verified = _scope(verified_scope, 'verified_scope')
        remaining = _scope(remaining_scope, 'remaining_scope', allow_empty=True)
        if not preserve_window or set(verified) & set(remaining):
            raise ValueError('scoped repair needs preserve_window and disjoint scopes')
        if prior:
            outstanding = prior.get('remaining_scope')
            if not outstanding or not set(verified) <= set(outstanding) or set(remaining) != set(outstanding) - set(verified):
                raise Conflict('scoped repair must resolve only named remaining scope')
    elif prior:
        raise Conflict('scoped repair has remaining work; use its named scope')
    proof=evidence(db,evidence_refs)
    milestone={'release':release,'reason':reason,'evidence':proof,'verified_at':stamp()}
    result=dict(milestone)
    if preserve_window:
        result['preserve_window'] = True
    else:
        state.update(days={}, runs={}, maintenance={}, cutover_ms=millis())
        state['first_full_day']=(utc().astimezone(JST).date()+timedelta(days=1)).isoformat()
        state['release']=release
    if scoped:
        result['verified_scope'] = (prior.get('verified_scope', []) if prior else []) + verified
        result['remaining_scope'] = remaining
        result['history'] = (prior.get('history', []) if prior else []) + [dict(milestone, verified_scope=verified)]
        if remaining:
            item['repair_progress'] = result
        else:
            item.pop('repair_progress', None)
            item['repair'] = result
    else:
        item['repair'] = result
    db.metadata('acceptance',state,write=True)
    return status(db)


def status(db):
    state = db.metadata('acceptance')
    if not state: return {'status': 'NOT_STARTED', 'scope': 'LOCAL_NATURAL_ACCEPTANCE'}
    window = state.get('decision_window') or state
    first = datetime.strptime(window['first_full_day'], '%Y-%m-%d').date()
    required = [(first+timedelta(days=i)).isoformat() for i in range(window['required_days'])]
    missing, failed, replay, opportunities = [], [], {}, {}
    for day in required:
        review = state['days'].get(day)
        if not review or not review['valid']:
            missing.append(day); continue
        for name, check in review['checks'].items():
            if check['status'] == 'FAIL': failed.append({'day':day,'criterion':name})
            elif check['status'] == 'REPLAY_ONLY': replay.setdefault(day,[]).append(name)
            elif check['status'] == 'NO_OPPORTUNITY':
                opportunities.setdefault(day,{})[name] = check['natural_gap']
    recheck = {}
    if state.get('decision_window'):
        original, start, due, end = _decision_span(state)
        if start != original:
            dates = [(start + timedelta(days=i)).isoformat() for i in range((end-start).days)]
            seen = dates[:(due-start).days]
            recheck = {'after': (start-timedelta(days=1)).isoformat(), 'required_days': dates,
                       'reviewed_without_failure': seen, 'missing_or_invalid': dates[len(seen):],
                       'no_opportunity': {d: {k:v['natural_gap'] for k,v in state['days'][d]['checks'].items()
                                              if v['status'] == 'NO_OPPORTUNITY'} for d in seen}}
    open_defects=[i for i,item in enumerate(state.get('defects',[])) if item and not item.get('repair')]
    partial_repairs=[{'defect_index':i,'release':item['repair_progress']['release'],
                      'verified_at':item['repair_progress']['verified_at'],
                      'verified_scope':item['repair_progress']['verified_scope'],
                      'remaining_scope':item['repair_progress']['remaining_scope'],
                      'evidence_digests':[ref['digest'] for event in item['repair_progress']['history']
                                          for ref in event['evidence']]}
                     for i,item in enumerate(state.get('defects',[]))
                     if item and item.get('repair_progress')]
    return {'status': 'NEEDS_REPAIR' if failed or open_defects else 'FOLLOWING' if missing else 'NATURAL_WINDOW_REVIEWED',
            'scope': 'LOCAL_NATURAL_ACCEPTANCE',
            'decision_window': state.get('decision_window'), 'prior_first_full_day': state['first_full_day'],
            'required_days': required, 'missing_or_invalid': missing, 'failed': failed,
            **({'recheck': recheck} if recheck else {}),
            'replay_only': replay, 'no_opportunity': opportunities, 'release': state['release'],
            'open_defects':open_defects,'partial_repairs':partial_repairs,
            'method': state.get('method'),
            'overall_completion': 'This result covers local natural acceptance only. Source publication, node migration and cloud deployment have separate evidence and status.'}


def check_decision(db, portfolio, *, at, pressure=None):
    # Use the precise decisions cited by this portfolio, not later revisions.
    from . import trading_quality, trading_decisions
    if not portfolio.get('spot_discipline') or not portfolio.get('choice'):
        return ['MISSING_PORTFOLIO_CHOICE']
    objects = Entities(db)
    members = {name: trading_decisions._bound_record(objects, ref)['payload']
               for name, ref in portfolio.get('decisions', {}).items()}
    findings = trading_quality.issues(portfolio, members, at=at)
    if portfolio.get('decision_review') and portfolio.get('market'):
        original = trading_decisions._bound_record(objects, portfolio['market'])['payload']['result']
        market = {'valuation/' + name: item for name, item in original.get('valuations', {}).items()}
        for path, check in portfolio['decision_review'].items():
            for invalid in trading_quality.holding_conflicts(check, market):
                findings.append(path + ' ' + invalid + ' 只有参考价格或缺少持有证据，不能独立支持未决')
    (pressure if pressure is not None else findings).extend(trading_quality.pressure_issues(members))
    return findings


def missed_position_marks(db, result, snapshot, pin):
    """Inspect only claims that a holding had no valuation on its own frozen account."""
    from . import trading, trading_portfolio
    spot = result.get('spot_discipline') or {}
    candidates = {asset for row in spot.get('assessments', {}).values()
                  if row.get('decision') == 'UNRESOLVED' and
                  (row.get('exit_test') or {}).get('gap') == 'NO_VERIFIED_POSITION_MARK'
                  for asset in row.get('assets', ())}
    at = ((result.get('policy_status') or {}).get('policy_version') or {}).get('policy_cutoff')
    account = spot.get('snapshot')
    if (not candidates or not at or not account or account != snapshot.get('account_snapshot')
            or result.get('market') != snapshot.get('market_binding')):
        return []
    view = trading.portfolio_holdings(db, account, run={'ref': pin['run_id'], 'method_version': pin['commit'],
                                                        'known_at': at})
    return ['holding/' + asset + ' 原快照可核同量估值。交易费用和出售限制另核，不能判作无标价'
            for asset in sorted(candidates) if asset in view.get('holdings', {})
            and trading_portfolio.exit_mark(view, asset, at)]


def _btc_observations(db, run_ref, adopted, at):
    """Recover the same hourly observations, never a later review or an older carry-over."""
    from . import trading_theses
    objects = Entities(db)
    records = {}
    for subject in adopted.get('theses', {}):
        if not subject.upper().startswith('BTC'):
            continue
        check = objects.get('REVIEW', trading_theses.subject_id(subject) + '/hourly', as_of=at)
        if check and check['source_ref'] == run_ref and check['payload'].get('assessed_at') == at:
            records[subject] = check['payload']
    return records


def pipeline(db, *, run_ref, active_ref=None, inspection=None):
    """Read the last finished native run. Do not judge a new in-flight run as finished."""
    from . import trading, trading_delivery as delivery, trading_portfolio, trading_hedge
    from .entities import key
    errors = []

    def exact(binding):
        if not isinstance(binding, dict) or not binding.get('digest'):
            return False
        return bool(db.one('SELECT 1 FROM entity_versions WHERE entity_key=%s AND version=%s AND digest=%s',
                           (key(binding['kind'], binding['object_id']), binding['version'], binding['digest'])))

    pin = trading._registered_run(db, run_ref)
    active = trading._registered_run(db, active_ref) if active_ref else None
    if active and (active.get('status') != 'ACTIVE' or active.get('run_id') != active_ref):
        return {'errors': ['ACTIVE_PIN_CHANGED']}
    if pin.get('status') != 'FINISHED' or pin.get('run_id') != run_ref:
        return {'errors': ['COMPLETED_PIN_MISMATCH']}
    if (db.metadata('writer') or {}).get('owner') != 'DOCKER':
        errors.append('WRITER_IDENTITY_MISMATCH')
    if db.one("SELECT 1 FROM operations WHERE status<>'COMMITTED' LIMIT 1"):
        errors.append('UNSETTLED_OPERATION')
    snapshot = db.metadata(trading.material_key(run_ref)) or {}
    if not snapshot or snapshot.get('release') != pin.get('commit'):
        errors.append('RUN_SNAPSHOT_MISMATCH')
    market = snapshot.get('market_binding')
    review, spot_issues = snapshot.get('market_review') or {}, []
    values = None
    if not exact(market):
        errors.append('MARKET_BINDING_MISSING')
    else:
        adopted = db.value(market['digest'])['payload']['result']
        values = adopted.get('valuations') or {}
        if review.get('mode') == 'ADOPT' and review.get('assessed_at') and review.get('evidence'):
            checks = _btc_observations(db, run_ref, adopted, review['assessed_at'])
            spot_issues, _ = trading.spot_claim_check(db, snapshot, review['evidence'], adopted, review['assessed_at'],
                                                      thesis_reviews=checks)
            if spot_issues:
                errors.append('BTC_SPOT_WINDOW_MISMATCH')
    fund_issues, price_issues = [], []
    # The host status check has no inspection accumulator. It must check
    # the same frozen prices and holding sources even without a portfolio.
    if values:
        from .trading_valuation import fund_price_issue, reference_mark
        for row in values.values():
            assets = row.get('assets') or []
            if len(assets) != 1:
                continue
            observation = (row.get('holding_case') or {}).get('observation')
            history = (snapshot.get('fund_histories') or {}).get(assets[0])
            if history and row.get('reference') and not row.get('reference_mark'):
                mark = reference_mark(db, row, pin['finished_at'])
                if mark and mark['kind'] == 'FUND_REGULAR':
                    price_issues.append(assets[0])
            if fund_price_issue(db, assets[0], observation, history):
                fund_issues.append(assets[0])
        if price_issues:
            errors.append('FUND_REFERENCE_NOT_APPLIED')
        if fund_issues:
            errors.append('FUND_HOLDING_SOURCE_MISMATCH')
    if not exact(snapshot.get('account_snapshot')):
        errors.append('ACCOUNT_BINDING_MISSING')
    portfolio = db.one('SELECT version,method_version,digest FROM entity_versions WHERE entity_key=%s AND source_ref=%s '
                       'ORDER BY version DESC LIMIT 1', (key('PLAN', trading_portfolio.OBJECT_ID), run_ref))
    decision_issues, alternative_issues, issuer_issues, pressure_issues = [], [], [], []
    bound_portfolio = {}
    if not portfolio:
        errors.append('PORTFOLIO_MISSING')
    else:
        result = db.value(portfolio['digest'])['payload']
        if (result.get('market') != market or portfolio['method_version'] != pin['commit']
                or not result.get('decisions') or not all(exact(ref) for ref in result['decisions'].values())):
            errors.append('PORTFOLIO_BINDING_MISMATCH')
        else:
            if inspection is not None:
                inspection.update(_decision_follow_up(result))
            decision_issues = check_decision(db, result, at=pin['finished_at'], pressure=pressure_issues)
            decision_issues.extend(missed_position_marks(db, result, snapshot, pin))
            if pressure_issues:
                errors.append('STRESS_RULE_WITHOUT_BASIS')
            if decision_issues:
                errors.append('DECISION_REVIEW_FAILED')
            alternative_issues = trading_portfolio.alternative_issues(result.get('member_reviews', {}), result['decisions'])
            if alternative_issues:
                errors.append('ALTERNATIVE_REVIEW_FAILED')
            bound_portfolio = result
    # The public evidence can contradict itself even if all decisions ranked,
    # or if the personal assessment did not commit. Only check personal
    # citations against a portfolio that actually binds this market.
    if values:
        from .trading_quality import issuer_evidence_issues
        issuer_issues = issuer_evidence_issues(bound_portfolio, values, pin['finished_at'])
        if issuer_issues:
            errors.append('ISSUER_EVIDENCE_MISMATCH')
    hedge_issues = sorted({issue for _, _, _, issue in trading_hedge.review_conflicts(db, run_ref)})
    if hedge_issues:
        errors.append('HEDGE_REVIEW_WINDOW_MISMATCH')
    target = trading.destination(db)
    feedback = snapshot.get('feedback_assessment') or {}
    outcome = feedback.get('outcome')
    if outcome not in ('SILENT', 'REPORT_REQUIRED', 'EVIDENCE_LIMITED'):
        errors.append('FEEDBACK_ASSESSMENT_MISSING')
    refs = snapshot.get('confirmed_reports', [])
    receipt = delivery.confirmed_links(db, refs, run_ref, target)
    if (pin.get('receipt_links_status') != 'READ' or receipt['unlinked_report_ids']
            or pin.get('unlinked_report_ids') or receipt['receipt_links'] != pin.get('receipt_links')):
        errors.append('DELIVERY_RECEIPT_MISMATCH')
    if outcome == 'REPORT_REQUIRED' and feedback.get('report_id') not in {r['report_id'] for r in receipt['receipt_links']}:
        errors.append('REPORT_NOT_CONFIRMED')
    copy_issues, scenario_issues = [], []
    if inspection is not None:
        # The current native inspection owns newly published text. Do not
        # reopen a past delivery during status queries or receipt recovery.
        from .trading_report import allocation_repetitions, monthly_scope_issues
        for link in receipt['receipt_links']:
            if link.get('channel') == 'PRIVATE_PAGE':
                published = Entities(db).get('DELIVERY', link['report_id'])['payload']
                if published.get('run_ref') == run_ref and published.get('document'):
                    # Only the members frozen into this exact published text.
                    # A later plan can have different payoffs for the same amount.
                    members = [db.value(row['digest'])['payload'] for row in published.get('decisions', ())
                               if row.get('kind') == 'PLAN' and row.get('object_id') != trading_portfolio.OBJECT_ID]
                    copy_issues.extend(allocation_repetitions(published['document'], members=members))
                    scope = monthly_scope_issues(published['document'], members)
                    scenario_issues.extend('allocation.' + k + ' ' + reason for k, reason in scope.items())
        if scenario_issues:
            errors.append('REPORT_SCENARIO_SCOPE_MISMATCH')
        if copy_issues:
            errors.append('REPORT_COPY_REPEATED')
    page_notices = [delivery.publication.notification(db, item['report_id']) for item in receipt['receipt_links']
                    if item.get('channel') == 'PRIVATE_PAGE']
    if any(not row or row.get('state') != 'VISIBLE' for row in page_notices) or any(
            n['state'] == 'BLOCKED' or n.get('run_ref') and n['run_ref'] not in (run_ref, active_ref)
            for n in delivery.publication.pending(db, target)):
        errors.append('NOTIFICATION_UNCONFIRMED')
    withdrawals = []
    for pointer in snapshot.get('withdrawn_updates', []):
        try:
            receipt_check = delivery.withdrawal_receipt(db, pointer, target, pin)
        except (Conflict, FileNotFoundError, KeyError, TypeError, ValueError):
            receipt_check = {'status': 'CHECK_ORIGINAL'}
            if 'WITHDRAWAL_RECEIPT_MISMATCH' not in errors:
                errors.append('WITHDRAWAL_RECEIPT_MISMATCH')
        withdrawals.append({'obligation_id': pointer.get('obligation_id') if isinstance(pointer, dict) else None,
                            **receipt_check})
    context = delivery.context(db, destination=target)
    block = context.get('dispatch_blocked')
    if block:
        errors.append('REPORT_DESTINATION_FULL')
    if context['archived_attempts'] or any((not block or item.get('report_id') != block['report_id'])
            and (not active_ref or item.get('run_ref') != active_ref or item.get('status') == 'UNKNOWN')
            for item in context['reconcile']):
        errors.append('DELIVERY_RECONCILIATION_REQUIRED')
    if any(not active_ref or item.get('run_ref') != active_ref for item in context['pending']):
        errors.append('UNFINISHED_REPORT')
    # Only outstanding work already due by the previous run's completion
    # can be attributed to that execution. New work belongs to the next one.
    if any(item.get('status') == 'OPEN' and (not item.get('due_at') or
           millis(item['due_at']) <= millis(pin['finished_at'])) and
           (not item.get('created_at') or millis(item['created_at']) <= millis(pin['finished_at']))
           for item in context['obligations']):
        errors.append('FEEDBACK_OVERDUE')
    if delivery.context(db, destination=target, at=pin['finished_at'])['daily_due']:
        errors.append('DAILY_REPORT_OVERDUE')
    if (db.metadata('maintenance.attempt') or {}).get('state') == 'FAILED':
        errors.append('MAINTENANCE_FAILED')
    return {'errors': errors, 'outcome': outcome, 'confirmed': len(receipt['receipt_links']),
            **({'withdrawals': withdrawals} if withdrawals else {}),
            'published': len(page_notices), 'visible_notices': sum(1 for row in page_notices if (row or {}).get('state') == 'VISIBLE'),
            'notice_states': [(row or {}).get('state', 'NO_RECEIPT') for row in page_notices],
            **({'copy_issues': copy_issues} if copy_issues else {}),
            **({'scenario_issues': scenario_issues} if scenario_issues else {}),
            **({'decision_issues': decision_issues} if decision_issues else {}),
            **({'alternative_issues': alternative_issues} if alternative_issues else {}),
            **({'issuer_issues': issuer_issues} if issuer_issues else {}),
            **({'pressure_issues': pressure_issues} if pressure_issues else {}),
            **({'spot_issues': spot_issues} if spot_issues else {}),
            **({'fund_issues': fund_issues} if fund_issues else {}),
            **({'price_issues': price_issues} if price_issues else {}),
            **({'hedge_issues': hedge_issues} if hedge_issues else {}),
            'run_ref': run_ref, 'release': pin['commit']}
