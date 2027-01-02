"""Compare policy actions and counterfactuals without reserving any additional cash."""
from decimal import Decimal

from . import trading_decisions as dec
from .codec import Conflict, millis


def monthly_paths(weights, budget, judgement, research=None):
    """Keep the policy amounts and an off-policy constituent mix in separate namespaces."""
    amounts = {Decimal(0), Decimal(budget)}
    if judgement['amount'] is not None:
        amounts.add(Decimal(judgement['amount']))
    amounts.update(Decimal(item['amount']) for item in judgement.get('comparisons', []))
    capital = {dec._amount_text(amount): {a: amount * Decimal(str(w)) / 100 for a, w in weights.items()}
               for amount in sorted(amounts)}
    if research is not None:
        if not isinstance(research, dict) or research.keys() != weights.keys():
            raise ValueError('research_amounts needs exactly the policy assets, including explicit zero amounts')
        legs = {a: dec._decimal(value, 'research allocation') for a, value in research.items()}
        total = sum(legs.values())
        if not 0 < total <= Decimal(budget) or legs == {a: total * Decimal(str(w)) / 100 for a, w in weights.items()}:
            raise ValueError('a research mix must differ from proportional investment and fit the same budget')
        if dec._amount_text(total) not in capital:
            raise ValueError('also compare a proportional contribution of the same total as the research mix')
        capital['research'] = legs
    return {key: {'assets': {a: dec._amount_text(v) for a, v in legs.items()},
                  'cash': dec._amount_text(Decimal(budget) - sum(legs.values()))}
            for key, legs in capital.items()}


def monthly_outcomes(paths, selected, data):
    """Paired, terminal money differences. Common legs cancel, even with different weights."""
    rates = data.get('returns_pct')
    if not isinstance(rates, dict) or rates.keys() != paths[selected]['assets'].keys():
        raise ValueError('use common per-asset total returns, including any assumed flat legs')
    rates = {a: dec._return_percent(r) for a, r in rates.items()}
    cash = dec._return_percent(data.get('cash_pct'))
    basis = dec._text(data.get('cost_basis'), 'specify net returns or costs per path without double counting')
    fees = data.get('costs')
    if fees is None and data.get('net_returns') is True:
        fees = dict.fromkeys(paths, '0')
    elif not isinstance(fees, dict) or fees.keys() != paths.keys() or data.get('net_returns'):
        raise ValueError('use net_returns=true or give costs for each compared amount and research path')
    fees = {k: dec._decimal(fee, 'incremental cost in settlement currency') for k, fee in fees.items()}
    deltas = {}
    for key, path in paths.items():
        if key == selected:
            continue
        legs = {a: Decimal(paths[selected]['assets'][a]) - Decimal(v) for a, v in path['assets'].items()}
        gain = {a: amount * (rates[a] - cash) / 100 for a, amount in legs.items() if amount}
        cost = fees[selected] - fees[key]
        deltas[key] = {'assets_vs_cash': {a: dec._amount_text(v) for a, v in gain.items()},
                       'extra_cost': dec._amount_text(cost), 'net': dec._amount_text(sum(gain.values()) - cost)}
    return {'returns_pct': {a: dec._amount_text(v) for a, v in rates.items()}, 'cash_pct': dec._amount_text(cash),
            'cost_basis': basis, 'net_returns': data.get('net_returns') is True,
            'costs': {k: dec._amount_text(v) for k, v in fees.items()}, 'selected_minus': deltas}


def spot_books(db, basis, at, evidence, assets, unit):
    """Use only original, post-freeze depth receipts cited by this decision."""
    import json
    import re
    from urllib.parse import parse_qs, urlsplit
    from . import trading_entry as entry
    pairs = {a + unit: a for a in assets}
    names = sorted({'trading.public.' + source['digest'].removeprefix('sha256:') for source in evidence
                    if source.get('type') == 'BLOB' and isinstance(source.get('digest'), str)
                    and re.fullmatch(r'(?:sha256:)?[0-9a-f]{64}', source['digest']) and not source.get('sample')})
    latest, ambiguous = {}, set()
    for offset in range(0, len(names), 100):
        chunk = names[offset:offset + 100]
        rows = db.rows('SELECT name,digest FROM node_metadata WHERE name IN ('
                       + ','.join(['%s'] * len(chunk)) + ')', chunk)
        for row in rows:
            meta = db.value(row['digest'])
            if (meta.get('execution_basis') != basis or not meta.get('valid_until')
                    or millis(meta['valid_until']) <= max(millis(at), millis())):
                continue
            receipt = meta.get('direct_book_receipt') or {}
            url = urlsplit(receipt.get('url', ''))
            symbol = parse_qs(url.query).get('symbol')
            if (url.hostname != 'api.binance.com' or url.path != '/api/v3/depth'
                    or not symbol or len(symbol) != 1 or symbol[0] not in pairs):
                continue
            asset = pairs[symbol[0]]
            if not receipt.get('requested_at'):
                continue
            time = millis(receipt['requested_at'])
            if time > latest.get(asset, (-1,))[0]:
                latest[asset] = time, row['name'].removeprefix('trading.public.'), millis(meta['valid_until'])
                ambiguous.discard(asset)
            elif time == latest[asset][0]:
                ambiguous.add(asset)
    books, gaps = {}, {}
    for asset, (_, digest, expires) in latest.items():
        if asset in ambiguous:
            gaps[asset] = 'AMBIGUOUS_BOOK'
            continue
        source = {'type': 'BLOB', 'digest': digest}
        try:
            quote = db.value(digest)['content']
            raw = {'source': source, 'quote': quote, 'asset': asset, 'currency': unit,
                   'price': json.loads(quote)['asks'][0][0]}
            books[asset] = entry.ask(db, raw, {}, asset, at, 0, execution_basis=basis)
            books[asset]['book_until_ms'] = expires
        except (Conflict, ValueError, KeyError, IndexError, TypeError):
            gaps[asset] = 'UNUSABLE_BOOK'
    return books, gaps


def spot_sale(db, run, view, *, asset, quantity, currency, book, preview=False):
    """Compare immediate sale of verified free units against the bid side. No order is placed."""
    from datetime import timedelta
    from . import trading
    from .codec import utc, stamp
    capacity = view.get('sale_capacity', {}).get(asset)
    use_free = preview and quantity == 'FREE'
    amount = None if use_free else dec._decimal(quantity, 'quantity of the exact spot asset')
    if (not capacity or capacity['gaps'] or currency not in capacity['fees']
            or (not use_free and not 0 < amount <= Decimal(capacity['free']))):
        raise Conflict('verify the direct free balance, open sells and same-pair selling fee in work.spot.sale_capacity')
    snapshot = trading.material(db, run)
    if (not snapshot.get('account_snapshot') or view.get('snapshot') != snapshot['account_snapshot']
            or not snapshot.get('market_binding') or not book
            or snapshot.get('latest_books', {}).get('execution/spot/' + asset + currency) != book):
        raise Conflict('use the latest execution depth for this spot asset after binding the account')
    basis = {'market': snapshot['market_binding'], 'run': run['ref']}
    books, gaps = spot_books(db, basis, run['known_at'], [book], [asset], currency)
    if asset in gaps or asset not in books or not books[asset].get('bids'):
        raise Conflict('a reduction needs current same-instrument bids and trading rules')
    observed = books[asset]
    meta = db.metadata('trading.public.' + book['digest'])
    fee = capacity['fees'][currency]
    # The account fee day changes at 08:00 UTC. The frozen book and the
    # available units must both still support the choice at first dispatch.
    day = utc(fee['as_of']).replace(hour=8, minute=0, second=0, microsecond=0)
    fee_end = day + timedelta(days=1) if utc(fee['as_of']) >= day else day
    verified = [utc(capacity[k]) for k in ('as_of', 'orders_at')]
    until = min(utc(meta['valid_until']), min(verified) + timedelta(minutes=15), fee_end)
    if (not millis(max(verified)) <= observed['observed_ms'] <= millis(run['known_at'])
            or max(millis(run['known_at']), millis()) >= millis(until)):
        raise Conflict('verify the sell depth after the free units, within the same account and fee window')
    if use_free:
        # Price only the directly available units. Do not silently resize
        # explicit requests, or reduce a comparison to whatever the bids cover.
        step = Decimal(observed['filters']['LOT_SIZE']['stepSize'])
        if step <= 0:
            raise Conflict('verify the quantity step before comparing available units')
        amount = Decimal(capacity['free']) // step * step
        if amount <= 0:
            raise Conflict('direct free units are below the first trading increment')
    return {'asset': asset, 'quantity': dec._amount_text(amount), 'currency': currency, 'book': book,
            'observed_at': meta['observed_at'], 'valid_until': stamp(until),
            'free': capacity['free'], 'free_at': capacity['as_of'], 'commission': fee,
            **({'unused_free': dec._amount_text(Decimal(capacity['free']) - amount)} if use_free else {}),
            'orders_at': capacity['orders_at'], 'open_count': capacity['order_count'][currency],
            **sell_proceeds(observed, amount, fee, meta['direct_book_receipt'], asset + currency,
                            capacity['order_count'][currency], preview=preview)}


def _released_lot(offer, route, fee):
    """Conditional proceeds and repurchase of the same slice, never a sell quote."""
    from decimal import ROUND_CEILING
    from .trading_entry import quantity_fill
    filters = offer['filters']
    step = Decimal((filters.get('LOT_SIZE') or {}).get('stepSize') or 0)
    held = Decimal(route['wallet_units'])
    ceiling = min(held, Decimal(route.get('planning_ceiling', held)))
    rate = Decimal(fee['taker_pct']) / 100
    if min(step, ceiling) <= 0 or not 0 <= rate < 1:
        return
    units = ceiling // step * step
    bids = [(Decimal(p), Decimal(q)) for p, q in offer['bids']]
    asks = [(Decimal(p), Decimal(q)) for p, q in offer['asks']]
    if not bids or not asks or bids[-1][0] <= 0 or bids[0][0] >= asks[0][0]:
        return
    sold = quantity_fill(filters, bids, units, sell=True)
    if not sold['covered']:
        return
    gross = Decimal(sold['notional'])
    net = gross * (1 - rate)
    show = dec._amount_text
    result = {'units': show(units), 'left_in_wallet': show(held - units),
              'levels': sold['levels_used'], 'best_bid': offer['bids'][0][0], 'worst_bid': sold['worst_bid'],
              'lost_vs_best': show(units * bids[0][0] - gross), 'gross': show(gross),
              'sell_fee': show(gross * rate), 'net_if_released': show(net),
              'exit_at_par_same_fee': show(net / (units * (1 - rate)))}
    # Received-unit commission applies to the replacement purchase. Round
    # up to restore the units, retaining any excess rather than pricing it at zero.
    required = (units / (1 - rate) / step).to_integral_value(rounding=ROUND_CEILING) * step
    replacement = quantity_fill(filters, asks, required)
    if replacement['covered'] and required * (1 - rate) >= units:
        cost = Decimal(replacement['notional'])
        result['replace'] = {'gross_units': show(required), 'levels': replacement['levels_used'],
                             'extra_units': show(required * (1 - rate) - units),
                             'cost': show(cost), 'cash_shortfall': show(cost - net)}
    else:
        result['replace_gap'] = replacement.get('gap') or 'INSUFFICIENT_NET_UNITS'
    return result


def release_depth(db, run, snapshot, view, *, selected=None):
    """Use already bound depth for non-spot exposure, separately from spot_sale.

    Never infer release, a sell limit or executable liquidity. A comparison
    cannot supply funds to an allocation, change the order book or authorize a sale.
    """
    from .binance_ledger import spot_fee_day_start
    account = view.get('snapshot')
    if not account or account != snapshot.get('account_snapshot') or not snapshot.get('market_binding'):
        return {}
    basis = {'market': snapshot['market_binding'], 'run': run['ref']}
    cutoff = millis(run['known_at'])
    fee_day = spot_fee_day_start(run['known_at'])
    requests = {}
    for asset, capacity in view.get('sale_capacity', {}).items():
        position = view.get('holdings', {}).get(asset) or {}
        if (not capacity.get('non_spot') or not capacity.get('orders_at')
                or set(capacity['gaps']) - {'NO_DIRECT_SPOT_BALANCE','NO_FREE_UNITS'}
                or position.get('quantity_basis') != 'VERIFIED_WALLETS' or position.get('newer_component_change')
                or not position.get('as_of') or not position.get('quantity')):
            continue
        for unit, fee in capacity['fees'].items():
            book = snapshot.get('latest_books', {}).get('execution/spot/' + asset + unit)
            if (unit in ('USDC', 'USDT') and book and fee.get('as_of') and fee.get('source') == 'MACOS_KEYCHAIN'):
                requests.setdefault(unit, {})[asset] = book
    result = {}
    for unit, refs in requests.items():
        books, _ = spot_books(db, basis, run['known_at'], refs.values(), refs.keys(), unit)
        for asset, offer in books.items():
            if (offer.get('source') != refs[asset] or not offer.get('bids') or not offer.get('asks')
                    or not offer.get('filters') or offer.get('execution_basis') != basis):
                continue
            capacity = view['sale_capacity'][asset]
            position = view['holdings'][asset]
            fee = capacity['fees'][unit]
            stamp = offer['observed_ms']
            if not fee_day <= millis(fee['as_of']) <= stamp <= cutoff or not offer.get('book_until_ms'):
                continue
            for name, route in capacity['non_spot'].items():
                if (not route.get('requires') or not route.get('as_of') or not route.get('wallet_units')
                        or Decimal(route['wallet_units']) > Decimal(position['quantity'])
                        or (name == 'earn' and route.get('planning_ceiling') is None)):
                    continue
                times = [millis(v) for v in (capacity['orders_at'], position['as_of'], route['as_of'],
                                              route.get('wallet_at', route['as_of']))]
                # Keep the locked wallet, the commission day and the exact
                # depth receipt on their own clocks. Never extend one by
                # attaching it to a more recent decision.
                until = min(min(times) + 900000, offer['book_until_ms'], fee_day + 86400000)
                if max(times) > stamp or until <= max(cutoff, millis()):
                    continue
                lot = _released_lot(offer, route, fee)
                if lot:
                    if selected is not None:
                        lot['holding_comparison'] = release_comparison(asset, unit, lot, fee, selected, run['known_at'])
                    result.setdefault(asset, {}).setdefault(name, {})[unit] = {
                        'basis': 'AFTER_RELEASE_DEPTH_ONLY', 'requires': route['requires'],
                        'observed_ms': stamp, 'valid_until_ms': until, 'book': refs[asset],
                        'taker_pct': fee['taker_pct'], **lot}
    return result


