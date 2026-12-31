"""Select adopted sources for each part of the investment report."""
from __future__ import annotations

from .codec import Conflict, millis
from .trading_decisions import allocation_decision_text, binding, investment_text, position_choice, product_valuations, reader_risks
from .trading_policy import POSITION_SUBJECT


MODULE_SOURCES = {
    'market': ['public.conclusion', 'public.assessments', 'public.valuations'],
    'outlook': {'primary': 'public.primary', 'alternative': 'public.alternatives'},
    'opportunities': {'comparison': ['public.value', 'public.valuations']},
    'allocation': ['allocation.conclusion', 'allocation.members', 'allocation.spot_discipline'],
    'crosschecks': {'evidence': 'public.crosscheck'},
    'risks': {'conditions': 'public.invalidation'},
}


def _cash_components(terms):
    return {name: {key: member.get(key) for key in ('currency', 'budget', 'amount', 'month', 'unavailable')}
            for name, member in terms.items() if member.get('kind') == 'MONTHLY'}


def _generated(paragraphs, *, spot):
    """These slots are composed directly from adopted terms, never free text."""
    fields = {key: 'members.' + key + '.decision_paragraph' for key in paragraphs}
    fields['cash'] = 'monthly budgets, adopted amounts and coverage'
    if spot:
        fields['spot'] = 'spot_discipline.reason and assessments[].report_impact'
    return fields


def allocation_changes(base, edits, terms, basis, records, portfolio, *, correction, assessed_at):
    """Apply edits to confirmed allocation text only where its own sources or scope warrant them."""
    from .trading_report import cash_summary, edit_item
    prior_edits, edits = edits, dict(edits)
    output = {}
    prior_copy = (base or {}).get('modules', {}).get('allocation', {})
    for subject, record in records.items():
        paragraph = allocation_decision_text(record['payload'], base=base)
        if paragraph is not None:
            if subject in edits or prior_copy.get(subject) != paragraph:
                output[subject] = paragraph
            edits.pop(subject, None)
    if portfolio is not None:
        generated = _generated(output, spot=bool(portfolio['payload'].get('spot_discipline')))
        cash = cash_summary(terms['cash'], allocation=terms)
        partial = any(v.get('unavailable') and v.get('kind') in (None, 'MONTHLY') for k, v in terms.items() if k != 'cash')
        if partial:
            cash = cash + ' 上述金额仅涵盖已核月度组，全部预算余量待核。' if cash else '本期月度预算余量待核。'
        output['cash'] = cash or '本期没有适用的月度预算。'
        edits.pop('cash', None)
        overridden = [key + ' from ' + field for key, field in generated.items()
                      if key in prior_edits and (key not in output or prior_edits[key] != output[key])]
        if overridden:
            raise Conflict('these allocation changes would be discarded. Use the adopted text and omit edits for '
                           + ', '.join(overridden))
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
    return [_fields(item, ('id', 'review_of', 'market_condition', 'criterion', 'review_at', 'observation_end', 'close_at'))
            for item in result['conditions']]


READBACK_FIELDS = ('completed_at', 'receipt_checked_at', 'last_unconfirmed_at', 'full_readback_at')


def previous_display(base):
    if not base:
        return None
    from .trading_report import displayed_modules, portfolio_lead
    presentation = base.get('presentation', {})
    display = {'modules': displayed_modules(base), 'lead': presentation.get('lead'),
               **_fields(base, ('judgement_times', 'assessed_at', *READBACK_FIELDS))}
    if presentation.get('additional_lead'):
        display['additional_lead'] = presentation['additional_lead']
    if base.get('portfolio_conclusion', {}).get('placement') == 'lead':
        display['portfolio_conclusion'] = portfolio_lead(base['portfolio_conclusion'])
    if base.get('change_summary'):
        display['change_summary'] = base['change_summary']
    elif base.get('change_leads'):
        display['change_leads'] = base['change_leads']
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
        valuations = {name: _fields(terms, ('assets', 'assessment', 'value_zone', 'thesis_keys'))
                      for name, terms in valuations.items()}
    else:
        public['conditions'] = _conditions(result)
    if 'findings' in result:
        from .trading_public_report import adopted_sections
        sections = adopted_sections(result)
        findings = result['findings']
        public.update(findings={**findings, 'risks': reader_risks(findings['risks'])}, assessments=sections['market'],
                      primary=sections['outlook']['primary'])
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
    view = _fields(shown, ('report_id', *READBACK_FIELDS, 'decision', 'position_line', 'position_pending_review',
                           'hedge_readback'))
    if not prior or binding(prior) != ref:
        return view
    choice = trading_portfolio._choice(prior)
    view.update(action=position_action(prior), value_zone=choice.get('value_zone'))
    if 'cover_timing' in choice:
        view['cover_timing'] = choice['cover_timing']
    return view


