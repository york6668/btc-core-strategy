"""Carry the whole-basket reserve and its conditional recommendations across policy dates."""
import re
from decimal import Decimal

from .codec import Conflict, millis
from . import trading_decisions as decisions
from .trading_report import sentences


def amounts(values, units):
    if not isinstance(values, dict) or values.keys() != units:
        raise ValueError('size each confirmed settlement currency once')
    return {u: decisions._decimal(v, 'top-up reserve') for u, v in values.items()}


def holding_discipline(raw, view, selected):
    if not isinstance(raw, dict) or raw.get('decision') not in ('HOLD', 'REDUCE', 'UNRESOLVED'):
        raise ValueError('assess the existing spot holdings separately using spot_discipline.decision and reason')
    decision = raw['decision']
    result = {'decision': decision, 'reason': decisions._text(raw.get('reason'), 'holding thesis and measured exposure')}
    cuts = raw.get('reductions', {})
    if not isinstance(cuts, dict) or (decision == 'REDUCE') != bool(cuts):
        raise ValueError('give original-asset quantities only for a spot reduction')
    if cuts:
        result['reductions'] = {}
    priced = {a for k, v in selected.items() if k.startswith('valuation/') and v.get('reference') for a in v['assets']}
    for asset, quantity in cuts.items():
        holding = view.get('holdings', {}).get(asset, {})
        amount = decisions._decimal(quantity, 'spot amount to reduce')
        if (asset not in view.get('assets', ()) or asset not in priced or not holding.get('quantity')
                or not 0 < amount <= Decimal(holding['quantity'])):
            raise ValueError('support a reduction with an observed holding quantity and a frozen asset valuation')
        result['reductions'][asset] = decisions._amount_text(amount)
    return result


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
    keys = {'measure', 'asset', 'source', 'quote', 'criterion'} | ({'currency', 'ceiling'} if is_price else set())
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
    return terms


def entry_observation(db, observation, terms, entry, known_at, at):
    if not isinstance(observation, dict):
        raise ValueError('an actionable entry needs the original new observation for the planned product')
    priced = entry['measure'] == 'PRODUCT_PRICE'
    keys = {'source', 'quote', 'asset'} | ({'price', 'currency'} if priced else set())
    if set(observation) != keys or observation['asset'] != entry['asset']:
        raise ValueError('identify the actual observation for the previously selected asset')
    source = observation['source']
    if (not isinstance(source, dict) or source.get('type') not in ('BLOB', 'OBSERVATION')
            or source not in terms['evidence']):
        raise Conflict('use an original observation bound to the current product valuation')
    quote = decisions._text(observation['quote'], 'original observed price or economic fact')
    timing = decisions._quoted_observation(db, source, quote, with_time=True)
    if not timing or not millis(known_at) < timing['observed_ms'] <= timing.get('known_ms', millis(at)) <= millis(at):
        raise Conflict('use an actual dated product observation after this entry was established')
    proof = {**observation, 'quote': quote, **timing}
    if priced:
        price = decisions._decimal(observation['price'], 'observed buy-side product price')
        if (observation['currency'] != entry['currency'] or not 0 < price <= Decimal(entry['ceiling'])
                or not quotes_price(quote, price)):
            raise Conflict('use an observed executable price in the same product unit inside the registered entry')
        proof['price'] = decisions._amount_text(price)
    return proof


def assess(db, policy, proposal, judgement, selected, market, previous, at):
    mandate = policy['inputs']
    prior_result = (previous or {}).get('payload', {}).get('result', {})
    prior = prior_result.get('topup', {})
    old_watch = prior.get('watch')
    judgement['spot_discipline'] = holding_discipline(proposal.get('spot_discipline'), policy.get('account_view', {}), selected)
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
    unverified = not funds.get('complete') or any(funds.get('after_monthly', {}).get(u) is None for u in limits)
    if unverified and (choice == 'BUY' or changed):
        raise Conflict('use the reconciled account and outstanding contributions to size an actionable allocation')
    issued = dict(prior.get('issued', {}))
    used = {u: Decimal(0) for u in limits}
    for allocation in issued.values():
        used[allocation['currency']] += Decimal(allocation['amount'])
    if any(limits[u] < used[u] for u in limits):
        raise ValueError('size the reserve including amounts already recommended')
    remaining = {u: limits[u] - used[u] for u in limits}
    if not unverified and any(remaining[u] > Decimal(funds['after_monthly'][u]) for u in limits):
        raise Conflict('resize the unassigned reserve to fit the reconciled funds after the scheduled contributions')
    registered = bool(old_watch and isinstance(old_watch.get('entry'), dict))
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
            trigger = decisions._ranking_basis(db, terms, plan.get('trigger'), at)
            if not registered or trigger['source'] != watch['entry']['source']:
                raise Conflict('resolve the original product valuation and entry, including its holding thesis')
            price = terms[trigger['source']]
            observed = entry_observation(db, plan.get('observation'), price, watch['entry'], prior['entry_recorded_at'], at)
            holding = price.get('holding_case') or {}
            if (not price.get('reference') or trigger['quote'] != price.get('price_implication')
                    or holding.get('state') not in ('INTACT', 'OPEN_RISK') or not holding.get('observation')
                    or not all(v.get('reference') for v in terms.values())
                    or (not repeated and previous['payload']['market'] == market)):
                raise Conflict('recheck the current executable basket and bind the newly observed entry evidence')
            judgement['trigger'] = {**trigger, 'observation': observed, 'assessment': decisions._text(
                plan.get('trigger_reason'), 'how the observed entry still applies now, with invalidation and funding rechecked')}
            if not repeated:
                issued[watch['id']] = {**{k: watch[k] for k in ('basket', 'amount', 'entry', 'valid_through')},
                                       'currency': unit}
                remaining[unit] -= Decimal(watch['amount'])
    elif choice == 'BUY':
        raise ValueError('an actionable top-up needs the prior watch')
    if not prior and choice == 'WAIT' and watch and (watch['basket'] != mandate['first_basket']
            or watch['amount'] != mandate['first_amount'] or basket['currency'] != mandate['first_currency']):
        raise Conflict('establish the confirmed first tranche before changing the initial plan')
    if old_watch and watch != old_watch:
        judgement['revision_reason'] = decisions._text(plan.get('revision_reason', judgement['reason']),
                                                       'why this watch was revised or withdrawn')
    result = {'reserves': {u: decisions._amount_text(v) for u, v in limits.items()},
              'issued': issued, 'remaining': {u: decisions._amount_text(v) for u, v in remaining.items()},
              'watch': watch, 'entry_state': state, 'funding_verified': not unverified}
    if watch:
        result['entry_recorded_at'] = prior['entry_recorded_at'] if registered and old_watch == watch else at
    if funds.get('complete'):
        result['balance_after_unassigned_reserve'] = {
            u: decisions._amount_text(Decimal(balance) - Decimal(funds['monthly'][u]) - remaining[u])
            for u, balance in funds.get('balances', {}).items() if u in limits and balance is not None}
    if changed:
        result['resize_reason'] = resize
    if basket:
        result.update(currency=basket['currency'], weights=basket['weights'])
    judgement.update(topup=result, amount=watch['amount'] if choice == 'BUY' else None if choice == 'UNRESOLVED' else '0')


def summary(choice):
    line = topup_action(choice)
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
    total = (funds or {}).get('total_usd')
    basis = f"按主账户账本总资产 {Decimal(total):,.2f} 美元，" if total is not None else ''
    return basis + '本轮整组补仓预留 ' + '、'.join(f'{v} {u}' for u, v in plan['reserves'].items()) + '。'
