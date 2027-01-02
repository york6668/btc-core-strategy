"""Evidence-backed entry choices and successive recommendations for a whole basket."""
from decimal import Decimal, ROUND_CEILING, localcontext

from . import trading_decisions as decisions, trading_entry
from .codec import Conflict, encode, fingerprint, millis
from .entities import Entities


def estimate_ranges(estimate):
    """A conservative bound is not an independently supported central estimate."""
    result = dict(estimate)
    ranges = estimate.get('ranges')
    if ranges is None:
        return result
    if not isinstance(ranges, dict) or not ranges or ranges.keys() - {'base', 'adverse', 'delayed', 'risk_value'}:
        raise ValueError('valuation ranges cover base, adverse, residual risk and delayed recovery')
    result['ranges'] = {}
    for case, interval in ranges.items():
        if not isinstance(interval, dict) or set(interval) != {'low', 'high'}:
            raise ValueError('give both low and high values for each estimated range')
        low = decisions._decimal(interval['low'], 'supported value range lower bound')
        high = decisions._decimal(interval['high'], 'supported value range upper bound')
        # The bound is already a validated Decimal. Only parse an explicit
        # point estimate as a new external amount (including an invalid null).
        value = decisions._decimal(estimate[case], 'supported value within the range') if case in estimate else low
        if not low <= value <= high:
            raise ValueError('the supported value must be inside its own interval')
        if case == 'base':
            if value != low or estimate.get('base_basis'):
                if 'base' not in estimate:
                    raise ValueError('supply the independently derived central value')
                result['base_basis'] = decisions._text(estimate.get('base_basis'), 'economic drivers of the central value')
                result['base_method'] = 'SUPPORTED_CENTRAL'
            else:
                result['base_method'] = 'SUPPORTED_LOWER_BOUND'
        if case == 'risk_value' and value == low:
            result['risk_method'] = 'SUPPORTED_LOWER_BOUND'
        if case == 'adverse' and value != low:
            raise ValueError('keep the lower adverse endpoint for the loss budget')
        result[case] = decisions._amount_text(value)
        result['ranges'][case] = {'low': decisions._amount_text(low), 'high': decisions._amount_text(high)}
    return result


def return_ranges(legs, returns, invested, cost):
    result = {}
    for case in returns:
        bounds = {}
        for side in ('low', 'high'):
            gross = Decimal(0)
            for leg in legs.values():
                name = case.lower()
                if case == 'HOLDING_RISK':
                    name = 'base' if leg['state'] == 'INTACT' else 'risk_value'
                fallback = leg.get('holding_risk') if case == 'HOLDING_RISK' else leg.get(name)
                terminal = (leg.get('ranges', {}).get(name) or {}).get(side, fallback)
                if terminal is None:
                    break
                share = Decimal(leg['weight']) / 100 * Decimal(leg.get('net_fraction', leg.get('filled_fraction', '1')))
                gross += share * (Decimal(terminal) / Decimal(leg['entry']) - 1)
            else:
                bounds[side] = decisions._amount_text(gross * invested * 100 - cost)
        if len(bounds) == 2:
            result[case] = bounds
    return result


def reviewed_wait(db, record, prior, at):
    """Resolve the previous group's own tests, including carried origins, before ranking it again."""
    if not record or prior.get('stance') not in ('WAIT_PRICE', 'WAIT_EVIDENCE'):
        return []
    objects, versions, checks = Entities(db), {}, []
    for condition in record['payload']['result']['conditions']:
        if condition['id'] not in prior['condition_ids'] or not decisions.live_window(condition, at):
            continue
        check = decisions._condition_check(objects, record, condition, at=at, versions=versions)
        review = check.get('review') or {}
        if (check['reviewed_ms'] is not None and check['reviewed_ms'] >= record['recorded_ms']
                and (review['outcome'] in ('SUPPORTED', 'PARTIAL', 'REFUTED') or review['impact'] == 'REVISE')):
            checks.append({**{k: check[k] for k in ('id', 'origin', 'review_at', 'review_ref')},
                           'outcome': review['outcome'], 'impact': review['impact']})
        # Public evidence can settle a product question before the personal review is written.
        source = record['payload']['market_inputs'].get(condition.get('review_of'), {})
        cid = condition.get('market_condition')
        linked = source.get('conditions', {}).get(cid) if isinstance(source, dict) else None
        if not linked or not linked.get('origin') or not decisions.live_window(linked, at):
            continue
        origin = linked['origin']
        public = objects.get('REVIEW', decisions._review_id(origin, cid), as_of=at)
        if (public and public['scope'] == 'PUBLIC' and public['payload']['subject'] == origin
                and public['recorded_ms'] >= record['recorded_ms'] and decisions.binding(public) != linked.get('review_ref')
                and (public['payload']['outcome'] in ('SUPPORTED', 'PARTIAL', 'REFUTED') or public['payload']['impact'] == 'REVISE')):
            checks.append({'id': cid, 'origin': origin, 'review_at': linked.get('next_review_at'),
                           'review_ref': decisions.binding(public), 'outcome': public['payload']['outcome'],
                           'impact': public['payload']['impact']})
    return checks


def review_criteria(conditions, refs, *, terms=None):
    """Keep the basket's text and subsequent review on the same registered tests."""
    available = {c['id']: c for c in conditions}
    if (not isinstance(refs, list) or not refs or any(not isinstance(key, str) or key not in available for key in refs)
            or len(set(refs)) != len(refs)):
        raise ValueError('link recovery.condition_ids to this decision’s registered tests. For UNRESOLVED with no dated test or watch, use [] with recovery.reconsider_when')
    checks = [available[key] for key in refs]
    if terms is not None:
        for check in checks:
            source = check['review_of']
            if source.startswith('valuation/') and source not in terms:
                raise ValueError('link each valuation check to an underlying of this top-up basket')
    return list(dict.fromkeys(c['criterion'] for c in checks))


def recovery_trigger(raw, action, conditions, terms, *, watch=False):
    """A factual change may reopen an unresolved decision without scheduling an observation."""
    if not isinstance(raw, dict):
        raise ValueError('supply the group recovery comparison and its own trigger')
    refs = raw.get('condition_ids')
    if refs == [] and not watch and (action == 'UNRESOLVED' or
                                     (action == 'WAIT' and raw.get('risk_tradeoff'))):
        change = decisions._text(raw.get('reconsider_when'), 'the observable change that would resolve this group')
        return [], change
    if 'reconsider_when' in raw:
        raise ValueError('use recovery.reconsider_when only for an unresolved group without a dated test or watch')
    return refs, ' '.join(review_criteria(conditions, refs, terms=terms))


def adopted_criteria(group, conditions):
    """An expired scheduled check must never become an undated one by losing its id."""
    recovery = group.get('recovery') or {}
    ids = recovery.get('condition_ids')
    if recovery.get('trigger_kind') == 'EVIDENCE_CHANGE':
        change = group.get('reconsider_when')
        if (ids == [] and (group.get('decision') == recovery.get('stance') == 'UNRESOLVED'
                           or (group.get('decision') == 'WAIT' and recovery.get('risk_tradeoff')))
                and not group.get('watch') and isinstance(change, str) and change.strip()):
            return [change]
        return []
    if not ids or not set(ids) <= {c['id'] for c in conditions}:
        return []
    return review_criteria(conditions, ids)