def position_explanation(record, previous, edit=None, *, material_quotes=()):
    """Report the selected price judgement; compare directions only against an actual display."""
    from .trading_delivery import position_action, position_transition, states_flat_action
    ref = binding(record)
    previous_id = previous and previous['report_id']
    if edit is not None:
        required = {'decision', 'previous_report_id'}
        if not isinstance(edit, dict) or not required <= edit.keys() <= required | {'reason', 'comparison'}:
            raise ValueError('identify the adopted short judgement and its previous display')
        if edit['decision'] != ref or edit['previous_report_id'] != previous_id:
            raise Conflict('review the current position decision and its last confirmed display')
    payload = record['payload']
    choice = position_choice(payload['result'])
    reason = choice['reason']
    if payload['result'].get('conditional_actions') and 'research_price' in choice.get('unit_assessment', {}):
        reason = ' '.join(dict.fromkeys([reason, payload['result']['reason'], choice['unit_assessment']['reassess_when']]))
    selected = choice.get('direction_comparison', {}).get('KEEP')
    reassess = choice.get('unit_assessment', {}).get('reassess_when')
    if payload['policy'].get('position_status') == 'ABSENT' and choice.get('decision') == 'KEEP' and selected and reassess:
        from .trading_report import exact_passage, sentences
        focus = choice.get('report_focus')
        if focus:
            selected, reassess = focus['reason'], focus['reassess_when']
        else:
            # Earlier decisions may already isolate the investment trigger in their signed risk.
            if exact_passage(reassess, choice.get('risk')):
                reassess = choice['risk']
            if exact_passage(selected, reason):
                selected = reason
        parts = list(dict.fromkeys((selected, reassess)))
        sources = [reason, choice.get('risk', ''), choice.get('opportunity_cost', ''),
                   choice['unit_assessment']['reassess_when'], *choice['direction_comparison'].values()]
        for quote in material_quotes:
            if any(quote in part for part in parts):
                continue
            for source in sources:
                if quote in source:
                    # Preserve the author's context when the changed economics determine the decision.
                    passage = next((sentence for sentence in sentences(source) if quote in sentence), source)
                    parts.append(passage)
                    break
        reason = ' '.join(parts)
    summary = {'decision': ref, 'market': payload['market'], 'reason': reason}
    if reassess:
        if reassess not in reason:
            summary['reason'] = reason + ' ' + reassess
        summary['authored_reassessment'] = True
    if states_flat_action(record, summary['reason']):
        summary['action_in_reason'] = True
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


def add_spot_decision(portfolio, public_sections, order, terms, allocation):
    """Show the adopted holding action and the reasons specific to the existing portfolio."""
    from .trading_portfolio import spot_action
    from .trading_report import sentences
    spot = (portfolio or {}).get('payload', {}).get('spot_discipline')
    if not spot:
        return
    order.insert(order.index(POSITION_SUBJECT) if POSITION_SUBJECT in order else len(order), 'spot')
    terms['spot'] = {'kind': 'SPOT', **_fields(spot, (
        'decision', 'reductions', 'unresolved_assets', 'assessments', 'sale_terms',
        'release_preferences', 'unit_preferences', 'also_holding'))}
    action = spot_action(spot)
    reason = spot['reason']
    public = {line for section in ('market', 'crosschecks')
              for text in public_sections.get(section, {}).values() for line in sentences(text)}
    duplicates = public | {action}
    if spot['decision'] == 'HOLD':
        duplicates.update(('持有现有现货。', '继续持有现货。'))
    original = sentences(reason)
    if any(line in duplicates for line in original):
        reason = ' '.join(line for line in original if line not in duplicates)
    allocation['spot'] = (action + ' ' + reason).rstrip()
    impacts = list(dict.fromkeys(r['report_impact'] for r in spot.get('assessments', {}).values() if r.get('report_impact')))
    if impacts:
        allocation['spot'] += ' ' + ' '.join(impacts)


