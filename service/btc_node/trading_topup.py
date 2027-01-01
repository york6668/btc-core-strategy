"""Compare supplemental purchases against actual commitments and dated policy budgets."""
import re
from decimal import Decimal
from zoneinfo import ZoneInfo

from .codec import Conflict, millis, utc
from . import trading_decisions as decisions, trading_entry
from .trading_accounts import STABLECOINS
from .trading_report import sentences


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
    if not isinstance(raw, dict) or raw.get('measure') not in ('PRODUCT_PRICE', 'ECONOMIC_VALUE', 'MARKET_CONDITION'):
        raise ValueError('define the basket entry using an actual product price or a test of its economic value')
    is_price = raw['measure'] == 'PRODUCT_PRICE'
    is_condition = raw['measure'] == 'MARKET_CONDITION'
    keys = {'measure', 'asset', 'source', 'quote', 'criterion'} | (
        {'currency', 'ceiling'} if is_price else {'condition_id', 'origin'} if is_condition else {'test'})
    if set(raw) != keys:
        raise ValueError('identify the decisive asset, frozen valuation and observable entry criterion')
    anchor = decisions._ranking_basis(db, valuations, {k: raw[k] for k in ('source', 'quote')},
                                      at, field='entry')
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
    if is_condition:
        check = valuation.get('conditions', {}).get(raw['condition_id'], {})
        if not check.get('origin') or raw['origin'] != check['origin'] or terms['criterion'] != check['criterion']:
            raise Conflict('use this product’s previously registered public condition and exact origin')
        terms.update(condition_id=raw['condition_id'], origin=check['origin'])
    elif is_price:
        unit = decisions._text(raw['currency'], 'price currency per unit of the named product')
        ceiling = decisions._decimal(raw['ceiling'], 'maximum price per unit of the named product')
        if not re.fullmatch('[A-Z][A-Z0-9]{1,9}', unit) or ceiling <= 0 or not quotes_price(anchor['quote'], ceiling, unit):
            raise ValueError('support the per-product price ceiling with the frozen valuation, in its actual quote currency')
        terms.update(currency=unit, ceiling=decisions._amount_text(ceiling))
    else:
        terms['test'] = trading_entry.economic_test(raw['test'], terms['criterion'])
    return terms


def entry_observation(db, observation, terms, entry, known_at, at, *, execution_basis=None, require_met=True):
    after = millis(known_at)
    if entry['measure'] == 'MARKET_CONDITION':
        from .entities import Entities
        check = (terms.get('conditions') or {}).get(entry['condition_id'], {})
        ref = check.get('review_ref')
        if (not ref or not isinstance(observation, dict) or observation.get('review_ref') != ref
                or check.get('origin') != entry['origin'] or check.get('criterion') != entry['criterion']):
            raise Conflict('reprice from the latest review of this product’s original condition')
        review = Entities(db).get('REVIEW', ref['object_id'], version=ref['version'])
        if (not review or decisions.binding(review) != ref or review['scope'] != 'PUBLIC'
                or review['payload']['subject'] != entry['origin']
                or review['payload']['condition_id'] != entry['condition_id'] or not after < review['known_ms'] <= millis(at)):
            raise Conflict('the registered condition requires a subsequent bound public review')
        met = review['payload']['outcome'] == 'SUPPORTED'
        if require_met and not met:
            raise Conflict('the complete registered condition has not been supported')
        return {'asset': entry['asset'], 'review_ref': ref, 'observed_ms': review['known_ms'],
                'outcome': review['payload']['outcome'], 'entry_met': met}
    if entry['measure'] == 'ECONOMIC_VALUE':
        return trading_entry.economics(db, observation, terms, entry, at, after, require_met=require_met)
    proof = trading_entry.ask(db, observation, terms, entry['asset'], at, after, execution_basis=execution_basis)
    if proof['currency'] != entry['currency']:
        raise Conflict('the offer must use the registered entry currency')
    meets_entry = Decimal(proof['price']) <= Decimal(entry['ceiling'])
    if require_met and not meets_entry:
        raise Conflict('the actual executable offer is outside this product entry')
    return proof if require_met else {**proof, 'entry_met': meets_entry}


def cash_forecast(funds, outstanding, amount, at, *, planning=False):
    """Use the same dated inflows and budget exactly once in each scenario."""
    pool = funds['pool']
    eligible = pool.get('planning_eligible', pool.get('eligible')) if planning else pool.get('eligible')
    dates = pool['scheduled_dates']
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


