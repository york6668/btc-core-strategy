"""Size whole-basket additions against one dated, reconciled stablecoin balance."""
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_FLOOR, ROUND_CEILING
from zoneinfo import ZoneInfo

from . import trading_access, trading_comparison, trading_decisions as decisions, trading_entry, trading_topup as topup, trading_recovery
from .codec import Conflict, encode, fingerprint, identity, millis, utc
from .trading_policy import require_current_topup
from .binance_ledger import current_spot_fee, received_fee_known
from .trading_accounts import COMMON_EXPOSURES, STABLECOINS, STABLE_POOL, marginal_cash_yield, reserve_coverage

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


def _buy_exposure(order, remaining, selected, funds, at):
    """Stress a possible fill at the limit. No credit for appreciation or for an unfilled hedge."""
    pair = order['symbol']
    asset, unit = pair[:-4], pair[-4:]
    value = [v['holding_estimate'] for k, v in selected.items()
             if k.startswith('valuation/') and asset in v.get('assets', ())
             and (v.get('holding_estimate') or {}).get('asset') == asset
             and not trading_entry.expired_value(v['holding_estimate'], at)]
    row = {'asset': asset, 'limit': order['price'], 'remaining': amount_text(remaining),
           'open_quote': order['open_quote']}
    if len(value) != 1 or value[0].get('adverse') is None:
        return {**row, 'gap': 'ADVERSE_VALUE_REQUIRED'}
    estimate = value[0]
    fx = funds.get('valuation_fx', {})

    def dollar(currency):
        if currency == 'USD':
            return Decimal(1)
        rate = fx.get(currency) or {}
        if rate.get('as_of') and millis(rate['as_of']) <= millis(at) and Decimal(rate['price_usd']) > 0:
            return Decimal(rate['price_usd'])

    purchase, terminal = dollar(unit), dollar(estimate.get('currency'))
    if not purchase or not terminal:
        return {**row, 'gap': 'VALUATION_FX_REQUIRED'}
    debit = Decimal(row['open_quote']) * purchase
    adverse = Decimal(estimate['adverse']) * terminal
    change = min(Decimal(0), remaining * adverse - debit)
    row.update(adverse_price_usd=amount_text(adverse), limit_usd=amount_text(Decimal(order['price']) * purchase),
               price_change_usd=amount_text(change),
               horizon=estimate.get('horizon'), horizon_days=estimate.get('horizon_days'),
               checkpoint=estimate.get('checkpoint'))
    fee = funds.get('spot_fees', {}).get(pair)
    if not current_spot_fee(fee, at):
        return {**row, 'gap': 'ENTRY_FEE_REQUIRED'}
    # The execution role is not yet known. Use an explicit full-fee
    # sensitivity on the limit notional, not an inferred fill or ledger fee.
    rates = [Decimal(fee[k]) for k in ('maker_buy_pct', 'taker_pct') if k in fee]
    charge = debit * max(rates) / 100
    return {**row, 'buy_fee_usd': amount_text(charge), 'fee_basis': 'MAX_MAKER_TAKER' if len(rates) == 2 else 'TAKER',
            'change_usd': amount_text(change - charge)}


def open_purchase_risk(funds, selected, at, prior=None):
    """Compare unfilled buys to each currency's actual lock before adding their stress once."""
    settlement = funds.get('spot_settlement', {})
    opened = settlement.get('open') or {}
    result = {}
    for unit in STABLECOINS:
        source = funds.get('cash_sources', {}).get(unit, {})
        locked = source.get('spot_locked')
        buys = [r for r in opened.get('rows', {}).values() if r['side'] == 'BUY' and r['symbol'].endswith(unit)]
        if not buys and not Decimal(locked or 0):
            # A missing order list cannot retire previously observed risk.
            previously_open = unit in ((prior or {}).get('cash') or {}).get('pending_buys', {})
            if not previously_open or (
                    isinstance(opened.get('rows'), dict) and not opened.get('gap') and opened.get('as_of')
                    and source.get('spot_as_of') and locked is not None
                    and max(millis(opened['as_of']), millis(source['spot_as_of'])) <= millis(at)):
                continue
            result[unit] = {'gap': 'CHECK_OPEN_ORDERS', 'spot_locked': locked, 'as_of': opened.get('as_of')}
            continue
        row = result[unit] = {'spot_locked': locked, 'as_of': opened.get('as_of'), 'count': len(buys)}
        if ('rows' not in opened or opened.get('gap') or not source.get('spot_as_of') or locked is None
                or not opened.get('as_of') or max(map(millis, (opened['as_of'], source['spot_as_of']))) > millis(at)):
            row['gap'] = 'CHECK_OPEN_ORDERS'
            continue
        details, total = [], Decimal(0)
        for order in buys:
            remaining = Decimal(order['quantity']) - Decimal(order['executed'])
            if (order['type'] not in ('LIMIT', 'LIMIT_MAKER') or order.get('standalone') is not True
                    or order['status'] not in ('NEW', 'PARTIALLY_FILLED')
                    or remaining <= 0 or not order.get('open_quote') or Decimal(order['price']) <= 0
                    or remaining * Decimal(order['price']) != Decimal(order['open_quote'])
                    or millis(order['updated']) > millis(source['spot_as_of'])):
                row['gap'] = 'CHECK_ORDER_TERMS'
                break
            total += Decimal(order['open_quote'])
            details.append(_buy_exposure(order, remaining, selected, funds, at))
        if row.get('gap'):
            continue
        if (total != Decimal(locked) or unit in settlement.get('locked', {})
                and total != Decimal(settlement['locked'][unit])):
            row['gap'] = 'CHECK_LOCKS_AND_FILLS'
            continue
        row['orders'] = details
        if any(d.get('gap') for d in details):
            row['gap'] = 'CHECK_ORDER_STRESS'
        else:
            row['change_usd'] = amount_text(sum(Decimal(d['change_usd']) for d in details))
    # All tranches of one asset can be outstanding together. Test the
    # lowest limit too, even if the terminal estimate assumes a recovery.
    paths = {}
    for row in result.values():
        if row.get('gap'):
            continue
        for leg in row['orders']:
            asset = leg['asset']
            floor = min(Decimal(leg['adverse_price_usd']), Decimal(leg['limit_usd']))
            path = paths.setdefault(asset, {'terminal_usd': leg['adverse_price_usd'], 'price_usd': amount_text(floor)})
            path['price_usd'] = amount_text(min(floor, Decimal(path['price_usd'])))
    for asset, path in paths.items():
        held = funds.get('cost_account', {}).get('positions', {}).get(asset, {})
        if held.get('quantity') is not None and (held.get('price_usd') or not Decimal(held['quantity'])):
            move = Decimal(path['price_usd']) - Decimal(held.get('price_usd') or 0)
            path['existing_change_usd'] = amount_text(min(Decimal(0), Decimal(held['quantity']) * move))
    for row in result.values():
        if row.get('gap'):
            continue
        row['terminal_change_usd'] = row['change_usd']
        for leg in row['orders']:
            low = Decimal(paths[leg['asset']]['price_usd'])
            leg['path_change_usd'] = amount_text((low - Decimal(leg['limit_usd'])) * Decimal(leg['remaining'])
                                                 - Decimal(leg['buy_fee_usd']))
        row['change_usd'] = amount_text(sum(Decimal(d['path_change_usd']) for d in row['orders']))
    return result, paths


def capital(funds, prior, at, *, selected=None):
    """Price this whole plan against the account. Advice is not an account debit."""
    pool = funds.get('pool', {})
    committed = Decimal(pool.get('outstanding', '0'))

    def available(planning):
        eligible = pool.get('planning_eligible', pool.get('eligible')) if planning else pool.get('eligible')
        if eligible is None:
            return None, None
        dates = topup.cash_forecast(funds, committed, Decimal(0), at, planning=planning)
        if not reserve_coverage(funds, dates):
            return None, dates
        now = Decimal(eligible) - committed
        return max(Decimal(0), min(now, *(Decimal(row['balance']) for row in dates))), dates

    base, dates = available(False)
    projection, conditional_dates = available(True)
    result = {'base': amount_text(base), 'eligible': pool.get('eligible'), 'eligible_as_of': pool.get('eligible_as_of'),
              'complete': pool.get('complete', False), 'planning_complete': pool.get('planning_complete', False),
              'balance_as_of': pool.get('balance_as_of'), 'after_contributions': dates,
              'holds_by_currency': pool.get('holds_by_currency', {}), 'ledger_holds': amount_text(committed)}
    if 'reserve_periods' in pool:
        result['reserve_periods'] = pool['reserve_periods']
        schedule = dates or conditional_dates or [{'date': d, 'contribution': n}
                                                  for d, n in (pool.get('scheduled_dates') or {}).items()]
        if not reserve_coverage(funds, schedule):
            result['reserve_issue'] = 'CALENDAR'
        elif base is None:
            result['reserve_issue'] = 'CASH_SOURCE'
    if pool.get('observation_basis') == 'AVAILABLE_WALLETS_V2' and funds.get('cash_sources'):
        # Part of eligible, never a second credit. Keep old decisions reproducible.
        earn = [Decimal(s['redeemable']) for s in funds['cash_sources'].values() if s.get('redeemable') is not None]
        result['verified_earn'] = amount_text(sum(earn) if earn else None)
        for key in ('spot_recheck', 'unpaired_earn', 'funding_recheck'):
            affected = [u for u, s in funds['cash_sources'].items() if s.get(key)]
            if affected:
                result[key] = sorted(affected)
    unpriced, risk = [], Decimal(0)
    orders, paths = open_purchase_risk(funds, selected, at, prior) if selected is not None else ({}, {})
    if orders:
        result['pending_buys'] = orders
        result['order_paths'] = paths
        unpriced.extend('holding/' + asset for asset, path in paths.items() if 'existing_change_usd' not in path)
        for unit, entry in orders.items():
            if entry.get('gap'):
                unpriced.append('open/' + unit)
            else:
                risk += Decimal(entry['change_usd'])
    result.update(committed_stress_usd=amount_text(risk), unpriced_commitments=unpriced)
    if dates is None and pool.get('scheduled_dates'):
        result['scheduled_dates'] = sorted(pool['scheduled_dates'])
    if conditional_dates and conditional_dates != dates:
        # Even if neither route leaves extra cash, a dated reserve may be covered on only one route.
        result['conditional_dates'] = conditional_dates
        if 'reserve_periods' in pool and projection is not None and payment_coverage(result)[1]:
            # Even zero supplemental capacity can rely on redemption to cover a dated reserve.
            result['scheduled_by_unit'] = funds['scheduled_dates']
            result['funding_gaps'] = pool.get('funding_gaps', {})
    if projection is not None and (base is None or projection > base):
        result.update(conditional_base=amount_text(projection),
                      funding_gaps=pool.get('funding_gaps', {}))
    if 'reserve_periods' in pool and result.get('reserve_issue') != 'CALENDAR':
        coverage, _ = payment_coverage(result)
        unproved = {r['date']: amount_text(-Decimal(r['balance'])) for r in (conditional_dates or dates or ())
                    if coverage.get(r['date']) == 'UNPROVEN' and Decimal(r['balance']) < 0}
        if unproved:
            result['uncovered_by_known_sources'] = unproved
    return result, _active_quotes(prior, at)


def comparison_cash(cash, request):
    """A larger conditional budget can price a scenario but never authorize a purchase."""
    trial = request.get('funding_basis')
    if trial not in (None, 'VERIFIED', 'CONDITIONAL'):
        raise ValueError('funding_basis must be VERIFIED or CONDITIONAL')
    if trial == 'CONDITIONAL' and ('conditional_base' not in cash or request.get('decision') == 'BUY'):
        raise Conflict('a conditional budget cannot fund a purchase')
    # The real cash limit and the amount used to compare alternatives are
    # independent. An explicit verified-only preview can still inspect the
    # former. It may not erase the conditional comparison at adoption.
    independent = request.get('decision') in ('WAIT', 'UNRESOLVED')
    if ('conditional_base' in cash and request.get('decision') != 'BUY'
            and (trial == 'CONDITIONAL' or (not Decimal(cash.get('base') or 0)
                 and (independent or trial != 'VERIFIED')))):
        return {**cash, 'base': cash['conditional_base'], 'verified_base': cash.get('base'),
                'after_contributions': cash['conditional_dates'], 'conditional_only': True}
    return cash


def value_gaps(terms, basket, at):
    gaps = {}
    for asset in basket['weights']:
        values = [v for v in terms.values() if asset in v.get('assets', ())]
        estimates = [v['holding_estimate'] for v in values if (v.get('holding_estimate') or {}).get('asset') == asset]
        if estimates and all(trading_entry.expired_value(e, at) for e in estimates):
            gaps[asset] = '估值依据或检查点已过期，需重新估值'
        elif not estimates:
            gaps[asset] = next((v['holding_value_gap'] for v in values if v.get('holding_value_gap')),
                               '缺少对应产品的独立持有期估值')
    return gaps


def observed_books(db, raw, basket, terms, at, market, run_ref, *, funds=None):
    if not isinstance(raw, dict) or raw.keys() - basket['weights'].keys():
        raise ValueError('quote only constituents of this basket')
    basis = {'market': market, 'run': run_ref}
    refs = {a: v for a, v in raw.items() if isinstance(v, dict) and v.keys() == {'type', 'digest'}
            and v['type'] == 'BLOB' and isinstance(v['digest'], str)}
    unit, offers = basket.get('currency'), {}
    if refs:
        if not market or not run_ref or unit not in STABLECOINS:
            raise Conflict('a spot depth reference requires the frozen market, run and direct settlement pair')
        offers, _ = trading_comparison.spot_books(db, basis, at, refs.values(), refs, unit)
    books = {}
    for asset, observation in raw.items():
        if asset in refs:
            # A monthly evidence list is unordered. Here each key must match its own receipt.
            offer = offers.get(asset)
            if not offer or offer['source']['digest'] != observation['digest'].removeprefix('sha256:'):
                raise Conflict(f'use a fresh trading.book_quote source for {asset}{unit} from this run and market')
            books[asset] = {'offer': offer}
            continue
        valuation = next((v for v in terms.values() if asset in v.get('assets', ())), {})
        books[asset] = {'offer': trading_entry.ask(db, observation, valuation, asset, at, 0,
                                                   execution_basis=basis, funds=funds)}
    return books


def direct_pairs(basket, funds, at):
    """Pairs eligible for the same direct, received-asset fee calculation in both comparisons."""
    unit = basket['currency']
    if unit not in ('USDT', 'USDC'):
        return {}
    pairs = {a: a + unit for a in basket['weights']}
    for pair in pairs.values():
        fee = funds.get('spot_fees', {}).get(pair)
        if not current_spot_fee(fee, at) or not received_fee_known(fee):
            return {}
    return pairs


def prior_fee_sensitivity(basket, funds, at):
    """One previous assessment day can price a sensitivity, never an executable fee."""
    from .binance_ledger import spot_fee_day_start
    weights = basket.get('weights') or {}
    unit = basket.get('currency')
    if unit not in ('USDC', 'USDT') or not weights:
        return
    start = spot_fee_day_start(at)
    total = weighted = Decimal(0)
    previous = False
    legs = {}
    for asset, weight in weights.items():
        pair = asset + unit
        fee = (funds.get('spot_fees') or {}).get(pair) or {}
        if (fee.get('scope') != 'MAIN' or fee.get('source') != 'MACOS_KEYCHAIN'
                or fee.get('taker_pct') is None or not fee.get('as_of')):
            return
        try:
            when = millis(fee['as_of'])
            rate, share = Decimal(str(fee['taker_pct'])), Decimal(str(weight))
        except (ValueError, TypeError, InvalidOperation, OverflowError):
            return
        if (not start - 86_400_000 <= when <= millis(at) or not rate.is_finite() or not 0 <= rate < 100
                or not share.is_finite() or not 0 < share <= 100 or not received_fee_known(fee)):
            return
        previous |= when < start
        total += share
        weighted += share * rate
        legs[asset] = {'pair': pair, 'as_of': fee['as_of'], 'taker_pct': amount_text(rate)}
    if previous and total == 100:
        return {'basis': 'PRIOR_FEE_SENSITIVITY', 'weighted_pct': amount_text(weighted / 100), 'legs': legs}


def spot_comparisons(policy, selected, at):
    """A missing terminal value can still be priced in reverse at current spot depth."""
    if (not policy or policy['inputs'].get('opportunity_basis') != 'DISCOUNT_RECOVERY'
            or policy['inputs'].get('sizing') != 'AVAILABLE_CASH_PERCENT'):
        return {}
    funds = policy.get('planning_funds') or {}
    groups = {}
    for key, basket in policy['baskets'].items():
        pairs = direct_pairs(basket, funds, at)
        prior = None if pairs else prior_fee_sensitivity(basket, funds, at)
        if prior:
            pairs = {a: leg['pair'] for a, leg in prior['legs'].items()}
        if not pairs:
            continue
        terms = topup.basket_valuations(selected, basket)
        covered = {a for value in terms.values() for a in value.get('assets', ())}
        if not pairs.keys() <= covered:
            continue
        groups[key] = {'pairs': pairs, 'book_quote': {'basket': key},
                       **({'fee_sensitivity': prior} if prior else {}),
                       'missing_values': sorted(value_gaps(terms, basket, at))}
    return groups


def comparison_fees(db, request, basket, funds, at, books, offer, recovery, market, run_ref):
    """Price a direct spot comparison from the bound account. Orders still need an explicit route."""
    weights, unit = basket['weights'], basket['currency']
    if request.get('fees') is not None:
        return trading_entry.fee_terms(db, request['fees'], weights, funds, unit, at,
                                       execution_basis={'market': market, 'run': run_ref})
    if not recovery or offer or books.keys() != weights.keys() or not direct_pairs(basket, funds, at):
        return None
    for asset in weights:
        book = books[asset]['offer']
        if (book.get('currency') != unit or book.get('asset') != asset
                or not book.get('asks') or not book.get('filters', {}).get('LOT_SIZE')):
            return None
    legs = {a: {'currency': unit, 'basis': 'MAIN'} for a in weights}
    return {**trading_entry.fee_terms(db, {'legs': legs}, weights, funds, unit, at), 'from_books': True}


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


