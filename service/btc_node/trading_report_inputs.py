"""Select adopted sources for each part of the investment report."""
from __future__ import annotations

from .codec import Conflict, millis
from .trading_decisions import allocation_decision_text, binding, investment_text, position_choice, product_valuations
from .trading_policy import POSITION_SUBJECT


MODULE_SOURCES = {
    'market': ['public.conclusion', 'public.assessments', 'public.valuations'],
    'outlook': {'primary': 'public.primary', 'alternative': 'public.alternatives'},
    'opportunities': {'comparison': ['public.value', 'public.valuations']},
    'allocation': ['allocation.conclusion', 'allocation.members', 'allocation.cash_sources',
                   'allocation.cash_pool', 'allocation.account_statement'],
    'crosschecks': {'evidence': 'public.crosscheck'},
    'risks': {'conditions': 'public.invalidation'},
}


def _cash_components(terms):
    return {name: {key: member.get(key) for key in ('currency', 'budget', 'amount', 'month', 'unavailable')}
            for name, member in terms.items() if member.get('kind') == 'MONTHLY'}


def allocation_changes(base, edits, terms, basis, records, portfolio, *, correction, assessed_at):
    """Apply edits to confirmed allocation text only where its own sources or scope warrant them."""
    from .trading_report import account_statement_text, cash_summary, edit_item
    edits = dict(edits)
    output = {}
    prior_copy = (base or {}).get('modules', {}).get('allocation', {})
    for subject, record in records.items():
        paragraph = allocation_decision_text(record['payload'])
        if paragraph is not None:
            if record['payload']['policy']['kind'] == 'TOPUP':
                from .trading_topup import reserve_text
                plan = record['payload']['result']['topup']
                if (base or {}).get('allocation_terms', {}).get(subject, {}).get('reserves') != plan['reserves']:
                    funds = record['payload'].get('account_basis', {}).get('planning_funds')
                    paragraph = reserve_text(plan, funds) + paragraph
            if subject in edits or prior_copy.get(subject) != paragraph:
                output[subject] = paragraph
            edits.pop(subject, None)
    if portfolio is not None:
        cash = cash_summary(terms['cash'])
        partial = any(v.get('unavailable') and v.get('kind') in (None, 'MONTHLY') for k, v in terms.items() if k != 'cash')
        if partial:
            cash = cash + ' 上述金额仅涵盖已核月度组，全部预算余量待核。' if cash else '本期月度预算余量待核。'
        plan = portfolio['payload']
        statement = account_statement_text(plan.get('account_statement'), plan.get('cash_pool'))
        output['cash'] = '\n'.join(filter(None, (cash or '本期没有适用的月度预算。', statement)))
        edits.pop('cash', None)
    if not base or not base['seeded']:
        return {**edits, **output}
    old_terms = base.get('allocation_terms', {})
    for subject, change in edits.items():
        prior = base['modules']['allocation'].get(subject)
        if prior is None or subject == POSITION_SUBJECT or change == prior:
            output[subject] = change
            continue
        path = 'allocation.' + subject
        if subject == 'cash':
            was, now = _cash_components(old_terms), _cash_components(terms)
            changed = old_terms.get('cash') != terms['cash'] or was != now
            replaced = was.keys() != now.keys() or old_terms.get('cash', {}).keys() != terms['cash'].keys()
            record = portfolio
        else:
            was, now = old_terms.get(subject, {}), terms.get(subject, {})
            changed = was != now or base.get('basis', {}).get(path) != basis.get(path)
            replaced = any(was.get(key) != now.get(key) for key in ('kind', 'decision', 'currency', 'unavailable'))
            record = records.get(subject) or portfolio
        # A bound local edit can also retire wording that no longer explains the choice.
        # Replacing the entire item still requires a change of scope or an actual item correction.
        whole = isinstance(change, dict) and 'replace_all' in change
        explanation = change if whole else (change.get('correction') if isinstance(change, dict) else None)
        explained = (isinstance(explanation, dict) and record is not None and explanation.get('source') == binding(record)
                     and isinstance(explanation.get('reason'), str) and bool(explanation['reason'].strip()))
        expiry = base.get('valid_until', {}).get(path)
        due = path in base.get('pending_review', {}) or (expiry and millis(expiry) <= millis(assessed_at))
        correcting_item = explained and (not whole or correction or due or path in base.get('_excerpted_items', ()))
        if not changed and not correcting_item:
            raise Conflict('retain the confirmed wording for unchanged allocation inputs: ' + subject)
        if whole and not (explained and (replaced or correcting_item)):
            raise Conflict('preserve the valid parts of the allocation item or bind its replacement to its decision: ' + subject)
        if correcting_item and not whole:
            change = {key: value for key, value in change.items() if key != 'correction'}
        output[subject] = edit_item(prior, change, allow_full=whole)
    return output