def held_group_change(group, estimates, horizon, fx, days=None, scenario='adverse', *, prior=None):
    """Forward price exposure is independent of historical acquisition costs."""
    from .trading_accounts import COMMON_EXPOSURES
    total, covered, gaps, proxies, changes = Decimal(0), [], [], {}, {}
    dated = {}
    def terminal(asset):
        estimate = estimates.get(asset, {})
        unit = estimate.get('currency')
        rate = '1' if unit == 'USD' else (fx.get(unit) or {}).get('price_usd')
        matched = (estimate.get('horizon') == horizon or '检查点 ' + str(estimate.get('checkpoint')) == horizon
                   or days and estimate.get('horizon_days') == days)
        return Decimal(estimate[scenario]) * Decimal(rate) if horizon and matched and rate and scenario in estimate else None
    for asset, row in group.items():
        quantity, mark = row.get('quantity'), row.get('price_usd')
        if quantity is not None and not Decimal(quantity) and asset not in (prior or {}):
            continue
        value = terminal(asset)
        if value is None and mark:
            peers = next((p for p in COMMON_EXPOSURES.values() if asset in p), ())
            for peer in peers:
                peer_mark = group.get(peer, {}).get('price_usd')
                peer_value = terminal(peer)
                if peer_mark and Decimal(peer_mark) > 0 and peer_value is not None:
                    value = Decimal(mark) * peer_value / Decimal(peer_mark)
                    proxies[asset] = peer
                    break
        if quantity is None or mark is None or value is None:
            gaps.append(asset)
            continue
        change = Decimal(quantity) * (value - Decimal(mark))
        if prior and asset in prior:
            gaps.append(asset)
            if prior[asset] and row.get('mark_as_of') and Decimal(quantity) > 0:
                dated[asset] = {'quantity_as_of': prior[asset], 'mark_as_of': row['mark_as_of'],
                                'change_if_unchanged_usd': decisions._amount_text(change)}
            continue
        changes[asset] = decisions._amount_text(change)
        total += change
        covered.append(asset)
    return {'known_change_usd': decisions._amount_text(total) if covered or not gaps else None,
            'change_usd': decisions._amount_text(total) if not gaps else None,
            'covered_assets': covered, 'change_by_asset_usd': changes, 'gaps': gaps, 'index_proxies': proxies,
            **({'historical_only': dated} if dated else {}),
            'basis': 'CURRENT_QUANTITY_AND_MARK', 'scenario': scenario, 'horizon': horizon,
            'liquidation_cost_included': False}


def held_group_downside(group, estimates, horizon, fx, days=None):
    from .trading_accounts import COMMON_EXPOSURES
    total = Decimal(0)
    gaps = []
    proxies = {}
    valued = False
    def adverse_usd(asset):
        estimate = estimates.get(asset, {})
        unit = estimate.get('currency')
        rate = '1' if unit == 'USD' else (fx.get(unit) or {}).get('price_usd')
        if horizon and (estimate.get('horizon') == horizon or '检查点 ' + str(estimate.get('checkpoint')) == horizon
                        or days and estimate.get('horizon_days') == days) and rate:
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


