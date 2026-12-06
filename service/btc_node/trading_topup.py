"""Carry the whole-basket reserve and its conditional recommendations across policy dates."""
import re
from decimal import Decimal
from zoneinfo import ZoneInfo

from .codec import Conflict, encode, fingerprint, millis, utc
from . import trading_decisions as decisions, trading_entry
from .trading_report import sentences


def amounts(values, units):
    if not isinstance(values, dict) or values.keys() != units:
        raise ValueError('size each confirmed settlement currency once')
    return {u: decisions._decimal(v, 'top-up reserve') for u, v in values.items()}


def quotes_price(quote, price, currency=None):
    number = r'(?<![\d.])(\d+(?:,\d{3})*(?:\.\d+)?)(?![\d.])'
    if currency:
        unit = {'USD': r'USD(?![A-Z])|美元|US\$', 'HKD': r'HKD(?![A-Z])|港元|港币|HK\$'}.get(currency, re.escape(currency) + '(?![A-Z])')
        values = re.findall(number + r'\s*(?:' + unit + ')', quote, re.I)
        values.extend(re.findall(r'(?:' + unit + r')\s*' + number, quote, re.I))
    else:
        values = re.findall(number, quote)
    return any(Decimal(value.replace(',', '')) == price for value in values)


def entry_terms(db, raw, valuations, basket, at):
    if not isinstance(raw, dict) or raw.get('measure') not in ('PRODUCT_PRICE', 'ECONOMIC_VALUE'):
        raise ValueError('define the basket entry using an actual product price or a test of its economic value')
    is_price = raw['measure'] == 'PRODUCT_PRICE'
    keys = {'measure', 'asset', 'source', 'quote', 'criterion'} | ({'currency', 'ceiling'} if is_price else {'test'})
    if set(raw) != keys:
        raise ValueError('identify the decisive asset, frozen valuation and observable entry criterion')
    anchor = decisions._ranking_basis(db, valuations, {k: raw[k] for k in ('source', 'quote')}, at)
    valuation = valuations[anchor['source']]
    asset = raw['asset']
    if (asset not in basket['weights'] or asset not in valuation['assets'] or not valuation.get('reference')
            or anchor['quote'] not in (valuation.get('assessment'), valuation.get('price_implication'))):
        raise ValueError('ground the entry in the selected product and its full independent price or value assessment')
    terms = {**anchor, 'asset': asset, 'measure': raw['measure'],
             'criterion': decisions._text(raw['criterion'], 'what observable change makes buying preferable to waiting')}
    case = valuation.get('holding_case') or {}
    passages = [valuation.get('assessment'), valuation.get('price_implication'), case.get('transmission'), case.get('countercase'),
                *(item.get('criterion') for item in valuation.get('conditions', {}).values())]
    if not any(terms['criterion'] == p or terms['criterion'] in sentences(p) for p in passages if p):
        raise ValueError('select the observable product criterion from its frozen assessment, price implication, holding case or condition')
    if is_price:
        unit = decisions._text(raw['currency'], 'price currency per unit of the named product')
        ceiling = decisions._decimal(raw['ceiling'], 'maximum price per unit of the named product')
        if not re.fullmatch('[A-Z][A-Z0-9]{1,9}', unit) or ceiling <= 0 or not quotes_price(anchor['quote'], ceiling, unit):
            raise ValueError('support the per-product price ceiling with the frozen valuation, in its actual quote currency')
        terms.update(currency=unit, ceiling=decisions._amount_text(ceiling))
    else:
        terms['test'] = trading_entry.economic_test(raw['test'], terms['criterion'])
    return terms


def entry_observation(db, observation, terms, entry, known_at, at, *, execution_basis=None):
    after = millis(known_at)
    if entry['measure'] == 'ECONOMIC_VALUE':
        return trading_entry.economics(db, observation, terms, entry, at, after)
    proof = trading_entry.ask(db, observation, terms, entry['asset'], at, after, execution_basis=execution_basis)
    if proof['currency'] != entry['currency'] or Decimal(proof['price']) > Decimal(entry['ceiling']):
        raise Conflict('the actual executable offer is outside this product entry')
    return proof