def intraday_presentation(db, document, base, notices, market, other_subjects, *, reason=None):
    """Carry the actual displayed choices forward and feature the decisions affected by this update."""
    from .trading_report import intraday_leads, lead_excerpts, sentences
    document['change_leads'] = intraday_leads(document, notices)
    if reason and any(n['change']['impact'] != 'PLAN_READY' for n in notices):
        document['change_summary'] = reason
    affected = {n['change']['path'] for n in notices}
    pending = set(document['pending_review']) | {'allocation.' + subject for subject in other_subjects}
    modules = document['modules']
    terms = document['allocation_terms']
    previous_terms = base.get('allocation_terms', {})
    # A constant budget can hide a different trade-off. A ranked contribution needs
    # its adopted rationale, limitations and reversal conditions even in an update.
    steady_monthly = {s for s, current in terms.items() if current.get('kind') == 'MONTHLY' and
                      current.get('runner_up_amount') is None and
                      current.get('decision') == 'CONTINUE' and current.get('planned_date') and
                      current.get('amount') == current.get('budget') and
                      all(previous_terms.get(s, {}).get(k) == current.get(k)
                          for k in ('decision', 'amount', 'planned_date', 'currency'))}
    leads = lead_excerpts(document.get('presentation', {}))
    kept = []
    for lead in leads:
        path = lead['path']
        subject = path.removeprefix('allocation.')
        if document.get('change_summary'):
            # The reviewed change leads this edition. Each supporting judgement stays with its decision.
            continue
        if (path not in affected | pending and subject in steady_monthly and
                sentences(modules['allocation'][subject])[:1] == [lead['quote']]):
            continue
        kept.append(lead)
    if kept != leads:
        document['presentation'] = {k: v for k, v in document.get('presentation', {}).items()
                                    if k not in ('lead', 'additional_lead')}
        if kept:
            document['presentation']['lead'] = kept[0]
            document['presentation']['additional_lead'] = kept[1:]
    protected = affected | pending | {lead['path'] for lead in kept}
    cuts = {}
    for subject, current in terms.items():
        path = 'allocation.' + subject
        if path in protected or current.get('unavailable'):
            continue
        if subject in steady_monthly:
            parts = sentences(modules['allocation'][subject])
            if len(parts) > 1:
                cuts[path] = parts[:1]
        if (current.get('kind') == 'SPOT' and current.get('decision') == 'HOLD'
                and previous_terms.get(subject, {}) == current
                and not any(r.get('report_impact') for r in current.get('assessments', {}).values())):
            cuts[path] = sentences(modules['allocation'][subject])[:1]
    findings = market['payload']['result'].get('findings', {})
    for item, finding in findings.get('markets', {}).items():
        path = 'market.' + item
        prior = base['modules'].get('market', {}).get(item, '')
        # An unchanged conclusion may conceal a different basis or risk.
        if path not in protected and modules['market'].get(item) == prior and finding['conclusion'] in prior:
            cuts[path] = [finding['conclusion']]
    changed_markets = {p.split('.', 1)[1] for p in affected if p.startswith('market.')}
    risks = reader_risks(findings.get('risks', []))
    if changed_markets and risks and 'risks.conditions' not in protected:
        sources = {'primary', *('assessment/' + k for k in changed_markets), *('valuation/' + k for k in changed_markets)}
        from .entities import Entities
        previous = base.get('public_market')
        former = Entities(db).get(previous['kind'], previous['object_id'], version=previous['version']) if previous else None
        prior_risks = base['modules'].get('risks', {}).get('conditions', '')
        if former and binding(former) == previous:
            prior_risks = former['payload']['result'].get('invalidation', prior_risks)
        selected = []
        author_selected = any('report' in risk for risk in risks)
        for risk in risks:
            passage = risk['condition'] + ' ' + risk['consequence']
            if risk['source'] in sources or passage not in prior_risks:
                selected.append(passage)
                if not author_selected:
                    sources.discard(risk['source'])
        if 0 < len(selected) < len(risks):
            cuts['risks.conditions'] = selected
    # The lead is the approved joint choice. A single basket cannot speak for the portfolio.
    if cuts:
        document['presentation'] = {**document.get('presentation', {}), 'shorten': cuts}