def compare_sizes(funds, basket, tranche, terms, outstanding, at, assumptions, *, comparison=None,
                  quote_amount=None, settled=Decimal(0), amounts=None, risk_adjusted=False, price_legs=None, decision_case=None, recovery=False):
    from .trading_accounts import risk_members, marginal_cash_yield
    full = Decimal(tranche)
    if amounts is None:
        reduced = decisions._decimal(assumptions.get('reduced_amount', str(full / 2)), 'smaller tranche')
        if not 0 < reduced < full:
            raise ValueError('compare the actual reduced size with waiting and the registered tranche')
        amounts = (Decimal(0), reduced, full)
    account = funds['cost_account']
    positions = account['positions']
    members = risk_members(basket['weights'], funds)
    group = {asset: positions.get(asset, {}) for asset in sorted(members)}
    unvalued = {}
    for asset, position in positions.items():
        pair = position.get('missing_valuation_pair')
        if pair:
            unvalued.setdefault(pair, []).append(asset)
    pnls = [Decimal(item['known_unrealized_usd']) for item in group.values() if 'known_unrealized_usd' in item]
    group_pnl = sum(pnls) if pnls else None
    unknown = [asset for asset, item in group.items() if item.get('quantity') is None or item.get('gap') or
               (Decimal(item['quantity']) and (item.get('known_unrealized_usd') is None or
                Decimal(item.get('priced_cost_quantity', '0')) < Decimal(item['quantity'])))]
    currency = basket['currency']
    settlement = (funds.get('valuation_fx', {}).get(currency) or {}).get('price_usd')
    assumptions = comparison or assumptions
    days = assumptions.get('horizon_days')
    cost = assumptions.get('cost_pct')
    if cost is not None:
        cost = decisions._decimal(cost, 'combined trading, conversion and funding costs', signed=bool(assumptions.get('charges')))
        decisions._text(assumptions.get('cost_basis'), 'source of the estimated transaction costs')
    reserve = (assumptions.get('charges') or {}).get('reserve_cost_pct')
    allocated_cost = Decimal(reserve) if reserve is not None else cost
    invested = Decimal(1) - allocated_cost / 100 if risk_adjusted and cost is not None else Decimal(1)
    if invested <= 0:
        raise ValueError('the estimated costs consume the entire cash budget')
    base = adverse = risk_case = delayed = Decimal(0)
    missing_delay, missing_risk = [], []
    if recovery:
        from .trading_recovery import missing_risk_value, return_ranges
    gaps = {}
    leg_values = {}
    basket_estimates = []
    times = {}
    for asset, weight in basket['weights'].items():
        value = next((v for v in terms.values() if (v.get('holding_estimate') or {}).get('asset') == asset),
                     next((v for v in terms.values() if asset in v.get('assets', ())), {}))
        position = positions.get(asset, {})
        leg = (price_legs or (comparison or {}).get('legs', {})).get(asset, {})
        if recovery and leg.get('valuation') in terms:
            value = terms[leg['valuation']]
        estimate = value.get('holding_estimate') or {}
        measured = estimate.get('asset') == asset
        # A missing mark, FX rate or fill may block pricing, but cannot
        # resolve an outstanding valuation question.
        if recovery and measured:
            if risk_adjusted and missing_risk_value(value, asset, at):
                missing_risk.append(asset)
            if 'delayed' not in estimate and not trading_entry.expired_value(estimate, at):
                missing_delay.append(asset)
        bound = value.get('holding_bounds') or {}
        if bound.get('asset') != asset or trading_entry.expired_value(bound, at):
            bound = {}
        unit = estimate['currency'] if measured else bound.get('currency') or (leg.get('offer') or {}).get('currency', 'USD')
        fx = '1' if unit == 'USD' else (funds.get('valuation_fx', {}).get(unit) or {}).get('price_usd')
        if leg and leg.get('fill') and not leg['fill']['covered']:
            gaps[asset] = leg['fill']['gap']
            continue
        if leg and (risk_adjusted or leg['offer']['currency'] == unit):
            offer = leg['offer']
            offer_to_value, _ = trading_entry.valuation_conversion(funds, offer['currency'], unit, at)
            entry = Decimal(leg.get('fill', {}).get('vwap', offer['price'])) * offer_to_value
            times[asset] = leg['offer']['observed_ms']
        elif position.get('price_usd') and fx:
            entry = Decimal(position['price_usd']) / Decimal(fx)
            times[asset] = position['mark_as_of']
        else:
            gaps[asset] = '缺少可对齐币种的标时估值或卖一'
            continue
        leg_values[asset] = {'entry': decisions._amount_text(entry), 'currency': unit, 'as_of': times[asset],
                             'weight': str(weight)}
        share = Decimal(str(weight)) / 100
        fill = leg.get('fill')
        fraction = Decimal(1)
        if fill:
            spent = Decimal(fill['notional'])
            fraction = spent / (spent + Decimal(fill['unspent']))
            leg_values[asset]['filled_fraction'] = decisions._amount_text(fraction)
        received = trading_entry.received_fraction(assumptions.get('charges'), asset)
        if received != 1:
            fraction *= received
            leg_values[asset]['net_fraction'] = decisions._amount_text(fraction)
        share *= fraction
        if recovery:
            # Quantity, limit and paid price belong to the order, even when its terminal value is unknown.
            if fill:
                leg_values[asset]['worst_entry'] = decisions._amount_text(Decimal(fill['worst_ask']) * offer_to_value)
                leg_values[asset]['net_quantity'] = decisions._amount_text(Decimal(fill['quantity']) * received)
            limit = funds.get('hard_limits', {}).get(asset)
            if limit:
                rate, _ = trading_entry.valuation_conversion(funds, limit['currency'], unit, at)
                leg_values[asset]['user_limit'] = decisions._amount_text(Decimal(limit['max']) * rate)
        if recovery and measured and trading_entry.expired_value(estimate, at):
            gaps[asset] = '估值依据或检查点已过期，需重新估值'
            continue
        if not measured:
            if recovery:
                leg_values[asset]['state'] = (value.get('holding_case') or {}).get('state')
            if bound and recovery:
                leg_values[asset]['bounds'] = bound
            gaps[asset] = value.get('holding_value_gap') or '缺少该标的有依据的同期限单位持有价值'
            continue
        basket_estimates.append(estimate)
        leg_values[asset].update(base=estimate['base'], adverse=estimate['adverse'], horizon=estimate['horizon'],
                                 horizon_days=estimate.get('horizon_days'))
        if recovery:
            leg_values[asset]['ranges'] = estimate.get('ranges', {})
            leg_values[asset]['checkpoint'] = estimate.get('checkpoint')
            leg_values[asset]['state'] = (value.get('holding_case') or {}).get('state')
            for key in ('discount_ceiling', 'ideal_price', 'base_method', 'risk_method'):
                if estimate.get(key):
                    leg_values[asset][key] = estimate[key]
        if estimate.get('linear_driver'):
            leg_values[asset]['linear_driver'] = estimate['linear_driver']
        if recovery and 'delayed' in estimate:
            leg_values[asset]['delayed'] = estimate['delayed']
            delayed += share * (Decimal(estimate['delayed']) / entry - 1)
        base += share * (Decimal(estimate['base']) / entry - 1)
        adverse += share * (Decimal(estimate['adverse']) / entry - 1)
        if risk_adjusted:
            state = (value.get('holding_case') or {}).get('state')
            if state not in ('OPEN_RISK', 'IMPAIRED', 'INTACT'):
                gaps[asset] = '该产品的持有依据仍待核实'
            else:
                terminal = (leg.get('valuation_fx') or {}).get('risk_value') or (leg.get('risk_case') or {}).get('value')
                if recovery and state == 'OPEN_RISK':
                    terminal = estimate.get('risk_value')
                    if terminal is None:
                        continue
                if terminal is None:
                    terminal = estimate['base'] if state == 'INTACT' else estimate['adverse']
                if recovery:
                    leg_values[asset]['holding_risk'] = decisions._amount_text(Decimal(terminal))
                risk_case += share * (Decimal(terminal) / entry - 1)
    durations = {e['horizon_days'] for e in basket_estimates if e.get('horizon_days')}
    if risk_adjusted and not recovery and (len(durations) > 1 or days and durations and days not in durations):
        horizon = None
        for estimate in basket_estimates:
            if days is None or estimate.get('horizon_days') != days:
                gaps[estimate['asset']] = '该项冻结估值的期限与本档比较期限不一致'
    else:
        horizon, days = trading_entry.cash_holding_period(basket_estimates, assumptions, recovery=recovery)
    comparable = bool(basket_estimates) and not gaps and horizon is not None
    net_before_cash = None
    returns = {}
    selection = decision_case or ('HOLDING_RISK' if risk_adjusted and not missing_risk else 'BASE')
    if selection not in ('BASE', 'HOLDING_RISK', 'ADVERSE'):
        raise ValueError('choose BASE, HOLDING_RISK or ADVERSE for the allocation judgement')
    if comparable and cost is not None and (recovery or days is not None):
        gross_cases = {'BASE': base, 'ADVERSE': adverse}
        if risk_adjusted and not missing_risk:
            gross_cases['HOLDING_RISK'] = risk_case
        if recovery and not missing_delay:
            gross_cases['DELAYED'] = delayed
        returns = {name: gross * invested - cost / 100 for name, gross in gross_cases.items()}
        net_before_cash = returns.get(selection)
    if comparison and not risk_adjusted:
        net_before_cash = (Decimal(comparison['net_advantage_pct']) + Decimal(comparison['cash_return_pct'])) / 100
    estimates = {v['holding_estimate']['asset']: v['holding_estimate'] for v in terms.values()
                 if v.get('holding_estimate') and not (recovery and trading_entry.expired_value(v['holding_estimate'], at))}
    # A historical cost still belongs to the dated statement. It cannot
    # establish a current downside, spending limit or shared loss budget.
    prior = funds.get('prior_quantity_times') or {}
    current_group = {a: {**row, 'quantity': None} if a in prior else row for a, row in group.items()}
    existing_downside, held_gaps, proxies = held_group_downside(current_group, estimates, horizon, funds.get('valuation_fx', {}), days)
    forward = held_group_change(group, estimates, horizon, funds.get('valuation_fx', {}), days, prior=prior)
    scenarios = []
    for amount in amounts:
        additional = max(Decimal(0), amount - settled)
        yield_basis = None if recovery else marginal_cash_yield(funds, additional)
        cash_return = None
        if yield_basis and type(days) is int and days > 0:
            cash_return = Decimal(yield_basis['annual_pct']) * days / 365
        if comparison and amount == quote_amount and comparison.get('cash_reference') and not risk_adjusted:
            yield_basis = {'rate_type': comparison.get('cash_rate_type', 'DATED_REFERENCE'),
                           'reference': comparison['cash_reference']}
            cash_return = Decimal(comparison['cash_return_pct'])
        upper = (yield_basis or {}).get('rate_type') == 'UPPER_BOUND'
        dated = risk_adjusted and (yield_basis or {}).get('rate_type') == 'DATED_MARGINAL'
        advantage = (additional * (net_before_cash - cash_return / 100)
                     if net_before_cash is not None and cash_return is not None else None)
        bounds = {}
        if risk_adjusted and yield_basis and type(days) is int and days > 0:
            routes = []
            allocated = None
            if (cost is not None and leg_values.keys() == basket['weights'].keys() and
                    all('filled_fraction' in leg for leg in leg_values.values())):
                allocated = invested * sum(Decimal(leg['weight']) * Decimal(leg.get('net_fraction', leg['filled_fraction'])) / 100
                                           for leg in leg_values.values())
            for route in yield_basis.get('routes', ()):
                cash_pct = Decimal(route['annual_pct']) * days / 365
                thresholds = {}
                for asset, leg in leg_values.items():
                    if cost is None:
                        continue
                    fraction = invested * Decimal(leg.get('net_fraction', leg.get('filled_fraction', '1')))
                    required = Decimal(leg['entry']) * (1 + (cash_pct + cost) / (100 * fraction))
                    target = {'terminal': decisions._amount_text(required), 'currency': leg['currency']}
                    driver = leg.get('linear_driver')
                    if driver and Decimal(leg['base']) != Decimal(leg['adverse']):
                        relative = (required - Decimal(leg['adverse'])) / (Decimal(leg['base']) - Decimal(leg['adverse']))
                        needed = Decimal(driver['adverse']) + relative * (Decimal(driver['base']) - Decimal(driver['adverse']))
                        target.update(metric=driver['metric'], unit=driver['unit'], implied=decisions._amount_text(needed),
                                      extrapolated=not 0 <= relative <= 1)
                    thresholds[asset] = target
                routes.append({**route, 'standalone_break_even': thresholds, 'cash_return_pct': decisions._amount_text(cash_pct),
                               'retained_gain': decisions._amount_text(additional * cash_pct / 100),
                               'advantage': {k: decisions._amount_text(additional * (v - cash_pct / 100))
                                             for k, v in returns.items()}})
                if allocated:
                    routes[-1]['break_even_invested_return_pct'] = decisions._amount_text((cash_pct + cost) / allocated)
            bounds['cash_routes'] = routes
            confirmed = [route for route in routes if route['rate_type'] == 'MARGINAL']
            if confirmed:
                best = max(confirmed, key=lambda route: Decimal(route['annual_pct']))
                bounds.update(confirmed_cash_route=best, confirmed_cash_return_pct=best['cash_return_pct'])
                if selection in best['advantage']:
                    bounds['advantage_ceiling_vs_cash'] = best['advantage'][selection]
        added = {a: decisions._amount_text(additional * invested * Decimal(str(w)) / 100) for a, w in basket['weights'].items()}
        for asset, weight in basket['weights'].items():
            fill = ((price_legs or {}).get(asset) or {}).get('fill')
            received = trading_entry.received_fraction(assumptions.get('charges'), asset)
            if received != 1:
                added[asset] = decisions._amount_text(Decimal(added[asset]) * received)
            if fill and fill.get('covered'):
                used = Decimal(fill['notional'])
                added[asset] = decisions._amount_text(Decimal(added[asset]) * used / (used + Decimal(fill['unspent'])))
        stress = None if not comparable or not settlement else additional * adverse * Decimal(settlement)
        if risk_adjusted and comparable and cost is not None:
            adverse_cash = additional * (adverse * invested - cost / 100)
            bounds['adverse_change_cash'] = decisions._amount_text(adverse_cash)
            stress = adverse_cash * Decimal(settlement) if settlement else None
        additional_loss = Decimal(0) if not additional else stress
        combined = existing_downside + additional_loss if existing_downside is not None and additional_loss is not None else None
        eligible = funds['pool']['eligible']
        available_now = Decimal(eligible) - outstanding - additional if eligible is not None else None
        scenario = {
            'available_after_purchase': decisions._amount_text(available_now) if available_now is not None else None,
            'amount': decisions._amount_text(amount), 'added_exposure': added,
            'known_group_adverse_pnl_usd': decisions._amount_text(combined) if combined is not None else None,
            'group_adverse_pnl_usd': decisions._amount_text(combined) if combined is not None and not held_gaps else None,
            'adverse_change_usd': '0' if not additional else None if stress is None else decisions._amount_text(stress),
            'existing_forward_adverse': forward,
            'combined_forward_adverse_change_usd': decisions._amount_text(Decimal(forward['change_usd']) + additional_loss)
                if forward['change_usd'] is not None and additional_loss is not None else None,
            'after_contributions': cash_forecast(funds, outstanding, additional, at), **bounds}
        if recovery:
            scenario['outcomes'] = {name: decisions._amount_text(additional * value) for name, value in returns.items()}
        else:
            scenario.update({
                'cash_yield_basis': yield_basis, 'cash_return_pct': str(cash_return) if cash_return is not None and not (upper or dated) else None,
                'dated_cash_return_pct': str(cash_return) if dated and cash_return is not None else None,
                'cash_return_upper_pct': str(cash_return) if upper and cash_return is not None else None,
                'advantage_vs_cash': '0' if not additional else decisions._amount_text(advantage) if advantage is not None and not (upper or dated) else None,
                'advantage_floor_vs_cash': decisions._amount_text(advantage) if advantage is not None and upper else None,
                'advantage_vs_dated_cash': decisions._amount_text(advantage) if advantage is not None and dated else None})
        scenarios.append(scenario)
    full_case = scenarios[-1]
    result = {'account_status': account['status'], 'account_known_unrealized_usd': account.get('known_unrealized_usd'),
            'group_known_unrealized_usd': decisions._amount_text(group_pnl) if group_pnl is not None else None,
            'net_basket_return_pct': decisions._amount_text(net_before_cash * 100) if net_before_cash is not None else None,
            'net_returns_pct': {k: decisions._amount_text(v * 100) for k, v in returns.items()},
            'decision_case': selection, 'leg_values': leg_values,
            'price_basis': 'MIXED' if price_legs and price_legs.keys() != basket['weights'].keys() else 'OFFER' if comparison or price_legs else 'MARK',
            'existing_group_stress_gaps': held_gaps, 'index_stress_proxies': proxies,
            'existing_forward_adverse': forward,
            'group_cost_gaps': unknown, 'valuation_gaps': gaps, 'missing_account_marks': unvalued, 'marks_as_of': times,
            'common_horizon': horizon, 'horizon_days': days, 'currency': currency, 'scenarios': scenarios,
            'cost_pct': str(cost) if cost is not None else None, 'cost_basis': assumptions.get('cost_basis')}
    if recovery:
        return {**result, 'delay_value_gaps': missing_delay, 'risk_value_gaps': missing_risk,
                'return_ranges_pct': return_ranges(leg_values, returns, invested, cost)}
    return {**result, 'cash_return_pct': full_case['cash_return_pct'], 'cash_return_upper_pct': full_case['cash_return_upper_pct'],
            'cash_comparison_gap': None if full_case['advantage_vs_cash'] is not None else
                '按最近已观察利率的现金情景比较，利率与余额核对日不同' if full_case.get('dated_cash_return_pct') is not None else
                '已知理财年利率上限，实际资金档位待核' if full_case['cash_return_upper_pct'] is not None else
                '需对齐各成分持有价值、持币收益与费用的同一期限',
            'cash_pool': funds['pool'],
            'cash_rate_type': (full_case['cash_yield_basis'] or {}).get('rate_type'),
            'cash_order': cash_order(scenarios)}


