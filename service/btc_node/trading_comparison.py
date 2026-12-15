"""Compare policy actions and counterfactuals without reserving any additional cash."""
from decimal import Decimal

from . import trading_decisions as dec
from .codec import Conflict, millis


def same_horizon(a, b):
    days = a.get('horizon_days')
    if days or b.get('horizon_days'):
        return bool(days) and days == b.get('horizon_days')
    return bool(a.get('horizon')) and a['horizon'] == b.get('horizon')


def principal(case):
    # Sizing reserves the original tariff before rounding lots. The actual fee can differ.
    reserve = (case.get('charges') or {}).get('reserve_cost_pct', case['cost_pct'])
    budget = Decimal(case['amount']) * (1 - Decimal(reserve) / 100)
    return {a: budget * Decimal(leg['weight']) / 100 * Decimal(leg.get('filled_fraction', '1'))
            for a, leg in case['leg_values'].items()}


def contributions(case, weights):
    """Attribute original quantities, with no credit for cash left idle or missing estimates."""
    capital = principal(case)
    fees = case.get('charges') or {}
    quoted = case['depth_covers_size'] and 'trade_debit' in fees
    reference = case.get('price_basis') == 'MARK' and not case.get('fills')
    detailed = ((quoted or reference) and fees.get('fees_by_asset', {}).keys() == weights.keys()
                and fees.get('quote_units_per_settlement', {}).keys() == weights.keys())
    entry = Decimal(case['estimated_cost'])
    legs = case['leg_values']
    result = {'entry_cost': dec._amount_text(entry), 'principal': {a: dec._amount_text(v) for a, v in capital.items()},
              'missing': sorted(set(weights) - capital.keys() | set(case['valuation_gaps']))}
    if not case['horizon'] or capital.keys() != weights.keys():
        return result
    gross = {}
    for name in ('base', 'adverse', 'holding_risk', 'delayed'):
        values = {a: capital[a] * (Decimal(leg[name]) / Decimal(leg['entry']) - 1)
                  for a, leg in legs.items() if name in leg and a not in result['missing']}
        if values:
            gross[name.upper()] = values
    if result['missing']:
        missing = sum(capital[a] for a in result['missing'])
        if missing:
            result['missing_break_even_pct'] = {
                k: dec._amount_text(100 * (entry - sum(v.values())) / missing)
                for k, v in gross.items() if v.keys() | set(result['missing']) == weights.keys()}
    if detailed:
        result['fee_basis'] = 'REFERENCE' if reference else 'QUOTED_SIZE'
        by_asset = {a: Decimal(v) / Decimal(fees['quote_units_per_settlement'][a])
                    for a, v in fees['fees_by_asset'].items()}
        # Illustrate repeating trading fees only. Neither future tariffs nor a reverse FX trade are observed.
        result['same_exit_fee'] = dec._amount_text(sum(by_asset.values()))
        result['after_same_exit_fee'] = {k: dec._amount_text(Decimal(v) - sum(by_asset.values()))
                                         for k, v in case['outcomes'].items()}
        result['by_asset_after_same_fees'] = {
            k: {a: dec._amount_text(value - 2 * by_asset[a]) for a, value in v.items()} for k, v in gross.items()}
        result['conversion_cost'] = dec._amount_text(entry - sum(by_asset.values()))
    return result


def leave_cash(case, keep):
    """Hold the original other quantities fixed, retaining the original conversion route."""
    view = case['attribution']
    keep = sorted(keep)
    if not keep or 'same_exit_fee' not in view or not set(keep) <= view['principal'].keys():
        return {'status': 'UNPRICED'}
    fees = case['charges']
    retained = sum(Decimal(view['principal'][a]) + Decimal(fees['fees_by_asset'][a]) /
                   Decimal(fees['quote_units_per_settlement'][a]) for a in view['principal'] if a not in keep)
    net = {k: dec._amount_text(sum(Decimal(v[a]) for a in keep) - Decimal(view['conversion_cost']))
           for k, v in view['by_asset_after_same_fees'].items() if set(keep) <= v.keys()}
    status = 'REFERENCE' if view.get('fee_basis') == 'REFERENCE' else 'SCENARIO'
    return {'status': status if net else 'UNPRICED', 'assets': keep,
            'additional_cash_held': dec._amount_text(retained), 'after_same_exit_fee': net}