def assessment(db, raw, terms, conditions, previous, at, action, record=None, *, watch=False):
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
        result['basis'] = decisions._ranking_basis(db, terms, raw.get('basis'), at, field='recovery.basis')
    refs, trigger = recovery_trigger(raw, action, conditions, terms, watch=watch)
    result['condition_ids'] = refs
    if not refs:
        result['trigger_kind'] = 'EVIDENCE_CHANGE'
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
            settled = any(c['outcome'] != 'PARTIAL' or c['impact'] == 'REVISE' for c in checks)
            if settled and result['basis']['source'] == old.get('source'):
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
    return result, trigger


def _period(offer, terms):
    first = next(iter(offer['legs'].values()))
    estimate = terms[first['valuation']]['holding_estimate']
    if estimate.get('checkpoint'):
        return {'checkpoint_ms': millis(estimate['checkpoint'])}
    if offer.get('horizon_days'):
        return {'rolling_days': offer['horizon_days']}
    return {'horizon': offer['horizon']}


def _execution(amount, charges, fills):
    if not charges or 'settlement_unspent' not in charges:
        return None
    idle = Decimal(charges['settlement_unspent']) + Decimal((charges.get('conversion') or {}).get('unspent', 0))
    return {'debit': decisions._amount_text(amount - idle), 'funding_unit': charges['funding_unit'],
            'net_units': {a: decisions._amount_text(Decimal(f['quantity']) * trading_entry.received_fraction(charges, a))
                          for a, f in fills.items()}}


def _reprice(previous, offer, basket, funds):
    """Buy the previous NET units on the new book. A smaller order alone cannot improve this test."""
    from decimal import ROUND_CEILING
    original, model = previous.get('execution'), offer.get('fee_terms')
    if not original or not model:
        return None
    amount = Decimal(previous['amount'])
    charges = trading_entry.size_cost(model, amount, basket['weights'], funds)
    fills = {}
    for asset, units in original['net_units'].items():
        book = offer['legs'][asset]['offer']
        levels = [(Decimal(p), Decimal(q)) for p, q in book.get('asks', [(book['price'], book['quantity'])])]
        lot = Decimal(book.get('filters', {}).get('LOT_SIZE', {}).get('stepSize', 0))
        gross = Decimal(units) / trading_entry.received_fraction(charges, asset)
        if lot:
            gross = (gross / lot).to_integral_value(rounding=ROUND_CEILING) * lot
        fill = trading_entry.quantity_fill(book.get('filters', {}), levels, gross)
        if not fill['covered']:
            raise Conflict('the new book cannot price the previous net units for a comparable increment')
        fills[asset] = {**fill, 'quantity': decisions._amount_text(gross)}
    actual = trading_entry.quoted_charges(charges, model, fills, amount)
    matched = _execution(amount, actual, fills)
    return {'previous_debit': original['debit'], 'current_debit': matched['debit'],
            'net_units': original['net_units'],
            'saving': decisions._amount_text(Decimal(original['debit']) - Decimal(matched['debit'])),
            'funding_unit': matched['funding_unit'], 'previous_funding_unit': original['funding_unit']}


def verify_buy(db, group, basket, terms, funds, market, run_ref, at, row, watch, amount, issued):
    tranche = decisions._text(row.get('tranche_id'), 'unique recommendation tranche_id')
    opportunity = decisions._text(row.get('opportunity_id') or (watch or {}).get('id'), 'ongoing opportunity_id')
    replaced = issued.get(tranche)
    if replaced and (replaced['basket'] != group or replaced.get('opportunity_id') != opportunity
                     or replaced['weights'] != basket['weights'] or replaced['currency'] != basket['currency']):
        raise Conflict('a revised quote must keep the basket and opportunity of the original tranche')
    basis = decisions._ranking_basis(db, terms, row['recovery'].get('basis'), at, field='recovery.basis')
    # Repricing the same plan replaces that plan. Only a distinct new
    # tranche needs evidence of incremental value over an earlier one.
    prior = [v for k, v in issued.items() if v['basket'] == group and k != tranche]
    increment = None
    if prior:
        latest = max(prior, key=lambda v: millis(v['issued_at']))
        increment = decisions._ranking_basis(db, terms, row.get('increment_basis') or basis, at, field='increment_basis')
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
    preceding = replaced or (latest if prior else None)
    if preceding and min(leg['offer']['observed_ms'] for leg in offer['legs'].values()) <= millis(preceding['issued_at']):
        raise Conflict('reprice the current plan with quotes observed after the preceding recommendation')
    # A reworded excerpt, another size or a new quote id is not another opportunity.
    economics = {a: {'price': decisions._amount_text(Decimal(leg['offer']['price'])),
                     'currency': leg['offer']['currency'], 'state': leg['state'], 'value': leg['holding_value'],
                     'risk': (leg.get('risk_case') or {}).get('value')}
                 for a, leg in offer['legs'].items()}
    # Isolate the underlying economic judgement from a change in the quote FX mark.
    thesis = {}
    for asset, leg in offer['legs'].items():
        estimate = terms[leg['valuation']]['holding_estimate']
        thesis[asset] = {'value': estimate['base'], 'unit': estimate['currency'],
                         'risk': estimate.get('risk_value'), 'state': economics[asset]['state']}
    period = _period(offer, terms)
    execution_cost = _execution(amount, offer.get('charges'), {a: l['fill'] for a, l in offer['legs'].items()})
    signal = fingerprint(encode([group, economics]))
    for existing in prior:
        if existing.get('signal') == signal:
            match = _reprice(existing, offer, basket, funds)
            if not match or Decimal(match['saving']) <= 0:
                raise Conflict('the same observed opportunity already has a recommendation')
    if prior:
        before = latest.get('economics') or {}
        # Compare like units before looking at a new ID, offered depth or order size.
        comparable = (before.keys() == economics.keys() and latest.get('weights') == basket['weights']
                      and all(before[a]['currency'] == v['currency'] for a, v in economics.items()))
        if not comparable:
            raise Conflict('reassess the old tranche on the same basket and valuation units before adding')
        changes = {a: {k: Decimal(v[k]) - Decimal(before[a][k]) for k in ('price', 'value')}
                   for a, v in economics.items()}
        original = latest.get('thesis')
        if original:
            if original.keys() != thesis.keys() or any(original[a]['unit'] != v['unit'] for a, v in thesis.items()):
                raise Conflict('align valuation units before comparing a later tranche')
            same_thesis = all(old['state'] == thesis[a]['state']
                              and Decimal(old['value']) == Decimal(thesis[a]['value'])
                              and Decimal(old.get('risk') or old['value']) ==
                              Decimal(thesis[a].get('risk') or thesis[a]['value']) for a, old in original.items())
        else:
            same_thesis = all(v['value'] == 0 and before[a].get('risk') == economics[a].get('risk')
                              and before[a].get('state') == economics[a]['state'] for a, v in changes.items())
        if same_thesis and latest.get('opportunity_id') and latest['opportunity_id'] != opportunity:
            raise Conflict('keep the same opportunity_id while accumulating the unchanged thesis')
        period_status = ('UNKNOWN' if not latest.get('period') else
                         'CHANGED' if latest['period'] != period else
                         'ROLLED' if 'rolling_days' in period else 'SAME')
        matched = _reprice(latest, offer, basket, funds) if same_thesis else None
        if period_status == 'ROLLED' and same_thesis and not matched:
            raise Conflict('align the previous net quantities and costs at the current rolling horizon before adding')
        if same_thesis and matched and Decimal(matched['saving']) <= 0:
            raise Conflict('the same net quantities must cost less on the current executable book')
        if same_thesis and not matched and not any(v['price'] < 0 for v in changes.values()):
            raise Conflict('a new timestamp, tranche name or budget alone is not a better entry')
        if not same_thesis or period_status in ('CHANGED', 'UNKNOWN'):
            if not row.get('revaluation') or increment == latest.get('increment_basis', latest.get('basis')):
                raise Conflict('support a revised value or a non-comparable horizon with new evidence and revaluation')
    record = {'basket': group, 'opportunity_id': opportunity, 'currency': basket['currency'],
              'weights': basket['weights'], 'amount': decisions._amount_text(amount), 'issued_at': at,
              'period': period, 'execution': execution_cost,
              'signal': signal, 'economics': economics, 'thesis': thesis, 'basis': basis, 'increment_basis': increment or basis}
    if prior:
        record.update(previous_signal=latest['signal'], same_thesis=same_thesis,
                      period_status=period_status, matched_execution=matched, previous_period=latest.get('period'),
                      prior_edge_pct=latest.get('edge_pct') if period_status == 'SAME' else None, previous_amount=latest['amount'])
        if not same_thesis or period_status in ('CHANGED', 'UNKNOWN'):
            record['revaluation'] = decisions._text(row['revaluation'], 'effect of the revised holding value or horizon')
    if watch:
        record.update(entry=watch['entry'], valid_through=watch['valid_through'])
    return offer, observed, record