def cash_order(scenarios):
    order = {}
    for row in scenarios:
        if Decimal(row['amount']) <= 0:
            continue
        exact = row.get('advantage_vs_cash')
        floor = row.get('advantage_floor_vs_cash')
        dated = row.get('advantage_vs_dated_cash')
        if exact is not None:
            difference = Decimal(exact)
            rank = 'AHEAD' if difference > 0 else 'BEHIND' if difference < 0 else 'EVEN'
        else:
            ceiling = row.get('advantage_ceiling_vs_cash')
            if dated is not None:
                # A dated tier remains a separate alternative when the confirmed route implies a different choice.
                compared = [Decimal(dated)]
                if row.get('advantage_ceiling_vs_cash') is not None:
                    compared.append(Decimal(row['advantage_ceiling_vs_cash']))
                if min(compared) > 0:
                    rank = 'AHEAD'
                elif max(compared) < 0:
                    rank = 'BEHIND'
                else:
                    rank = 'EVEN' if all(v == 0 for v in compared) else 'UNKNOWN'
            elif floor is not None and Decimal(floor) > 0:
                rank = 'AHEAD'
            elif ceiling is not None and Decimal(ceiling) < 0:
                rank = 'BEHIND'
            else:
                rank = 'UNKNOWN'
        order[row['amount']] = rank
    return order


