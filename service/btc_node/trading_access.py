"""Evidence of access to the actual product. A market is not an account permission."""
from collections import Counter
from decimal import Decimal, InvalidOperation

from .codec import millis


def _known(value, cutoff):
    try:
        return bool(value and millis(value) <= cutoff)
    except (TypeError, ValueError, AttributeError):
        return False


def _positive(value):
    try:
        number = Decimal(str(value))
        return number.is_finite() and number > 0
    except InvalidOperation:
        return False


def _settled(positions, cutoff):
    """A matched share and cash pair proves a single past settlement, not solvency.

    Use the posting identities across instruments. An ambiguous match
    must not be counted twice even if the statement is split into fills.
    """
    hits, uses = {}, Counter()
    for asset, holding in positions.items():
        for row in (holding.get('acquisition_cost') or {}).get('settlements', []):
            refs = row.get('settlement_refs')
            if not (_known(row.get('time'), cutoff) and _known(row.get('settlement_at'), cutoff)
                    and row.get('settlement_status') == 'MATCHED_ACTUAL_CASH'
                    and row.get('unit') and _positive(row.get('amount')) and _positive(row.get('quantity'))
                    and isinstance(refs, list) and len(refs) == 2 and all(isinstance(k, str) and k for k in refs)):
                continue
            hits.setdefault(asset, []).append(row)
            uses.update(refs)
    result = {}
    for asset, rows in hits.items():
        pairs = [row for row in rows if all(uses[k] == 1 for k in row['settlement_refs'])]
        if pairs:
            result[asset] = {'matched_fills': len(pairs), 'units': sorted({r['unit'] for r in pairs}),
                             'first': min((r['settlement_at'] for r in pairs), key=millis),
                             'last': max((r['settlement_at'] for r in pairs), key=millis)}
    return result


def _entry_sensitivity(sizes):
    """Challenge waiting and staged entry at the same horizon and total cash.

    A two-case crossing describes how much weight the stress case would
    need, never how likely it is. Never manufacture a fee for another size.
    """
    from .trading_decisions import _amount_text as amount
    from .trading_comparison import _switch_level
    counts = Counter(item['cash'] for item in sizes)
    prior = None
    for current in sizes:
        # The unused cash stays at par in both alternatives. A comparison
        # across sizes requires one unambiguous charge schedule at each size.
        unique = counts[current['cash']] == 1
        for other in (None, prior) if unique and prior else (None,):
            change = {}
            for method in ('after_buy', 'same_exit_fee'):
                base, stress = (Decimal(current['scenarios'][case][method]) -
                                (Decimal(other['scenarios'][case][method]) if other else 0)
                                for case in ('base', 'adverse'))
                if other:
                    change[method] = {'base': amount(base), 'adverse': amount(stress)}
                target = change if other else current
                if method == 'same_exit_fee':
                    # Cash already includes the entry charge. Freeze each
                    # historical fee in settlement units. Only the terminal
                    # proceeds scale with a common change of entry prices.
                    cost = Decimal(current['cash']) + Decimal(current['paid_fee'])
                    if other:
                        cost -= Decimal(other['cash']) + Decimal(other['paid_fee'])
                    levels = {}
                    for case, delta in (('base', base), ('adverse', stress)):
                        point = _switch_level(cost, delta)
                        if point:
                            levels[case] = {k: amount(round(Decimal(v), 4)) for k, v in point.items()}
                    if levels:
                        target['par_after_same_exit_fee'] = levels
                if base > 0 > stress:
                    target.setdefault('adverse_mix_at_par_pct', {})[method] = amount(
                        round(100 * base / (base - stress), 4))
            if other:
                current['over_smaller'] = {'smaller': other['cash'],
                                           'increment': amount(Decimal(current['cash']) - Decimal(other['cash'])),
                                           **change}
        prior = current if unique else None


