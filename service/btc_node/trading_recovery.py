"""Evidence-backed entry choices and successive recommendations for a whole basket."""
from decimal import Decimal

from . import trading_decisions as decisions, trading_entry
from .codec import Conflict, encode, fingerprint, millis
from .entities import Entities


def estimate_ranges(estimate):
    result = dict(estimate)
    ranges = estimate.get('ranges')
    if ranges is None:
        return result
    if not isinstance(ranges, dict) or not ranges or ranges.keys() - {'base', 'adverse', 'delayed'}:
        raise ValueError('valuation ranges cover base, adverse and optional delayed outcomes')
    result['ranges'] = {}
    for case, interval in ranges.items():
        if not isinstance(interval, dict) or set(interval) != {'low', 'high'}:
            raise ValueError('give both low and high values for each estimated range')
        low = decisions._decimal(interval['low'], 'supported value range lower bound')
        high = decisions._decimal(interval['high'], 'supported value range upper bound')
        if low > high:
            raise ValueError('order the supported value range')
        if case in estimate and Decimal(str(estimate[case])) != low:
            raise ValueError('use the range lower bound in the scalar compatibility field, or omit it')
        result[case] = decisions._amount_text(low)
        result['ranges'][case] = {'low': decisions._amount_text(low), 'high': decisions._amount_text(high)}
    return result


def return_ranges(legs, returns, invested, cost):
    result = {}
    for case, low in returns.items():
        high = Decimal(0)
        for leg in legs.values():
            name = case.lower()
            if case == 'HOLDING_RISK':
                name = 'base' if leg['state'] == 'INTACT' else 'adverse'
            terminal = (leg.get('ranges', {}).get(name) or {}).get('high', leg.get(name))
            if case == 'HOLDING_RISK' and leg.get('holding_risk') != leg.get(name):
                # An explicitly supported alternative is a point estimate, not the adverse interval.
                terminal = leg.get('holding_risk', terminal)
            if terminal is None:
                break
            share = Decimal(leg['weight']) / 100 * Decimal(leg.get('filled_fraction', '1'))
            high += share * (Decimal(terminal) / Decimal(leg['entry']) - 1)
        else:
            result[case] = {'low': decisions._amount_text(low * 100),
                            'high': decisions._amount_text((high * invested - cost / 100) * 100)}
    return result


def reviewed_wait(db, record, prior, at):
    """Resolve the previous group's own tests, including carried origins, before ranking it again."""
    if not record or prior.get('stance') not in ('WAIT_PRICE', 'WAIT_EVIDENCE'):
        return []
    objects, versions, checks = Entities(db), {}, []
    for condition in record['payload']['result']['conditions']:
        if condition['id'] not in prior['condition_ids']:
            continue
        check = decisions._condition_check(objects, record, condition, at=at, versions=versions)
        review = check.get('review') or {}
        if (check['reviewed_ms'] is not None and check['reviewed_ms'] >= record['recorded_ms']
                and (review['outcome'] in ('SUPPORTED', 'REFUTED') or review['impact'] == 'REVISE')):
            checks.append({k: check[k] for k in ('id', 'origin', 'review_at', 'review_ref')})
        # Public evidence can settle a product question before the personal review is written.
        source = record['payload']['market_inputs'].get(condition.get('review_of'), {})
        cid = condition.get('market_condition')
        linked = source.get('conditions', {}).get(cid) if isinstance(source, dict) else None
        if not linked or not linked.get('origin'):
            continue
        origin = linked['origin']
        public = objects.get('REVIEW', decisions._review_id(origin, cid), as_of=at)
        if (public and public['scope'] == 'PUBLIC' and public['payload']['subject'] == origin
                and public['recorded_ms'] >= record['recorded_ms'] and decisions.binding(public) != linked.get('review_ref')
                and (public['payload']['outcome'] in ('SUPPORTED', 'REFUTED') or public['payload']['impact'] == 'REVISE')):
            checks.append({'id': cid, 'origin': origin, 'review_at': linked.get('next_review_at'),
                           'review_ref': decisions.binding(public)})
    return checks