def incremental_outcomes(lower, higher):
    if lower.get('horizon') != higher.get('horizon'):
        raise Conflict('compare candidate sizes at the same valuation checkpoint')
    return {'smaller_pct': lower['pct'],
            'additional_cash': decisions._amount_text(Decimal(higher['amount']) - Decimal(lower['amount'])),
            'net_after_exit': {k: decisions._amount_text(Decimal(v) - Decimal(lower['net_after_exit'][k]))
                               for k, v in higher.get('net_after_exit', {}).items() if k in lower.get('net_after_exit', {})},
            'outcomes': {k: decisions._amount_text(Decimal(v) - Decimal(lower['outcomes'][k]))
                         for k, v in higher.get('outcomes', {}).items() if k in lower.get('outcomes', {})}}


def position_review(weights, funds, at):
    """Compare the whole holding and the last observed buy separately, before testing a new size."""
    from .trading_accounts import risk_members
    positions = funds.get('cost_account', {}).get('positions', {})
    cutoff = millis(at)
    rows, losses, partial, gaps = {}, [], [], []
    total = Decimal(0)
    priced = False
    for asset in sorted(risk_members(weights, funds)):
        position = positions.get(asset, {})
        quality = position.get('quality', {})
        row = rows[asset] = {'in_basket': asset in weights, 'coverage': 'UNKNOWN'}
        for key, clock, field in (('quantity', 'quantity_as_of', 'quantity'), ('valuation', 'mark_as_of', 'price_usd')):
            check = quality.get(key, {})
            if (check.get('status') == 'OBSERVED' and check.get('as_of') == position.get(clock)
                    and position.get(clock) and millis(position[clock]) <= cutoff and position.get(field) is not None):
                row.update({clock: position[clock], field: position[field]})
        if row.get('quantity') == '0':
            row['coverage'] = 'EMPTY'
            continue
        mark = Decimal(row.get('price_usd', '0'))
        if mark > 0 and row.get('quantity') is not None:
            row.update(marked_value_usd=decisions._amount_text(Decimal(row['quantity']) * mark),
                       coverage='MARKED_ONLY')
        purchase = position.get('last_observed_purchase')
        if purchase and millis(purchase['at']) <= cutoff and mark > 0 and Decimal(purchase['unit_cost_usd']) > 0:
            row['last_purchase'] = {**purchase, 'mark_vs_purchase_pct': decisions._amount_text(
                (mark / Decimal(purchase['unit_cost_usd']) - 1) * 100)}
        cost = quality.get('cost', {})
        if (row.get('quantity_as_of') and cost.get('status') in ('COMPLETE', 'PARTIAL')
                and cost.get('as_of') == position.get('cost_through') == row['quantity_as_of']):
            source = position
        else:
            source = position.get('last_reconciled_basis') or {}
        q = Decimal(source.get('priced_cost_quantity') or '0')
        basis = Decimal(source.get('open_cost_usd') or '0')
        if (mark > 0 and basis > 0 and 0 < q <= Decimal(source.get('quantity') or '0')
                and source.get('cost_through') and millis(source['cost_through']) <= cutoff):
            avg = basis / q
            unit = {'through': source['cost_through'], 'priced_quantity': source['priced_cost_quantity'],
                    'cost_usd': source['open_cost_usd'], 'average_usd': decisions._amount_text(avg),
                    'mark_vs_average_pct': decisions._amount_text((mark / avg - 1) * 100)}
            if source is position:
                row['coverage'] = 'COMPLETE' if q == Decimal(row['quantity']) and cost['status'] == 'COMPLETE' else 'PARTIAL'
                change = q * mark - basis
                row['current'] = {**unit, 'known_unrealized_usd': decisions._amount_text(change)}
                if change < 0:
                    (losses if row['coverage'] == 'COMPLETE' else partial).append(asset)
                total += change
                priced = True
            else:
                # Even an unchanged quantity cannot rule out trading in the gap.
                row['historical_basis'] = unit
                row['coverage'] = 'HISTORICAL_ONLY'
        if row['coverage'] != 'COMPLETE':
            gaps.append(asset)
            if position.get('gap'):
                row['gap'] = position['gap']
    return {'by_asset': rows, 'loss_assets': losses, 'partial_loss_assets': partial, 'gaps': gaps,
            'known_unrealized_usd': decisions._amount_text(total) if priced else None,
            'combined_unrealized_usd': decisions._amount_text(total) if not gaps else None}


def order_exposure(cash, included):
    """Only the additional downside not in the current holdings calculation."""
    return sum((min(Decimal(0), Decimal(path['existing_change_usd']) - Decimal(included.get(a, 0)))
                for a, path in cash.get('order_paths', {}).items() if 'existing_change_usd' in path), Decimal(0))


def order_sensitivity(case, cash):
    """Keep the original return comparison. Independently size at the lower point on the path."""
    adjustments = {}
    for asset, path in cash.get('order_paths', {}).items():
        if asset not in case['leg_values']:
            continue
        delta = Decimal(path['price_usd']) - Decimal(path['terminal_usd'])
        if not delta:
            continue
        qty = case['leg_values'][asset].get('net_quantity')
        if qty is None:
            case['combined_forward_adverse_change_usd'] = None
            case['adverse_change_usd'] = None
            continue
        adjustments[asset] = decisions._amount_text(delta * Decimal(qty))
    if adjustments:
        # Retain the original exit cost as a conservative sensitivity.
        case['order_path_adjustments_usd'] = adjustments
        for field in ('adverse_change_usd', 'combined_forward_adverse_change_usd'):
            if case.get(field) is not None:
                case[field] = decisions._amount_text(Decimal(case[field]) + sum(map(Decimal, adjustments.values())))