def _open_risk_test(asset, legs, principal, fee):
    """Hold every other leg fixed and solve for this leg's return at basket parity.

    Use exactly one historical charge on the way in and the same amount
    as an exit sensitivity. Do not price an absent scenario, or treat the
    crossing as a probability, a limit order or a second observation.
    """
    from .trading_decisions import _amount_text as amount

    def pct(value):
        return amount(round(value, 4))

    rows = {}
    for case in ('base', 'adverse'):
        other = sum((paid * Decimal(legs[a]['gross_pct'][case]) / 100
                     for a, paid in principal.items() if a != asset), Decimal(0))
        required = (2 * fee - other) * 100 / principal[asset]
        observed = Decimal(legs[asset]['gross_pct'][case])
        rows[case] = {'model_return_pct': pct(observed),
                      'return_at_par_pct': pct(required),
                      'headroom_pp': pct(observed - required)}
        if required < -100:
            # A negative terminal value is not an attainable price for this leg.
            del rows[case]['return_at_par_pct']
            rows[case]['surplus_at_total_loss'] = amount(other - 2 * fee - principal[asset])
    return rows


def _isolated_costs(samples, study, weights, drivers):
    """Stress one leg using actual principals at each all-in debit.

    Cash retained under a smaller choice stays at par. Do not interpolate a
    fee, blend two schedules at one debit, or compare dissimilar allocations.
    """
    from .codec import identity
    from .trading_decisions import _amount_text as amount
    drivers = sorted(set(drivers).intersection(weights))
    if not drivers:
        return {}
    rows, paired, terms = {}, {}, []
    distinct = len({key[0] for key in samples}) == len(samples)
    for (cash, charges), item in sorted(samples.items()):
        fees = dict(charges)
        principal = {a: cash * Decimal(str(w)) / 100 - fees[a] for a, w in weights.items()}
        terms.append((item['cash'], {a: amount(fees[a]) for a in sorted(fees)}))
        item['single_risk_at_same_exit_fee'] = {
            a: _open_risk_test(a, study['legs'], principal, sum(fees.values())) for a in drivers}
        if not distinct:
            continue
        for asset in drivers:
            # Gross percentages are the original unrounded legs of this
            # same study. Never subtract the displayed, rounded thresholds.
            net = sum(paid * Decimal(study['legs'][a]['gross_pct']['adverse' if a == asset else 'base']) / 100
                      for a, paid in principal.items()) - 2 * sum(fees.values())
            cuts = rows.setdefault(asset, {})
            change = {'change_vs_cash': amount(net)}
            if cuts:
                smaller = next(reversed(cuts))
                change.update(smaller=smaller, over_smaller=amount(net - Decimal(cuts[smaller]['change_vs_cash'])))
            cuts[item['cash']] = change
            # Replace one more leg's base return by its own downside. This
            # measures joint exposure, not likelihood or actual correlation.
            # Keep the same principals, charges and horizon as the isolated test.
            shifts = {}
            for other, paid in sorted(principal.items()):
                if asset == other:
                    continue
                gross = study['legs'][other]['gross_pct']
                move = paid * (Decimal(gross['adverse']) - Decimal(gross['base'])) / 100
                if move:
                    shifts[other] = amount(net + move)
            if shifts:
                paired.setdefault(asset, {})[item['cash']] = shifts
    if not distinct:
        return {}
    return {'isolated_net': rows, **({'paired_net': paired} if paired else {}), 'cost_basis_id': identity(
        study.get('basis'), study['currency'], study['period'], terms,
        {a: [amount(Decimal(str(w))), study['legs'][a].get('valuation')] for a, w in weights.items()})}


