"""Carry the whole-basket reserve and its conditional recommendations across policy dates."""
import re
from decimal import Decimal
from zoneinfo import ZoneInfo

from .codec import Conflict, encode, fingerprint, millis, utc
from . import trading_decisions as decisions, trading_entry
from .trading_accounts import STABLECOINS, STABLE_POOL
from .trading_report import sentences


def reserve_total(values):
    # Original plans carried two funding components. Their sum is the carried mandate.
    if not isinstance(values, dict) or not values or not (values.keys() <= set(STABLECOINS) or values.keys() == {STABLE_POOL}):
        raise ValueError('give the shared USDC+USDT reserve once')
    return sum(decisions._decimal(v, 'top-up reserve') for v in values.values())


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


def settlement_refs(funds, issued, prior, additions=None):
    assignments = {key: list(refs) for key, refs in prior.items()}
    for key, refs in (additions or {}).items():
        if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
            raise ValueError('name actual account receipt IDs assigned to an issued tranche')
        if not set(assignments.get(key, ())).issubset(refs):
            raise Conflict('retain the cash receipts already reconciled to this tranche')
        assignments[key] = list(refs)
    for reference, event in funds.get('cash_events', {}).items():
        key = event.get('recommendation')
        if key in issued and event['kind'] == 'SPEND' and reference not in assignments.get(key, ()):
            assignments.setdefault(key, []).append(reference)
    return assignments


def settled_amounts(funds, issued, assignments, *, cap_at_advice=False):
    paid = {}
    matched = set()
    for key, item in issued.items():
        unit, amount = item['currency'], Decimal(item['amount'])
        if unit not in STABLECOINS:
            raise Conflict('issued basket must settle in the shared stablecoins')
        settled = Decimal(0)
        for reference in assignments.get(key, ()):
            event = funds.get('cash_events', {}).get(reference)
            if (reference in matched or not event or event['kind'] != 'SPEND' or event['currency'] not in STABLECOINS
                    or event.get('recommendation') != key or not event.get('active', True)
                    or event['asset'] not in item.get('weights', {}) or not item.get('issued_at')
                    or millis(event['settles_at']) < millis(item['issued_at'])):
                raise Conflict('bind a distinct completed stablecoin debit for this issued basket')
            matched.add(reference)
            as_of = funds.get('eligible_as_of', {}).get(event['currency'])
            if as_of and millis(as_of) >= millis(event['settles_at']):
                settled += Decimal(event['quantity'])
        if settled > amount and not cap_at_advice:
            raise Conflict('the attributed debits exceed this recommendation')
        paid[key] = min(amount, settled)
    if set(assignments) - issued.keys():
        raise Conflict('retain the issued recommendation for each attributed cash receipt')
    return paid


def reserve_balances(funds, limit, issued, assignments):
    paid = sum(settled_amounts(funds, issued, assignments).values(), Decimal(0))
    used = sum((Decimal(item['amount']) for item in issued.values()), Decimal(0))
    if limit < used:
        raise Conflict('preserve the shared capital already assigned to issued tranches')
    remaining, outstanding = limit - used, used - paid
    pool = funds['pool']
    free = (None if pool['eligible'] is None else Decimal(pool['eligible']) - Decimal(pool['monthly'])
            - remaining - outstanding - Decimal(pool.get('monthly_pending', '0')))
    return {'remaining': remaining, 'outstanding': outstanding, 'settled': paid, 'outside': free}


def cash_forecast(funds, outstanding, amount, at):
    pool = funds['pool']
    eligible, dates = pool['eligible'], pool['scheduled_dates']
    if eligible is None or not dates:
        return None
    available = Decimal(eligible) - outstanding - amount
    rows = []
    inflows = sorted((event for event in funds.get('cash_events', {}).values()
                      if event['kind'] == 'MATURITY' and event['currency'] in STABLECOINS and event.get('active', True)
                      and millis(event['settles_at']) > millis(at)), key=lambda event: millis(event['settles_at']))
    for day, commitment in sorted(dates.items()):
        # Only cash already due before the contribution day is dependable without a known intraday schedule.
        while inflows and utc(inflows[0]['settles_at']).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat() < day:
            available += Decimal(inflows.pop(0)['quantity'])
        available -= Decimal(commitment)
        rows.append({'date': day, 'contribution': commitment, 'balance': decisions._amount_text(available)})
    return rows