def size_capacity(cases, cash, funds):
    """Price the next measured tranche without advising it or reserving its cash."""
    from .trading_comparison import same_horizon
    if not cases:
        return
    base = Decimal(cash['base'])
    for case in cases:
        current = Decimal(case['amount'])
        room = base - current
        forward = case['existing_forward_adverse']
        stress = case.get('combined_forward_adverse_change_usd')
        pending = Decimal(cash.get('committed_stress_usd', '0'))
        extra = order_exposure(cash, forward.get('change_by_asset_usd', {}))
        if cash.get('unpriced_commitments'):
            stress = None
        elif stress is not None:
            stress = decisions._amount_text(Decimal(stress) + pending + extra)
        capacity = {'after_reserves': decisions._amount_text(room), 'existing_change_usd': forward['change_usd'],
                    'existing_gaps': forward['gaps'], 'added_change_usd': case.get('adverse_change_usd'),
                    'committed_change_usd': decisions._amount_text(pending),
                    **({'order_path_existing_adjustment_usd': decisions._amount_text(extra)} if extra else {}),
                    'unpriced_commitments': cash.get('unpriced_commitments', []),
                    'combined_change_usd': stress, 'next_choices': []}
        if cash.get('conditional_only'):
            capacity['verified_base'] = cash.get('verified_base')
            capacity['funding_gaps'] = cash.get('funding_gaps', {})
            case.setdefault('execution_gaps', {})['funding'] = ['VERIFY_AVAILABLE_FUNDS']
        if base:
            capacity['share_of_free_cash_pct'] = decisions._amount_text(current * 100 / base)
            if stress is not None:
                capacity['stress_loss_vs_free_cash_pct'] = decisions._amount_text(max(-Decimal(stress), Decimal(0)) * 100 / base)
        charges = case.get('charges') or {}
        unit = charges.get('funding_unit')
        if unit:
            eligible = funds.get('eligible', {}).get(unit)
            pending = Decimal(cash['holds_by_currency'].get(unit, '0'))
            capacity['funding_unit'] = unit
            capacity['settlement_room'] = (decisions._amount_text(Decimal(eligible) - pending - current)
                                           if eligible is not None else None)
            if eligible is None or Decimal(capacity['settlement_room']) < 0:
                case.setdefault('execution_gaps', {}).setdefault('funding', []).append('SETTLEMENT_CURRENCY')
        for later in cases:
            if (not same_horizon(later, case) or Decimal(later['amount']) > room
                    or later.get('depth_covers_size') is False):
                continue
            other = later.get('adverse_change_usd')
            if other is None:
                continue
            remaining_unit = None
            if unit and capacity['settlement_room'] is not None:
                remaining_unit = Decimal(capacity['settlement_room']) - Decimal(later['amount'])
            # A repeat of today's stress is a sensitivity. New evidence and new books remain mandatory.
            capacity['next_choices'].append({
                'pct': later['pct'], 'amount': later['amount'],
                'remaining': decisions._amount_text(room - Decimal(later['amount'])),
                'settlement_room': decisions._amount_text(remaining_unit) if remaining_unit is not None else None,
                'combined_change_usd': decisions._amount_text(Decimal(stress) + Decimal(other))
                    if stress is not None else None})
        if stress is not None:
            losses = [max(Decimal(0), -Decimal(n['combined_change_usd'])) for n in capacity['next_choices']
                      if n['combined_change_usd'] is not None]
            capacity['joint_loss_usd'] = decisions._amount_text(max(Decimal(0), -Decimal(stress)))
            capacity['minimum_two_batch_loss_usd'] = decisions._amount_text(min(losses)) if losses else None
        case['capacity'] = capacity


def range_assessment(case):
    """Vary only unsupported centres. Keep independently derived point estimates fixed."""
    from .trading_comparison import principal
    legs = case['leg_values']
    name = 'HOLDING_RISK' if any(l.get('state') == 'OPEN_RISK' for l in legs.values()) else 'BASE'
    if name not in case['outcomes']:
        return None
    low, high, uncertain = {}, {}, []
    for asset, capital in principal(case).items():
        leg = legs[asset]
        risk = leg.get('state') == 'OPEN_RISK'
        key = 'risk_value' if risk else 'base'
        band = leg.get('ranges', {}).get(key, {})
        value = Decimal(leg['holding_risk'] if risk else leg['base'])
        low[asset] = high[asset] = capital * value / Decimal(leg['entry'])
        method = leg.get('risk_method' if risk else 'base_method')
        if method == 'SUPPORTED_LOWER_BOUND' and Decimal(band.get('high', value)) > value:
            high[asset] = capital * Decimal(band['high']) / Decimal(leg['entry'])
            uncertain.append(asset)
    if not uncertain:
        return None
    priced = name in case.get('net_after_exit', {})
    lower = Decimal(case['net_after_exit'][name] if priced else case['outcomes'][name])
    upper = lower + sum(high.values()) - sum(low.values())
    if priced:
        upper += exit_cost(case['exit_terms'], low) - exit_cost(case['exit_terms'], high)
    return {'assets': sorted(uncertain), 'case': name, 'after_exit': priced,
            'low': decisions._amount_text(lower), 'high': decisions._amount_text(upper),
            'status': 'CROSSES_COST' if lower <= 0 < upper else 'BELOW_COST' if upper <= 0 else 'ABOVE_COST'}


def _open_interval(cases):
    return any(c.get('range_assessment', {}).get('status') == 'CROSSES_COST'
               and not any(v['kind'] != 'IDEAL' for v in c.get('price_gaps', {}).values()) for c in cases)


def impaired_assets(terms, weights):
    return sorted({a for v in terms.values() if (v.get('holding_case') or {}).get('state') == 'IMPAIRED'
                   for a in v.get('assets', ()) if a in weights})


def unknown_exposure(cases):
    return bool(cases) and all(c['capacity']['combined_change_usd'] is None for c in cases)


def has_exposure_sensitivity(cases):
    return any((c.get('research_only', {}).get('unvalued_stress') or {}).get('increment') for c in cases)


