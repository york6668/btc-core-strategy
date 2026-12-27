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
    if not isinstance(raw, dict) or raw.get('measure') not in ('PRODUCT_PRICE', 'ECONOMIC_VALUE', 'MARKET_CONDITION'):
        raise ValueError('define the basket entry using an actual product price or a test of its economic value')
    is_price = raw['measure'] == 'PRODUCT_PRICE'
    is_condition = raw['measure'] == 'MARKET_CONDITION'
    keys = {'measure', 'asset', 'source', 'quote', 'criterion'} | (
        {'currency', 'ceiling'} if is_price else {'condition_id', 'origin'} if is_condition else {'test'})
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


def payment_match(event, key, item):
    """Only a direct client order reference or a confirmed operations record can allocate a debit."""
    direct = event.get('recommendation')
    client = event.get('client_ref')
    tags = {fingerprint(key.encode())}
    if item.get('client_tags'):
        tag = item['client_tags'].get(event.get('asset'))
        if tag:
            tags.add(fingerprint(tag.encode()))
    if direct:
        return direct == key and (not client or client in tags or event.get('confirmed_operation') is True)
    return client is not None and client in tags


def settlement_refs(funds, issued, prior, additions=None):
    assignments = {key: list(refs) for key, refs in prior.items()}
    for key, refs in (additions or {}).items():
        if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs) or len(refs) != len(set(refs)):
            raise ValueError('name actual account receipt IDs assigned to an issued tranche')
        if not set(assignments.get(key, ())).issubset(refs):
            raise Conflict('retain the cash receipts already reconciled to this tranche')
        assignments[key] = list(refs)
    for reference, event in funds.get('cash_events', {}).items():
        if event['kind'] != 'SPEND' or not event.get('active', True):
            continue
        matches = [key for key, item in issued.items() if payment_match(event, key, item)]
        if len(matches) == 1:
            refs = assignments.setdefault(matches[0], [])
            if reference not in refs:
                refs.append(reference)
    return assignments


def _checked_debits(funds, issued, assignments, *, blocked=(), strict=()):
    """Isolate conflicting old references. Only explicitly linked, reflected debits settle an advice."""
    if set(assignments) - issued.keys():
        raise Conflict('retain the issued recommendation for each attributed cash receipt')
    claims = {}
    for key, references in assignments.items():
        for ref in references:
            claims.setdefault(ref, []).append(key)
    paid, disputed = {}, {}
    for key, item in issued.items():
        unit = item.get('funding_unit', item['currency'])
        if unit not in STABLECOINS:
            raise Conflict('issued basket must settle in the shared stablecoins')
        paid[key], disputed[key] = {}, {}
        for ref in assignments.get(key, ()):
            event = funds.get('cash_events', {}).get(ref)
            if (ref in blocked or len(claims[ref]) != 1 or not event or event.get('reconcile_gap')
                    or event['kind'] != 'SPEND' or event['currency'] != unit or not payment_match(event, key, item)
                    or not event.get('active', True) or event['asset'] not in item.get('weights', {})
                    or not item.get('issued_at') or millis(event['settles_at']) < millis(item['issued_at'])
                    or Decimal(event['quantity']) <= 0):
                if (key, ref) in strict:
                    raise Conflict('bind a distinct completed stablecoin debit for this issued basket')
                disputed[key][ref] = event.get('disputed_amount', event['quantity']) if event else None
                continue
            as_of = funds.get('cash_sources', {}).get(unit, {}).get('spot_as_of')
            if not as_of and 'spot_settlement' not in funds:
                as_of = funds.get('eligible_as_of', {}).get(unit)
            if as_of and millis(as_of) >= millis(event['settles_at']):
                paid[key][ref] = event['quantity']
            else:
                disputed[key][ref] = event['quantity']
    return paid, disputed