def _fields(source, names):
    return {name: source[name] for name in names if name in source}


def _conditions(result):
    return [_fields(item, ('id', 'review_of', 'market_condition', 'criterion', 'review_at', 'observation_end'))
            for item in result['conditions']]


def previous_display(base):
    if not base:
        return None
    from .trading_report import displayed_modules, portfolio_lead
    presentation = base.get('presentation', {})
    display = {'modules': displayed_modules(base), 'lead': presentation.get('lead')}
    if presentation.get('additional_lead'):
        display['additional_lead'] = presentation['additional_lead']
    if base.get('portfolio_conclusion', {}).get('placement') == 'lead':
        display['portfolio_conclusion'] = portfolio_lead(base['portfolio_conclusion'])
    if base.get('execution_updates'):
        display['execution_updates'] = base['execution_updates']
    return display


def public_inputs(market):
    if market['kind'] != 'DECISION' or market['scope'] != 'PUBLIC':
        raise Conflict('report writing needs the frozen public market judgement')
    result = market['payload']['result']
    public = _fields(result, ('conclusion', 'primary', 'alternatives', 'value', 'crosscheck', 'invalidation', 'assessments', 'valid_until', 'scenario_sources'))
    if result.get('rate_expectation'):
        public['rate_expectation'] = result['rate_expectation']
    if result.get('event_comparisons'):
        public['event_comparisons'] = result['event_comparisons']
    valuations = product_valuations(result)
    if 'invalidation' in result:
        from .trading_report import MARKET_LABELS
        public['assessments'] = _fields(result['assessments'], MARKET_LABELS)
        valuations = {name: _fields(terms, ('assets', 'assessment', 'value_zone')) for name, terms in valuations.items()}
    else:
        public['conditions'] = _conditions(result)
    if 'findings' in result:
        from .trading_public_report import adopted_sections
        sections = adopted_sections(result)
        public.update(findings=result['findings'], assessments=sections['market'], primary=sections['outlook']['primary'])
        public['alternatives'] = [investment_text(result, 'alternative/' + str(i)) for i in range(len(result['alternatives']))]
    public.update(decision=binding(market), known_ms=market['known_ms'], valuations=valuations,
                  theses=result.get('theses', {}), evidence=evidence_refs(market['dependencies']))
    return public


def evidence_refs(dependencies):
    return [_fields(ref, ('type', 'kind', 'object_id', 'version', 'digest', 'product',
                          'series', 'item_key', 'observation_key', 'sample')) for ref in dependencies]


def prior_position(db, destination, position, at):
    from .entities import Entities
    from . import trading_portfolio
    from .trading_delivery import position_action, previous_display
    shown = previous_display(db, destination=destination, decision_id=position['object_id'], at=at)
    if not shown:
        return None
    ref = shown['decision']
    objects = Entities(db)
    prior = objects.get(ref['kind'], ref['object_id'], version=ref['version'])
    view = _fields(shown, ('report_id', 'completed_at', 'decision', 'position_line', 'position_pending_review'))
    if not prior or binding(prior) != ref:
        return view
    choice = trading_portfolio._choice(prior)
    view.update(action=position_action(prior), value_zone=choice.get('value_zone'))
    if 'cover_timing' in choice:
        view['cover_timing'] = choice['cover_timing']
    return view


def position_explanation(record, previous, edit=None):
    """Report the selected price judgement; compare directions only against an actual display."""
    from .trading_delivery import position_action, position_transition
    ref = binding(record)
    previous_id = previous and previous['report_id']
    if edit is not None:
        required = {'decision', 'previous_report_id'}
        if not isinstance(edit, dict) or not required <= edit.keys() <= required | {'reason', 'comparison'}:
            raise ValueError('identify the adopted short judgement and its previous display')
        if edit['decision'] != ref or edit['previous_report_id'] != previous_id:
            raise Conflict('review the current position decision and its last confirmed display')
    payload = record['payload']
    summary = {'decision': ref, 'market': payload['market'], 'reason': position_choice(payload['result'])['reason']}
    change = position_transition(record, previous)
    if change:
        summary.update(transition=change, previous_report_id=previous_id)
    elif previous and not previous.get('position_pending_review') and position_action(record) in ('REDUCE', 'INCREASE'):
        zone = payload['result'].get('value_zone')
        current_zone = _fields(zone, ('lower', 'upper', 'quote_unit')) if zone else None
        timing = previous.get('cover_timing')
        if timing and payload['result'].get('cover_timing') and timing != payload['result']['cover_timing']:
            before = {'NOW': '现价先回补', 'AT_ZONE': '等首个回补价带', 'ON_SIGNAL': '等市场信号再复评'}[timing]
            summary.update(comparison='上次建议' + before + '。', previous_report_id=previous_id)
        elif previous.get('value_zone') != current_zone:
            summary.update(comparison='本轮重估了这一方向的适用价位。', previous_report_id=previous_id)
    return summary


