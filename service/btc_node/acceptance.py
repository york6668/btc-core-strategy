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
    'report', 'begin_delivery', 'record_delivery')}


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


def observe_maintenance(db, attempt, capacity):
    """Keep the measured result with the original acceptance day, even after midnight."""
    state = db.metadata('acceptance') or {}
    if state.get('method') != METHOD or 'maintenance' not in state:
        return
    day = attempt['day']
    offset = (datetime.fromisoformat(day) - datetime.fromisoformat(state['first_full_day'])).days
    if not 0 <= offset < state['required_days']:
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
    first = datetime.fromisoformat(state['first_full_day']).date()
    run = params['run_ref']
    from .trading import _registered_run
    pin = _registered_run(db, run)
    source = Path(db.settings['host_node_config'])
    trigger = _trigger_ms(pin, run, json.loads(source.read_bytes()).get('automation_id'))
    if trigger is None or trigger > at:
        return
    day = datetime.fromtimestamp(trigger / 1000, JST).date()
    start_offset = -1 if 'maintenance' in state else 0
    if not start_offset <= (day - first).days < state['required_days']:
        return
    stages = state['runs'].setdefault(day.isoformat(), {}).setdefault(run, {})
    # The binding authenticates the pair without retaining the raw operation
    # or making a second archive of account, request or response contents.
    phase = method.split('.')[1]
    step = {'at_ms': at, 'proof': identity(method, run, request_digest, result_digest),
            'count': stages.get(phase, {}).get('count', 0) + 1}
    if phase == 'portfolio_decision':
        from .trading_decisions import binding
        choice = (result.get('payload') or {}).get('choice') or {}
        if 'response_needed' in choice:
            step['response_needed'] = choice['response_needed']
            step['response_source'] = identity(binding(result), choice['response_needed'], choice['risk'])
    elif phase == 'assess_feedback':
        # A correction or allocation comparison can override requested silence.
        step['outcome'] = result.get('outcome')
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
                    from .trading_delivery import MATCHED_DISPLAYS
                    confirmed = (db.metadata(material_key(run)) or {}).get('confirmed_reports', ())
                    if {'report_id': report_id, 'attempt_id': attempt} in confirmed:
                        entry['link'] = identity(result['receipt_link'])
                        completed = receipt.get('assistant', {}).get('completed_at')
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
                            visible = receipt.get('assistant', {}).get('body', '')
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