def _shared_limit(document, records, protected=()):
    """Merge identical complete constraints only on the very same dated account."""
    from .trading_report import _sentence_spans, displayed_modules, sentences
    terms = document['allocation_terms']
    monthly = {s for s, t in terms.items() if t.get('kind') == 'MONTHLY'}
    extra = [s for s, t in terms.items() if t.get('kind') == 'TOPUP']
    if len(monthly) < 2 or len(extra) != 1:
        return
    topup = extra[0]
    scope = monthly | {topup}
    order = [s for s in document['member_order'] if s in scope]
    dates = {terms[s].get('planned_date') for s in monthly}
    if (set(order) != scope or len(order) != len(scope) or not scope <= records.keys()
            or len(dates) != 1 or None in dates or any(terms[s].get('unavailable') for s in scope)):
        return
    basis = [(records[s]['payload'].get('account_basis') or {}).get('snapshot') for s in order]
    if not basis[0] or any(snapshot != basis[0] for snapshot in basis):
        return
    source = displayed_modules(document)['allocation']
    results = {s: records[s]['payload']['result'] for s in scope}
    groups = results[topup]['topup'].get('groups', {})
    if groups.keys() != monthly or any(not source.get(s) or results[s]['decision'] != terms[s].get('decision')
                                       for s in order):
        return
    # A similar sentence elsewhere (in a reason, price or amount) is not
    # sufficient. The adoption must explicitly give it the same function.
    shared = []
    for field, other in (('risk', 'material_risk'), ('gap', 'gap')):
        for sentence in sentences(results[topup].get(field) or ''):
            if (sentence.endswith(('。', '！', '？', '.')) and sentence not in shared
                    and all(sentence in sentences(results[s].get(other) or '') for s in monthly)
                    and all(sentence in sentences(source[s]) for s in scope)):
                shared.append(sentence)
    criteria = []
    for sentence in sentences(groups[next(iter(groups))].get('reconsider_when') or ''):
        if (sentence.endswith(('。', '！', '？', '.')) and sentence not in shared + criteria
                and all(sentence in sentences(g.get('reconsider_when') or '') for g in groups.values())
                and sentences(source[topup]).count(sentence) == len(groups)):
            criteria.append(sentence)
    # A constraint may also be common to just one basket's two
    # decisions. Require an exact, unique gap in both adopted plans
    # and in the two corresponding display fields. Never infer scope
    # from repeated wording alone.
    paired = {}
    for subject in monthly:
        group = groups[subject]
        monthly_result = results[subject]
        limits = list(sentences(monthly_result.get('gap') or ''))
        # The same product exit risk can be a monthly material risk
        # and a barrier to a separate additional purchase. Require both
        # explicit assessments and exactly the same basket and currency.
        risk = monthly_result.get('material_risk')
        exit_terms = (group.get('economics') or {}).get('access', {}).get('EXIT') or {}
        policy = records[subject]['payload']['policy']
        if (risk and monthly_result['decision'] == group['decision'] == 'UNRESOLVED'
                and exit_terms.get('status') in {'UNKNOWN', 'BLOCKED', 'PARTIAL'} and exit_terms.get('reason') == risk
                and policy.get('weights') and policy['weights'] == group.get('weights')
                and policy.get('currency') and policy['currency'] == group.get('currency')):
            limits.append(risk)
        for sentence in limits:
            if (sentence.endswith(('。', '！', '？', '.')) and sentence not in shared + criteria
                    and sentence in sentences(groups[subject].get('gap') or '')
                    and sentences(source[topup]).count(sentence) == 1
                    and sentences(source[subject]).count(sentence) == 1
                    and all(sentence not in source[s] and sentence not in (groups[s].get('gap') or '')
                            for s in monthly - {subject})):
                paired[sentence] = subject
    # Only identical choices for the same contribution date can share
    # their opportunity cost. Preserve separate risks, amounts and triggers.
    common_cost = []
    scheduled = [s for s in order if s in monthly]
    if len({results[s]['decision'] for s in scheduled}) == 1:
        for sentence in sentences(results[scheduled[0]].get('opportunity_cost') or ''):
            if (sentence.endswith(('。', '！', '？', '.')) and sentence not in shared + criteria + common_cost
                    and sentence not in paired and sentence not in source[topup]
                    and all(sentences(results[s].get('opportunity_cost') or '').count(sentence) == 1
                            and sentences(source[s]).count(sentence) == 1 for s in scheduled)
                    and not any(path in {'allocation.' + s for s in scheduled} and sentence in quote
                                for path, quote in protected)):
                common_cost.append(sentence)
    # A funding constraint can apply to all scheduled contributions even
    # when the separate extra tranche has a different economic rationale.
    common_funding, common_funding_risk = [], []
    if all(results[s]['decision'] == 'UNRESOLVED' and
           (results[s].get('account_constraint') or {}).get('kind') == 'FUNDING_GAP' for s in scheduled):
        # Rendering separates sentences with whitespace. Match the entire
        # adopted funding risk, never just a common fragment of distinct risks.
        risks = [results[s].get('material_risk') or '' for s in scheduled]
        lines = sentences(risks[0])
        if (lines and len(set(lines)) == len(lines)
                and all(results[s]['account_constraint'].get('reason') == risks[0] == results[s].get('material_risk')
                        for s in scheduled)
                and all(line.endswith(('。', '！', '？', '.')) and line not in paired
                        and line not in shared + criteria + common_cost and line not in source[topup]
                        and all(sentences(source[s]).count(line) == 1 for s in scheduled)
                        and not any(path in {'allocation.' + s for s in scheduled} and line in quote
                                    for path, quote in protected)
                        for line in lines)):
            common_funding_risk = lines
        for field in ('amount_reason', 'gap'):
            for line in sentences(results[scheduled[0]].get(field) or ''):
                if (not line.endswith(('。', '！', '？', '.')) or line in paired
                        or line in shared + criteria + common_cost + common_funding + common_funding_risk
                        or line in source[topup]):
                    continue
                if (not all(line in sentences(results[s].get(field) or '') and sentences(source[s]).count(line) == 1
                            and (field != 'gap' or line in sentences(results[s]['account_constraint']['reason']))
                            for s in scheduled)
                        or any(path in {'allocation.' + s for s in scheduled} and line in quote
                               for path, quote in protected)):
                    continue
                # Clarity about the risk itself must survive consolidation.
                # A shared funding gap is a joint risk only if every basket
                # independently adopted it as its entire risk statement.
                if field == 'gap' and all(risk == line for risk in risks):
                    common_funding_risk.append(line)
                elif not any(line in sentences(risk) for risk in risks):
                    common_funding.append(line)
    if not any((shared, criteria, paired, common_cost, common_funding, common_funding_risk)):
        return
    # A protected change/lead stays at its original path. If the
    # supplement owns it, reference that item from this basket only.
    at_topup = {line for line in paired if any(path == 'allocation.' + topup and line in quote
                                               for path, quote in protected)}
    cuts = {}
    for s in order:
        text = source[s]
        required = [*terms[s].get('required_details', ()), *terms[s].get('required_clauses', ())]
        removed = shared + (criteria + list(paired.keys() - at_topup) if s == topup else
                            common_cost + common_funding + common_funding_risk)
        for left, right in reversed(list(_sentence_spans(text))):
            if text[left:right] in removed:
                text = text[:left] + text[right:]
            elif paired.get(text[left:right]) == s:
                if text[left:right] in at_topup:
                    text = text[:left] + '同组额外补仓列明的限制也适用于本次定投。' + text[right:]
                elif not any(path == 'allocation.' + s and text[left:right] in quote for path, quote in protected):
                    text = text[:left] + '本组定投与额外补仓的共同限制　' + text[left:]
        text = text.strip()
        if not text:
            return
        cuts['allocation.' + s] = [text]
        if s == topup and criteria:
            cuts['allocation.' + s].append('各组额外补仓的共同复评条件　' + ''.join(criteria))
        if any(p and p not in '\n\n'.join(cuts['allocation.' + s]) for p in required):
            return
    if common_cost:
        cuts['allocation.' + scheduled[0]].insert(0, '各组定投的共同机会成本　' + ''.join(common_cost))
    if common_funding_risk:
        cuts['allocation.' + scheduled[0]].insert(0, '各组定投金额待定的共同资金风险　' + ''.join(common_funding_risk))
    if common_funding:
        cuts['allocation.' + scheduled[0]].insert(0, '各组定投金额待定的共同原因　' + ''.join(common_funding))
    if shared:
        cuts['allocation.' + order[0]].insert(0, '各组定投与额外补仓的共同限制　' + ''.join(shared))
    return cuts