def _supply_hurdle(drivers, comparison, at):
    """Repeat a measured *net* supply change once. No second burn or reward adjustment."""
    obs = (drivers.get('facts') or {}).get('circulating') or {}
    supply = (drivers.get('supply_tests') or {}).get('circulation') or {}
    if (obs.get('unit') != 'BNB' or not obs.get('source') or obs['source'] != supply.get('source')
            or supply.get('basis') != 'CMC_CIRCULATING_ESTIMATE'
            or not obs.get('observed_at') or not supply.get('end') or not supply.get('known_at')
            or obs.get('known_at') != supply['known_at'] or 'rebuy_fall_pct' not in comparison
            or obs.get('value') is None or supply.get('end_bnb') is None or not isinstance(supply.get('days'), dict)):
        return
    if not millis(obs['observed_at']) == millis(supply['end']) <= millis(supply['known_at']) <= millis(at):
        return
    units, fall = Decimal(obs['value']), Decimal(comparison['rebuy_fall_pct']) / 100
    if not units.is_finite() or units <= 0 or units != Decimal(supply['end_bnb']) or not 0 <= fall < 1:
        return
    results = {}
    for span, row in supply['days'].items():
        if not isinstance(row, dict) or row.get('net_change_bnb') is None or not row.get('start_bnb'):
            continue
        delta = Decimal(row['net_change_bnb'])
        if not delta.is_finite() or units + delta <= 0 or Decimal(row['start_bnb']) + delta != units:
            continue
        results[span] = {
            'price_at_flat_demand_pct': dec._amount_text(-100 * delta / (units + delta)),
            'demand_at_rebuy_pct': dec._amount_text(100 * ((1 - fall) * (units + delta) / units - 1))}
    if results:
        return {'basis': 'REPEAT_NET_SUPPLY_ONCE', 'through': supply['end'], 'days': results}


def release_comparison(asset, unit, lot, fee, selected, at):
    '''Compare the *same* conditional slice before release costs, never the whole wallet.'''
    sale = {'asset': asset, 'currency': unit, 'quantity': lot['units'],
            'net': lot['net_if_released'], 'commission': fee}
    result = retention_alternative(sale, selected, at)
    replacement = lot.get('replace')
    if replacement and Decimal(replacement['cost']) > 0:
        # Scale the cost of the same ask quantities (including step rounding)
        # to today's conditional proceeds. This is not a future order price.
        result['rebuy_fall_pct'] = dec._amount_text(
            Decimal(replacement['cash_shortfall']) * 100 / Decimal(replacement['cost']))
    values = result.get('hold_minus_sale') or {}
    if all(values.get(k, {}).get('selected') is not None for k in ('base', 'adverse')):
        gains = [Decimal(v) for sides in values.values() for v in sides.values()]
        if max(gains) < 0:
            # Even the best supplied scenario loses to cash before the cost
            # or lost benefit of releasing the position is taken into account.
            result.update(order='CASH_AHEAD', release_cost_to_tie=dec._amount_text(-max(gains)))
        elif min(gains) > 0:
            result['order'] = 'HOLD_AHEAD'
        else:
            result['order'] = 'MIXED_OR_TIED'
    elif 'rebuy_fall_pct' in result:
        result['order'] = 'REBUY_ONLY'
        # The same decision's frozen evidence can still test an unpriced
        # position. Reprice at the actual conditional release size.
        terms = [(k, item['value_drivers']) for k, item in selected.items() if k.startswith('valuation/')
                 and item.get('assets') == [asset] and item.get('value_drivers')]
        if len(terms) == 1:
            from .trading_valuation import funding_hurdle
            key, drivers = terms[0]
            if asset == 'BNB':
                hurdle = _supply_hurdle(drivers, result, at)
            else:
                hurdle = funding_hurdle(asset, drivers, Decimal(result['break_even_exit']), unit, at=at)
            if hurdle:
                result.update(sensitivity=hurdle, sensitivity_source=key)
    return result


def retention_alternative(sale, selected, at):
    """Value retaining exactly the offered units against parking today's net proceeds."""
    from .trading_entry import expired_value
    asset, unit = sale['asset'], sale['currency']
    amount = Decimal(sale['quantity'])
    net_now = Decimal(sale['net'])
    net_units = amount * (1 - Decimal(sale['commission']['taker_pct']) / 100)
    if net_units <= 0 or net_now <= 0:
        raise Conflict('compare the same positive net units and verified proceeds')
    show = dec._amount_text
    # This threshold uses only the same units, flat proceeds and the same
    # fee. No estimate or currency conversion enters it.
    compare = {'currency': unit, 'basis': 'FLAT_CASH_SAME_EXIT_FEE_BEFORE_FUTURE_SLIPPAGE',
               'break_even_exit': show(net_now / net_units)}
    terms = [(source, v['holding_estimate']) for source, v in selected.items()
             if source.startswith('valuation/') and (v.get('holding_estimate') or {}).get('asset') == asset
             and not expired_value(v['holding_estimate'], at)]
    # A related instrument or an accounting mark cannot establish holding value.
    if len(terms) != 1:
        return {**compare, 'gap': 'NO_UNIQUE_CURRENT_ESTIMATE'}
    source, estimate = terms[0]
    if estimate.get('currency') != unit:
        return {**compare, 'source': source, 'gap': 'UNVERIFIED_EXIT_CONVERSION'}
    compare['source'] = source
    compare.update({k: estimate[k] for k in ('checkpoint', 'horizon_days', 'horizon', 'base_method', 'risk_method')
                    if k in estimate})
    scenarios = {}
    for name in ('base', 'adverse', 'delayed', 'risk_value'):
        if estimate.get(name) is None:
            continue
        prices = {'selected': estimate[name], **estimate.get('ranges', {}).get(name, {})}
        scenarios[name] = {side: show(Decimal(price) * net_units - net_now) for side, price in prices.items()}
    if not scenarios:
        return {**compare, 'gap': 'NO_SUPPORTED_HOLDING_CASE'}
    return {**compare, 'hold_minus_sale': scenarios}


def sell_proceeds(observed, amount, fee, receipt, pair, open_count, *, limit=None, preview=False):
    from . import trading_entry as entry
    if not observed.get('bids'):
        raise Conflict('no bids to price the sale')
    bids = [(Decimal(p), Decimal(q)) for p, q in observed['bids']]
    if bids[-1][0] <= 0 or bids[0][0] >= Decimal(observed['asks'][0][0]):
        raise Conflict('use a positive uncrossed bid and ask book')
    fill = entry.quantity_fill(observed['filters'], bids, amount, sell=True)
    if not fill['covered']:
        # Keep the verified bounds for a preview only. There is no executable
        # price or net cash. Adoption and dispatch still require full coverage.
        if preview and limit is None and 'execution_gap' in fill:
            return {'execution_gap': fill['execution_gap']}
        raise Conflict(fill['gap'])
    worst = Decimal(fill['worst_bid'])
    gross = Decimal(fill['notional'])
    rate = Decimal(fee['taker_pct']) / 100
    show = dec._amount_text
    depth = {'best_bid': observed['bids'][0][0], 'levels_used': fill['levels_used'],
             'gross': show(gross), 'fee': show(gross * rate),
             'slippage': show(bids[0][0] * amount - gross), 'net': show(gross * (1-rate))}
    try:
        expires = entry.verify_sale_prices(receipt, pair, observed['filters'], open_count,
                                           worst if limit is None else limit, worst, bids[0][0])
    except entry.StaleSellAverage as exc:
        if not preview or limit is not None:
            raise
        # No verified limit, minimum proceeds or action from this preview.
        return {'depth_only': depth, 'execution_gap': exc.gap}
    return {**depth, 'limit_price': fill['worst_bid'], 'net_at_limit': show(worst * amount * (1-rate)),
            **({'dispatch_before_ms': expires} if limit is not None else {})}


def dispatch_sales(portfolio):
    """Refresh the bid side at first dispatch. Never alter the adopted limit or amount."""
    import json
    from . import binance_prices, trading_entry as entry
    spot = (portfolio or {}).get('payload', {}).get('spot_discipline') or {}
    if spot.get('decision') != 'REDUCE':
        return None
    checked = {}
    for asset, qty in spot['reductions'].items():
        sale = spot['effects'][asset]['sale']
        unit = sale['currency']
        amount, limit = Decimal(qty), Decimal(sale['limit_price'])
        try:
            content, receipt = binance_prices.spot_book(asset + unit, sell=True)
            live = entry.spot_depth(json.loads(content), receipt, asset, unit)
            if millis(receipt['requested_at']) < millis(sale['observed_at']):
                raise Conflict('the dispatch quote predates the adopted comparison')
            estimate = sell_proceeds(live, amount, sale['commission'], receipt, asset + unit,
                                     sale['open_count'], limit=limit)
            valid = entry.quantity_fill(live['filters'], [(limit, amount)], amount, sell=True)
        except binance_prices.ERRORS as exc:
            raise Conflict('recheck the original sale comparison before sending. No verified bids for ' + asset) from exc
        if (not valid['covered'] or Decimal(estimate['limit_price']) < limit
                or Decimal(estimate['net_at_limit']) < Decimal(sale['minimum_net'])):
            raise Conflict('reassess the quantity, limit and minimum proceeds for ' + asset + ' before delivery')
        checked[asset] = {'receipt': receipt, 'content': content, 'estimate': estimate}
    now = millis()
    expires = min(millis(portfolio['valid_until']),
                  *(q['estimate']['dispatch_before_ms'] for q in checked.values()))
    if now >= expires or any(millis(q['receipt']['received_at']) > now for q in checked.values()):
        raise Conflict('review expired account or sale terms before dispatch')
    return {'decision': dec.binding(portfolio), 'sales': checked, 'dispatch_before_ms': expires}


def _monthly_spot_path(path, budget, unit, books, fees, funds, gaps):
    from . import trading_entry as entry
    legs, unavailable = {}, {}
    for asset, target in path['assets'].items():
        amount = Decimal(target)
        if not amount:
            continue
        if asset in gaps:
            unavailable[asset] = gaps[asset]
            continue
        fill = entry.order_fill(books[asset], amount, 100, funds, unit)
        if not fill['covered']:
            unavailable[asset] = fill['gap']
            continue
        # Same-unit direct spot. Commission reduces the quantity, never the cash a second time.
        model = {**fees, 'legs': {asset: fees['legs'][asset]}}
        charges = entry.size_cost(model, amount, {asset: 100}, funds)
        priced = entry.quoted_charges(charges, model, {asset: fill}, amount)
        legs[asset] = {'spent': fill['notional'], 'quantity': fill['quantity'], 'vwap': fill['vwap'],
                       'entry_fee': priced['fees_by_asset'][asset],
                       'net_quantity': priced['received_fees'][asset]['net_quantity']}
    if unavailable:
        return {'legs': legs, 'gaps': unavailable}
    spent = sum((Decimal(leg['spent']) for leg in legs.values()), Decimal(0))
    return {'spent': dec._amount_text(spent), 'retained': dec._amount_text(budget - spent), 'legs': legs}


def _monthly_spot_delta(full, other, changed, terminal, rates, estimates):
    """Cancel common orders before evaluating missing books, prices or terminal values."""
    from .trading_entry import cash_holding_period
    gaps = {a: reason for path in (full, other) for a, reason in path.get('gaps', {}).items() if a in changed}
    if gaps:
        return {'gaps': gaps}

    def delta(asset, key):
        return (Decimal(full['legs'].get(asset, {}).get(key, '0'))
                - Decimal(other['legs'].get(asset, {}).get(key, '0')))

    units = {a: q for a in sorted(changed) if (q := delta(a, 'net_quantity'))}
    covered = sorted(units.keys() & terminal.keys())
    debit = sum((delta(a, 'spent') for a in sorted(changed)), Decimal(0))
    result = {'extra_spent': dec._amount_text(debit), 'net_quantity': {a: dec._amount_text(q) for a, q in units.items()}}
    if covered:
        try:
            horizon, days = cash_holding_period([estimates[a] for a in covered], {}, recovery=True)
        except Conflict:
            horizon, days = None, None
        if horizon:
            result.update(horizon=horizon, horizon_days=days)
        else:
            result['valuation_gap'] = 'NO_COMMON_HORIZON'
            covered = []
    missing = result['unvalued'] = sorted(units.keys() - set(covered))
    # Net proceeds of the still unvalued difference needed to match retaining cash at par.
    paid = sum(delta(a, 'spent') for a in covered)
    proceeds = {k: sum(units[a] * terminal[a][k] * (1 - rates[a] / 100) for a in covered)
                for k in ('base', 'adverse')}
    if covered:
        result['covered_net'] = {k: dec._amount_text(v - paid) for k, v in proceeds.items()}
    if missing:
        result['unvalued_proceeds_to_match'] = {k: dec._amount_text(debit - v) for k, v in proceeds.items()}
    return result


def _monthly_spot_summary(base, unit, differences):
    """Describe the computed order differences without relying on restated amounts in the evidence gap."""
    lines = []
    for key, change in differences.items():
        net = change.get('covered_net')
        if not net:
            continue
        other = '研究配比' if key == 'research' else f'{key} {unit}'
        missing = change['unvalued']
        scope = '仅计可估成分，' if missing else ''
        line = (f"足额 {base} {unit} 相对 {other}，{scope}基础净差约 {Decimal(net['base']):+.2f} {unit}，"
                f"压力净差约 {Decimal(net['adverse']):+.2f} {unit}。")
        if missing:
            match = change['unvalued_proceeds_to_match']
            line += (f"两种情景下，{'、'.join(missing)} 的净回款差分别达到 "
                     f"{Decimal(match['base']):+.2f} 和 {Decimal(match['adverse']):+.2f} {unit} 时打平。")
        lines.append(line)
    if lines:
        return '按当前卖盘试算买入，退出沿用同档吃单费率，留存按面额计。' + ''.join(lines)


def _cash_sensitivity(amount, change, rates):
    """For a real lot versus zero, reconcile the omitted sleeve at two possible exits."""
    missing = change.get('unvalued')
    hurdles = change.get('unvalued_proceeds_to_match')
    net = change.get('covered_net')
    if not missing or not net or not hurdles or amount.get('gaps'):
        return
    proceeds = Decimal(0)
    for asset in missing:
        leg = amount.get('legs', {}).get(asset)
        if (not leg or change['net_quantity'].get(asset) != leg['net_quantity']
                or asset not in rates or not 0 <= rates[asset] < 100):
            return
        proceeds += Decimal(leg['net_quantity']) * Decimal(leg['vwap']) * (1 - rates[asset] / 100)
    spent = sum(Decimal(amount['legs'][a]['spent']) for a in missing)
    if any(abs(spent - Decimal(net[k]) - Decimal(v)) > Decimal('0.00000001') for k, v in hurdles.items()):
        return
    return {k: {'if_flat': dec._amount_text(proceeds - Decimal(v)), 'if_lost': dec._amount_text(-Decimal(v))}
            for k, v in hurdles.items()}


def _spot_preference(unit, chosen, runner, higher, lower, change):
    """Use exactly the compared paths. Price a partial alternative on its own depth."""
    if not change.get('covered_net'):
        return
    amount = '留存现金' if lower == '0' else f'{lower} {unit} 档'
    prefix = f'首选 {chosen}、备选 {runner} {unit}。按当前卖盘和同档买卖费率，{higher} {unit} 档相对{amount}，'
    test = change.get('loss_test')
    if test:
        names = '、'.join(change['unvalued'])
        base, adverse = test['base'], test['adverse']
        return (prefix + f"假设 {names} 按原价退出，基础净差 {Decimal(base['if_flat']):+.2f}、"
                f"压力净差 {Decimal(adverse['if_flat']):+.2f} {unit}。"
                f"若压力情景下这部分完全无法收回，净差为 {Decimal(adverse['if_lost']):+.2f} {unit}。")
    net = change['covered_net']
    if missing := change.get('unvalued'):
        hurdle = change['unvalued_proceeds_to_match']
        return (prefix + f"可估成分基础净差 {Decimal(net['base']):+.2f}、压力净差 {Decimal(net['adverse']):+.2f} {unit}。"
                f"{'、'.join(missing)} 净回款差分别为 {Decimal(hurdle['base']):+.2f}、"
                f"{Decimal(hurdle['adverse']):+.2f} {unit} 时打平。")
    return prefix + f"基础净差 {Decimal(net['base']):+.2f}、压力净差 {Decimal(net['adverse']):+.2f} {unit}。"