def writing_inputs(market, portfolio, records, position_line, previous_position=None, *, hedge=None):
    """Project public analysis once and expose only choices adopted by the matching portfolio."""
    public = public_inputs(market)
    allocation = {'portfolio': None, 'members': {}, 'cash_sources': [], 'unavailable_members': []}
    sources = MODULE_SOURCES
    if 'invalidation' not in public:
        sources = {**sources, 'opportunities': {'comparison': ['public.value', 'public.valuations', 'public.assessments']},
                   'crosschecks': {'evidence': ['public.assessments', 'public.evidence']},
                   'risks': {'conditions': ['public.conditions', 'public.valid_until']}}
    inputs = {'public': public, 'module_sources': sources, 'allocation': allocation, 'hedge_advice': None}
    if hedge:
        payload = hedge['payload']
        choice = payload['result']
        inputs['hedge_advice'] = {
            'source': binding(hedge), 'market': payload['market'], 'direction': position_line,
            'account': payload.get('account_basis'), 'previous_display': previous_position,
            **_fields(payload['policy'], ('position_status', 'position_confirmation', 'entry_reference')),
            **_fields(choice, ('decision', 'reason', 'gap', 'hedged_assets', 'exposure_basis', 'direction_comparison',
                               'unit_assessment', 'cover_timing', 'value_zone', 'valid_until'))}
    if portfolio is None or portfolio['payload']['market'] != public['decision']:
        allocation['status'] = 'NEEDS_ADOPTION'
        return inputs
    plan = portfolio['payload']
    allocation['portfolio'] = binding(portfolio)
    allocation['conclusion'] = plan.get('conclusion')
    allocation.update(_fields(plan, ('cash_pool', 'account_statement')))
    if 'spot_discipline' in plan:
        allocation['spot_discipline'] = plan['spot_discipline']
    allocation['scenarios'] = _fields(plan, ('primary', 'alternatives'))
    allocation['interactions'] = plan.get('interactions', [])
    allocation['compensation'] = plan.get('compensation', {})
    allocation['ended_members'] = plan.get('policy_status', {}).get('ended', [])
    unavailable = set(plan.get('unavailable_members', {})) | (records.keys() - plan['decisions'].keys())
    for subject, ref in plan['decisions'].items():
        record = records.get(subject)
        if (not record or record['scope'] != 'PERSONAL' or binding(record) != ref
                or record['payload']['subject'] != subject):
            unavailable.add(subject)
            continue
        payload = record['payload']
        policy, choice = payload['policy'], payload['result']
        member = _fields(policy, ('kind', 'budget', 'currency'))
        if policy.get('weights'):
            member['planned_weights_pct'] = policy['weights']
        member.update(_fields(choice, ('decision', 'amount', 'month', 'reason', 'case_basis', 'risk', 'runner_up_amount',
                                       'gap', 'planned_date', 'defer_until', 'material_risk', 'value_zone', 'valid_until', 'plan_steps')))
        if policy['kind'] == 'TOPUP':
            member.update(reserves=choice['topup']['reserves'], remaining=choice['topup']['remaining'])
            if choice.get('size_review'):
                member['size_review']=choice['size_review']
        member.update(source=ref, conditions=_conditions(choice), market_refs=list(payload['market_inputs']))
        if payload.get('account_basis'):
            member['account_assessment'] = payload['account_basis']['assessment']
        comparison = choice.get('comparison_at_price') or {}
        if 'holding_period' in comparison:
            member['holding_period'] = comparison['holding_period']
        else:
            member.update(_fields(choice, ('opportunity_cost', 'comparisons', 'price_basis', 'supporting_price_bases',
                                           'comparison_at_price', 'amount_basis', 'month_close_reason')))
        paragraph = allocation_decision_text(payload)
        if paragraph is not None:
            member['decision_paragraph'] = paragraph
        previous = plan.get('member_reviews', {}).get(subject, {})
        if previous.get('input_review'):
            member['input_review'] = previous['input_review']
        if 'relation' in previous:
            member['previous_choice_review'] = _fields(previous, ('previous', 'relation', 'reason'))
        if subject == POSITION_SUBJECT:
            member.update(direction=position_line, decision_paragraph=position_choice(choice)['reason'],
                          previous_display=_fields(previous_position or {}, ('report_id', 'decision', 'action', 'value_zone', 'cover_timing')))
            member.update(_fields(choice, ('direction_comparison', 'unit_assessment', 'cover_timing')))
            member.update(_fields(policy, ('position_account', 'position_status', 'entry_reference', 'position_confirmation')))
        allocation['members'][subject] = member
        if policy['kind'] == 'MONTHLY':
            allocation['cash_sources'].append(subject)
    allocation['unavailable_members'] = sorted(unavailable)
    allocation['status'] = 'PARTIAL' if unavailable else 'ADOPTED'
    return inputs