def _can_consolidate(document):
    if document['limited'] or document.get('pending_review'):
        return False
    if document.get('purpose') == 'CORRECTION':
        return bool(document.get('corrects') and document.get('correction_reason'))
    return document.get('purpose') in ('DAILY', 'UPDATE') and not document.get('correction_reason')


def consolidate_observations(document, notices, coverage):
    """Deduplicate only whole, verbatim observations when freezing a new edition."""
    from .trading_report import (_sentence_spans, displayed_modules, lead_excerpts, passage_span,
                                 sentences, spot_lead_passages)
    if not _can_consolidate(document):
        return False
    modules = displayed_modules(document)
    presentation = document.get('presentation') or {}
    protected = [*lead_excerpts(presentation), *document.get('change_leads', [])]
    protected.extend({'path': n['change']['path'], 'quote': n['change']['after']} for n in notices
                     if n.get('change') and n['change'].get('impact') != 'PLAN_READY')
    excerpts = [v['excerpt'] for v in coverage.values() if isinstance(v, dict) and v.get('excerpt')]

    def safe(path, original, candidate):
        if not sentences(candidate) or any(x in original and x not in candidate for x in excerpts):
            return False
        return all(item['quote'] in candidate for item in protected if item['path'] == path)

    changes = {}
    # The same numerical result must not be deleted from two different
    # markets merely because they happen to share a number or a position.
    # Require an explicit instrument, or a complete shared observation pair.
    previous = set()
    for section in ('market', 'outlook', 'opportunities', 'crosschecks'):
        for item, original in modules[section].items():
            path = section + '.' + item
            units = list(_sentence_spans(original))
            lines = [original[a:b] for a, b in units]
            remove = set()
            for i, line in enumerate(lines):
                if line not in previous or section == 'market' or item == 'alternative':
                    continue
                labelled = any(symbol in line for symbol in ('BTC', 'SPX', 'NDX', '标普', '纳指'))
                if labelled and any(c.isdigit() for c in line):
                    remove.add(i)
                elif i + 1 < len(lines) and (line, lines[i+1]) in previous:
                    remove.update((i, i + 1))
            result = original
            for i in sorted(remove, reverse=True):
                a, b = units[i]
                result = result[:a] + result[b:]
            if remove and safe(path, original, result.strip()):
                changes[path] = [result.strip()]
            else:
                result = original
            kept = sentences(result)
            previous.update(kept)
            previous.update(zip(kept, kept[1:]))
    # Remove an adopted action or impact only as a whole. A protected
    # passage stays in the specific item, even if also shown in the lead.
    spot = modules['allocation'].get('spot', '')
    rest = spot
    for passage in spot_lead_passages(document):
        if span := passage_span(rest, passage):
            left, right = span
            reduced = ' '.join(x for x in (rest[:left].rstrip(), rest[right:].lstrip()) if x)
            if safe('allocation.spot', spot, reduced):
                rest = reduced
    if rest != spot:
        changes['allocation.spot'] = [rest]
    if not changes:
        return False
    document['presentation'] = {**presentation, 'deduplicated': {**presentation.get('deduplicated', {}), **changes}}
    return True