def _classify(row, result, terms, cases, base, access, cash):
    """Collect independent findings before selecting the disposition of a basket."""
    action, raw, review = result['decision'], row['recovery'], result['recovery']
    impaired = impaired_assets(terms, result['weights'])
    known_empty = cash.get('complete') and cash.get('base') is not None and Decimal(cash['base']) == 0
    blocked = [k for k, v in access.items() if v['status'] == 'BLOCKED']
    missing = [k for k, v in access.items() if v['status'] not in ('VERIFIED', 'BLOCKED')]
    gaps = result['valuation_gaps'] or (cases and not any(c['outcomes'] for c in cases))
    crosses = _open_interval(cases)
    findings = []
    if impaired:
        result['review_existing'] = impaired
        findings.append('IMPAIRED')
    if known_empty:
        findings.append('NO_FREE_CASH')
    elif not base or result.get('sizing_basis') == 'CONDITIONAL':
        findings.append('FUNDING_UNKNOWN')
    findings.extend(k + '_BLOCKED' for k in blocked)
    findings.extend(k + '_' + access[k]['status'] for k in missing)
    if gaps:
        findings.append('VALUATION_UNKNOWN')
    if not cases:
        findings.append('COMPARISON_UNKNOWN')
    if crosses:
        findings.append('RANGE_CROSSES_COST')
    if unknown_exposure(cases):
        findings.append('EXPOSURE_UNKNOWN')
    if cases and all(c.get('risk_value_gaps') for c in cases):
        findings.append('RISK_VALUE_UNKNOWN')
    if cases and all(c['execution_gaps'] for c in cases):
        findings.append('FUNDING_UNKNOWN' if all(set(c['execution_gaps']) == {'funding'} for c in cases)
                        else 'EXECUTION_UNKNOWN')
    review['constraints'] = list(dict.fromkeys(findings))
    if impaired:
        reason = terms.get((review.get('basis') or {}).get('source'), {})
        if (action != 'WAIT' or review['stance'] != 'PAUSED'
                or (reason.get('holding_case') or {}).get('state') != 'IMPAIRED'
                or not set(impaired).intersection(reason.get('assets', ()))):
            raise Conflict('bind WAIT/PAUSED to the damaged holding itself and reassess its existing exposure')
    if action == 'BUY' and (not base or known_empty or blocked or missing):
        raise Conflict('resolve every purchase constraint: ' + ', '.join(review['constraints']))
    if action == 'WAIT' and not (impaired or known_empty or blocked):
        if review['stance'] == 'PAUSED':
            raise Conflict('a pause requires a verified exclusion, not a missing input')
        if review.get('risk_tradeoff'):
            # This ranks incremental risk, not net returns or eligibility.
            return review['stance']
        if gaps or not cases:
            bounds = [c['attribution'].get('paired_net_exits') or c['attribution'].get('bounded_base_change')
                      for c in cases]
            excluded = bounds and all(b and Decimal(b['high']) <= 0 for b in bounds)
            if not excluded and not row.get('exclusion_basis'):
                raise Conflict('missing values leave the decision open unless independent bounds rule out entry')
            if excluded:
                review['upper_bound_excludes_entry'] = True
        elif crosses and not row.get('exclusion_basis'):
            raise Conflict('identify an independent exclusion for the interval crossing cost or leave it open')
        elif not any(c.get('entry_paths') for c in cases):
            review['path_gap'] = decisions._text(raw.get('path_gap'),
                'identify the missing trigger price or repricing assumption and the threshold that changes waiting')
    if impaired:
        assessment = 'IMPAIRED'
    elif action == 'BUY':
        assessment = 'LEFT_ENTRY' if review['stance'] == 'VALUE' else 'CONFIRMED_ENTRY'
    elif action == 'UNRESOLVED':
        assessment = 'UNRESOLVED'
    elif known_empty:
        assessment = 'NO_FREE_CASH'
    elif blocked:
        assessment = 'ACCESS_BLOCKED'
    else:
        assessment = review['stance']
    return assessment


# For change detection these are refinements of the same open
# restriction. They cannot authorize a purchase or imply a return.
UNRESOLVED_LIMITS = {'FUNDING_CONDITIONAL': 'FUNDING_UNKNOWN',
                     'VALUATION_PARTIAL': 'VALUATION_UNKNOWN',
                     'EXPOSURE_SENSITIVITY': 'EXPOSURE_UNKNOWN',
                     'COMPARISON_BEFORE_COSTS': 'COMPARISON_UNKNOWN'}


def comparison_coverage(result, cases):
    """Preserve measurements at adoption even when settlement is unavailable."""
    review = result.get('recovery') or {}
    if not review.get('constraints'):
        return
    entry = result.get('entry_test') or {}
    coverage = Decimal(entry.get('coverage_pct') or 0)
    measured = {}
    if result.get('sizing_basis') == 'CONDITIONAL' and Decimal(result.get('comparison_base') or 0) > 0:
        measured['FUNDING_UNKNOWN'] = 'FUNDING_CONDITIONAL'
    if 0 < coverage < 100 and entry.get('unpriced'):
        measured['VALUATION_UNKNOWN'] = 'VALUATION_PARTIAL'
    if not cases and coverage == 100 and entry.get('unit_only') and entry.get('covered_change'):
        measured['COMPARISON_UNKNOWN'] = 'COMPARISON_BEFORE_COSTS'
    if has_exposure_sensitivity(cases):
        measured['EXPOSURE_UNKNOWN'] = 'EXPOSURE_SENSITIVITY'
    review['constraints'] = [measured.get(code, code) for code in review['constraints']]


def _sizing(review, raw, candidate):
    capacity = candidate['capacity']
    desired = decisions._decimal(raw.get('next_pct', candidate['pct']), 'next measured size as a sensitivity')
    next_case = next((c for c in capacity['next_choices'] if Decimal(c['pct']) == desired), None)
    if not next_case:
        raise Conflict('retain room for another same-size tranche or identify a fundable measured next_pct')
    if desired != Decimal(candidate['pct']):
        review['next_size_reason'] = decisions._text(raw.get('next_size_reason'),
            'why a different next size remains useful after further downside')
    review['sizing'] = {'pct': candidate['pct'], 'amount': candidate['amount'],
                        'existing_change_usd': capacity['existing_change_usd'],
                        'added_change_usd': capacity['added_change_usd'],
                        'combined_change_usd': capacity['combined_change_usd'],
                        'after_reserves': capacity['after_reserves'], 'next': next_case}


def price_gaps(candidate):
    result = {}
    for asset, leg in candidate['leg_values'].items():
        worst = Decimal(leg.get('worst_entry', leg['entry']))
        caps = [Decimal(leg[k]) for k in ('user_limit', 'discount_ceiling') if leg.get(k)]
        if caps and worst > min(caps):
            result[asset] = {'kind': 'HARD' if leg.get('user_limit') and worst > Decimal(leg['user_limit']) else 'LEGACY',
                             'ceiling': decisions._amount_text(min(caps)), 'currency': leg['currency'],
                             'entry': leg['entry'], 'worst': decisions._amount_text(worst)}
        elif leg.get('ideal_price') and Decimal(leg['entry']) > Decimal(leg['ideal_price']):
            over = Decimal(leg['entry']) - Decimal(leg['ideal_price'])
            result[asset] = {'kind': 'IDEAL', 'ceiling': leg['ideal_price'], 'currency': leg['currency'],
                             'entry': leg['entry'], 'overpay_per_unit': decisions._amount_text(over),
                             'overpay_on_net': decisions._amount_text(over * Decimal(leg['net_quantity']))
                             if leg.get('net_quantity') else None}
    return result


def _entry_debit(charges, asset, fill):
    """Paid quote amount and units actually received. Never charge both ways."""
    deduction = (charges.get('received_fees') or {}).get(asset)
    if deduction is not None:
        return Decimal(fill['notional']), Decimal(deduction['net_quantity'])
    return Decimal(fill['notional']) + Decimal(charges['fees_by_asset'][asset]), Decimal(fill['quantity'])


def _fee_in_quote(term, gross):
    fee = max(Decimal(term['minimum']), gross * Decimal(term['rate_pct']) / 100)
    return fee.quantize(Decimal('0.01'), rounding=ROUND_CEILING) if term['currency'] == 'USD' else fee