def _no_fill_outcomes(row, trial, paired):
    view = row['attribution']
    if view['missing']:
        return trial.get('retain_unvalued', {}).get('after_same_exit_fee', {})
    return view['after_same_exit_fee'] if paired else row['outcomes']


def cash_alternatives(cases, weights):
    """Preserve the measurable alternatives even before an analyst proposes new weights."""
    previous = None
    for case in cases:
        view = case['attribution']
        trial = {}
        # Exclude missing valuations together. Valued does not mean discounted.
        missing = set(view['missing'])
        if missing and weights.keys() - missing:
            trial['retain_unvalued'] = leave_cash(case, weights.keys() - missing)
        elif not missing and len(weights) > 1 and 'same_exit_fee' in view:
            trial['leave_out'] = {a: leave_cash(case, weights.keys() - {a}) for a in weights}

        # Compare identical cash budgets if neither waiting trigger ever arrives.
        # No forecast of a future fee, price or trigger is required for this comparison.
        if previous and previous['price_basis'] == case['price_basis'] and same_horizon(previous, case):
            prior = previous['attribution']
            paired = 'same_exit_fee' in view and 'same_exit_fee' in prior
            first = _no_fill_outcomes(previous, previous.get('research_only', {}), paired)
            full = _no_fill_outcomes(case, trial, paired)
            if missing == set(prior['missing']) and first and first.keys() == full.keys():
                trial['no_later_fill'] = {
                    'first_pct': previous['pct'], 'assets': sorted(weights.keys() - missing),
                    'fees': 'REPEAT_ENTRY' if paired else 'ENTRY_ONLY',
                    'wait': '0', 'first_only': first, 'now': full,
                    'now_minus_first': {k: dec._amount_text(Decimal(v) - Decimal(first[k])) for k, v in full.items()}}
        if trial:
            case['research_only'] = trial
        previous = case


def compare_paths(cases, paths):
    """Stress a common basket entry price at a later date, preserving the original terminal value."""
    if not isinstance(paths, list):
        raise ValueError('paths must be a list of same-horizon price and evidence assumptions')
    by_pct = {Decimal(c['pct']): c for c in cases}
    for path in paths:
        keys = {'pct', 'first_pct', 'scenario', 'wait_price', 'wait_evidence', 'basis'}
        if not isinstance(path, dict) or set(path) != keys:
            raise ValueError('give pct, first_pct, scenario, wait_price, wait_evidence and basis for each path')
        full, first = (by_pct.get(dec._decimal(path[k], k)) for k in ('pct', 'first_pct'))
        name = path['scenario']
        if (not full or not first or not isinstance(name, str) or Decimal(first['amount']) >= Decimal(full['amount'])
                or name not in full['outcomes'] or name not in first['outcomes']
                or not same_horizon(full, first)):
            raise Conflict('compare a measured smaller size and a larger size at the same valued horizon')
        now = Decimal(full['outcomes'][name])
        amount = Decimal(full['amount'])
        invested = sum(principal(full).values())
        terminal = invested + now + Decimal(full['estimated_cost'])
        if not invested:
            raise Conflict('a delayed entry needs a priced basket')
        result = {'scenario': name, 'first_pct': first['pct'], 'basis': dec._text(path['basis'], 'path assumptions'),
                  'now': dec._amount_text(now), 'first_only': first['outcomes'][name]}
        for key in ('wait_price', 'wait_evidence'):
            assumption = path[key]
            if assumption is None:  # no entry during this window
                result[key] = {'triggered': False, 'wait': '0', 'staged': first['outcomes'][name]}
                continue
            if not isinstance(assumption, dict) or set(assumption) != {'move_pct', 'cost', 'second_cost'}:
                raise ValueError('model a missed entry with null, or give move_pct and entry costs for full and second orders')
            move = dec._decimal(assumption['move_pct'], 'assumed later basket price change', signed=True)
            if move <= -100:
                raise ValueError('the hypothetical basket price must remain positive')
            multiple = terminal / invested / (1 + move / 100)
            values = {'triggered': True, 'assumptions': assumption}
            for route, fee, size, initial in (('wait', 'cost', amount, Decimal(0)),
                                              ('staged', 'second_cost', amount - Decimal(first['amount']),
                                               Decimal(first['outcomes'][name]))):
                cost = dec._decimal(assumption[fee], 'assumed later entry cost')
                if cost >= size:
                    raise ValueError('price the actual remaining order including its costs')
                values[route] = dec._amount_text(initial + (size - cost) * multiple - size)
            result[key] = values
        full.setdefault('entry_paths', []).append(result)