def _common_returns(histories, weights, samples, at):
    """Replay each historical debit on identical completed intervals across every leg."""
    from datetime import date
    from .codec import utc
    from .trading_decisions import _amount_text as amount
    if (not histories or histories.keys() != weights.keys() or len(weights) < 2
            or len(samples) != len({cash for cash, _ in samples})):
        return {}
    changes, sources = {}, {}
    for asset, history in histories.items():
        if (not history or history.get('metric') != 'adjusted_return' or history.get('unit') != 'PERCENT'
                or not history.get('periods') or not history.get('source')):
            return {}
        if not isinstance(history['periods'], list) or not all(isinstance(r, dict) for r in history['periods']):
            return {}
        latest = history['periods'][0]
        if (history.get('period') != [latest.get('from'), latest.get('to')]
                or (history.get('value') or {}).get('total_return_pct') != latest.get('total_return_pct')
                or history['source'] in sources.values()):
            return {}
        seen, end = {}, utc(at).date()
        for row in history['periods']:
            try:
                first, last = date.fromisoformat(row['from']), date.fromisoformat(row['to'])
                pct = Decimal(str(row['total_return_pct']))
            except (InvalidOperation, TypeError, KeyError, ValueError):
                return {}
            if last > end or not 90 <= (last - first).days <= 97 or not pct.is_finite() or pct <= -100:
                return {}
            seen[row['from'], row['to']] = pct
            end = first
        changes[asset], sources[asset] = seen, history['source']
    periods = sorted(set.intersection(*(set(s) for s in changes.values())), reverse=True)
    if len(periods) < 2:
        return {}
    rows = []
    for dates in periods:
        net = {}
        for (cash, charges), item in sorted(samples.items()):
            fees = dict(charges)
            gain = sum((cash * Decimal(str(w)) / 100 - fees[a]) * changes[a][dates] / 100 for a, w in weights.items())
            net[item['cash']] = amount(gain - 2 * sum(fees.values()))
        rows.append({'from': dates[0], 'to': dates[1], 'declined': sorted(a for a in changes if changes[a][dates] < 0),
                     'net_vs_cash': net})
    return {'matched_returns': {'basis': 'ADJUSTED_LEGS_SAME_EXIT_FEE', 'sources': sources, 'rows': rows}}


def purchase_costs(account, weights, study, at, *, open_risks=(), histories=None, stress_candidates=()):
    """Reprice actual all-in allocations with the frozen scenario returns.

    Keep only a complete, same-weight, same-settlement-currency basket. A
    historical debit neither sets today's tariff nor proves access to sell.
    """
    legs = study.get('legs') or {}
    if (not account or not weights or study.get('gap') or study.get('unpriced')
            or set(legs) != set(weights) or not study.get('period')
            or not all(v.get('gross_pct') for v in legs.values())):
        return
    from .trading_decisions import _amount_text as amount
    cutoff = millis(at)
    groups, usage = {}, Counter()
    for asset, holding in (account.get('holdings') or {}).items():
        for row in (holding.get('acquisition_cost') or {}).get('settlements', []):
            charge = row.get('purchase_charges') or {}
            refs = row.get('settlement_refs') or []
            usage.update(refs)
            if (asset in weights and charge.get('digest') and _known(charge.get('through'), cutoff)
                    and _known(row.get('time'), cutoff) and _known(row.get('settlement_at'), cutoff)
                    and row.get('settlement_status') == 'MATCHED_ACTUAL_CASH' and row.get('unit') == study['currency']
                    and len(refs) == 2 and row.get('order_id') and _positive(row.get('amount'))
                    and _positive(row.get('quantity')) and row.get('fee') is not None):
                groups.setdefault(charge['digest'], []).append((asset, row))
    samples = {}
    for rows in groups.values():
        charge = rows[0][1]['purchase_charges']
        if (len(rows) != charge['fills'] or len({r['order_id'] for _, r in rows}) != charge['orders']
                or charge['orders'] != len(weights) or any(r['purchase_charges'] != charge or
                   any(usage[ref] != 1 for ref in r['settlement_refs']) for _, r in rows)):
            continue
        legs_paid = {asset: [r for a, r in rows if a == asset] for asset in weights}
        if not all(len({r['order_id'] for r in fills}) == 1 for fills in legs_paid.values()):
            continue
        principal = {a: sum(Decimal(r['amount']) for r in fills) for a, fills in legs_paid.items()}
        fees = {a: sum(Decimal(r['fee']) for r in fills) for a, fills in legs_paid.items()}
        buy = sum(fees.values())
        cash = sum(principal.values()) + buy
        if min(fees.values()) <= 0 or any((principal[a] + fees[a]) * 100 != cash * Decimal(str(weights[a]))
                                          for a in weights):
            continue
        key = cash, tuple(sorted(fees.items()))
        if key not in samples:
            scenarios = {}
            for case in ('base', 'adverse'):
                gross = sum(principal[a] * Decimal(legs[a]['gross_pct'][case]) / 100 for a in weights)
                gain = gross - buy
                scenarios[case] = {'before_fees': amount(gross), 'after_buy': amount(gain),
                                   'same_exit_fee': amount(gain - buy)}
                if gain >= 0:
                    scenarios[case]['other_cost_limit'] = amount(gain)
                    scenarios[case]['proceeds_haircut_pct'] = amount(gain * 100 / (cash + gain))
                else:
                    scenarios[case]['shortfall_before_exit'] = amount(-gain)
            samples[key] = {'cash': amount(cash), 'principal': amount(cash - buy),
                            'paid_fee': amount(buy), 'observations': 0,
                            'last': charge['through'], 'scenarios': scenarios}
        sample = samples[key]
        sample['observations'] += 1
        sample['last'] = max(sample['last'], charge['through'], key=millis)
    if samples:
        sizes = [samples[k] for k in sorted(samples)]
        _entry_sensitivity(sizes)
        observed = _common_returns(histories, weights, samples, at) if study['period'] == 90 else {}
        drivers = set(open_risks)
        if not drivers and observed and stress_candidates:
            # At a reference entry an intact thesis can still lose money. Use
            # only actual declines at the latest *common* horizon to choose
            # which legs to stress. The shocks themselves remain those of
            # the independent holding analysis, not the historical losses.
            last = observed['matched_returns']['rows'][0]
            drivers = set(last['declined']).intersection(stress_candidates)
            if drivers:
                observed['stress_from_declines'] = {'asset_period': [last['from'], last['to']],
                                                     'assets': sorted(drivers)}
        contrasts = _isolated_costs(samples, study, weights, drivers)
        return {'basis': 'HISTORICAL_BUY_COMMISSION_FIXED_USD_PARITY', 'currency': study['currency'],
                'period': study['period'], 'sizes': sizes, **contrasts, **observed}