def settled_amounts(funds, issued, assignments, *, cap_at_advice=False):
    """Legacy fixed-budget contracts reject any invalid assignment."""
    strict = {(key, ref) for key, refs in assignments.items() for ref in refs}
    paid, _ = _checked_debits(funds, issued, assignments, strict=strict)
    result = {}
    for key, item in issued.items():
        amount = Decimal(item['amount'])
        settled = sum(map(Decimal, paid[key].values()), Decimal(0))
        if settled > amount and not cap_at_advice:
            raise Conflict('the attributed debits exceed this recommendation')
        result[key] = min(amount, settled)
    return result


def _orders(funds, key, item, seen, unlinked=None):
    """A tag identifies the order. Only a matching total of actual locks proves a cash deduction."""
    unit = item.get('funding_unit', item['currency'])
    account = funds.get('spot_settlement', {})
    source = funds.get('cash_sources', {}).get(unit, {})
    opened = account.get('open', {})
    pending = reflected = uncertain = total = Decimal(0)
    orders_only = account.get('orders_only') is True
    balance_time = source.get('spot_as_of') if orders_only else account.get('wallets_as_of')
    if ('rows' not in opened or opened.get('gap') or not source.get('spot_as_of')
            or source.get('spot_locked') is None or not balance_time or not item.get('issued_at')):
        return 'PENDING_CURRENT_CHECK', pending, reflected, uncertain
    start = millis(item['issued_at'])
    end = millis(item.get('reserve_until') or opened['as_of'])
    candidates = {}
    for ref, order in opened['rows'].items():
        if order['side'] != 'BUY' or not order['symbol'].endswith(unit):
            continue
        if order.get('open_quote') is None:
            return 'UNPRICED_ORDER', pending, Decimal(0), uncertain
        left = Decimal(order['open_quote'])
        total += left
        asset = order['symbol'][:-len(unit)]
        if asset not in item['weights'] or millis(order['time']) < start:
            continue
        client = order.get('client_ref')
        reflected_in_cash = (millis(order['updated']) <= min(millis(source['spot_as_of']), millis(balance_time))
                             and order.get('standalone') is not False
                             and order['type'] in ('LIMIT', 'LIMIT_MAKER'))
        if not payment_match({**order, 'asset': asset}, key, item) or client in seen and seen[client] != key:
            if millis(order['time']) <= end and not seen.get(client):
                uncertain += left
                candidates[ref] = (left, reflected_in_cash)
            continue
        pending += left
        if reflected_in_cash:
            reflected += left
    locked = source['spot_locked'] if orders_only else account.get('locked', {}).get(unit)
    if locked is None or total != Decimal(source['spot_locked']) or total != Decimal(locked):
        return 'FREEZE_OR_TRANSFER_PENDING', pending, Decimal(0), uncertain
    if unlinked is not None:
        unlinked.update(candidates)
    if orders_only:
        # The named lock can already be in the balance. No assertion of
        # historical coverage, settlement, transfer status or expiry release.
        return 'HISTORY_GAP', pending, reflected, uncertain
    return None, pending, reflected, uncertain


