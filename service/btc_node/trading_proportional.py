"""Size whole-basket additions against one dated, reconciled stablecoin balance."""
from decimal import Decimal, ROUND_DOWN

from . import trading_comparison, trading_decisions as decisions, trading_entry, trading_topup as topup, trading_recovery
from .codec import Conflict, encode, fingerprint, millis
from .trading_accounts import COMMON_EXPOSURES, STABLE_POOL, marginal_cash_yield

BASKET_NAMES = {'basket-557f70cff0106ce45574': 'BTC／BNB 组', 'basket-bbb31e53212abf64dfd4': '美股与黄金组',
                'basket-bstocks': '科技股票代币组'}


def amount_text(value):
    return None if value is None else decisions._amount_text(value)


def percent(raw):
    value = decisions._decimal(raw, 'share of available top-up cash in percent')
    if not 0 < value <= 100:
        raise ValueError('a proposed positive allocation must be within 100% of available cash')
    return value


def budget(base, pct):
    return (base * pct / 100).quantize(Decimal('0.01'), rounding=ROUND_DOWN)


def capital(funds, prior, at, additions=None):
    issued = dict(prior.get('issued', {}))
    assignments = topup.settlement_refs(funds, issued, prior.get('settlements', {}), additions)
    settled = topup.settled_amounts(funds, issued, assignments, cap_at_advice=True)
    encumbered = {}
    for key, item in issued.items():
        unit = item.get('funding_unit', item['currency'])
        encumbered[unit] = encumbered.get(unit, Decimal(0)) + Decimal(item['amount']) - settled[key]
    pending = sum(encumbered.values(), Decimal(0))
    pool = funds.get('pool', {})
    committed = pending + Decimal(pool.get('monthly_pending', '0'))
    dates = topup.cash_forecast(funds, committed, Decimal(0), at) if pool.get('scheduled_dates') and pool.get('eligible') is not None else None
    base = None
    if dates and len(dates) >= 2:
        today = Decimal(pool['eligible']) - committed
        base = max(Decimal(0), min(today, *(Decimal(row['balance']) for row in dates)))
    return {'base': amount_text(base), 'eligible': pool.get('eligible'), 'complete': pool.get('complete', False),
            'balance_as_of': pool.get('balance_as_of'), 'after_contributions': dates,
            'pending_topups_by_currency': {u: amount_text(x) for u, x in encumbered.items()},
            'pending_topups': amount_text(pending), 'pending_monthly': pool.get('monthly_pending', '0')}, issued, assignments


def value_gaps(terms, basket):
    gaps = {}
    for asset in basket['weights']:
        values = [v for v in terms.values() if asset in v.get('assets', ())]
        if not any((v.get('holding_estimate') or {}).get('asset') == asset for v in values):
            gaps[asset] = next((v['holding_value_gap'] for v in values if v.get('holding_value_gap')),
                               '缺少对应产品的独立持有期估值')
    return gaps


def observed_books(db, raw, basket, terms, at, market, run_ref):
    if not isinstance(raw, dict) or raw.keys() - basket['weights'].keys():
        raise ValueError('quote only constituents of this basket')
    books = {}
    for asset, observation in raw.items():
        valuation = next((v for v in terms.values() if asset in v.get('assets', ())), {})
        books[asset] = {'offer': trading_entry.ask(db, observation, valuation, asset, at, 0,
                                                   execution_basis={'market': market, 'run': run_ref})}
    return books


def route_margins(lower, higher):
    margins = []
    if lower.get('horizon_days') != higher.get('horizon_days'):
        return margins
    for route in higher.get('cash_routes', ()):
        for prior in lower.get('cash_routes', ()):
            starts = set(prior.get('first_units', prior['legs'])) & set(route.get('first_units', route['legs']))
            shared = prior['legs'].keys() & route['legs'].keys()
            if not starts or not shared or any(prior['as_of'][u] != route['as_of'][u] for u in shared):
                continue
            margins.append({'legs': list(route['legs']), 'smaller_legs': list(prior['legs']), 'first_units': sorted(starts),
                            'smaller_pct': lower['pct'], 'rate_types': [prior['rate_type'], route['rate_type']],
                            'advantage': {k: amount_text(Decimal(v) - Decimal(prior['advantage'][k]))
                                          for k, v in route['advantage'].items() if k in prior['advantage']}})
    return margins