def window(db, *, day):
    from .trading import _registered_run
    date = datetime.strptime(day, '%Y-%m-%d').date()
    begin = datetime.combine(date, time(), JST)
    end = begin + timedelta(days=1)
    if end > utc():
        raise ValueError('acceptance reads a complete Japanese calendar day')
    state = db.metadata('acceptance') or {}
    offset = (date - datetime.fromisoformat(state['first_full_day']).date()).days if state else -1
    if state.get('method') != METHOD or not 0 <= offset < state['required_days']:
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
        outcome = stages.get('assess_feedback', {}).get('outcome')
        if outcome not in ('SILENT', 'REPORT_REQUIRED', 'EVIDENCE_LIMITED'):
            reasons.append('FEEDBACK_ASSESSMENT_MISSING')
        reasons.extend(_receipt_gaps(ref, pin, stages))
        runs.append({'run_ref': ref, 'release': pin.get('commit'), 'natural': natural and complete,
                     'registered_ms': trigger, 'finished_at': pin.get('finished_at'), 'gaps': reasons, 'stages': stages})
    maintenance = state.get('maintenance', {}).get(day)
    measured = (maintenance or {}).get('capacity')
    # Trigger date and actual receipt date can differ at midnight.
    complete = sorted({entry['link'] for batch in state['runs'].values() for phases in batch.values()
                       for entry in phases.get('record_delivery', {}).get('reports', {}).values()
                       if entry.get('complete_day') == day and entry.get('link')})
    return {'day': day, 'timezone': 'Asia/Tokyo', 'start': stamp(begin), 'end_exclusive': stamp(end),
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


def record(db, *, day, checks):
    state = db.metadata('acceptance')
    if not state: raise Conflict('acceptance has not started')
    snapshot = window(db, day=day)
    if day < state['first_full_day']:
        raise ValueError('partial cutover day is not a full observation day')
    if set(checks) != set(CRITERIA):
        raise ValueError('every planned acceptance criterion needs an explicit result')
    reviewed = {}
    for name, check in checks.items():
        if check.get('status') not in {'PASS', 'FAIL', 'REPLAY_ONLY'}:
            raise ValueError('explicit pass, failure, or replay-only coverage required')
        for field in ('actual_input', 'state_change', 'consumer_result'):
            if not isinstance(check.get(field), str) or not check[field].strip():
                raise ValueError('acceptance must explain actual input, state change and consumed result')
        reviewed[name] = {**check, 'evidence': evidence(db, check['evidence'])}
        if check['status'] == 'REPLAY_ONLY' and not check.get('natural_gap'):
            raise ValueError('replay-only acceptance must name missing natural coverage')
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
            set(row['gaps']) - {'UNVERIFIED_RECEIPTS', 'REPORT_NOT_CONFIRMED'} for row in runs)):
        raise Conflict('verify every observed run for this full natural day, including partial runs')
    if reviewed['report_delivery']['status'] == 'PASS' and (not runs or not snapshot['complete_receipts'] or any(
            {'UNVERIFIED_RECEIPTS', 'REPORT_NOT_CONFIRMED', 'FEEDBACK_ASSESSMENT_MISSING'}.intersection(row['gaps'])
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
    state['days'][day] = {'reviewed_at': stamp(), 'checks': reviewed,
                          'snapshot_digest': db.put_blob(encode(snapshot)), 'valid': True}
    db.metadata('acceptance', state, write=True)
    return status(db)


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
    first = datetime.strptime(state['first_full_day'], '%Y-%m-%d').date()
    required = [(first+timedelta(days=i)).isoformat() for i in range(state['required_days'])]
    missing, failed, replay = [], [], {}
    for day in required:
        review = state['days'].get(day)
        if not review or not review['valid']:
            missing.append(day); continue
        for name, check in review['checks'].items():
            if check['status'] == 'FAIL': failed.append({'day':day,'criterion':name})
            elif check['status'] == 'REPLAY_ONLY': replay.setdefault(day,[]).append(name)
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
            'required_days': required, 'missing_or_invalid': missing, 'failed': failed,
            'replay_only': replay, 'release': state['release'],
            'open_defects':open_defects,'partial_repairs':partial_repairs,
            'method': state.get('method'),
            'overall_completion': 'This result covers local natural acceptance only. Source publication, node migration and cloud deployment have separate evidence and status.'}


def pipeline(db, *, run_ref, active_ref=None):
    """Read the last finished native run. Do not judge a new in-flight run as finished."""
    from . import trading, trading_delivery as delivery, trading_portfolio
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
    if not exact(market):
        errors.append('MARKET_BINDING_MISSING')
    if not exact(snapshot.get('account_snapshot')):
        errors.append('ACCOUNT_BINDING_MISSING')
    portfolio = db.one('SELECT version,method_version,digest FROM entity_versions WHERE entity_key=%s AND source_ref=%s '
                       'ORDER BY version DESC LIMIT 1', (key('PLAN', trading_portfolio.OBJECT_ID), run_ref))
    if not portfolio:
        errors.append('PORTFOLIO_MISSING')
    else:
        result = db.value(portfolio['digest'])['payload']
        if (result.get('market') != market or portfolio['method_version'] != pin['commit']
                or not result.get('decisions') or not all(exact(ref) for ref in result['decisions'].values())):
            errors.append('PORTFOLIO_BINDING_MISMATCH')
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
            'run_ref': run_ref, 'release': pin['commit']}