def _release_check(funds, key, item, at, seen, disputed, unlinked):
    """Reconcile unused amounts against an overlapping post-expiry account observation."""
    unit = item.get('funding_unit', item['currency'])
    account = funds.get('spot_settlement', {})
    source = funds.get('cash_sources', {}).get(unit, {})
    gap, pending, reflected, unassigned = _orders(funds, key, item, seen, unlinked)
    expiry, issued = item.get('reserve_until'), item.get('issued_at')
    if not issued or not expiry:
        return 'NO_EXPLICIT_EXPIRY', pending, reflected, None
    if not item.get('spot_pairs') or set(item['spot_pairs']) != set(item['weights']):
        return 'PRODUCT_HISTORY_REQUIRED', pending, reflected, None
    pairs = set(item['spot_pairs'].values())
    if any(p != a + unit for a, p in item['spot_pairs'].items()):
        return 'FUNDING_ROUTE_NOT_RECONCILED', pending, reflected, None
    if gap:
        return gap, pending, reflected, None
    start, end = millis(issued), millis(expiry)
    latest = min(millis(t) for t in (source['spot_as_of'], account['open']['as_of'], account['wallets_as_of'], at))
    if latest < end:
        return 'PRE_ADVICE_BALANCE' if latest < start else 'LIVE', pending, reflected, None
    if (source.get('spot_recheck') or source.get('unpaired_earn') or source.get('funding_recheck')
            or account.get('in_transit', {}).get(unit) != '0'):
        return 'FREEZE_OR_TRANSFER_PENDING', pending, reflected, None
    for pair in pairs:
        coverage = account.get('coverage', {}).get(pair, {})
        if any(not any(millis(a) <= start and millis(b) >= latest for a, b in coverage.get(name, []))
               for name in ('spot.orders', 'spot.trades')):
            return 'HISTORY_GAP', pending, reflected, None
        if any(r.get('gap') and r['pair'] == pair and millis(r['until']) >= start
               for r in account.get('observed', ())):
            return 'HISTORY_GAP', pending, reflected, None
    if any(ref.split('/')[0] in pairs and millis(t) >= start for ref, t in account.get('unresolved', {}).items()):
        return 'ORDER_FILL_DIFFERENCE', pending, reflected, None
    for ref, event in funds.get('cash_events', {}).items():
        if (event['kind'] != 'SPEND' or not event.get('active', True) or event['currency'] != unit
                or event['asset'] not in item['weights'] or millis(event['settles_at']) < start):
            continue
        if millis(event['settles_at']) > millis(source['spot_as_of']):
            return 'BALANCE_BEFORE_FILL', pending, reflected, None
        if (millis(event['settles_at']) <= end and not payment_match(event, key, item)
                and not event.get('recommendation') and not seen.get(event.get('client_ref'))):
            disputed[ref] = event.get('disputed_amount', event['quantity'])
    if any(x is None for x in disputed.values()):
        return 'RECEIPT_MISSING', pending, reflected, None
    uncertain = unassigned + sum(map(Decimal, disputed.values()), Decimal(0))
    return 'DISPUTED' if uncertain else 'RECONCILED', pending, reflected, uncertain


def _shared_holds(claims, room, issued):
    """Bound disputed exposure once per receipt, without assigning any execution.

    Allocate possible loss to the higher-risk tranches first. Overlapping sets
    of receipts may need rerouting to cover the full, jointly possible amount.
    """
    from collections import defaultdict, deque

    def risk(key):
        entry = issued[key]
        loss = entry.get('adverse_change_usd')
        return (loss is not None, Decimal(loss or '0') / Decimal(entry['amount']), key)

    remaining, held = {}, defaultdict(dict)
    for entries in claims.values():
        for ref, value in entries.items():
            remaining[ref] = max(remaining.get(ref, Decimal(0)), value)
    result = {}
    for key in sorted(claims, key=risk):
        wanted = room[key]
        while wanted > 0:
            queue = deque([key])
            parent, seen = {key: None}, set()
            target = None
            while queue and target is None:
                current = queue.popleft()
                for ref in sorted(claims[current]):
                    if ref in seen:
                        continue
                    seen.add(ref)
                    if remaining[ref]:
                        target = (current, ref)
                        break
                    for other, value in held[ref].items():
                        if value and other not in parent:
                            parent[other] = (current, ref)
                            queue.append(other)
            if not target:
                break
            current, ref = target
            amount = min(wanted, remaining[ref])
            moves = [(current, ref, None)]
            while current != key:
                prior, via = parent[current]
                amount = min(amount, held[via][current])
                moves.append((prior, via, current))
                current = prior
            for owner, source, previous in moves:
                if previous is not None:
                    held[source][previous] -= amount
                held[source][owner] = held[source].get(owner, Decimal(0)) + amount
            remaining[ref] -= amount
            wanted -= amount
        result[key] = room[key] - wanted
    return result