def size_cases(funds, basket, terms, cash, at, sizes, *, offer=None, offered_pct=None, books=None, decision_case=None, fees=None, recovery=False):
    if not isinstance(sizes, list):
        raise ValueError('supply candidate sizes as a list of {pct,cost_pct,cost_basis}')
    if not sizes:
        return []
    if cash['base'] is None or 'cost_account' not in funds:
        raise Conflict('a measured size needs confirmed spendable cash and the bound account')
    base = Decimal(cash['base'])
    pending = Decimal(cash['pending_topups']) + Decimal(cash['pending_monthly'])
    cases = []
    amounts = set()
    quotes = {**(books or {}), **(offer or {}).get('legs', {})}
    model = fees or (offer or {}).get('fee_terms')
    for item in sizes:
        if not isinstance(item, dict):
            raise ValueError('each size needs its percentage and cost estimate')
        pct = percent(item.get('pct'))
        amount = budget(base, pct)
        if amount <= 0 or amount in amounts:
            raise ValueError('compare distinct positive amounts after rounding the shares of cash')
        amounts.add(amount)
        charges = trading_entry.size_cost(model, amount, basket['weights'], funds) if model else None
        cost = Decimal(charges['cost_pct']) if charges else decisions._decimal(item.get('cost_pct'), 'cost percentage at this size')
        item = {**item, 'cost_pct': amount_text(cost), 'charges': charges}
        decisions._text(item.get('cost_basis'), 'execution cost basis at this size')
        proof = offer if pct == offered_pct else None
        invested = amount * (1 - cost / 100)
        price_legs = {a: {**leg, 'fill': trading_entry.order_fill(leg['offer'], invested, basket['weights'][a],
                                                                  funds, basket['currency'])}
                      for a, leg in quotes.items()}
        if charges:
            charges = trading_entry.quoted_charges(charges, model, {a: l['fill'] for a, l in price_legs.items()}, amount)
            cost = Decimal(charges['cost_pct'])
            item.update(cost_pct=charges['cost_pct'], charges=charges)
        if proof and Decimal(proof['cost_pct']) != cost:
            raise Conflict('the execution comparison and size must use the same trading costs')
        view = topup.compare_sizes(funds, basket, amount, terms, pending, at, item, comparison=proof,
                                   quote_amount=amount, amounts=(amount,), risk_adjusted=True, price_legs=price_legs,
                                   decision_case=decision_case, recovery=recovery)
        row = view['scenarios'][0]
        depth = (price_legs.keys() == basket['weights'].keys() and all(l['fill']['covered'] for l in price_legs.values())
                 if price_legs else None)
        cases.append({**row, 'pct': amount_text(pct), 'cost_pct': amount_text(cost), 'cost_basis': item['cost_basis'],
                      'estimated_cost': amount_text(amount * cost / 100),
                      'charges': charges, 'fee_basis': {a: f['scope'] for a, f in model['legs'].items()} if model else 'ESTIMATE',
                      'decision_case': view['decision_case'], 'net_returns_pct': view['net_returns_pct'],
                      'leg_values': view['leg_values'], 'fills': {a: leg['fill'] for a, leg in price_legs.items()},
                      'price_basis': view['price_basis'], 'price_as_of': view['marks_as_of'], 'depth_covers_size': depth,
                      **({'delay_value_gaps': view['delay_value_gaps'], 'return_ranges_pct': view['return_ranges_pct']} if recovery else
                         {'cash_order': view['cash_order'][row['amount']]}),
                      'horizon': view['common_horizon'],
                      'horizon_days': view['horizon_days'], 'net_basket_return_pct': view['net_basket_return_pct'],
                      'group_cost_gaps': view['group_cost_gaps'], 'valuation_gaps': view['valuation_gaps']})
    cases.sort(key=lambda row: Decimal(row['pct']))
    for lower, higher in zip(cases, cases[1:]):
        higher['increment_over_smaller'] = ([trading_recovery.incremental_outcomes(lower, higher)] if recovery
                                           else route_margins(lower, higher))
    return cases