def observations(policy, basket, at, books=None):
    """Use only the bound member view and already validated native books."""
    account = policy.get('account_view') or {}
    positions = account.get('holdings') or {}
    cutoff = millis(at)
    cash = _settled(positions, cutoff)
    result = {}
    for asset in basket['weights']:
        observed = {}
        position = positions.get(asset) or {}
        if (position.get('quantity_basis') == 'VERIFIED_WALLETS' and position.get('status') == 'NONZERO'
                and not position.get('newer_component_change') and _known(position.get('as_of'), cutoff)):
            wallets = position.get('wallets') or {}
            names = sorted(k for k, item in wallets.items() if _known(item.get('as_of'), cutoff)
                           and _positive(item.get('quantity')))
            if names:
                observed['account'] = {'wallets': names, 'as_of': position['as_of']}
                for k in names:
                    if wallets[k].get('wallet_asset') == 'EQ_' + asset:
                        observed['account']['security'] = 'EQ_' + asset
        trade = (position.get('acquisition_cost') or {}).get('last_observed_purchase') or {}
        if (_known(trade.get('at'), cutoff) and _positive(trade.get('quantity'))
                and _positive(trade.get('cost_usd'))):
            observed['purchase_or_conversion_at'] = trade['at']
        if asset in cash:
            observed['cash_settlement'] = cash[asset]
        matched = (position.get('acquisition_cost') or {}).get('matched_sales') or []
        sales = [r for r in matched if r['unit'] == basket['currency'] and _known(r.get('last'), cutoff)
                 and r.get('wallet') in ('Strategy', 'Spot') and _positive(r.get('proceeds'))
                 and r.get('matched_fills', 0) > 0]
        if sales:
            observed['posted_sales'] = sales
        # observed_books has already bound each symbol, receipt, run,
        # trading session, price side and order limits. A reference mark
        # or historical close is never admitted as a tradable market.
        book = ((books or {}).get(asset) or {}).get('offer') or {}
        rules = book.get('filters') or {}
        event = book.get('observed_ms')
        if (book.get('asset') == asset and book.get('source', {}).get('type') == 'BLOB'
                and type(event) is int and 0 <= cutoff - event <= 15 * 60_000
                and rules.get('LOT_SIZE') and not rules.get('indicative')):
            market = {'currency': book['currency'], 'observed_ms': event, 'source': book['source']}
            if book.get('currency') == basket['currency'] and book.get('asks') and book.get('bids'):
                price, quantity = book['bids'][0]
                if _positive(price) and _positive(quantity) and Decimal(price) < Decimal(book['asks'][0][0]):
                    observed['spot_bid'] = {**market, 'bid': price, 'quantity': quantity}
            elif book.get('currency') == 'USD' and book.get('session_verified') and book.get('rules_source'):
                observed['regular_ask'] = {**market, 'rules': book['rules_source']}
        if observed:
            result[asset] = observed
    return result