def funding_paths(review):
    """Identify a current shortfall and the contribution dates each size would leave underfunded."""
    paths = []
    for row in review['scenarios']:
        dates = row.get('after_contributions')
        shortfalls = [d['date'] for d in dates if Decimal(d['balance']) < 0] if dates else None
        now = row.get('available_after_purchase')
        if shortfalls is not None and now is not None and Decimal(now) < 0:
            shortfalls.insert(0, 'NOW')
        paths.append(shortfalls)
    return paths


_CASH = r'(?:同期)?(?:继续)?(?:留存|持币|持现|活期|现金|持有稳定币|holding cash|cash)'
_NEGATION = r'(没有|并未|未能|不再|尚未|并不|不|未)?'
_RELATIVE = r'(?:相较于?|相对于?|相比|比|与|较)\s*' + _CASH
_BASIS = r'(?:相比|比较|的|基础情景|预期|净收益|净回报|净补偿|净优势|净差额|回报|收益|均|分别|都|皆|仍然|仍|已经|已|转为|转|为|是|约|\s)*'
_CASH_CLAIMS = [
    re.compile(_NEGATION + r'(高于|优于|超过|胜过|低于|劣于|不及|不如|低过|持平于|outperforms?|underperforms?)\s*' + _CASH, re.I),
    re.compile(_NEGATION + _RELATIVE + _BASIS + r'(更划算|更合算|更有利|划算|合算|更高|更低|更差|更好|持平|多|少|正|负|[+-](?=\d))'),
    re.compile(r'净(?:补偿|优势|差额)' + _BASIS + _NEGATION + r'([正负])'),
]
_ABOVE_CASH = {'高于', '优于', '超过', '胜过', '正', '+', '多', '更高', '更好', '划算', '更划算', '合算', '更合算', '更有利', 'outperform', 'outperforms'}