def compare_entries(request, cases, funds, basket, terms, cash, at, books, fees, offer):
    """Explore different uses of the same capital. No candidate enters the allocation or issued ledger."""
    weights = basket['weights']
    model = fees or (offer or {}).get('fee_terms')
    quotes = {**books, **(offer or {}).get('legs', {})}
    for case in cases:
        case['attribution'] = trading_comparison.contributions(case, weights)
        # A priced economic alternative is useful even if its order cannot yet be verified.
        limits = {}
        for asset in weights:
            leg = quotes.get(asset, {}).get('offer', {})
            fee = (model or {}).get('legs', {}).get(asset, {})
            gaps = []
            if not leg:
                gaps.append('BOOK')
            elif not case['fills'][asset]['covered']:
                gaps.append('DEPTH_OR_LOT')
            if leg and not leg.get('filters', {}).get('LOT_SIZE'):
                gaps.append('ORDER_RULES')
            if leg.get('currency') == 'USD' and not leg.get('session_verified'):
                gaps.append('SESSION')
            if fee.get('scope') not in ('MAIN', 'PUBLISHED_CEILING'):
                gaps.append('FEE')
            if gaps:
                limits[asset] = gaps
        case['execution_gaps'] = limits
    trading_comparison.cash_alternatives(cases, weights)
    trading_comparison.compare_paths(cases, request.get('paths', []))
    research = request.get('research')
    if research is None:
        return
    if (not cases or not isinstance(research, dict) or research.keys() - {'discounted_assets', 'new_weights', 'basis'}
            or not (research.get('discounted_assets') or research.get('new_weights'))):
        raise ValueError('compare research allocations against a measured policy size')
    basis = decisions._text(research.get('basis'), 'relative value and existing exposure behind the research choice')
    keep = research.get('discounted_assets')
    if keep is not None and (not isinstance(keep, list) or not keep or not all(isinstance(a, str) for a in keep)
                             or len(keep) != len(set(keep)) or not set(keep) < weights.keys()):
        raise ValueError('identify the discounted subset of this basket once per asset')
    proposed = research.get('new_weights')
    if proposed is not None:
        if not isinstance(proposed, dict) or not proposed or not proposed.keys() <= weights.keys():
            raise ValueError('research weights apply to current basket members only')
        proposed = {a: amount_text(percent(w)) for a, w in proposed.items()}
        if sum(Decimal(w) for w in proposed.values()) != 100 or all(
                Decimal(proposed.get(a, '0')) == Decimal(w) for a, w in weights.items()):
            raise ValueError('compare a distinct allocation of 100 percent of new money')
    for case in cases:
        trial = case.setdefault('research_only', {})
        trial['basis'] = basis
        if keep:
            trial['discounted'] = trading_comparison.leave_cash(case, keep)
        if not proposed:
            continue
        trial['reweighted'] = alternative = {'weights': proposed, 'status': 'UNPRICED'}
        if not model or not proposed.keys() <= quotes.keys():
            continue
        # Re-quote every proposed order including lot sizes, minimum fees, FX and depth.
        try:
            candidate, = size_cases(funds, {**basket, 'weights': proposed}, terms, cash, at,
                                    [{'pct': case['pct'], 'cost_basis': case['cost_basis']}],
                                    books={a: quotes[a] for a in proposed}, decision_case=case['decision_case'],
                                    fees={**model, 'legs': {a: model['legs'][a] for a in proposed}}, recovery=True)
        except Conflict as exc:
            alternative['gap'] = str(exc)
            continue
        if not trading_comparison.same_horizon(case, candidate):
            alternative['gap'] = 'No common valuation checkpoint'
            continue
        alternative.update(attribution=trading_comparison.contributions(candidate, proposed),
                           outcomes=candidate['outcomes'], fills=candidate['fills'], charges=candidate['charges'],
                           depth_covers_size=candidate['depth_covers_size'], valuation_gaps=candidate['valuation_gaps'])
        if candidate['depth_covers_size'] and candidate['outcomes']:
            alternative['status'] = 'SCENARIO'


def preview(db, policy, selected, market, previous, at, request, run_ref):
    prior = (previous or {}).get('payload', {}).get('result', {}).get('topup', {})
    funds = policy.get('planning_funds', {})
    cash, _, _ = capital(funds, prior, at, request.get('settlements'))
    baskets = policy['baskets']
    recovery = policy['inputs'].get('opportunity_basis') == 'DISCOUNT_RECOVERY'
    result = {'cash': cash, 'market': market, 'account_basis': policy.get('account_view', {}).get('basis'),
              'baskets': {key: {**basket, 'valuation_gaps': value_gaps(topup.basket_valuations(selected, basket), basket)}
                          for key, basket in baskets.items()}}
    if recovery:
        result.update(opportunity_basis='DISCOUNT_RECOVERY', previous_groups=prior.get('groups', {}),
                      resolved_tests={k: trading_recovery.reviewed_wait(db, previous, g.get('recovery', {}), at)
                                      for k, g in prior.get('groups', {}).items()})
    fields = {'basket', 'sizes', 'pct', 'basket_comparison', 'books', 'fees', 'decision_case', 'settlements'}
    if not request.keys() <= (fields | {'research', 'paths'} if recovery else fields):
        raise ValueError('use basket and percentage sizes under the proportional policy')
    if not request.get('basket'):
        if request.keys() - {'settlements'}:
            raise ValueError('choose a basket to compare its percentage sizes')
        return result
    group = request['basket']
    if group not in baskets:
        raise ValueError('choose an active whole basket')
    basket = baskets[group]
    terms = topup.basket_valuations(selected, basket)
    offer = offered_pct = None
    if request.get('basket_comparison'):
        offered_pct = percent(request.get('pct'))
        if cash['base'] is None or not budget(Decimal(cash['base']), offered_pct):
            raise Conflict('no confirmed cash for this offer')
        comparison = {**request['basket_comparison'], 'decision_case': request.get('decision_case', 'HOLDING_RISK')}
        offer = trading_entry.basket_value(db, comparison, basket['weights'], terms, at, 0, {},
                                           funds, basket['currency'], budget(Decimal(cash['base']), offered_pct),
                                           execution_basis={'market': market, 'run': run_ref}, require_positive=False, cash_budget=True, recovery=recovery)
    books = observed_books(db, request.get('books', {}), basket, terms, at, market, run_ref)
    fees = trading_entry.fee_terms(db, request.get('fees'), basket['weights'], funds, basket['currency'], at,
                                   execution_basis={'market': market, 'run': run_ref})
    cases = size_cases(funds, basket, terms, cash, at, request.get('sizes', []), offer=offer, offered_pct=offered_pct,
                       books=books, decision_case=request.get('decision_case'), fees=fees, recovery=recovery)
    if recovery:
        if offer and fees and offer.get('fee_terms') != fees:
            raise Conflict('use the same fees for preview and adoption')
        compare_entries(request, cases, funds, basket, terms, cash, at, books, fees, offer)
    if offered_pct and not any(Decimal(c['pct']) == offered_pct for c in cases):
        raise ValueError('include the quoted percentage in the size comparison')
    return {**result, 'basket': group, 'cases': cases, 'basket_comparison': offer}