def _sale_facts(observed, assets):
    proof = {}
    for asset in assets:
        item = observed.get(asset) or {}
        for name in ('spot_bid', 'posted_sales', 'regular_ask', 'cash_settlement'):
            if item.get(name):
                proof[asset] = name
                break
    return proof


def missed_exit_evidence(group):
    """Identify existing trading facts discarded by an unresolved exit review."""
    check = ((group.get('economics') or {}).get('access') or {}).get('EXIT') or {}
    if check.get('status') != 'UNKNOWN':
        return []
    return sorted(_sale_facts(group.get('product_observations') or {}, check.get('assets', ())))


def split_limits(checks, observed, questions):
    """Only split a check when there is genuine evidence on that question.

    Unknown sub-questions remain explicit. No observation in this module
    can authorize an order, prove legal rights or clear a prior block.
    """
    for kind, check in checks.items():
        if check['status'] != 'UNKNOWN':
            continue
        proven = {}
        if kind == 'EXIT':
            # A question about conversion or redemption cannot erase
            # observations of the independent sale route for this asset.
            # Preserve unproven terms even when that route is visible.
            proven = _sale_facts(observed, check['assets'])
        elif kind == 'CREDIT' and 'PERFORMANCE' in check['gaps']:
            for asset in check['assets']:
                item = observed.get(asset) or {}
                if item.get('cash_settlement'):
                    proven[asset] = 'cash_settlement'
                elif item.get('posted_sales'):
                    proven[asset] = 'posted_sales'
        if not proven:
            continue
        check.update(status='PARTIAL', evidence=proven)
        if kind == 'CREDIT':
            detail = ''
            for key, proof in (('cash_settlement', '历史交割已匹配证券和现金'),
                               ('posted_sales', '同币种卖出已匹配扣减、收入和费用')):
                names = [a for a, k in proven.items() if k == key]
                if names:
                    n = sum(observed[a][key]['matched_fills'] if key == 'cash_settlement'
                            else sum(r['matched_fills'] for r in observed[a][key]) for a in names)
                    detail += '、'.join(names) + f' 的 {n} 笔{proof}。'
            detail += '不能推定未来履约或兑付保障。'
        else:
            check['evidence_for'] = 'TRADING'
            scope = {'spot_bid': '已核同对买盘及交易规则，仍须确认账户卖出权限与整笔净额',
                     'regular_ask': '已核正常盘卖一及交易规则，缺同量退出依据',
                     'cash_settlement': '已核历史证券交割，当前卖出通道另核',
                     'posted_sales': '已核历史卖出入账，当前同量退出另核'}
            detail = ''.join('、'.join(a for a, k in proven.items() if k == key) + ' ' + scope[key] + '。'
                             for key in dict.fromkeys(proven.values()))
        residual = {'TRADING': '本账户当期对该产品的卖出权限、限制和可成交数量',
                    'PERFORMANCE': '该对手方当前的履约能力和整改情况'}
        scope = '、'.join(check['assets'])
        gaps = check['gaps']
        if kind == 'EXIT' and 'TRADING' not in gaps:
            gaps = ['TRADING', *gaps]
        open_items = '、'.join(residual.get(k, questions[kind][k]) for k in gaps)
        check.update(reason=detail + f'{scope} 仍缺{open_items}的依据。',
                     recheck=f'核对适用于 {scope} 的{open_items}。实际成交和交割只作历史对照。')
    return checks