def reserve_balances(funds, limits, issued, assignments):
    used = {unit: Decimal(0) for unit in limits}
    paid = dict(used)
    matched = set()
    for key, item in issued.items():
        unit, amount = item['currency'], Decimal(item['amount'])
        used[unit] += amount
        settled = Decimal(0)
        for reference in assignments.get(key, ()):
            event = funds.get('cash_events', {}).get(reference)
            if (reference in matched or not event or event['kind'] != 'SPEND' or event['currency'] != unit
                    or event.get('recommendation') != key or not event.get('active', True)
                    or event['asset'] not in item.get('weights', {}) or not item.get('issued_at')
                    or millis(event['settles_at']) < millis(item['issued_at'])):
                raise Conflict('bind a distinct completed stablecoin debit for this issued basket')
            matched.add(reference)
            as_of = funds.get('eligible_as_of', {}).get(unit)
            if as_of and millis(as_of) >= millis(event['settles_at']):
                settled += Decimal(event['quantity'])
        if settled > amount:
            raise Conflict('the attributed debits exceed this recommendation')
        paid[unit] += settled
    if set(assignments) - issued.keys() or any(limits[u] < used[u] for u in limits):
        raise Conflict('preserve each issued tranche and the currency already assigned to it')
    result = {}
    for unit, limit in limits.items():
        remaining, outstanding = limit - used[unit], used[unit] - paid[unit]
        eligible = funds.get('eligible', {}).get(unit)
        free = None if eligible is None else Decimal(eligible) - Decimal(funds['monthly'][unit]) - remaining - outstanding
        result[unit] = {'remaining': remaining, 'outstanding': outstanding, 'settled': paid[unit], 'outside': free}
    return result


def cash_forecast(funds, unit, outstanding, amount, at):
    eligible = funds.get('eligible', {}).get(unit)
    dates = funds.get('scheduled_dates', {}).get(unit, {})
    if eligible is None or not dates:
        return None
    available = Decimal(eligible) - outstanding - amount
    rows = []
    inflows = sorted((event for event in funds.get('cash_events', {}).values()
                      if event['kind'] == 'MATURITY' and event['currency'] == unit and event.get('active', True)
                      and millis(event['settles_at']) > millis(at)), key=lambda event: millis(event['settles_at']))
    for day, commitment in sorted(dates.items()):
        # Only cash already due before the contribution day is dependable without a known intraday schedule.
        while inflows and utc(inflows[0]['settles_at']).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat() < day:
            available += Decimal(inflows.pop(0)['quantity'])
        available -= Decimal(commitment)
        rows.append({'date': day, 'contribution': commitment, 'balance': decisions._amount_text(available)})
    return rows


def held_group_downside(group, estimates, horizon, fx):
    total = Decimal(0)
    gaps = []
    for asset, row in group.items():
        amount = row.get('quantity')
        if amount is not None and Decimal(amount) == 0:
            continue
        estimate = estimates.get(asset, {})
        unit = estimate.get('currency')
        rate = '1' if unit == 'USD' else (fx.get(unit) or {}).get('price_usd')
        priced = Decimal(row.get('priced_cost_quantity', '0'))
        if (not horizon or amount is None or Decimal(amount) != priced or row.get('open_cost_usd') is None
                or estimate.get('horizon') != horizon or not rate):
            gaps.append(asset)
            continue
        total += priced * Decimal(estimate['adverse']) * Decimal(rate) - Decimal(row['open_cost_usd'])
    return (None if gaps else total), gaps