def _current_cash_clauses(sentence, registered_rechecks):
    # An explicit return to the present starts a new assertion after a conditional.
    statements = re.split(r'[,，](?=\s*(?:但|不过|然而)?(?:目前|当前|现在|本轮实际))', sentence)
    for statement in statements:
        if statement.strip() in registered_rechecks:
            continue
        current = re.split(r'若|如果|一旦|除非|直到|只有|待到|\bif\b|\bwhen\b', statement, maxsplit=1, flags=re.I)[0]
        # Coordinated prerequisites share their closing 时/才 even across a comma.
        yield from re.split(r'[,，](?!\d{3}\b)(?!\s*(?:且|并且|而且))', current)


def check_conditional_funding(cash, *texts):
    """A prior conditional balance cannot outlive its shortfall in the pinned budget."""
    if 'verified_earn' not in cash or cash.get('conditional_base') is not None:
        return
    for text in texts:
        if not isinstance(text, str):
            continue
        for sentence in sentences(text):
            for clause in _current_cash_clauses(sentence, ()):
                if not re.search(r'理财|活期|赎回|条件(?:余力|资金|额度|预算)', clause):
                    continue  # A valuation or a hypothetical trade can still be conditional.
                if re.search(r'上轮|上期|此前|原先|不再|没有|并未|未计入条件', clause):
                    continue
                if re.search(r'(?:差额|净差|理财|活期|赎回款|份额)\s*[仍暂仅只另可]*'
                             r'(?:计入?|作为?|算作|列为)\s*条件(?:余力|资金|额度|预算|测算|试算)', clause):
                    raise Conflict('本轮没有额外的条件资金。按本轮已核可用额解释留存，去掉沿用的理财差额。')