def terminal_cost(case, asset, return_pct):
    """Invert the same net sale as net_cases for the selected fill, in the valuation unit."""
    leg = case.get('leg_values', {}).get(asset, {})
    fill = case.get('fills', {}).get(asset) or {}
    charges = case.get('charges') or {}
    term = case.get('exit_terms', {}).get(asset)
    if (not fill.get('covered') or not leg.get('entry') or not charges.get('trade_debit')
            or not term or case.get('exit_assumption') != 'SAME_VERIFIED_RATE_AND_FX'):
        return {'gap': 'FILL_OR_COST_UNVERIFIED'}
    conversion = charges.get('conversion') or {}
    if conversion and conversion.get('cost_pct') != '0':
        # The whole order pays this conversion. A fee cannot be assigned
        # independently to each asset without an evidenced allocation.
        return {'gap': 'CONVERSION_COST_ALLOCATION'}
    if (term['currency'] != fill['currency']
            or term['quote_units_per_settlement'] != charges['quote_units_per_settlement'][asset]):
        return {'gap': 'SETTLEMENT_MISMATCH'}
    paid, net = _entry_debit(charges, asset, fill)
    rate = Decimal(term['rate_pct']) / 100
    if (not 0 <= rate < 1 or min(paid, net, Decimal(fill['vwap']), Decimal(leg['entry'])) <= 0
            or (leg.get('net_quantity') is not None and net != Decimal(leg['net_quantity']))):
        return {'gap': 'INCONSISTENT_NET_QUANTITY_OR_RATE'}

    def price(pct):
        # To retain T after exit, gross is T+fee with fee >= (T+fee)*rate.
        # Charge any minimum and cent rounding under the original venue terms.
        with localcontext() as ctx:
            ctx.rounding = ROUND_CEILING
            target = paid * (1 + pct / 100)
            fee = _fee_in_quote(term, target / (1 - rate))
            value = (target + fee) / net
            if fill['currency'] != leg['currency']:
                value *= Decimal(leg['entry']) / Decimal(fill['vwap'])
            return decisions._amount_text(value)

    return {'currency': leg['currency'], 'exit_assumption': case['exit_assumption'],
            'break_even_after_fees': price(Decimal(0)),
            'minimum_terminal_value': price(return_pct) if return_pct else None}


def exit_cost(terms, proceeds):
    """Gross proceeds and returned fee are in the same original settlement currency."""
    total = Decimal(0)
    for asset, gross in proceeds.items():
        if gross <= 0:
            continue
        term = terms[asset]
        fx = Decimal(term['quote_units_per_settlement'])
        total += _fee_in_quote(term, gross * fx) / fx
    return total


def rolled_discount(case, previous_amount, matched):
    """Use the same net units, new exit date, current FX and exit fees on both sides of the price comparison."""
    proceeds = {}
    scenario = case['supported_case'].lower()
    for asset, units in matched['net_units'].items():
        leg = case['leg_values'][asset]
        fx = Decimal(case['fills'][asset]['vwap']) / Decimal(leg['entry'])
        settlement = Decimal(case['exit_terms'][asset]['quote_units_per_settlement'])
        proceeds[asset] = Decimal(units) * Decimal(leg[scenario]) * fx / settlement
    net = sum(proceeds.values()) - exit_cost(case['exit_terms'], proceeds)
    return {side + '_edge_pct': decisions._amount_text(
            100 * (net - Decimal(matched[side + '_debit'])) / Decimal(previous_amount))
            for side in ('previous', 'current')}


def net_cases(case, fees, funds, currency):
    """Cost an exit of the net units at each terminal value. No second debit of the entry fee."""
    charges = case.get('charges') or {}
    result, after = {}, {}
    if not fees or 'trade_debit' not in charges or not case['depth_covers_size']:
        return
    legs = case['leg_values']
    terms = {a: {**{k: fees['legs'][a][k] for k in ('minimum', 'rate_pct', 'currency')},
                 'quote_units_per_settlement': charges['quote_units_per_settlement'][a]} for a in legs}
    case['exit_terms'] = terms
    ranges = {}
    for name, profit in case['outcomes'].items():
        proceeds, lower, upper = {}, {}, {}
        for asset, leg in legs.items():
            estimation = leg.get(name.lower())
            if estimation is None or not leg.get('net_quantity'):
                break
            fill = case['fills'][asset]
            # Convert via the same verified VWAP pair used in the valuation.
            quote = Decimal(fill['vwap']) / Decimal(leg['entry'])
            factor = Decimal(leg['net_quantity']) * quote / Decimal(terms[asset]['quote_units_per_settlement'])
            proceeds[asset] = factor * Decimal(estimation)
            key = name.lower()
            if name == 'HOLDING_RISK':
                key = 'base' if leg['state'] == 'INTACT' else 'risk_value'
            band = leg.get('ranges', {}).get(key) or {}
            lower[asset] = factor * Decimal(band.get('low', estimation))
            upper[asset] = factor * Decimal(band.get('high', estimation))
        else:
            exit_fee = exit_cost(terms, proceeds)
            result[name] = decisions._amount_text(exit_fee)
            after[name] = decisions._amount_text(Decimal(profit) - exit_fee)
            bounds = case.get('return_ranges_pct', {}).get(name)
            if bounds:
                ranges[name] = {side: decisions._amount_text(
                    Decimal(bounds[side]) - 100 * exit_cost(terms, values) / Decimal(case['amount']))
                    for side, values in (('low', lower), ('high', upper))}
    case['return_ranges_after_exit_pct'] = ranges
    case.update(exit_cost=result, net_after_exit=after, exit_assumption='SAME_VERIFIED_RATE_AND_FX')
    if 'ADVERSE' in after:
        usd = (funds.get('valuation_fx', {}).get(currency) or {}).get('price_usd')
        if usd:
            pressure = Decimal(after['ADVERSE']) * Decimal(usd)
            case['adverse_change_usd'] = decisions._amount_text(pressure)
            case['adverse_change_cash'] = after['ADVERSE']
            held = case['existing_forward_adverse']['change_usd']
            if held is not None:
                case['combined_forward_adverse_change_usd'] = decisions._amount_text(Decimal(held) + pressure)
    if after:
        residual = any(leg.get('state') == 'OPEN_RISK' for leg in case['leg_values'].values())
        supported = 'HOLDING_RISK' if residual else 'BASE'
        if supported in after:
            gain = Decimal(after[supported])
            case['supported_case'] = supported
            case['supported_edge_pct'] = decisions._amount_text(100 * gain / Decimal(case['amount']))
            case['remaining_fee_room'] = after[supported]
            basis = sum(Decimal(v) for v in case['added_exposure'].values())
            if basis + gain > 0:
                case['terminal_decline_to_break_even_pct'] = decisions._amount_text(100 * gain / (basis + gain))