def monthly_spot(db, run, market, policy, inputs, paths, evidence, *, chosen=None, runner=None, preview=False):
    """Reference at current direct spot quotes. No forecast of the plan-date execution price."""
    from . import trading_entry as entry
    from .binance_ledger import current_spot_fee, received_fee_known
    unit, weights = policy['currency'], policy['inputs']['weights']
    funds = policy.get('planning_funds') or {}
    tariffs = funds.get('spot_fees', {})
    if unit not in ('USDC', 'USDT') or not any(a + unit in tariffs for a in weights):
        return None
    basis = {'market': market, 'run': run['ref']}
    books, gaps = spot_books(db, basis, run['known_at'], evidence, weights, unit)
    if not books and not gaps:
        return None
    at = run['known_at']
    sources = {a: {'source': b['source'], 'observed_ms': b['observed_ms']} for a, b in books.items()}
    result = {'as_of': at, 'currency': unit, 'books': sources}
    for asset in weights:
        fee = tariffs.get(asset + unit, {})
        if asset not in books:
            gaps.setdefault(asset, 'MISSING_BOOK')
        elif not books[asset].get('filters', {}).get('LOT_SIZE'):
            gaps[asset] = 'MISSING_LOT_SIZE'
        elif not current_spot_fee(fee, at):
            gaps[asset] = 'FEE_UNCONFIRMED'
        elif not received_fee_known(fee):
            gaps[asset] = 'FEE_ASSET_UNCONFIRMED'
            sources[asset].update(taker_pct=fee['taker_pct'], fee_as_of=fee['as_of'])
            # Quote-equivalent cost on each supported gross fill. Do not infer net receipt.
            estimates = {}
            for key, path in paths.items():
                amount = Decimal(path['assets'][asset])
                if not amount:
                    continue
                fill = entry.order_fill(books[asset], amount, 100, funds, unit)
                if fill['covered']:
                    estimates[key] = dec._amount_text(Decimal(fill['notional']) * Decimal(fee['taker_pct']) / 100)
            if estimates:
                sources[asset]['entry_fee_by_path'] = estimates
    eligible = {a: w for a, w in weights.items() if a not in gaps}
    if not eligible:
        return {**result, 'gaps': gaps}
    model = entry.fee_terms(db, {'legs': {a: {'basis': 'MAIN', 'currency': unit} for a in eligible}},
                            eligible, funds, unit, at)
    rates = {a: Decimal(t['rate_pct']) for a, t in model['legs'].items()}
    for a, t in model['legs'].items():
        sources[a].update(taker_pct=t['rate_pct'], fee_as_of=t['as_of'])
    amounts = {k: _monthly_spot_path(path, Decimal(policy['budget']), unit, books, model, funds, gaps)
               for k, path in paths.items()}
    estimates = {}
    for valuation in dec.basket_valuations(inputs, policy).values():
        estimate = valuation.get('holding_estimate')
        if (estimate and estimate.get('asset') in weights and not entry.expired_value(estimate, at)
                and all(estimate.get(key) is not None for key in ('base', 'adverse', 'currency'))):
            estimates.setdefault(estimate['asset'], []).append(estimate)
    known, terminal, marks = {}, {}, {}
    value_gaps = {}
    for a in weights:
        if len(estimates.get(a, ())) != 1:
            value_gaps[a] = 'AMBIGUOUS_ESTIMATE' if a in estimates else 'NO_CURRENT_ESTIMATE'
            continue
        estimate = estimates[a][0]
        try:
            fx, used = entry.valuation_conversion(funds, estimate['currency'], unit, at)
        except Conflict:
            value_gaps[a] = 'MISSING_FX'
            continue
        marks.update(used)
        known[a] = estimate
        terminal[a] = {k: Decimal(estimate[k]) * fx for k in ('base', 'adverse')}
    base = dec._amount_text(Decimal(policy['budget']))

    def between(left, right):
        changed = {a for a in weights if paths[left]['assets'][a] != paths[right]['assets'][a]}
        value = _monthly_spot_delta(amounts[left], amounts[right], changed, terminal, rates, known)
        if right == '0' and (test := _cash_sensitivity(amounts[left], value, rates)):
            value['loss_test'] = test
        return value

    differences = {key: between(base, key) for key in amounts if key != base}
    partial = {}
    if '0' in amounts:
        partial = {key: between(key, '0') for key in amounts if key not in ('0', base, 'research')}
        if partial:
            result['partial_minus_cash'] = partial
    if chosen in amounts and runner in amounts and chosen != runner and 'research' not in (chosen, runner):
        higher, lower = sorted((chosen, runner), key=Decimal, reverse=True)
        if higher == base:
            change = differences[lower]
        elif lower == '0':
            change = partial[higher]
        else:
            change = between(higher, lower)
        result['preference'] = {'higher': higher, 'lower': lower, 'higher_minus_lower': change,
                                'selected': chosen, 'alternative': runner}
        if message := _spot_preference(unit, chosen, runner, higher, lower, change):
            result['preference']['summary'] = message
    summary = _monthly_spot_summary(base, unit, differences)
    if preview:
        # Every leg here settles in the same quote currency. The charge
        # already reduces received quantity. Only a fully priced path has
        # a total, including the no-purchase path with no charged legs.
        result['entry_fees'] = {
            key: dec._amount_text(sum((Decimal(leg['entry_fee']) for leg in path['legs'].values()), Decimal(0)))
            for key, path in amounts.items() if 'spent' in path and not path.get('gaps')
        }
    if preview and summary and books:
        result['summary_until_ms'] = min(b['book_until_ms'] for b in books.values())
    return {**result, 'valuation_gaps': value_gaps, 'valuation_fx': marks,
            'exit_assumption': 'SAME_TAKER_RATE', 'cash_assumption': 'PAR', 'paths': amounts,
            'full_minus': differences, **({'summary': summary} if summary else {})}


def _planning_leg(source, value, asset, at):
    """Use the adopted price of this instrument, not a quote embedded in commentary."""
    from .trading_entry import expired_value
    mark = value.get('planning_mark') or value.get('reference_mark') or {}
    estimate = value.get('holding_estimate') or value.get('holding_bounds') or {}
    if estimate.get('asset') != asset or expired_value(estimate, at):
        return 'NO_CURRENT_VALUE'
    if (not mark or mark.get('observed_ms', 0) > millis(at)
            or mark.get('received_at') and millis(mark['received_at']) > millis(at)):
        return 'NO_MATCHED_REFERENCE'
    if estimate['currency'] not in {'USD', 'USDC', 'USDT'} or mark['currency'] not in {'USD', 'USDC', 'USDT'}:
        return 'FX_REQUIRED'
    horizon = estimate.get('checkpoint') or estimate.get('horizon_days')
    if not horizon:
        return 'NO_COMMON_PERIOD'
    price = Decimal(mark['price'])
    def rate(n):
        return dec._amount_text(100 * (Decimal(n) / price - 1))
    leg = {'valuation': source, 'mark': mark, 'period': horizon, 'value_unit': estimate['currency']}
    if 'base' in estimate:
        leg['gross_pct'] = {k: rate(estimate[k]) for k in ('base', 'adverse', 'risk_value') if k in estimate}
        leg['range_pct'] = {
            k: {side: rate(v) for side, v in estimate.get('ranges', {}).get(k, dict.fromkeys(('low', 'high'), estimate[k])).items()}
            for k in ('base', 'adverse')}
    else:
        leg['bounds_pct'] = {k: rate(estimate[k]) for k in ('low', 'high')}
    return leg


def planning_scenarios(policy, inputs, paths, at, *, reference_stress=False):
    """Keep the public estimate and reprice the private choice as one basket."""
    reference = _scenarios(policy, inputs, paths, at, reference_stress=reference_stress)
    asks = policy.get('fund_asks')
    weights = policy['inputs']['weights']
    if not asks or asks.keys() != weights.keys() or policy.get('currency') not in ('USD', 'USDC', 'USDT'):
        return reference
    # These come only from the server's original account-bound receipts.
    # Changing a single leg must not mix yesterday's close and this session.
    terms = dict(inputs)
    for asset, mark in asks.items():
        matches = [(k, v) for k, v in inputs.items() if k.startswith('valuation/') and v.get('assets') == [asset]]
        if len(matches) != 1:
            return reference
        key, value = matches[0]
        old = value.get('planning_mark') or value.get('reference_mark') or {}
        estimate = value.get('holding_estimate') or {}
        if (estimate.get('asset') != asset or estimate.get('currency') != 'USD' or
                mark['observed_ms'] < old.get('observed_ms', 0) or millis(at) >= millis(mark['valid_until'])):
            return reference
        terms[key] = {**value, 'planning_mark': mark}
    live = _scenarios(policy, terms, paths, at, basis='FUND_SESSION_ASK_BEFORE_COSTS',
                      reference_stress=reference_stress)
    if live.get('gap') or live.get('unpriced') or live.get('covered_weight_pct') != '100':
        return reference
    # Separate the effect of changing the price from the effects of fees
    # and a changed public valuation. Use the same weights and actual debits.
    change = {'valid_until': min((m['valid_until'] for m in asks.values()), key=millis)}
    def gross(study):
        return {case: dec._amount_text(sum(Decimal(str(weights[a])) * Decimal(leg['gross_pct'][case]) / 100
                                           for a, leg in study['legs'].items()))
                for case in ('base', 'adverse')}

    change['session_pct'] = gross(live)
    if not reference.get('gap') and not reference.get('unpriced'):
        from .trading_quality import _fee_review
        change['reference_pct'] = gross(reference)
        previous, _ = _fee_review({}, reference)
        current, _ = _fee_review({}, live)
        if previous and current and previous['orders'] != current['orders']:
            change['order_change'] = {asset: {'reference': old, 'session': current['orders'][asset]}
                                      for asset, old in previous['orders'].items()
                                      if asset in current['orders'] and current['orders'][asset] != old}
    return {**live, 'fund_repricing': change}


def _scenarios(policy, inputs, paths, at, *, basis='FROZEN_REFERENCE_BEFORE_COSTS', reference_stress=False):
    """Reference sensitivities before fees. No plan-date book, cash yield or probability is implied."""
    weights = policy['inputs']['weights']
    unit = policy['currency']
    if unit not in {'USD', 'USDC', 'USDT'}:
        return {'gap': 'FX_REQUIRED'}
    known, gaps = {}, {}
    for asset in weights:
        matches = [(k, v) for k, v in inputs.items() if k.startswith('valuation/') and asset in v.get('assets', ())]
        if len(matches) != 1:
            gaps[asset] = 'NO_UNIQUE_VALUATION'
            continue
        leg = _planning_leg(*matches[0], asset, at)
        if isinstance(leg, str):
            gaps[asset] = leg
        else:
            known[asset] = leg
    result = {'basis': basis, 'currency': unit, 'cash': 'PAR',
              'fx': 'FIXED_USD_PARITY', 'legs': known, 'gaps': gaps}
    periods = {v['period'] for v in known.values()}
    if len(periods) != 1:
        return {**result, 'gap': 'INCOMPARABLE_PERIODS' if periods else 'NO_MEASURED_LEG'}
    result['period'] = periods.pop()
    points = {a: v for a, v in known.items() if 'gross_pct' in v}
    unknown = sorted(weights.keys() - points.keys())
    result['unpriced'] = unknown
    result['covered_weight_pct'] = dec._amount_text(sum((Decimal(str(weights[a])) for a in points), Decimal(0)))
    by_size = {}
    for size, path in paths.items():
        legs = {a: Decimal(v) for a, v in path['assets'].items()}
        residual = sum((legs[a] for a in unknown), Decimal(0))
        measured = {'unpriced_principal': dec._amount_text(residual)}
        for case in ('base', 'adverse'):
            parts = {a: legs[a] * Decimal(v['gross_pct'][case]) / 100 for a, v in points.items()}
            gain = sum(parts.values(), Decimal(0))
            data = {'covered_change': dec._amount_text(gain),
                    'contribution': {a: dec._amount_text(v) for a, v in parts.items()}}
            if residual:
                data['unpriced_break_even_pct'] = dec._amount_text(-100 * gain / residual)
                # Alternative stress test, separate from the measured part
                # and the return needed to break even. Never a forecast.
                data['if_unpriced_lost'] = dec._amount_text(gain - residual)
            else:
                data['gross_vs_cash'] = dec._amount_text(gain)
            if not any(legs[a] for a in gaps):
                interval = {side: sum((legs[a] * Decimal((v.get('bounds_pct') or v['range_pct'][case])[side])
                                        / 100 for a, v in known.items()), Decimal(0)) for side in ('low', 'high')}
                data['range'] = {k: dec._amount_text(v) for k, v in interval.items()}
                data['vs_par'] = ('ABOVE' if interval['low'] > 0 else 'BELOW' if interval['high'] < 0
                                  else 'EVEN' if interval['low'] == interval['high'] else 'CROSSES')
            measured[case] = data
        by_size[size] = measured
    result['by_amount'] = by_size
    from .trading_access import purchase_costs
    open_risks = {asset for asset, leg in known.items()
                  if (inputs[leg['valuation']].get('holding_case') or {}).get('state') == 'OPEN_RISK'
                  and 'risk_value' not in leg.get('gross_pct', {})}
    histories = {asset: inputs[leg['valuation']].get('historical_comparison') for asset, leg in known.items()
                 if inputs[leg['valuation']].get('assets') == [asset]}
    candidates = set()
    if reference_stress and not open_risks:
        for asset, leg in known.items():
            source = inputs[leg['valuation']]
            holding = source.get('holding_case') or {}
            if (holding.get('state') == 'INTACT' and holding.get('observation') and source.get('price_implication')
                    and 'gross_pct' in leg and Decimal(leg['gross_pct']['adverse']) < 0):
                candidates.add(asset)
    if check := purchase_costs(policy.get('account_view'), weights, result, at, open_risks=open_risks,
                               histories=histories, stress_candidates=candidates):
        result['purchase_costs'] = check
    return result