def assessment(db, raw, terms, conditions, previous, at, action, record=None):
    if not isinstance(raw, dict):
        raise ValueError('compare participating now, waiting for price and waiting for evidence in recovery')
    stance = raw.get('stance')
    permitted = {'BUY': {'VALUE', 'CONFIRMATION'},
                 'WAIT': {'WAIT_PRICE', 'WAIT_EVIDENCE', 'PAUSED', 'REVALUE'},
                 'UNRESOLVED': {'UNRESOLVED'}}
    if stance not in permitted[action]:
        raise ValueError('match the recovery stance to BUY, WAIT or UNRESOLVED')
    result = {'stance': stance, **{key: decisions._text(raw.get(key), key) for key in
                                 ('now', 'wait_price', 'wait_evidence')}}
    if action != 'UNRESOLVED' or raw.get('basis'):
        result['basis'] = decisions._ranking_basis(db, terms, raw.get('basis'), at)
    refs = raw.get('condition_ids')
    available = {c['id'] for c in conditions}
    if not isinstance(refs, list) or not refs or len(refs) != len(set(refs)) or not set(refs) <= available:
        raise ValueError('link the next economic check to this decision’s registered condition_ids')
    result['condition_ids'] = refs
    prior = (previous or {}).get('recovery') or {}
    if prior.get('change_ref'):
        result['change_ref'] = prior['change_ref']
    checks = reviewed_wait(db, record, prior, at)
    if checks:
        result['resolved_tests'] = checks
        result['original_decision'] = decisions.binding(record)
        result['reassessment'] = decisions._text(raw.get('reassessment'), 'reprice the previous reason after its review')
        if stance in ('WAIT_PRICE', 'WAIT_EVIDENCE'):
            old = prior.get('basis') or {}
            if result['basis']['source'] == old.get('source'):
                before = record['payload']['market_inputs'].get(old['source'], {})
                if any(isinstance(before.get(k), str) and result['basis']['quote'] in before[k]
                       for k in ('assessment', 'basis', 'price_implication')):
                    raise Conflict('justify continued waiting from independent current evidence after the old test resolves')
            result['remaining_risk'] = decisions._text(raw.get('remaining_risk'), 'why residual risk still outweighs a small entry')
    ref = raw.get('review_ref')
    if ref:
        if (not isinstance(ref, dict) or ref.get('kind') != 'REVIEW'
                or not isinstance(ref.get('object_id'), str) or not ref['object_id'].startswith(decisions.REVIEW_PREFIX)
                or type(ref.get('version')) is not int):
            raise ValueError('give an exact trading REVIEW reference')
        objects = Entities(db)
        review = objects.get('REVIEW', ref['object_id'], version=ref['version'])
        if not review or decisions.binding(review) != ref:
            raise Conflict('the revision must match the saved review version and digest')
        change = review['payload'].get('judgement_change') or {}
        if (review['kind'] != 'REVIEW' or review['known_ms'] > millis(at)
                or review['payload'].get('impact') != 'REVISE' or not change):
            raise Conflict('bind a completed review that identifies the original judgement and its revision')
        if change.get('source') not in terms and change.get('source') != 'basket/' + raw.get('basket', ''):
            # Public price implications and the original personal group are both reviewable claims.
            source = change.get('source', '').removesuffix('/price_implication')
            if source not in terms:
                raise Conflict('the revision must address this basket’s own valuation or prior decision')
        target = decisions._bound_record(objects, change['target'])
        if change['source'].startswith('basket/'):
            if (not record or target['object_id'] != record['object_id'] or target['version'] > record['version']
                    or review['payload']['condition_id'] not in target['payload']['result']['topup']['groups'][
                        raw['basket']].get('recovery', {}).get('condition_ids', [])):
                raise Conflict('bind the revision to a prior condition of this basket')
        elif target['kind'] != 'DECISION' or target['scope'] != 'PUBLIC':
            raise Conflict('a revised valuation requires its original public judgement')
        result['change_ref'] = ref
    return result


def verify_buy(db, group, basket, terms, funds, market, run_ref, at, row, watch, amount, issued):
    tranche = decisions._text(row.get('tranche_id'), 'unique recommendation tranche_id')
    opportunity = decisions._text(row.get('opportunity_id') or (watch or {}).get('id'), 'ongoing opportunity_id')
    if tranche in issued:
        raise Conflict('retain the existing recommendation for this tranche; its capital is already reserved')
    basis = decisions._ranking_basis(db, terms, row['recovery'].get('basis'), at)
    prior = [v for v in issued.values() if v['basket'] == group]
    increment = None
    if prior:
        latest = max(prior, key=lambda v: millis(v['issued_at']))
        increment = decisions._ranking_basis(db, terms, row.get('increment_basis'), at)
        if increment == latest.get('increment_basis', latest.get('basis')):
            raise Conflict('a further tranche requires a changed economic or price-value judgement')
    execution = {'market': market, 'run': run_ref}
    observed = {}
    after = 0
    if row['recovery']['stance'] == 'CONFIRMATION' or row.get('observation'):
        from . import trading_topup
        if not watch or millis(watch['registered_at']) >= millis(at):
            raise Conflict('confirm the original economic condition with evidence after its registration')
        entry = watch['entry']
        observed = trading_topup.entry_observation(db, row.get('observation'), terms[entry['source']], entry,
                                                  watch['registered_at'], at, execution_basis=execution)
        after = millis(watch['registered_at'])
    offer = trading_entry.basket_value(db, row.get('basket_comparison'), basket['weights'], terms, at,
                                       after, observed, funds, basket['currency'], amount,
                                       execution_basis=execution, cash_budget=True, require_positive=False, recovery=True)
    if prior and min(leg['offer']['observed_ms'] for leg in offer['legs'].values()) <= millis(latest['issued_at']):
        raise Conflict('reprice the new tranche with quotes observed after the preceding recommendation')
    # Repeated versions, timestamps and identifiers cannot turn the same evidence into another allocation.
    signal = fingerprint(encode([group, basis, increment, observed.get('review_ref'),
                                 {a: leg['offer']['price'] for a, leg in offer['legs'].items()}]))
    if any(v.get('signal') == signal for v in issued.values()):
        raise Conflict('the same observed opportunity already has a recommendation')
    record = {'basket': group, 'opportunity_id': opportunity, 'currency': basket['currency'],
              'weights': basket['weights'], 'amount': decisions._amount_text(amount), 'issued_at': at,
              'signal': signal, 'basis': basis, 'increment_basis': increment or basis}
    if watch:
        record.update(entry=watch['entry'], valid_through=watch['valid_through'])
    return offer, observed, record