def reservations(funds, prior, at, additions=None):
    """One source for preview, reuse, scheduled decisions and combined adoption."""
    issued = {k: dict(v) for k, v in prior.get('issued', {}).items()}
    previous_refs = prior.get('settlements', {})
    assignments = settlement_refs(funds, issued, previous_refs, additions)
    strict = {(k, ref) for k, refs in (additions or {}).items() for ref in refs
              if ref not in previous_refs.get(k, ())}
    blocked = set(funds.get('monthly_refs', ())) | set(funds.get('disputed_refs', ()))
    paid, conflicts = _checked_debits(funds, issued, assignments, blocked=blocked, strict=strict)
    tags = {fingerprint(k.encode()): k for k in funds.get('monthly_keys', ())}
    for key, item in issued.items():
        for tag in (key, *item.get('client_tags', {}).values()):
            tag_id = fingerprint(tag.encode())
            if tags.setdefault(tag_id, key) != key or key in funds.get('monthly_keys', ()):
                tags[tag_id] = None
    by_unit, rows, room, unpaid, frozen = {}, {}, {}, {}, {}
    for key, item in issued.items():
        previous = item.get('reconciliation') or {}
        amount = Decimal(item['amount'])
        disputed = conflicts[key]
        confirmed = paid[key]
        old = previous.get('settled_refs', {})
        # A subsequent partial snapshot cannot undo a previously proven debit.
        for ref, value in old.items():
            if ref not in funds.get('cash_events', {}) and ref not in blocked:
                confirmed[ref] = value
                disputed.pop(ref, None)
        settled = min(amount, sum(map(Decimal, confirmed.values()), Decimal(0)))
        if not old and not disputed:
            settled = max(settled, Decimal(previous.get('settled', '0')))
        unlinked = {}
        gap, orders, reflected, uncertain = _release_check(funds, key, item, at, tags, disputed, unlinked)
        remaining = max(Decimal(0), amount - settled)
        released = min(remaining, Decimal(previous.get('released', '0')))
        if uncertain is not None:
            released = max(Decimal(0), remaining - orders - uncertain)
        elif orders:
            released = min(released, max(Decimal(0), remaining - orders))
        outstanding = remaining - released
        reflected = min(outstanding, reflected)
        debit = outstanding - reflected
        row = rows[key] = {
            'status': gap, 'settled_refs': confirmed, 'disputed_refs': disputed,
            **{k: decisions._amount_text(v) for k, v in
               (('settled', settled), ('released', released), ('open', orders), ('reflected', reflected),
                ('outstanding', outstanding), ('deduct', debit))}}
        # A missing history window does not turn one previously identified
        # claim into several. Carry the identities, never the old lock credit.
        if uncertain is None and Decimal(previous.get('unassigned', '0')):
            for ref, value in previous.get('disputed_refs', {}).items():
                if ref not in confirmed and disputed.get(ref) is None:
                    disputed[ref] = value
            old_orders = previous.get('disputed_orders', {})
            unlinked = {ref: (Decimal(value), unlinked.get(ref) == (Decimal(value), True))
                        for ref, value in old_orders.items()}
            evidenced = sum((Decimal(x) for x in disputed.values() if x), Decimal(0))
            evidenced += sum((x for x, _ in unlinked.values()), Decimal(0))
            uncertain = min(Decimal(previous['unassigned']), evidenced)
        if uncertain is not None:
            possible = min(uncertain, max(Decimal(0), outstanding - orders))
            row['unassigned'] = decisions._amount_text(possible)
            if possible:
                room[key] = possible
                unpaid[key] = {('debit', ref): Decimal(value) for ref, value in disputed.items() if value}
                if unlinked:
                    row['disputed_orders'] = {ref: decisions._amount_text(value)
                                              for ref, (value, _) in unlinked.items()}
                frozen[key] = {}
                for ref, (value, reflected_in_cash) in unlinked.items():
                    group = frozen if reflected_in_cash else unpaid
                    group[key][('order', ref)] = value
        if previous and (Decimal(previous['released']) > released or Decimal(previous['settled']) > settled):
            row['review'] = 'LATE_EXECUTION_OR_ORDER'
    # A possible claim stays visible on each affected batch. It is neither a
    # payment nor an automatic release. Reserve cash and stress only once.
    cash = _shared_holds(unpaid, room, issued)
    # A frozen order may be specific to a batch that also shares a debit with
    # another batch. Re-route the debit for the gross risk bound independently.
    gross = _shared_holds({k: {**unpaid[k], **frozen[k]} for k in room}, room, issued) if any(frozen.values()) else cash
    for key, row in rows.items():
        item = issued[key]
        previous = item.get('reconciliation') or {}
        if key in room:
            shared = room[key] - gross[key]
            if shared:
                row['shared_hold_elsewhere'] = decisions._amount_text(shared)
            row['reflected'] = decisions._amount_text(Decimal(row['reflected']) + gross[key] - cash[key])
            row['deduct'] = decisions._amount_text(Decimal(row['deduct']) - room[key] + cash[key])
        unit = item.get('funding_unit', item['currency'])
        by_unit[unit] = by_unit.get(unit, Decimal(0)) + Decimal(row['deduct'])
        if (not previous or any(previous.get(k) != v for k, v in row.items())
                or previous.get('shared_hold_elsewhere') != row.get('shared_hold_elsewhere')):
            row.update(assessed_at=at, evidence=funds.get('ledger'))
            item['reconciliation'] = row
    return issued, assignments, by_unit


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