def protection(raw, price, feasible, choice, scenarios):
    """Per BTC of underlying risk, compare three mutually exclusive routes over one window."""
    if not isinstance(raw, dict) or raw.get('alternative') not in feasible - {choice}:
        raise ValueError('identify the closest feasible alternative in unit_assessment.protection')
    view = {k: dec._text(raw.get(k), k) for k in ('bear', 'reduce_spot', 'hedge', 'scale', 'release')}
    view['alternative'] = raw['alternative']
    low = dec._decimal(raw['recent_low'], 'same contract low') if raw.get('recent_low') is not None else None
    if low is not None:
        if low <= 0:
            raise ValueError('give a positive reference low')
        view['recent_low'] = dec._amount_text(low)
    roles = set()
    for scenario in scenarios:
        role = scenario.get('role')
        if not role:
            continue  # Longer-term sensitivities are not an offset to a near-term position.
        close = Decimal(scenario['exit_price'])
        if (role not in ('CONTINUATION', 'REBOUND', 'RETEST') or
                role == 'CONTINUATION' and (low is None or close >= min(low, price)) or
                role == 'REBOUND' and close <= price or role == 'RETEST' and close != low):
            raise ValueError('compare a break below both the contract price and the low, and a rebound above the contract price')
        roles.add(role)
        change, cost = scenario.get('spot_change'), scenario.get('spot_sale_cost')
        payoff = scenario['net_per_btc']
        scenario['per_btc'] = {
            'bear': change, 'reduce_spot': dec._amount_text(-Decimal(cost)) if cost is not None else None,
            'hold_with_short': (dec._amount_text(Decimal(change) + Decimal(payoff))
                                if change is not None and payoff is not None else None)}
    if not {'CONTINUATION', 'REBOUND'} <= roles or raw.get('gap'):
        view['gap'] = dec._text(raw.get('gap'), 'unpriced continuation or rebound and its effect on the choice')
    # A two-outcome sensitivity is not an estimate of the chance of a crash.
    pair = [s for s in scenarios if s.get('role') in ('CONTINUATION', 'REBOUND')]
    if len(pair) == 2 and 'gap' not in view and all(s['net_per_btc'] is not None for s in pair):
        payoffs = {s['role']: Decimal(s['net_per_btc']) for s in pair}
        gain, loss = payoffs['CONTINUATION'], -payoffs['REBOUND']
        if gain > 0 and loss > 0:
            view['two_case_break_even_pct'] = dec._amount_text(100 * loss / (gain + loss))
    return view


def _case(group, pct):
    share = dec._decimal(pct, 'original compared percentage')
    for case in group.get('cases', []):
        if Decimal(case['pct']) == share and case['leg_values'].keys() == group['weights'].keys():
            return case
    raise Conflict('review a complete set of original entry prices at a measured size')