def marginal_test(study, larger, smaller='0'):
    """Compare exactly the additional capital. All marks precede costs.

    The two-state mix is a break-even sensitivity, not an estimated
    probability. With incomplete coverage solve for the unidentified return
    instead. A missing price never becomes a return of zero.
    """
    larger, smaller = Decimal(larger), Decimal(smaller)
    delta = larger - smaller
    if delta <= 0 or smaller < 0:
        raise ValueError('compare increasing amounts')
    out = {'currency': study.get('currency'), 'from': dec._amount_text(smaller),
           'to': dec._amount_text(larger), 'increment': dec._amount_text(delta)}
    if study.get('gap') or not study.get('by_amount'):
        return {**out, 'gap': study.get('gap') or 'NO_COMMON_VALUE'}
    big = study['by_amount'][out['to']]
    small = study['by_amount'][out['from']] if smaller else None
    missing = Decimal(big['unpriced_principal']) - (Decimal(small['unpriced_principal']) if small else 0)
    covered = {k: Decimal(big[k]['covered_change']) - (Decimal(small[k]['covered_change']) if small else 0)
               for k in ('base', 'adverse')}
    def rounded(value):
        return dec._amount_text(value.quantize(Decimal('0.0001')))
    out.update(period=study['period'], basis=study['basis'], coverage_pct=study['covered_weight_pct'],
               covered_change={k: rounded(v) for k, v in covered.items()})
    # Apply loss of proceeds to terminal value, not original principal.
    # A positive gross edge can absorb a haircut only on the valued sleeve.
    # This is neither an estimated loss rate nor a redemption commitment.
    principal = delta - missing
    if principal > 0:
        out['proceeds_test'] = {
            'covered_principal': dec._amount_text(principal),
            'scope': 'COVERED_ONLY' if missing else 'WHOLE_BASKET',
            'basis': 'BEFORE_COSTS',
            'scenarios': {key: ({'haircut_to_par_pct': rounded(100 * gain / (principal + gain))}
                                if gain > 0 else {'shortfall_at_full_proceeds': rounded(-gain)})
                          for key, gain in covered.items()}}
    if missing:
        out.update(unpriced=study['unpriced'], unpriced_principal=dec._amount_text(missing),
                   if_unpriced_lost={k: rounded(v - missing) for k, v in covered.items()})
        if missing < delta:
            out['unpriced_break_even_pct'] = {k: rounded(-100 * v / missing) for k, v in covered.items()}
        return out
    base, stress = covered['base'], covered['adverse']
    out['base_break_even_drag_pct'] = rounded(100 * base / delta)
    if base > 0 > stress:
        out['adverse_mix_at_par_pct'] = rounded(100 * base / (base - stress))
    return out


def holding_evidence(weights, inputs):
    """A group cannot discard observed constituents because one has no point estimate."""
    observed, open_values = {}, []
    for asset in weights:
        matches = [(k, v) for k, v in inputs.items()
                   if k.startswith('valuation/') and v.get('assets') == [asset]]
        if len(matches) == 1:
            name, value = matches[0]
            case = value.get('holding_case') or {}
            if case.get('state') in ('INTACT', 'OPEN_RISK', 'IMPAIRED') and case.get('observation'):
                observed[asset] = {'source': name, 'state': case['state']}
                continue
        open_values.append(asset)
    return {'observed': observed, 'unestablished': sorted(open_values)}


def measured_risk_legs(study, inputs, amount):
    """Use the same eligible observations in planning, marginal sizing and adoption."""
    size = study.get('by_amount', {}).get(dec._amount_text(Decimal(amount)))
    if not size or Decimal(size['adverse']['covered_change']) >= 0:
        return {}
    result = {}
    history = (study.get('purchase_costs') or {}).get('stress_from_declines') or {}
    for asset, leg in study.get('legs', {}).items():
        source = inputs.get(leg['valuation']) or {}
        case = source.get('holding_case') or {}
        stress = case.get('state') == 'INTACT' and asset in history.get('assets', ())
        if ((case.get('state') == 'OPEN_RISK' or stress) and case.get('observation') and source.get('price_implication')
                and 'gross_pct' in leg and Decimal(leg['gross_pct']['adverse']) < 0):
            result[asset] = leg['valuation']
    return result


def matched_risk_sources(study, inputs, amount, windows):
    """Eligible forward loss, not a view on the likelihood of a historic return."""
    if not windows or len(windows.get('samples', {})) < 2 or str(windows.get('days')) != str(study.get('period')):
        return []
    size = study.get('by_amount', {}).get(dec._amount_text(Decimal(amount)))
    if not size or Decimal(size['adverse']['covered_change']) >= 0:
        return []
    sources = set()
    for asset, leg in study.get('legs', {}).items():
        source = inputs.get(leg['valuation']) or {}
        case = source.get('holding_case') or {}
        if (case.get('state') == 'INTACT' and case.get('observation') and source.get('price_implication')
                and source.get('assets') == [asset] and 'gross_pct' in leg
                and Decimal(leg['gross_pct']['adverse']) < 0):
            sources.add(leg['valuation'])
    return sorted(sources)


def planning_screen(policy, inputs, at):
    """Small decision-facing projection. A midpoint is a sensitivity, not a suggested contribution."""
    budget = Decimal(policy['budget'])
    half = budget / 2
    paths = monthly_paths(policy['inputs']['weights'], budget, {'amount': half})
    study = planning_scenarios(policy, inputs, paths, at)
    screen = {k: v for k, v in study.items() if k not in {'legs', 'by_amount'}}
    screen['sources'] = {asset: [leg['valuation'], leg['mark']['kind']] for asset, leg in study.get('legs', {}).items()}
    screen['holding_evidence'] = holding_evidence(policy['inputs']['weights'], inputs)
    if (policy.get('account_view') or {}).get('planning_funds'):
        concentration = {}
        for asset in policy['inputs']['weights']:
            risk = dec.concentration_paths(policy, asset, {Decimal(0), half, budget})
            if risk:
                concentration[risk['exposure']] = {
                    'assets': risk['assets'], 'account_pct': {a: dec._amount_text(Decimal(v['account_pct']).quantize(
                        Decimal('0.0001'))) for a, v in risk['alternatives'].items()}}
        screen['concentration'] = concentration
    if study.get('gap'):
        return screen
    key = dec._amount_text(budget)
    screen['vs_cash'] = {case: row['vs_par'] for case, row in study['by_amount'][key].items()
                         if isinstance(row, dict) and 'vs_par' in row}
    if study['covered_weight_pct'] == '100' and budget:
        base = Decimal(study['by_amount'][key]['base']['gross_vs_cash'])
        screen['base_break_even_total_drag_pct'] = dec._amount_text(100 * base / budget)
    full = study['by_amount'][key]
    screen['reference_only'] = planning_summary(study, key)
    # Illustrate the marginal cost of taking a larger step. The split is
    # only the existing sensitivity, never a proposed amount.
    screen['increment'] = marginal_test(study, budget, half)
    if study.get('purchase_costs'):
        screen['purchase_costs'] = study['purchase_costs']
    if study['unpriced'] and Decimal(full['unpriced_principal']):
        screen['unpriced_break_even_pct'] = {case: full[case]['unpriced_break_even_pct']
                                               for case in ('base', 'adverse')}
    limits = {source: high for source in sorted({leg['valuation'] for leg in study['legs'].values()})
              if (high := dec.bounded_stress_upper_pct(study, key, source)) is not None}
    screen['bounded_stress_sources'] = list(limits)
    if limits:
        # Keep the sign even for a loss smaller than display precision.
        # A covered loss is not a prediction or a permission to change size.
        screen['bounded_stress'] = {'budget': key, 'currency': study['currency'], 'days': study['period'],
                                    'gross_upper': full['adverse']['range']['high'], 'leg_upper_pct': limits}
    screen['measured_risk_sources'] = sorted(measured_risk_legs(study, inputs, key).values())
    if matched := matched_risk_sources(study, inputs, key, policy.get('price_windows')):
        screen['matched_risk_sources'] = matched
    screen['sensitivity'] = {amount: [dec._amount_text(Decimal(row[c]['covered_change']).quantize(Decimal('0.01')))
                                      for c in ('base', 'adverse')] for amount, row in study['by_amount'].items()}
    screen['full_contribution'] = {
        a: [dec._amount_text(Decimal(full[c]['contribution'][a]).quantize(Decimal('0.01')))
            for c in ('base', 'adverse')] for a in full['base']['contribution']}
    return screen


def planning_summary(study, amount, *, chosen=None, runner=None, test_debits=False):
    """Show exactly which part breaks even. Never describe a partial estimate as the group return."""
    size = study.get('by_amount', {}).get(amount)
    if not size or not Decimal(amount) or (not Decimal(study['covered_weight_pct']) and study['gaps']):
        return None
    period = study['period']
    when = str(period) + '天' if isinstance(period, int) else '至' + period[:10]
    unit = study['currency']
    prices = ('同一常规盘的美元卖一' if study.get('fund_repricing') else '含前收的参考价'
              if any(v['mark']['kind'] == 'PRIOR_CLOSE' for v in study['legs'].values()) else '冻结参考价')
    assumptions = f'按{prices}、固定汇率和现金面额试算，'
    prefix = assumptions + f'基准 {amount} {unit} 的{when}费前'
    base, adverse = size['base'], size['adverse']
    if (chosen is not None and runner is not None and not Decimal(size['unpriced_principal'])
            and chosen in study['by_amount'] and runner in study['by_amount']):
        if test_debits and (trial := _debit_review(study, study['by_amount'], chosen, runner)):
            def formatted(value):
                if value and abs(value) < Decimal('0.005'):
                    return '略高于零' if value > 0 else '略低于零'
                return f'{value:+.2f}'

            def comparison(case):
                values = [Decimal(row['selected_minus'][runner][case]) for row in trial['samples']]
                low, high = min(values), max(values)
                lo, hi = formatted(low), formatted(high)
                return lo if lo == hi else f'{lo} 至 {hi}'

            return (assumptions + "将同配比历史扣款按比例换算，假设卖费与买费相同。"
                    f"首选 {chosen} 比次选 {runner} {unit} 的{when}样本净差为"
                    f"基础 {comparison('base')}、压力 {comparison('adverse')} {unit}。计划日费用待核。")
        def difference(case):
            returns = study['by_amount']
            return (Decimal(returns[chosen][case]['gross_vs_cash'])
                    - Decimal(returns[runner][case]['gross_vs_cash']))
        return (assumptions + f"首选 {chosen} 比次选 {runner} {unit} 的{when}费前损益差为"
                f"基础 {difference('base'):+.2f}、压力 {difference('adverse'):+.2f} {unit}。")
    if Decimal(size['unpriced_principal']):
        names = '、'.join(study['unpriced'])
        if (chosen in study['by_amount'] and runner in study['by_amount'] and chosen != runner
                and not ('range' in base and 'range' in adverse)):
            high, low = sorted((chosen, runner), key=Decimal, reverse=True)
            difference = marginal_test(study, high, low)
            if difference.get('if_unpriced_lost') and Decimal(difference['coverage_pct']) > 0:
                value = difference['covered_change']
                return (assumptions + f"首选 {chosen}、备选 {runner} {unit}。{high} 档相对 {low} 档的{when}费前净差，"
                        f"在 {names} 价格不变时为基础 {Decimal(value['base']):+.2f}、"
                        f"压力 {Decimal(value['adverse']):+.2f} {unit}。若压力情景下这部分无法收回，"
                        f"净差为 {Decimal(difference['if_unpriced_lost']['adverse']):+.2f} {unit}。")
        if 'range' in base and 'range' in adverse:
            def span(row):
                return f"{Decimal(row['range']['low']):+.2f} 至 {Decimal(row['range']['high']):+.2f}"
            return prefix + f'基础及压力损益区间为 {span(base)}、{span(adverse)} {unit}。'
        return (prefix + f"可估部分损益为基础 {Decimal(base['covered_change']):+.2f}、"
                f"压力 {Decimal(adverse['covered_change']):+.2f} {unit}，{names} 合计需回报 "
                f"{Decimal(base['unpriced_break_even_pct']):+.2f}%、"
                f"{Decimal(adverse['unpriced_break_even_pct']):+.2f}% 才分别打平。")
    return (prefix + f"损益为基础 {Decimal(base['gross_vs_cash']):+.2f}、"
            f"压力 {Decimal(adverse['gross_vs_cash']):+.2f} {unit}。")


def _commission_rows(study, paths):
    """Use a single dated, complete, same-weight debit as each cost basis."""
    paid = study.get('purchase_costs') or {}
    if (not study.get('currency') or paid.get('currency') != study['currency']
            or paid.get('basis') != 'HISTORICAL_BUY_COMMISSION_FIXED_USD_PARITY'
            or not study.get('period') or paid.get('period') != study['period']
            or study.get('gap') or study.get('unpriced') != [] or study.get('covered_weight_pct') != '100'
            or 'research' in paths):
        return
    for row in paid.get('sizes', ()):
        cash, fee = Decimal(row['cash']), Decimal(row['paid_fee'])
        if 0 < fee < cash and Decimal(row['principal']) + fee == cash:
            yield row, cash, fee


def _debit_review(study, paths, selected, runner):
    """When no cases were written, scale the complete debit, not the fee alone.

    The recorded principal already excludes the entry charge. At fixed FX,
    with unused cash at par, scale each historical net result independently.
    Neither an execution quote nor a new forecast is inferred.
    """
    if (study.get('cash') != 'PAR' or study.get('fx') != 'FIXED_USD_PARITY'
            or study.get('basis') not in ('FROZEN_REFERENCE_BEFORE_COSTS', 'FUND_SESSION_ASK_BEFORE_COSTS')
            or study.get('gaps') or not {selected, runner, '0'} <= paths.keys() or selected == runner):
        return
    samples = []
    for row, cash, fee in _commission_rows(study, paths):
        cases = row.get('scenarios') or {}
        if not all((cases.get(k) or {}).get(f) is not None for k in ('base', 'adverse')
                   for f in ('before_fees', 'after_buy', 'same_exit_fee')):
            continue
        net = {k: Decimal(cases[k]['same_exit_fee']) for k in ('base', 'adverse')}
        if any(Decimal(cases[k]['after_buy']) - fee != v or Decimal(cases[k]['before_fees']) - fee - fee != v
               for k, v in net.items()):
            continue
        sample = {k: row[k] for k in ('cash', 'paid_fee', 'observations', 'last', 'par_after_same_exit_fee')
                  if k in row}
        sample['selected_minus'] = {
            k: {side: dec._amount_text((Decimal(selected) - Decimal(k)) * value / cash)
                for side, value in net.items()} for k in paths if k != selected}
        samples.append(sample)
    if samples:
        return {'currency': study['currency'], 'period': study['period'], 'selected': selected,
                'runner_up': runner, 'reference_basis': study['basis'], 'samples': samples}


def _commission_samples(study, paths):
    """Reprice one proportional grid per verified debit, without mixing size bases."""
    samples = []
    for row, cash, fee in _commission_rows(study, paths):
        sample = {k: row[k] for k in ('cash', 'paid_fee', 'observations', 'last')}
        # Only the original buy fee is observed. Even on the same size,
        # the other side and the rate at the next purchase are unknown.
        sample['costs'] = {k: dec._amount_text(Decimal(k) * 2 * fee / cash) for k in paths}
        samples.append(sample)
    return samples


def monthly_fee_review(policy, result):
    """Test the author's cases or show the separate, same-budget reference when absent."""
    screen = policy.get('planning_screen') or {}
    comparison = result.get('comparison_at_price')
    if (not screen.get('purchase_costs') or screen.get('currency') != policy.get('currency')
            or not isinstance(comparison, dict) or not isinstance(comparison.get('cases', []), list)
            or comparison.get('research_amounts') is not None
            or result.get('amount') is None):
        return
    try:
        budget = dec._decimal(policy['budget'], 'budget')
        chosen = dec._decimal(result['amount'], 'selected')
        grid = [dec._decimal(row['amount'], 'alternative') for row in result['comparisons']]
        if (not {Decimal(0), chosen, budget} <= set(grid) or max(grid) > budget
                or len(set(grid)) != len(grid)):
            return
        paths = monthly_paths(policy['inputs']['weights'], budget,
                              {'amount': chosen, 'comparisons': [{'amount': n} for n in grid]})
        selected = dec._amount_text(chosen)
        if not comparison.get('cases'):
            if comparison.get('gap') and result.get('runner_up_amount') is not None:
                runner = dec._amount_text(dec._decimal(result['runner_up_amount'], 'runner'))
                return _debit_review(screen, paths, selected, runner)
            return
        samples = _commission_samples(screen, paths)
        if not samples:
            return
        cases = []
        for index, case in enumerate(comparison['cases']):
            if not isinstance(case, dict) or case.get('net_returns') or case.get('matched_start') is not None:
                continue
            original = monthly_outcomes(paths, selected, case)['selected_minus']
            margins = {k: dict(proposed=v['net'], by_sample=[]) for k, v in original.items()}
            for sample in samples:
                other = monthly_outcomes(paths, selected, {**case, 'costs': sample['costs']})
                for k, delta in other['selected_minus'].items():
                    margins[k]['by_sample'].append(delta['net'])
            for row in margins.values():
                values = [Decimal(row['proposed']), *(Decimal(x) for x in row['by_sample'])]
                if min(values) < 0 < max(values):
                    row['opposite_signs'] = True
            cases.append({'index': index, 'selected_minus': margins})
        if cases:
            return {'currency': screen['currency'], 'selected': selected, 'samples': samples, 'cases': cases}
    except (ArithmeticError, ValueError, KeyError, TypeError):
        # Incomplete drafts still go through the existing field checks.
        return