def consolidate_allocation(document, records, notices, coverage):
    """Preserve the full frozen copy, explicit excerpts and historical rendering."""
    from .trading_report import check_allocation_amounts, lead_excerpts
    if not _can_consolidate(document):
        return
    presentation = document.get('presentation', {})
    others = presentation.get('deduplicated', {})
    if (not isinstance(coverage, dict)
            or any(not isinstance(c, dict) or not isinstance(c.get('excerpt', ''), str) for c in coverage.values())):
        return
    protected = [(lead['path'], lead['quote']) for lead in
                 [*lead_excerpts(presentation), *document.get('change_leads', ())]]
    protected.extend((n['change']['path'], n['change']['after']) for n in notices
                     if n.get('change') and n['change']['impact'] != 'PLAN_READY')
    cuts = _shared_limit(document, records, protected)
    if not cuts:
        return
    for path, parts in cuts.items():
        subject = path.split('.', 1)[1]
        text = '\n\n'.join(parts)
        if any(p == path and quote not in text for p, quote in protected):
            return
        original = document['modules']['allocation'][subject]
        if any(c.get('excerpt') and c['excerpt'] in original and c['excerpt'] not in text for c in coverage.values()):
            return
        try:
            check_allocation_amounts(subject, text, document['allocation_terms'][subject],
                                     allocation=document['allocation_terms'])
        except Conflict:
            return
    document['presentation'] = {**presentation, 'deduplicated': {**others, **cuts}}
    return True