def _topup_review(group, data, start, end):
    case = _case(group, data.get('pct'))
    capital = principal(case)
    budget = Decimal(case['amount'])
    returns = data.get('returns_pct')
    if not isinstance(returns, dict) or returns.keys() != capital.keys():
        raise ValueError('give observed total returns from the frozen entries for every basket member')
    cash = dec._return_percent(data.get('cash_pct')) / 100
    exit_cost = dec._decimal(data.get('exit_cost'), 'exit costs in the basket funding unit')

    def participate(row):
        spent = principal(row)
        fee = Decimal(row['estimated_cost'])
        remainder = Decimal(row['amount']) - fee - sum(spent.values())
        return (sum(v * dec._return_percent(returns[k]) / 100 for k, v in spent.items())
                - fee + remainder * cash)

    now = participate(case) - exit_cost
    wait = budget * cash
    diff = now - wait
    view = {'decision': group['decision'], 'selected_amount': group['amount'], 'compared_amount': case['amount'],
            'currency': group['currency'], 'price_basis': case['price_basis'], 'returns_pct': returns,
            'cash_pct': data['cash_pct'], 'entry_cost': case['estimated_cost'], 'exit_cost': data['exit_cost'],
            'participate': dec._amount_text(now), 'retain': dec._amount_text(wait),
            'waiting_missed_gain': dec._amount_text(max(Decimal(0), diff)),
            'waiting_avoided_loss': dec._amount_text(max(Decimal(0), -diff))}
    later = data.get('later')
    if later is not None:
        if not isinstance(later, dict) or not later.get('at') or not start < millis(later['at']) < end:
            raise ValueError('a later hypothetical order belongs inside the original window')
        first = _case(group, later['first_pct']) if later.get('first_pct') is not None else None
        available = budget - (Decimal(first['amount']) if first else Decimal(0))
        if available <= 0 or (first and not same_horizon(first, case)):
            raise ValueError('stage a smaller initial purchase over the same horizon')
        available *= 1 + dec._return_percent(later.get('cash_before_pct')) / 100
        cost = dec._decimal(later.get('entry_cost'), 'later order cost')
        total = later.get('returns_pct')
        if not isinstance(total, dict) or total.keys() != capital.keys() or cost >= available:
            raise ValueError('give every later component return and a fundable entry cost')
        gain = sum(Decimal(w) * dec._return_percent(total[a]) for a, w in group['weights'].items()) / 10000
        outcome = ((participate(first) if first else Decimal(0)) + (available - cost) * (1 + gain)
                   - (budget - (Decimal(first['amount']) if first else 0))
                   - dec._decimal(later.get('exit_cost'), 'combined exit costs for the staged route'))
        view.update(later=later, later_net=dec._amount_text(outcome), later_minus_now=dec._amount_text(outcome - now))
    return view, case.get('horizon_days')


def _spot_review(objects, selected, data):
    from . import trading_portfolio
    ref = data.get('portfolio')
    if not isinstance(ref, dict) or type(ref.get('version')) is not int:
        raise ValueError('bind the exact portfolio that assessed the exposure')
    portfolio = objects.get('PLAN', trading_portfolio.OBJECT_ID, version=ref['version'])
    if (not portfolio or dec.binding(portfolio) != ref or
            dec.binding(selected) not in portfolio['payload']['decisions'].values()):
        raise Conflict('the reviewed decision was not in this portfolio')
    asset = dec._text(data.get('asset'), 'original underlying exposure')
    discipline = portfolio['payload']['spot_discipline']
    choice = next((a for a in discipline['assessments'].values() if asset in a['assets']), None)
    if not choice or not any(asset in v.get('assets', []) for k, v in selected['payload']['market_inputs'].items()
                             if k.startswith('valuation/')):
        raise Conflict('review a member that valued this holding')
    amount = dec._decimal(data.get('price'), 'dated spot comparison price')
    if not amount:
        raise ValueError('give a positive initial spot price')
    fee = dec._decimal(data.get('sale_cost'), 'sale cost per unit')
    if fee >= amount:
        raise ValueError('selling costs exceed the original proceeds')
    hold = amount * dec._return_percent(data.get('return_pct')) / 100
    cut = (amount - fee) * dec._return_percent(data.get('cash_pct')) / 100 - fee
    return {'portfolio': ref, 'asset': asset, 'decision': choice['decision'],
            'currency': dec._text(data.get('currency'), 'spot comparison currency'),
            'reduction': discipline.get('reductions', {}).get(asset),
            **{k: data[k] for k in ('price', 'sale_cost', 'return_pct', 'cash_pct')},
            'hold_per_unit': dec._amount_text(hold), 'reduce_per_unit': dec._amount_text(cut),
            'reduce_minus_hold_per_unit': dec._amount_text(cut - hold)}, portfolio['known_ms']