def held_group_downside(group, estimates, horizon, fx):
    from .trading_accounts import COMMON_EXPOSURES
    total = Decimal(0)
    gaps = []
    proxies = {}
    valued = False
    def adverse_usd(asset):
        estimate = estimates.get(asset, {})
        unit = estimate.get('currency')
        rate = '1' if unit == 'USD' else (fx.get(unit) or {}).get('price_usd')
        if horizon and estimate.get('horizon') == horizon and rate:
            return Decimal(estimate['adverse']) * Decimal(rate)
        return None
    for asset, row in group.items():
        amount = row.get('quantity')
        if amount is not None and Decimal(amount) == 0:
            continue
        price = adverse_usd(asset)
        if price is None and row.get('price_usd'):
            # Share classes share an index shock. Each continues to use its own observed mark and cost.
            peers = next((p for p in COMMON_EXPOSURES.values() if asset in p), ())
            for peer in peers:
                other = (group.get(peer) or {}).get('price_usd')
                adverse = adverse_usd(peer)
                if other and adverse is not None and Decimal(other) > 0:
                    price = Decimal(row['price_usd']) * adverse / Decimal(other)
                    proxies[asset] = {'index_peer': peer, 'return_ratio': decisions._amount_text(adverse / Decimal(other))}
                    break
        priced = Decimal(row.get('priced_cost_quantity', '0'))
        if amount is None or Decimal(amount) != priced or row.get('open_cost_usd') is None or price is None:
            gaps.append(asset)
        if amount is not None and priced > 0 and price is not None and row.get('open_cost_usd') is not None:
            total += priced * price - Decimal(row['open_cost_usd'])
            valued = True
    return (total if valued or not gaps else None), gaps, proxies