def monthly_preview(db, run, market, policy, inputs, request):
    budget = Decimal(policy['budget'])
    amounts = [dec._decimal(n, 'monthly alternative') for n in request.get('amounts', [])]
    if any(a > budget for a in amounts):
        raise ValueError('compare amounts within the monthly budget')
    judgement = {'amount': budget, 'comparisons': [{'amount': a} for a in amounts]}
    paths = monthly_paths(policy['inputs']['weights'], budget, judgement, request.get('research_amounts'))
    # Budget comparisons remain useful when one or all spot books are
    # missing. This read never establishes execution or a decision.
    evidence = dec._evidence(request.get('evidence', []), required=False)
    view = monthly_spot(db, run, market, policy, inputs, paths, evidence, preview=True)
    study = planning_scenarios(policy, inputs, paths, run['known_at'])
    samples = _commission_samples(study, paths)
    return {'policy_paths': paths, 'current_spot': view or {'gap': 'NO_DIRECT_SPOT_COVERAGE'},
            'reference_scenarios': study,
            **({'fee_sensitivity': {'currency': study['currency'], 'samples': samples}} if samples else {})}


def same_horizon(a, b):
    days = a.get('horizon_days')
    if days or b.get('horizon_days'):
        return bool(days) and days == b.get('horizon_days')
    return bool(a.get('horizon')) and a['horizon'] == b.get('horizon')