def size_review(funds, basket, tranche, terms, outstanding, at, authored, chosen, comparison=None):
    from .trading_accounts import COMMON_EXPOSURES
    if not isinstance(authored, dict):
        raise ValueError('give topup.size_review with the decisive account fact and reconsider_when')
    reason = decisions._text(authored.get('reason'), 'how the covered loss, marginal risk and retained cash affect this amount')
    reconsider = decisions._text(authored.get('reconsider_when'), 'which observable change would change this amount')
    full = Decimal(tranche)
    reduced = decisions._decimal(authored.get('reduced_amount', str(chosen if 0 < chosen < full else full / 2)), 'smaller tranche')
    if not 0 < reduced < full or (0 < chosen < full and reduced != chosen):
        raise ValueError('compare the actual reduced size with waiting and the registered tranche')
    account = funds['cost_account']
    positions = account['positions']
    members = set(basket['weights'])
    for peers in COMMON_EXPOSURES.values():
        if members.intersection(peers):
            members.update(peers)
    group = {asset: positions.get(asset, {}) for asset in sorted(members)}
    unvalued = {}
    for asset, position in positions.items():
        pair = position.get('missing_valuation_pair')
        if pair:
            unvalued.setdefault(pair, []).append(asset)
    pnls = [Decimal(item['known_unrealized_usd']) for item in group.values() if 'known_unrealized_usd' in item]
    group_pnl = sum(pnls) if pnls else None
    account_pnl = account.get('known_unrealized_usd')
    loss_effect = authored.get('loss_effect')
    if loss_effect is not None:
        loss_effect = decisions._text(loss_effect, 'effect of measured losses on the selected amount')
    elif any(x is not None and Decimal(x) < 0 for x in (account_pnl, group_pnl)):
        if not re.search(r'浮亏|亏损|账面亏|未实现损失|unrealized loss|unrealised loss', reason, re.I):
            raise ValueError('topup.size_review.loss_effect: explain how the observed loss affected size, or why another fact determined it')
        loss_effect = reason
    unknown = [asset for asset, item in group.items() if item.get('quantity') is None or item.get('gap') or
               (Decimal(item['quantity']) and (item.get('known_unrealized_usd') is None or
                Decimal(item.get('priced_cost_quantity', '0')) < Decimal(item['quantity'])))]
    currency = basket['currency']
    settlement = (funds.get('valuation_fx', {}).get(currency) or {}).get('price_usd')
    assumptions = comparison or authored
    days = assumptions.get('horizon_days')
    rate = (funds.get('cash_yield', {}).get(currency) or {}).get('apr_pct')
    cost = assumptions.get('cost_pct')
    cash_return = None
    if comparison:
        cash_return = Decimal(comparison['cash_return_pct'])
    elif rate is not None and type(days) is int and days > 0:
        cash_return = Decimal(rate) * days / 365
    if cost is not None:
        cost = decisions._decimal(cost, 'combined trading, conversion and funding costs')
        decisions._text(assumptions.get('cost_basis'), 'source of the estimated transaction costs')
    base = adverse = Decimal(0)
    gaps = {}
    horizons = set()
    times = {}
    for asset, weight in basket['weights'].items():
        value = next((v for v in terms.values() if (v.get('holding_estimate') or {}).get('asset') == asset),
                     next((v for v in terms.values() if asset in v.get('assets', ())), {}))
        estimate = value.get('holding_estimate') or {}
        position = positions.get(asset, {})
        leg = (comparison or {}).get('legs', {}).get(asset, {})
        if estimate.get('asset') != asset:
            gaps[asset] = value.get('holding_value_gap') or '缺少该标的有依据的同期限单位持有价值'
            continue
        unit = estimate['currency']
        fx = '1' if unit == 'USD' else (funds.get('valuation_fx', {}).get(unit) or {}).get('price_usd')
        if leg and leg['offer']['currency'] == unit:
            entry = Decimal(leg['offer']['price'])
            times[asset] = leg['offer']['observed_ms']
        elif position.get('price_usd') and fx:
            entry = Decimal(position['price_usd']) / Decimal(fx)
            times[asset] = position['mark_as_of']
        else:
            gaps[asset] = '缺少可对齐币种的标时估值或卖一'
            continue
        horizons.add(estimate['horizon'])
        share = Decimal(str(weight)) / 100
        base += share * (Decimal(estimate['base']) / entry - 1)
        adverse += share * (Decimal(estimate['adverse']) / entry - 1)
    comparable = not gaps and len(horizons) == 1
    advantage = None
    if comparison:
        advantage = Decimal(comparison['net_advantage_pct']) / 100
    elif comparable and cash_return is not None and cost is not None and assumptions.get('horizon') in horizons:
        advantage = base - (cash_return + cost) / 100
    horizon = next(iter(horizons)) if comparable else None
    estimates = {v['holding_estimate']['asset']: v['holding_estimate'] for v in terms.values() if v.get('holding_estimate')}
    existing_downside, held_gaps = held_group_downside(group, estimates, horizon, funds.get('valuation_fx', {}))
    scenarios = []
    for amount in (Decimal(0), reduced, full):
        added = {a: decisions._amount_text(amount * Decimal(str(w)) / 100) for a, w in basket['weights'].items()}
        stress = None if not comparable or not settlement else amount * adverse * Decimal(settlement)
        additional_loss = Decimal(0) if not amount else stress
        combined = existing_downside + additional_loss if existing_downside is not None and additional_loss is not None else None
        scenarios.append({
            'amount': decisions._amount_text(amount), 'added_exposure': added,
            'group_adverse_pnl_usd': decisions._amount_text(combined) if combined is not None else None,
            'adverse_change_usd': '0' if not amount else None if stress is None else decisions._amount_text(stress),
            'advantage_vs_cash': '0' if not amount else None if advantage is None else decisions._amount_text(amount * advantage),
            'after_contributions': cash_forecast(funds, currency, outstanding, amount, at)})
    return {'account_status': account['status'], 'account_known_unrealized_usd': account.get('known_unrealized_usd'),
            'group_known_unrealized_usd': decisions._amount_text(group_pnl) if group_pnl is not None else None,
            'loss_effect': loss_effect, 'existing_group_stress_gaps': held_gaps,
            'group_cost_gaps': unknown, 'valuation_gaps': gaps, 'missing_account_marks': unvalued, 'marks_as_of': times,
            'common_horizon': horizon, 'horizon_days': days,
            'cash_return_pct': str(cash_return) if cash_return is not None else None,
            'cost_pct': str(cost) if cost is not None else None, 'cost_basis': assumptions.get('cost_basis'),
            'cash_comparison_gap': None if advantage is not None else '需对齐各成分持有价值、持币收益与费用的同一期限',
            'currency': currency, 'selected_amount':decisions._amount_text(chosen), 'scenarios': scenarios,
            'cash_rate_type': (funds.get('cash_yield', {}).get(currency) or {}).get('rate_type'),
            'reason': reason, 'reconsider_when': reconsider}