def trade_band(basket, quotes, model, funds, base, estimated=None):
    """Find real lot/notional boundaries in the original weights, then re-run the exact fee and fill path."""
    if (not model and estimated is None) or set(quotes) != set(basket['weights']) or not base:
        return {'gap': 'BOOK_FEE_OR_BUDGET'}
    unit = basket['currency']
    floor, depth = Decimal(0), base
    details = {}
    for a, weight in basket['weights'].items():
        book = quotes[a]['offer']
        filters = book.get('filters', {})
        lot = filters.get('LOT_SIZE', {})
        step = Decimal(lot.get('stepSize', '0'))
        if step <= 0 or not (book.get('asks') or book.get('quantity')):
            return {'gap': 'ORDER_RULES_OR_BOOK', 'asset': a}
        qmin = max(step, Decimal(lot.get('minQty', '0')))
        min_value = max(Decimal(filters.get(k, {}).get('minNotional', '0')) for k in ('NOTIONAL', 'MIN_NOTIONAL'))
        levels = [(Decimal(p), Decimal(q)) for p, q in book.get('asks', [(book['price'], book['quantity'])])]
        factor = Decimal(str(weight)) / 100
        if book['currency'] != unit:
            fx = funds.get('valuation_fx', {})
            source = '1' if unit == 'USD' else fx.get(unit, {}).get('price_usd')
            dest = '1' if book['currency'] == 'USD' else fx.get(book['currency'], {}).get('price_usd')
            if not source or not dest:
                return {'gap': 'VALUATION_FX', 'asset': a}
            factor *= Decimal(source) / Decimal(dest)
        before = total = Decimal(0)
        first = None
        for price, size in levels:
            total += price * size
            minimum = max(qmin, min_value / price, (before // step + 1) * step)
            q = (minimum / step).to_integral_value(rounding=ROUND_CEILING) * step
            if q <= before + size and first is None and trading_entry.quantity_fill(filters, levels, q)['covered']:
                first = q * price / factor
            before += size
        if first is None:
            return {'gap': 'DEPTH_BELOW_MINIMUM', 'asset': a}
        floor = max(floor, first)
        depth = min(depth, total / factor)
        details[a] = amount_text(first)

    def quote(amount):
        try:
            charges = (trading_entry.size_cost(model, amount, basket['weights'], funds)
                       if model else {'cost_pct': estimated})
        except Conflict:
            return False, None
        invested = amount * (1 - Decimal(charges.get('reserve_cost_pct', charges['cost_pct'])) / 100)
        if invested < floor:
            return False, invested
        return all(trading_entry.order_fill(quotes[a]['offer'], invested, w, funds, unit)['covered']
                   for a, w in basket['weights'].items()), invested

    cent = Decimal('0.01')
    low = floor.quantize(cent, rounding=ROUND_CEILING)
    result = {'principal_floor_by_asset': details, 'visible_principal': amount_text(depth)}
    references = [a for a, q in quotes.items() if q['offer'].get('filters', {}).get('indicative')]
    if references:
        result['indicative_rules'] = sorted(references)
    if not model:
        result['estimated_cost_pct'] = amount_text(estimated)
    # Fixed minimum fees and FX lots can make the gross minimum higher than the principal.
    for _ in range(32):
        if low > base:
            return {**result, 'gap': 'MINIMUM_OVER_BUDGET', 'required_at_least': amount_text(low)}
        fits, invested = quote(low)
        if fits:
            break
        if invested is None:
            # Small conversion lots and account-specific minimum fees need a real supported quote.
            lower_fees = sum((Decimal(t['minimum']) for t in model['legs'].values()), Decimal(0))
            low = max(low + cent, floor + lower_fees).quantize(cent, rounding=ROUND_CEILING)
        elif invested < floor:
            low += max(cent, (floor - invested).quantize(cent, rounding=ROUND_CEILING))
        else:
            return {**result, 'gap': 'NO_COMMON_EXECUTABLE_LOT'}
    else:
        return {**result, 'gap': 'FEE_OR_CONVERSION_FLOOR_UNRESOLVED'}
    # Only probe the upper bound after a verified feasible order. Retain another
    # minimum batch. Per-currency limits are applied in capacity and joint allocation.
    hi = min(base - low, depth)
    left, right = int(low * 100), int(hi * 100)
    while right > left:
        mid = (left + right + 1) // 2
        if quote(Decimal(mid) / 100)[0]:
            left = mid
        else:
            right = mid - 1
    return {**result, 'minimum': amount_text(low), 'two_batch_room': hi >= low,
            'largest_with_minimum_next': amount_text(Decimal(left) / 100) if hi >= low else None}


def measured_sizes(sizes, band, cash, basis):
    minimum = band.get('minimum')
    if not minimum:
        return sizes
    base, low = Decimal(cash['base']), Decimal(minimum)
    next_limit = min(base - low, Decimal(band.get('largest_with_minimum_next') or minimum))
    amounts = {budget(base, percent(row.get('pct'))) for row in sizes}
    result = list(sizes)
    # Compare the first viable lot, a second lot and the cash/depth boundary.
    # These are tests of capacity, never default investment fractions.
    probes = [(low, 'MINIMUM'), (min(2 * low, next_limit), 'ADDITIONAL_LOT'), (next_limit, 'DEPTH_OR_CASH')]
    if next_limit <= low and low < base:
        probes.append((min(base, low * 2), 'ADJACENT_LIMIT'))
    for amount, role in probes:
        if amount < low or amount > base or amount in amounts:
            continue
        pct = (amount * 100 / base).quantize(Decimal('0.000000000001'), rounding=ROUND_CEILING)
        if budget(base, pct) != amount:
            continue
        result.append({'pct': amount_text(pct), 'cost_basis': basis, 'candidate_boundary': role,
                       **({'cost_pct': band['estimated_cost_pct']} if 'estimated_cost_pct' in band else {})})
        amounts.add(amount)
    return result


def risk_probes(cases, cash, funds, loss, band):
    """Locate useful sizes near the loss and currency constraints. Actual fills always reprice the probe."""
    if not loss or not band.get('two_batch_room') or cash.get('unpriced_commitments'):
        return []
    smallest = next((c for c in cases if c.get('amount') == band['minimum']), None)
    if not smallest or smallest.get('combined_forward_adverse_change_usd') is None:
        return []
    capacity = decisions._decimal(loss.get('lower_usd'), 'measured joint loss capacity')
    adverse = Decimal(smallest['adverse_change_usd'])
    if adverse >= 0:
        return []
    minimum = Decimal(band['minimum'])
    held = (Decimal(smallest['combined_forward_adverse_change_usd']) - adverse + Decimal(cash['committed_stress_usd'])
            + trading_recovery.order_exposure(cash, smallest['existing_forward_adverse']['change_by_asset_usd']))
    remaining = capacity + held
    unit = smallest['charges']['funding_unit']
    available = Decimal(funds['eligible'].get(unit) or '0') - Decimal(cash['holds_by_currency'].get(unit, '0'))
    if cash.get('conditional_only'):
        available += Decimal(funds['pool'].get('planning_extra_by_currency', {}).get(unit, '0'))
    base = Decimal(cash['base'])
    limit = min(available - minimum, Decimal(band['largest_with_minimum_next']))
    probes, seen = [], {c['amount'] for c in cases}
    for name, value in (('TWO_EQUAL_STRESSES', minimum * remaining / (-2 * adverse)),
                        ('WITH_MINIMUM_NEXT', minimum * (remaining + adverse) / -adverse)):
        amount = min(limit, value).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
        if amount < minimum or amount_text(amount) in seen:
            continue
        pct = (amount * 100 / base).quantize(Decimal('0.000000000001'), rounding=ROUND_CEILING)
        if budget(base, pct) == amount:
            probes.append({'pct': amount_text(pct), 'cost_basis': '按实测最小档的压力推算候选，再按本档逐腿重算',
                           'candidate_boundary': name})
            seen.add(amount_text(amount))
    return probes


def size_cases(funds, basket, terms, cash, at, sizes, *, offer=None, offered_pct=None, books=None,
               decision_case=None, fees=None, recovery=False, loss=None, only_requested=False):
    if not isinstance(sizes, list):
        raise ValueError('supply candidate sizes as a list of {pct,cost_pct,cost_basis}')
    prior = None
    if (recovery and not fees and not offer and books and books.keys() == basket['weights'].keys()
            and all(isinstance(s, dict) and set(s) == {'pct'} for s in sizes)
            and all(q['offer']['currency'] == basket['currency'] for q in books.values())):
        prior = prior_fee_sensitivity(basket, funds, at)
    if not sizes and not (recovery and (fees or offer or prior) and Decimal(cash.get('base') or '0')):
        return []
    if cash['base'] is None or 'cost_account' not in funds:
        raise Conflict('a measured size needs confirmed spendable cash and the bound account')
    base = Decimal(cash['base'])
    pending = Decimal(cash['ledger_holds'])
    cases = []
    amounts = set()
    quotes = {**(books or {}), **(offer or {}).get('legs', {})}
    model = fees or (offer or {}).get('fee_terms')
    if model and any(q['offer']['currency'] != model['legs'][a]['currency'] for a, q in quotes.items()):
        raise Conflict('use fees for the same pair and settlement currency as the execution book')
    estimate = Decimal(prior['weighted_pct']) if prior else None
    if recovery and not model and sizes and all(isinstance(s, dict) and s.get('cost_pct') is not None for s in sizes):
        rates = {decisions._decimal(s['cost_pct'], 'indicative entry cost') for s in sizes}
        if len(rates) == 1 and max(rates) < 100:
            estimate = rates.pop()
    band = trade_band(basket, quotes, model, funds, base, estimate) if recovery else {}
    basis = '按同份盘口、下单步长、实际费率和剩余资金测算' if model else '沿已给费率假设，仅供比较'
    if prior:
        basis = '按上一费率周期主账户原件及本轮盘口、步长测算，仅供敏感性比较，不代表当期费率或可成交净额'
        sizes = [{**s, 'cost_pct': prior['weighted_pct'], 'cost_basis': basis} for s in sizes]
    if recovery and band.get('minimum') and not only_requested:
        if band.get('indicative_rules'):
            basis = '按美股盘口、原股步长和 USDC 限额折算，仅供比较，待核美元下单规则'
        sizes = measured_sizes(sizes, band, cash, basis)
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
        sensitivity = None
        # Preview infers the direct fees from books. Adoption revalidates them
        # on the explicit offer and need not ask for a second textual basis.
        received = (charges or {}).get('received_fees', {})
        direct = (recovery and bool(received) and received.keys() == basket['weights'].keys() == quotes.keys()
                  and item.get('cost_pct') is None and 'cost_basis' not in item
                  and all(current_spot_fee(rate, at) for rate in received.values()))
        if direct or (model and model.get('from_books')):
            if item.get('cost_pct') is not None:
                estimate = decisions._decimal(item['cost_pct'], 'alternative cost percentage')
                sensitivity = {'cost_pct': amount_text(estimate), 'cost': amount_text(amount * estimate / 100),
                               'basis': decisions._text(item.get('cost_basis'), 'alternative cost basis')}
            item = {**item, 'cost_basis': '按主账户各现货交易对所示吃单费率估算，从买入数量扣费。未计 BNB 优惠、换币或额外税费。'}
        item = {**item, 'cost_pct': amount_text(cost), 'charges': charges}
        decisions._text(item.get('cost_basis'), 'execution cost basis at this size')
        proof = offer if pct == offered_pct else None
        invested = amount * (1 - Decimal((charges or {}).get('reserve_cost_pct', cost)) / 100)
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
                      **({'cost_sensitivity': sensitivity} if sensitivity else {}),
                      **({'fee_sensitivity': prior} if prior else {}),
                      'estimated_cost': amount_text(amount * cost / 100),
                      'charges': charges, 'fee_basis': {a: f['scope'] for a, f in model['legs'].items()} if model else 'ESTIMATE',
                      'decision_case': view['decision_case'], 'net_returns_pct': view['net_returns_pct'],
                      'leg_values': view['leg_values'], 'fills': {a: leg['fill'] for a, leg in price_legs.items()},
                      'price_basis': view['price_basis'], 'price_as_of': view['marks_as_of'], 'depth_covers_size': depth,
                      **({'trade_band': band, 'candidate_boundary': item.get('candidate_boundary'),
                          'delay_value_gaps': view['delay_value_gaps'], 'risk_value_gaps': view['risk_value_gaps'],
                          'return_ranges_pct': view['return_ranges_pct']} if recovery else
                         {'cash_order': view['cash_order'][row['amount']]}),
                      'horizon': view['common_horizon'],
                      'horizon_days': view['horizon_days'], 'net_basket_return_pct': view['net_basket_return_pct'],
                      'group_cost_gaps': view['group_cost_gaps'], 'valuation_gaps': view['valuation_gaps']})
        if recovery:
            trading_recovery.net_cases(cases[-1], model, funds, basket['currency'])
            trading_recovery.order_sensitivity(cases[-1], cash)
            cases[-1]['hypothetical_cost'] = trading_recovery.cost_after_purchase(
                cases[-1], funds['cost_account']['positions'], funds, basket['currency'])
    if recovery and model and loss and not only_requested:
        if not isinstance(loss, dict):
            raise ValueError('give a measured loss_capacity and its basis')
        probes = risk_probes(cases, cash, funds, loss, band)
        if probes:
            cases.extend(size_cases(funds, basket, terms, cash, at, probes, books=quotes, decision_case=decision_case,
                                    fees=model, recovery=True, only_requested=True))
    cases.sort(key=lambda row: Decimal(row['pct']))
    for lower, higher in zip(cases, cases[1:]):
        higher['increment_over_smaller'] = ([trading_recovery.incremental_outcomes(lower, higher)] if recovery
                                           else route_margins(lower, higher))
    return cases


def _subset_stress(case, trial, currency, funds, cash):
    """Repeat the same research purchase as a sensitivity, counting existing holdings once."""
    if not trial or 'ADVERSE' not in trial.get('after_same_exit_fee', {}):
        return
    capacity = case['capacity']
    if (case.get('charges') or {}).get('conversion') or capacity.get('funding_unit') != currency:
        return  # The smaller conversion and its residual have not been quoted.
    debit = Decimal(trial['amount'])
    if debit <= 0 or debit > Decimal(case['amount']):
        return
    current = case['existing_forward_adverse']
    existing = current['known_change_usd']
    fx = funds.get('valuation_fx', {}).get(currency) or {}
    rate = Decimal(fx.get('price_usd') or '0')
    change = Decimal(trial['after_same_exit_fee']['ADVERSE']) * rate if rate.is_finite() and rate > 0 else None
    members = set(case['leg_values']) | set(current['covered_assets'])
    pending = [Decimal(d['path_change_usd']) for r in cash.get('pending_buys', {}).values()
               for d in r.get('orders', []) if 'path_change_usd' in d and d['asset'] in members]
    if pending:
        # This comparison only covers the selected group and retains the
        # original quantities of each included leg. Open buys count once.
        paths = {k: v for k, v in cash['order_paths'].items() if k in current['covered_assets']}
        if existing is not None:
            extra = trading_recovery.order_exposure({'order_paths': paths}, current['change_by_asset_usd'])
            existing = amount_text(Decimal(existing) + extra)
        if change is not None:
            change += sum(Decimal(v) for a, v in case.get('order_path_adjustments_usd', {}).items()
                          if a in trial['assets'])
    room = Decimal(capacity['after_reserves']) + Decimal(case['amount'])
    unit_room = capacity.get('settlement_room')
    risk = {'existing_assets': current['covered_assets'], 'existing_gaps': current['gaps'],
            'existing_known_change_usd': existing, 'added_change_usd': amount_text(change),
            **({'pending_change_usd': amount_text(sum(pending))} if pending else {}),
            'settlement_currency': currency, 'valuation_fx': fx}
    if 'verified_base' in capacity:
        risk['conditional_funding'] = True
    for label, count in (('first', 1), ('same_size_twice', 2)):
        risk[label] = {
            'covered_change_usd': (amount_text(Decimal(existing) + sum(pending) + count * change)
                                   if existing is not None and change is not None else None),
            'after_reserves': amount_text(room - count * debit),
            'settlement_room': (amount_text(Decimal(unit_room) + Decimal(case['amount']) - count * debit)
                                if unit_room is not None else None)}
    trial['stress_test'] = risk


def _unvalued_stress(case, funds, at):
    """Keep the unknown return explicit. Reuse the direct order and count existing quantities once."""
    research = case.get('research_only', {})
    risk = research.get('retain_unvalued', {}).get('stress_test')
    missing = case['attribution']['missing']
    if (not risk or not missing or set(missing) != set(risk['existing_gaps'])
            or risk['first']['covered_change_usd'] is None or case['price_basis'] != 'OFFER'
            or not case['depth_covers_size'] or not (case.get('charges') or {}).get('received_fees')):
        return
    fees = case['charges']
    fx = risk['valuation_fx']
    held = added = outlay = principal = Decimal(0)
    rows = {}
    try:
        cutoff = millis(at)
        if not fx.get('as_of') or millis(fx['as_of']) > cutoff:
            return
        for asset in sorted(set(risk['existing_assets']) | set(missing)):
            pos = funds['cost_account']['positions'][asset]
            if any(pos['quality'][k]['status'] != 'OBSERVED' or not pos[field]
                   or pos['quality'][k].get('as_of') != pos[field] or millis(pos[field]) > cutoff
                   for k, field in (('quantity', 'quantity_as_of'), ('valuation', 'mark_as_of'))):
                return
            qty = decisions._decimal(pos['quantity'], 'held quantity')
            price = decisions._decimal(pos['price_usd'], 'mark')
            if not price:
                return
            if asset not in missing:
                continue
            order = case['fills'][asset]
            if (order['currency'] != risk['settlement_currency'] or not order['covered']
                    or decisions._decimal(fees['quote_units_per_settlement'][asset], 'quote rate') != 1):
                return
            receipt = fees['received_fees'][asset]
            net = decisions._decimal(receipt['net_quantity'], 'net receipt')
            withheld = decisions._decimal(receipt['fee_quantity'], 'entry fee')
            debit = decisions._decimal(order['notional'], 'order value')
            exit_fee = decisions._decimal(fees['fees_by_asset'][asset], 'same exit fee')
            if not net or not debit or net + withheld != decisions._decimal(order['quantity'], 'gross receipt'):
                return
            # The entry fee already reduces net quantity. Only repeat the exit fee here.
            held += qty * price
            added += net * price
            principal += debit * Decimal(fx['price_usd'])
            outlay += (debit + exit_fee) * Decimal(fx['price_usd'])
            rows[asset] = {'existing_usd': amount_text(qty * price), 'added_usd': amount_text(net * price),
                           'quantity_as_of': pos['quantity_as_of'], 'mark_as_of': pos['mark_as_of']}
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return  # An older snapshot may lack dated, observed quantities or marks.
    if added <= 0 or not risk.get('added_change_usd'):
        return
    # The loss on the existing holding is borne under both choices.
    # Keep it out of the marginal break-even for the new lot. Reuse the
    # measured fee convention and the very same horizon, FX and fills.
    change = Decimal(risk['added_change_usd']) + added - outlay
    sensitivity = {'by_asset': rows, 'existing_per_pct_drop_usd': amount_text(-held / 100),
                   'increment': {'assets': sorted(rows),
                                 'if_marks_unchanged_usd': amount_text(change),
                                 'per_pct_drop_usd': amount_text(-added / 100),
                                 # No sale of the unpriced legs means no fee for selling them.
                                 'no_residual_recovery_usd': amount_text(Decimal(risk['added_change_usd']) - principal),
                                 'change_at_par_pct': amount_text(-change * 100 / added),
                                 'basis': 'COVERED_ADVERSE_SAME_FX_AND_EXIT_FEE'}}
    for label, count in (('first', 1), ('same_size_twice', 2)):
        partial = Decimal(risk[label]['covered_change_usd'])
        sensitivity[label] = {
            'whole_if_marks_unchanged_usd': amount_text(partial + count * (added - outlay)),
            'whole_per_pct_drop_usd': amount_text(-(held + count * added) / 100)}
    research['unvalued_stress'] = sensitivity