def mark_fee_boundary(cases, cash, currency):
    """Sensitivity only. A common fixed cost at two marks is not a tariff or an executable minimum."""
    if len(cases) < 2:
        return
    first, second = cases[:2]
    if (not same_horizon(first, second) or first['leg_values'] != second['leg_values']
            or first.get('cost_basis') != second.get('cost_basis')
            or any(c.get('price_basis') != 'MARK' or c.get('fee_basis') != 'ESTIMATE'
                   or c.get('fills') or c.get('valuation_gaps') or not c.get('outcomes')
                   or not {'BASE', 'ADVERSE'} <= c['outcomes'].keys() for c in (first, second))
            or any(leg.get('state') not in ('OPEN_RISK', 'INTACT') for leg in first['leg_values'].values())):
        return
    fee = Decimal(first['estimated_cost'])
    if not 0 < fee < Decimal(first['amount']) or fee != Decimal(second['estimated_cost']):
        return
    rates = {}
    for name in ('BASE', 'ADVERSE'):
        a, b = [(Decimal(c['outcomes'][name]) + fee) / (Decimal(c['amount']) - fee) for c in (first, second)]
        if abs(a - b) > Decimal('1e-18'):
            return
        rates[name] = a
    if rates['BASE'] <= 0:
        return
    cent = Decimal('0.01')
    # First cent with positive net value in this scenario. It does not imply
    # an adequate discount, depth, a binding fee or an instruction to spend.
    boundary = fee + fee / rates['BASE']
    if boundary >= Decimal(cash['base']):
        return
    amount = (boundary // cent + 1) * cent
    if amount > Decimal(cash['base']):
        return
    change = (amount - fee) * rates['BASE'] - fee
    adverse = (amount - fee) * rates['ADVERSE'] - fee
    probe = {'basis': 'UNCHANGED_ESTIMATED_COST', 'currency': currency,
             'anchors': [first['amount'], second['amount']], 'fixed_cost': first['estimated_cost'],
             'first_positive': dec._amount_text(amount), 'base_change': dec._amount_text(change),
             'previous_cent_change': dec._amount_text(change - cent * rates['BASE']),
             'adverse_change': dec._amount_text(adverse),
             'cash_after_two': dec._amount_text(Decimal(cash['base']) - 2 * amount)}
    capacity = first['capacity']
    if (capacity.get('combined_change_usd') is not None and capacity.get('added_change_usd') is not None
            and Decimal(first['outcomes']['ADVERSE']) < 0):
        added = Decimal(capacity['added_change_usd'])
        existing = Decimal(capacity['combined_change_usd']) - added
        inc = adverse * added / Decimal(first['outcomes']['ADVERSE'])
        probe.update(stress_usd=dec._amount_text(existing + inc),
                     two_batch_stress_usd=dec._amount_text(existing + 2 * inc))
    first.setdefault('research_only', {})['mark_fee_boundary'] = probe


def principal(case):
    # Sizing reserves the original tariff before rounding lots. The actual fee can differ.
    reserve = (case.get('charges') or {}).get('reserve_cost_pct', case['cost_pct'])
    budget = Decimal(case['amount']) * (1 - Decimal(reserve) / 100)
    return {a: budget * Decimal(leg['weight']) / 100 * Decimal(leg.get('net_fraction', leg.get('filled_fraction', '1')))
            for a, leg in case['leg_values'].items()}


def _relative_exit(case, proceeds, row):
    """Express a two-asset break-even in the public ratio's units, at the same terminal date."""
    from .trading_recovery import exit_cost
    if len(proceeds) != 1 or not row.get('asset') or not case.get('horizon'):
        return
    anchor, asset = next(iter(proceeds)), row['asset']
    units = case['leg_values'][anchor].get('net_quantity')
    if not units or Decimal(units) <= 0 or proceeds[anchor] <= 0:
        return
    terms = case['exit_terms']
    rate = Decimal(terms[asset]['rate_pct']) / 100
    if not 0 <= rate < 1 or Decimal(row['net_quantity']) <= 0:
        return
    # Both sides are gross prices in the same settlement currency. The anchor's
    # fee has already reduced known_net_exit. Invert only the missing leg's fee.
    price = proceeds[anchor] / Decimal(units)
    quantity = Decimal(row['net_quantity'])
    pair = {'unit': anchor + '/' + asset, 'anchor_price': dec._amount_text(price),
            'assumption': 'SAME_VERIFIED_RATE_AND_FX'}
    for source, key in (('required_net_exit', 'required_ratio'), ('required_net_vs_wait', 'required_ratio_vs_wait')):
        if source not in row or (net := Decimal(row[source])) <= 0:
            continue
        # Applying the tariff to the unrounded proportional solution also
        # handles a minimum charge or a commission rounded up in quote units.
        fee = exit_cost(terms, {asset: net / (1 - rate)})
        gross = net + fee
        if terms[asset]['currency'] == 'USD' and exit_cost(terms, {asset: gross}) != fee:
            continue  # No stable cent on the rounding boundary.
        pair[key] = dec._amount_text(gross / quantity / price)
    if 'required_ratio' in pair or 'required_ratio_vs_wait' in pair:
        row['relative_exit'] = pair


def _missing_exit(case, missing, capital, gross, funds, currency):
    """Solve for the unknown NET proceeds. Idle lots cancel against retaining the same budget."""
    from .trading_accounts import marginal_cash_yield
    from .trading_recovery import exit_cost
    fees, terms = case.get('charges') or {}, case.get('exit_terms') or {}
    if ('settlement_unspent' not in fees or terms.keys() != capital.keys()
            or not all(case['leg_values'][a].get('net_quantity') for a in missing)):
        return {}
    idle = Decimal(fees['settlement_unspent']) + Decimal((fees.get('conversion') or {}).get('unspent', '0'))
    debit = Decimal(case['amount']) - idle
    qty = Decimal(case['leg_values'][missing[0]]['net_quantity']) if len(missing) == 1 else None
    days = case.get('horizon_days')
    # Carry is a separate sensitivity, only on capital actually displaced. It never gates entry.
    routes = (marginal_cash_yield(funds, debit) or {}).get('routes', []) if days and funds else []
    waiting = max((r for r in routes if r['rate_type'] == 'MARGINAL'),
                  key=lambda r: Decimal(r['annual_pct']), default=None)
    result = {}
    for name, gains in gross.items():
        if gains.keys() != capital.keys() - set(missing):
            continue
        proceeds = {a: capital[a] * Decimal(case['leg_values'][a][name.lower()]) /
                    Decimal(case['leg_values'][a]['entry']) for a in gains}
        net = sum(proceeds.values()) - exit_cost(terms, proceeds)
        required = debit - net
        row = {'currency': currency, 'debit': dec._amount_text(debit), 'unspent': dec._amount_text(idle),
               'known_net_exit': dec._amount_text(net), 'required_net_exit': dec._amount_text(required)}
        if qty:
            row.update(asset=missing[0], net_quantity=dec._amount_text(qty),
                       required_net_per_unit=dec._amount_text(required / qty))
        if waiting:
            interest = debit * Decimal(waiting['annual_pct']) * days / 36500
            row.update(wait_route=waiting, wait_gain=dec._amount_text(interest),
                       required_net_vs_wait=dec._amount_text(required + interest))
            if qty:
                row['required_net_per_unit_vs_wait'] = dec._amount_text((required + interest) / qty)
        _relative_exit(case, proceeds, row)
        result[name] = row
    return result


def _joint_exits(case, missing, currency):
    """Reprice only the actual two legs. Do not combine unrelated high/low values."""
    from .trading_recovery import exit_cost
    legs, terms = case['leg_values'], case.get('exit_terms') or {}
    if len(missing) != 1 or len(legs) != 2 or legs.keys() != terms.keys():
        return None
    asset = missing[0]
    anchor = next(k for k in legs if k != asset)
    spec = legs[asset]['bounds']['relative_terms']
    if (spec['unit'] != anchor + '/' + asset or legs[anchor]['currency'] != legs[asset]['currency']
            or any(leg.get('state') not in ('INTACT', 'OPEN_RISK') for leg in legs.values())
            or 'settlement_unspent' not in case['charges']):
        return None
    factors = {}
    for key, leg in legs.items():
        fill = case.get('fills', {}).get(key) or {}
        if not fill.get('vwap') or not leg.get('net_quantity') or Decimal(leg['net_quantity']) <= 0:
            return None
        factors[key] = (Decimal(leg['net_quantity']) * Decimal(fill['vwap']) / Decimal(leg['entry'])
                        / Decimal(terms[key]['quote_units_per_settlement']))
    idle = Decimal(case['charges']['settlement_unspent']) + Decimal(
        (case['charges'].get('conversion') or {}).get('unspent', '0'))
    debit = Decimal(case['amount']) - idle
    if debit <= 0:
        return None
    rows, changes = [], []
    for pair in spec['pairs']:
        price = Decimal(pair['anchor_value'])
        value = price * Decimal(pair['ratio'])
        proceeds = {anchor: factors[anchor] * price, asset: factors[asset] * value}
        fee = exit_cost(terms, proceeds)
        net = sum(proceeds.values()) - fee - debit
        changes.append(net)
        rows.append({'anchor_value': pair['anchor_value'], 'ratio': pair['ratio'], 'value': dec._amount_text(value),
                     'exit_fee': dec._amount_text(fee), 'net_change': dec._amount_text(net)})
    low, high = min(changes), max(changes)
    return {'unit': spec['unit'], 'currency': currency, 'debit': dec._amount_text(debit),
            'case': 'HOLDING_RISK' if any(l['state'] == 'OPEN_RISK' for l in legs.values()) else 'BASE',
            'pairs': rows, 'low': dec._amount_text(low), 'high': dec._amount_text(high),
            'status': 'CROSSES_COST' if low <= 0 < high else 'BELOW_COST' if high <= 0 else 'ABOVE_COST',
            'assumption': 'SAME_VERIFIED_RATE_AND_FX'}


def contributions(case, weights, funds=None, currency=None):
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
        if quoted and currency:
            hurdle = _missing_exit(case, result['missing'], capital, gross, funds, currency)
            if hurdle:
                result['missing_exit_break_even'] = hurdle
        missing = sum(capital[a] for a in result['missing'])
        if missing:
            result['missing_break_even_pct'] = {
                k: dec._amount_text(100 * (entry - sum(v.values())) / missing)
                for k, v in gross.items() if v.keys() | set(result['missing']) == weights.keys()}
        # The break-even residual is a sensitivity, not a forecast for the unvalued legs.
        # Only independent public bounds at the same date can settle the sign despite a gap.
        def aligned(bound):
            if bound.get('checkpoint'):
                return case['horizon'] == '检查点 ' + bound['checkpoint']
            return bool(bound.get('horizon_days')) and bound['horizon_days'] == case.get('horizon_days')
        aligned_bounds = all(aligned(legs[a].get('bounds', {})) for a in result['missing'])
        if any(legs[a].get('bounds', {}).get('relative_terms') for a in result['missing']):
            if aligned_bounds and quoted and currency:
                paired = _joint_exits(case, result['missing'], currency)
                if paired:
                    result['paired_net_exits'] = paired
        elif aligned_bounds:
            bounds = {}
            for side in ('low', 'high'):
                total = -entry
                for a, leg in legs.items():
                    value = (leg['bounds'][side] if a in result['missing']
                             else leg.get('ranges', {}).get('base', {}).get(side, leg.get('base')))
                    if value is None:
                        break
                    total += capital[a] * (Decimal(value) / Decimal(leg['entry']) - 1)
                else:
                    bounds[side] = dec._amount_text(total)
            if len(bounds) == 2:
                result['bounded_base_change'] = bounds
    if detailed:
        result['fee_basis'] = 'REFERENCE' if reference else 'QUOTED_SIZE'
        by_asset = {a: Decimal(v) / Decimal(fees['quote_units_per_settlement'][a])
                    for a, v in fees['fees_by_asset'].items()}
        # Illustrate repeating trading fees only. Neither future tariffs nor a reverse FX trade are observed.
        result['same_exit_fee'] = dec._amount_text(sum(by_asset.values()))
        if result.get('missing_break_even_pct'):
            # Repeat each entry fee as a sensitivity, not a tariff forecast or an estimate of value.
            both = entry + sum(by_asset.values())
            result['missing_break_even_after_same_exit_fee_pct'] = {
                k: dec._amount_text(100 * (both - sum(gross[k].values())) / missing)
                for k in result['missing_break_even_pct']}
            if not fees.get('conversion'):
                result['missing_vs_retention_pct'] = dec._amount_text(
                    200 * sum(by_asset[a] for a in result['missing']) / missing)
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
    if not keep or not set(keep) <= view['principal'].keys() or set(keep) & set(view['missing']):
        return {'status': 'UNPRICED', 'assets': keep}
    principal_kept = {a: view['principal'][a] for a in keep}
    result = {'status': 'UNPRICED', 'assets': keep, 'principal_by_asset': principal_kept,
              'principal': dec._amount_text(sum(Decimal(v) for v in principal_kept.values()))}
    if 'same_exit_fee' not in view:
        # Retain a reproducible sensitivity even when the subset's actual tariff is unknown.
        result['whole_entry_reserve'] = view['entry_cost']
        result['retained_before_exit'] = dec._amount_text(
            Decimal(case['amount']) - Decimal(result['principal']) - Decimal(view['entry_cost']))
        legs = case['leg_values']
        if case.get('horizon'):
            result['gross_before_costs'] = {
                role.upper(): dec._amount_text(sum(Decimal(principal_kept[a]) *
                    (Decimal(legs[a][role]) / Decimal(legs[a]['entry']) - 1) for a in keep))
                for role in ('base', 'adverse', 'holding_risk', 'delayed') if all(role in legs[a] for a in keep)}
        return result
    fees = case['charges']
    retained = sum(Decimal(view['principal'][a]) + Decimal(fees['fees_by_asset'][a]) /
                   Decimal(fees['quote_units_per_settlement'][a]) for a in view['principal'] if a not in keep)
    net = {k: dec._amount_text(sum(Decimal(v[a]) for a in keep) - Decimal(view['conversion_cost']))
           for k, v in view['by_asset_after_same_fees'].items() if set(keep) <= v.keys()}
    status = 'REFERENCE' if view.get('fee_basis') == 'REFERENCE' else 'SCENARIO'
    charges = {a: Decimal(fees['fees_by_asset'][a]) / Decimal(fees['quote_units_per_settlement'][a]) for a in keep}
    spend = {a: Decimal(principal_kept[a]) + charges[a] for a in keep}
    debit = sum(spend.values()) + Decimal(view['conversion_cost'])
    return {**result, 'status': status if net else 'UNPRICED',
            'debit_by_asset': {a: dec._amount_text(v) for a, v in spend.items()},
            'conversion_cost': view['conversion_cost'], 'entry_fee': dec._amount_text(sum(charges.values())),
            'amount': dec._amount_text(debit), 'cash_held': dec._amount_text(Decimal(case['amount']) - debit),
            'additional_cash_held': dec._amount_text(retained),
            'exit_assumption': 'REPEAT_ENTRY', 'after_same_exit_fee': net}


def _no_fill_outcomes(row, trial, paired):
    view = row['attribution']
    if view['missing']:
        return trial.get('retain_unvalued', {}).get('after_same_exit_fee', {})
    return view['after_same_exit_fee'] if paired else row['outcomes']


def _switch_level(cost, net):
    """Solve V * (1 + value move) / (1 + price move) = cost, holding cash, FX and fee amounts fixed."""
    terminal = cost + net
    if cost <= 0 or terminal <= 0:
        return {}
    return {'price_move_pct': dec._amount_text(100 * net / cost),
            'value_move_pct': dec._amount_text(-100 * net / terminal)}


def _switch_levels(cost, outcomes):
    return {name: level for name, net in outcomes.items() if (level := _switch_level(cost, Decimal(net)))}


def _priced_basis(case, trial, paired):
    view = case['attribution']
    if view['missing']:
        part = trial.get('retain_unvalued') or {}
        if not part.get('after_same_exit_fee'):
            return None
        return Decimal(part['amount']) + Decimal(part['entry_fee'])
    return (sum(Decimal(v) for v in view['principal'].values()) + Decimal(view['entry_cost'])
            + (Decimal(view['same_exit_fee']) if paired else 0))


def _risk_break_even(case, assets, cost, smaller=None):
    """Solve only for unpriced holding risk. Never put the solution back into an estimate."""
    gaps = set(case.get('risk_value_gaps', ())).intersection(assets)
    if not gaps or cost <= 0:
        return None
    if smaller and gaps != set(smaller.get('risk_value_gaps', ())).intersection(assets):
        return None
    required = cost
    unknown = {}
    for asset in assets:
        leg = case['leg_values'][asset]
        if leg.get('state') not in ('INTACT', 'OPEN_RISK'):
            return None
        # The coefficient converts a terminal unit value to settlement cash at the original FX.
        units = Decimal(case['attribution']['principal'][asset]) / Decimal(leg['entry'])
        if smaller:
            earlier = smaller['leg_values'][asset]
            if any(leg.get(k) != earlier.get(k) for k in ('currency', 'checkpoint', 'state', 'base', 'holding_risk')):
                return None
            units -= Decimal(smaller['attribution']['principal'][asset]) / Decimal(earlier['entry'])
        if units < 0:
            return None
        if asset in gaps:
            if units:
                unknown[asset] = units
        elif leg.get('holding_risk') is not None:
            required -= units * Decimal(leg['holding_risk'])
        else:
            return None
    if not unknown:
        return None
    values = {a: units * Decimal(case['leg_values'][a]['base']) for a, units in unknown.items()}
    margin = sum(values.values()) - required
    result = {'assets': list(unknown), 'required_proceeds': dec._amount_text(max(required, Decimal(0))),
              'margin_at_base': dec._amount_text(margin), 'one_at_a_time': {}}
    result.update(_switch_level(required, margin))
    for asset, units in unknown.items():
        needed = values[asset] - margin
        result['one_at_a_time'][asset] = {
            'currency': case['leg_values'][asset]['currency'],
            'required_terminal': dec._amount_text(max(needed, Decimal(0)) / units)}
    return result


def cash_alternatives(cases, weights):
    """Preserve the measurable alternatives even before an analyst proposes new weights."""
    previous = None
    for case in cases:
        view = case['attribution']
        trial = {}
        # Exclude missing valuations together. Valued does not mean discounted.
        missing = set(view['missing'])
        if missing and weights.keys() - missing:
            valued = weights.keys() - missing
            trial['retain_unvalued'] = leave_cash(case, valued)
            # A fully priced but expensive leg can erase the positive contributions
            # of other priced legs. Compare their original quantities, without
            # inferring a sufficient discount or reallocating the unused money.
            net = view.get('by_asset_after_same_fees', {})
            base = net.get('BASE', {})
            if (view.get('fee_basis') == 'QUOTED_SIZE' and case.get('price_basis') == 'OFFER'
                    and not case['charges'].get('conversion') and not Decimal(view['conversion_cost'])
                    and base.keys() == valued and net.get('ADVERSE', {}).keys() == valued):
                positive = {a for a in valued if Decimal(base[a]) > 0}
                if (positive and any(Decimal(v) < 0 for v in base.values()) and all(
                        case['leg_values'][a].get('state') in ('OPEN_RISK', 'INTACT')
                        and a not in case.get('execution_gaps', {})
                        and case.get('price_gaps', {}).get(a, {}).get('kind') in (None, 'IDEAL')
                        for a in positive)):
                    trial['positive_subset'] = leave_cash(case, positive)
        elif not missing and len(weights) > 1 and 'same_exit_fee' in view:
            trial['leave_out'] = {a: leave_cash(case, weights.keys() - {a}) for a in weights}

        # No assumption about when an order will fill or how a missing company will perform.
        both = 'same_exit_fee' in view
        cost = _priced_basis(case, trial, both)
        if cost is not None and case.get('horizon'):
            levels = _switch_levels(cost, _no_fill_outcomes(case, trial, both))
            if levels:
                trial['break_even'] = {'assets': sorted(weights.keys() - missing),
                                       'fees': 'REPEAT_ENTRY' if both else 'ENTRY_ONLY',
                                       'cost_basis': dec._amount_text(cost), 'vs_retaining': levels}
                if risk := _risk_break_even(case, trial['break_even']['assets'], cost):
                    trial['break_even']['risk_gap'] = risk

        # Compare identical cash budgets if neither waiting trigger ever arrives.
        # No forecast of a future fee, price or trigger is required for this comparison.
        if previous and previous['price_basis'] == case['price_basis'] and same_horizon(previous, case):
            prior = previous['attribution']
            paired = 'same_exit_fee' in view and 'same_exit_fee' in prior
            first = _no_fill_outcomes(previous, previous.get('research_only', {}), paired)
            full = _no_fill_outcomes(case, trial, paired)
            if missing == set(prior['missing']) and first and full and first.keys() == full.keys():
                trial['no_later_fill'] = {
                    'first_pct': previous['pct'], 'assets': sorted(weights.keys() - missing),
                    'fees': 'REPEAT_ENTRY' if paired else 'ENTRY_ONLY',
                    'wait': '0', 'first_only': first, 'now': full,
                    'now_minus_first': {k: dec._amount_text(Decimal(v) - Decimal(first[k])) for k, v in full.items()}}
                # Reprice both alternatives together. Only the incremental exposure changes the ranking.
                extra = (_priced_basis(case, trial, paired)
                         - _priced_basis(previous, previous.get('research_only', {}), paired))
                margin = _switch_levels(extra, trial['no_later_fill']['now_minus_first'])
                if margin:
                    trial['no_later_fill']['incremental_break_even'] = margin
                if risk := _risk_break_even(case, trial['no_later_fill']['assets'], extra, previous):
                    trial['no_later_fill']['incremental_risk_gap'] = risk
        if trial:
            case['research_only'] = trial
        previous = case


def _later_principal(full, first, available, prices, cap):
    """A quantity-capped path scales the whole remaining basket. Leave all unused cash intact."""
    legs = full['leg_values']
    notionals = {a: available * Decimal(leg['weight']) / 100 for a, leg in legs.items()}
    if not cap:
        return notionals
    previous = principal(first) if first else {}
    scale = Decimal(1)
    for a, amount in principal(full).items():
        target = amount / Decimal(legs[a]['entry'])
        if first:
            target -= previous[a] / Decimal(first['leg_values'][a]['entry'])
        if target < 0 or not notionals[a]:
            raise Conflict('the initial purchase cannot already exceed the original quantity bound')
        scale = min(scale, target * prices[a] / notionals[a])
    return {a: amount * scale for a, amount in notionals.items()}


def _delayed_entry(full, first, scenario, assumption):
    """At one checkpoint, a revision changes the terminal value of *all* purchases, including the first."""
    required = {'move_pct', 'cost', 'second_cost'}
    if (not isinstance(assumption, dict) or not required <= assumption.keys()
            or assumption.keys() - required - {'revised_values', 'revision_basis', 'cap_original_quantity'}
            or type(assumption.get('cap_original_quantity', False)) is not bool):
        raise ValueError('use null for no fill, or move_pct, cost and second_cost, with optional revised_values')
    revised = assumption.get('revised_values', {})
    legs = full['leg_values']
    if not isinstance(revised, dict) or revised.keys() - legs.keys() or legs.keys() != first['leg_values'].keys():
        raise ValueError('reprice only original constituents at the common horizon')
    if revised:
        dec._text(assumption.get('revision_basis'), 'the new evidence behind terminal values at the same checkpoint')
    moves = assumption['move_pct']
    if not isinstance(moves, dict):
        moves = dict.fromkeys(legs, moves)
    if moves.keys() != legs.keys():
        raise ValueError('specify a common price move or one move for every asset')
    prices = {}
    for a in legs:
        move = dec._decimal(moves[a], 'assumed later price change', signed=True)
        if move <= -100:
            raise ValueError('the hypothetical price must remain positive')
        prices[a] = Decimal(legs[a]['entry']) * (1 + move / 100)
    name = scenario.lower()
    terminal = {a: dec._decimal(revised[a], 'revised unit value') if a in revised else Decimal(leg[name])
                for a, leg in legs.items()}
    from .trading_recovery import exit_cost
    fees = full.get('exit_terms')
    def immediate(row):
        invested = principal(row)
        final = {a: v * terminal[a] / Decimal(row['leg_values'][a]['entry']) for a, v in invested.items()}
        profit = sum(final.values()) - sum(invested.values()) - Decimal(row['estimated_cost'])
        return final, profit

    outright, today = immediate(full)
    bought, first_profit = immediate(first)
    now = today - (exit_cost(fees, outright) if fees else 0)
    early = first_profit - (exit_cost(fees, bought) if fees else 0)
    amount = Decimal(full['amount'])
    values = {'triggered': True, 'assumptions': assumption, 'now': dec._amount_text(now),
              'first_only': dec._amount_text(early), 'later_prices': {a: dec._amount_text(p) for a, p in prices.items()},
              'exit_basis': full.get('exit_assumption', 'BEFORE_EXIT_COST')}
    for route, fee, size, initial in (('wait', 'cost', amount, Decimal(0)),
                                      ('staged', 'second_cost', amount - Decimal(first['amount']), first_profit)):
        cost = dec._decimal(assumption[fee], 'assumed later entry cost')
        if cost >= size:
            raise ValueError('price the actual remaining order including its costs')
        held = first if route == 'staged' else None
        notional = _later_principal(full, held, size - cost, prices, assumption.get('cap_original_quantity'))
        later = {a: v * terminal[a] / prices[a] for a, v in notional.items()}
        proceeds = {a: v + (bought[a] if held else 0) for a, v in later.items()}
        closing = exit_cost(fees, proceeds) if fees else 0
        outcome = initial + sum(later.values()) - sum(notional.values()) - cost - closing
        idle = size - cost - sum(notional.values())
        if held:
            idle += Decimal(first['amount']) - sum(principal(first).values()) - Decimal(first['estimated_cost'])
        values[route + '_unspent'] = dec._amount_text(idle)
        values[route] = dec._amount_text(outcome)
        values[route + '_minus_now'] = dec._amount_text(outcome - now)
    return values


def compare_paths(cases, paths):
    """Price only, evidence only, joint revision or an untriggered order, with the same starting budget."""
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
        now = Decimal(full.get('net_after_exit', {}).get(name, full['outcomes'][name]))
        early = first.get('net_after_exit', {}).get(name, first['outcomes'][name])
        result = {'scenario': name, 'first_pct': first['pct'], 'basis': dec._text(path['basis'], 'path assumptions'),
                  'now': dec._amount_text(now), 'first_only': early,
                  'exit_basis': full.get('exit_assumption', 'BEFORE_EXIT_COST')}
        for key in ('wait_price', 'wait_evidence'):
            assumption = path[key]
            if assumption is None:  # no entry during this window
                result[key] = {'triggered': False, 'wait': '0', 'staged': early}
                continue
            result[key] = _delayed_entry(full, first, name, assumption)
        full.setdefault('entry_paths', []).append(result)


def protection(raw, price, feasible, choice, scenarios, *, ask=None):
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
        if role not in ('CONTINUATION', 'REBOUND', 'RETEST'):
            raise ValueError('use CONTINUATION, REBOUND or RETEST only for this protection window')
        if role in ('CONTINUATION', 'RETEST') and low is None:
            raise ValueError(role + ' requires the same contract low in protection.recent_low')
        if role == 'RETEST' and close != low:
            raise ValueError('RETEST exit_price must equal protection.recent_low (' + view['recent_low']
                             + '). Omit exit_price for this exact retest or reconsider the scenario')
        if role == 'CONTINUATION' and close >= min(low, price):
            raise ValueError('CONTINUATION exit_price must be below both protection.recent_low ('
                             + view['recent_low'] + ') and the contract price (' + dec._amount_text(price) + ')')
        if role == 'REBOUND' and close <= (ask if ask is not None else price):
            if ask is not None:
                raise Conflict('REBOUND exit_price must exceed the current ask (' + dec._amount_text(ask) + ')')
            raise ValueError('REBOUND exit_price must exceed the research price (' + dec._amount_text(price) + ')')
        if role in roles:
            raise ValueError('compare each named protection route once on the same window')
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

    def participate(row, rates, entry_cost):
        spent = principal(row)
        fee = dec._decimal(entry_cost, 'entry costs at the evaluated size')
        remainder = Decimal(row['amount']) - fee - sum(spent.values())
        if remainder < Decimal('-0.00000001'):
            raise Conflict('the repriced hypothetical order exceeds the original cash budget')
        return (sum(v * dec._return_percent(rates[k]) / 100 for k, v in spent.items())
                - fee + remainder * cash)

    entry_cost = data.get('entry_cost', case['estimated_cost'])
    now = participate(case, returns, entry_cost) - exit_cost
    wait = budget * cash
    diff = now - wait
    view = {'decision': group['decision'], 'selected_amount': group['amount'], 'compared_amount': case['amount'],
            'currency': group['currency'], 'price_basis': case['price_basis'], 'returns_pct': returns,
            'cash_pct': data['cash_pct'], 'entry_cost': entry_cost, 'exit_cost': data['exit_cost'],
            'participate': dec._amount_text(now), 'retain': dec._amount_text(wait),
            'waiting_missed_gain': dec._amount_text(max(Decimal(0), diff)),
            'waiting_avoided_loss': dec._amount_text(max(Decimal(0), -diff))}
    comparison = group.get('recovery', {}).get('comparison') or {}
    if group['decision'] == 'WAIT' and comparison.get('alternative_pct') == case['pct']:
        view.update(original_budget=case['amount'], selected_minus_alternative=dec._amount_text(-diff))
    elif group['decision'] == 'BUY' and group.get('planned_pct') == case['pct'] and comparison:
        other_pct = comparison['alternative_pct']
        if not Decimal(other_pct):
            view.update(original_budget=case['amount'], selected_minus_alternative=dec._amount_text(diff))
        else:
            other = _case(group, other_pct)
            if (not same_horizon(case, other) or any(
                    other['leg_values'][a]['entry'] != case['leg_values'][a]['entry'] for a in capital)):
                view['comparison_gap'] = 'DIFFERENT_ENTRY_OR_HORIZON'
            elif data.get('alternative_exit_cost') is None:
                view['comparison_gap'] = 'OTHER_SIZE_COST'
            else:
                # Unspent cash earns the same return for the same interval on both routes.
                alternative = (participate(other, returns, other['estimated_cost']) -
                               dec._decimal(data['alternative_exit_cost'], 'alternative exit costs'))
                extra = Decimal(other['amount']) - budget
                view.update(original_budget=dec._amount_text(max(budget, Decimal(other['amount']))),
                            alternative_amount=other['amount'], alternative_exit_cost=data['alternative_exit_cost'],
                            selected_minus_alternative=dec._amount_text(now - alternative + extra * cash))
    paths = data.get('price_paths') or {}
    for asset, leg in case.get('leg_values', {}).items():
        path = paths.get(asset) or {}
        observed = (path.get('exit') or {}).get('price')
        if not observed or path.get('unit') != leg.get('currency') or data.get('sampling'):
            continue
        estimate = {}
        if leg.get('base_method') == 'SUPPORTED_CENTRAL' and leg.get('base'):
            estimate['actual_minus_base'] = dec._amount_text(Decimal(observed) - Decimal(leg['base']))
        band = leg.get('ranges', {}).get('base')
        if band:
            error = Decimal(observed) - min(Decimal(band['high']), max(Decimal(band['low']), Decimal(observed)))
            estimate['outside_range_by'] = dec._amount_text(error)
        if estimate:
            view.setdefault('valuation_errors', {})[asset] = {**estimate, 'unit': path['unit']}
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
        if type(later.get('cap_original_quantity', False)) is not bool:
            raise ValueError('identify a same-quantity comparison explicitly')
        if later.get('cap_original_quantity'):
            observations = later.get('price_paths', {})
            if any((observations.get(a) or {}).get('unit') != case['leg_values'][a]['currency'] for a in capital):
                raise Conflict('use the original quoted units for a quantity limit')
            prices = {a: dec._decimal(observations[a]['entry']['price'], 'later unit price') for a in capital}
            spending = _later_principal(case, first, available - cost, prices, True)
        else:
            spending = {a: (available - cost) * Decimal(w) / 100 for a, w in group['weights'].items()}
        idle = available - cost - sum(spending.values())
        gain = sum(v * dec._return_percent(total[a]) / 100 for a, v in spending.items())
        if idle > Decimal('0.00000001'):
            gain += idle * dec._return_percent(later.get('cash_after_pct')) / 100
            view['later_unspent'] = dec._amount_text(idle)
        first_gain = Decimal(0)
        if first:
            rates = later.get('first_returns_pct')
            if rates is None and all(first['leg_values'][a]['entry'] == case['leg_values'][a]['entry'] for a in capital):
                rates = returns
            if not isinstance(rates, dict) or rates.keys() != capital.keys():
                raise Conflict('use the returns from the actual smaller first-order prices')
            first_gain = participate(first, rates, later.get('first_cost', first['estimated_cost']))
        outcome = (first_gain + available - cost + gain
                   - (budget - (Decimal(first['amount']) if first else 0))
                   - dec._decimal(later.get('exit_cost'), 'combined exit costs for the staged route'))
        view.update(later=later, later_net=dec._amount_text(outcome), later_minus_now=dec._amount_text(outcome - now))
    return view, case.get('horizon_days')


def _spot_review(objects, selected, data):
    from . import trading_portfolio
    direct = selected['object_id'] == trading_portfolio.OBJECT_ID
    portfolio = selected if direct else trading_portfolio.bound(objects, data.get('portfolio'))
    ref = dec.binding(portfolio)
    if (data.get('portfolio', ref) != ref or
            not direct and dec.binding(selected) not in portfolio['payload']['decisions'].values()):
        raise Conflict('the reviewed decision was not in this portfolio')
    asset = dec._text(data.get('asset'), 'original underlying exposure')
    discipline = portfolio['payload']['spot_discipline']
    choice = next((a for a in discipline['assessments'].values() if asset in a['assets']), None)
    if not choice or not direct and not any(
            asset in v.get('assets', []) for k, v in selected['payload']['market_inputs'].items()
            if k.startswith('valuation/')):
        raise Conflict('review a member that valued this holding')
    amount = dec._decimal(data.get('price'), 'dated spot comparison price')
    if not amount:
        raise ValueError('give a positive initial spot price')
    hold = amount * dec._return_percent(data.get('return_pct')) / 100
    view = {'portfolio': ref, 'asset': asset, 'decision': choice['decision'],
            'currency': dec._text(data.get('currency'), 'spot comparison currency'),
            'reduction': discipline.get('reductions', {}).get(asset),
            **{k: data.get(k) for k in ('price', 'sale_cost', 'return_pct', 'cash_pct')},
            'hold_per_unit': dec._amount_text(hold)}
    fee = None if direct and view['sale_cost'] is None else dec._decimal(view['sale_cost'], 'sale cost per unit')
    cash = None if direct and view['cash_pct'] is None else dec._return_percent(view['cash_pct'])
    if fee is not None and fee >= amount:
        raise ValueError('selling costs exceed the original proceeds')
    if fee is None or cash is None:
        view['cost_gap'] = dec._text(data.get('cost_gap'), 'missing disposal cost or matched cash return')
    else:
        cut = (amount - fee) * cash / 100 - fee
        view.update(reduce_per_unit=dec._amount_text(cut), reduce_minus_hold_per_unit=dec._amount_text(cut - hold))
        if direct:
            # A larger positive cash return on its own does not establish an avoided loss.
            selected_difference = cut - hold if choice['decision'] == 'REDUCE' else hold - cut
            view.update(selected_minus_alternative_per_unit=dec._amount_text(selected_difference),
                        avoided_loss_per_unit=dec._amount_text(max(0, min(cut, 0) - min(hold, 0))),
                        missed_gain_per_unit=dec._amount_text(max(0, max(hold, 0) - max(cut, 0))))
    return view, max(portfolio['known_ms'], portfolio['recorded_ms'])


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


def _taker_sensitivity(record, entry, outcome):
    """A flat account could open and close. Neither leg is an observed execution."""
    policy = record['payload']['policy']
    api = (policy.get('futures_refresh') or {}).get('readonly_api') or {}
    quote = api.get('commission_quote') or {}
    if (policy['position_status'] != 'ABSENT' or outcome['fees_slippage'] is not None
            or api.get('channel') != 'MACOS_KEYCHAIN' or api.get('symbol') != 'BTCUSDT'
            or quote.get('symbol') != 'BTCUSDT' or 'gap' in quote or 'taker_bps' not in quote
            or millis(quote['as_of']) > record['known_ms']):
        return {}
    turnover = Decimal(entry) + Decimal(outcome['exit_price'])
    cost = turnover * Decimal(quote['taker_bps']) / 10000
    result = {'as_of': quote['as_of'], 'taker_bps': quote['taker_bps'],
              'round_trip_fee_per_btc': dec._amount_text(cost)}
    if outcome['funding'] is not None:
        left = Decimal(outcome['gross_per_btc']) + Decimal(outcome['funding']) - cost
        result['before_slippage_per_btc'] = dec._amount_text(left)
        if left >= 0:
            result['break_even_slippage_bps_per_side'] = dec._amount_text(10000 * left / turnover)
    return {'taker_fee_sensitivity': result}


def _hedge_spot_comparison(view, supplied):
    """Per BTC, compare keeping spot, selling to cash at par and keeping the same risk unit hedged."""
    samples = view['samples']
    spot = samples.get('spot')
    change = dec._decimal(supplied, 'spot change per BTC', signed=True) if supplied is not None else None
    if spot is not None:
        if 'gap' in spot:
            if change is not None:
                raise Conflict('spot trades are not verified for the original hedge window')
            view['spot_comparison'] = spot
            return
        entry, exit_price = (Decimal(spot[k]['price']) for k in ('entry', 'exit'))
        if change is not None and change != exit_price - entry:
            raise Conflict('the spot change differs from the paired BTCUSDT observations')
        change = exit_price - entry
        basis = Decimal(view['entry']) - entry
        final_basis = Decimal(view['exit_price']) - exit_price
        comparison = view['spot_comparison'] = {
            'price_basis': 'PUBLIC_TRADE_PROXY', 'unit': 'USDT/BTC',
            'spot_change': dec._amount_text(change), 'entry_basis': dec._amount_text(basis),
            'exit_basis': dec._amount_text(final_basis), 'basis_change': dec._amount_text(final_basis - basis),
            'sell_minus_hold_before_sale_cost': dec._amount_text(-change)}
        for k in ('entry', 'exit'):
            comparison[k] = {'price': spot[k]['price'], 'at': spot[k]['at'], 'distance_ms': spot[k]['distance_ms'],
                             'spot_minus_perp_ms': millis(spot[k]['at']) - millis(samples[k]['at'])}
        # Selling or keeping an unhedged unit assumes an existing short is covered now.
        # Only the future-versus-immediate cover cost belongs to the retained hedge.
        if view['position_status'] == 'ABSENT':
            effect, mode = view['net_per_btc'], 'NEW_SHORT'
            if effect is None:
                effect = view.get('taker_fee_sensitivity', {}).get('before_slippage_per_btc')
                mode = 'NEW_SHORT_BEFORE_SLIPPAGE'
        elif view['position_status'] == 'PRESENT':
            effect, mode = view.get('hold_minus_cover'), 'KEEP_VS_COVER'
        else:
            effect = None
        if effect is not None:
            combined = change + Decimal(effect)
            comparison.update(hedge_basis=mode, spot_with_hedge=dec._amount_text(combined),
                              sell_minus_hedged_before_sale_cost=dec._amount_text(-combined))
    if change is not None:
        # Preserve the original unit fields for older observations. A fee sensitivity is not a net result.
        view.update(spot_change=dec._amount_text(change), with_short_per_btc=(
            dec._amount_text(change + Decimal(view['net_per_btc'])) if view['net_per_btc'] is not None else None))


def review(objects, record, condition, data, known, *, evidence=()):
    """Score the original recommendation, never infer the investor's execution from a later price."""
    if record['kind'] != 'PLAN' or not data.get('start_at') or not data.get('end_at'):
        raise ValueError('bind an original personal plan and its comparison window')
    payload = record['payload']
    result = payload.get('result', {})
    start, end = millis(data['start_at']), millis(data['end_at'])
    from . import trading_outcomes as outcomes, trading_portfolio
    anchor = outcomes.evaluation_start(objects, record, data, known)
    origin = anchor['eligible_ms']
    deadline = condition.get('observation_end') or condition.get('review_at')
    due = millis(deadline) if deadline else None
    kind = data.get('kind', 'MONTHLY')
    sampling = data.get('sampling')
    direct = record['object_id'] == trading_portfolio.OBJECT_ID
    if direct and (kind != 'SPOT' or condition['asset'] != data.get('asset')
                   or condition['currency'] != data.get('currency')):
        raise Conflict('the measured holding must match the original portfolio asset and currency')
    if sampling is not None and (
            not direct and kind not in ('MONTHLY', 'TOPUP') or sampling not in ('FUND_SESSION', 'SPOT_TRADES')
            or start != origin or data.get('net_returns') or 'portfolio_indices' in data):
        raise Conflict('a sampled benchmark starts at original eligibility and excludes assumed net prices and drawdowns')
    if kind != 'HEDGE':
        if kind == 'TOPUP':
            mandate = result.get('topup', {}).get('groups', {}).get(data.get('basket'), {})
        elif kind == 'SPOT':
            mandate = {'weights': [dec._text(data.get('asset'), 'original underlying exposure')],
                       'currency': data.get('currency')}
        else:
            mandate = payload['policy']
        assets = mandate.get('weights', {})
        if sampling:
            mode, paths, rates = outcomes.sampled_returns(objects.db, data.get('price_paths'), assets, evidence,
                                                           known, start, end, mandate.get('currency'))
            if mode != sampling or (kind == 'TOPUP' and 'entry_cost' not in data):
                raise Conflict('use the sampling method of this basket and state the assumed entry costs')
            data = {**data, 'price_paths': paths}
        else:
            rates = outcomes.dated_returns(objects.db, data, assets, evidence, known, start, end)
        data = {**data, 'returns_pct': rates}
    if kind == 'TOPUP':
        group = result.get('topup', {}).get('groups', {}).get(data.get('basket'))
        if not group or condition['id'] not in group.get('recovery', {}).get('condition_ids', ()):
            raise Conflict('review the original condition of the selected basket')
        later = data.get('later')
        if later is not None:
            later = dict(later)
            if sampling:
                if 'first_price_paths' in later or 'first_returns_pct' in later:
                    raise Conflict('use the same original samples for the first tranche')
                mode, paths, delayed = outcomes.sampled_returns(objects.db, later.get('price_paths'), assets, evidence,
                                                                 known, millis(later['at']), end, group['currency'])
                if mode != sampling or any(paths[a]['exit'] != data['price_paths'][a]['exit'] or
                        paths[a].get('fund_history') != data['price_paths'][a].get('fund_history') for a in assets):
                    raise Conflict('compare both routes against identical terminal samples')
                later.update(price_paths=paths, returns_pct=delayed)
                if later.get('first_pct') is not None:
                    later['first_returns_pct'] = rates
            else:
                later['returns_pct'] = outcomes.dated_returns(objects.db, later, assets, evidence, known, millis(later['at']), end)
                if later.get('first_price_paths'):
                    later['first_returns_pct'] = outcomes.dated_returns(objects.db, {'price_paths': later['first_price_paths']},
                                                                       assets, evidence, known, start, end)
                elif 'first_returns_pct' in later:
                    raise ValueError('bind different first-order returns to first_price_paths')
            if result['topup'].get('decision_version') == 3:
                for paths in (later['price_paths'], later.get('first_price_paths') or {}):
                    if any(path.get('unit') != data['price_paths'][a].get('unit')
                           or path['exit'] != data['price_paths'][a]['exit'] for a, path in paths.items()):
                        raise Conflict('all alternatives must end at the same observed prices in the same units')
            data['later'] = later
        view, days = _topup_review(group, data, start, end)
        case = _case(group, data['pct'])
        view.update(basket=data['basket'], pct=case['pct'], horizon_days=days)
        due = outcomes.topup_end(record, case)
        if result['topup'].get('decision_version') == 3:
            # Only the original condition can activate the deferred route. A later low is not a signal.
            check = dec._condition_check(objects, record, condition,
                                         at=later['at'] if later else outcomes.timestamp(end), versions={})
            resolved = check.get('review') or {}
            if later is not None:
                if (resolved.get('outcome') != 'SUPPORTED' or not check.get('reviewed_ms') or check['pending']
                        or resolved.get('impact') == 'REVISE'
                        or not start < check['reviewed_ms'] <= millis(later['at'])
                        or check.get('review_ref') != later.get('trigger_review')):
                    view['later_status'] = 'HYPOTHETICAL_UNVERIFIED_TRIGGER'
                    view['unverified_route'] = {k: view.pop(k) for k in (
                        'later', 'later_net', 'later_minus_now', 'later_unspent') if k in view}
                else:
                    view['later_status'] = 'AFTER_CONFIRMED_CONDITION'
            elif resolved.get('outcome') == 'NOT_TRIGGERED' and not check['pending'] and end == due:
                view.update(later_status='RETAINED_CASH', later_net=view['retain'],
                            later_minus_now=dec._amount_text(Decimal(view['retain']) - Decimal(view['participate'])))
                if data.get('first_pct') is not None:
                    first = _case(group, data['first_pct'])
                    if (not same_horizon(case, first) or Decimal(first['amount']) >= Decimal(case['amount'])
                            or any(first['leg_values'][a]['entry'] != leg['entry']
                                   for a, leg in case['leg_values'].items())):
                        raise Conflict('the unfilled second tranche must use the original smaller entry and horizon')
                    partial, _ = _topup_review(group, {**data, 'pct': first['pct'],
                        'entry_cost': data.get('first_cost', first['estimated_cost']),
                        'exit_cost': data['first_exit_cost']}, start, end)
                    reserve = Decimal(case['amount']) - Decimal(first['amount'])
                    view['staged_unfilled'] = dec._amount_text(Decimal(partial['participate'])
                        + reserve * dec._return_percent(data['cash_pct']) / 100)
            else:
                view['later_status'] = 'NO_VERIFIED_ROUTE'
    elif (kind == 'HEDGE' and payload['subject'] == dec.POSITION_SUBJECT
          and payload['policy'].get('kind') == 'POSITION' and result.get('unit_assessment')):
        unit = result['unit_assessment']
        due = outcomes.hedge_end(result, condition)
        samples = outcomes.hedge_sample(objects.db, record, data, anchor, due, condition['id'], known, evidence)
        values = {k: data.get(k) for k in ('exit_price', 'fees_slippage', 'funding', 'hold_cost_difference')}
        entry = samples['entry']['price']
        outcome, = dec.hedge_scenarios(Decimal(entry), [{'case': 'OBSERVED', **values}])
        view = {'decision': result['decision'], 'position_status': payload['policy']['position_status'],
                'horizon': unit['horizon'], 'entry': entry, 'currency': 'USDT', **outcome,
                'research_reference': unit.get('research_price', unit['current_price']),
                'decision_quote': unit.get('decision_quote'), 'sample_digest': data['sample_digest'],
                'samples': samples, 'price_basis': 'PUBLIC_TRADE_PROXY'}
        view['entry_minus_research'] = dec._amount_text(Decimal(entry) - Decimal(view['research_reference']))
        view.update(_taker_sensitivity(record, entry, outcome))
        if data.get('hold_cost_difference') is not None and data.get('funding') is not None:
            view['hold_minus_cover'] = dec._amount_text(
                Decimal(outcome['gross_per_btc']) + Decimal(outcome['funding']) - Decimal(outcome['hold_cost_difference']))
        _hedge_spot_comparison(view, data.get('spot_change'))
    elif kind == 'SPOT':
        asset = data['asset']
        path = data['price_paths'][asset]
        if direct and (sampling == 'FUND_SESSION' and condition['currency'] != 'USD'
                       or path.get('unit') != ('USD_ADJUSTED' if sampling == 'FUND_SESSION' else condition['currency'])):
            raise Conflict('use the original holding valuation unit for the price and sale cost')
        data.update(return_pct=rates[asset], price=path['entry']['price'])
        view, adopted = _spot_review(objects, record, data)
        origin = max(origin, adopted)
    elif kind == 'MONTHLY':
        checkpoint = (result.get('comparison_at_price') or {}).get('checkpoint')
        if not checkpoint:
            raise Conflict('no original monthly investment checkpoint; the plan-date review is not a return horizon')
        due = millis(checkpoint)
        view = dec._realized_comparison(record, data, known)
    else:
        raise ValueError('select MONTHLY, TOPUP, HEDGE or SPOT for a matching personal plan')
    if start < origin or not start < end <= known or not due or end > due:
        raise Conflict('use a price after formation or delivery without extending the original horizon')
    if sampling:
        if end != due:
            raise Conflict('sample the whole original window without moving the deadline to a trading day')
        if 'price_basis' in view:
            view['decision_price_basis'] = view['price_basis']
        view['price_basis'] = sampling + '_PROXY'
        view['sampling'] = sampling
        view['cost_basis'] = dec._text(data.get('cost_basis'), 'state costs, rights and currency limitations of this proxy')
    if kind != 'HEDGE':
        view['price_paths'] = data['price_paths']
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
    return {**view, **anchor, 'kind': kind, 'target': dec.binding(record), 'condition_id': condition['id'],
            'start_at': data['start_at'], 'end_at': data['end_at'], 'original_review_at': condition['review_at'],
            'due_ms': due, 'interim': end < due, 'hypothetical': True,
            'basis': dec._text(data.get('basis'), 'observed prices, timing, return and cost assumptions')}


def _direct_purchase(case, assets, unit):
    """Reuse the actual measured size, net of fees paid in the received tokens."""
    charges = case.get('charges') or {}
    rates = charges.get('received_fees') or {}
    space = (case.get('capacity') or {}).get('settlement_room')
    if (case.get('price_basis') != 'OFFER' or not case.get('depth_covers_size')
            or case.get('execution_gaps') != {} or charges.get('conversion') or charges.get('funding_unit') != unit
            or (charges.get('fees_by_asset') or {}).keys() != assets.keys()
            or space is None or Decimal(space) < 0 or rates.keys() != assets.keys()):
        return
    legs = {}
    for a, fee in rates.items():
        fill = case.get('fills', {}).get(a, {})
        if (fee.get('scope') != 'MAIN' or not fill.get('covered') or fill.get('currency') != unit
                or not fee.get('net_quantity') or not fee.get('as_of')):
            return
        rate = Decimal(fee['rate_pct']) / 100
        net, spent = Decimal(fee['net_quantity']), Decimal(fill['notional'])
        if (not 0 <= rate < 1 or net != Decimal(fill['quantity']) * (1 - rate)
                or net <= 0 or spent <= 0 or Decimal(charges['fees_by_asset'][a]) != rate * spent):
            return
        legs[a] = (net, spent, rate)
    if sum(row[1] for row in legs.values()) <= Decimal(case['amount']):
        return legs


def _bid_result(assets, purchases, books, budget):
    """Value combined units once per symbol. Unmarketable fractions stay separate from proceeds."""
    from . import trading_entry as entry
    spent = buy_fee = sell_fee = proceeds = dust = Decimal(0)
    for a in assets:
        offer, step, rate = books[a]
        held = sum(path[a][0] for path in purchases)
        sellable = (held // step) * step
        fill = entry.quantity_fill(offer['filters'], [(Decimal(p), Decimal(q)) for p, q in offer['bids']],
                                   sellable, sell=True)
        if not fill['covered']:
            return {'gap': fill['gap'], 'asset': a}
        gross = Decimal(fill['notional'])
        spent += sum(path[a][1] for path in purchases)
        buy_fee += sum(path[a][1] * path[a][2] for path in purchases)
        sell_fee += gross * rate
        proceeds += gross * (1 - rate)
        dust += (held - sellable) * Decimal(offer['bids'][0][0])
    return {k: dec._amount_text(v) for k, v in {
        'spent': spent, 'retained': budget - spent, 'buy_fee': buy_fee, 'sell_fee': sell_fee,
        'proceeds': proceeds, 'dust_at_bid': dust, 'cash_change': proceeds - spent,
        'marked_change': proceeds - spent + dust}.items()}


def _replacement(assets, earlier, books, weights, budget):
    """How much would the previous net units cost at the new asks, including lot rounding?"""
    from decimal import ROUND_CEILING
    from . import trading_entry as entry
    extra, excess = {}, {}
    debit = limit = before = Decimal(0)
    for a in assets:
        offer, step, rate = books[a]
        net, paid, _ = earlier[a]
        quantity = (net / (step * (1 - rate))).to_integral_value(rounding=ROUND_CEILING) * step
        fill = entry.quantity_fill(offer['filters'], [(Decimal(p), Decimal(q)) for p, q in offer['asks']], quantity)
        if not fill['covered']:
            return {'gap': fill['gap'], 'asset': a}
        added = quantity * (1 - rate) - net
        if added:
            extra[a] = dec._amount_text(added)
        debit += Decimal(fill['notional'])
        reserve = quantity * Decimal(fill['worst_ask'])
        target = budget * Decimal(str(weights[a])) / 100
        if reserve > target:
            excess[a] = dec._amount_text(reserve - target)
        limit += reserve
        before += paid
    return {'debit': dec._amount_text(debit), 'limit_cash': dec._amount_text(limit),
            'over_weight_budget': excess,
            'change': dec._amount_text(debit - before), 'extra_quantity': extra}


def observed_wait(cases, quotes, basket, group, basis, previous):
    """Compare consecutive decision books at one checkpoint. Never infer a fill, evidence trigger or user return."""
    from . import trading_entry as entry
    if (not previous or not cases or not basis or dec.assessment_gap(previous['payload'])
            or not previous['payload']['result'].get('valid_until')
            or millis(previous['payload']['result']['valid_until']) <= millis()):
        return
    payload = previous['payload']
    prior = payload.get('result', {}).get('topup', {}).get('groups', {}).get(group, {})
    unit, weights = basket['currency'], basket['weights']
    if (payload.get('policy', {}).get('basis') != basis or prior.get('weights') != weights
            or prior.get('currency') != unit or prior.get('decision') not in ('UNRESOLVED', 'WAIT', 'BUY')
            or (prior.get('book_sources') or {}).keys() != weights.keys() or quotes.keys() != weights.keys()):
        return
    old = {Decimal(c['amount']): c for c in prior.get('cases', [])}
    if not old:
        return
    by_amount = {Decimal(c['amount']): c for c in cases}
    basis_case = min(cases, key=lambda c: Decimal(c['amount']))
    comparisons = basis_case.setdefault('research_only', {}).setdefault('previous_budgets', [])
    template = next(((c, legs) for c in cases if (legs := _direct_purchase(c, weights, unit))), None)
    for budget, full in old.items():
        earlier = _direct_purchase(full, weights, unit)
        result = {'previous': {k: previous[k] for k in ('object_id', 'version')},
                  'previous_known_ms': previous['known_ms'],
                  'budget': full['amount'], 'currency': unit, 'previous_action': prior['decision'],
                  'basis': 'ADJACENT_BOOK_ONLY', 'trigger_verified': False}
        comparisons.append(result)
        if (not earlier or not full.get('price_as_of') or full['price_as_of'].keys() != weights.keys()
                or any(type(t) is not int or not 0 < t <= previous['known_ms'] for t in full['price_as_of'].values())):
            result['gap'] = 'ORIGINAL_COST_OR_EXECUTION'
            continue
        if not template:
            result['gap'] = 'CURRENT_COST_OR_EXECUTION'
            continue
        current, example = template
        capacity = current['capacity']
        if budget > Decimal(current['amount']) + min(Decimal(capacity['settlement_room']), Decimal(capacity['after_reserves'])):
            result['gap'] = 'ORIGINAL_BUDGET_NO_LONGER_AVAILABLE'
            continue
        later, books = {}, {}
        for a, row in quotes.items():
            offer = row['offer']
            step = Decimal(offer.get('filters', {}).get('LOT_SIZE', {}).get('stepSize', '0'))
            if (step <= 0 or offer.get('currency') != unit or offer.get('asset') != a
                    or not offer.get('asks') or not offer.get('bids')
                    or any(Decimal(p) <= 0 for p, _ in offer['bids'])
                    or Decimal(offer['bids'][0][0]) >= Decimal(offer['asks'][0][0])
                    or not offer.get('source') or offer['source'] == prior['book_sources'][a]
                    or offer['observed_ms'] <= previous['recorded_ms']):
                result.update(gap='REQUIRE_LATER_TWO_SIDED_BOOK', asset=a)
                break
            rate = example[a][2]
            books[a] = offer, step, rate
            fill = entry.order_fill(offer, budget, weights[a], {}, unit)
            if not fill['covered']:
                result.update(gap=fill['gap'], asset=a)
                break
            later[a] = (Decimal(fill['quantity']) * (1 - rate), Decimal(fill['notional']), rate)
        if result.get('gap'):
            continue
        if sum(v[1] for v in later.values()) > budget:
            result['gap'] = 'INSUFFICIENT_BUDGET'
            continue
        before = set(full['valuation_gaps'])
        result.update(previous_book_ms=full['price_as_of'], current_book_ms=current['price_as_of'],
                      previous_gaps=sorted(before), current_gaps=sorted(current['valuation_gaps']),
                      original_size_in_current_cases=budget in by_amount,
                      exit_fee='CURRENT_TAKER_RATE', retain_cash_change='0')
        routes = {'earlier': [earlier], 'later': [later]}
        smaller = max((n for n in old if 0 < n < budget), default=None)
        first = _direct_purchase(old[smaller], weights, unit) if smaller else None
        if first and old[smaller].get('price_as_of') == full.get('price_as_of'):
            result['first_budget'] = dec._amount_text(smaller)
            routes['first_only'] = [first]
            second = {}
            for a, (offer, _, rate) in books.items():
                fill = entry.order_fill(offer, budget - smaller, weights[a], {}, unit)
                if not fill['covered']:
                    result['second_gap'] = {'asset': a, 'gap': fill['gap']}
                    break
                second[a] = (Decimal(fill['quantity']) * (1 - rate), Decimal(fill['notional']), rate)
            else:
                routes['staged'] = [first, second]
        subsets = {'whole': sorted(weights)}
        if before and weights.keys() - before:
            subsets['previously_valued'] = sorted(weights.keys() - before)
        for key, assets in subsets.items():
            result[key] = {'assets': assets, 'replacement': _replacement(assets, earlier, books, weights, budget),
                           **{name: _bid_result(assets, path, books, budget) for name, path in routes.items()}}
        if budget in by_amount:
            by_amount[budget].setdefault('research_only', {})['observed_wait'] = result