def previous_watch(prior, group):
    if 'groups' in prior:
        return (prior['groups'].get(group) or {}).get('watch')
    watch = prior.get('watch') or {}
    if watch.get('basket') == group and prior.get('entry_recorded_at') and prior.get('weights') and prior.get('currency'):
        return {**watch, 'weights': prior['weights'], 'currency': prior['currency'], 'registered_at': prior['entry_recorded_at']}


def registered_watch(db, group, basket, raw, prior, terms, at):
    fields = {'id', 'entry', 'cancel_when', 'valid_through'}
    if isinstance(raw, dict) and prior and all(raw[k] == prior.get(k) for k in raw.keys() - fields):
        raw = {k: v for k, v in raw.items() if k in fields}
    if not isinstance(raw, dict) or set(raw) != fields:
        raise ValueError('give the opportunity id, economic entry, cancellation and expiry for this group')
    key = decisions._text(raw['id'], 'opportunity identity')
    cancel = decisions._text(raw['cancel_when'], 'economic invalidation of the opportunity')
    if millis(raw['valid_through']) <= millis(at):
        raise Conflict('renew or withdraw the expired basket opportunity')
    same = (prior and prior['id'] == key and prior['entry'] == raw['entry'] and prior['cancel_when'] == cancel and
            prior['weights'] == basket['weights'] and prior['currency'] == basket['currency'] and
            millis(prior['valid_through']) > millis(at))
    entry = prior['entry'] if same else topup.entry_terms(db, raw['entry'], terms, basket, at)
    if entry['source'] not in terms:
        raise Conflict('reassess this watch against a current valuation of its own product')
    registered_at = prior['registered_at'] if same else at
    if entry['measure'] == 'MARKET_CONDITION':
        from .entities import Entities
        from .codec import stamp
        from datetime import datetime, timezone
        check = terms[entry['source']].get('conditions', {}).get(entry['condition_id'], {})
        if check.get('origin') != entry['origin'] or check.get('criterion') != entry['criterion']:
            raise Conflict('renew the basket watch for the currently adopted public condition')
        origin = decisions._bound_record(Entities(db), entry['origin'])
        original_value = origin['payload']['result'].get('valuations', {}).get(entry['source'].removeprefix('valuation/'), {})
        if (entry['asset'] in original_value.get('assets', [entry['source'].removeprefix('valuation/')])
                and entry['condition_id'] in original_value.get('condition_ids', ())):
            established = max(origin['known_ms'], origin['recorded_ms'])
            registered_at = stamp(datetime.fromtimestamp(established / 1000, timezone.utc))
    return {'basket': group, 'id': key, 'entry': entry, 'weights': basket['weights'], 'currency': basket['currency'],
            'cancel_when': cancel, 'valid_through': raw['valid_through'], 'registered_at': registered_at}


def verify_buy(db, basket, terms, funds, market, run_ref, at, row, watch, amount, issued):
    key, entry = watch['id'], watch['entry']
    if millis(watch['registered_at']) >= millis(at):
        raise Conflict('recheck the registered opportunity with evidence observed after its formation')
    if key in issued:
        raise Conflict('this opportunity already has an issued recommendation')
    for item in issued.values():
        old = item.get('entry') or {}
        if (item['basket'] == watch['basket'] and item.get('valid_through') and millis(item['valid_through']) > millis(at)
                and all(old.get(k) == entry.get(k) for k in ('asset', 'measure', 'currency', 'ceiling', 'test', 'origin', 'condition_id'))):
            raise Conflict('retain the already issued recommendation for this live economic entry')
    execution = {'market': market, 'run': run_ref}
    observed = topup.entry_observation(db, row.get('observation'), terms[entry['source']], entry,
                                       watch['registered_at'], at, execution_basis=execution)
    event = ([entry['origin'], entry['condition_id']] if 'review_ref' in observed else
             [(v['period'], v['value']) for v in observed['periods']] if 'periods' in observed
             else (observed['currency'], observed['price'], observed['observed_ms']))
    signal = fingerprint(encode([watch['basket'], observed['asset'], entry['measure'], entry.get('test'), event]))
    if any(item.get('signal') == signal for item in issued.values()):
        raise Conflict('the same observed opportunity has already been funded')
    offer = trading_entry.basket_value(db, row.get('basket_comparison'), basket['weights'], terms, at,
                                       millis(watch['registered_at']), observed, funds, basket['currency'], amount,
                                       execution_basis=execution, cash_budget=True, require_positive=False)
    return offer, observed, signal