def incremental_outcomes(lower, higher):
    if lower.get('horizon') != higher.get('horizon'):
        raise Conflict('compare candidate sizes at the same valuation checkpoint')
    return {'smaller_pct': lower['pct'],
            'additional_cash': decisions._amount_text(Decimal(higher['amount']) - Decimal(lower['amount'])),
            'outcomes': {k: decisions._amount_text(Decimal(v) - Decimal(lower['outcomes'][k]))
                         for k, v in higher.get('outcomes', {}).items() if k in lower.get('outcomes', {})}}


def validate_sizes(db, row, result, terms, cases, pct, base, at):
    action = result['decision']
    raw = row['recovery']
    if 'conditional_pct' in raw:
        trial = decisions._decimal(raw['conditional_pct'], 'economically preferred size awaiting execution evidence')
        candidate = next((c for c in cases if Decimal(c['pct']) == trial), None)
        if (action != 'UNRESOLVED' or not candidate or not candidate['outcomes']
                or not candidate['execution_gaps'] or not result['recovery'].get('basis')):
            raise Conflict('conditional sizing requires valued but execution-limited evidence on an unresolved group')
        result['recovery']['conditional'] = {'pct': candidate['pct'], 'amount': candidate['amount'],
                                              'execution_gaps': candidate['execution_gaps']}
    if action == 'WAIT' and base:
        if not cases and result['recovery']['stance'] in ('WAIT_PRICE', 'WAIT_EVIDENCE'):
            raise Conflict('measure a small alternative before waiting, or identify the unresolved comparison')
        incomplete = result['valuation_gaps'] or (cases and not any(c['outcomes'] for c in cases))
        if incomplete:
            result['exclusion_basis'] = decisions._ranking_basis(db, terms, row.get('exclusion_basis'), at)
            result['recovery']['gap_effect'] = decisions._text(
                raw.get('gap_effect'), 'bound the missing contribution or show why it cannot change this choice')
    if action in ('BUY', 'WAIT') and cases:
        alternative = decisions._decimal(raw.get('alternative_pct'), 'next-best measured percentage, or zero for cash')
        other = next((c for c in cases if Decimal(c['pct']) == alternative), None)
        if (alternative and not other) or alternative == (pct if action == 'BUY' else 0):
            raise ValueError('compare the selected action to a different measured size or retaining cash')
        amount = Decimal(other['amount']) if other else Decimal(0)
        comparison = {'alternative_pct': decisions._amount_text(alternative),
                      'alternative_amount': decisions._amount_text(amount),
                      'selected_minus_alternative': decisions._amount_text(Decimal(result['amount']) - amount),
                      'tradeoff': decisions._text(raw.get('tradeoff'), 'risk capacity and value of the next-best size'),
                      'staged': decisions._text(raw.get('staged'), 'compare staged participation and the cost of missing a recovery'),
                      'report_tradeoff': raw.get('report_tradeoff') is True}
        result['recovery']['comparison'] = comparison
    if action == 'BUY':
        selected = next((c for c in cases if Decimal(c['pct']) == pct), None)
        if (selected is None or not selected['net_returns_pct'] or selected['adverse_change_cash'] is None
                or not selected['depth_covers_size']):
            raise Conflict('measure the chosen basket’s value, adverse outcome, costs and executable size')
        result['size_reason'] = decisions._text(row.get('size_reason'), 'why this amount fits existing exposure and waiting risk')
        smaller = [c for c in cases if Decimal(c['pct']) < pct]
        result['increment_over_smaller'] = [incremental_outcomes(c, selected) for c in smaller]
    if action == 'WAIT' and base is None:
        raise Conflict('mark funding unresolved when there is no confirmed spendable lower bound')