def check_cash_claim(text, review, *, joint=False):
    """Compare stated present-tense rankings with the signed, same-horizon calculation."""
    order = review.get('cash_order') or cash_order(review['scenarios'])
    sentence_end = r'[。；;！!？?\n]'
    prospective_recheck = r'(?:时|才|之后|以后|方可)\s*(?:再)?(?:重比|重评|复评|复核|重新比较|重新评估)'
    registered_rechecks = {
        sentence.strip()
        for sentence in re.split(sentence_end, review.get('reconsider_when') or '')
        if re.search(prospective_recheck, sentence)
    }
    whole_basket = False
    for sentence in re.split(sentence_end, text or ''):
        if joint:
            if re.search(r'整组|补仓|补\s*\d', sentence):
                whole_basket = True
            elif re.search(r'定投|保护仓|合约|加密组|现货持仓', sentence):
                whole_basket = False
            if not whole_basket:
                continue
        for clause in _current_cash_clauses(sentence, registered_rechecks):
            amounts = [a for a in order if re.search(r'(?<![\d.])' + re.escape(a) + r'(?![\d.])', clause)]
            ranks = {order[a] for a in amounts} if amounts else set(order.values())
            for pattern in _CASH_CLAIMS:
                for match in pattern.finditer(clause):
                    if re.search(r'(?<![同当])时(?!间|点|段|效)|之后|以后|才|方可', clause[match.end():]):
                        continue
                    negated, direction = match.groups()
                    word = direction.lower()
                    rank = 'EVEN' if word.startswith('持平') else 'AHEAD' if word in _ABOVE_CASH else 'BEHIND'
                    allowed = {'AHEAD', 'BEHIND', 'EVEN'} - {rank} if negated else {rank}
                    allowed.add('UNKNOWN')
                    if ranks and (ranks.isdisjoint(allowed) or
                                  (re.search(r'均|两档都|各档都|都比|both', clause, re.I) and ranks - allowed)):
                        raise Conflict('the stated return versus cash contradicts the calculated amount comparison')