def drawdown(series, start, end):
    # Use comparable, flow-adjusted wealth indices. The endpoints alone cannot establish a peak or trough.
    if not isinstance(series, list) or len(series) < 3:
        raise ValueError('supply dated, flow-adjusted portfolio levels including intermediate observations')
    peak = worst = Decimal(0)
    last = None
    for row in series:
        if not isinstance(row, dict) or not row.get('at'):
            raise ValueError('date each comparable portfolio index level')
        at = millis(row['at'])
        value = dec._decimal(row.get('index'), 'flow-adjusted portfolio index')
        if ((not value and at != end) or (last is None and at != start) or (last is not None and at <= last) or at > end):
            raise ValueError('use a positive flow-adjusted index at increasing times within the original window')
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
        last = at
    if last != end:
        raise ValueError('the portfolio series must end at the comparison cutoff')
    return dec._amount_text(100 * worst)


def review(objects, record, condition, data, known):
    """Score the original recommendation, never infer the investor's execution from a later price."""
    if record['kind'] != 'PLAN' or not data.get('start_at') or not data.get('end_at'):
        raise ValueError('bind an original personal plan and its comparison window')
    payload = record['payload']
    result = payload['result']
    start, end = millis(data['start_at']), millis(data['end_at'])
    origin = record['known_ms']
    deadline = condition.get('observation_end') or condition['review_at']
    due = millis(deadline) if deadline else None
    kind = data.get('kind')
    if kind == 'TOPUP':
        group = result.get('topup', {}).get('groups', {}).get(data.get('basket'))
        if not group or condition['id'] not in group.get('recovery', {}).get('condition_ids', ()):
            raise Conflict('review the original condition of the selected basket')
        view, days = _topup_review(group, data, start, end)
        view.update(basket=data['basket'], pct=data['pct'], horizon_days=days)
        if days:
            due = origin + days * 86400000
    elif (kind == 'HEDGE' and payload['subject'] == dec.POSITION_SUBJECT
          and payload['policy'].get('kind') == 'POSITION' and result.get('unit_assessment')):
        unit = result['unit_assessment']
        if unit.get('protection', {}).get('until'):
            due = millis(unit['protection']['until'])
        values = {k: data.get(k) for k in ('exit_price', 'fees_slippage', 'funding')}
        outcome, = dec.hedge_scenarios(Decimal(unit['current_price']), [{'case': 'OBSERVED', **values}])
        view = {'decision': result['decision'], 'position_status': payload['policy']['position_status'],
                'horizon': unit['horizon'], 'entry': unit['current_price'], 'currency': 'USDT', **outcome}
        if data.get('spot_change') is not None:
            spot = dec._decimal(data['spot_change'], 'spot change per BTC', signed=True)
            view.update(spot_change=dec._amount_text(spot), with_short_per_btc=(
                dec._amount_text(spot + Decimal(outcome['net_per_btc'])) if outcome['net_per_btc'] is not None else None))
    elif kind == 'SPOT':
        view, origin = _spot_review(objects, record, data)
    else:
        raise ValueError('select TOPUP, HEDGE or SPOT for a matching personal plan')
    if start != origin or not start < end <= known or not due or end > due:
        raise Conflict('retain the original decision time and horizon, without look-ahead or extending the window')
    if 'portfolio_indices' in data:
        series = data['portfolio_indices']
        if not isinstance(series, dict) or not series:
            raise ValueError('give comparable named portfolio paths')
        dates = None
        view['observed_drawdown_pct'] = {}
        for name, path in series.items():
            view['observed_drawdown_pct'][name] = drawdown(path, start, end)
            times = [millis(row['at']) for row in path]
            if dates is not None and times != dates:
                raise ValueError('compare drawdowns on the same observation grid')
            dates = times
        view['portfolio_indices'] = series
    return {**view, 'kind': kind, 'target': dec.binding(record), 'condition_id': condition['id'],
            'start_at': data['start_at'], 'end_at': data['end_at'], 'original_review_at': condition['review_at'],
            'due_ms': due, 'interim': end < due, 'hypothetical': True,
            'basis': dec._text(data.get('basis'), 'observed prices, timing, return and cost assumptions')}