def writing_inputs(market, portfolio, records, position_line, previous_position=None, *, hedge=None, base=None):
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
            'display_reason': position_explanation(hedge, previous_position)['reason'],
            'account': payload.get('account_basis'), 'previous_display': previous_position,
            **_fields(payload['policy'], ('position_status', 'position_confirmation', 'last_verified_position',
                                          'position_coverage', 'futures_refresh', 'entry_reference')),
            **_fields(choice, ('decision', 'reason', 'gap', 'hedged_assets', 'exposure_basis', 'direction_comparison', 'report_focus',
                               'unit_assessment', 'conditional_actions', 'cover_timing', 'value_zone', 'valid_until'))}
    if portfolio is None or portfolio['payload']['market'] != public['decision']:
        allocation['status'] = 'NEEDS_ADOPTION'
        return inputs
    plan = portfolio['payload']
    allocation['portfolio'] = binding(portfolio)
    allocation['conclusion'] = plan.get('conclusion')
    allocation['choice'] = plan.get('choice')
    # The exact portfolio reference also addresses the full account statement and cash pool.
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
        if 'groups' in choice.get('topup', {}):
            member.update({key: choice['topup'][key] for key in ('groups', 'cash', 'combined', 'retained', 'retention_reason')})
            member.update(_fields(choice['topup'], ('decision_version', 'confirmed_amount', 'approved_groups', 'pending_groups', 'conditional_amounts', 'outstanding')))
            # Older decisions stored the observation time only in their pinned account basis.
            cash = member['cash']
            if 'eligible_as_of' not in cash and cash.get('eligible') is not None:
                pool = payload.get('account_basis', {}).get('planning_funds', {}).get('pool', {})
                if pool.get('eligible') == cash['eligible'] and pool.get('eligible_as_of'):
                    member['cash'] = {**cash, 'eligible_as_of': pool['eligible_as_of']}
        elif policy['kind'] == 'TOPUP':
            member.update(reserves=choice['topup']['reserves'], remaining=choice['topup']['remaining'])
        member.update(source=ref, conditions=_conditions(choice), market_refs=list(payload['market_inputs']))
        if payload.get('account_basis'):
            member['account_assessment'] = payload['account_basis']['assessment']
        if choice.get('unranked_comparison'):
            member['unranked_comparison'] = _fields(choice['unranked_comparison'], (
                'holding_period', 'horizon', 'switch_when', 'gap', 'partial_gap', 'branches', 'reference_scenarios',
                'current_spot', 'checkpoint'))
        comparison = choice.get('comparison_at_price') or {}
        if 'holding_period' in comparison:
            member['holding_period'] = comparison['holding_period']
        if 'holding_period' not in comparison or 'paths' in comparison:
            member.update(_fields(choice, ('opportunity_cost', 'comparisons', 'price_basis', 'supporting_price_bases',
                                           'comparison_at_price', 'amount_basis', 'month_close_reason', 'risk_acceptance')))
        paragraph = allocation_decision_text(payload, base=base)
        if paragraph is not None:
            member['decision_paragraph'] = paragraph
        previous = plan.get('member_reviews', {}).get(subject, {})
        if previous.get('input_review'):
            member['input_review'] = previous['input_review']
        if 'relation' in previous:
            member['previous_choice_review'] = _fields(previous, ('previous', 'relation', 'reason', 'alternative_changes'))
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
    allocation['generated'] = _generated((k for k, m in allocation['members'].items() if 'decision_paragraph' in m
                                          and k != POSITION_SUBJECT), spot=bool(plan.get('spot_discipline')))
    return inputs