def compare_entries(request, cases, funds, basket, terms, cash, at, books, fees, offer, *, group, basis, previous):
    """Explore different uses of the same capital. No candidate enters the allocation or issued ledger."""
    weights = basket['weights']
    model = fees or (offer or {}).get('fee_terms')
    quotes = {**books, **(offer or {}).get('legs', {})}
    for case in cases:
        case['attribution'] = trading_comparison.contributions(case, weights, funds, basket['currency'])
        uncertainty = trading_recovery.range_assessment(case)
        if uncertainty:
            case['range_assessment'] = uncertainty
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
            if leg.get('filters', {}).get('indicative'):
                gaps.append('USD_ORDER_RULES')
            if leg.get('currency') == 'USD' and not leg.get('session_verified'):
                gaps.append('SESSION')
            if fee.get('scope') not in ('MAIN', 'PUBLISHED_CEILING'):
                gaps.append('FEE')
            if gaps:
                limits[asset] = gaps
        case['execution_gaps'] = limits
        case['price_gaps'] = trading_recovery.price_gaps(case)
        case['discounted_assets'] = sorted(a for a, leg in case['leg_values'].items()
            if (leg.get('ideal_price') or leg.get('discount_ceiling')) and leg.get('state') in ('INTACT', 'OPEN_RISK')
            and Decimal(leg['entry']) <= Decimal(leg.get('ideal_price') or leg.get('discount_ceiling'))
            and a not in case['valuation_gaps'])
    trading_comparison.cash_alternatives(cases, weights)
    for case in cases:
        for asset, gap in case['price_gaps'].items():
            if gap['kind'] == 'IDEAL':
                gap['without_leg'] = case.get('research_only', {}).get('leave_out', {}).get(asset)
    trading_comparison.compare_paths(cases, request.get('paths', []))
    trading_recovery.size_capacity(cases, cash, funds)
    trading_comparison.mark_fee_boundary(cases, cash, basket['currency'])
    trading_comparison.observed_wait(cases, quotes, basket, group, basis, previous)
    for case in cases:
        for comparison in ('retain_unvalued', 'positive_subset'):
            _subset_stress(case, case.get('research_only', {}).get(comparison), basket['currency'], funds, cash)
        _unvalued_stress(case, funds, at)
    research = request.get('research')
    if research is None:
        return
    if (not cases or not isinstance(research, dict) or research.keys() - {
            'discounted_assets', 'new_weights', 'basis', 'pct', 'rule_review', 'tradeoff'}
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
            if all(a not in case['valuation_gaps'] and case['leg_values'].get(a, {}).get('state') in ('OPEN_RISK', 'INTACT')
                   and Decimal(case['leg_values'][a]['base']) > Decimal(case['leg_values'][a]['entry']) for a in keep):
                trial['discounted'] = trading_comparison.leave_cash(case, keep)
                _subset_stress(case, trial['discounted'], basket['currency'], funds, cash)
        if not proposed:
            continue
        trial['reweighted'] = alternative = {'weights': proposed, 'status': 'UNPRICED'}
        if not model or not proposed.keys() <= quotes.keys():
            continue
        # Re-quote every proposed order including lot sizes, minimum fees, FX and depth.
        try:
            repriced = size_cases(funds, {**basket, 'weights': proposed}, terms, cash, at,
                                    [{'pct': case['pct'], 'cost_basis': case['cost_basis']}],
                                    books={a: quotes[a] for a in proposed}, decision_case=case['decision_case'],
                                    fees={**model, 'legs': {a: model['legs'][a] for a in proposed}}, recovery=True, only_requested=True)
        except Conflict as exc:
            alternative['gap'] = str(exc)
            continue
        candidate = next((c for c in repriced if c['amount'] == case['amount']), None)
        if not candidate:
            alternative['gap'] = 'No matching order budget'
            continue
        if not trading_comparison.same_horizon(case, candidate):
            alternative['gap'] = 'No common valuation checkpoint'
            continue
        alternative.update(attribution=trading_comparison.contributions(candidate, proposed),
                           outcomes=candidate['outcomes'], fills=candidate['fills'], charges=candidate['charges'],
                           depth_covers_size=candidate['depth_covers_size'], valuation_gaps=candidate['valuation_gaps'])
        if candidate['depth_covers_size'] and candidate['outcomes']:
            alternative['status'] = 'SCENARIO'


def research_choice(row, cases):
    """A policy exception can be worth reviewing without becoming an order or a reservation."""
    needs_comparison = any(c['valuation_gaps'] and c['discounted_assets'] for c in cases)
    raw = row.get('research') or {}
    if not raw.get('discounted_assets') and not needs_comparison:
        return None
    if raw.get('rule_review') not in ('KEEP', 'RECONSIDER', 'UNRESOLVED'):
        raise ValueError('assess the discounted subset with research.pct, discounted_assets, rule_review and tradeoff')
    pct = amount_text(percent(raw.get('pct')))
    case = next((c for c in cases if c['pct'] == pct), {})
    trial = case.get('research_only', {}).get('discounted')
    if (not trial or not trial.get('principal_by_asset')
            or needs_comparison and (not case.get('discounted_assets')
                                     or not set(trial['assets']) <= set(case['discounted_assets']))):
        raise Conflict('identify the discounted, independently valued legs at a measured size')
    if (raw['rule_review'] == 'RECONSIDER' and (trial['status'] == 'UNPRICED'
            or Decimal(trial.get('after_same_exit_fee', {}).get('BASE', '0')) <= 0)):
        raise Conflict('compare priced costs before recommending a change of weights')
    return {'pct': pct, 'comparison_budget': case['amount'], 'candidate': trial,
            'basis': raw['basis'], 'rule_review': raw['rule_review'],
            'tradeoff': decisions._text(raw.get('tradeoff'), 'cost, concentration and case for retaining or reviewing the rule')}


def _compare_relative_history(db, result, cases, market, run_ref):
    """Compare like horizons against the bound public observations without setting a valuation or an action."""
    from .trading import material_key
    pairs = [(c.get('horizon_days'), row['relative_exit']) for c in cases
             for row in c['attribution'].get('missing_exit_break_even', {}).values()
             if (row.get('relative_exit') or {}).get('unit') == 'BTC/BNB']
    if not pairs or not run_ref:
        return
    snapshot = db.metadata(material_key(run_ref)) or {}
    if not market or snapshot.get('market_binding') != market:
        return
    series = snapshot.get('holding_inputs', {}).get('BNB', {}).get('relative_history', {})
    checks = series.get('direction_checks')
    if not checks or not series.get('horizon_days'):
        return
    values = {w['from']: Decimal(w['end_btc_per_bnb']) for w in series['windows']}
    shifted = [row.get('start_sensitivity', {}) for row in checks]
    for days, pair in pairs:
        if days != series['horizon_days']:
            continue
        if 'required_ratio' in pair:
            threshold = Decimal(pair['required_ratio'])
            # The samples overlap. Each count is for one filter only, never an estimated probability.
            pair['observations_at_or_above'] = [sum(values[d] >= threshold for d in row['starts']) for row in checks]
        if any(shifted):
            for key, label in (('required_ratio', 'at_or_above'), ('required_ratio_vs_wait', 'at_or_above_vs_wait')):
                if key not in pair:
                    continue
                threshold = Decimal(pair[key])
                # No eligible observations is different from none of the observations reaching the hurdle.
                pair['sensitivity_' + label] = [
                    {k: Decimal(row[k]) >= threshold for k in ('highest_high', 'high_without_peak_overlap') if k in row}
                    for row in shifted]
        if 'required_ratio' not in pair and 'sensitivity_at_or_above_vs_wait' not in pair:
            continue
        if 'relative_history' not in result:
            result['relative_history'] = {k: series[k] for k in
                                          ('current', 'horizon_days', 'direction_checks', 'sources', 'fee_history')
                                          if k in series}
    if 'relative_history' in result:
        return series


def _retain_partial_comparison(group, cases):
    """Expose an existing sensitivity to the reviewer, without declaring a discount or changing the action."""
    review = group['recovery']
    unpriced = {'VALUATION_UNKNOWN', 'VALUATION_PARTIAL'}.intersection(review.get('constraints', ()))
    if group['decision'] == 'UNRESOLVED' and unpriced:
        for case in sorted(cases, key=lambda c: Decimal(c['amount'])):
            hurdle = case.get('attribution', {}).get('missing_exit_break_even', {})
            if not hurdle or case.get('execution_gaps') or any(
                    p['kind'] != 'IDEAL' for p in case.get('price_gaps', {}).values()):
                continue
            risk = any(leg.get('state') == 'OPEN_RISK' for leg in case['leg_values'].values())
            scenario = 'HOLDING_RISK' if risk else 'BASE'
            if scenario in hurdle:
                paired = case['attribution'].get('paired_net_exits')
                if paired and paired['case'] == scenario:
                    review['paired_net_exits'] = {**paired, 'amount': case['amount']}
                review['missing_exit'] = {'amount': case['amount'], 'case': scenario,
                                          'assets': case['attribution']['missing'], **hurdle[scenario]}
                break
    if (not cases or group['decision'] != 'UNRESOLVED' or not unpriced
            or review.get('conditional') or group.get('research_only')):
        return
    case = min(cases, key=lambda c: Decimal(c['amount']))
    if case.get('depth_covers_size') is False:
        # A carried budget can fall below today's lot floor. Use only the
        # observed whole-basket minimum, never search for a profitable size.
        floor = case.get('trade_band', {}).get('minimum')
        if not floor or Decimal(floor) <= Decimal(case['amount']):
            return
        case = next((c for c in cases if Decimal(c['amount']) == Decimal(floor)), None)
        if (not case or not case.get('depth_covers_size') or case.get('execution_gaps')
                or case.get('price_basis') != 'OFFER' or case['leg_values'].keys() != group['weights'].keys()
                or any(gap['kind'] != 'IDEAL' for gap in case.get('price_gaps', {}).values())):
            return
        review['benchmark_pct'] = case['pct']
    trials = case.get('research_only', {})
    trial = trials.get('positive_subset') or trials.get('retain_unvalued', {})
    effects = trial.get('after_same_exit_fee') or trial.get('gross_before_costs', {})
    remaining = trial.get('cash_held', trial.get('retained_before_exit'))
    if (not trial.get('principal_by_asset') or not {'BASE', 'ADVERSE'} <= effects.keys()
            or Decimal(effects['BASE']) <= 0 or case.get('depth_covers_size') is False
            or remaining is None or Decimal(remaining) < 0 or any(Decimal(v) <= 0 for v in trial['principal_by_asset'].values())
            or any(case['leg_values'][a].get('state') not in ('OPEN_RISK', 'INTACT') for a in trial['assets'])):
        return
    # The figures already belong to this case.
    review['partial_comparison_pct'] = case['pct']
    if 'positive_subset' in trials:
        review['partial_comparison_kind'] = 'positive_subset'


def _active_quotes(plan, at):
    """Keep only live economic comparisons. None imply a purchase or an order."""
    return {k: {name: v for name, v in row.items() if name not in ('reconciliation', 'client_tags')}
            for k, row in plan.get('issued', {}).items()
            if (row.get('reserve_until') or row.get('valid_through'))
            and millis(row.get('reserve_until') or row['valid_through']) > millis(at)}


def previous_assessment(previous, policy, at):
    """A superseded comparison cannot supply cash or prove an order was cancelled."""
    from .trading_accounts import same_member_facts

    payload = (previous or {}).get('payload') or {}
    result = payload.get('result') or {}
    plan = result.get('topup') or {}
    if (not plan or previous.get('active') is False or decisions.assessment_gap(payload)
            or payload['policy']['basis'] != policy['basis']
            or not result.get('valid_until') or millis(result['valid_until']) <= millis(at)
            or not (policy.get('account_view') or {}).get('basis') or not same_member_facts(payload, policy)):
        carry = {}
        if (previous and previous.get('active') and result.get('valid_until') and millis(result['valid_until']) > millis(at)
                and payload.get('policy', {}).get('basis') == policy['basis'] and not decisions.assessment_gap(payload)):
            carry['issued'] = _active_quotes(plan, at)
        # Missing order coverage cannot establish that a previously observed
        # order is gone. Never import its old notional or valuation.
        units = (plan.get('cash') or {}).get('pending_buys') or {}
        if units:
            carry['cash'] = {'pending_buys': {unit: {'gap': 'CHECK_OPEN_ORDERS'} for unit in units}}
        return None, carry

    view = decisions.analysis_view(previous, at)
    live = view['payload']['result']['topup']
    live['issued'] = _active_quotes(live, at)
    groups = {name: item for name, item in live['groups'].items()
              if all(not limit or millis(limit) > millis(at)
                     for limit in (item.get('reserve_until'), (item.get('watch') or {}).get('valid_through')))}
    if len(groups) != len(live['groups']):
        # Group totals or watch terms for a lapsed instruction cannot
        # represent the remaining subset. Carry only the actual claims.
        live = {**{k: live[k] for k in ('issued', 'cash') if k in live}, 'groups': groups}
        view['payload']['result']['topup'] = live
    return view, live


def entry_screens(policy, selected, at):
    """Independent comparison per 100 when there is no quoted size, e.g. outside regular hours."""
    from .trading_quality import small_entry_test
    if not policy or policy.get('inputs', {}).get('opportunity_basis') != 'DISCOUNT_RECOVERY':
        return {}
    return {group: small_entry_test(basket, topup.basket_valuations(selected, basket,
                                           policy.get('planning_funds') or {}), [], at, account=policy.get('account_view'),
                                           fund_asks=policy.get('fund_asks', {}).get(group))
            for group, basket in policy.get('baskets', {}).items()}


def preview(db, policy, selected, market, previous, at, request, run_ref):
    require_current_topup(policy['inputs'])
    previous, prior = previous_assessment(previous, policy, at)
    funds = policy.get('planning_funds', {})
    cash, _ = capital(funds, prior, at, selected=selected)
    baskets = policy['baskets']
    recovery = policy['inputs'].get('opportunity_basis') == 'DISCOUNT_RECOVERY'
    result = {'cash': cash, 'market': market, 'account_basis': policy.get('account_view', {}).get('basis'),
              'baskets': {key: {**basket, 'valuation_gaps': value_gaps(topup.basket_valuations(selected, basket), basket, at)}
                          for key, basket in baskets.items()}}
    # Historical observations stay in the ledger, not in the list of applicable tariffs.
    if funds.get('spot_fees'):
        result['spot_fees'] = {pair: rate for pair, rate in funds['spot_fees'].items()
                               if current_spot_fee(rate, at)}
    if funds.get('cash_sources'):
        result['cash_sources'] = funds['cash_sources']
    if recovery:
        for basket in result['baskets'].values():
            basket['position_review'] = trading_recovery.position_review(basket['weights'], funds, at)
        result.update(opportunity_basis='DISCOUNT_RECOVERY', spot_comparisons=spot_comparisons(policy, selected, at),
                      previous_groups=prior.get('groups', {}),
                      resolved_tests={k: trading_recovery.reviewed_wait(db, previous, g.get('recovery', {}), at)
                                      for k, g in prior.get('groups', {}).items()})
    if recovery and 'groups' in request:
        requests = request['groups']
        if (request.keys() - {'groups'} or not isinstance(requests, dict)
                or not requests or requests.keys() - baskets.keys()):
            raise ValueError('preview active baskets against one shared pool')
        groups = {}
        for key, spec in requests.items():
            if not isinstance(spec, dict) or spec.keys() & {'basket', 'groups'}:
                raise ValueError('supply one measured size request per basket')
            sub = {k: v for k, v in spec.items() if k not in ('next_pct', 'minimum_edge_pct')}
            sub.update(basket=key, funding_basis='VERIFIED')
            check = preview(db, policy, selected, market, previous, at, sub, run_ref)
            loss, pct = check.get('loss_comparison'), percent(spec.get('pct'))
            target = next((c for c in check['cases'] if Decimal(c['pct']) == pct), None)
            floor = decisions._decimal(spec.get('minimum_edge_pct'), 'required discount after costs')
            if (not loss or not target or target['amount'] not in loss['supported_amounts'] or floor <= 0
                    or target.get('risk_value_gaps') or Decimal(target['supported_edge_pct']) < floor):
                raise Conflict('use a supported individual case for the shared funding comparison')
            size = percent(spec.get('next_pct', spec['pct']))
            follow = next((n for n in target['capacity']['next_choices'] if Decimal(n['pct']) == size), None)
            if not follow or follow.get('combined_change_usd') is None:
                raise Conflict('select another measured next size')
            groups[key] = {'decision': 'BUY', 'planned_pct': target['pct'], 'cases': check['cases'],
                           'recovery': {'sizing': {'next': follow}, 'loss_capacity': loss,
                                        'minimum_edge_pct': amount_text(floor)}}
        return {**result, 'joint_preview_only': combination_choices(groups, funds, cash, at)}
    fields = {'basket', 'sizes', 'pct', 'basket_comparison', 'books', 'fees', 'decision_case',
              'funding_basis', 'loss_capacity'}
    if not request.keys() <= (fields | {'research', 'paths'} if recovery else fields):
        raise ValueError('use basket and percentage sizes under the proportional policy')
    if not request.get('basket'):
        if request:
            raise ValueError('choose a basket to compare its percentage sizes')
        return result
    group = request['basket']
    if recovery:
        cash = comparison_cash(cash, request)
        result['sizing_basis'] = 'CONDITIONAL' if cash.get('conditional_only') else 'VERIFIED'
        result['comparison_base'] = cash['base']
    if group not in baskets:
        raise ValueError('choose an active whole basket')
    basket = baskets[group]
    terms = topup.basket_valuations(selected, basket, funds)
    offer = offered_pct = None
    if request.get('basket_comparison'):
        offered_pct = percent(request.get('pct'))
        if cash['base'] is None or not budget(Decimal(cash['base']), offered_pct):
            raise Conflict('no confirmed cash for this offer')
        comparison = {**request['basket_comparison'], 'decision_case': request.get('decision_case', 'HOLDING_RISK')}
        offer = trading_entry.basket_value(db, comparison, basket['weights'], terms, at, 0, {},
                                           funds, basket['currency'], budget(Decimal(cash['base']), offered_pct),
                                           execution_basis={'market': market, 'run': run_ref}, require_positive=False, cash_budget=True, recovery=recovery)
    books = observed_books(db, request.get('books', {}), basket, terms, at, market, run_ref, funds=funds)
    fees = comparison_fees(db, request, basket, funds, at, books, offer, recovery, market, run_ref)
    cases = size_cases(funds, basket, terms, cash, at, request.get('sizes', []), offer=offer, offered_pct=offered_pct,
                       books=books, decision_case=request.get('decision_case'), fees=fees, recovery=recovery,
                       loss=request.get('loss_capacity'))
    if recovery:
        result['trade_band'] = cases[0]['trade_band'] if cases else trade_band(
            basket, {**books, **(offer or {}).get('legs', {})}, fees, funds, Decimal(cash.get('base') or 0))
        if offer and fees and offer.get('fee_terms') != fees:
            raise Conflict('use the same fees for preview and adoption')
        compare_entries(request, cases, funds, basket, terms, cash, at, books, fees, offer,
                        group=group, basis=policy.get('basis'), previous=previous)
        relative = _compare_relative_history(db, result, cases, market, run_ref)
        result['loss_comparison'] = trading_recovery.loss_comparison(cases, request)
        for case in cases:
            case['conditional_requirements'] = trading_recovery.conditional_requirements(case, result['loss_comparison'])
    if offered_pct and not any(Decimal(c['pct']) == offered_pct for c in cases):
        raise ValueError('include the quoted percentage in the size comparison')
    from .trading_valuation import compare_offer
    for case in cases:
        levels = compare_offer(terms, case)
        if levels:
            case['value_comparison'] = levels
    if recovery:
        from .trading_quality import small_entry_test
        result['entry_test'] = small_entry_test(basket, terms, cases, at, history=relative,
                                                account=policy.get('account_view'),
                                                fund_asks=policy.get('fund_asks', {}).get(group))
        result['value_support'] = value_support(cases, result['entry_test'])
        result['product_observations'] = trading_access.observations(policy, basket, at, books)
    return {**result, 'basket': group, 'cases': cases, 'basket_comparison': offer}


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
        raise Conflict('the same observed opportunity already has a current quote')
    offer = trading_entry.basket_value(db, row.get('basket_comparison'), basket['weights'], terms, at,
                                       millis(watch['registered_at']), observed, funds, basket['currency'], amount,
                                       execution_basis=execution, cash_budget=True, require_positive=False)
    return offer, observed, signal


def combination_choices(groups, funds, cash, at):
    """Reprice the same measured candidates with a single holding ledger and cash pool."""
    selected, smallest, exposure, limits, horizons = {}, {}, {}, [], set()
    for key, group in groups.items():
        if group['decision'] != 'BUY':
            continue
        review = group['recovery']
        limits.append(Decimal(review['loss_capacity']['lower_usd']))
        case = next(c for c in group['cases'] if c['pct'] == group['planned_pct'])
        selected[key] = (case, review['sizing']['next'])
        horizons.add(case.get('horizon_days') or case['horizon'])
        for asset, value in case['existing_forward_adverse']['change_by_asset_usd'].items():
            exposure[asset] = min(Decimal(value), exposure.get(asset, Decimal(value)))
        smallest[key] = selected[key]
        for c in sorted(group['cases'], key=lambda x: Decimal(x['amount'])):
            if (c['amount'] not in review['loss_capacity']['supported_amounts']
                    or Decimal(c['amount']) > Decimal(case['amount']) or c.get('risk_value_gaps')
                    or Decimal(c['supported_edge_pct']) < Decimal(review['minimum_edge_pct'])):
                continue
            following = [n for n in c['capacity']['next_choices']
                         if n.get('risk_status') == 'SUPPORTED' and Decimal(n.get('settlement_room') or '-1') >= 0]
            if following:
                smallest[key] = (c, min(following, key=lambda n: Decimal(n['amount'])))
                break
    # Keep the original holdings under stress even if an allocation is deferred.
    # Across distinct horizons, do not fund a loss with a gain from another date.
    def pressure(x):
        return min(x, Decimal(0)) if len(horizons) > 1 else x

    held = (Decimal(cash.get('committed_stress_usd', '0')) + sum(pressure(x) for x in exposure.values())
            + trading_recovery.order_exposure(cash, {a: pressure(x) for a, x in exposure.items()}))
    pending = Decimal(cash['ledger_holds'])
    variants = [('PROPOSED', selected), ('REDUCED', smallest)]
    if len(selected) > 1:
        for group in selected:
            variants.extend([('ONLY', {group: selected[group]}), ('ONLY_REDUCED', {group: smallest[group]}),
                             ('DEFER', {k: v for k, v in selected.items() if k != group}),
                             ('REDUCE', {**selected, group: smallest[group]})])
    variants.append(('RETAIN', {}))
    seen, results = set(), []
    for kind, variant in variants:
        key = tuple((k, c['amount'], n['amount']) for k, (c, n) in variant.items())
        if key in seen:
            continue
        seen.add(key)
        now, next_total, stress, second = Decimal(0), Decimal(0), held, held
        cost, future, changes, gaps = {}, {}, {}, {}
        for k, (c, n) in variant.items():
            unit = c['charges']['funding_unit']
            cost[unit] = cost.get(unit, Decimal(0)) + Decimal(c['amount'])
            future[unit] = future.get(unit, Decimal(0)) + Decimal(n['amount'])
            now += Decimal(c['amount'])
            next_total += Decimal(n['amount'])
            delta = pressure(Decimal(c['adverse_change_usd']))
            stress += delta
            second += delta + pressure(Decimal(n['combined_change_usd']) - Decimal(c['capacity']['combined_change_usd']))
            horizon = str(c['horizon_days']) + ' 天' if c.get('horizon_days') else c['horizon']
            changes[horizon] = changes.get(horizon, Decimal(0)) + Decimal(c['net_after_exit'][c['supported_case']])
        for unit in cost:
            already = Decimal(cash['holds_by_currency'].get(unit, '0'))
            missing = cost[unit] + future[unit] + already - Decimal(funds['eligible'].get(unit) or '0')
            if missing > 0:
                gaps[unit] = amount_text(missing)
        room = Decimal(cash['base']) - now - next_total
        loss_room = min(limits) - max(-stress, -second, Decimal(0))
        results.append({'kind': kind, 'amounts': {k: c['amount'] for k, (c, n) in variant.items()},
                        'amount': amount_text(now), 'next_measured_total': amount_text(next_total),
                        'next_funding_by_currency': {u: amount_text(x) for u, x in future.items()},
                        'net_gain_by_checkpoint_u': {h: amount_text(x) for h, x in changes.items()},
                        'stress_basis': 'COMMON' if len(horizons) == 1 else 'NO_CROSS_DATE_OFFSETS',
                        'existing_and_committed_usd': amount_text(held), 'stress_usd': amount_text(stress),
                        'stress_after_next_usd': amount_text(second), 'loss_room_usd': amount_text(loss_room),
                        'room_after_next': amount_text(room), 'next_conversion_needed': gaps,
                        'after_contributions': topup.cash_forecast(funds, pending, now, at),
                        'within_capacity': not gaps and room >= 0 and loss_room >= 0})
    return results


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
    if any(Decimal(funds['eligible'].get(unit) or '0') - Decimal(cash['holds_by_currency'].get(unit, '0')) < draw for unit, draw in funding.items()):
        raise Conflict('combine the actual settlement currency draws before sizing concurrent purchases')
    combined['funding_by_currency'] = {k: amount_text(v) for k, v in funding.items()}
    if recovery:
        choices = combination_choices(groups, funds, cash, at)
        current = choices[0]
        if not current['within_capacity']:
            raise Conflict('compare smaller or deferred groups against dated funds, settlement currency and joint stress')
        combined.update({k: current[k] for k in ('next_measured_total', 'next_funding_by_currency', 'next_conversion_needed',
                                                'room_after_next', 'stress_basis', 'stress_usd', 'stress_after_next_usd',
                                                'loss_room_usd', 'existing_and_committed_usd')})
        combined['alternatives'] = choices
        if len(current['net_gain_by_checkpoint_u']) == 1:
            combined['simultaneous_adverse_change_cash'] = amount_text(sum(Decimal(c['adverse_change_cash']) for c in chosen))
    else:
        combined['simultaneous_adverse_change_cash'] = amount_text(sum(Decimal(c['adverse_change_cash']) for c in chosen))
    committed = Decimal(cash['ledger_holds'])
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


def aggregate(groups):
    """An unresolved basket has no amount. Only independently cleared purchases are issued."""
    if not groups or any(r['decision'] not in ('BUY', 'WAIT', 'UNRESOLVED') for r in groups.values()):
        raise ValueError('give an independent action for each scheduled basket')
    pending = sorted(k for k, r in groups.items() if r['decision'] == 'UNRESOLVED')
    buys = {k: r['amount'] for k, r in groups.items() if r['decision'] == 'BUY'}
    if any(v is None or Decimal(v) <= 0 for v in buys.values()):
        raise Conflict('each committed basket must have a positive known amount')
    if any(r.get('amount') is not None for r in groups.values() if r['decision'] == 'UNRESOLVED'):
        raise Conflict('an unresolved basket cannot have a committed amount')
    confirmed = sum((Decimal(x) for x in buys.values()), Decimal(0))
    action = 'BUY' if buys else 'UNRESOLVED' if pending else 'WAIT'
    return action, {'confirmed_amount': None if action == 'UNRESOLVED' else amount_text(confirmed),
                    'approved_groups': buys, 'pending_groups': pending,
                    'conditional_amounts': {k: c['amount'] for k in pending
                                            if (c := groups[k].get('recovery', {}).get('conditional'))}}


# The author identifies the missing product facts. A wallet transfer, price
# observation or group-level reconsideration cannot answer these questions.
PRODUCT_EVIDENCE = {
    'RIGHTS': {'TITLE': '投资人对具体产品的权属和追索顺位', 'SEGREGATION': '托管资产与自有财产的隔离',
               'RETURN': '托管或发行关系终止时的资产返还权'},
    'CREDIT': {'OBLIGOR': '对该产品负有兑付义务的主体与担保范围', 'SOLVENCY': '责任主体可用于履约的资产与负债覆盖',
               'PERFORMANCE': '对手方实际履约及相关整改落实情况'},
    'EXIT': {'TRADING': '该产品可用的交易场所和卖出限制', 'REDEMPTION': '该产品可行使的赎回、交割和退出条款',
             'CONVERSION': '该产品退出时的兑换路径和限制'},
}


def _unknown_product(kind, detail, assets):
    gaps = detail.get('gaps')
    if (set(detail) - {'status', 'gaps', 'assets', 'reason', 'recheck'} or not isinstance(gaps, list) or not gaps
            or any(not isinstance(g, str) or g not in PRODUCT_EVIDENCE[kind] for g in gaps)
            or len(set(gaps)) != len(gaps)):
        raise ValueError(f'access.{kind} UNKNOWN takes only status, gaps and optional affected assets. '
                         'Select one or more product checks: ' + ', '.join(PRODUCT_EVIDENCE[kind])
                         + '. Cash redemption and arrival belong to funding.')
    affected = detail.get('assets', sorted(assets))
    if (not isinstance(affected, list) or not affected or any(not isinstance(a, str) or a not in assets for a in affected)
            or len(set(affected)) != len(affected)):
        raise ValueError(f'access.{kind} must refer to distinct members of this basket')
    # A reviewed result can be submitted again. Accept previously derived
    # copy only when both the assets and the issue codes still support it.
    scope = '、'.join(sorted(affected))
    def wording(keys):
        issues = '、'.join(PRODUCT_EVIDENCE[kind][k] for k in keys)
        return {'reason': f'{scope} 的{issues}尚未核实。',
                'recheck': f'取得适用于 {scope} 的原始依据，逐项核对{issues}后重评。'}

    text = wording(sorted(gaps))
    for key in ('reason', 'recheck'):
        if key in detail and detail[key] not in (text[key], wording(gaps)[key]):
            raise ValueError(f'access.{kind} {key} does not match these product gaps. Supply status, gaps and assets')
    return {'status': 'UNKNOWN', 'gaps': sorted(gaps), 'assets': sorted(affected), **text}


def product_history(policy, at):
    if not policy:
        return {}
    return {name: trading_access.observations(policy, basket, at)
            for name, basket in policy.get('baskets', {}).items()}


def draft_limits(row, assets, observed):
    """Compare only the access questions decidable from the signed account.

    Additional book observations may still qualify an exit. Original legal
    passages are verified exclusively by product_checks on the service.
    """
    raw = row.get('access')
    if not isinstance(raw, dict) or not assets:
        return {}
    unknown = {kind: _unknown_product(kind, detail, assets) for kind, detail in raw.items()
               if kind in PRODUCT_EVIDENCE and isinstance(detail, dict) and detail.get('gaps')
               and detail.get('status', 'UNKNOWN') == 'UNKNOWN'}
    trading_access.split_limits(unknown, observed, PRODUCT_EVIDENCE)
    return {key: item['status'] for key, item in unknown.items()
            if key != 'EXIT' or item['status'] == 'PARTIAL'}


def product_checks(db, raw, at, *, assets, executable, observations=None):
    """Rights never follow from a price, funding balance or the valuation of the underlying."""
    if not isinstance(raw, dict) or raw.keys() != PRODUCT_EVIDENCE.keys():
        raise ValueError('check custody/return rights, counterparty credit and exit terms separately: RIGHTS, CREDIT, EXIT')
    result = {}
    for kind, detail in raw.items():
        if isinstance(detail, dict) and 'status' not in detail and detail.get('gaps'):
            detail = {**detail, 'status': 'UNKNOWN'}
        if not isinstance(detail, dict) or detail.get('status') not in {'VERIFIED','BLOCKED','UNKNOWN'}:
            raise ValueError('give original VERIFIED or BLOCKED evidence, or specify the exact access gaps')
        status = detail['status']
        if status == 'UNKNOWN':
            result[kind] = _unknown_product(kind, detail, assets)
            continue
        if set(detail) != {'status', 'reason', 'recheck', 'source', 'quote', 'valid_until'}:
            raise ValueError(f'access.{kind} {status} needs reason, recheck, source, quote and valid_until')
        entry = {'status': status, 'reason': decisions._text(detail.get('reason'), kind + ' basis'),
                 'recheck': decisions._text(detail.get('recheck'), 'what changes the ' + kind + ' finding')}
        source = detail.get('source') or {}
        digest = source.get('digest', '').removeprefix('sha256:')
        meta = db.metadata('trading.public.' + digest) if source.get('type') == 'BLOB' else None
        quote = decisions._text(detail.get('quote'), kind + ' original passage')
        if (not meta or meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL'
                or meta.get('direct_book_receipt') or meta.get('digest') != digest
                or millis(meta['known_at']) > millis(at) or quote not in db.value(digest)['content']):
            raise Conflict('bind the exact dated product terms, known before this assessment: ' + kind)
        expiry = detail.get('valid_until')
        if (not expiry or millis(expiry) <= max(millis(at), millis())
                or meta.get('valid_until') and millis(expiry) > millis(meta['valid_until'])):
            raise Conflict('recheck expired product terms: ' + kind)
        entry.update(source={'type':'BLOB','digest':digest}, quote=quote, valid_until=expiry)
        result[kind] = entry
    if observations:
        trading_access.split_limits(result, observations, PRODUCT_EVIDENCE)
    failed = [k for k, v in result.items() if v['status'] != 'VERIFIED']
    if executable and failed:
        raise Conflict('the purchase depends on unresolved or blocked conditions: ' + ', '.join(failed))
    return result


def value_support(cases, entry=None):
    """Keep price compensation independent of funding, execution permission and risk appetite."""
    net = []
    positive = []
    ceilings = []
    for case in cases:
        execution = case.get('execution_gaps') or {}
        if (case.get('price_basis') != 'OFFER' or not case.get('depth_covers_size')
                or not case.get('charges') or set(execution) - {'funding'}):
            continue
        if (case.get('supported_edge_pct') is not None and case.get('net_after_exit')
                and not case.get('risk_value_gaps') and not case.get('valuation_gaps')):
            net.append(case['pct'])
            if Decimal(case['supported_edge_pct']) > 0:
                positive.append(case['pct'])
        attribution = case.get('attribution') or {}
        bounds = attribution.get('paired_net_exits') or attribution.get('bounded_base_change')
        if bounds and bounds.get('high') is not None and Decimal(bounds['high']) <= 0:
            ceilings.append(case['pct'])
    excludes = bool(cases) and len(ceilings) == len(cases)
    # A measured price comparison remains meaningful without an executable
    # net return. Preserve its real economic scope at collection and adoption.
    coverage = Decimal((entry or {}).get('coverage_pct', '0'))
    allowed = ['COVERED_ONLY' if coverage < 100 else 'BEFORE_COSTS'] if coverage > 0 and not net else ['UNKNOWN']
    if excludes or (net and len(net) == len(cases) and not positive):
        allowed.append('INSUFFICIENT')
    if positive and not excludes:
        allowed.append('ATTRACTIVE')
    return {'allowed': allowed, 'net_pcts': net, 'positive_pcts': positive, 'upper_excludes': excludes}


def equity_reference(db, basket, terms, at, run_ref):
    """A weighted gross USD sensitivity, never an executable size, amount or FX assumption."""
    # Only actual independent equity asks can enter this comparison. A mark,
    # basket currency, stablecoin or token with a similar name cannot proxy one.
    legs = {}
    days = None
    total = {'base': Decimal(0), 'adverse': Decimal(0)}
    risk_gaps = []
    for asset, weight in basket['weights'].items():
        values = [v for v in terms.values() if v.get('assets') == [asset]]
        if len(values) != 1:
            return None
        valuation = values[0]
        est = valuation.get('holding_estimate') or {}
        if (est.get('asset') != asset or est.get('currency') != 'USD' or not est.get('horizon_days')
                or any(est.get(k) is None for k in total)):
            return None
        if days is not None and days != est['horizon_days']:
            return None
        days = est['horizon_days']
        ref = valuation.get('reference') or {}
        src = ref.get('source') or {}
        if src.get('type') != 'BLOB' or 'sample' in src or src not in valuation.get('evidence', ()):
            return None
        digest = src['digest'].removeprefix('sha256:')
        meta = db.metadata('trading.public.' + digest) or {}
        receipt = meta.get('direct_book_receipt') or {}
        if (not receipt.get('regular_session') or meta.get('execution_basis') or meta.get('run') != identity(run_ref)
                or not meta.get('valid_until') or millis(meta['valid_until']) <= millis(at)):
            return None
        try:
            record = db.value(digest)
            if not isinstance(record, dict) or not record.get('content'):
                return None
            raw = {'source': src, 'asset': asset, 'price': ref.get('quote'), 'currency': 'USD',
                   'quote': record['content']}
            offer = trading_entry.ask(db, raw, valuation, asset, at, 0)
        except (OSError, ValueError, Conflict):
            return None
        if not offer.get('session_verified') or Decimal(offer['price']) <= 0:
            return None
        for scenario in total:
            total[scenario] += Decimal(str(weight)) * (Decimal(str(est[scenario])) / Decimal(offer['price']) - 1)
        state = (valuation.get('holding_case') or {}).get('state')
        if state != 'INTACT' and (state != 'OPEN_RISK' or est.get('risk_value') is None):
            risk_gaps.append(asset)
        legs[asset] = {'source': src, 'ask': offer['price'], 'observed_ms': offer['observed_ms'],
                       'valid_until': meta['valid_until']}
    if not legs:
        return None
    return {'currency': 'USD', 'horizon_days': days, 'legs': legs, 'risk_value_gaps': sorted(risk_gaps),
            'gross_pct': {k: amount_text(v) for k, v in total.items()}}


def equity_references(db, policy, selected, at, run_ref):
    if not policy:
        return {}
    result = {}
    for key, basket in policy['baskets'].items():
        terms = topup.basket_valuations(selected, basket, policy.get('planning_funds'))
        screen = equity_reference(db, basket, terms, at, run_ref)
        if screen:
            result[key] = screen
    return result


def reference_entry(row, result, terms, cases, cash):
    """Rank a conditional historical debit, without offering it as a current quote.

    Only an explicit economic choice can reach this branch. Retain all
    restrictions, no order size, debit, capacity claim or reservation.
    """
    raw = row.get('recovery') or {}
    if 'reference_cash' not in raw:
        return
    review = result['recovery']
    source = (review.get('basis') or {}).get('source')
    entry = result.get('entry_test') or {}
    from .trading_quality import _joint_cases
    scenarios = _joint_cases(entry)
    requested = raw['reference_cash']
    if (result['decision'] != 'UNRESOLVED' or review['stance'] != 'UNRESOLVED' or
            review.get('assessment') == 'IMPAIRED' or review.get('conditional') or
            cases or row.get('exception') or not isinstance(requested, dict) or
            requested.keys() != {'amount', 'asset', 'paired_with'} or
            not all(isinstance(x, str) and x.strip() for x in requested.values())):
        raise Conflict('reference_cash 仅供无当前档位时的经济首选。给 {amount,asset,paired_with}，与 conditional_pct、exception 分开')
    asset, peer = requested['asset'], requested['paired_with']
    amount = decisions._decimal(requested['amount'], 'reference_cash.amount')
    options = scenarios.get(asset) or {}
    choice = options.get(amount_text(amount), {}).get(peer)
    limits = sorted(Decimal(k) for k in options)
    available = Decimal(result.get('comparison_base') or '0')
    if (not choice or amount <= 0 or amount != limits[0] or len(limits) < 2 or
            Decimal(choice['alone']) <= 0 or asset not in result['weights'] or peer not in result['weights']
            or source not in (entry.get('single_risk') or {}).get('others_at_base', {})
            or asset not in terms.get(source, {}).get('assets', ()) or
            review['basis'].get('quote') != terms[source].get('assessment') or
            result.get('valuation_gaps') or result['holding_evidence'].get('unestablished') or
            available < limits[1] or not cash.get('reserve_periods')):
        raise Conflict('核同风险的原估值、历史同配比小档和更大档、后续资金与单独承压后的正余量。不能据历史费用推定现价可买')
    reason = decisions._text(row.get('size_reason'), 'why the smaller reference beats waiting and the next amount')
    if not result.get('reconsider_when') or reason in (result['reason'], result.get('gap'), result['reconsider_when']):
        raise Conflict('独立说明为何值得承担同档共同压力、为何不选更大档，以及按哪些证据重比')
    review['conditional'] = {'amount': choice['amount'], 'reference': choice,
                             'larger': amount_text(limits[1]), 'size_reason': reason,
                             'risk_value_gaps': review.get('risk_value_gaps', []),
                             'execution_gaps': review.get('constraints', [])}


def _quoted_preference(row, result, terms, cash, at):
    """A conditional small-lot preference. No spend, reserve, or assumed terminal price."""
    from .trading_quality import _boundary_assessed, _conflict, _only_gap, conflict_evidence
    raw = row['recovery']
    request = raw['quoted_first']
    review = result['recovery']
    if (result['decision'] != 'UNRESOLVED' or review.get('stance') != 'UNRESOLVED'
            or review.get('assessment') == 'IMPAIRED' or review.get('conditional')
            or {'reference_cash', 'conditional_pct', 'risk_tradeoff'} & raw.keys()
            or row.get('exception') or row.get('pct') is not None or not isinstance(request, dict)
            or request.keys() != {'amount', 'more', 'less', 'balance'}
            or not all(isinstance(v, str) and v.strip() for v in request.values())):
        raise Conflict('quoted_first 仅供已有实测首档的条件首选。用 {amount,more,less,balance} 独立给两侧依据及取舍，不与占款、例外或其他首选并用')
    entry = result.get('entry_test') or {}
    test = (entry.get('quoted_exit') or {}).get('cash_comparison') or {}
    more = test.get('larger')
    base = review.get('basis') or {}
    source = base.get('source')
    focus = next((a for a, k in test.get('drivers', {}).items() if k == source), None)
    available = Decimal(result.get('comparison_base') or '0')
    if (not focus or not more or Decimal(test['scenarios']['BASE']['net_minus_cash']) <= 0
            or Decimal(more['scenarios']['ADVERSE']['net_minus_cash']) >= Decimal(test['scenarios']['ADVERSE']['net_minus_cash'])
            or decisions._decimal(request['amount'], 'quoted_first.amount') != Decimal(test['amount'])
            or base.get('quote') != terms[source].get('assessment') or test['currency'] != result['currency']
            or test['amount'] != entry.get('increment') or result['holding_evidence'].get('unestablished')
            or not cash.get('reserve_periods') or available < Decimal(test['amount']) + Decimal(more['amount'])):
        raise Conflict('核首档原单位、独立经营风险、基础正余量和更大档追加压力，以及两档与跨期预留。历史反弹不能单独支持倾向首批')
    balance = request['balance']
    reason = decisions._text(row.get('size_reason'), 'why a smaller conditional size beats waiting and adding more')
    observations = _conflict({'asset': focus, 'issue': 'VALUE', 'conflict': request},
                             'topup/first', set(test['drivers']), conflict_evidence(terms, {}, at))
    if (not observations or _only_gap(balance) or _only_gap(reason) or not result.get('reconsider_when')
            or reason == balance or any(v in (result['reason'], result.get('gap'), result['reconsider_when'])
                                        for v in (balance, reason))
            or not _boundary_assessed(test, balance, reason)):
        raise Conflict('引用同组两侧实证。在 balance 和 size_reason 比较带符号的首档优势与压力净差、经营条件、分段价值和失效点')
    review['conditional'] = {'amount': test['amount'], 'larger': more['amount'], 'size_reason': reason,
                             'quoted_first': {**request, 'amount': test['amount'], 'observations': observations},
                             'risk_value_gaps': review.get('risk_value_gaps', []),
                             'execution_gaps': review.get('constraints', [])}


def _addition_direction(result, factors, reasons, cases):
    """Derive the new-money preference from priced alternatives and verified exclusions.

    A blocked payment decides execution, never the investment thesis. An
    existing-position reduction is assessed separately in the spot review.
    """
    review = result['recovery']
    support = factors['value_support']
    action, value = result['decision'], factors['value']
    impaired = review['assessment'] == 'IMPAIRED'
    if impaired != (factors['thesis'] == 'IMPAIRED'):
        raise Conflict('use IMPAIRED only for damage established by the frozen basket holding case')
    conditional = review.get('conditional')
    blocked = 'BLOCKED' in reasons.values() or reasons.get('FUNDING') == 'NO_CAPACITY'
    net = set(support['net_pcts'])
    positive = set(support['positive_pcts'])
    loss = review.get('loss_capacity')
    exceeds = bool(cases and loss) and all(
        c['capacity'].get('joint_loss_usd') is not None and
        Decimal(c['capacity']['joint_loss_usd']) > Decimal(loss['upper_usd']) for c in cases)
    if review.get('stance') == 'PAUSED' and not impaired:
        raise Conflict('use PAUSED only for demonstrated impairment. Distinguish blocked execution from value')
    if impaired:
        if action != 'WAIT' or review['stance'] != 'PAUSED':
            raise Conflict('use WAIT/PAUSED for the evidenced damage and review existing exposure')
        return 'PAUSE', 'IMPAIRED'
    if action == 'BUY':
        if result.get('planned_pct') not in positive:
            raise Conflict('the chosen size itself needs a positive verified net edge')
        return 'ADD', 'PRICED_ENTRY'
    if action == 'UNRESOLVED':
        if conditional and conditional.get('quoted_first'):
            if (not cases or blocked or factors['thesis'] != 'INTACT' or value != 'COVERED_ONLY'
                    or exceeds or review.get('upper_bound_excludes_entry') or not review.get('basis')):
                raise Conflict('同档敏感性只说明部分已估值的条件首选，不覆盖持有受损、实证排除或超出承受能力的情况')
            return 'ADD', 'QUOTED_FIRST'
        if conditional and conditional.get('reference'):
            if (cases or blocked or factors['thesis'] != 'INTACT' or value != 'BEFORE_COSTS'
                    or review.get('upper_bound_excludes_entry') or not review.get('basis')):
                raise Conflict('历史档的条件首选不能覆盖当期报价、已被排除的价值或受损的持有依据')
            return 'ADD', 'REFERENCE_ENTRY'
        if conditional:
            if (not review.get('basis') or value == 'INSUFFICIENT' or exceeds
                    or factors['thesis'] in ('UNKNOWN','PARTIAL') or conditional['pct'] not in positive):
                return 'UNRESOLVED', 'CONDITIONAL_TEST'
            return 'ADD', 'CONDITIONAL_ENTRY'
        if (support['upper_excludes'] or review.get('upper_bound_excludes_entry') or
                (exceeds and len(cases) >= 2) or (value == 'INSUFFICIENT' and cases and len(net) == len(cases))):
            raise Conflict('已有各档净比较、上界或损失承受力的排除依据，先处理实际反证，再决定是否等待')
        return 'UNRESOLVED', 'OPEN_COMPARISON'
    if action == 'WAIT' and review.get('risk_tradeoff'):
        return 'HOLD', 'INCREMENTAL_RISK'
    if support['upper_excludes'] or review.get('upper_bound_excludes_entry'):
        return 'HOLD', 'UPPER_BOUND'
    if exceeds and len(cases) >= 2:
        return 'HOLD', 'LOSS_CAPACITY'
    if value == 'INSUFFICIENT' and cases and len(net) == len(cases):
        return 'HOLD', 'NET_COMPARISON'
    if blocked:
        alternative = (review.get('comparison') or {}).get('alternative_pct')
        if (value == 'ATTRACTIVE' and alternative in positive and not exceeds
                and factors['thesis'] in ('INTACT', 'WEAKENED')):
            return 'ADD', 'EXECUTION_BLOCKED'
        return 'UNRESOLVED', 'EXECUTION_ONLY'
    raise Conflict('WAIT needs measured insufficient compensation, a supported ceiling, loss capacity '
                   'or a verified exclusion. A citation or a missing input alone cannot rank waiting')


def thesis_issue(row, evidence):
    """An open product risk is not itself a downgrade of the group's holding case."""
    economics = row.get('economics')
    if not isinstance(economics, dict):
        return '须分别判断 economics.thesis 和新增价值'
    thesis = economics.get('thesis')
    observed = evidence.get('observed') or {}
    if thesis == 'UNKNOWN' and observed:
        return ('已有独立持有依据 ' + '、'.join(sorted(observed)) +
                '。部分成员尚无依据可选 PARTIAL，不能因报价、赎回或可付问题把整组设为 UNKNOWN')
    if thesis == 'PARTIAL' and not (observed and evidence.get('unestablished')):
        return 'PARTIAL 仅用于已有部分持有依据且另有成员价值未建立的组合'
    review = economics.get('thesis_review')
    if thesis != 'WEAKENED':
        if 'thesis_review' in economics:
            return 'thesis_review 只说明持有依据为何减弱。改判后须重新核实并去掉不适用的说明'
        return
    eligible = {value['source'] for value in observed.values() if value.get('state') == 'OPEN_RISK'}
    if not eligible:
        return '本组没有已核实的 OPEN_RISK 持有反证。核真实损害、尚缺的依据和追加风险，不能仅凭等待下调持有判断'
    if (not isinstance(review, dict) or review.keys() != {'source', 'reason'} or
            not isinstance(review.get('source'), str) or review['source'] not in eligible):
        return ('WEAKENED 须给 economics.thesis_review={source,reason}。从 ' +
                '、'.join(sorted(eligible)) + ' 选本组持有反证，说明哪项事实削弱持有用途或原判断哪里有误。'
                '仅新增不划算、已有风险未变或无法执行不代表持有依据变弱')
    reason = review['reason']
    recovery = row.get('recovery') or {}
    risk = (recovery.get('risk_tradeoff') or {}) if isinstance(recovery, dict) else {}
    if (not isinstance(reason, str) or not reason.strip() or
            any(isinstance(v, str) and v.strip() == reason.strip() for v in
                (row.get('reason'), economics.get('tradeoff'), risk.get('why') if isinstance(risk, dict) else None))):
        return 'thesis_review.reason 需单独说明持有依据的减弱，不能复用追加取舍、等待代价或压力测算'


def decision_factors(row, result, cash, cases, access):
    """Preserve every independent restriction, including those left after funding is resolved."""
    raw = row.get('economics') or {}
    support = value_support(cases, result.get('entry_test'))
    observed = support['allowed'][0]
    if (isinstance(raw, dict) and raw.get('value') in (None, 'UNKNOWN')
            and observed in ('COVERED_ONLY', 'BEFORE_COSTS')):
        raw = {**raw, 'value': observed}
    codes = {'thesis': ('INTACT','WEAKENED','IMPAIRED','PARTIAL','UNKNOWN'),
             'value': ('ATTRACTIVE','INSUFFICIENT','COVERED_ONLY','BEFORE_COSTS','UNKNOWN')}
    if not isinstance(raw, dict) or any(raw.get(k) not in states for k, states in codes.items()):
        raise ValueError('assess economics.thesis and value independently of execution. Omit direction for the derived result')
    factors = {k: raw[k] for k in codes}
    evidence = result['holding_evidence']
    if issue := thesis_issue(row, evidence):
        raise Conflict(issue)
    if factors['thesis'] == 'WEAKENED':
        factors['thesis_review'] = dict(raw['thesis_review'])
    if factors['value'] not in support['allowed']:
        raise Conflict('economics.value must match the measured scope. Only verified net comparisons support '
                       'ATTRACTIVE or INSUFFICIENT. A missing quote or fee never establishes insufficient value. '
                       'Review value_support.allowed: ' + ', '.join(support['allowed']))
    factors['value_support'] = support
    factors['tradeoff'] = decisions._text(raw.get('tradeoff'), 'best alternative and error cost at the same horizon')
    review = result.get('recovery', {})
    reasons = {}
    for kind, entry in access.items():
        if entry['status'] != 'VERIFIED':
            reasons[kind] = entry['status']
    if factors['thesis'] in ('IMPAIRED','UNKNOWN','PARTIAL'):
        reasons['THESIS'] = factors['thesis']
    if result.get('valuation_gaps'):
        reasons['VALUATION'] = sorted(result['valuation_gaps'])
    if review.get('risk_value_gaps'):
        reasons['RISK_VALUE'] = review['risk_value_gaps']
    if cash.get('base') is None or result.get('sizing_basis') == 'CONDITIONAL':
        reasons['FUNDING'] = 'UNPROVEN'
    elif not Decimal(cash['base']):
        reasons['FUNDING'] = 'NO_CAPACITY' if cash.get('complete') else 'UNPROVEN'
    tests = []
    if not cases:
        reasons['NET_PRICE'] = 'NO_COMPARABLE_SIZE'
    else:
        tests = [c for c in cases if c['pct'] == result.get('planned_pct')] if result['decision']=='BUY' else cases
        if not tests or not any(c.get('depth_covers_size') and not any(
                gap['kind'] != 'IDEAL' for gap in c.get('price_gaps', {}).values()) for c in tests):
            reasons['NET_PRICE'] = 'DEPTH_OR_QUOTE'
        gaps = [{asset: row['gap'] for asset, row in c.get('value_comparison', {}).items()
                 if row.get('gap')} for c in tests]
        if gaps and all(gaps):
            reasons['UNIT_COST'] = sorted({asset for group in gaps for asset in group})
        if tests and all(c['capacity'].get('combined_change_usd') is None for c in tests):
            reasons['EXPOSURE'] = 'INCOMPLETE'
        if tests and all(c.get('execution_gaps') for c in tests):
            reasons['EXECUTION'] = sorted({key for c in tests for key in c['execution_gaps']})
    if result['decision'] == 'BUY':
        unsupported = [asset for c in tests for asset, row in c.get('value_comparison', {}).items()
                       if row['comparison'] == 'BELOW_THRESHOLD']
        if unsupported:
            raise Conflict('even the supported upper bound falls below the selected net cost and compensation: '
                           + ', '.join(unsupported))
    direction, source = _addition_direction(result, factors, reasons, cases)
    if 'direction' in raw and raw['direction'] != direction:
        raise Conflict(f'economics.direction conflicts with {source} ({direction}). Omit direction. '
                       'Give the supporting comparison, or leave only the affected choice open')
    factors.update(direction=direction, direction_basis=source)
    if source == 'INCREMENTAL_RISK':
        factors['risk_preference'] = 'RETAIN_CAPITAL'
    if direction not in ('UNKNOWN', 'UNRESOLVED'):
        basis = review.get('basis')
        if not basis or not result.get('reconsider_when') or factors['tradeoff'] in (result.get('gap'), result['reason']):
            raise Conflict('identify the decisive fact, compare a distinct alternative and give the reversal test')
    if result['decision'] == 'BUY' and (reasons or factors['value'] != 'ATTRACTIVE'):
        raise Conflict('resolve every constraint and establish the incremental value before buying')
    blocked = ('BLOCKED' in reasons.values() or reasons.get('FUNDING') == 'NO_CAPACITY')
    execution = {k: v for k, v in reasons.items()
                 if k in {'RIGHTS','EXIT','CREDIT','FUNDING','NET_PRICE','EXECUTION'}}
    factors.update(access=access, restrictions=reasons,
                   execution=('BLOCKED' if blocked else 'PARTIAL' if 'PARTIAL' in execution.values()
                              else 'UNKNOWN' if execution else 'VERIFIED'),
                   after_funding=[k for k in reasons if k != 'FUNDING' and
                                  (k != 'EXECUTION' or set(reasons[k]) - {'funding'})])
    return factors


def _comparison_inputs(groups, baskets):
    """Report all malformed offers before pricing a leg or a budget."""
    issues = []
    for group, basket in baskets.items():
        row = groups[group]
        if not isinstance(row, dict):
            continue
        offer = row.get('basket_comparison')
        if offer is None:
            if row.get('comparison_pct') is not None:
                issues.append(f'{group} 无另行报价，比较档位用 sizes 中的 pct，去掉 comparison_pct')
            continue
        legs = offer.get('legs') if isinstance(offer, dict) else None
        errors = []
        if (not isinstance(legs, dict) or legs.keys() != basket['weights'].keys()
                or not all(isinstance(leg, dict) for leg in legs.values())):
            errors.append('legs 要逐项覆盖 ' + '、'.join(sorted(basket['weights'])))
        if isinstance(offer, dict) and 'books' in offer:
            errors.append('盘口引用 books 直接放在组内，不能放进 basket_comparison')
        if row.get('decision') != 'BUY':
            try:
                percent(row['comparison_pct'] if row.get('comparison_pct') is not None else row.get('pct'))
            except ValueError:
                errors.append('单独比较报价需要与报价一致的正 comparison_pct')
        if errors:
            issues.append(group + ' ' + '，'.join(errors))
    if issues:
        raise ValueError('。'.join(issues) + '。仅比较盘口时用 books、funding_basis 及 sizes，不交独立报价字段。')


def assess(db, policy, proposal, judgement, selected, market, previous, at, run_ref):
    require_current_topup(policy['inputs'])
    plan = proposal.get('topup') or {}
    inputs = plan.get('groups')
    baskets = policy['baskets']
    recovery = policy['inputs'].get('opportunity_basis') == 'DISCOUNT_RECOVERY'
    if not baskets or not isinstance(inputs, dict) or inputs.keys() != baskets.keys():
        raise ValueError('assess every active scheduled basket separately in topup.groups')
    _comparison_inputs(inputs, baskets)
    retention = decisions._text(plan.get('retention_reason'), 'why the combined exposure and value of waiting justify this total')
    previous, prior = previous_assessment(previous, policy, at)
    funds = policy.get('planning_funds', {})
    if 'settlements' in plan:
        raise ValueError('do not attribute payments to advice. Use the signed account position for the new plan')
    cash, issued = capital(funds, prior, at, selected=selected)
    effect = proposal.get('account_effect')
    topup.check_conditional_funding(cash, retention, effect.get('assessment') if isinstance(effect, dict) else None)
    base = Decimal(cash['base']) if cash['base'] is not None else None
    groups = {}
    watch_ids = set()
    total = total_pct = Decimal(0)
    for group, basket in baskets.items():
        row = inputs[group]
        if not isinstance(row, dict) or row.get('decision') not in ('WAIT', 'BUY', 'UNRESOLVED'):
            raise ValueError('each active basket needs its own BUY, WAIT or UNRESOLVED decision')
        action = row['decision']
        sizing_cash = comparison_cash(cash, row) if recovery else cash
        sizing_base = Decimal(sizing_cash['base']) if sizing_cash['base'] is not None else None
        if row.get('basket_comparison') and row.get('decision_case'):
            row = {**row, 'basket_comparison': {**row['basket_comparison'], 'decision_case': row['decision_case']}}
        terms = topup.basket_valuations(selected, basket, funds)
        gaps = value_gaps(terms, basket, at)
        result = {'decision': action, 'currency': basket['currency'], 'weights': basket['weights'],
                  'reason': decisions._text(row.get('reason'), 'decisive evidence for this basket'),
                  'amount': None if action == 'UNRESOLVED' else '0', 'valuation_gaps': gaps}
        if recovery:
            result['position_review'] = trading_recovery.position_review(basket['weights'], funds, at)
            result['recovery'], result['reconsider_when'] = trading_recovery.assessment(
                db, {**(row.get('recovery') or {}), 'basket': group}, terms, judgement['conditions'],
                prior.get('groups', {}).get(group), at, action, previous, watch=bool(row.get('watch')))
        else:
            result['reconsider_when'] = decisions._text(row.get('reconsider_when'), 'observable condition for the next assessment')
        if action == 'UNRESOLVED':
            result['gap'] = decisions._text(row.get('gap'), 'missing evidence that could change this group')
        if row.get('watch'):
            result['watch'] = registered_watch(db, group, basket, row['watch'], prior.get('groups', {}).get(group, {}).get('watch'), terms, at)
            key = result['watch']['id']
            if key in watch_ids or (key in issued and issued[key]['basket'] != group):
                raise Conflict('each basket opportunity needs its own identity')
            watch_ids.add(key)
        pct = percent(row['pct']) if row.get('pct') is not None else None
        amount = budget(sizing_base, pct) if sizing_base is not None and pct else None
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
                if not offer_pct or sizing_base is None or not budget(sizing_base, offer_pct):
                    raise ValueError('name the positive comparison percentage covered by these offers')
                offer = trading_entry.basket_value(db, row['basket_comparison'], basket['weights'], terms, at, 0, observed,
                                                   funds, basket['currency'], budget(sizing_base, offer_pct),
                                                   execution_basis={'market': market, 'run': run_ref}, cash_budget=True, require_positive=False, recovery=recovery)
                result['basket_comparison'] = offer
        books = observed_books(db, row.get('books', {}), basket, terms, at, market, run_ref, funds=funds)
        fees = comparison_fees(db, row, basket, funds, at, books, offer, recovery, market, run_ref)
        if offer and fees and offer.get('fee_terms') != fees:
            raise Conflict('bind the same funding route and fees to the chosen offer and all candidate sizes')
        cases = size_cases(funds, basket, terms, sizing_cash, at, row.get('sizes', []), offer=offer, offered_pct=offer_pct,
                           books=books, decision_case=row.get('decision_case'), fees=fees, recovery=recovery,
                           loss=(row.get('recovery') or {}).get('loss_capacity'))
        if offer and not any(Decimal(c['pct']) == offer_pct for c in cases):
            raise ValueError('include the amount covered by the executable offers in the size comparison')
        if recovery:
            result.update(sizing_basis='CONDITIONAL' if sizing_cash.get('conditional_only') else 'VERIFIED',
                          comparison_base=sizing_cash['base'])
            compare_entries(row, cases, funds, basket, terms, sizing_cash, at, books, fees, offer,
                            group=group, basis=policy.get('basis'), previous=previous)
            relative = _compare_relative_history(db, result, cases, market, run_ref)
            from .trading_valuation import compare_offer
            for case in cases:
                levels = compare_offer(terms, case)
                if levels:
                    case['value_comparison'] = levels
            candidate = research_choice(row, cases)
            if candidate:
                result['research_only'] = candidate
            history = trading_access.observations(policy, basket, at, books)
            if history:
                result['product_observations'] = history
            access = product_checks(db, row.get('access'), at, assets=basket['weights'],
                                    executable=action == 'BUY', observations=history)
            from .trading_quality import topup_tradeoff
            reference_screen = topup_tradeoff(row, result, terms, cases, at, account=policy.get('account_view'), history=relative,
                                               fund_asks=policy.get('fund_asks', {}).get(group))
            trading_recovery.validate_sizes(db, row, result, terms, cases, pct, sizing_base, at,
                                            access=access, cash=cash)
            _retain_partial_comparison(result, cases)
        else:
            opposed = any(min(Decimal(v) for v in r['advantage'].values()) < 0 < max(Decimal(v) for v in r['advantage'].values())
                          for c in cases for r in c.get('cash_routes', ()) if r.get('advantage'))
            if opposed and action in ('WAIT', 'BUY'):
                if not row.get('decision_case'):
                    raise ValueError('name the scenario behind the allocation when economically plausible outcomes disagree')
                result['scenario_basis'] = decisions._ranking_basis(db, terms, row.get('scenario_basis'), at, field='scenario_basis')
            if pct and (len(cases) < 2 or amount_text(pct) not in [case['pct'] for case in cases]):
                raise ValueError('compare the proposed percentage and a distinct alternative with retaining cash')
            unresolved_comparison = cases and all(c['cash_order'] == 'UNKNOWN' for c in cases)
            if action == 'WAIT' and (gaps or unresolved_comparison) and (base != 0 or not cash['complete']):
                exclusion = row.get('exclusion_basis')
                if not exclusion:
                    raise Conflict('record an unresolved valuation or cite decisive frozen evidence for waiting despite the gaps')
                result['exclusion_basis'] = decisions._ranking_basis(db, terms, exclusion, at, field='exclusion_basis')
            if action == 'WAIT' and not gaps and base and len(cases) < 2:
                raise ValueError('compare a smaller and a larger percentage for a funded, valued basket before choosing to wait')
            if action == 'WAIT' and base is None:
                raise Conflict('mark the available cash as unresolved when it has no confirmed lower bound')
            if action == 'WAIT' and entry_met and any(c['cash_order'] == 'AHEAD' and c['depth_covers_size'] for c in cases):
                result['exclusion_basis'] = decisions._ranking_basis(db, terms, row.get('exclusion_basis'), at, field='exclusion_basis')
            if action == 'BUY' and not any(case['pct'] == amount_text(pct) and case['cash_order'] == 'AHEAD'
                                           and case.get('adverse_change_cash') is not None for case in cases):
                raise Conflict('the chosen amount must have a positive measured advantage over available cash')
        if action == 'BUY':
            if any(not leg['offer'].get('filters', {}).get('LOT_SIZE') or leg['offer']['filters'].get('indicative')
                   for leg in offer['legs'].values()):
                raise Conflict('confirm each chosen product’s quantity increments and order limits')
            if not offer.get('fee_terms') or any(f['scope'] not in ('MAIN', 'PUBLISHED_CEILING')
                                                  for f in offer['fee_terms']['legs'].values()):
                raise Conflict('bind the main-account rate or applicable dated venue tariff and actual funding path')
            issued[issue_id]['funding_unit'] = offer['fee_terms']['funding_unit']
            if recovery:
                deadline = row.get('reserve_until')
                if not isinstance(deadline, str) or millis(deadline) <= millis(at):
                    raise ValueError('give the plan expiry separately from the observation window')
                item = issued[issue_id]
                selected_case = next(c for c in cases if Decimal(c['pct']) == pct)
                item.update(reserve_until=deadline, edge_pct=selected_case['supported_edge_pct'],
                            adverse_change_usd=selected_case['adverse_change_usd'],
                            net_after_exit=selected_case['net_after_exit'])
                if item.get('previous_signal'):
                    prior_edge = item.get('prior_edge_pct')
                    if item.get('same_thesis') and item['period_status'] == 'ROLLED':
                        matched = item['matched_execution']
                        matched.update(trading_recovery.rolled_discount(selected_case, item['previous_amount'], matched),
                                       rolling_days=item['period']['rolling_days'])
                        prior_edge = item['prior_edge_pct'] = matched['previous_edge_pct']
                    if (item.get('same_thesis') and item['period_status'] in ('SAME', 'ROLLED')
                            and (prior_edge is None or Decimal(item['edge_pct']) <= Decimal(prior_edge))):
                        raise Conflict('the new price must improve the comparable after-cost discount')
                    result['increment_review'] = {
                        'previous_amount': item['previous_amount'], 'prior_edge_pct': prior_edge,
                        'period_status': item['period_status'], 'matched_execution': item['matched_execution'],
                        'edge_pct': item['edge_pct'],
                        'same_thesis': item['same_thesis'], 'revaluation': item.get('revaluation')}
                result['reserve_until'] = deadline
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
        if recovery:
            from .trading_comparison import holding_evidence
            from .trading_quality import conditional_preference, exception, small_entry_test
            result['holding_evidence'] = holding_evidence(basket['weights'], terms)
            if action != 'BUY' and 'entry_test' not in result:
                result['entry_test'] = small_entry_test(result, terms, cases, at, history=relative,
                                                        reference_screen=reference_screen,
                                                        account=policy.get('account_view'),
                                                        fund_asks=policy.get('fund_asks', {}).get(group))
            trading_recovery.comparison_coverage(result, cases)
            if 'quoted_first' in row['recovery']:
                _quoted_preference(row, result, terms, cash, at)
            else:
                reference_entry(row, result, terms, cases, cash)
            result['economics'] = decision_factors(row, result, cash, cases, access)
            if action == 'UNRESOLVED' and not conditional_preference(result):
                result['exception'] = exception(row, basket['weights'], at, judgement['valid_until'],
                                                path=group, entry_test=result['entry_test'])
            if not cases:
                indicative = equity_reference(db, basket, terms, at, run_ref)
                if indicative:
                    # Bind the comparison to the decision without carrying an executable book forward.
                    result['equity_reference'] = {'as_of': at, **{key: val for key, val in indicative.items()
                                                                 if key != 'legs'}}
        groups[group] = result
    if recovery:
        from .trading_quality import historical_countercase_issue
        issues = []
        for name, item in groups.items():
            risk = (item.get('recovery') or {}).get('risk_tradeoff') or {}
            matched = (risk.get('cash_comparison') or {}).get('countercase')
            entry = item.get('entry_test') if risk.get('fee_reference') else None
            if issue := historical_countercase_issue(risk, matched=matched, entry=entry):
                issues.append(name + ' ' + issue)
        if issues:
            raise Conflict('。'.join(issues))
    if total_pct > 100 or (base is not None and total > base):
        raise Conflict('the simultaneous recommendations exceed the shared available cash')
    action, summary = aggregate(groups)
    if judgement['decision'] != action:
        raise ValueError('basket aggregate is ' + action + ': only confirmed purchases count; a pending group cannot mean WAIT')
    if proposal.get('amount') is not None and (action == 'UNRESOLVED' or decisions._decimal(proposal['amount'], 'total recommended cash') != total):
        raise Conflict('the total must equal the newly recommended amounts across groups')
    # This review supersedes the previous budget. Retain quotes for the
    # chosen groups only. Recurring advice never accumulates as an arrear.
    current = {r.get('tranche_id') or (r.get('watch') or {}).get('id')
               for r in groups.values() if r['decision'] == 'BUY'}
    issued = {k: v for k, v in issued.items() if k in current}
    judgement.update(amount=None if action == 'UNRESOLVED' else amount_text(total),
                     topup={'decision_version': 3, 'cash': cash, 'groups': groups, **summary,
                            'issued': issued,
                            'planned': {STABLE_POOL: amount_text(total)}, 'total_pct': amount_text(total_pct),
                            'retained': amount_text(base - total) if base is not None else None,
                            'retention_reason': retention, 'combined': combined_allocation(groups, funds, cash, total, at, recovery=recovery)})


def actions(plan):
    result = {}
    for key, row in plan['groups'].items():
        selected = {k: row[k] for k in ('decision', 'currency', 'amount', 'weights')}
        selected['label'] = BASKET_NAMES.get(key, '／'.join(row['weights']) + ' 组')
        if row.get('economics'):
            selected.update({k: row['economics'][k] for k in ('thesis', 'value', 'direction', 'execution', 'restrictions')})
            if row['economics'].get('direction_basis'):
                selected['direction_basis'] = row['economics']['direction_basis']
        if row['decision'] == 'BUY':
            selected.update(pct=row['planned_pct'], tranche_id=row.get('tranche_id') or row['watch']['id'])
        if row.get('recovery'):
            selected['opportunity_basis'] = 'DISCOUNT_RECOVERY'
            selected['stance'] = row['recovery']['stance']
            selected['change_ref'] = row['recovery'].get('change_ref')
            if row['recovery'].get('assessment'):
                selected['assessment'] = row['recovery']['assessment']
                selected['constraints'] = sorted(row['recovery'].get('constraints', ()))
                selected['valuation_gaps'] = sorted(row.get('valuation_gaps', {}))
                selected['decisive_source'] = (row['recovery'].get('basis') or {}).get('source')
                selected['risk_value_gaps'] = row['recovery'].get('risk_value_gaps', [])
            if row.get('research_only'):
                study = row['research_only']
                selected['research'] = {**{k: study[k] for k in ('pct', 'rule_review')},
                                        'assets': study['candidate']['assets']}
            if (row['recovery'].get('conditional') or {}).get('pct') is not None:
                selected['conditional_pct'] = row['recovery']['conditional']['pct']
            if plan.get('decision_version') == 3:
                conditional = row['recovery'].get('conditional')
                if conditional:
                    selected['conditional_amount'] = conditional['amount']
                    selected['funding_basis'] = row.get('sizing_basis')
                if row.get('reserve_until'):
                    selected['reserve_until'] = row['reserve_until']
                    selected['stage'] = 'ADDITIONAL' if row.get('increment_review') else 'FIRST'
                if row.get('research_only'):
                    selected['research']['budget'] = row['research_only']['comparison_budget']
                if row['recovery'].get('assessment') == 'IMPAIRED':
                    selected['review_existing'] = row['review_existing']
        result[key] = selected
    return result


def decision_terms(groups):
    """Only an actual amount or condition change warrants a new action when the cash base moves."""
    if not groups:
        return groups
    terms = {}
    for k, row in groups.items():
        item = dict(row)
        if item.get('conditional_amount') is not None:
            item.pop('conditional_pct', None)
        if item.get('stage') and item.get('amount') is not None:
            item.pop('pct', None)
        if (item.get('research') or {}).get('budget') is not None:
            item['research'] = {k: v for k, v in item['research'].items() if k != 'pct'}
        terms[k] = item
    return terms


_INSTRUCTIONS = {'decision', 'currency', 'weights', 'amount', 'stage', 'reserve_until'}
_VALUE = {'value', 'valuation_gaps'}
_RISKS = {'stance', 'assessment', 'risk_value_gaps', 'review_existing', 'funding_basis',
          'thesis', 'direction', 'execution', 'restrictions', 'constraints'}


def comparable_group(row):
    # An unranked legacy entry could store any direction. Keep its immutable
    # record but never introduce a fictitious change from that hidden field.
    if (row.get('direction_basis') in ('OPEN_COMPARISON', 'CONDITIONAL_TEST', 'EXECUTION_ONLY')
            and row.get('direction') == 'UNKNOWN'):
        return {**row, 'direction': 'UNRESOLVED'}
    if (not row.get('direction_basis') and row.get('decision') == 'UNRESOLVED'
            and row.get('value') == 'UNKNOWN' and row.get('assessment') == 'UNRESOLVED'
            and not row.get('conditional_amount') and row.get('direction') not in (None, 'UNRESOLVED')):
        return {**row, 'direction': 'UNRESOLVED'}
    return row


def group_changes(before, after):
    """Compare the adopted instructions and economic judgements, never the wording or source id."""
    changes = {}
    for subject in sorted(before.keys() | after.keys()):
        if subject not in before or subject not in after:
            changes[subject] = {'membership'}
            continue
        prior, current = comparable_group(before[subject]), comparable_group(after[subject])
        diff = set()
        if (current.get('direction_basis') in ('CONDITIONAL_ENTRY','REFERENCE_ENTRY','QUOTED_FIRST') and
                prior.get('conditional_amount') != current.get('conditional_amount')):
            diff.add('conditional_amount')
        for key in _INSTRUCTIONS | _VALUE | _RISKS:
            if key in ('thesis', 'value', 'direction', 'execution', 'restrictions', 'constraints') and key not in prior:
                if key == 'execution' and current.get(key) == 'BLOCKED':
                    diff.add(key)
                continue
            left, right = prior.get(key), current.get(key)
            if key in ('risk_value_gaps', 'valuation_gaps', 'constraints'):
                left, right = sorted(left or ()), sorted(right or ())
                if key == 'constraints':
                    # These remain the same open limitations. Compare
                    # directions, valuation, actual gaps and restrictions
                    # independently. More precise scope alone is no alert.
                    def limitations(values):
                        return sorted(trading_recovery.UNRESOLVED_LIMITS.get(v, v) for v in values)
                    left, right = limitations(left), limitations(right)
            if left != right:
                diff.add(key)
        if diff:
            changes[subject] = diff
    return changes


def changed_groups(before, after):
    return bool(group_changes(before or {}, after or {}))


_TRANSITIONS = {
    'thesis': ('持有依据', {'PARTIAL': '部分成员已建立', 'INTACT': '仍成立', 'WEAKENED': '减弱', 'IMPAIRED': '受损', 'UNKNOWN': '尚无独立持有依据'}),
    'value': ('新增价值', {'COVERED_ONLY': '仅覆盖部分权重', 'BEFORE_COSTS': '已算费前情景', 'ATTRACTIVE': '有吸引力', 'INSUFFICIENT': '不足', 'UNKNOWN': '缺整组含费比较'}),
    'direction': ('配置倾向', {'ADD': '增持', 'HOLD': '维持', 'REDUCE': '减持', 'PAUSE': '暂停', 'UNKNOWN': '尚无排序', 'UNRESOLVED': '首批与等待未分高下'}),
    'execution': ('执行条件', {'VERIFIED': '已核实', 'BLOCKED': '受阻', 'PARTIAL': '部分已核实，仍不能执行', 'UNKNOWN': '尚无可执行依据'}),
    'stance': ('补仓取舍', {'VALUE': '按价值买入', 'CONFIRMATION': '确认后买入', 'WAIT_PRICE': '等价格',
                          'WAIT_EVIDENCE': '等证据', 'REVALUE': '重新估值', 'PAUSED': '暂停', 'UNRESOLVED': '首批与等待未分高下'}),
}
_LIMIT_NAMES = {'RIGHTS': '产品权利', 'CREDIT': '对手方履约', 'EXIT': '退出', 'THESIS': '持有依据',
                'VALUATION': '估值', 'RISK_VALUE': '风险估值', 'FUNDING': '支付能力', 'NET_PRICE': '成交净价',
                'UNIT_COST': '单位成本', 'EXPOSURE': '敞口', 'EXECUTION': '执行'}


def _constraint_label(value):
    if value == 'FUNDING_CONDITIONAL':
        return '预留后有条件测算金额，实际支付另核'
    if value == 'EXPOSURE_SENSITIVITY':
        return '已测部分压力和其余敞口敏感度，整组压力仍不完整'
    if value == 'COMPARISON_BEFORE_COSTS':
        return '已有费前对照，缺完整含费比较'
    if value.endswith(('_UNKNOWN', '_BLOCKED', '_PARTIAL')):
        key, status = value.rsplit('_', 1)
        label = {'COMPARISON': '整组比较', 'ACCESS': '产品准入', **_LIMIT_NAMES}[key]
        return label + {'UNKNOWN': '依据不足', 'BLOCKED': '受阻', 'PARTIAL': '仅部分有据'}[status]
    return {'IMPAIRED': '持有逻辑受损', 'NO_FREE_CASH': '无可用资金', 'RANGE_CROSSES_COST': '价值区间跨越净成本',
            'LEFT_ENTRY': '按价值买入', 'CONFIRMED_ENTRY': '确认后买入',
            **_TRANSITIONS['stance'][1]}[value]


def value_corrections(before, prior, current, passage):
    """Correct only a verdict actually displayed from a prior unsupported comparison."""
    term, words = _TRANSITIONS['value']
    corrections = []
    for group, shown in before.items():
        prior_row = prior.get('groups', {}).get(group) or {}
        old = (prior_row.get('economics') or {}).get('value')
        now = (current.get('groups', {}).get(group) or {}).get('economics') or {}
        label = shown.get('label')
        if (not label or not now.get('value_support') or now.get('value') not in words
                or old not in ('ATTRACTIVE', 'INSUFFICIENT') or shown.get('value') != old
                or old in value_support(prior_row.get('cases') or [])['allowed']):
            continue
        prefixes = [term + '为', *(term + '由“' + w + '”改为' for w in words.values())]
        if not any(label + '的' in line and any(p + '“' + words[old] + '”' in line for p in prefixes)
                   for line in passage.split('。')):
            continue
        corrections.append(label + '此前把新增价值判为“' + words[old] +
                           '”，当时的整组含费比较和价值边界不足以支持该判断。本次为“' + words[now['value']] + '”。')
    return corrections


def _observed_exit(row):
    check = ((row.get('economics') or {}).get('access') or {}).get('EXIT') or {}
    if check.get('status') != 'PARTIAL' or check.get('evidence_for') != 'TRADING':
        return None
    evidence = check.get('evidence', {})
    phrases = []
    for key, text in (('spot_bid', '同币种买盘'), ('posted_sales', '历史卖出到账'),
                      ('regular_ask', '正常盘卖一'), ('cash_settlement', '历史证券交割')):
        names = [a for a, proof in evidence.items() if proof == key]
        if names:
            names.sort()
            prefix = '' if set(names) == set(row['weights']) else '、'.join(names) + '的'
            phrases.append(prefix + text)
    if phrases:
        return '退出参考包括' + '、'.join(phrases) + '，仅凭这些记录无法确定本次可卖数量和净额'


def group_update(before, plan):
    """One quote per member, derived only from groups that changed since actual display."""
    if not before or not plan.get('groups'):
        return None
    after = actions(plan)
    changes = group_changes(before, after)
    if not changes:
        return None
    fields = set().union(*changes.values())
    impact = ('PLAN' if fields & (_INSTRUCTIONS | {'membership', 'conditional_amount'}) else
              'RISK' if fields & _RISKS else 'VALUE')
    lines, exits = [], {}
    for subject, diff in changes.items():
        left, right = comparable_group(before.get(subject, {})), comparable_group(after.get(subject, {}))
        name = (right or left)['label']
        if 'membership' in diff:
            lines.append(name + ('本次纳入补仓判断。' if right else '已退出本次补仓范围。'))
            continue
        notes, sale = [], None
        if 'conditional_amount' in diff:
            notes.append(f"条件金额为 {right['conditional_amount']} {right['currency']}，未占款")
        if diff & _INSTRUCTIONS:
            if {'decision', 'amount', 'currency', 'stage'} & diff:
                notes.append('补仓安排改为' + {'BUY': '买入', 'WAIT': '等待', 'UNRESOLVED': '尚不能确定首批金额'}[right['decision']])
                if right['decision'] == 'BUY':
                    notes[-1] += ' ' + right['amount'] + ' ' + right['currency']
                    if right.get('stage'):
                        notes[-1] += '（' + ('首批' if right['stage'] == 'FIRST' else '追加') + '）'
            if 'weights' in diff:
                notes.append('配比改为' + '、'.join(a + ' ' + str(w) for a, w in sorted(right['weights'].items())))
            if 'reserve_until' in diff:
                expiry = right.get('reserve_until')
                notes.append('建议最迟有效至' + utc(expiry).astimezone(ZoneInfo('Asia/Tokyo')).strftime('%m/%d %H:%M JST')
                             if expiry else '原批次建议已结束')
        for k, (term, words) in _TRANSITIONS.items():
            if k not in diff or right.get(k) not in words:
                continue
            was = words.get(left.get(k))
            notes.append(term + ('由“' + was + '”改为' if was else '为') + '“' + words[right[k]] + '”')
        if 'restrictions' in diff:
            old, new = left.get('restrictions') or {}, right.get('restrictions') or {}
            for k, label in _LIMIT_NAMES.items():
                if old.get(k) == new.get(k) or (k == 'THESIS' and 'thesis' in diff):
                    continue
                status = new.get(k)
                if isinstance(status, list):
                    items = ['支付能力' if key == 'funding' else key for key in status]
                    notes.append(label + '受限于' + '、'.join(items))
                elif status:
                    if k == 'EXIT' and status == 'PARTIAL' and (sale := _observed_exit(plan['groups'][subject])):
                        notes.append(sale)
                    elif k == 'EXPOSURE' and status == 'INCOMPLETE':
                        notes.append('无法合计存量与本批的压力损失')
                    else:
                        notes.append(label + {'BLOCKED': '受阻', 'PARTIAL': '仅部分有据', 'NO_CAPACITY': '不足',
                                              'NO_COMPARABLE_SIZE': '缺可比档位', 'UNPROVEN': '未证实足额',
                                              'DEPTH_OR_QUOTE': '缺有效报价或深度'}.get(status, '未获证实'))
                else:
                    notes.append(label + '不再列为本轮限制')
        if not notes:
            if 'constraints' in diff:
                before_set = set(left.get('constraints') or ())
                after_set = set(right.get('constraints') or ())
                for category, titles in ((after_set - before_set, '新增限制为'), (before_set - after_set, '本轮不再列入的限制为')):
                    if category:
                        notes.append(titles + '、'.join(_constraint_label(v) for v in sorted(category)))
            else:
                for k, title in (('valuation_gaps', '估值待核'), ('risk_value_gaps', '压力估值待核'),
                                 ('review_existing', '需复核存量')):
                    if k in diff:
                        notes.append(title + '标的改为' + ('、'.join(right.get(k) or ()) or '无'))
                if 'funding_basis' in diff:
                    notes.append('测算资金改为' + {'VERIFIED': '已核金额', 'CONDITIONAL': '条件金额'}.get(
                        right.get('funding_basis'), '未设条件档'))
                if 'assessment' in diff and not notes:
                    notes.append('补仓限制改为' + _constraint_label(right['assessment']))
        if sale and notes == [sale]:
            exits.setdefault(sale, []).append(name)
        elif notes:
            lines.append(name + '的' + '，'.join(notes) + '。')
    lines.extend('、'.join(names) + '的' + detail + '。' for detail, names in exits.items())
    return (impact, ''.join(lines)) if lines else None


def action_text(row):
    group = row.get('label') or '／'.join(row['weights'])
    basis = row.get('direction_basis')
    if basis == 'QUOTED_FIRST':
        return f"{group} 按同量退出情景有条件偏向首批 {row['conditional_amount']} {row['currency']}，不占款"
    if basis == 'REFERENCE_ENTRY':
        return f"{group} 按原配比历史费用试算，有条件偏向首批 {row['conditional_amount']} {row['currency']}，未确认成交条件，不占款"
    if basis == 'CONDITIONAL_ENTRY':
        return f"{group} 有条件优先补 {row['conditional_amount']} {row['currency']}，当前不占款"
    if basis in {'EXECUTION_BLOCKED', 'EXECUTION_ONLY'}:
        direction = '有新增价值' if basis == 'EXECUTION_BLOCKED' else '新增价值未定'
        return f"{group} {direction}，执行受限"
    if basis == 'IMPAIRED':
        return group + ' 持有依据受损，暂停新增'
    if basis in {'UPPER_BOUND', 'NET_COMPARISON', 'LOSS_CAPACITY', 'INCREMENTAL_RISK'}:
        return group + ' 建议等候，本轮不追加'
    if row['decision'] == 'UNRESOLVED':
        return group + (' 首批与等待尚无法排序' if basis == 'OPEN_COMPARISON' else ' 额外投入金额未定')
    if row['decision'] == 'BUY':
        if row.get('stage'):
            stage = '首批' if row['stage'] == 'FIRST' else '追加'
            return f"{group} {stage}补 {row['amount']} {row['currency']}"
        return f"{group} 补 {row['amount']} {row['currency']}（可补资金的 {row['pct']}%）"
    return f"{group} 补 0 {row['currency']}"


def payment_transitions(before, current):
    """Compare capacity and open exposure with the actual receipt, never a previous simulation."""
    if not before:
        return []
    after = payment_terms(current)
    if before == after:
        return []
    lines = []
    for unit in sorted(before['orders'].keys() | after['orders'].keys()):
        old, new = before['orders'].get(unit), after['orders'].get(unit)
        if old == new:
            continue
        if new is None:
            lines.append(unit + ' 未见剩余现货买单和对应锁款，按本轮持仓重估敞口。')
        elif not new['legs']:
            lines.append(unit + ' 买单占用尚待核实，新增敞口不能按零估计。')
        elif not old or not old['legs']:
            lines.append(unit + ' 本次确认仍有未结买单，须计入潜在敞口。')
        else:
            changed = [term for field, term in (('legs', '余量或限价'), ('locked', '锁款'), ('count', '笔数'),
                                                ('gap', '风险核算条件')) if old[field] != new[field]]
            lines.append(unit + ' 未结买单的' + '、'.join(changed) + '有变化，已按本轮记录重估。')
    status = {'COVERED': '规划本金足额', 'UNKNOWN': '规划资金来源待核', 'SHORTFALL': '已确认不足',
              'UNPROVEN': '尚未证实足额', 'CONDITIONAL': '规划本金可覆盖，支付额度另核'}
    immediate = _payment_changes_action(current)
    def capacity(facts, day):
        if day in facts['conditional_coverage']:
            return 'CONDITIONAL' if immediate else 'COVERED'
        return facts['coverage'].get(day)
    by_change = {}
    for day in sorted(before['coverage'].keys() | after['coverage'].keys()):
        left, right = capacity(before, day), capacity(after, day)
        if left != right:
            by_change.setdefault((left, right), []).append(day)
    for (left, right), days in by_change.items():
        prefix = '、'.join(days) + ' 的定投预留'
        if right is None:
            lines.append(prefix + '已移出本次测算窗口。')
        elif left is None:
            lines.append(prefix + '新纳入本轮，' + status[right] + '。')
        else:
            lines.append(prefix + '由“' + status[left] + '”变为“' + status[right] + '”。')
    if immediate and before['unknown'] != after['unknown']:
        lines.append('可按期动用的金额转为待核。' if after['unknown'] else '本轮已能按到账时间核算资金，仍先扣除预留和未结占用。')
    for field, name in (('spot_recheck', '现货'), ('funding_recheck', '资金钱包')):
        added = sorted(set(after[field]) - set(before[field]))
        cleared = sorted(set(before[field]) - set(after[field]))
        if added:
            lines.append('、'.join(added) + ' 的' + name + '余额新增复核要求。')
        if cleared:
            lines.append('、'.join(cleared) + ' 的' + name + '余额已不在本次复核范围内，未核款项仍不计入。')
    if before['conditional'] != after['conditional']:
        lines.append({None: '本轮不再以待核到账款测算条件金额。',
                      'UNPAIRED': '条件测算取决于理财和现货余额能否核清重叠。',
                      'REDEMPTION': '条件测算取决于可赎额度和到账时间。'}[after['conditional']])
    if before['conversion'] != after['conversion']:
        lines.append('下一批付款新增换币条件。' if after['conversion'] else '下一批付款不再要求额外换币。')
    return lines


def _order_clauses(cash):
    lines = []
    for unit, row in cash.get('pending_buys', {}).items():
        locked = Decimal(row.get('spot_locked') or 0)
        if not row.get('orders'):
            balance = f"现货另锁 {locked:,f} {unit}，已从可用额排除，" if locked else ''
            lines.append(balance + f"{unit} 买单与余额待核，暂不能确定新增风险")
            continue
        amounts = {}
        for leg in row['orders']:
            asset = leg['asset']
            amounts[asset] = amounts.get(asset, Decimal(0)) + Decimal(leg['remaining'])
        size = '、'.join(f"{amount_text(q)} {a}" for a, q in sorted(amounts.items()))
        text = f"{row['count']} 笔现货买单另锁 {locked:,f} {unit}，未计入可用额。余单若全成，扣费前将增加 {size}"
        if row.get('gap'):
            text += '，压力损失待核'
        else:
            loss = -Decimal(row['change_usd'])
            if len(amounts) == 1:
                asset = next(iter(amounts))
                path = cash['order_paths'][asset]
                low = next((d['limit'] for d in row['orders'] if d['limit_usd'] == path['price_usd']), None)
                price = f"{Decimal(low):,f} {unit}" if low else f"{Decimal(path['price_usd']):,f} USD"
                text += f"。按 {asset} 跌至 {price} 测算"
            text += f"，挂单部分含估计买费的新增压力损失约 {loss:,.2f} USD"
        lines.append(text)
    return [line + '。' for line in lines]


def payment_coverage(cash):
    """Evaluate each policy date against verified cash and then the dated principal."""
    balances = {row['date']: row.get('balance') for row in cash.get('after_contributions') or ()}
    projected = {row['date']: row.get('balance') for row in cash.get('conditional_dates') or ()}
    dates = sorted(set(cash.get('scheduled_dates', ())) | balances.keys() | projected.keys())
    if cash.get('reserve_issue') == 'CALENDAR':
        return {day: 'UNPROVEN' for day in dates}, []
    coverage, conditional = {}, []
    for day in dates:
        balance = balances.get(day)
        # A planning path can include additional principal on every date.
        # Its presence never invalidates already sufficient verified cash.
        if balance is not None and Decimal(balance) >= 0:
            coverage[day] = 'COVERED'
        elif projected.get(day) is not None and Decimal(projected[day]) >= 0:
            coverage[day] = 'PROJECTED'
            conditional.append(day)
        elif projected.get(day) is not None:
            coverage[day] = 'SHORTFALL' if cash.get('planning_complete') else 'UNPROVEN'
        elif balance is None:
            coverage[day] = 'UNKNOWN'
        elif cash.get('complete') is True:
            coverage[day] = 'SHORTFALL'
        else:
            coverage[day] = 'UNPROVEN'
    return coverage, conditional


def _payment_changes_action(plan):
    return any(row.get('decision') == 'BUY' or (row.get('recovery') or {}).get('conditional')
               or (row.get('recovery') or {}).get('assessment') == 'NO_FREE_CASH'
               for row in plan['groups'].values())


def payment_terms(plan):
    """Changes that alter capacity, settlement or exposure, independent of the cash ticker."""
    cash = plan.get('cash') or {}
    orders = {}
    for unit, item in cash.get('pending_buys', {}).items():
        # A read time or a moving mark isn't a new order. Preserve exact quantities and prices.
        legs = sorted([r['asset'], amount_text(Decimal(r['remaining'])), amount_text(Decimal(r['limit']))]
                      for r in item.get('orders', ()))
        locked = item.get('spot_locked')
        orders[unit] = {'gap': item.get('gap'), 'count': item.get('count'), 'legs': legs,
                        'locked': amount_text(Decimal(locked)) if locked is not None else None}
    coverage, projected = payment_coverage(cash)
    conditional = any(row.get('sizing_basis') == 'CONDITIONAL' and (row.get('recovery') or {}).get('conditional')
                      for row in plan['groups'].values())
    return {'orders': orders, 'coverage': coverage, 'conditional_coverage': projected,
            'spot_recheck': sorted(cash.get('spot_recheck', ())),
            'funding_recheck': sorted(cash.get('funding_recheck', ())), 'unknown': cash.get('base') is None,
            'conditional': ('UNPAIRED' if cash.get('unpaired_earn') else 'REDEMPTION') if conditional else None,
            'conversion': bool((plan.get('combined') or {}).get('next_conversion_needed'))}


def _projected_reserve(cash, dates):
    schedule = cash.get('scheduled_by_unit') or {}
    base = '、'.join(dates) + ' 的定投预算按现有规划本金测算可覆盖。'
    if not schedule:
        return base
    amounts = {row['date']: Decimal(row['contribution']) for row in cash['conditional_dates']}
    groups = {}
    for day in dates:
        parts = tuple((unit, Decimal(rows[day])) for unit, rows in sorted(schedule.items()) if day in rows)
        if (not parts or any(unit not in STABLECOINS or value < 0 for unit, value in parts)
                or sum(n for _, n in parts) != amounts.get(day)):
            return base
        groups.setdefault(parts, []).append(day)
    rows = []
    for parts, days in groups.items():
        split = '、'.join(f'{amount_text(n)} {unit}' for unit, n in parts if n)
        if not split:
            return base
        rows.append('、'.join(days) + (' 各预留 ' if len(days) > 1 else ' 预留 ') + split)
    gaps = cash.get('funding_gaps') or {}
    condition = ('支付前须确认可赎金额及到账时间' if 'VERIFY_REDEMPTION_AND_CREDIT_TIME' in gaps.values()
                 else '支付前须确认原币实际可用额')
    return '，'.join(rows) + '。规划本金可覆盖，' + condition + '。'


def required_clauses(plan):
    """Use the same independent payment and order clauses for drafting and final validation."""
    cash = plan.get('cash') or {}
    clauses = []
    if any(row['decision'] == 'BUY' for row in plan['groups'].values()):
        if plan.get('retained') is None:
            raise Conflict('verify the retained budget before recommending a purchase')
        retained = Decimal(plan['retained']).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
        floor = '' if cash.get('complete') else '至少'
        periods = cash.get('reserve_periods')
        window = ('两期' if periods == 2 else f'{periods}期') if periods else '各期'
        clauses.append(f'扣除本批和{window}定投预留后{floor}留存 {retained:,.2f} U。')
    elif cash.get('reserve_issue') == 'CALENDAR':
        clauses.append('分币种定投日历与预留期数或合计未能对齐，不能释放额外补仓额度。')
    elif cash.get('reserve_issue') == 'CASH_SOURCE':
        clauses.append('尚无可核实的按期可用余额，条件测算不增加可支付的补仓额度。')
    elif cash.get('base') is None:
        clauses.append('可按期支付的补仓金额待核，未核资金不计入可用额。')
    coverage, projected = payment_coverage(cash)
    if projected:
        clauses.append(_projected_reserve(cash, projected))
    limited = [day for day, status in coverage.items() if status == 'UNPROVEN' and day not in projected]
    gaps = cash.get('uncovered_by_known_sources') or {}
    if limited and set(limited) == set(gaps):
        amounts = '、'.join(f'{day} 差 {gaps[day]} U' for day in limited)
        clauses.append('仅按已核来源，累计定投预留在 ' + amounts + '。余额及占用未能完整核对，不能据此认定实际短缺。')
    elif limited and cash.get('reserve_issue') != 'CALENDAR':
        clauses.append('、'.join(limited) + ' 的定投预留按已知来源尚不能覆盖，其他可用资金仍待核实。')
    unknown = [day for day, status in coverage.items() if status == 'UNKNOWN']
    if unknown and cash.get('reserve_issue') == 'CASH_SOURCE':
        clauses.append('、'.join(unknown) + ' 缺少可计入的本金记录，无法推算预留差额。')
    elif unknown:
        clauses.append('、'.join(unknown) + ' 的定投规划资金来源待核，暂无法核算。')
    for row in cash.get('conditional_dates') or cash.get('after_contributions') or ():
        if coverage[row['date']] == 'SHORTFALL':
            clauses.append(f"截至 {row['date']}，累计定投预留已确认不足 {amount_text(-Decimal(row['balance']))} U。")
    if cash.get('spot_recheck'):
        clauses.append('、'.join(cash['spot_recheck']) + ' 同轮现货可用额下降，按较低值计算。')
    if cash.get('funding_recheck'):
        clauses.append('、'.join(cash['funding_recheck']) + ' 钱包分项已变化，剔除未核差额。')
    if any(row.get('sizing_basis') == 'CONDITIONAL' and (row.get('recovery') or {}).get('conditional')
           for row in plan['groups'].values()):
        condition = '核实与现货没有重叠且能按期到账' if cash.get('unpaired_earn') else '核实可赎金额及到账时间'
        clauses.append(f'条件金额须先{condition}，未计入正式占用。')
    if (plan.get('combined') or {}).get('next_conversion_needed'):
        clauses.append('下一批需先核换币成本和实际到账。')
    return clauses + _order_clauses(cash)


def _subset_stress_text(trial, unvalued=None):
    stress = trial.get('stress_test')
    if not stress:
        return ''
    combined = stress['first']['covered_change_usd']
    covered = '本组可估存量和假设成交的挂单' if 'pending_change_usd' in stress else '本组可估存量'
    effect = ('存量与这笔合计的压力变动待核' if combined is None else
              f"计入{covered}，压力变动约 {Decimal(combined):+.2f} 美元")
    if stress['existing_gaps']:
        effect += '，未含 ' + '、'.join(stress['existing_gaps']) + ' 存量'
        if unvalued:
            loss = -Decimal(unvalued['existing_per_pct_drop_usd'])
            effect += f'。这部分存量市值每跌 1%，另损约 {loss:.2f} 美元'
    again = stress['same_size_twice']
    left = Decimal(again['after_reserves']).quantize(Decimal('0.01'), rounding=ROUND_FLOOR)
    if stress.get('conditional_funding'):
        room = '待核资金如期可用时，' + (f"定投预留后预计余 {left} U" if left >= 0 else f"预计仍差 {-left} U")
    else:
        room = f"定投预留后至少余 {left} U" if left >= 0 else f"已核余款差 {-left} U"
    if again['settlement_room'] is None:
        room += '，原币余力待核'
    elif Decimal(again['settlement_room']) < 0:
        room += f"，已核 {stress['settlement_currency']} 不足"
    repeat = (f"压力变动约 {Decimal(again['covered_change_usd']):+.2f} 美元，"
              if again['covered_change_usd'] is not None else '')
    return f"{effect}。单算这组，若按同价再投同额，{repeat}{room}。"


def _research_exit_basis(trial, legacy='假设退出交易费相同'):
    # Preserve the rendering of already frozen research. This comparison
    # repeats a fee amount, unlike the rate applied to a full basket exit.
    return '假设卖出交易费与买入时同额' if trial.get('exit_assumption') == 'REPEAT_ENTRY' else legacy


def _partial_comparison_text(group, pct):
    case = next(c for c in group['cases'] if c['pct'] == pct)
    kind = group['recovery'].get('partial_comparison_kind', 'retain_unvalued')
    trial = case['research_only'][kind]
    if kind == 'positive_subset':
        unit = group['currency']
        rest = case['research_only']['retain_unvalued']
        effects = trial['after_same_exit_fee']
        weight = sum(Decimal(group['weights'][a]) for a in trial['assets'])
        names = '、'.join(trial['assets'])
        other = '、'.join(a for a in rest['assets'] if a not in trial['assets'])

        def change(value):
            n = Decimal(value)
            return f"{n:+.2g}" if 0 < abs(n) < Decimal('0.01') else f"{n:+.2f}"

        return (f"仅作研究，不占款。按 {case['amount']} {unit} 档原数量，只买 {names} "
                f"约用 {Decimal(trial['amount']):.2f}，含买入费约 {Decimal(trial['entry_fee']):.3g}，"
                f"留 {Decimal(trial['cash_held']):.2f} {unit}。新增投入会集中在原占 {amount_text(weight)}% 的成分。"
                f"{_research_exit_basis(trial, '假设退出费相同')}，基准／压力净差约 {change(effects['BASE'])}／{change(effects['ADVERSE'])} {unit}。"
                f"若也纳入 {other}，基准净差约 {change(rest['after_same_exit_fee']['BASE'])} {unit}。"
                "现有依据不足以确认明显折价，保留原配比。"
                + _subset_stress_text(trial, case['research_only'].get('unvalued_stress')))
    legs = '、'.join(f"{a} {Decimal(v):.2f}" for a, v in trial['principal_by_asset'].items())
    total = f"（共 {Decimal(trial['principal']):.2f}）" if len(trial['assets']) > 1 else ''
    marks = '参考价' if case['price_basis'] != 'OFFER' or trial['status'] == 'REFERENCE' else ''
    omitted = '、'.join(f"{a} {Decimal(v):.2f}" for a, v in case['attribution']['principal'].items()
                       if a not in trial['assets'])
    capital_label = '已估部分本金'
    if trial.get('after_same_exit_fee'):
        effects = trial['after_same_exit_fee']
        cost = Decimal(trial['amount']) - Decimal(trial['principal'])
        remaining = f"入场成本约 {cost:.2f}，余 {Decimal(trial['cash_held']):.2f}"
        if (case.get('charges') or {}).get('received_fees'):
            capital_label = '已估部分扣费后净敞口'
            remaining = (f"预计支出 {Decimal(trial['amount']):.2f}，余 {Decimal(trial['cash_held']):.2f}。"
                         f"买入资产中扣费折合约 {cost:.2f}")
        basis = _research_exit_basis(trial)
    else:
        effects = trial['gross_before_costs']
        remaining = (f"若按整组估费 {Decimal(trial['whole_entry_reserve']):.2f}，余约 "
                     f"{Decimal(trial['retained_before_exit']):.2f}，局部费用待核")
        basis = '扣费前'
    excluded = f"，未计入 {omitted}" if omitted else ''
    return (f"仅作{marks}对照，按 {case['amount']} {group['currency']} 档原数量，{capital_label}为 {legs}{total}{excluded}。"
            f"{remaining}。{basis}，基础／压力情景约 {Decimal(effects['BASE']):+.2f}／"
            f"{Decimal(effects['ADVERSE']):+.2f} {group['currency']}。"
            + _subset_stress_text(trial, case['research_only'].get('unvalued_stress')))


def entry_text(group):
    review = group['recovery']
    if not review.get('edge_pct'):
        return ''
    unit = group['currency']
    row = next(c for c in group['cases'] if c['pct'] == group['planned_pct'])
    when = utc(group['reserve_until']).astimezone(ZoneInfo('Asia/Tokyo')).strftime('%m/%d %H:%M JST')
    stage = '追加' if group.get('increment_review') else '首批'
    words = [f"按原配比，{stage}估算扣买卖费后相对投入多 {Decimal(review['edge_pct']):.2f}%，"
             f"本批建议最迟有效至 {when}，到期重新评估。"]
    high = review.get('above_ideal') or {}
    if high:
        costs = '、'.join(f"{a} 约 {Decimal(p['overpay_on_net']):.3f} {p['currency']}" for a, p in high.items()
                         if p.get('overpay_on_net') is not None)
        if costs:
            words.append('按净得数量，高于研究理想价多付 ' + costs + '，已计入成本。' + review['basket_tradeoff'])
    avg, missing = [], []
    for asset, cost in row.get('hypothetical_cost', {}).items():
        trade = f"{asset} 本批 {Decimal(cost['batch_unit_cost_usd']):.6g}"
        if 'old_average_usd' in cost:
            trade += f"，持仓 {Decimal(cost['old_average_usd']):.6g} → {Decimal(cost['new_average_usd']):.6g}"
        if cost.get('gap'):
            missing.append(asset)
        avg.append(trade)
    if avg:
        words.append('假设本批成交，单位成本按美元计，' + '，'.join(avg) + '。')
    if missing:
        words.append('、'.join(missing) + ' 的合并成本待核。')
    inc = group.get('increment_review') or {}
    match = inc.get('matched_execution')
    if match and match.get('rolling_days'):
        words.append(f"两批起算时点不同。把上批净数量统一放到本次 {match['rolling_days']} 天期末，"
                     f"按原成本和现成本估算的扣费回报分别为 {Decimal(match['previous_edge_pct']):.2f}% "
                     f"和 {Decimal(match['current_edge_pct']):.2f}%。")
    elif inc.get('revaluation'):
        words.append(('两批估值期限无法直接比较。' if inc.get('period_status') in ('CHANGED', 'UNKNOWN')
                      else '估值依据已变。') + inc['revaluation'])
    elif inc.get('prior_edge_pct') is not None:
        words.append(f"上批同口径为 {Decimal(inc['prior_edge_pct']):.2f}%。")
    if match:
        words.append(f"按上批净得数量复算，本次入场少用约 {Decimal(match['saving']):.4g} U。")
    larger = review.get('scale_up') or {}
    if larger.get('amount') and larger.get('reason'):
        words.append(f"放弃更大一档 {larger['amount']} {unit}，" + larger['reason'])
    return ''.join(line if line.endswith(('。', '！', '？')) else line + '。' for line in words)


def _entry_boundary(group):
    """Show the conditional residual only when it explains a real ranking gap."""
    if (group.get('decision') != 'UNRESOLVED' or group['recovery'].get('conditional')
            or group['recovery'].get('missing_exit') or (group.get('exception') or {}).get('issue') != 'VALUE'):
        return ''
    trial = (group.get('entry_test') or {}).get('quoted_exit')
    if not trial:
        return ''
    required = trial['required_net_exit']
    scenarios = {'BASE': '基准', 'ADVERSE': '压力', 'HOLDING_RISK': '风险延续'}
    target = '、'.join(trial['assets']) + (' 合计' if len(trial['assets']) > 1 else '')
    values = []
    for name, label in scenarios.items():
        if name in required:
            needed = Decimal(required[name])
            values.append(f'{label}约 {needed:.5g}' if needed > 0 else label + '情景下其余标的已覆盖支出')
    condition = '假设原币足额到账，' if trial['funding_conditions'] else ''
    period = f"{trial['horizon_days']} 天后" if trial['horizon_days'] else '期末'
    if change := (trial.get('loss_test') or {}).get('changes'):
        chart = '、'.join(trial['assets'])
        flat, bad = change['BASE'], change['ADVERSE']
        return (f"{condition}按原配比 {trial['amount']} {trial['currency']} 档和同档买卖费率，"
                f"假设{period} {chart} 按原价退出，较留存现金基础净差 {Decimal(flat['if_flat']):+.2f}、"
                f"压力 {Decimal(bad['if_flat']):+.2f} {trial['currency']}。"
                f"若压力下这部分无法收回，净差为 {Decimal(bad['if_lost']):+.2f} {trial['currency']}。试算不占款。")
    return (f"{condition}按原配比 {trial['amount']} {trial['currency']} 档和当前费率测算，"
            f"{period}整组打平所需的 {target} 净回款（{trial['currency']}）为"
            + '、'.join(values) + '。仅作测算，不占款。')


def required_details(plan):
    if plan.get('decision_version') != 3:
        return []
    clauses = []
    for group in plan['groups'].values():
        if not group.get('recovery'):
            continue
        review = group['recovery']
        if (review.get('edge_pct') or review.get('conditional') or review.get('missing_exit') or _entry_boundary(group)
                or (review.get('risk_tradeoff') or {}).get('cash_comparison')
                or (review.get('risk_tradeoff') or {}).get('fee_reference')
                or (group.get('research_only') or {}).get('rule_review') == 'RECONSIDER'
                or 'IMPAIRED' in review.get('constraints', ()) or 'RANGE_CROSSES_COST' in review.get('constraints', ())):
            detail = scenario_text(group, decision_only=True)
            if detail:
                clauses.append(detail)
    return clauses


def scenario_text(group, *, decision_only=False):
    if group.get('recovery'):
        lines = []
        if group['recovery'].get('risk_tradeoff'):
            from .trading_quality import risk_text
            # A standalone historical outcome always needs its own figures.
            # The decision copy can bind a complete pair already in the reason.
            lines.append(risk_text(group['recovery']['risk_tradeoff'],
                                   explanation=_basket_explanation(group) if decision_only else ''))
        if reason := ((group.get('exception') or {}).get('loss_reason') or
                      (group['recovery'].get('risk_tradeoff') or {}).get('loss_reason')):
            lines.append(reason)
        if group.get('review_existing'):
            lines.append('持有依据受损，暂停整组新增，单独复评 ' + '、'.join(group['review_existing']) + ' 存量。')
        if group.get('reserve_until'):
            lines.append(entry_text(group))
        conditional = group['recovery'].get('conditional')
        if conditional and conditional.get('quoted_first'):
            from .trading_quality import _lot_text
            lines.append(_lot_text(group['entry_test']['quoted_exit']['cash_comparison'], conditional['size_reason']))
        elif conditional and (reference := conditional.get('reference')):
            lines.append(f"按历史买费 {reference['paid_fee']} {group['currency']} 并假设卖费相同、正常返还，"
                         f"{reference['asset']} 单独承压时较留存多 {Decimal(reference['alone']):.2f}，"
                         f"与 {reference['other']} 共同承压时少 {abs(Decimal(reference['joint'])):.2f}。"
                         + conditional['size_reason'])
        elif conditional:
            gap = '和'.join(k for k, v in [('敞口', conditional.get('exposure_gaps')),
                                        ('未决风险估值', conditional.get('risk_value_gaps')),
                                        ('执行依据', conditional.get('execution_gaps'))] if v) or '压力测算'
            if group.get('sizing_basis') == 'CONDITIONAL':
                gap = '可调配资金、理财可赎额度和到账时间'
            limits = '、'.join(f"{a} 买价不高于 {p['ceiling']} {p['currency']}"
                               for a, p in conditional.get('price_gaps', {}).items() if p.get('kind') != 'IDEAL')
            price = '且' + limits if limits else ''
            lines.append(f"若补齐{gap}{price}，优先复核 {conditional['amount']} {group['currency']}，暂不占款。")
        sizing = group['recovery'].get('sizing')
        if sizing:
            joint = sizing['combined_change_usd']
            next_row = sizing['next']
            adverse = ('存量和本批共同下跌的影响待核' if joint is None
                       else f"压力情景下，存量与本批合计变动 {Decimal(joint):+.2f} USD")
            if next_row.get('loss_room_usd') is not None:
                adverse += (f"，其中本批 {Decimal(sizing['added_change_usd']):+.2f} USD，"
                            f"再投后合计 {Decimal(next_row['combined_change_usd']):+.2f} USD，"
                            f"距可承受损失下限余 {Decimal(next_row['loss_room_usd']):+.2f} USD")
            prefix = '待核资金如期可用时，' if group.get('sizing_basis') == 'CONDITIONAL' else ''
            lines.append(f"{adverse}。{prefix}仅算本组，扣除定投预留，若再投 {next_row['amount']} {group['currency']}，"
                         f"两币合计尚余 {Decimal(next_row['remaining']):.2f} U。")
        comparison = group['recovery'].get('comparison')
        if comparison and comparison.get('report_tradeoff'):
            lines.append('与' + ('暂留资金' if comparison['alternative_amount'] == '0' else
                         f"另投 {comparison['alternative_amount']} {group['currency']}") + '相比，' + comparison['tradeoff'])
            diff = comparison.get('net_advantage_by_case') or {}
            support = 'HOLDING_RISK' if diff.get('HOLDING_RISK', diff.get('BASE')) != diff.get('BASE') else 'BASE'
            if support in diff and 'ADVERSE' in diff:
                label = '风险持续' if support == 'HOLDING_RISK' else '基准'
                lines.append(f"同预算下，{label}和压力情景中首选相对备选的净差额分别为 "
                             f"{Decimal(diff[support]):+.2f}、{Decimal(diff['ADVERSE']):+.2f} {group['currency']}，留存按本金计。")
        if 'RANGE_CROSSES_COST' in group['recovery'].get('constraints', ()):
            measured = next(c for c in group['cases'] if c.get('range_assessment', {}).get('status') == 'CROSSES_COST'
                            and not any(p['kind'] != 'IDEAL' for p in c.get('price_gaps', {}).values()))
            band = measured['range_assessment']
            fees = '扣买卖费后' if band['after_exit'] else '暂未计退出费'
            lines.append(f"按 {measured['amount']} {group['currency']} 档试算，{fees}相对本金约 "
                         f"{Decimal(band['low']):+.3g} 至 {Decimal(band['high']):+.3g} {group['currency']}，"
                         f"{'、'.join(band['assets'])} 缺少可信中枢，尚难区分买入与等待。")
        boundary = _entry_boundary(group)
        if boundary:
            lines.append(boundary)
        hurdle = group['recovery'].get('missing_exit')
        if hurdle:
            scenario = '风险持续' if hurdle['case'] == 'HOLDING_RISK' else '基准'
            units = '、'.join(hurdle['assets']) + (' 每单位' if hurdle.get('asset') else ' 合计')
            required = Decimal(hurdle.get('required_net_per_unit', hurdle['required_net_exit']))
            condition = (f"{units}退出净值约需 {required:.5g} {hurdle['currency']}" if required > 0
                         else "已估部分的退出净值就可覆盖整组支出")
            pair = hurdle.get('relative_exit', {})
            if pair.get('required_ratio'):
                condition += (f"。按相同费率与汇率折算，期末比价约需 "
                              f"{Decimal(pair['required_ratio']):.6g} {pair['unit']}")
            lines.append(f"原配比 {hurdle['amount']} {hurdle['currency']} 档，按已估部分的{scenario}情景，"
                         f"整组打平时{condition}。这只是打平条件，未给缺项定价。")
        paired = group['recovery'].get('paired_net_exits')
        if paired:
            decision = {'CROSSES_COST': '跨过打平线，暂不能判断折价是否足够',
                        'ABOVE_COST': '可覆盖成本，仍要核独立价值和整组下行',
                        'BELOW_COST': '最有利一组也未超过成本'}[paired['status']]
            lines.append(f"按同情景的 {paired['unit']} 比价和对应基准币价值配对，"
                         f"扣费后整组净变化为 {paired['low']} 至 {paired['high']} {paired['currency']}，{decision}。")
        study = group.get('research_only')
        if decision_only:
            if study and study.get('rule_review') == 'RECONSIDER':
                lines.append('原配比值得复评，未据此改变资金安排。' + study['tradeoff'])
            return ' '.join(lines)
        if study:
            trial, unit = study['candidate'], group['currency']
            rule = {'KEEP': '建议保留原配比', 'RECONSIDER': '值得重新讨论配比', 'UNRESOLVED': '改配依据待核'}
            spend = trial.get('debit_by_asset', trial['principal_by_asset'])
            parts = '、'.join(f'{a} {Decimal(v):.2f}' for a, v in spend.items())
            costs = trial.get('after_same_exit_fee', {})
            amounts = (f"含入场成本约 {Decimal(trial['amount']):.2f}，保留 {Decimal(trial['cash_held']):.2f} {unit}"
                       if 'amount' in trial else f"本金合计 {Decimal(trial['principal']):.2f} {unit}，实际费用待核")
            if trial['status'] == 'REFERENCE':
                amounts += '，仅用参考价'
            effect = (f"。{_research_exit_basis(trial)}，基础和压力情景约 {Decimal(costs['BASE']):+.2f} / "
                      f"{Decimal(costs['ADVERSE']):+.2f} {unit}" if {'BASE', 'ADVERSE'} <= costs.keys() else '')
            gross = trial.get('gross_before_costs', {})
            if not effect and {'BASE', 'ADVERSE'} <= gross.keys():
                effect = (f"。扣费前基础和压力情景约 {Decimal(gross['BASE']):+.2f} / "
                          f"{Decimal(gross['ADVERSE']):+.2f} {unit}")
            lines.append(f"仅作研究，按 {study['comparison_budget']} {unit} 试算 {parts}，{amounts}{effect}。"
                         + _subset_stress_text(trial) + rule[study['rule_review']] + '。' + study['tradeoff'])
        elif group['recovery'].get('partial_comparison_pct'):
            if group['recovery'].get('benchmark_pct'):
                small = min(Decimal(c['amount']) for c in group['cases'])
                lines.append(f"{small:.2f} {group['currency']} 低于整组最低交易额，按原配比最小可行档复核。"
                             + ('' if group['recovery'].get('partial_comparison_kind') else '局部试算不占款，保留原配比。'))
            lines.append(_partial_comparison_text(group, group['recovery']['partial_comparison_pct']))
        return ' '.join(lines)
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


def _basket_explanation(row):
    """Join only this basket's own complete passages, in decision order."""
    from .trading_report import exact_passage
    explanation = row['gap'] if row['decision'] == 'UNRESOLVED' else row['reason']
    parts = [explanation]
    if row.get('exception'):
        parts.append(row['exception']['flip'])
    economics = row.get('economics') or {}
    if economics.get('direction_basis') and economics['direction'] not in ('UNKNOWN', 'UNRESOLVED'):
        parts[:0] = [row['reason'], economics['tradeoff']]
    trigger = row['reconsider_when']
    # A reason may also be the first sentence(s) of the full trade-off.
    # Keep the larger passage intact, including the opposing argument.
    parts = list(dict.fromkeys(parts))
    if any(trigger.startswith(p) and exact_passage(trigger, p) for p in parts):
        parts.append(trigger)
    parts = list(dict.fromkeys(parts))
    text = ' '.join(p for p in parts if not any(
        len(other)>len(p) and exact_passage(other,p) for other in parts))
    return text


def summary(choice):
    plan = choice['topup']
    group_actions = actions(plan)
    lines = []
    action, totals = aggregate(plan['groups'])
    pending = [group_actions[k]['label'] for k in totals['pending_groups']
               if k not in totals['conditional_amounts']]
    if action == 'UNRESOLVED':
        lines.append('本轮尚不能确定额外补仓金额。' if pending else '有条件首选尚未占款。')
    elif action == 'WAIT':
        lines.append('本轮不额外补仓。' if any(row.get('direction_basis') for row in group_actions.values())
                     else '各组均建议等待，本轮不额外补仓。')
    else:
        lines.append('本轮已确定的额外补仓合计 ' + totals['confirmed_amount'] + ' U。'
                     + ('、'.join(pending) + '的金额尚未确定，未计入合计。' if pending else ''))
    from .trading_report import exact_passage
    for key, row in plan['groups'].items():
        explanation = _basket_explanation(row)
        trigger = row['reconsider_when']
        detail = scenario_text(row, decision_only=True)
        paragraph = action_text(group_actions[key]) + '。'
        if detail.startswith(explanation + ' '):
            paragraph += detail
        else:
            paragraph += explanation
            if detail and not exact_passage(explanation,detail):
                paragraph += ' ' + detail
        # A group may already explain exactly what evidence would change its
        # assessment. A substring, another group's text or a trial cannot
        # substitute for this group's full condition.
        if not (exact_passage(explanation, trigger) and exact_passage(paragraph, trigger)):
            paragraph += ' ' + trigger
        lines.append(paragraph)
    groups = lines
    lines = []
    combined = plan.get('combined') or {}
    if 'room_after_next' in combined and sum(row['decision'] == 'BUY' for row in plan['groups'].values()) > 1:
        lines.append(f"按各组同时再补的情景，两币合计余 {Decimal(combined['room_after_next']):.2f} U。")
        if combined.get('loss_room_usd') is not None:
            lines.append(f"合并存量及未结风险后，两批压力情景尚余 {Decimal(combined['loss_room_usd']):.2f} USD 风险余力。")
    lines.extend(required_clauses(plan))
    lines.append(plan['retention_reason'])
    return '\n\n'.join([*groups, ' '.join(line for line in lines if line)])