def combined_allocation(groups, funds, cash, total, at, *, recovery=False):
    selected = {key: next(c for c in row['cases'] if c['pct'] == row['planned_pct'])
                for key, row in groups.items() if row['decision'] == 'BUY'}
    chosen = list(selected.values())
    shared = {key: sum((Decimal(c['added_exposure'].get(asset, '0')) for c in chosen for asset in assets), Decimal(0))
              for key, assets in COMMON_EXPOSURES.items()}
    combined = {'common_exposures': {key: amount_text(value) for key, value in shared.items() if value},
                'after_contributions': cash['after_contributions']}
    growth = {}
    for key, case in selected.items():
        for asset, principal in case['added_exposure'].items():
            if key == 'basket-bstocks' or asset in COMMON_EXPOSURES['NASDAQ_100']:
                growth[asset] = growth.get(asset, Decimal(0)) + Decimal(principal)
    if growth:
        combined['growth_scenario_principal_by_asset'] = {asset: amount_text(value) for asset, value in growth.items()}
    if not chosen:
        return combined
    funding = {}
    for case in chosen:
        unit = case['charges']['funding_unit']
        funding[unit] = funding.get(unit, Decimal(0)) + Decimal(case['amount'])
    if any(Decimal(funds['eligible'].get(unit) or '0') - Decimal(cash.get('pending_topups_by_currency', {}).get(unit, '0'))
           - Decimal(funds['pool'].get('monthly_pending_by_currency', {}).get(unit, '0')) < draw for unit, draw in funding.items()):
        raise Conflict('combine the actual settlement currency draws before sizing concurrent purchases')
    combined['funding_by_currency'] = {k: amount_text(v) for k, v in funding.items()}
    if recovery:
        checkpoints = {}
        for case in chosen:
            checkpoints.setdefault(case['horizon'], Decimal(0))
            checkpoints[case['horizon']] += Decimal(case['adverse_change_cash'])
        combined['adverse_change_by_checkpoint'] = {k: amount_text(v) for k, v in checkpoints.items()}
        if len(checkpoints) == 1:
            combined['simultaneous_adverse_change_cash'] = amount_text(next(iter(checkpoints.values())))
    else:
        combined['simultaneous_adverse_change_cash'] = amount_text(sum(Decimal(c['adverse_change_cash']) for c in chosen))
    committed = Decimal(cash['pending_topups']) + Decimal(cash['pending_monthly'])
    combined['after_contributions'] = topup.cash_forecast(funds, committed, total, at)
    if recovery or len(chosen) == 1:
        return combined
    # Until each holding horizon ends, the remaining simultaneous allocations draw on the same yield tiers.
    interest = Decimal(0)
    start = 0
    paths = []
    for end in sorted({c['horizon_days'] for c in chosen}):
        principal = sum(Decimal(c['amount']) for c in chosen if c['horizon_days'] >= end)
        basis = marginal_cash_yield(funds, principal)
        if not basis:
            raise Conflict('confirm the cash alternative on the combined amount before recommending simultaneous purchases')
        rate = Decimal(basis['annual_pct'])
        for row in groups.values():
            offer = row.get('basket_comparison') or {}
            if offer.get('cash_reference') and offer['horizon_days'] >= end:
                rate = max(rate, Decimal(offer['cash_annual_rate_pct']))
        interest += principal * rate * (end - start) / 36500
        paths.append({'from_day': start, 'through_day': end, 'principal': amount_text(principal),
                      'compared_annual_pct': amount_text(rate), 'yield_basis': basis})
        start = end
    net = sum(Decimal(c['amount']) * Decimal(c['net_basket_return_pct']) / 100 for c in chosen)
    if net <= interest:
        raise Conflict('compare a different combination or retain cash: combined costs and cash yield absorb the advantage')
    return {**combined, 'cash_yield_periods': paths, 'net_gain_less_compared_cash': amount_text(net - interest)}


def incremental_size(cases, pct):
    selected = next(c for c in cases if c['pct'] == pct)
    smaller = [c for c in cases if Decimal(c['pct']) < Decimal(pct)]
    if not smaller:
        return None
    lower = selected['advantage_vs_cash'] if selected['advantage_vs_cash'] is not None else selected['advantage_floor_vs_cash']
    if lower is None and selected.get('cash_order') == 'AHEAD':
        lower = selected.get('advantage_vs_dated_cash')
    margins = []
    for case in smaller:
        if case.get('horizon_days') != selected.get('horizon_days'):
            raise Conflict('compare the incremental cash over the same holding period')
        upper = case['advantage_vs_cash'] if case['advantage_vs_cash'] is not None else case.get('advantage_ceiling_vs_cash')
        comparisons = route_margins(case, selected)
        decision_case = selected['decision_case']
        exact = [m for m in comparisons if 'UPPER_BOUND' not in m['rate_types'] and decision_case in m['advantage']]
        paths = {u for c in (case, selected) for r in c.get('cash_routes', ()) for u in r.get('first_units', r['legs'])}
        if exact and {u for m in exact for u in m['first_units']} == paths:
            # Both sizes face the same tariff on each alternative, including an identical dated-rate assumption.
            gain = min(Decimal(m['advantage'][decision_case]) for m in exact)
        else:
            gain = Decimal(lower) - Decimal(upper) if lower is not None and upper is not None else None
        if (gain is None or gain <= 0 or case.get('adverse_change_cash') is None or selected.get('adverse_change_cash') is None):
            raise Conflict('use the smaller fundable size until the additional net advantage over it can be supported')
        margins.append({'smaller_pct': case['pct'], 'additional_cash': amount_text(Decimal(selected['amount']) - Decimal(case['amount'])),
                        'additional_advantage_floor': amount_text(gain),
                        'additional_adverse_change_cash': amount_text(Decimal(selected['adverse_change_cash']) - Decimal(case['adverse_change_cash']))})
    return margins