def size_review(funds, basket, tranche, terms, outstanding, at, authored, chosen, comparison=None, settled=Decimal(0)):
    from .trading_accounts import COMMON_EXPOSURES, marginal_cash_yield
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
    cost = assumptions.get('cost_pct')
    if cost is not None:
        cost = decisions._decimal(cost, 'combined trading, conversion and funding costs')
        decisions._text(assumptions.get('cost_basis'), 'source of the estimated transaction costs')
    base = adverse = Decimal(0)
    gaps = {}
    horizons = set()
    basket_estimates = []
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
        basket_estimates.append(estimate)
        share = Decimal(str(weight)) / 100
        base += share * (Decimal(estimate['base']) / entry - 1)
        adverse += share * (Decimal(estimate['adverse']) / entry - 1)
    comparable = not gaps and len(horizons) == 1
    net_before_cash = None
    if comparison:
        net_before_cash = (Decimal(comparison['net_advantage_pct']) + Decimal(comparison['cash_return_pct'])) / 100
    elif comparable and cost is not None:
        _, days = trading_entry.cash_holding_period(basket_estimates, assumptions)
        if days is not None:
            net_before_cash = base - cost / 100
    horizon = next(iter(horizons)) if comparable else None
    estimates = {v['holding_estimate']['asset']: v['holding_estimate'] for v in terms.values() if v.get('holding_estimate')}
    existing_downside, held_gaps, proxies = held_group_downside(group, estimates, horizon, funds.get('valuation_fx', {}))
    scenarios = []
    for amount in (Decimal(0), reduced, full):
        additional = max(Decimal(0), amount - settled)
        yield_basis = marginal_cash_yield(funds, additional)
        cash_return = None
        if yield_basis and type(days) is int and days > 0:
            cash_return = Decimal(yield_basis['annual_pct']) * days / 365
        if comparison and amount == chosen and comparison.get('cash_reference'):
            yield_basis = {'rate_type': comparison.get('cash_rate_type', 'DATED_REFERENCE'),
                           'reference': comparison['cash_reference']}
            cash_return = Decimal(comparison['cash_return_pct'])
        upper = (yield_basis or {}).get('rate_type') == 'UPPER_BOUND'
        advantage = (additional * (net_before_cash - cash_return / 100)
                     if net_before_cash is not None and cash_return is not None else None)
        added = {a: decisions._amount_text(additional * Decimal(str(w)) / 100) for a, w in basket['weights'].items()}
        stress = None if not comparable or not settlement else additional * adverse * Decimal(settlement)
        additional_loss = Decimal(0) if not additional else stress
        combined = existing_downside + additional_loss if existing_downside is not None and additional_loss is not None else None
        scenarios.append({
            'amount': decisions._amount_text(amount), 'added_exposure': added,
            'known_group_adverse_pnl_usd': decisions._amount_text(combined) if combined is not None else None,
            'group_adverse_pnl_usd': decisions._amount_text(combined) if combined is not None and not held_gaps else None,
            'adverse_change_usd': '0' if not additional else None if stress is None else decisions._amount_text(stress),
            'cash_yield_basis': yield_basis, 'cash_return_pct': str(cash_return) if cash_return is not None and not upper else None,
            'cash_return_upper_pct': str(cash_return) if upper and cash_return is not None else None,
            'advantage_vs_cash': '0' if not additional else decisions._amount_text(advantage) if advantage is not None and not upper else None,
            'advantage_floor_vs_cash': decisions._amount_text(advantage) if advantage is not None and upper else None,
            'after_contributions': cash_forecast(funds, outstanding, additional, at)})
    full_case = scenarios[-1]
    return {'account_status': account['status'], 'account_known_unrealized_usd': account.get('known_unrealized_usd'),
            'group_known_unrealized_usd': decisions._amount_text(group_pnl) if group_pnl is not None else None,
            'loss_effect': loss_effect, 'existing_group_stress_gaps': held_gaps, 'index_stress_proxies': proxies,
            'group_cost_gaps': unknown, 'valuation_gaps': gaps, 'missing_account_marks': unvalued, 'marks_as_of': times,
            'common_horizon': horizon, 'horizon_days': days,
            'cash_return_pct': full_case['cash_return_pct'], 'cash_return_upper_pct': full_case['cash_return_upper_pct'],
            'cost_pct': str(cost) if cost is not None else None, 'cost_basis': assumptions.get('cost_basis'),
            'cash_comparison_gap': None if full_case['advantage_vs_cash'] is not None else
                '已知理财年利率上限，实际资金档位待核' if full_case['cash_return_upper_pct'] is not None else
                '需对齐各成分持有价值、持币收益与费用的同一期限',
            'currency': currency, 'cash_pool': funds['pool'], 'selected_amount':decisions._amount_text(chosen), 'scenarios': scenarios,
            'cash_rate_type': (full_case['cash_yield_basis'] or {}).get('rate_type'),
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
    limit = reserve_total(plan.get('reserves', old_limits))
    old_limit = reserve_total(old_limits)
    changed = limit != old_limit
    if changed:
        resize = decisions._text(plan.get('resize_reason'), 'why revised account assets, exposure or opportunity justify resizing')
    funds = (policy.get('account_view') or {}).get('planning_funds', {})
    issued = dict(prior.get('issued', {}))
    assignments = settlement_refs(funds, issued, prior.get('settlements', {}), plan.get('settlements'))
    cash = reserve_balances(funds, limit, issued, assignments)
    if limit > old_limit and (cash['outside'] is None or cash['outside'] < 0):
        raise Conflict('the increased reserve and outstanding advice must fit the shared pool')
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
        if not basket or basket['currency'] not in STABLECOINS or Decimal(watch['amount']) <= 0:
            raise ValueError('select a confirmed whole basket and a positive tranche in its settlement currency')
        unit = basket['currency']
        from .trading_accounts import COMMON_EXPOSURES
        risk_assets = set(basket['weights'])
        for peers in COMMON_EXPOSURES.values():
            if risk_assets.intersection(peers):
                risk_assets.update(peers)
        terms = {k: v for k, v in selected.items() if k.startswith('valuation/')
                 and risk_assets.intersection(v.get('assets', ()))}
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
        if not repeated and Decimal(watch['amount']) > cash['remaining']:
            raise ValueError('the proposed tranche exceeds the shared reserve')
        if choice == 'BUY':
            if old_watch != watch or prior_result.get('decision') not in ('WAIT', 'BUY', 'UNRESOLVED'):
                raise Conflict('buy only on the previously adopted basket entry and size')
            if repeated and prior_result.get('basket_comparison'):
                actual = Decimal(issued[watch['id']]['amount'])
                judgement.update(trigger=prior_result['trigger'], basket_comparison=prior_result['basket_comparison'])
            else:
                actual = decisions._decimal(plan.get('amount', watch['amount']), 'recommended original-currency amount')
                if not 0 < actual <= Decimal(watch['amount']) or actual > cash['remaining']:
                    raise ValueError('the actionable amount must fit this watch and the shared reserve')
                if actual != Decimal(watch['amount']):
                    judgement['amount_reason'] = decisions._text(plan.get('amount_reason'), 'why this tranche size now fits')
                eligible = funds['pool']['eligible']
                monthly_pending = Decimal(funds['pool'].get('monthly_pending','0'))
                if eligible is None or Decimal(eligible) < cash['outstanding'] + monthly_pending + actual:
                    raise Conflict('the tranche and pending debits must fit currently available shared cash')
                forecast = cash_forecast(funds, cash['outstanding'] + monthly_pending, actual, at)
                if not forecast or any(Decimal(row['balance']) < 0 for row in forecast):
                    raise Conflict('keep the pooled contributions funded on each registered date')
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
                judgement['trigger'] = {**trigger, 'observation': observed, 'assessment': decisions._text(
                    plan.get('trigger_reason'), 'why buying this basket beats waiting now')}
                issued[watch['id']] = {**{k: watch[k] for k in ('basket', 'entry', 'valid_through')},
                                       'amount': decisions._amount_text(actual), 'currency': unit, 'weights': basket['weights'],
                                       'issued_at': at, 'signal': signal}
                cash = reserve_balances(funds, limit, issued, assignments)
    elif choice == 'BUY':
        raise ValueError('an actionable top-up needs the prior watch')
    review=None
    if basket and watch and funds.get('cost_account'):
        earlier = {key: item for key, item in issued.items() if key != watch['id']}
        earlier_paid = {key: refs for key, refs in assignments.items() if key in earlier}
        others = reserve_balances(funds, limit, earlier, earlier_paid)
        review = size_review(funds, basket, watch['amount'], terms, others['outstanding'] + Decimal(funds['pool'].get('monthly_pending','0')), at,
                             plan.get('size_review'), actual or Decimal(0), judgement.get('basket_comparison'),
                             settled=cash['settled'] - others['settled'])
        if choice == 'UNRESOLVED':
            review['selected_amount'] = None
        judgement['size_review'] = review
    if (choice == 'WAIT' and registered and watch == old_watch and plan.get('observation') and
            plan.get('basket_comparison') and cash['outside'] is not None and cash['outside'] >= 0):
        source = terms.get(watch['entry']['source'], {})
        try:
            observed = entry_observation(db, plan['observation'], source, watch['entry'], prior['entry_recorded_at'], at, execution_basis=execution_basis)
            trading_entry.basket_value(db, plan['basket_comparison'], basket['weights'], terms, at,
                                       millis(prior['entry_recorded_at']), observed, funds, unit, Decimal(watch['amount']), execution_basis=execution_basis)
        except (ValueError, Conflict):
            pass
        else:
            projection = cash_forecast(funds, cash['outstanding'], Decimal(watch['amount']), at)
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
    def pooled(value):
        return {STABLE_POOL: decisions._amount_text(value) if value is not None else None}
    result = {'reserves': pooled(limit), 'issued': issued, 'remaining': pooled(cash['remaining']),
              'outstanding': pooled(cash['outstanding']), 'settled': pooled(cash['settled']), 'settlements': assignments,
              'balance_after_unassigned_reserve': pooled(cash['outside']), 'watch': watch, 'entry_state': state,
              'funding_by_currency': {STABLE_POOL: cash['outside'] is not None and cash['outside'] >= 0}}
    if watch:
        result['entry_recorded_at'] = prior['entry_recorded_at'] if registered and old_watch == watch else at
        result['cash_forecast'] = cash_forecast(funds, cash['outstanding'] + Decimal(funds['pool'].get('monthly_pending','0')),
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
        pool = review.get('cash_pool')
        if pool and pool['eligible'] is not None:
            line += f" USDC 与 USDT 合计已核可调配 {Decimal(pool['eligible']):,.2f}。"
            scenarios = review['scenarios']
            if all(s.get('after_contributions') for s in scenarios):
                day = scenarios[0]['after_contributions'][-1]['date']
                paths = '、'.join(f"补 {s['amount']} 余 {Decimal(s['after_contributions'][-1]['balance']):,.2f}" for s in scenarios)
                line += f" 留出截至 {day} 的定投后，{paths}。"
            full = scenarios[-1]
            source = full.get('cash_yield_basis') or {}
            if source.get('rate_type') == 'MARGINAL' and full.get('cash_return_pct') is not None:
                source_text = '、'.join(f"{qty} {unit}" for unit, qty in source['legs'].items())
                line += (f" 以保留 {source_text} 测算，适用年利率 {Decimal(source['annual_pct']):.2f}%，"
                         f"若该档利率延续 {review['horizon_days']} 天，预计收益 {Decimal(full['cash_return_pct']):.2f}%。")
            elif full.get('cash_return_upper_pct') is not None:
                line += (f" 当前凭据只核到理财展示上限，按该上限持续 {review['horizon_days']} 天测算，"
                         f"持币收益最多 {Decimal(full['cash_return_upper_pct']):.2f}%，实际资金档位待核。")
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
    if STABLE_POOL in plan['reserves']:
        return '整组补仓共预留 ' + plan['reserves'][STABLE_POOL] + ' ' + STABLE_POOL + '。'
    return '本轮整组补仓按原币预留 ' + '、'.join(f'{v} {u}' for u, v in plan['reserves'].items()) + '。'