def check_joint_sizing(conclusion, records):
    from .trading_recovery import adopted_criteria

    switches = {''.join(value.split()) for row in records.values() if row['payload']['policy']['kind'] == 'MONTHLY'
                for field in ('comparison_at_price', 'risk_acceptance')
                if (value := (row['payload']['result'].get(field) or {}).get('switch_when'))}
    copied = []
    for row in records.values():
        result = row['payload']['result']
        review = result.get('size_review')
        if review:
            check_cash_claim(conclusion, review, joint=True)
        for basket, group in result.get('topup', {}).get('groups', {}).items():
            recovery = group.get('recovery')
            if not recovery or not switches:
                continue
            for field in ('now', 'wait_price', 'wait_evidence'):
                if ''.join(recovery[field].split()) in switches:
                    copied.append(f'{basket}.recovery.{field}')
            criteria = adopted_criteria(group, result['conditions'])
            if not criteria:
                raise Conflict('reassess the outstanding condition of ' + basket)
            if any(''.join(text.split()) in switches for text in criteria):
                copied.append(f'{basket}.reconsider_when')
    if copied:
        raise Conflict('explain the extra tranche’s own price, evidence and cost of waiting independently '
                       'of the scheduled contribution switch_when in ' + ', '.join(copied))


def basket_valuations(selected, basket, funds=None):
    from .trading_accounts import risk_members
    assets = risk_members(basket['weights'], funds)
    return {k: v for k, v in sorted(selected.items()) if k.startswith('valuation/') and assets.intersection(v.get('assets', ()))}