def assess(db, policy, proposal, judgement, selected, market, previous, at, run_ref):
    plan = proposal.get('topup') or {}
    inputs = plan.get('groups')
    baskets = policy['baskets']
    recovery = policy['inputs'].get('opportunity_basis') == 'DISCOUNT_RECOVERY'
    if not baskets or not isinstance(inputs, dict) or inputs.keys() != baskets.keys():
        raise ValueError('assess every active scheduled basket separately in topup.groups')
    retention = decisions._text(plan.get('retention_reason'), 'why the combined exposure and value of waiting justify this total')
    prior_payload = (previous or {}).get('payload', {})
    prior = prior_payload.get('result', {}).get('topup', {})
    funds = policy.get('planning_funds', {})
    cash, issued, assignments = capital(funds, prior, at, plan.get('settlements'))
    base = Decimal(cash['base']) if cash['base'] is not None else None
    groups = {}
    watch_ids = set()
    total = total_pct = Decimal(0)
    for group, basket in baskets.items():
        row = inputs[group]
        if not isinstance(row, dict) or row.get('decision') not in ('WAIT', 'BUY', 'UNRESOLVED'):
            raise ValueError('each active basket needs its own BUY, WAIT or UNRESOLVED decision')
        action = row['decision']
        if row.get('basket_comparison') and row.get('decision_case'):
            row = {**row, 'basket_comparison': {**row['basket_comparison'], 'decision_case': row['decision_case']}}
        terms = topup.basket_valuations(selected, basket)
        gaps = value_gaps(terms, basket)
        result = {'decision': action, 'currency': basket['currency'], 'weights': basket['weights'],
                  'reason': decisions._text(row.get('reason'), 'decisive evidence for this basket'),
                  'reconsider_when': decisions._text(row.get('reconsider_when'), 'observable condition for the next assessment'),
                  'amount': None if action == 'UNRESOLVED' else '0', 'valuation_gaps': gaps}
        if recovery:
            result['recovery'] = trading_recovery.assessment(
                db, {**(row.get('recovery') or {}), 'basket': group}, terms, judgement['conditions'],
                prior.get('groups', {}).get(group), at, action, previous)
        if action == 'UNRESOLVED':
            result['gap'] = decisions._text(row.get('gap'), 'missing evidence that could change this group')
        if row.get('watch'):
            result['watch'] = registered_watch(db, group, basket, row['watch'], previous_watch(prior, group), terms, at)
            key = result['watch']['id']
            if key in watch_ids or (key in issued and issued[key]['basket'] != group):
                raise Conflict('each basket opportunity needs its own identity')
            watch_ids.add(key)
        pct = percent(row['pct']) if row.get('pct') is not None else None
        amount = budget(base, pct) if base is not None and pct else None
        if pct and ((not recovery and 'watch' not in result) or amount is None or amount <= 0):
            raise ValueError('bind a planned positive percentage to an observable entry and available cash')
        offer = None
        offer_pct = percent(row['comparison_pct']) if row.get('comparison_pct') is not None else pct
        entry_met = False
        if action == 'BUY':
            if not pct or gaps:
                raise Conflict('price the registered percentage and independently value each constituent to verify an entry')
            if offer_pct != pct:
                raise Conflict('the executable comparison must cover the recommended percentage')
            if recovery:
                offer, observation, issued_row = trading_recovery.verify_buy(
                    db, group, basket, terms, funds, market, run_ref, at, row, result.get('watch'), amount, issued)
                issue_id = row['tranche_id']
                issued[issue_id] = {**issued_row, 'pct': amount_text(pct), 'base': cash['base']}
                result.update(tranche_id=issue_id, opportunity_id=issued_row['opportunity_id'])
            else:
                offer, observation, signal = verify_buy(db, basket, terms, funds, market, run_ref,
                                                        at, row, result['watch'], amount, issued)
                watch = result['watch']
                issue_id = watch['id']
                issued[issue_id] = {k: watch[k] for k in ('basket', 'entry', 'weights', 'valid_through', 'currency')}
                issued[issue_id].update(amount=amount_text(amount), pct=amount_text(pct), base=cash['base'],
                                        issued_at=at, signal=signal)
            result.update(basket_comparison=offer, observation=observation, amount=amount_text(amount))
            total_pct += pct
            total += amount
        else:
            observed = {}
            if row.get('observation'):
                watch = result.get('watch')
                if not watch or millis(watch['registered_at']) >= millis(at):
                    raise Conflict('test an opportunity observed after its original registration')
                entry = watch['entry']
                observed = topup.entry_observation(db, row['observation'], terms[entry['source']], entry, watch['registered_at'],
                                                   at, execution_basis={'market': market, 'run': run_ref}, require_met=False)
                result['observation'] = dict(observed)
                entry_met = observed.pop('entry_met')
            if row.get('basket_comparison'):
                if not offer_pct or base is None or not budget(base, offer_pct):
                    raise ValueError('name the positive comparison percentage covered by these offers')
                offer = trading_entry.basket_value(db, row['basket_comparison'], basket['weights'], terms, at, 0, observed,
                                                   funds, basket['currency'], budget(base, offer_pct),
                                                   execution_basis={'market': market, 'run': run_ref}, cash_budget=True, require_positive=False, recovery=recovery)
                result['basket_comparison'] = offer
        books = observed_books(db, row.get('books', {}), basket, terms, at, market, run_ref)
        fees = trading_entry.fee_terms(db, row.get('fees'), basket['weights'], funds, basket['currency'], at,
                                       execution_basis={'market': market, 'run': run_ref})
        if offer and fees and offer.get('fee_terms') != fees:
            raise Conflict('bind the same funding route and fees to the chosen offer and all candidate sizes')
        cases = size_cases(funds, basket, terms, cash, at, row.get('sizes', []), offer=offer, offered_pct=offer_pct,
                           books=books, decision_case=row.get('decision_case'), fees=fees, recovery=recovery)
        if offer and not any(Decimal(c['pct']) == offer_pct for c in cases):
            raise ValueError('include the amount covered by the executable offers in the size comparison')
        if recovery:
            compare_entries(row, cases, funds, basket, terms, cash, at, books, fees, offer)
            trading_recovery.validate_sizes(db, row, result, terms, cases, pct, base, at)
        else:
            opposed = any(min(Decimal(v) for v in r['advantage'].values()) < 0 < max(Decimal(v) for v in r['advantage'].values())
                          for c in cases for r in c.get('cash_routes', ()) if r.get('advantage'))
            if opposed and action in ('WAIT', 'BUY'):
                if not row.get('decision_case'):
                    raise ValueError('name the scenario behind the allocation when economically plausible outcomes disagree')
                result['scenario_basis'] = decisions._ranking_basis(db, terms, row.get('scenario_basis'), at)
            if pct and (len(cases) < 2 or amount_text(pct) not in [case['pct'] for case in cases]):
                raise ValueError('compare the proposed percentage and a distinct alternative with retaining cash')
            unresolved_comparison = cases and all(c['cash_order'] == 'UNKNOWN' for c in cases)
            if action == 'WAIT' and (gaps or unresolved_comparison) and (base != 0 or not cash['complete']):
                exclusion = row.get('exclusion_basis')
                if not exclusion:
                    raise Conflict('record an unresolved valuation or cite decisive frozen evidence for waiting despite the gaps')
                result['exclusion_basis'] = decisions._ranking_basis(db, terms, exclusion, at)
            if action == 'WAIT' and not gaps and base and len(cases) < 2:
                raise ValueError('compare a smaller and a larger percentage for a funded, valued basket before choosing to wait')
            if action == 'WAIT' and base is None:
                raise Conflict('mark the available cash as unresolved when it has no confirmed lower bound')
            if action == 'WAIT' and entry_met and any(c['cash_order'] == 'AHEAD' and c['depth_covers_size'] for c in cases):
                result['exclusion_basis'] = decisions._ranking_basis(db, terms, row.get('exclusion_basis'), at)
            if action == 'BUY' and not any(case['pct'] == amount_text(pct) and case['cash_order'] == 'AHEAD'
                                           and case.get('adverse_change_cash') is not None for case in cases):
                raise Conflict('the chosen amount must have a positive measured advantage over available cash')
        if action == 'BUY':
            if any(not leg['offer'].get('filters', {}).get('LOT_SIZE') for leg in offer['legs'].values()):
                raise Conflict('confirm each chosen product’s quantity increments and order limits')
            if not offer.get('fee_terms') or any(f['scope'] not in ('MAIN', 'PUBLISHED_CEILING')
                                                  for f in offer['fee_terms']['legs'].values()):
                raise Conflict('bind the main-account rate or applicable dated venue tariff and actual funding path')
            issued[issue_id]['funding_unit'] = offer['fee_terms']['funding_unit']
            marginal = None if recovery else incremental_size(cases, amount_text(pct))
            if marginal:
                result['increment_over_smaller'] = marginal
        if cases:
            result['cases'] = cases
            result['decision_case'] = cases[0]['decision_case']
            if books:
                result['book_sources'] = {asset: leg['offer']['source'] for asset, leg in books.items()}
        if pct:
            result.update(planned_pct=amount_text(pct), planned_amount=amount_text(amount))
        groups[group] = result
    if total_pct > 100 or (base is not None and total > base):
        raise Conflict('the simultaneous recommendations exceed the shared available cash')
    actions = {row['decision'] for row in groups.values()}
    action = 'BUY' if 'BUY' in actions else 'UNRESOLVED' if actions == {'UNRESOLVED'} else 'WAIT'
    if judgement['decision'] != action:
        raise ValueError('aggregate the group actions: BUY if any buys, UNRESOLVED if all unresolved, otherwise WAIT')
    if proposal.get('amount') is not None and (action == 'UNRESOLVED' or decisions._decimal(proposal['amount'], 'total recommended cash') != total):
        raise Conflict('the total must equal the newly recommended amounts across groups')
    outstanding = Decimal(cash['pending_topups']) + total
    judgement.update(amount=None if action == 'UNRESOLVED' else amount_text(total),
                     topup={'cash': cash, 'groups': groups, 'recommended_total': amount_text(total), 'issued': issued, 'settlements': assignments,
                            'outstanding': {STABLE_POOL: amount_text(outstanding)}, 'total_pct': amount_text(total_pct),
                            'retained': amount_text(base - total) if base is not None else None,
                            'retention_reason': retention, 'combined': combined_allocation(groups, funds, cash, total, at, recovery=recovery)})