def assess(db, policy, proposal, judgement, selected, market, previous, at, *, run_ref=None):
    execution_basis = {'market':market, 'run':run_ref} if run_ref else None
    mandate = policy['inputs']
    prior_result = (previous or {}).get('payload', {}).get('result', {})
    prior = prior_result.get('topup', {})
    old_watch = prior.get('watch')
    choice = judgement['decision']
    plan = proposal.get('topup')
    if not isinstance(plan, dict):
        raise ValueError('supply topup with the conditional basket plan')
    initial = mandate['reserves']
    old_limits = prior.get('reserves', initial)
    limits = amounts(plan.get('reserves', old_limits), initial.keys())
    changed = limits != amounts(old_limits, initial.keys())
    if changed:
        resize = decisions._text(plan.get('resize_reason'), 'why revised account assets, exposure or opportunity justify resizing')
    funds = (policy.get('account_view') or {}).get('planning_funds', {})
    issued = dict(prior.get('issued', {}))
    assignments = {k: list(v) for k, v in prior.get('settlements', {}).items()}
    for key, references in plan.get('settlements', {}).items():
        if not isinstance(references, list) or not all(isinstance(ref, str) for ref in references):
            raise ValueError('name actual account receipt IDs assigned to an issued tranche')
        if not set(assignments.get(key, ())).issubset(references):
            raise Conflict('retain the cash receipts already reconciled to this tranche')
        assignments[key] = references
    for reference, event in funds.get('cash_events', {}).items():
        key = event.get('recommendation')
        if key in issued and event['kind'] == 'SPEND' and reference not in assignments.get(key, ()):
            assignments.setdefault(key, []).append(reference)
    cash = reserve_balances(funds, limits, issued, assignments)
    for unit in limits:
        if limits[unit] > Decimal(old_limits[unit]) and (cash[unit]['outside'] is None or cash[unit]['outside'] < 0):
            raise Conflict('the increased reserve including outstanding advice must fit its own settlement currency')
    remaining = {u: item['remaining'] for u, item in cash.items()}
    actual = None
    registered = bool(old_watch and isinstance(old_watch.get('entry'), dict) and
                      (old_watch['entry'].get('measure') == 'PRODUCT_PRICE' or old_watch['entry'].get('test')))
    watch = plan.get('watch', old_watch if registered and choice != 'CANCEL' else None)
    state = plan.get('entry_state', None if registered or choice == 'BUY' else 'UNOBSERVED')
    if state not in ('OPEN', 'UNOBSERVED', 'READY', 'INVALIDATED') or (state == 'READY') != (choice == 'BUY'):
        raise ValueError('give the actual entry outcome; a ready and fundable basket calls for its adopted amount')
    if state == 'INVALIDATED' and old_watch and watch == old_watch:
        raise Conflict('withdraw or replace the invalidated entry')
    if choice == 'CANCEL' and watch is not None:
        raise ValueError('withdraw the superseded basket watch')
    basket = None
    if watch is not None:
        if not isinstance(watch, dict) or set(watch) != {'id', 'basket', 'amount', 'entry', 'cancel_when', 'valid_through'}:
            raise ValueError('watch needs id, basket, amount, entry, cancel_when and valid_through')
        watch = {**watch, **{k: decisions._text(watch[k], 'watch ' + k) for k in ('id', 'basket', 'cancel_when', 'valid_through')},
                 'amount': decisions._amount_text(decisions._decimal(watch['amount'], 'planned tranche'))}
        basket = policy['baskets'].get(watch['basket'])
        if not basket or basket['currency'] not in limits or Decimal(watch['amount']) <= 0:
            raise ValueError('select a confirmed whole basket and a positive tranche in its settlement currency')
        unit = basket['currency']
        terms = {k: v for k, v in selected.items() if k.startswith('valuation/')
                 and set(v.get('assets', ())).intersection(basket['weights'])}
        if registered and watch == old_watch and (basket['weights'] != prior['weights'] or unit != prior['currency']):
            raise Conflict('replace the prior watch after a change of constituents, weights or settlement currency')
        if not registered or watch['entry'] != old_watch['entry'] or watch['basket'] != old_watch['basket']:
            watch['entry'] = entry_terms(db, watch['entry'], terms, basket, at)
        covered = {a for v in terms.values() for a in v['assets']}
        if not set(basket['weights']) <= covered:
            raise ValueError('review all original-weight constituents of the selected basket')
        if millis(watch['valid_through']) <= millis(at):
            raise Conflict('reprice or withdraw the expired basket entry')
        repeated = (choice == 'BUY' and prior_result.get('decision') == 'BUY' and watch == old_watch)
        same_entry = any(item.get('basket') == watch['basket'] and item.get('entry') == watch['entry']
                         and item.get('valid_through') == watch['valid_through'] for item in issued.values())
        if (watch['id'] in issued or same_entry) and not repeated:
            raise Conflict('this recommendation already used its planned allocation')
        if not repeated and Decimal(watch['amount']) > remaining[unit]:
            raise ValueError('the proposed tranche exceeds the remaining currency reserve')
        if choice == 'BUY':
            if old_watch != watch or prior_result.get('decision') not in ('WAIT', 'BUY', 'UNRESOLVED'):
                raise Conflict('buy only on the previously adopted basket entry and size')
            if repeated and prior_result.get('basket_comparison'):
                actual = Decimal(issued[watch['id']]['amount'])
                judgement.update(trigger=prior_result['trigger'], basket_comparison=prior_result['basket_comparison'])
            else:
                actual = decisions._decimal(plan.get('amount', watch['amount']), 'recommended original-currency amount')
                if not 0 < actual <= Decimal(watch['amount']) or actual > remaining[unit]:
                    raise ValueError('the actionable amount must fit this watch and its unassigned currency reserve')
                if actual != Decimal(watch['amount']):
                    judgement['amount_reason'] = decisions._text(plan.get('amount_reason'), 'why this tranche size now fits')
                if (cash[unit]['outside'] is None or cash[unit]['outside'] < 0):
                    raise Conflict('reconcile or resize this currency reserve before committing new cash')
                forecast = cash_forecast(funds, unit, cash[unit]['outstanding'], actual, at)
                if not forecast or Decimal(forecast[0]['balance']) < 0:
                    raise Conflict('keep the upcoming scheduled contribution funded in its own currency')
                trigger = decisions._ranking_basis(db, terms, plan.get('trigger'), at)
                if not registered or trigger['source'] != watch['entry']['source']:
                    raise Conflict('resolve the exact previously registered entry')
                price = terms[trigger['source']]
                observed = entry_observation(db, plan.get('observation'), price, watch['entry'], prior['entry_recorded_at'], at, execution_basis=execution_basis)
                if (trigger['quote'] != price.get('price_implication') or previous['payload']['market'] == market):
                    raise Conflict('recheck the original product in the newly frozen market')
                if 'periods' in observed:
                    event = [(v['period'], v['value']) for v in observed['periods']]
                else:
                    event = (observed['currency'], observed['price'], observed['observed_ms'])
                signal = fingerprint(encode([watch['basket'], observed['asset'], watch['entry']['measure'],
                                             watch['entry'].get('test'), event]))
                if any(item.get('signal') == signal for item in issued.values()):
                    raise Conflict('this original opportunity has already been allocated')
                judgement['basket_comparison'] = trading_entry.basket_value(
                    db, plan.get('basket_comparison'), basket['weights'], terms, at, millis(prior['entry_recorded_at']), observed, funds, unit, actual, execution_basis=execution_basis)
                future_gap = max((-Decimal(row['balance']) for row in forecast[1:]), default=Decimal(0))
                if future_gap > 0:
                    # A later projected contribution is a scenario. Weigh the incremental shortfall, not a perpetual cash floor.
                    tradeoff = plan.get('liquidity_tradeoff') or {}
                    date = next(row['date'] for row in forecast[1:] if Decimal(row['balance']) < 0)
                    if (tradeoff.get('date') != date or tradeoff.get('currency') != unit or
                            decisions._decimal(tradeoff.get('gap'), 'projected funding gap') != future_gap):
                        raise Conflict('resize now or explicitly value the dated next-contribution shortfall in its own currency')
                    basis = tradeoff.get('waiting_basis') or {}
                    val = terms.get(basis.get('source'), {})
                    if not val.get('reference') or val.get('assessment') != basis.get('quote'):
                        raise Conflict('bind the cost of delaying the projected contribution to its frozen holding assessment')
                    cost = decisions._decimal(tradeoff.get('delay_cost_pct'), 'cost of delaying the future contribution')
                    cost_basis = decisions._text(tradeoff.get('delay_cost_basis'), 'source of the estimated additional waiting cost')
                    if (cost_basis not in (val.get('assessment'), val.get('price_implication')) or not re.search(
                            r'等待成本|延迟成本|机会成本|cost of (?:waiting|delay)', cost_basis, re.I) or not quotes_price(cost_basis, cost, '%')):
                        raise Conflict('support the cost of a future funding gap over the same holding horizon')
                    affected = min(future_gap, actual)
                    if actual * Decimal(judgement['basket_comparison']['net_advantage_pct']) <= affected * cost:
                        raise Conflict('the expected benefit does not cover the future funding tradeoff')
                    judgement['liquidity_tradeoff'] = {**tradeoff, 'affected_amount': decisions._amount_text(affected),
                        'reason': decisions._text(tradeoff.get('reason'), 'why the possible future gap is tolerable at this tranche size')}
                judgement['trigger'] = {**trigger, 'observation': observed, 'assessment': decisions._text(
                    plan.get('trigger_reason'), 'why buying this basket beats waiting now')}
                issued[watch['id']] = {**{k: watch[k] for k in ('basket', 'entry', 'valid_through')},
                                       'amount': decisions._amount_text(actual), 'currency': unit, 'weights': basket['weights'],
                                       'issued_at': at, 'signal': signal}
                cash = reserve_balances(funds, limits, issued, assignments)
    elif choice == 'BUY':
        raise ValueError('an actionable top-up needs the prior watch')
    review=None
    if basket and watch and funds.get('cost_account'):
        earlier = {key: item for key, item in issued.items() if key != watch['id']}
        earlier_paid = {key: refs for key, refs in assignments.items() if key in earlier}
        other_outstanding = reserve_balances(funds, limits, earlier, earlier_paid)[unit]['outstanding']
        review = size_review(funds, basket, watch['amount'], terms, other_outstanding, at,
                             plan.get('size_review'), actual or Decimal(0), judgement.get('basket_comparison'))
        if choice == 'UNRESOLVED':
            review['selected_amount'] = None
        judgement['size_review'] = review
    if (choice == 'WAIT' and registered and watch == old_watch and plan.get('observation') and
            plan.get('basket_comparison') and cash[unit]['outside'] is not None and cash[unit]['outside'] >= 0):
        source = terms.get(watch['entry']['source'], {})
        try:
            observed = entry_observation(db, plan['observation'], source, watch['entry'], prior['entry_recorded_at'], at, execution_basis=execution_basis)
            trading_entry.basket_value(db, plan['basket_comparison'], basket['weights'], terms, at,
                                       millis(prior['entry_recorded_at']), observed, funds, unit, Decimal(watch['amount']), execution_basis=execution_basis)
        except (ValueError, Conflict):
            pass
        else:
            projection = cash_forecast(funds, unit, cash[unit]['outstanding'], Decimal(watch['amount']), at)
            risk_relevant = review and (review['group_cost_gaps'] or review['valuation_gaps'] or
                            any(r['adverse_change_usd'] is not None and Decimal(r['adverse_change_usd'])<0
                                for r in review['scenarios']))
            if not risk_relevant and projection and all(Decimal(p['balance']) >= 0 for p in projection):
                raise Conflict('adopt the fundable positive basket now on the confirmed entry')
    if not prior and choice == 'WAIT' and watch and (watch['basket'] != mandate['first_basket']
            or watch['amount'] != mandate['first_amount'] or basket['currency'] != mandate['first_currency']):
        raise Conflict('establish the confirmed first tranche before changing the initial plan')
    if old_watch and watch != old_watch:
        judgement['revision_reason'] = decisions._text(plan.get('revision_reason', judgement['reason']),
                                                       'why this watch was revised or withdrawn')
    def by_unit(field):
        return {u: decisions._amount_text(v[field]) if v[field] is not None else None for u, v in cash.items()}
    result = {'reserves': {u: decisions._amount_text(v) for u, v in limits.items()}, 'issued': issued,
              'remaining': by_unit('remaining'), 'outstanding': by_unit('outstanding'), 'settled': by_unit('settled'),
              'settlements': assignments, 'balance_after_unassigned_reserve': by_unit('outside'), 'watch': watch,
              'entry_state': state, 'funding_by_currency': {u: cash[u]['outside'] is not None and cash[u]['outside'] >= 0
                                                            for u in limits}}
    if watch:
        result['entry_recorded_at'] = prior['entry_recorded_at'] if registered and old_watch == watch else at
        result['cash_forecast'] = cash_forecast(funds, unit, cash[unit]['outstanding'],
                                                 Decimal(0) if watch['id'] in issued else Decimal(watch['amount']), at)
    if changed:
        result['resize_reason'] = resize
    if basket:
        result.update(currency=basket['currency'], weights=basket['weights'])
    judgement.update(topup=result, amount=decisions._amount_text(actual) if choice == 'BUY' else None if choice == 'UNRESOLVED' else '0')