def held_group_change(group, estimates, horizon, fx, days=None, scenario='adverse'):
    """Forward price exposure is independent of historical acquisition costs."""
    from .trading_accounts import COMMON_EXPOSURES
    total, covered, gaps, proxies, changes = Decimal(0), [], [], {}, {}
    def terminal(asset):
        estimate = estimates.get(asset, {})
        unit = estimate.get('currency')
        rate = '1' if unit == 'USD' else (fx.get(unit) or {}).get('price_usd')
        matched = (estimate.get('horizon') == horizon or '检查点 ' + str(estimate.get('checkpoint')) == horizon
                   or days and estimate.get('horizon_days') == days)
        return Decimal(estimate[scenario]) * Decimal(rate) if horizon and matched and rate and scenario in estimate else None
    for asset, row in group.items():
        quantity, mark = row.get('quantity'), row.get('price_usd')
        if quantity is not None and not Decimal(quantity):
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
        changes[asset] = decisions._amount_text(change)
        total += change
        covered.append(asset)
    return {'known_change_usd': decisions._amount_text(total) if covered or not gaps else None,
            'change_usd': decisions._amount_text(total) if not gaps else None,
            'covered_assets': covered, 'change_by_asset_usd': changes, 'gaps': gaps, 'index_proxies': proxies,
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
    existing_downside, held_gaps, proxies = held_group_downside(group, estimates, horizon, funds.get('valuation_fx', {}), days)
    forward = held_group_change(group, estimates, horizon, funds.get('valuation_fx', {}), days)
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


def joint_sizing_text(db, conclusion, records, prior_refs):
    """Keep decision-bearing sentences when a funded basket loses to cash at both sizes."""
    from .entities import Entities
    monthly = [row['payload'] for row in records.values() if row['payload']['policy']['kind'] == 'MONTHLY']
    if any(m['result']['decision'] != 'CONTINUE' or m['result'].get('amount') != m['policy'].get('budget')
           or m['result'].get('account_constraint') for m in monthly):
        return conclusion
    for subject, row in records.items():
        choice = row['payload']['result']
        review = choice.get('size_review')
        if not review or choice['decision'] != 'WAIT' or review.get('decisive_factor') not in (None, 'NET_RETURN'):
            continue
        order = review.get('cash_order') or cash_order(review['scenarios'])
        if set(order.values()) != {'BEHIND'} or not all(path == [] for path in funding_paths(review)):
            continue
        original = sentences(conclusion)
        kept = []
        for line in original:
            currencies = 'USDC' in line.upper() and 'USDT' in line.upper()
            conversion = re.search(r'(?<![\d.])1\s*[:：∶]\s*1(?![\d.])|一比一|按面[额值]|等值合[计并]', line)
            alternatives = ('分别' in line and len(order) > 1 and re.search(r'补仓|补\s*\d|整组|提前投入', line)
                            and re.search(r'收益|净补偿|差额', line) and
                            all(re.search(r'(?<![\d.])' + re.escape(a) + r'(?![\d.])', line) for a in order))
            refreshed = re.fullmatch(r'(?:主账户|钱包|现货账户|账户)(?:现货|余额|资产)?\s*'
                                     r'(?:[\d/:\-\s]+(?:JST|UTC))?\s*(?:已同步|已核对|已核实)[。.]?', line, re.I)
            if not ((currencies and conversion) or alternatives or refreshed):
                kept.append(line)
        if kept == original:
            continue
        prior = prior_refs.get(subject)
        if prior:
            former = Entities(db).get(prior['kind'], prior['object_id'], version=prior['version'])
            old = (former or {}).get('payload', {}).get('result', {}).get('size_review')
            if old and decisions.binding(former) == prior and any(path != [] for path in funding_paths(old)):
                continue
        if not any(re.search(r'等|补\s*0|暂缓', line) for line in kept):
            kept.insert(0, summary(choice))
        conclusion = ' '.join(kept)
    return conclusion


def check_joint_sizing(db, conclusion, records, prior_refs):
    from .trading_recovery import review_criteria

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
            if any(''.join(text.split()) in switches
                   for text in review_criteria(result['conditions'], recovery['condition_ids'])):
                copied.append(f'{basket}.condition_ids (criterion)')
    if copied:
        raise Conflict('explain the extra tranche’s own price, evidence and cost of waiting independently '
                       'of the scheduled contribution switch_when in ' + ', '.join(copied))
    if joint_sizing_text(db, conclusion, records, prior_refs) != conclusion:
        raise Conflict('the monthly choices and all compared sizes are funded. Give the joint action and the '
                       'decisive net return versus cash. Keep the routine stablecoin conversion and each '
                       'alternative dollar result in the bound account and sizing assessment')


def size_review(funds, basket, tranche, terms, outstanding, at, authored, chosen, comparison=None, settled=Decimal(0),
                *, quote_amount=None):
    if not isinstance(authored, dict):
        raise ValueError('provide the decisive sizing reason and observable reconsider_when')
    assumptions = dict(authored)
    if 0 < chosen < Decimal(tranche):
        assumptions.setdefault('reduced_amount', str(chosen))
        if Decimal(str(assumptions['reduced_amount'])) != chosen:
            raise ValueError('compare the selected reduced amount')
    result = compare_sizes(funds, basket, tranche, terms, outstanding, at, assumptions, comparison=comparison,
                           quote_amount=quote_amount if quote_amount is not None else chosen, settled=settled)
    if 'cash_order' in authored and authored['cash_order'] != result['cash_order']:
        raise Conflict('refresh the size comparison: the submitted order versus cash disagrees with the bound inputs')
    factor = authored.get('decisive_factor')
    if factor is not None and factor not in ('NET_RETURN', 'FUNDING', 'EXPOSURE', 'ENTRY', 'EVIDENCE'):
        raise ValueError('identify what determines this amount: NET_RETURN, FUNDING, EXPOSURE, ENTRY or EVIDENCE')
    if factor == 'FUNDING' and all(path == [] for path in funding_paths(result)):
        raise Conflict('the dated contributions remain funded at all three sizes')
    if factor == 'NET_RETURN' and set(result['cash_order'].values()) == {'UNKNOWN'}:
        raise Conflict('the bound inputs do not establish the relative net return')
    if factor:
        result['decisive_factor'] = factor
    reason = decisions._text(authored.get('reason'), 'which economic fact determines the amount')
    reconsider = decisions._text(authored.get('reconsider_when'), 'what observable change would change the amount')
    loss = authored.get('loss_effect')
    if loss is not None:
        loss = decisions._text(loss, 'effect of measured losses on the selected amount')
    for claim in (reason, loss):
        check_cash_claim(claim, result)
    return {**result, 'reason': reason, 'loss_effect': loss, 'reconsider_when': reconsider,
            'selected_amount': decisions._amount_text(chosen)}


def basket_valuations(selected, basket, funds=None):
    from .trading_accounts import risk_members
    assets = risk_members(basket['weights'], funds)
    return {k: v for k, v in sorted(selected.items()) if k.startswith('valuation/') and assets.intersection(v.get('assets', ()))}


def comparison_view(db, policy, selected, market, previous, at, request, *, run_ref):
    """Read the three alternatives from the same frozen market, watch and account used at adoption."""
    if policy['inputs'].get('sizing') == 'AVAILABLE_CASH_PERCENT':
        from . import trading_proportional
        return trading_proportional.preview(db, policy, selected, market, previous, at, request, run_ref)
    prior = (previous or {}).get('payload', {}).get('result', {}).get('topup', {})
    watch = prior.get('watch') or {}
    group = request.get('basket', watch.get('basket') or policy['inputs']['first_basket'])
    basket = policy['baskets'].get(group)
    if not basket:
        raise ValueError('compare an applicable whole basket')
    tranche = request.get('amount', watch.get('amount') or policy['inputs']['first_amount'])
    funds = (policy.get('account_view') or {}).get('planning_funds', {})
    if not funds.get('cost_account'):
        raise Conflict('the bound account has no cost and funding assessment')
    issued = prior.get('issued', {})
    assignments = settlement_refs(funds, issued, prior.get('settlements', {}), request.get('settlements'))
    reserve = reserve_total(prior.get('reserves', policy['inputs']['reserves']))
    cash = reserve_balances(funds, reserve, issued, assignments)
    earlier = {k: v for k, v in issued.items() if k != watch.get('id') or watch.get('basket') != group}
    others = reserve_balances(funds, reserve, earlier, {k: v for k, v in assignments.items() if k in earlier})
    refs = request.get('market_refs')
    if refs is not None:
        if not isinstance(refs, list) or not refs or any(k not in selected for k in refs):
            raise ValueError('use the frozen market inputs selected for this whole basket')
        selected = {k: selected[k] for k in refs}
    valuations = basket_valuations(selected, basket, funds)
    comparison = None
    quote_amount = decisions._decimal(request.get('comparison_amount', tranche), 'amount covered by the basket offers')
    if request.get('basket_comparison') is not None:
        comparison = trading_entry.basket_value(
            db, request['basket_comparison'], basket['weights'], selected, at, millis(prior['entry_recorded_at']) if watch else 0,
            {}, funds, basket['currency'], quote_amount, execution_basis={'market': market, 'run': run_ref}, require_positive=False)
    result = compare_sizes(funds, basket, tranche, valuations, others['outstanding'] + Decimal(funds['pool'].get('monthly_pending', '0')),
                           at, request, comparison=comparison, quote_amount=quote_amount, settled=cash['settled'] - others['settled'])
    return {'market': market, 'account_basis': policy['account_view']['basis'], 'basket': group, **result}


def assess(db, policy, proposal, judgement, selected, market, previous, at, *, run_ref=None):
    if policy['inputs'].get('sizing') == 'AVAILABLE_CASH_PERCENT':
        from . import trading_proportional
        return trading_proportional.assess(db, policy, proposal, judgement, selected, market, previous, at, run_ref)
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
        terms = basket_valuations(selected, basket, funds)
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
    comparison = judgement.get('basket_comparison')
    quote_amount = actual
    observed_entry = False
    if choice == 'WAIT' and registered and watch == old_watch and plan.get('basket_comparison'):
        quote_amount = decisions._decimal(plan.get('comparison_amount', watch['amount']), 'amount covered by the basket offers')
        if not 0 < quote_amount <= Decimal(watch['amount']):
            raise ValueError('compare an available size of the registered tranche')
        observed = {}
        entry = watch['entry']
        observation = plan.get('observation')
        if not observation and entry['measure'] == 'PRODUCT_PRICE':
            observation = (plan['basket_comparison'].get('legs', {}).get(entry['asset']) or {}).get('offer')
        if observation:
            observed = entry_observation(db, observation, terms[entry['source']], entry,
                                         prior['entry_recorded_at'], at, execution_basis=execution_basis, require_met=False)
            observed_entry = observed.pop('entry_met')
        comparison = trading_entry.basket_value(
            db, plan['basket_comparison'], basket['weights'], terms, at, millis(prior['entry_recorded_at']),
            observed, funds, unit, quote_amount, execution_basis=execution_basis, require_positive=False)
        judgement['basket_comparison'] = comparison
    review = None
    if basket and watch and funds.get('cost_account'):
        earlier = {key: item for key, item in issued.items() if key != watch['id']}
        earlier_paid = {key: refs for key, refs in assignments.items() if key in earlier}
        others = reserve_balances(funds, limit, earlier, earlier_paid)
        review = size_review(funds, basket, watch['amount'], terms, others['outstanding'] + Decimal(funds['pool'].get('monthly_pending','0')), at,
                             plan.get('size_review'), actual or Decimal(0), comparison,
                             settled=cash['settled'] - others['settled'], quote_amount=quote_amount)
        check_cash_claim(judgement['reason'], review)
        if 'cash_order' not in plan['size_review']:
            raise ValueError('read trading.personal topup_comparison before selecting the size and return its cash_order in topup.size_review')
        if choice == 'UNRESOLVED':
            review['selected_amount'] = None
        judgement['size_review'] = review
    if observed_entry and review:
        actionable = [row for row, shortfalls in zip(review['scenarios'], funding_paths(review))
                      if 0 < Decimal(row['amount']) <= min(quote_amount, cash['remaining'])
                      and review['cash_order'][row['amount']] == 'AHEAD' and shortfalls == []]
        if actionable:
            risk = plan['size_review'].get('risk_tradeoff') or {}
            valuation = terms.get(risk.get('source'), {})
            counter = (valuation.get('holding_case') or {}).get('countercase')
            if not counter or risk.get('quote') != counter:
                raise Conflict('the confirmed entry has a fundable positive size; adopt it or weigh its actual frozen countercase even at the smaller size')
            review['risk_tradeoff'] = {**risk, 'reason': decisions._text(risk.get('reason'), 'why the measured risk outweighs even the fundable smaller allocation')}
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
    if 'groups' in choice['topup']:
        from . import trading_proportional
        return trading_proportional.summary(choice)
    line = topup_action(choice)
    review = choice.get('size_review')
    if not review:
        return line
    if choice['decision'] == 'WAIT':
        group = '／'.join(choice['topup'].get('weights', {}))
        line = f"{group} 整组本轮补 0 {review['currency']}。"
    scenarios = review['scenarios']
    full = scenarios[-1]
    net = review.get('net_basket_return_pct')
    cash = full.get('cash_return_pct')
    # Older assessments stored the signed dollar difference rather than the net percentage.
    if net is None and 'net_basket_return_pct' not in review and cash is not None and full.get('advantage_vs_cash') is not None:
        net = Decimal(cash) + 100 * Decimal(full['advantage_vs_cash']) / Decimal(full['amount'])
    funded = all(path == [] for path in funding_paths(review))
    ranks = review.get('cash_order') or cash_order(scenarios)
    factor = review.get('decisive_factor')
    return_decides = factor == 'NET_RETURN' if factor else bool(re.search(r'(?:比|相对|同期|与).{0,12}(?:持币|留存|活期)', review['reason']))
    if (choice['decision'] == 'WAIT' and return_decides and funded and net is not None and cash is not None
            and set(ranks.values()) == {'BEHIND'} and not review.get('risk_tradeoff')):
        offers = choice.get('basket_comparison') or {}
        price = '整组卖一' if offers else '最近收盘或标时估值'
        scenario = '计入已识别风险的情景' if any(leg.get('risk_case') for leg in offers.get('legs', {}).values()) else '基础情景'
        line += (f"按{price}，{review['horizon_days']} 天{scenario}扣费后回报约 {Decimal(net):.2f}%，"
                 f"若当前活期档位延续，同期持币约 {Decimal(cash):.2f}%。")
    elif choice['decision'] != 'UNRESOLVED':
        line += ' ' + (review.get('risk_tradeoff') or {}).get('reason', review['reason'])
    return line + ' ' + review['reconsider_when']


def topup_action(choice):
    plan = choice['topup']
    if 'groups' in plan:
        return summary(choice)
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