def actions(plan):
    result = {}
    for key, row in plan['groups'].items():
        selected = {k: row[k] for k in ('decision', 'currency', 'amount', 'weights')}
        selected['label'] = BASKET_NAMES.get(key, '／'.join(row['weights']) + ' 组')
        if row['decision'] == 'BUY':
            selected.update(pct=row['planned_pct'], tranche_id=row.get('tranche_id') or row['watch']['id'])
        if row.get('recovery'):
            selected['opportunity_basis'] = 'DISCOUNT_RECOVERY'
            selected['stance'] = row['recovery']['stance']
            selected['change_ref'] = row['recovery'].get('change_ref')
            if row['recovery'].get('conditional'):
                selected['conditional_pct'] = row['recovery']['conditional']['pct']
        result[key] = selected
    return result


def action_text(row):
    group = row.get('label') or '／'.join(row['weights'])
    if row['decision'] == 'UNRESOLVED':
        return group + ' 额外补仓待核'
    if row['decision'] == 'BUY':
        return f"{group} 补 {row['amount']} {row['currency']}（可补资金的 {row['pct']}%）"
    return f"{group} 补 0 {row['currency']}"


def retained_text(plan):
    if plan['retained'] is None:
        return '预留定投后的可留存金额待核'
    retained = Decimal(plan['retained']).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    qualified = '已核最低' if not plan['cash']['complete'] else ''
    return f"预留定投后{qualified}留存 {retained:,.2f} U"