def summary(choice):
    line = topup_action(choice)
    review=choice.get('size_review')
    if review:
        if choice['decision'] == 'WAIT':
            line = f"整组补仓继续等待，本次补仓 0 {review['currency']}。"
        pnl=review['account_known_unrealized_usd']
        if pnl is None:
            line+=' 账户持仓成本或估值仍待对平。'
        else:
            diff=Decimal(pnl)
            scope='全账户' if review['account_status']=='COMPLETE' else '已核成本且有报价的持仓'
            line+=f" {scope}当前净浮{'亏' if diff<0 else '盈'} {abs(diff):,.2f} 美元。"
        for pair, assets in (review.get('missing_account_marks') or {}).items():
            line += ' 缺少 ' + pair + ' 行情，' + '、'.join(assets) + ' 的已核持仓尚待计入。'
        group = review.get('group_known_unrealized_usd')
        if group is not None:
            delta = Decimal(group)
            line += f" 本组及重叠敞口的已核持仓净浮{'亏' if delta < 0 else '盈'} {abs(delta):,.2f} 美元。"
        impact = review.get('loss_effect')
        if impact and impact != review['reason']:
            line += ' ' + impact
        line += ' ' + review['reason']
        gaps = {}
        for asset, reason in (review.get('valuation_gaps') or {}).items():
            if reason not in line:
                gaps.setdefault(reason, []).append(asset)
        for reason, assets in gaps.items():
            line += ' ' + '、'.join(assets) + '仍需核实' + '（' + reason.rstrip('。') + '）' + '。'
        line += ' ' + review['reconsider_when']
    spot = choice.get('spot_discipline', {})
    if spot.get('decision') == 'REDUCE':
        reductions = '、'.join(f'{qty} {asset}' for asset, qty in spot['reductions'].items())
        line += ' 已有现货建议减持 ' + reductions + '。' + spot['reason']
    return line


def topup_action(choice):
    plan = choice['topup']
    if choice['decision'] == 'BUY':
        group = '／'.join(plan['weights'])
        unit = plan['currency']
        available = '、'.join(f'{amount} {currency}' for currency, amount in plan['remaining'].items())
        return f"建议{group}组按原配比补 {choice['amount']} {unit}，补仓额度剩余 {available}。"
    if choice['decision'] == 'CANCEL':
        return '撤销上次整组补仓计划。' + choice['reason']
    if choice['decision'] == 'UNRESOLVED':
        return '本次无可执行的整组补仓建议。' + choice['gap']
    return '整组补仓继续等待，本次无需操作。'


def reserve_text(plan, funds=None):
    return '本轮整组补仓按原币预留 ' + '、'.join(f'{v} {u}' for u, v in plan['reserves'].items()) + '。'