def cost_after_purchase(case, positions, funds, currency):
    """Hypothetical cost bridge only. Never move the ledger or fill in unknown old cost."""
    charges = case.get('charges') or {}
    if not charges.get('trade_debit'):
        return {}
    fx = (funds.get('valuation_fx', {}).get(currency) or {}).get('price_usd')
    if not fx:
        return {}
    result = {}
    for asset, fill in case.get('fills', {}).items():
        if not fill.get('covered'):
            continue
        paid, net = _entry_debit(charges, asset, fill)
        rate = Decimal(charges['quote_units_per_settlement'][asset])
        cost = paid / rate * Decimal(fx)
        if not net:
            continue
        row = {'net_quantity': decisions._amount_text(net), 'added_cost_usd': decisions._amount_text(cost),
               'batch_unit_cost_usd': decisions._amount_text(cost / net)}
        held = positions.get(asset, {})
        q = held.get('quantity')
        if charges.get('conversion'):
            row['gap'] = 'CONVERSION_COST_ALLOCATION'
        elif q is not None and not Decimal(q):
            row['new_average_usd'] = row['batch_unit_cost_usd']
        elif (q and held.get('open_cost_usd') is not None and Decimal(q) == Decimal(held.get('priced_cost_quantity') or 0)
              and held.get('cost_through') == held.get('quantity_as_of') and not held.get('gap')):
            old = Decimal(held['open_cost_usd'])
            row.update(old_average_usd=decisions._amount_text(old / Decimal(q)),
                       new_average_usd=decisions._amount_text((old + cost) / (Decimal(q) + net)))
        else:
            row['gap'] = 'EXISTING_COST_INCOMPLETE'
        result[asset] = row
    return result


def loss_comparison(cases, raw):
    """Review-specific joint loss capacity, not a fixed percentage or a second cash reserve."""
    proposed = raw.get('loss_capacity')
    if proposed is None:
        return None
    if not isinstance(proposed, dict):
        raise ValueError('state the measured joint loss capacity and its basis')
    lower = decisions._decimal(proposed.get('lower_usd'), 'supported lower loss capacity in USD')
    upper = decisions._decimal(proposed.get('upper_usd', proposed.get('lower_usd')), 'upper loss capacity in USD')
    if upper < lower:
        raise ValueError('order the lower and upper supported loss capacities')
    reason = decisions._text(proposed.get('basis'), 'derive loss capacity from dated funds, holdings and common stress')
    supported = []
    for case in cases:
        capacity = case['capacity']
        if capacity.get('joint_loss_usd') is None:
            continue
        first = Decimal(capacity['joint_loss_usd'])
        for nxt in capacity['next_choices']:
            if nxt['combined_change_usd'] is None:
                continue
            loss = max(first, -Decimal(nxt['combined_change_usd']))
            nxt.update(loss_room_usd=decisions._amount_text(lower - loss),
                       risk_status='SUPPORTED' if loss <= lower else 'CONDITIONAL' if loss <= upper else 'EXCEEDS_CAPACITY')
        if (not case.get('execution_gaps') and case.get('supported_edge_pct') and Decimal(case['supported_edge_pct']) > 0
                and not any(x['kind'] != 'IDEAL' for x in case.get('price_gaps', {}).values())
                and any(n.get('risk_status') == 'SUPPORTED' and (n.get('settlement_room') is None
                        or Decimal(n['settlement_room']) >= 0) for n in capacity['next_choices'])):
            supported.append(case['amount'])
    return {'lower_usd': decisions._amount_text(lower), 'upper_usd': decisions._amount_text(upper),
            'basis': reason, 'supported_amounts': supported}


def missing_risk_value(value, asset, at):
    """An open risk belongs to the current valuation, independent of a tradable quote."""
    estimate = value.get('holding_estimate') or {}
    return (estimate.get('asset') == asset and (value.get('holding_case') or {}).get('state') == 'OPEN_RISK'
            and estimate.get('risk_value') is None and not trading_entry.expired_value(estimate, at))


def holding_value_review(valuations, at):
    """Show the public analyst what is still unpriced before any account is bound."""
    missing, residual = {}, {}
    for name, value in valuations.items():
        if not value.get('holding_case'):
            continue
        estimate = value.get('holding_estimate')
        if not estimate:
            missing[name] = value.get('holding_value_gap')
        elif trading_entry.expired_value(estimate, at):
            missing[name] = '估值有效期或原检查点已到，须按新证据重估基准和压力情景。'
        elif estimate.get('asset') and missing_risk_value(value, estimate['asset'], at):
            # Preserve the valuation key, product and units. A listed share
            # and its token can be affected by the same risk at different values.
            residual[name] = {key: estimate[key] for key in (
                'asset', 'currency', 'horizon', 'horizon_days', 'checkpoint', 'valid_until',
                'base', 'base_method', 'adverse', 'ranges') if key in estimate}
    review = {}
    if missing:
        review['holding_values_to_assess'] = missing
    if residual:
        review['holding_risk_values_to_assess'] = residual
    return review


def conditional_requirements(candidate, loss):
    """The economic author still chooses the basis, next size and loss budget."""
    capacity = candidate['capacity']
    outcomes = candidate.get('outcomes') or {}
    reasons = []
    if not outcomes or Decimal(outcomes['BASE']) <= 0:
        reasons.append('BASE_NOT_POSITIVE' if outcomes else 'MISSING_VALUE_RANGE')
    if candidate.get('supported_edge_pct') is not None and Decimal(candidate['supported_edge_pct']) <= 0:
        reasons.append('INSUFFICIENT_EDGE')
    if any(v['kind'] != 'IDEAL' for v in price_gaps(candidate).values()):
        reasons.append('PRICE_LIMIT')
    choices = [c['pct'] for c in capacity['next_choices'] if c.get('risk_status') != 'EXCEEDS_CAPACITY']
    if not choices:
        reasons.append('NO_NEXT_TRANCHE')
    if not (candidate['execution_gaps'] or candidate.get('risk_value_gaps') or not loss
            or capacity['combined_change_usd'] is None
            or any(n.get('risk_status') == 'CONDITIONAL' for n in capacity['next_choices'])):
        reasons.append('NO_REMAINING_EXECUTION_OR_RISK_GAP')
    return {'blocked_by': reasons, 'next_pct': choices, 'requires': ['UNRESOLVED', 'value_basis', 'size_reason']}