def scenario_text(group):
    if group.get('recovery'):
        conditional = group['recovery'].get('conditional')
        if conditional:
            return f"若补齐执行依据，优先复核 {conditional['amount']} {group['currency']} 的参与方案。"
        comparison = group['recovery'].get('comparison')
        if not comparison or not comparison.get('report_tradeoff'):
            return ''
        return '与' + ('暂留资金' if comparison['alternative_amount'] == '0' else
                       f"另投 {comparison['alternative_amount']} {group['currency']}") + '相比，' + comparison['tradeoff']
    cases = group.get('cases') or []
    if not cases:
        return ''
    case = next((c for c in cases if c['pct'] == group.get('planned_pct')), cases[0])
    route = case.get('confirmed_cash_route') or next(iter(case.get('cash_routes', ())), {})
    source = '、'.join(route.get('legs', ()))
    if group['decision'] == 'UNRESOLVED' and case.get('depth_covers_size') and case.get('valuation_gaps'):
        required = route.get('break_even_invested_return_pct')
        if required is not None and route['rate_type'] in ('MARGINAL', 'DATED_MARGINAL'):
            return (f"按本档费用估算，试投 {case['amount']} {group['currency']} 时，若 {source} 利率延续，"
                    f"实际可买份额在 {case['horizon_days']} 天内含分配回报达到 {Decimal(required):.2f}%，才与留存打平。")
    if not group.get('scenario_basis'):
        return ''
    diff = route.get('advantage', {})
    stress = 'HOLDING_RISK' if diff.get('HOLDING_RISK') != diff.get('BASE') else 'ADVERSE'
    if not diff or stress not in diff or 'BASE' not in diff:
        return ''
    price = {'OFFER': '按当轮卖盘', 'MARK': '按标时参考价', 'MIXED': '按已有卖盘及其余参考价'}[case['price_basis']]
    return (f"{price}试算 {case['pct']}%（{case['amount']} {group['currency']}），若已观察的{source}利率延续 "
            f"{case['horizon_days']} 天，扣费后基础情景相对留存 {Decimal(diff['BASE']):+.2f} U，"
            f"压力情景相差 {Decimal(diff[stress]):+.2f} U。")


def summary(choice):
    plan = choice['topup']
    group_actions = actions(plan)
    lines = []
    if all(r['decision'] == 'UNRESOLVED' for r in plan['groups'].values()):
        lines.append('本轮额外补仓金额待核。')
    elif 'recommended_total' in plan:
        pending = [group_actions[k]['label'] for k, r in plan['groups'].items() if r['decision'] == 'UNRESOLVED']
        lines.append('本轮建议额外补仓 ' + plan['recommended_total'] + ' U' +
                     ('，' + '、'.join(pending) + '的金额待核。' if pending else '。'))
    for key, row in plan['groups'].items():
        lines.append(action_text(group_actions[key]) + '。' + (row['gap'] if row['decision'] == 'UNRESOLVED' else row['reason']) +
                     scenario_text(row) + ' ' + row['reconsider_when'])
    return ' '.join([*lines, retained_text(plan) + '。' + plan['retention_reason']])