def validate_sizes(db, row, result, terms, cases, pct, base, at, *, access, cash):
    action = result['decision']
    raw = row['recovery']
    result['recovery']['assessment'] = _classify(row, result, terms, cases, base, access, cash)
    loss = loss_comparison(cases, raw)
    if loss is not None:
        result['recovery']['loss_capacity'] = loss
    risks = {a for c in cases for a in c.get('risk_value_gaps', ())}
    if not cases:
        risks = {a for a in result['weights'] if any(missing_risk_value(v, a, at) for v in terms.values())}
    if risks:
        result['recovery']['risk_value_gaps'] = sorted(risks)
    if result['recovery']['assessment'] == 'IMPAIRED' and 'conditional_pct' in raw:
        raise Conflict('first restore the damaged holding thesis before pricing a new tranche')
    if base and action == 'UNRESOLVED' and not cases and result['recovery']['assessment'] != 'IMPAIRED':
        # A pause on the account can coexist with a useful comparison. An
        # old result copied into recovery does not measure today's budget.
        derived = {'missing_exit', 'partial_comparison_pct', 'benchmark_pct', 'conditional', 'comparison', 'sizing'}
        if derived.intersection(raw):
            raise Conflict('recalculate the current basket from books or sizes; omit previous recovery outputs. '
                           'For spot_comparisons use trading.book_quote {basket} then preview with its topup_comparison')
        if any(any((v.get('holding_estimate') or {}).get(k) for k in ('discount_ceiling', 'ideal_price'))
               for v in terms.values()):
            raise Conflict('test a measured conditional amount or account for the missing prices on the candidate')
        result['recovery']['path_gap'] = decisions._text(
            raw.get('path_gap'), 'compare this funded basket with current books or sizes (pct, cost_pct, cost_basis). '
            'For spot_comparisons use trading.book_quote {basket} then preview with its topup_comparison. '
            'A pause or missing terminal value still allows a break-even test. If pricing itself is unavailable, '
            'a specific recovery.path_gap explaining why even a reference size cannot be measured')
    if 'conditional_pct' in raw:
        trial = decisions._decimal(raw['conditional_pct'], 'economically preferred size awaiting execution evidence')
        candidate = next((c for c in cases if Decimal(c['pct']) == trial), None)
        if not candidate or action != 'UNRESOLVED' or not result['recovery'].get('basis'):
            raise Conflict('conditional_pct requires a measured UNRESOLVED amount and an independent recovery basis')
        requirements = conditional_requirements(candidate, loss)
        if requirements['blocked_by']:
            raise Conflict('recovery.conditional_pct ' + str(candidate['pct']) + '% conditional sizing unavailable: '
                           + ', '.join(requirements['blocked_by']))
        _sizing(result['recovery'], raw, candidate)
        if result['recovery']['sizing']['next'].get('risk_status') == 'EXCEEDS_CAPACITY':
            raise Conflict('the selected next tranche exceeds the stated loss capacity')
        result['recovery']['conditional'] = {'pct': candidate['pct'], 'amount': candidate['amount'],
                                              'risk_value_gaps': candidate.get('risk_value_gaps', []),
                                              'execution_gaps': candidate['execution_gaps'],
                                              'price_gaps': price_gaps(candidate),
                                              'exposure_gaps': candidate['capacity']['existing_gaps'],
                                              'size_reason': decisions._text(row.get('size_reason'),
                                                  'why this conditional size fits a second decline and the next tranche')}
    if (action == 'WAIT' and not result['recovery'].get('risk_tradeoff')
            and result['recovery']['assessment'] not in ('IMPAIRED', 'NO_FREE_CASH', 'ACCESS_BLOCKED')):
        if not cases and not row.get('exclusion_basis'):
            raise Conflict('measure a small alternative before waiting, or identify the unresolved comparison')
        incomplete = result['valuation_gaps'] or (cases and not any(c['outcomes'] for c in cases))
        if (incomplete or _open_interval(cases) or not cases) and not result['recovery'].get('upper_bound_excludes_entry'):
            result['exclusion_basis'] = decisions._ranking_basis(db, terms, row.get('exclusion_basis'), at, field='exclusion_basis')
            result['recovery']['gap_effect'] = decisions._text(
                raw.get('gap_effect'), 'bound the missing contribution or show why it cannot change this choice')
    if action in ('BUY', 'WAIT') and cases and result['recovery']['assessment'] != 'IMPAIRED':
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
        selected = next((c for c in cases if action == 'BUY' and Decimal(c['pct']) == pct), None)
        if selected and other and (selected['horizon'], selected.get('horizon_days')) != (other['horizon'], other.get('horizon_days')):
            raise Conflict('use the same horizon when comparing the best two allocations')
        # Both legs start with the same budget. Idle cash stays at par and any carry is shown separately.
        chosen_net = (selected or {}).get('net_after_exit', {})
        other_net = (other or {}).get('net_after_exit', {})
        common = chosen_net.keys() if not other else other_net.keys() if not selected else chosen_net.keys() & other_net.keys()
        if common:
            comparison['net_advantage_by_case'] = {
                name: decisions._amount_text(Decimal(chosen_net.get(name, 0)) - Decimal(other_net.get(name, 0)))
                for name in sorted(common)}
            comparison['horizon'] = (selected or other)['horizon']
        result['recovery']['comparison'] = comparison
    if action == 'BUY':
        selected = next((c for c in cases if Decimal(c['pct']) == pct), None)
        if (selected is None or not selected['net_returns_pct'] or selected['adverse_change_cash'] is None
                or not selected['depth_covers_size'] or selected['execution_gaps']):
            raise Conflict('measure the chosen basket’s value, adverse outcome, costs and executable size')
        if selected['capacity']['combined_change_usd'] is None:
            raise Conflict('give a conditional size until the existing exposure and joint loss can be assessed')
        if not selected['capacity']['next_choices']:
            raise Conflict('retain capacity for at least one measured follow-up')
        if len(cases) < 2 and selected.get('trade_band', {}).get('largest_with_minimum_next') != selected['amount']:
            raise Conflict('compare the minimum viable order and a distinct larger lot or its binding limit')
        _sizing(result['recovery'], raw, selected)
        follow = result['recovery']['sizing']['next']
        if not loss or follow.get('risk_status') != 'SUPPORTED':
            raise Conflict('reduce the size or give a conditional amount until both losses fit the supported range')
        if follow.get('settlement_room') is None or Decimal(follow['settlement_room']) < 0:
            raise Conflict('retain the actual funding currency for the measured follow-up')
        if not selected.get('net_after_exit') or selected.get('supported_edge_pct') is None:
            raise Conflict('measure the complete basket net of entry, FX and a priced exit')
        floor = decisions._decimal(raw.get('minimum_edge_pct'), 'minimum group discount after fees')
        if floor <= 0 or Decimal(selected['supported_edge_pct']) < floor:
            raise Conflict('the evidenced whole-basket discount must cover remaining uncertainty and costs')
        result['recovery'].update(minimum_edge_pct=decisions._amount_text(floor), supported_case=selected['supported_case'],
                                  edge_pct=selected['supported_edge_pct'], discount_basis=decisions._text(
                                      raw.get('discount_basis'), 'why the measured group discount compensates the remaining risks'))
        if selected.get('risk_value_gaps'):
            raise Conflict('price the remaining material holding risk before advising a new purchase')
        deviations = selected.get('price_gaps') or price_gaps(selected)
        if any(v['kind'] != 'IDEAL' for v in deviations.values()):
            raise Conflict('a hard or unresolved legacy ceiling applies to both entry paths')
        if deviations:
            result['recovery']['above_ideal'] = deviations
            result['recovery']['basket_tradeoff'] = decisions._text(raw.get('basket_tradeoff'),
                'compare excess paid over research targets with retaining those legs in cash at original weights')
        if not any(c.get('entry_paths') for c in cases):
            result['recovery']['path_gap'] = decisions._text(raw.get('path_gap'),
                'why the later quote cannot be estimated and what would reverse early participation')
        result['size_reason'] = decisions._text(row.get('size_reason'), 'why this amount fits existing exposure and waiting risk')
        smaller = [c for c in cases if Decimal(c['pct']) < pct]
        result['increment_over_smaller'] = [incremental_outcomes(c, selected) for c in smaller]
        bigger = next((c for c in cases if Decimal(c['pct']) > pct), None)
        result['recovery']['scale_up'] = ({
            'amount': bigger['amount'], 'increment': incremental_outcomes(selected, bigger),
            'combined_change_usd': bigger['capacity']['combined_change_usd'],
            'two_batch_loss_usd': bigger['capacity'].get('minimum_two_batch_loss_usd'),
            'reason': decisions._text(raw.get('scale_up_reason'), 'why forgo the next larger measured size')}
            if bigger else {'limit': selected.get('trade_band'), 'reason': result['size_reason']})
    if action == 'WAIT' and base is None and not result['recovery'].get('risk_tradeoff'):
        raise Conflict('mark funding unresolved when there is no confirmed spendable lower bound')
