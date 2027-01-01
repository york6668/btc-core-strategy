"""Decision checks shared by the live portfolio, the next review and retrospective acceptance.

No order is inferred here. The decision maker ranks the alternatives. These
checks keep a missing observation from silently becoming the recommendation.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, DecimalException, InvalidOperation
import re

from .codec import Conflict, millis, utc
from . import trading_decisions as dec


def _release_tests(routes, qty, mark, fees):
    # Compare the verified slice on its own. A planning ceiling is neither
    # a confirmed redemption nor a second balance to add to that wallet.
    def test(units):
        gross = units * mark
        return {'units': dec._amount_text(units), 'gross_usd': dec._amount_text(gross),
                'after_seller_fee_usd_at_mark': {k: dec._amount_text(gross * (1 - Decimal(v['taker_pct']) / 100))
                                                 for k, v in fees.items()}}
    result = {}
    if routes.get('free') is not None and 0 < (units := Decimal(routes['free'])) <= qty:
        result['spot_free'] = {**test(units), 'gaps': routes.get('gaps', [])}
    for key, wallet in routes.get('non_spot', {}).items():
        units = Decimal(wallet['wallet_units'])
        if not 0 < units <= qty:
            continue
        result[key] = {**test(units), 'requires': wallet['requires']}
        if key == 'earn' and wallet.get('planning_ceiling') is not None:
            ceiling = Decimal(wallet['planning_ceiling'])
            if 0 <= ceiling <= units:
                result[key]['planning_ceiling'] = dec._amount_text(ceiling)
            result[key]['wallet_minus_products'] = wallet.get('wallet_minus_products')
        if key == 'margin':
            result[key]['eligible'] = wallet.get('eligible')
    return result


def _earn_sensitivity(view, account, asset, at):
    """Value two neighboring signed readings. Neither is a reconciled balance."""
    from . import binance_prices, trading_accounts
    from .trading_portfolio import _size_conversion
    spot = (account.get('scopes') or {}).get('main_spot') or {}
    web = account.get('web') or {}
    api = web.get('main_api') or {}
    wallets, flexible = (api.get(k) or {} for k in ('wallets', 'flexible'))
    bots = web.get('trading_bots') or {}
    balances = (spot.get('view') or {}).get('balances') or {}
    if ((spot.get('wallet_gaps') or {}).get(asset) != 'EARN_EXCEEDS_WALLET'
            or spot.get('tool') != 'BINANCE_API_READONLY' or spot.get('status') != 'CURRENT'
            or spot.get('arguments') != {'scope': 'spot.account'} or not spot.get('receipt_digest')
            or not account.get('account_window_start') or account['account_window_start'] != view.get('account_window_start')
            or asset in balances or asset in (bots.get('assets') or {}) or bots.get('gap')
            or bots.get('channel') != 'MACOS_KEYCHAIN' or bots.get('as_of') != wallets.get('as_of')
            or view['holdings'][asset].get('newer_component_change')):
        return
    start = millis(account['account_window_start'])
    for doc in (wallets, flexible, spot):
        if (not doc.get('requested_at') or not doc.get('as_of') or doc.get('gap')
                or not start <= millis(doc['requested_at']) <= millis(doc['as_of']) <= millis(at)):
            return
    rows = wallets.get('rows') or {}
    if ({k for k, row in rows.items() if asset in (row.get('assets') or {})} != {'Earn'}
            or any('LD' + asset in (row.get('assets') or {}) for row in rows.values())
            or not 0 <= millis(flexible['as_of']) - millis(wallets['as_of']) <= 60_000):
        return
    product = [p for p in (flexible.get('rows') or {}).values() if p.get('asset') == asset]
    position = (view.get('risk_account') or {}).get('cost_account', {}).get('positions', {}).get(asset, {})
    if (not product or not position.get('price_usd') or not position.get('mark_as_of')
            or not _size_conversion(view, asset, position, binance_prices.spot_book_url(asset + 'USDT'), at)):
        return
    certificate = balances.get('LD' + asset) or {}
    price = Decimal(position['price_usd'])
    wallet = Decimal(rows['Earn']['assets'][asset]['quantity'])
    total = sum(Decimal(p['quantity']) for p in product)
    shares = Decimal(certificate.get('free') or '0') + Decimal(certificate.get('locked') or '0')
    difference = (total - wallet) * price
    if (not 0 <= shares <= wallet or wallet <= 0 or not 0 < difference < trading_accounts.HALF_CENT_USD
            or round(total * price, 2) != round(wallet * price, 2)):
        return
    return {'basis': 'SAME_CENT_ONLY', 'wallet_units': dec._amount_text(wallet),
            'product_units': dec._amount_text(total), 'reference_usd': dec._amount_text(price),
            'product_gross_usd': dec._amount_text(total * price), 'difference_usd': dec._amount_text(difference),
            'wallet_at': wallets['as_of'], 'product_at': flexible['as_of'],
            'requires': ['VERIFY_WALLETS', 'REDEMPTION_LIMIT', 'NET_RECEIPT', 'SPOT_CREDIT']}


def price_stress(snapshot, asset, at):
    """A recorded price move is a sensitivity for the same product, never its forward value."""
    symbol = asset + 'USDT'
    row = snapshot.get('holding_inputs', {}).get(asset, {}).get(symbol) or {}
    move = row.get('price_moves') or {}
    if (not row.get('source') or row.get('symbol') != symbol or row.get('quote') != 'USDT'
            or move.get('basis') != 'TRADED_UTC_CLOSE_USDT' or not move.get('to')
            or row.get('day') != move['to'] or not 0 < (utc(at).date() - date.fromisoformat(move['to'])).days <= 2
            or not 7 <= move['days'] <= 90):
        return None
    return {**move, 'source': row['source']}


def residual_test(screen, weights, snapshot, at):
    """Test the measured break-even against the same unpriced instruments.

    Keep the legs together on the actual window. Short observations and
    different day-ends cannot establish a return over the planning horizon.
    """
    increment = screen.get('increment') or {}
    names = increment.get('unpriced') or []
    if not names or not increment.get('unpriced_break_even_pct'):
        return
    readings = {a: price_stress(snapshot, a, at) for a in names}
    if not all(readings.values()):
        return
    windows = {(p['from'], p['to'], p['days']) for p in readings.values()}
    if len(windows) != 1:
        return
    start, end, span = windows.pop()
    total = sum(Decimal(str(weights[a])) for a in names)
    if total <= 0:
        return
    # This is the observed return of the original residual proportions
    # within their own USDT quote. The other legs remain scenarios.
    weighted = sum(Decimal(str(weights[a])) * Decimal(v['change_pct']) for a, v in readings.items()) / total
    result = {'from': start, 'to': end, 'days': span, 'observed_usdt_pct': dec._amount_text(weighted),
              'legs': {a: {'weight': weights[a], 'source': v['source'], 'change_pct': v['change_pct']}
                       for a, v in readings.items()},
              'basis': 'HISTORICAL_SHOCK_BEFORE_FX_AND_COSTS', 'matched_horizon': span == increment.get('period')}
    if result['matched_horizon']:
        result['distance_to_par_pp'] = {k: dec._amount_text(weighted - Decimal(x))
                                        for k, x in increment['unpriced_break_even_pct'].items()}
    return result


def _retention_stress(series, quantity, mark, base, costs, asset):
    dollars = quantity * mark
    changes = {k: dec._amount_text(dollars * Decimal(series[k + '_pct']) / 100)
               for k in ('change', 'low_vs_last', 'high_vs_last')}
    result = {**series, 'at_exposure_usd': changes}
    # Historical reward quantities are known payments. Show how small an
    # adverse move on today's position would offset their current mark.
    # This is neither a yield nor an assumption that the reward recurs.
    units = dict(base.get('booked_units') or {})
    if asset == 'BFUSD':
        entry = (costs.get('booked_cash_results') or {}).get('BFUSD Daily Reward') or {}
        if (entry.get('original') or {}).get(asset) is not None:
            units['BFUSD Daily Reward'] = entry['original'][asset]
    if units:
        receipts = sum(Decimal(str(v)) for v in units.values())
        if receipts > 0:
            result.update(paid_units_at_mark_usd=dec._amount_text(receipts * mark),
                          decline_offsetting_paid_units_pct=dec._amount_text(100 * receipts / quantity))
    return result


def spot_wallet(holding, at=None):
    """Return only an unambiguous, wholly available spot position in this snapshot.

    Available accounting units do not prove the order size, a fill, a
    redemption facility or a future use of the instrument as collateral.
    """
    if (not holding or holding.get('quantity_basis') != 'VERIFIED_WALLETS'
            or holding.get('newer_component_change') or not holding.get('as_of')):
        return None
    wallets = holding.get('wallets') or {}
    if set(wallets) != {'现货账户'}:
        return None
    item = wallets['现货账户']
    if (not item or not item.get('as_of') or millis(item['as_of']) != millis(holding['as_of'])
            or (at and millis(item['as_of']) > millis(at)) or holding.get('quantity') is None
            or item.get('quantity') is None or item.get('available') is None):
        return None
    total = Decimal(holding['quantity'])
    if total > 0 and total == Decimal(item['quantity']) == Decimal(item['available']):
        return {'kind': 'ALL_FREE_SPOT', 'units': dec._amount_text(total), 'as_of': item['as_of']}


def _inconsistent_wallet(row, fact):
    # Scope this to claims about the *current* wallet. A hypothetical use
    # tomorrow, an historical split or a conditional haircut is not a claim.
    check = row.get('exception') or {}
    pieces = (row.get('reason'), row.get('report_impact'), check.get('tested'),
              (check.get('conflict') or {}).get('missing'))
    for content in pieces:
        for sentence in re.split(r'[。；;\n]', _text(content)):
            if (not sentence or re.search(r'^(若|假设|如果|一旦|未来|此前|历史|原先|上次|上轮|旧)', sentence)
                    or re.search(r'(不再|无需|没有|并无|无须|已无|不在|并非|不能认定|不涉及|未用作|并未|已转|不需)', sentence)):
                continue
            if re.search(r'(?:主要|大部分|大额|主体|其余|剩余)(?:的)?(?:敞口|资产|余额|持仓|部分|仓位|资金|钱包)'
                         r'.{0,16}(?:仍在合约|在保证金|在合约账户|抵押用途|抵押约束|解除抵押|解押|解锁抵押|赎回后释放)'
                         r'|现货.{0,12}(?:只有|仅有|仅为|只能|只是).{0,9}(?:零钱|零头|小额|少量)'
                         r'|(?:同轮|本轮|当前|现有).{0,20}现货与(?:主要|其余).{0,7}(?:分列|分开|分别识别)', sentence):
                return True
            match = re.search(r'现货(?:账户)?(?:余额|可用量?|总量|仅有|只有|仅剩|仅为)[:：约为共是有]*'
                              r'(\d+(?:\.\d+)?)(?:枚|单位|份)(?:现货)?', sentence)
            if match:
                stated = Decimal(match[1])
                # Allow the precision actually printed. A trial lot is not
                # a statement of total units.
                if (abs(stated - Decimal(fact['units'])) >= Decimal(1).scaleb(stated.as_tuple().exponent)
                        and not re.search(r'(试卖|试算|抽样|示例|先卖|首批|最低|其中)', sentence[:match.start()])):
                    return True
    return False


def wallet_conflicts(portfolio, members, *, at=None):
    """Recheck old and new decisions against their own signed wallet snapshot."""
    spot = portfolio.get('spot_discipline') or {}
    snapshot = spot.get('snapshot')
    if not snapshot:
        return {}
    bases = [m['account_basis'] for m in members.values() if
             (m.get('account_basis') or {}).get('snapshot') == snapshot]
    conflicts = {}
    for row in (spot.get('assessments') or {}).values():
        assets = row.get('assets') or []
        if len(assets) != 1:
            continue
        asset = assets[0]
        rows = [b['holdings'][asset] for b in bases if asset in (b.get('holdings') or {})]
        if not rows:
            continue
        fact = spot_wallet(rows[0], at)
        if fact and all(spot_wallet(h, at) == fact for h in rows) and _inconsistent_wallet(row, fact):
            conflicts[asset] = row
    return conflicts


def _redemption_use(mark, qty, wallets, costs, at):
    """Measure the verified margin use against gross redemption and past net receipts."""
    margin = wallets.get('margin') or {}
    if (not margin.get('as_of') or millis(margin['as_of']) > millis(at)
            or margin.get('eligible') is not True or not 0 < Decimal(margin['wallet_units']) <= qty):
        return
    terms = {'source': mark['source'], 'use': 'MARGIN_ELIGIBLE', 'unit': mark['redemption_asset'],
             'gross_units': mark['gross_units'], 'margin_units': margin['wallet_units'],
             'comparison_only': True, 'requires': ['MARGIN_RELEASE', 'TRANSFER_LIMIT', 'REDEMPTION_LIMIT',
                                                    'NET_RECEIPT', 'CREDIT_TIME']}
    history = (costs.get('fees') or {}).get('rwusd_redemptions') or {}
    if (history.get('last_credit') and millis(history['last_credit']) <= millis(at)
            and len(history.get('fee_pct_range', ())) == 2):
        terms['settled'] = history
        lo, hi = map(Decimal, history['fee_pct_range'])
        units = Decimal(margin['wallet_units'])
        if 0 <= lo <= hi < 100:
            terms['at_previous_rates_usdc'] = [dec._amount_text(units * (1 - rate / 100)) for rate in (hi, lo)]
            low, high = map(Decimal, history['gross_range'])
            terms['within_previous_sizes'] = low <= units <= high
    reward = (costs.get('booked_cash_results') or {}).get('RWUSD - Distribution') or {}
    period = (reward.get('reward_observations') or {}).get('RWUSD') or {}
    if period.get('last_at') and millis(period['last_at']) <= millis(at):
        terms['booked_reward'] = {'original': {'RWUSD': reward['original']['RWUSD']}, **period}
    return terms


def _flexible_income(view, account, asset, earn, mark, at, movement):
    """Keep the signed product snapshot separate from both wallet totals and postings."""
    start = account.get('account_window_start')
    api = (account.get('web') or {}).get('main_api') or {}
    report = api.get('flexible') or {}
    stamp = report.get('as_of')
    if (not start or start != view.get('account_window_start') or api.get('source') != 'BINANCE_API_READONLY'
            or report.get('gap') or not stamp or stamp != (earn.get('as_of') or earn.get('product_at'))
            or not report.get('requested_at') or not earn.get('product_units')
            or not millis(start) <= millis(report['requested_at']) <= millis(stamp) <= millis(at)):
        return
    products = {key: row for key, row in (report.get('rows') or {}).items()
                if row['asset'] == asset and Decimal(row['quantity']) > 0}
    if sum(Decimal(row['quantity']) for row in products.values()) != Decimal(earn['product_units']):
        return
    observations = {}
    for key, row in products.items():
        income = row.get('income') or {}
        if not income:
            continue
        entry = observations[key] = {'product_units': row['quantity']}
        if 'yesterday_units' in income:
            entry['yesterday_units'] = income['yesterday_units']
        if 'latest_apr' in income:
            rate = Decimal(income['latest_apr'])
            entry['latest_apr_pct'] = dec._amount_text(100 * rate)
            if movement:
                # Scale only this product to the price test's duration at
                # constant units, APR and mark, with no tiers or compounding.
                days = movement['days']
                simple = Decimal(row['quantity']) * rate * days / 365
                entry['if_apr_held'] = {'days': days, 'simple_usd_at_mark': dec._amount_text(simple * mark)}
    if observations:
        return {'as_of': stamp, 'products': observations}


def economic_exits(view, snapshot, at, *, account=None):
    """Mark an existing exposure and an explicit competing use, not a sale receipt.

    An eligible margin balance and an earn position are distinct economic
    uses. A quote does not establish release, redemption, title or a fill.
    """
    from .trading_portfolio import _observed_position
    x = {}
    for asset, routes in view.get('sale_capacity', {}).items():
        wallets = routes.get('non_spot', {})
        if asset not in view.get('holdings', {}):
            continue
        sample = None
        held = view['holdings'][asset]
        # A transfer to ordinary spot changes the route, not the instrument.
        # Never carry over margin eligibility or an Earn entitlement.
        direct = (asset in ('TRX', 'BFUSD') and not wallets and not routes.get('gaps')
                  and held.get('quantity_basis') == 'VERIFIED_WALLETS'
                  and not held.get('newer_component_change')
                  and routes.get('free') is not None and Decimal(routes['free']) > 0)
        if wallets or direct:
            position = _observed_position(view, asset, at=at, size_only=True)
            if not position:
                continue
            qty, mark = Decimal(position['quantity']), Decimal(position['price_usd'])
        elif account and 'VERIFY_WALLETS' in routes.get('gaps', ()):
            sample = _earn_sensitivity(view, account, asset, at)
            if not sample:
                continue
            qty, mark = Decimal(sample['wallet_units']), Decimal(sample['reference_usd'])
            wallets = {'earn': sample}
        else:
            continue
        if qty <= 0 or mark <= 0 or (direct and Decimal(routes['free']) > qty):
            continue
        base = {'quantity': str(qty), 'reference_usd': str(mark), 'gross_usd': dec._amount_text(qty * mark),
                'one_percent_usd': dec._amount_text(qty * mark / 100), 'routes': sorted(wallets)}
        # A favorable conversion at the account reference is a comparison
        # endpoint only. The commission does not establish a redeemable quantity.
        fees = {}
        for unit, rate in routes.get('fees', {}).items():
            pct = rate.get('taker_pct')
            if pct is not None and 0 <= Decimal(pct) < 100 and rate.get('as_of') and millis(rate['as_of']) <= millis(at):
                fees[unit] = {'taker_pct': pct, 'as_of': rate['as_of'],
                              'after_fee_usd_at_mark': dec._amount_text(qty * mark * (1 - Decimal(pct) / 100))}
        if direct and (fact := spot_wallet(held, at)):
            base['wallet_fact'] = fact
        if fees:
            base['release_at_mark'] = fees
        if sample:
            base['comparison_only'] = sample
        else:
            base['wallet_tests'] = _release_tests(routes, qty, mark, fees)
        costs = (view.get('risk_account') or {}).get('cost_account') or {}
        if asset == 'RWUSD':
            if not sample and (use := _redemption_use(view['valuation_marks'][asset], qty, wallets, costs, at)):
                base['observation'] = use
                base['wallet_tests']['margin']['requires'] = use['requires']
            x[asset] = base
            continue
        rewards = {kind: data['original'][asset] for kind, data in (costs.get('booked_cash_results') or {}).items()
                   if kind.startswith('Simple Earn ') and asset in (data.get('original') or {})}
        if rewards:
            base['booked_units'] = rewards
            base['reward_windows'] = costs.get('flexible_reward_windows', [])
            dates = {k: span for k in rewards if
                     (span := costs['booked_cash_results'][k].get('reward_observations', {}).get(asset))}
            if dates:
                base['receipts'] = dates
        movement = price_stress(snapshot, asset, at)
        if movement:
            base['stress'] = _retention_stress(movement, qty, mark, base, costs, asset)
        if account and wallets.get('earn'):
            income = _flexible_income(view, account, asset, wallets['earn'], mark, at, movement)
            if income:
                base['flexible_income'] = income
        inputs = snapshot.get('holding_inputs', {}).get(asset, {})
        series = inputs.get(asset + 'USDT') or {}
        if (asset not in ('BFUSD', 'TRX') or not series.get('day') or
                not 0 < (utc(at).date() - date.fromisoformat(series['day'])).days <= 2):
            x[asset] = base
            continue
        bounds = series.get('close_range_90d')
        if not bounds or not series.get('source') or len(bounds) != 2:
            x[asset] = base
            continue
        observation = {'day': series['day'], 'source': series['source'], 'close_usdt': series['close'],
                       'range_usdt': bounds, 'change_30d_pct': series.get('change_30d_pct')}
        if asset == 'BFUSD' and (direct or (wallets.get('margin') or {}).get('eligible') is True):
            if direct:
                observation['use'] = 'SPOT'
            reward = (costs.get('booked_cash_results') or {}).get('BFUSD Daily Reward')
            if reward:
                observation['booked_reward'] = {k: reward[k] for k in ('first_at', 'original') if k in reward}
                observation['booked_reward'].update(reward.get('reward_observations', {}).get(asset, {}))
            observation.update(below_par_days=series.get('below_par_days'),
                               mark_to_par_usd=dec._amount_text(qty * (1 - mark)))
        elif asset == 'TRX' and (wallets.get('earn') or direct):
            if direct:
                observation['use'] = 'SPOT'
            supply = inputs.get('net_issuance') or {}
            if supply.get('day') != series['day'] or not supply.get('source') or not supply.get('issuance_90d'):
                x[asset] = base
                continue
            from .network_activity import network_trends
            trend = network_trends(supply, inputs.get('network_activity') or {})
            if trend:
                observation['network'] = trend
            observation['supply'] = {k: supply[k] for k in ('source', 'issuance_7d', 'issuance_90d', 'circulating')
                                     if k in supply}
            for window in ('issuance_7d', 'issuance_90d'):
                net = (supply.get(window) or {}).get('net')
                if net is not None and supply.get('circulating'):
                    observation[window + '_net_over_stock_pct'] = dec._amount_text(
                        Decimal(str(net)) * 100 / Decimal(str(supply['circulating'])))
        else:
            x[asset] = base
            continue
        x[asset] = {**base, 'observation': observation}
    return x


def _text(value):
    return ''.join(value.strip().split()).rstrip('。；，,.') if isinstance(value, str) else ''


def holding_impact(asset, row, check):
    """Use the actual ranking conflict and reversal instead of an undated interim label."""
    impact = row.get('report_impact')
    if impact and ('待核' not in impact or (check.get('event_at') and check.get('event_basis'))):
        return impact
    balance = (check.get('conflict') or {}).get('balance')
    if not _text(balance) or not _text(check.get('flip')):
        raise Conflict(asset + ' 给出仍不能排序的实际冲突和改判点')
    return asset + ' ' + ' '.join(dict.fromkeys([balance.strip(), check['flip'].strip()]))


def conditional_preference(group):
    # A tested size alone does not establish a preference.
    return (group.get('recovery', {}).get('conditional') and
            group.get('economics', {}).get('direction_basis') in ('CONDITIONAL_ENTRY','REFERENCE_ENTRY','QUOTED_FIRST'))


def _exception_rows(portfolio, members):
    for subject, payload in members.items():
        kind, result = payload['policy']['kind'], payload['result']
        if kind == 'MONTHLY' and result['decision'] == 'UNRESOLVED':
            yield 'monthly/' + subject, result, payload['policy']['weights']
        if kind == 'TOPUP':
            for name, group in result['topup']['groups'].items():
                if group['decision'] == 'UNRESOLVED' and not conditional_preference(group):
                    yield 'topup/' + name, group, group['weights']
    for row in portfolio['spot_discipline']['assessments'].values():
        if row['decision'] == 'UNRESOLVED':
            for asset in row['assets']:
                yield 'holding/' + asset, row, [asset]


# Reported lines from the detailed issuer statement. Cash-flow signs
# and changes of balance are not interchangeable, including receivables.
_ISSUER_MOVEMENTS = {
    'MINIMAXB': {'trade_receivables': 'receivables_cash_flow',
                 'prepayments_and_other_assets': 'prepayments_and_assets_cash_flow',
                 'trade_and_bills_payable': 'trade_payables_cash_flow',
                 'contract_liabilities': 'contract_liabilities_cash_flow'},
    'ZHIPUB': {'contract_assets': 'contract_assets_change',
               'contract_liabilities': 'contract_liabilities_change',
               'prepaid_computing_and_others': 'prepaid_computing_and_others_change',
               'computing_payable': 'computing_payable_change'},
}
_CASH_FIELDS = ('net_operating_cash', 'asset_payments_including_deposits', 'cash_equivalents', 'restricted_cash')
_CAPITAL_FIELDS = {
    'issued': ('share_capital', 'SHARES'), 'potential_shares': ('share_capital', 'SHARES'),
    'conversion_hkd': ('share_capital', 'HKD_PER_SHARE'), 'principal_rmb': ('share_capital', 'RMB'),
    'principal_hkd': ('share_capital', 'HKD'), 'unvested': ('share_capital', 'SHARES'),
    'placement_net_hkd': ('completion', 'HKD'), 'bond_net_hkd': ('completion', 'HKD'),
    'subject_to_acceptance': ('awards', 'SHARES'), 'issue_pct': ('bond_terms', 'PERCENT')}
_ISSUER_FIELDS = ('cash', 'bank_debt', 'operating_outflow', 'receivables_net_change', 'revenue', 'adjusted_net_loss')


def _capital_review(market, assets, at):
    # A correction to an earlier statement is relevant immediately even
    # though it cannot supply another independent reporting period.
    review = {}
    for asset in sorted(set(assets) & _ISSUER_MOVEMENTS.keys()):
        drivers = _source(market, asset).get('value_drivers') or {}
        op = drivers.get('operating_test') or {}
        statement = op.get('statement') or {}
        test = op.get('working_capital_stress') or {}
        cash = op.get('cash_flow') or {}
        if cash.get('known_at') and millis(cash['known_at']) <= millis(at):
            test = cash
        progress = drivers.get('progress') or {}
        if not statement.get('known_at') or millis(statement['known_at']) > millis(at):
            continue
        restored = set(progress.get('restored_inputs', ()))
        funding = {k for k in restored if k == 'financing' or k.startswith('capital/')}
        financing = progress.get('financing_changed') or funding
        if (financing and op.get('capital_update') and op.get('capital_filings')
                and all(millis(r['known_at']) <= millis(at) for r in op['capital_filings'].values())):
            review[asset] = op['capital_update']['basis']
        elif (progress.get('working_capital_changed') or restored - funding) and test.get('basis'):
            review[asset] = test['basis']
    return review


def issuer_evidence_issues(portfolio, valuations, at):
    """Check issuer progress and, when available, citations bound to that market."""
    chosen = {}
    for key, check in (portfolio.get('decision_review') or {}).items():
        observed = check.get('observations') or {}
        for name in ('more', 'less'):
            field = (check.get('conflict') or {}).get(name) or ''
            asset, _, code = field.partition('.')
            if asset in _ISSUER_MOVEMENTS and (code in _ISSUER_FIELDS + _CASH_FIELDS or code in _CAPITAL_FIELDS
                                                or code in _ISSUER_MOVEMENTS[asset].values()):
                chosen[key, field] = observed.get(field)
    market = {'valuation/' + k: v for k, v in valuations.items() if
              len(v.get('assets') or []) == 1 and v['assets'][0] in _ISSUER_MOVEMENTS}
    # A faulty progress flag also affects ranked decisions without a conflict.
    # The absence of a document alone is not proof of a processing defect.
    errors = []
    for value in market.values():
        drivers = value.get('value_drivers') or {}
        progress = drivers.get('progress') or {}
        if (not drivers.get('operating_test') and progress.get('observation') == 'NO_VERIFIED_OBSERVATION'
                and (progress.get('financing_changed') or progress.get('working_capital_changed')
                     or progress.get('action') == 'REUSE_UNCHANGED_FINDINGS')):
            errors.append(value['assets'][0] + ' 未取得经营原表却标记变化或沿用原结论。核原件取回、登记及期间，再重比受影响的决定')
    if not chosen:
        return errors
    actual = conflict_evidence(market, {}, at)
    for (key, field), proof in chosen.items():
        asset, _, code = field.partition('.')
        value = _source(market, asset)
        op = (value.get('value_drivers') or {}).get('operating_test') or {}
        original = op.get('cash_flow') if code in _CASH_FIELDS else op if code in op else op.get('statement')
        if code in _CAPITAL_FIELDS:
            original = (op.get('capital_filings') or {}).get(_CAPITAL_FIELDS[code][0])
        source = (original or {}).get('source')
        if not proof or actual.get(field, {}).get('proof') != proof or not source or source not in value.get('evidence', ()):
            errors.append(key + ' ' + field + ' 复核采用的原件与出具该数值的经营摘要或财报原表不一致。按原期间与单位重新绑定')
    return errors


def _holding_fact(value):
    case = value.get('holding_case') or {}
    if case.get('state') not in ('INTACT', 'OPEN_RISK', 'IMPAIRED'):
        return
    obs = case.get('observation') or {}
    # _fund_distribution authenticates these fields against the original
    # series at adoption. Unlike a computed ratio its input is the ex-date.
    if obs.get('metric') == 'amount_usd_per_share':
        if (set(obs) != {'source', 'metric', 'value', 'unit', 'ex_date'} or obs['unit'] != 'USD_PER_SHARE'
                or not isinstance(obs['source'], dict) or obs['source'].get('type') != 'BLOB'
                or obs['source'] not in value.get('evidence', ()) or len(value.get('assets', ())) != 1):
            return
        try:
            day = date.fromisoformat(obs['ex_date'])
            amount = Decimal(obs['value'])
        except (TypeError, ValueError, DecimalException):
            return
        if day.isoformat() == obs['ex_date'] and amount.is_finite() and amount > 0:
            return {**obs, 'inputs': {'ex_date': obs['ex_date']}}
        return
    if obs.get('metric') and obs.get('inputs') and obs.get('value') is not None and obs.get('unit'):
        return obs
    quote = str(obs.get('quote', '')).strip()
    reference = value.get('reference') or {}
    if not quote or obs == reference or re.fullmatch(r'0x[0-9a-f]{32,}', quote, re.I):
        return

    def number(text):
        match = re.fullmatch(r'(?:USD[TC]?|HKD|US\$|\$)?\s*([+-]?\d[\d,]*(?:\.\d+)?)\s*(?:USD[TC]?|HKD|美元|港元)?',
                             str(text or ''), re.I)
        return Decimal(match[1].replace(',', '')) if match else None

    numeric = number(quote)
    if numeric is not None and any(numeric == number(price) for price in
                                   (reference.get('quote'), (value.get('reference_mark') or {}).get('price'),
                                    (value.get('planning_mark') or {}).get('price'))):
        return
    return obs


def holding_conflicts(check, market):
    # The reference used to price a trade cannot be counted again as an
    # independent reason why opposing economic alternatives are tied.
    conflict = check.get('conflict') or {}
    return [k for k in (conflict.get('more'), conflict.get('less'))
            if isinstance(k, str) and k.endswith('.holding')
            and not _holding_fact(_source(market, k.split('.')[0]))]


def conflict_evidence(market, view, at):
    """Available observations, before any judgement about their direction.

    Short names resolve only on the frozen market and this account snapshot.
    A price, simulated scenario, cash balance or unavailable route cannot by
    itself establish an economic conflict. Keep booked income holding-only.
    """
    from .codec import identity
    facts = {}

    def add(asset, field, value, unit, source, period, *, held=False):
        if value is None or value == '' or not source:
            return
        key = asset + '.' + field
        facts[key] = {'value': value, 'unit': unit, 'period': period,
                      'proof': identity(asset, field, value, unit, source, period)}
        if held:
            facts[key]['holding_only'] = True

    for key, value in market.items():
        if not key.startswith('valuation/') or len(value.get('assets', ())) != 1:
            continue
        asset = value['assets'][0]
        obs = _holding_fact(value)
        if obs and obs.get('metric'):
            inputs = obs['inputs']
            period = inputs.get('day') or inputs.get('chain_as_of') or inputs.get('ex_date')
            add(asset, 'holding', {k: obs[k] for k in ('metric', 'value', 'inputs')}, obs['unit'], obs.get('source'), period)
        elif obs:
            add(asset, 'holding', obs['quote'], 'ORIGINAL', obs.get('source'), None)
        comparison = value.get('historical_comparison') or {}
        if (comparison.get('metric') in ('realized_cost', 'adjusted_return')
                and comparison.get('source') in value.get('evidence', ())):
            add(asset, comparison['metric'], comparison['value'], comparison['unit'],
                comparison['source'], comparison['period'])
        drivers = value.get('value_drivers') or {}
        for name, fact in (drivers.get('facts') or {}).items():
            if fact.get('known_at') and millis(fact['known_at']) <= millis(at):
                if fact.get('basis') == 'HISTORICAL_CONVERSION_UNIT':
                    continue  # A disclosed denomination alone supports neither side.
                add(asset, name, fact.get('value'), fact.get('unit'), fact.get('source'),
                    fact.get('period_end') or fact.get('observed_at'))
        tests = drivers.get('supply_tests') or {}
        supply = tests.get('circulation') or {}
        if supply and millis(supply['known_at']) <= millis(at):
            for span, row in supply['days'].items():
                add(asset, 'circulating_change_' + span + 'd', row['net_change_bnb'], 'BNB',
                    supply['source'], supply['end'])
        pools = tests.get('pools') or {}
        if pools and millis(pools['known_at']) <= millis(at):
            add(asset, 'pool_residual', pools['residual_bnb'], 'BNB', [pools['start']['source'],
                pools['end']['source'], pools['source']], pools['end']['chain_as_of'])
        op = drivers.get('operating_test') or {}
        if not op.get('known_at') or millis(op['known_at']) > millis(at):
            continue
        day = op.get('period_end')
        if not day or day > utc(at).date().isoformat():
            continue
        add(asset, 'change_pct', op.get('change_pct'), 'PERCENT', op.get('source'), day)
        statement = op.get('statement') or {}
        issue = statement.get('financing') or {}
        if (issue and statement.get('known_at') and millis(statement['known_at']) <= millis(at)
                and day < issue['date'] <= utc(at).date().isoformat()):
            add(asset, 'placement_net', issue['net_hkd'], 'HKD', statement['source'], issue['date'])
            add(asset, 'placement_dilution', issue['ownership_reduction_pct'], 'PERCENT',
                statement['source'], issue['date'])
        original = statement.get('known_at') and millis(statement['known_at']) <= millis(at)
        cash = op.get('cash_flow') or {}
        if (cash.get('basis') == 'INTERIM_CASH_STATEMENT' and cash.get('known_at')
                and millis(cash['known_at']) <= millis(at)):
            for field in _CASH_FIELDS:
                add(asset, field, cash.get(field), op.get('unit'), cash.get('source'), day)
        for field, (name, unit) in _CAPITAL_FIELDS.items():
            filing = (op.get('capital_filings') or {}).get(name)
            if filing and day < filing['as_of'] <= utc(at).date().isoformat() and millis(filing['known_at']) <= millis(at):
                add(asset, field, filing['amounts'].get(field), unit, filing['source'], filing['as_of'])
        for field in _ISSUER_FIELDS:
            if field in op:
                add(asset, field, op[field], op.get('unit'), op.get('source'), day)
            elif original:
                add(asset, field, statement.get(field), op.get('unit'), statement.get('source'), day)
        if original and statement.get('basis') == 'HKEX_INTERIM_RECONCILED':
            moves = (statement.get('working_capital') or {}).get('movements') or {}
            for field, code in _ISSUER_MOVEMENTS.get(asset, {}).items():
                add(asset, code, moves.get(field), op.get('unit'), statement.get('source'), day)
    for asset, terms in view.get('economic_exits', {}).items():
        obs = terms.get('observation') or {}
        day = obs.get('day')
        if day and day < utc(at).date().isoformat():
            add(asset, 'below_par_days', obs.get('below_par_days'), 'DAYS_90', obs.get('source'), day, held=True)
            network = obs.get('network') or {}
            for field in ('active_addresses', 'transactions'):
                if network.get('activity_source'):
                    add(asset, field, {k: network[k][field] for k in ('latest_7d', 'prior_83d')},
                        'PER_DAY', network['activity_source'], day, held=True)
            add(asset, 'issuance_90d_net_over_stock_pct', obs.get('issuance_90d_net_over_stock_pct'),
                'PERCENT', (obs.get('supply') or {}).get('source'), day, held=True)
        settled = obs.get('settled') or {}
        if (settled.get('last_credit') and millis(settled['last_credit']) <= millis(at)
                and settled.get('fee_pct_range')):
            add(asset, 'historical_exit_fee', settled['fee_pct_range'], 'PERCENT', view.get('snapshot'),
                {k: settled[k] for k in ('first_credit', 'last_credit', 'count', 'gross_range')}, held=True)
        closed = settled.get('closed_cash') or {}
        if closed.get('last_credit') and millis(closed['last_credit']) <= millis(at):
            add(asset, 'closed_cash', {k: closed[k] for k in
                ('difference_usd', 'cash_indifference_simple_act365_pct', 'haircut_erasing_gain_pct') if k in closed},
                'HISTORICAL_USD_AND_PCT', view.get('snapshot'),
                {k: closed[k] for k in ('first_payment', 'last_credit', 'subscriptions', 'redemptions')}, held=True)
        reward = obs.get('booked_reward') or {}
        if reward.get('first_at') and millis(reward['first_at']) <= millis(at):
            add(asset, 'booked_reward', (reward.get('original') or {}).get(asset), asset,
                view.get('snapshot'), {k: reward[k] for k in ('first_at', 'last_at', 'observed_utc_days')
                                       if k in reward}, held=True)
        if terms.get('booked_units') and terms.get('reward_windows'):
            add(asset, 'booked_units', terms['booked_units'], asset,
                view.get('snapshot'), terms.get('receipts') or terms['reward_windows'], held=True)
    return facts


def _unverified_claim(check, path):
    """Separate the return of principal from transfer availability or a settlement delay."""
    if not path.startswith('holding/') or check.get('issue') not in ('RIGHTS', 'PRINCIPAL'):
        return False
    from .trading_proportional import PRODUCT_EVIDENCE
    kind = 'RIGHTS' if check['issue'] == 'RIGHTS' else 'CREDIT'
    conflict = check.get('conflict') or {}
    ground = conflict.get('ground')
    return not (conflict.get('missing') and isinstance(ground, str) and ground in PRODUCT_EVIDENCE[kind])


def _balance_review(checks):
    """Separate a comparison of evidence from copied findings and payment restrictions."""
    pending, reasons = {}, {}
    for key, check in checks.items():
        if check.get('issue') not in ('VALUE', 'CONFLICT'):
            continue
        why = _text((check.get('conflict') or {}).get('balance'))
        if not why:
            continue
        # Access uncertainty is not an argument against the investment.
        # A measured fee, loss, default or actual cash constraint can matter.
        for part in re.split(r'[。；;]', why):
            if (re.search(r'(?:可赎支付|能否支付|到账时间|申赎通道|支付能力|结算时点|可转额度|执行条件)'
                          r'(?:仍|尚|还|也|暂)?(?:未核实?|待核|未知|不明|没确认|未确认|未齐)'
                          r'[，,、]?(?:因而|所以|故|因此|导致|仍|就|暂)*(?:无法|难以|不能|没法|不足以)'
                          r'(?:确认|确定|排出|比较|排序|决定|判断|选择|形成)', part)
                    and not re.search(r'不因|并非|即使|不能因|不以|不能说|不代表', part)):
                reasons[key] = '先假定同量可支付、可退出，剔除执行时点后重排。仅资金到账或交割待核应保留经济首选'
        # Only compare a nonempty conclusion following statements already
        # given as a measurement. Equal facts alone are not a defect.
        tested = [_text(check.get(k)) for k in ('outcome', 'tested')]
        parts = re.split('[。；;]', why)
        while len(parts) > 1 and parts[0] and any(parts[0] in s for s in tested):
            parts.pop(0)
        conclusion = _text('。'.join(parts))
        if len(conclusion) < len(why) and conclusion and conclusion not in tested and not any(
                why in text for text in tested):
            pending.setdefault(conclusion, []).append(key)
    for keys in pending.values():
        if len({checks[k].get('asset') for k in keys}) > 1:
            for key in keys:
                reasons.setdefault(key, '剔除已列实测后，多项共用了未决结论。核本项哪一侧更有依据、何种净额变化才会改判')
    return reasons

def _conflict(check, path, assets, evidence):
    """Bind both sides to actual, in-scope observations or isolate a real lack of data."""
    conflict = check.get('conflict') or {}
    balance = _text(conflict.get('balance'))
    previous = {_text(check.get(k)) for k in ('tested', 'countercase', 'flip', 'next')}
    previous.update(_text((check.get('if_clear') or {}).get(k)) for k in ('more', 'less'))
    if not balance or balance in previous or _unverified_claim(check, path):
        return None
    allowed = {k: v for k, v in evidence.items() if k.split('.')[0] in assets and
               (path.startswith('holding/') or not v.get('holding_only'))}
    focus = {k for k in allowed if k.split('.')[0] == check.get('asset')}
    refs = [conflict.get(k) for k in ('more', 'less')]
    if 'missing' in conflict:
        missing, alternative = (_text(conflict.get(k)) for k in ('missing', 'alternative'))
        if (any(refs) or not missing or not alternative or missing == alternative or
                ({missing, alternative} & (previous | {balance})) or
                (len(focus) >= 2 and check.get('issue') not in ('EXPOSURE', 'RIGHTS', 'PRINCIPAL'))):
            return None
        # The number of measurements cannot resolve legal title, principal
        # at risk or uncertain size. Keep the failed substitute, scoped to
        # the original decision. Never substitute a zero or an invented fact.
        return {'missing': conflict['missing'], 'alternative': conflict['alternative'],
                **({'ground': conflict['ground']} if conflict.get('ground') else {}),
                'available': {k: allowed[k]['proof'] for k in sorted(focus)}}
    if (not all(_text(r) and r in allowed for r in refs) or refs[0] == refs[1]
            or not set(refs).intersection(focus)):
        return None
    if (all(ref.endswith('.adjusted_return') for ref in refs)
            or set(refs) == {'BTC.holding', 'BTC.realized_cost'}):
        return None  # Do not count price history alone or the same derived cost twice.
    for ref in refs:
        amount = allowed[ref].get('value')
        if (ref.endswith('.holding') and isinstance(amount, dict) and amount.get('metric') == 'amount_usd_per_share'
                and ref.split('.')[0] + '.adjusted_return' in refs):
            return None  # the same fund's return already includes distributions
    if any(ref.endswith('.closed_cash') for ref in refs) and all(
            ref.endswith(('.historical_exit_fee', '.closed_cash', '.booked_reward')) for ref in refs):
        return None  # cash received already includes the rewards and redemption fee
    if (all(ref.startswith('BNB.circulating') for ref in refs)
            or set(refs) == {'BNB.staking_net', 'BNB.pool_residual'}):
        return None  # overlapping supply observations alone cannot establish offsetting drivers
    return {k: allowed[k]['proof'] for k in refs}


def shared_holding_tests(discipline):
    """Detect an entire repeated decision test, never a shared premise alone."""
    from .trading_accounts import COMMON_EXPOSURES
    tests = {}
    for row in discipline.get('assessments', {}).values():
        if row.get('decision') != 'HOLD' or row.get('basis') == 'OBSERVED_SIZE':
            continue
        terms = tuple(_text(row.get(k)) for k in ('countercase', 'tradeoff', 'reconsider_when'))
        if all(terms):
            tests.setdefault(terms, []).append(set(row.get('assets', ())))
    repeated = []
    for rows in tests.values():
        assets = set().union(*rows)
        if len(rows) > 1 and len(assets) > 1 and not any(assets <= set(g) for g in COMMON_EXPOSURES.values()):
            repeated.append(sorted(assets))
    return repeated


def holding_review_scope(discipline, required):
    from .trading_accounts import COMMON_EXPOSURES
    live = set(required)
    common = [sorted(live.intersection(g)) for g in COMMON_EXPOSURES.values() if len(live.intersection(g)) > 1]
    review = sorted(live.intersection(a for group in shared_holding_tests(discipline) for a in group))
    scope = {'same_index': common, 'reassess': review}
    # A shared financial tradeoff across different unresolved holdings is a
    # reason to compare the evidence, not proof that the result is invalid.
    terms = {}
    for row in discipline.get('assessments', {}).values():
        if row.get('decision') == 'UNRESOLVED' and (text := _text(row.get('tradeoff'))):
            terms.setdefault(text, []).append(live.intersection(row.get('assets', ())))
    groups = [sorted(assets) for rows in terms.values() if sum(map(bool, rows)) > 1
              and len(assets := set().union(*rows)) > 1
              and not any(assets <= set(g) for g in COMMON_EXPOSURES.values())]
    if groups:
        scope['shared_tradeoff'] = groups
    return scope


def release_orders(studies, asset):
    '''Economic comparisons, excluding a mere quote, spread or depth refresh.'''
    return {route + '/' + unit: comparison['order']
            for route, units in (studies or {}).get(asset, {}).items() for unit, lot in units.items()
            if lot.get('basis') == 'AFTER_RELEASE_DEPTH_ONLY' and lot.get('requires')
            and (comparison := lot.get('holding_comparison')) and comparison.get('order')}


def _release_reference(spot, asset, case):
    from .codec import identity
    if not isinstance(case, str) or case not in release_orders(spot.get('release_tests'), asset):
        return None
    route, unit = case.rsplit('/', 1)
    lot = spot['release_tests'][asset][route][unit]
    return identity(spot['snapshot'], asset, case, lot)


def _retention_issues(spot):
    # A favorable hypothetical release challenges retaining a position. It
    # neither establishes executable proceeds nor selects the alternative.
    for row in spot.get('assessments', {}).values():
        if row.get('decision') != 'HOLD':
            continue
        reasons = {_text(row.get(k)) for k in ('reason','alternative','tradeoff','countercase',
                                              'reconsider_when','limitations')}
        test = _text(row.get('robustness'))
        for asset in row.get('assets', ()):
            if ('CASH_AHEAD' in release_orders(spot.get('release_tests'), asset).values()
                    and (not test or test in reasons)):
                yield (asset + ' 同量释放后，所列估值情景均低于净回款。若仍 HOLD，在 robustness 单独比较'
                       '持有用途、释放成本的打平点和改判条件。受限本身不构成持有理由')


_TOTAL_FEE = re.compile(
    r'(?:双边|买卖|往返)?(?:全成本|总成本|全部成本|全部费用|总费用|总费)'
    r'(?:须|应|需|仍)?(?:不超过|低于|高于|超过|小于|大于|上限为?|打平点为?|[<>≤≥])'
    r'约?(\d+\.\d{2,})(?![\d.%％]|个?基点|bps?)', re.I)


def _joint_cases(entry):
    """Compare like-for-like at par. A historical fee is a sensitivity, not a current spread."""
    if not entry or not entry.get('unit_only') or entry.get('unpriced') or entry.get('coverage_pct') != '100':
        return {}
    costs = entry.get('purchase_costs') or {}
    if (costs.get('basis') != 'HISTORICAL_BUY_COMMISSION_FIXED_USD_PARITY'
            or costs.get('currency') != entry.get('currency') or costs.get('period') != entry.get('period')
            or not costs.get('cost_basis_id') or not costs.get('paired_net')):
        return {}
    samples = {s['cash']: s for s in costs['sizes']}
    if len(samples) != len(costs['sizes']):
        return {}
    rows = {}
    for asset, amounts in costs['paired_net'].items():
        for cash, others in amounts.items():
            single = (costs.get('isolated_net', {}).get(asset, {}).get(cash) or {}).get('change_vs_cash')
            item = samples.get(cash)
            if not item or single is None or not item.get('single_risk_at_same_exit_fee', {}).get(asset):
                continue
            base, adverse = (item['scenarios'][k]['same_exit_fee'] for k in ('base','adverse'))
            if not Decimal(base) > 0 > Decimal(adverse):
                continue
            for other, net in others.items():
                if other == asset or Decimal(net) >= 0:
                    continue
                rows.setdefault(asset, {}).setdefault(cash, {})[other] = {
                    'asset': asset, 'other': other, 'amount': cash, 'currency': entry['currency'],
                    'period': entry['period'], 'paid_fee': item['paid_fee'], 'base': base,
                    'alone': single, 'joint': net, 'adverse': adverse, 'cost_basis': costs['cost_basis_id']}
                if contrast := _decline_contrast(costs, asset, other, cash):
                    rows[asset][cash][other]['shared_declines'] = contrast
    return rows


def _method_pending(check):
    # In earlier decisions the second period alone set method_changed.
    # Only actual new comparisons with an assessed result can settle it.
    if 'method_review_due' in check:
        return bool(check['method_review_due'])
    return len(check.get('periods') or ()) >= 2 and not check.get('new_comparisons')


def _decline_contrast(costs, asset, other, cash):
    """Actual shared declines can leave the entire basket on either side of cash."""
    study = costs.get('matched_returns') or {}
    if study.get('basis') != 'ADJUSTED_LEGS_SAME_EXIT_FEE' or costs.get('period') != 90:
        return
    rows = {}
    for row in study['rows']:
        if {asset, other} <= set(row['declined']) and cash in row['net_vs_cash']:
            net = Decimal(row['net_vs_cash'][cash])
            if abs(net) >= Decimal('0.005'):
                rows[row['to']] = f'{net:+.2f}'
    if rows and min(map(Decimal, rows.values())) < 0 < max(map(Decimal, rows.values())):
        return rows


def _decline_assessed(trial, outcome):
    """Match two opposite signed examples to this exact pair and debit, not percentages."""
    examples = (trial or {}).get('shared_declines') or {}
    if not examples or not outcome:
        return False
    normalized = outcome.translate(str.maketrans('＋−－', '+--'))
    tokens = re.findall(r'(?<![\d.])[+-]\s*\d+(?:\.\d+)?(?!\d|\.\d|\s*[%％])', normalized)
    observed = {Decimal(re.sub(r'\s+', '', t)) for t in tokens}
    signs = {Decimal(v) < 0 for v in examples.values() if Decimal(v) in observed}
    return len(signs) == 2


def joint_review(check, entry, second=False):
    """Reopen an available but unassessed check, or a reversal at unchanged fees."""
    if check.get('issue') not in ('VALUE','CONFLICT'):
        return
    rows = _joint_cases(entry).get(check.get('asset'))
    if not rows:
        return
    previous = check.get('reviewed_joint') or {}
    if previous:
        current = rows.get(previous['amount'], {}).get(previous['other'])
        if (current and current.get('shared_declines') and not previous.get('shared_declines')
                and 'shared_declines' not in check.get('used_comparisons', ())):
            return {k: sorted(v) for k, v in rows.items()}
        if current and current['cost_basis'] == previous['cost_basis'] and all(
                (Decimal(current[k]) > 0, Decimal(current[k]) < 0) ==
                (Decimal(previous[k]) > 0, Decimal(previous[k]) < 0) for k in ('base','alone','joint','adverse')):
            return
    elif not (second or _method_pending(check) or check.get('investigate_process')):
        return
    return {k: sorted(v) for k, v in rows.items()}


def _only_gap(text):
    """A bare execution gap cannot justify an economic risk preference."""
    claim = _text(text)
    # A cash label identifies a size, not a reason to reject it.
    claim = re.sub(r'(?<![A-Za-z])(?:[￥¥$])?\d[\d,]*(?:\.\d+)?(?:USDC|USDT|USD|U|美元|元)?(?:这|该)?档?', '', claim, flags=re.I)
    claim = claim.strip('、及和与/／，,的:：()（）')
    if not claim:
        return True
    return bool(re.fullmatch(
        r'(?:仅因|只因|由于|因为|因|目前|当前|本轮|暂时|仍|尚|暂|还|实际|同量|真实|[，,、和与])*(?:'
        r'(?:费用|成交|报价|费率|手续费|成本|到账|返还|入账|账户|资金|余额|证据|信息|数据|执行条件|条件|权限|付款|赎回|披露|市场|状态|价格|开盘|通道|净额|估值|资料|[及和与、])*(?:仍|尚|暂|还)?'
        r'(?:未知|不足|待核|不明|不清楚|不确定|无法核实|未核实|未确认|未取得|缺失|未披露|不全|未齐|未开盘|休市|UNKNOWN)|'
        r'(?:没有|缺少|无法核实|尚无|未取得)(?:实际|当前|确切|真实)?(?:报价|费用|证据|数据|费率|到账|披露|估值|信息))'
        r'(?:[，,。]|因此|所以|故|先|暂|建议|本期|本轮|当前|决定|只能|选择|等待|等候|暂停|观望|保留现金|'
        r'不补仓|不投|不加仓|减档|不追加|待核|延期|延后|推迟|暂缓|跳过|定投|投入)*',
        claim, re.I))


def _requires_par(when, hurdle=None):
    """Look at action conditions only. A sensitivity or less pressure is not a par requirement."""
    for clause in re.split(r'[。；;\n]', when or ''):
        clause = _text(clause)
        if not clause:
            continue
        # Do not treat a rejection of the premise as the premise.
        if re.search(r'(?:不以|无需|无须|不必|并非|不用|不要求|不需|不强求|不把|不将|即使未|不作为|不是|并不要求|仅作|只作|允许浮亏|无需保本|不设|即便|仍未覆盖|尚未覆盖|没有覆盖)', clause):
            continue
        if re.search(r'(?:填平|补平|抵尽|全额弥补|足额覆盖|完全覆盖)(?:[^，,。；;]{0,12})压力(?:损失|缺口|回撤|与成本|亏损)?'
                     r'|压力[^，,。；;]{0,12}(?:保本|抵平|打平线|不亏|无亏损|盈亏平衡线)'
                     r'|(?:净回款?|净返还)(?:超过|高于|越过|跨过|达到)(?:本组|整组)?压力(?:门槛|线)'
                     r'|(?:净回款|净返还|同量退出|净收回|实际回款|本金)(?:必须|需要|需|同时|足以|可同时|可)?覆盖(?:同周期|本组|小档|追加|整组)?压力(?:损失|亏损|与成本|全部损失)', clause):
            return True
        # A condition can require par in the losing branch even when
        # the favorable branch quotes a rounded or independent threshold.
        if re.search(r'压力(?:净回|回收|退出|可回收)?打平(?:值|边界|要求|点|并以|才能|才|再)'
                     r'|(?:不达|低于)(?:压力)?打平(?:则|时|就)?(?:继续|只|先|仍)?(?:留存|保留|等待|不投|不补)'
                     r'|(?:未能|无法|不足以)(?:支持|覆盖)[^，,。；;]{0,8}压力所需净回[^。；;]{0,15}(?:保留|等待|不投|不补)', clause):
            return True
        if not hurdle or Decimal(hurdle) <= 0:
            continue
        # A quoted net requirement may reflect a different risk appetite.
        # Only match the actual par proceeds within the published precision.
        for match in re.finditer(r'压力(?:时|下|情景下)?(?:[A-Z]{2,10})?(?:合计)?(?:净回(?:款|收)?|回收)(?:至少|不低于|超过|高于|跨过|达到|需)?约?'
                                 r'(\d+(?:\.\d+)?)(?![\d.%％])', clause):
            amount = Decimal(match.group(1))
            precision = amount.as_tuple().exponent
            if -8 <= precision < 0 and abs(Decimal(hurdle) - amount) <= Decimal(5).scaleb(precision - 1):
                return True
    return False


def _loss_reason(source, amounts):
    """A stricter economic choice needs its own reason at the size actually compared."""
    text = source.get('loss_reason')
    why = _text(text)
    return bool(why and not _only_gap(why) and
                why not in {_text(source.get(k)) for k in ('why','countercase','flip','tested','outcome','next')} and
                (not amounts or amounts <= cash_tokens(text)))


def _unjustified_hurdle(group):
    recovery, ex = group.get('recovery') or {}, group.get('exception') or {}
    trade = recovery.get('risk_tradeoff') or {}
    if not (ex.get('issue') in ('VALUE','CONFLICT') or trade):
        return
    sides = ex.get('if_clear') or {}
    alternatives = [ex.get('flip'), sides.get('more'), sides.get('less'), trade.get('flip'),
                    recovery.get('reconsider_when')]
    entry = group.get('entry_test') or {}
    trial = entry.get('quoted_exit') or {}
    if not any(_requires_par(t, (trial.get('required_net_exit') or {}).get('ADVERSE')) for t in alternatives):
        return
    amount = (entry.get('quoted_exit') or {}).get('amount') if ex else (
        trade.get('amount') if not trade.get('unit_only') else None)
    sizes = {Decimal(amount)} if amount else set()
    if not _loss_reason(ex or trade, sizes):
        return 'exception' if ex else 'recovery.risk_tradeoff'


def pressure_issues(members):
    """A break-even line describes a scenario. Do not silently make it a policy for taking risk."""
    errors = []
    for subject, member in members.items():
        result = member['result']
        if member['policy']['kind'] == 'MONTHLY':
            comparison = result.get('comparison_at_price') or {}
            trade = comparison.get('risk_tradeoff')
            if not isinstance(trade, dict) or result.get('amount') is None:
                continue
            above = {Decimal(row['amount']) for row in comparison.get('branches') or ()
                     if Decimal(row['amount']) > Decimal(result['amount']) and _requires_par(row.get('when'))}
            if above and not _loss_reason(trade, above):
                sizes = '、'.join(dec._amount_text(v) for v in sorted(above))
                errors.append(subject + ' ' + sizes + ' 档把压力打平当作恢复条件。重比允许小额浮亏时的机会和永久损失，'
                              '先核最强备选。确需保本才用 risk_tradeoff.loss_reason 引对应金额和本组独立理由')
        if member['policy']['kind'] != 'TOPUP':
            continue
        for name, group in result.get('topup', {}).get('groups', {}).items():
            if field := _unjustified_hurdle(group):
                errors.append(name + ' 首批把压力打平当作改判条件。核小额可承受损失、错过收益及不可逆风险。'
                              '确需保本才用 ' + field + '.loss_reason 引对应实测档及独立理由，不能只因未知而搁置')
    return errors


def _unmeasured_cost_interval(group):
    """A single historical sensitivity cannot establish a present all-in price range."""
    entry, ex = group.get('entry_test') or {}, group.get('exception') or {}
    if (not entry.get('unit_only') or not entry.get('purchase_costs') or group.get('cases')
            or (group.get('economics') or {}).get('direction_basis') != 'OPEN_COMPARISON'):
        return
    balance = (ex.get('conflict') or {}).get('balance') or ''
    if (re.search(r'(?:落在|横跨|跨越|跨|位于)(?:同量|当前|本次)*(?:真实|实际|实测)(?:净|双向|全部|全)*成本区间', balance)
            and not re.search(r'未能|未取得|未实测|不(?:能|足以)|无法|假设', balance)):
        return '当前没有同量实付成本区间。历史实扣只是敏感性。在同样正常返还和固定成本下，先比较经济得失，再单列执行限制'


_LOT_MONEY = r'(\d{1,12}\.\d{2,8})(?![\d%％])'
_FLAT_PAIR = re.compile(r'(?:持平|平值|原价退出|同价退出|平价退出)(?:时|后)?(?:整组|整批)?'
                        r'基础(?:净差)?约?([+\-−])' + _LOT_MONEY + r'(?:USDC|USDT)?[、，,/]压力(?:净差)?约?([+\-−])' + _LOT_MONEY)
_EXIT_PAIR = re.compile(r'基础(?:打平)?(?:需|要)?(?:合计)?净回(?:至少|约|需)?' + _LOT_MONEY +
                        r'(?:USDC|USDT)?[、，,/]压力(?:需)?(?:净回)?约?' + _LOT_MONEY)


def _quoted_claim(group, trial):
    """Only compare an explicit current lot or its paired scenarios, never an independent risk discount."""
    first, unit = Decimal(trial['amount']), trial['currency']
    sizes = {Decimal(c['amount']) for c in group.get('cases', []) if c.get('amount')} | {first}
    flat = (trial.get('loss_test') or {}).get('changes') or {}
    need = trial.get('required_net_exit') or {}
    ex = group.get('exception') or {}
    passages = [group.get(k) for k in ('reason', 'reconsider_when')]
    for item in (ex, ex.get('if_clear'), ex.get('conflict'), group.get('recovery'),
                 (group.get('recovery') or {}).get('risk_tradeoff')):
        if isinstance(item, dict):
            passages.extend(v for v in item.values() if isinstance(v, str))

    def wrong(numbers, amounts):
        # Allow ordinary rounding at the precision of the statement.
        return any(value is not None and abs(Decimal(raw) - Decimal(value)) >
                   Decimal(5).scaleb(Decimal(raw).as_tuple().exponent - 1) + Decimal('0.0000005')
                   for raw, value in zip(numbers, amounts))

    lot = re.compile(r'(?<![\d.,+\-−])' + _LOT_MONEY + re.escape(unit) + r'(?:现价|原配比)?(首档|首批|档|试算)?')
    for sentence in dict.fromkeys(_text(s) for s in passages if isinstance(s, str)):
        for clause in re.split(r'[。！？\n]', sentence):
            if re.search(r'前轮|上轮|此前|上次|原先|历史|昨日|旧档|旧价|原报价|假设另|若改|计划日|定投', clause):
                continue
            mentions_first = False
            for match in lot.finditer(clause):
                before = clause[:match.start()]
                amount = Decimal(match[1])
                marked = (match[2] or '').startswith('首') or before.endswith(('首批', '首档', '第一档'))
                if not marked and not match[2]:
                    continue
                if amount not in ({first} if marked else sizes):
                    return f'档位 {amount} {unit}'
                mentions_first |= amount == first
            if not mentions_first or re.search(r'相邻|次档|第二档|另档|安全边际|折让|缓冲|另计|额外成本|未计费', clause):
                continue
            for pick in _FLAT_PAIR.finditer(clause):
                values = [(pick[k] + pick[k + 1]).replace('−', '-') for k in (1, 3)]
                if wrong(values, (flat.get(k, {}).get('if_flat') for k in ('BASE', 'ADVERSE'))):
                    return '未估腿同价退出时的整批净差'
            for pick in _EXIT_PAIR.finditer(clause):
                if wrong(pick.groups(), (need.get(k) for k in ('BASE', 'ADVERSE'))):
                    return '打平所需的净回款'


def _quoted_scope_issue(group):
    trial = (group.get('entry_test') or {}).get('quoted_exit') or {}
    if not trial.get('amount') or not trial.get('currency') or trial.get('basis') != 'SAME_VERIFIED_RATE_AND_FX':
        return
    if not (field := _quoted_claim(group, trial)):
        return
    flat = (trial.get('loss_test') or {}).get('changes') or {}
    need = trial.get('required_net_exit') or {}
    correction = f"首批试算的{field}与本次盘口不符。首档 {trial['amount']} {trial['currency']}"
    if all(k in need and flat.get(k, {}).get('if_flat') for k in ('BASE', 'ADVERSE')):
        correction += (f"。未估腿同价退出时，整批相对留存基础 {Decimal(flat['BASE']['if_flat']):+.2f}、"
                       f"压力 {Decimal(flat['ADVERSE']['if_flat']):+.2f}，对应打平需净回 "
                       f"{Decimal(need['BASE']):.2f}、{Decimal(need['ADVERSE']):.2f} {trial['currency']}")
    return correction + '。按最新盘口重评收益、压力和条件分支，勿只换档位数字'


def _entry_correction(group):
    return _quoted_scope_issue(group) or fee_scope_issue(group) or _unmeasured_cost_interval(group)


def fee_scope_issue(group):
    """Catch a historical net residual used verbatim as the all-in hurdle.

    Only compare explicit monetary thresholds with this group's own frozen
    debit and fees. Leave independent risk discounts and extra costs alone.
    Older records have no before_fees field. Do not mutate their evidence.
    """
    costs = (group.get('entry_test') or {}).get('purchase_costs') or {}
    if costs.get('basis') != 'HISTORICAL_BUY_COMMISSION_FIXED_USD_PARITY':
        return
    ex = group.get('exception') or {}
    clauses = [group.get(k) for k in ('reason', 'reconsider_when')]
    for source in (ex, group.get('recovery'), ex.get('conflict'), ex.get('if_clear')):
        if isinstance(source, dict):
            clauses.extend(v for v in source.values() if isinstance(v, str))
    thresholds = []
    for clause in re.split('[。；，！？]', _text('。'.join(c for c in clauses if isinstance(c, str)))):
        for m in _TOTAL_FEE.finditer(clause):
            if not re.search('额外|新增|余下|剩余|另付|再付|安全边际|折让|保守|留出|折扣|缓冲|并非|不能当', clause):
                thresholds.append(Decimal(m[1]))
    if not thresholds:
        return
    rows = []
    for size in costs.get('sizes') or []:
        for case, scenario in size.get('scenarios', {}).items():
            try:
                paid, cash = Decimal(size['paid_fee']), Decimal(size['cash'])
                after, net = Decimal(scenario['after_buy']), Decimal(scenario['same_exit_fee'])
                if not (cash > paid > 0 and abs(after - paid - net) < Decimal('1e-12')):
                    continue
            except (InvalidOperation, TypeError, KeyError):
                continue
            rows.append((after + paid, after, net, cash, paid, case))
    for threshold in thresholds:
        tolerance = Decimal('0.5').scaleb(threshold.as_tuple().exponent)
        if threshold <= 0 or any(abs(gross - threshold) <= tolerance for gross, *_ in rows):
            continue
        for gross, after, net, cash, paid, case in rows:
            if min(abs(net - threshold), abs(after - threshold)) <= tolerance:
                return (f'历史扣款 {cash} 的 {case} 情景按原本金 {cash-paid}，全部费用打平点约 {gross:.2f}。'
                        f'扣买入费后为 {after:.2f}，假设再扣同额卖费后为 {net:.2f}。'
                        f'不能直接用 {threshold} 作全成本界线。按当前本金、费用与风险重比首批和留现')


def _mark_return_issues(data):
    """Check explicit entry-vs-terminal statements against the same dated leg.

    Never grade an unqualified forecast, a different horizon, an entry band
    or a cost estimate as if it were a quoted gross return.
    """
    comparison = data.get('comparison_at_price') or {}
    legs = (comparison.get('reference_scenarios') or {}).get('legs') or {}
    line = re.sub(r'\s+', '', data.get('reason') or '')
    for asset, leg in legs.items():
        mark = leg.get('mark') or {}
        raw = (leg.get('gross_pct') or {}).get('base')
        days = leg.get('period')
        if (raw is None or mark.get('kind') != 'PUBLIC_ASK' or not mark.get('price')
                or not str(days).isdigit() or not mark.get('currency')):
            continue
        gross = Decimal(raw)
        if not gross.is_finite() or gross <= -100:
            continue
        premium = -100 * gross / (100 + gross)
        # Only an explicit reciprocal error is unambiguous. Rounding to a
        # whole percentage point may put both answers in the same bucket.
        pattern = (r'(?<![A-Za-z0-9])' + re.escape(asset) + '(?:' + re.escape(mark['currency']) + ')?'
                   r'(?:买价|卖一|买入价)(?:为)?(?P<price>\d[\d,]*(?:\.\d+)?)?(?P<side>高于|低于|对应)'
                   + str(days) + r'(?:天|日)基(?:础|准)(?:终值|价值|估值)?(?P<ret>毛回报?|费前回报)?'
                   r'(?:约为?|为)?(?P<value>[+\-−]?\d+(?:\.\d{1,6})?)[%％]')
        for match in re.finditer(pattern, line):
            price, side, ret, value = match.group('price', 'side', 'ret', 'value')
            if (price and Decimal(price.replace(',', '')) != Decimal(mark['price'])) or bool(ret) != (side == '对应'):
                continue
            claim = Decimal(value.replace('−', '-'))
            if side == '低于':
                claim = -abs(claim)
            correct, inverse = (gross, premium) if ret else (premium, gross)
            tolerance = Decimal(5).scaleb(claim.as_tuple().exponent - 1)
            if abs(claim - correct) > tolerance and abs(abs(claim) - abs(inverse)) <= tolerance:
                yield (f"{asset} 的 {days} 天基础计价分母有误。卖一 {mark['price']} {mark['currency']}，"
                       f"价格相对终值 {premium:+.2f}%，终值相对买价的费前回报 {gross:+.2f}%。"
                       "按本组原档和固定汇率核算，另核实际费用及选择")
                break


def _lot_issue(name, plan, group, observations):
    """Reconcile the conditional amount, decision, quotation and chosen independent facts."""
    review = group.get('recovery') or {}
    risk = review.get('risk_tradeoff') or {}
    conditional = review.get('conditional') or {}
    choice = conditional.get('quoted_first') or {}
    economics = group.get('economics') or {}
    entry = group.get('entry_test') or {}
    quote = entry.get('quoted_exit') or {}
    test = quote.get('cash_comparison') or {}
    weight = (review.get('basis') or {}).get('source')
    message = name + ' 原配比实测与持有依据、条件金额、两侧取舍或可执行状态不符'
    if not (risk.get('cash_comparison') or choice or economics.get('direction_basis') == 'QUOTED_FIRST'):
        return
    focus = next((a for a, k in test.get('drivers', {}).items() if k == weight), None)
    if (not focus or test.get('amount') != entry.get('increment') or test.get('amount') != quote.get('amount')
            or test.get('currency') != group.get('currency') or name in plan.get('approved_groups', {})
            or not group.get('cases') or group.get('exception') or group.get('planned_amount')):
        return message
    first = min(group['cases'], key=lambda c: Decimal(c['amount']))
    measured = _quoted_exit_test(first, group['weights'], group['currency'])
    if (not measured or any(measured[k] != quote.get(k) for k in measured)
            or measured['amount'] != test.get('amount') or measured['horizon_days'] != test.get('horizon_days')
            or set(measured['assets']) != set(test.get('unpriced', test['drivers']))
            or _paid_loss_test(first, measured) != quote.get('loss_test')
            or _cash_boundary(first, measured) != {k: test.get(k) for k in ('amount', 'debit', 'scenarios')}):
        return message
    if 'unpriced' in test:
        held = (group.get('holding_evidence') or {}).get('observed') or {}
        if (not risk.get('cash_comparison') or not _covered_loss(first, quote, focus)
                or test['drivers'] != {focus: held.get(focus, {}).get('source')}
                or held[focus].get('state') != first['leg_values'][focus]['state']
                or test['countercase'] != _peak_move(quote, Decimal(0))):
            return message
    if risk.get('cash_comparison'):
        if (conditional or risk['cash_comparison'] != test or risk['amount'] != test['amount']
                or risk['source'] != weight or group['decision'] != 'WAIT' or review['stance'] == 'PAUSED'
                or group.get('amount') != '0' or name in plan.get('conditional_amounts', {})
                or economics.get('direction') != 'HOLD' or economics.get('direction_basis') != 'INCREMENTAL_RISK'
                or not _boundary_assessed(test, risk.get('why'), risk.get('countercase'), risk.get('residual'))):
            return message
        return
    if (not choice or not conditional_preference(group) or group.get('decision') != 'UNRESOLVED'
            or group.get('amount') is not None or economics.get('direction') != 'ADD'
            or economics.get('direction_basis') != 'QUOTED_FIRST' or economics.get('thesis') != 'INTACT'
            or economics.get('value') != 'COVERED_ONLY' or not test.get('larger')
            or Decimal(test['scenarios']['BASE']['net_minus_cash']) <= 0
            or conditional.get('amount') != test['amount'] or choice.get('amount') != test['amount']
            or conditional.get('larger') != test['larger']['amount']
            or plan.get('conditional_amounts', {}).get(name) != test['amount'] or not choice.get('observations')
            or not _boundary_assessed(test, choice.get('balance'), conditional.get('size_reason'))):
        return message
    if observations is not None and choice['observations'] != _conflict(
            {'asset': focus, 'issue': 'VALUE', 'conflict': choice}, 'topup/' + name, set(test['drivers']), observations):
        return message


def issues(portfolio, members, *, at=None, observations=None):
    """Also read earlier methods without treating their sequence numbers as acceptance."""
    errors = [asset + ' 同轮已核全量在现货且可用，不能仍按小额现货或解除抵押推导选择。重核同量退出成本及持有价值'
              for asset in wallet_conflicts(portfolio, members, at=at)]
    decisions, risk_choices = {}, {}
    for subject, payload in members.items():
        data = payload['result']
        if payload['policy']['kind'] == 'MONTHLY':
            errors.extend(_mark_return_issues(data))
            decisions[subject] = data
            risk_choices['monthly/' + subject] = data.get('comparison_at_price') or {}
        elif payload['policy']['kind'] == 'TOPUP':
            from .trading_access import missed_exit_evidence
            for name, group in data.get('topup', {}).get('groups', {}).items():
                if mismatch := _lot_issue(name, data['topup'], group, observations):
                    errors.append(mismatch)
                if missed := missed_exit_evidence(group):
                    errors.append('、'.join(missed) + ' 已有场内交易资料，按本组原件重核退出。兑换和赎回分别判断')
                if correction := _entry_correction(group):
                    errors.append(name + ' ' + correction)
                recovery = group.get('recovery') or {}
                conditional = recovery.get('conditional') or {}
                if (group.get('economics') or {}).get('direction_basis') == 'REFERENCE_ENTRY' or conditional.get('reference'):
                    item = conditional.get('reference') or {}
                    verified = _joint_cases(group.get('entry_test')).get(item.get('asset'), {}).get(
                        conditional.get('amount'), {}).get(item.get('other'))
                    if (not verified or item != verified or Decimal(item['alone']) <= 0
                            or group.get('decision') != 'UNRESOLVED' or group.get('amount') is not None
                            or not _text(conditional.get('size_reason')) or not conditional_preference(group)
                            or (group.get('economics') or {}).get('direction_basis') != 'REFERENCE_ENTRY'
                            or (group.get('economics') or {}).get('direction') != 'ADD'
                            or data['topup'].get('conditional_amounts', {}).get(name) != item.get('amount')
                            or name in data['topup'].get('approved_groups', {})):
                        errors.append(name + ' 历史实扣敏感性的条件首选与报价、费用、金额或占款不一致')
                risk_choices['topup/' + name] = recovery
    # A common trigger may matter to both activities, but a condition for
    # changing the next contribution cannot explain today's marginal lot.
    switches = {_text((monthly.get(field) or {}).get('switch_when')) for monthly in decisions.values()
                for field in ('comparison_at_price', 'risk_acceptance', 'unranked_comparison')} - {''}
    reused = {}
    for name, choice in risk_choices.items():
        if name.startswith('topup/'):
            copied = [k for k in ('now', 'wait_price', 'wait_evidence', 'reconsider_when')
                      if _text(choice.get(k)) in switches]
            if copied:
                errors.append(name + ' 的 ' + '、'.join(copied) + ' 重复定投改判条件，单独比较现在首批的收益和等待代价')
        trade = choice.get('risk_tradeoff')
        if isinstance(trade, dict):
            reasons = tuple(_text(trade.get(k)) for k in ('why', 'countercase', 'flip'))
            if _only_gap(trade.get('why')):
                errors.append(name + ' 未核实的条件本身不能决定风险取舍。按已核增量损失和错过的收益重比')
            if all(reasons):
                reused.setdefault(reasons, []).append(name)
    for names in reused.values():
        if len(names) > 1:
            errors.append('、'.join(names) + ' 完整复用了同一风险取舍。按各自期限、增量敞口与最强备选重评')
    for assets in shared_holding_tests(portfolio.get('spot_discipline', {})):
        errors.append('、'.join(assets) + ' 对不同持仓共用了整套反证、资金取舍和改判条件。'
                      '按各自持有依据、同量退出净额和最强替代用途复核')
    challenges = {}
    for subject, data in decisions.items():
        study = data.get('comparison_at_price') or data.get('unranked_comparison') or {}
        timing = study.get('timing')
        if timing is None:
            # Earlier approvals remain readable. The next live assessment
            # requires the time comparison before reusing those members.
            continue
        reason = _text(timing.get('reason'))
        if _only_gap(reason):
            errors.append(subject + ' 不能仅因未知条件选择延期或不投。比较计划日与本月剩余时间能消除的风险及错过参与的代价')
        elif reason:
            challenges.setdefault(('定投时点取舍', reason), []).append('monthly/' + subject)
        if (timing.get('window', {}).get('planned_date') != data.get('planned_date')
                or (data.get('decision') == 'DEFER') != bool(timing.get('review_at'))
                or timing.get('defer_until') != data.get('defer_until')):
            errors.append(subject + ' 定投时点与原计划、延期或复评不符')
    checks = {k: row['exception'] for k, row, _ in _exception_rows(portfolio, members) if row.get('exception')}
    errors.extend(key + ' ' + advice for key, advice in _balance_review(checks).items())
    spot = portfolio.get('spot_discipline', {})
    errors.extend(_retention_issues(spot))
    for name, item in spot.get('assessments', {}).items():
        impact = _text(item.get('report_impact'))
        if impact and item.get('decision') == 'UNRESOLVED':
            challenges.setdefault(('持仓报告句，需给本项实际影响', impact), []).append('holding/' + name)
    for key, row, assets in _exception_rows(portfolio, members):
        check = row.get('exception') or {}
        if check:
            if observations is not None:
                grounded = _conflict(check, key, assets, observations)
            else:
                prior = portfolio.get('decision_review', {}).get(key) or {}
                grounded = (check.get('conflict') and prior.get('conflict') == check['conflict']
                            and prior.get('observations'))
            unverified = _unverified_claim(check, key)
            if unverified:
                errors.append(key + ' 可转额度、手续费、到账时间及担保占用只限执行。先比较同量正常清偿与保留用途。'
                              '确实影响本金才在 conflict.ground 标注实际争议。RIGHTS 取 TITLE、SEGREGATION 或 RETURN，'
                              'PRINCIPAL 取 OBLIGOR、SOLVENCY 或 PERFORMANCE，并在 balance 说明何种损失会翻转判断')
            elif check.get('issue') in ('RIGHTS', 'PRINCIPAL') and not (check.get('conflict') or {}).get('missing'):
                errors.append(key + ' 经营、标价或过往收益不能证明权属或本金争议。先假设正常偿付和退出，'
                              '能排序则保留首选，仅限执行。确属关键事实缺失，说明哪项具体权利或损失、独立替代核验与临界影响')
            if not grounded and not unverified:
                errors.append(key + ' 未说明两项现有经济事实为何相抵、改小金额或附条件仍不能排序。先比较有据首选，'
                              '仅实质冲突填 exception.conflict={more,less,balance}，两边分别引本组实测键')
            elif grounded and check['conflict'].get('balance'):
                challenges.setdefault(('无法缩小或附条件的依据', _text(check['conflict']['balance'])), []).append(key)
            # Shared sources are allowed. Each choice needs its own economic
            # reversal, including a comparison with usable access and funding.
            sides = check.get('if_clear') or {}
            more, less = (_text(sides.get(k)) for k in ('more', 'less'))
            other = {_text(check.get(k)) for k in ('tested', 'countercase', 'flip', 'next')}
            if not more or not less or more == less or other.intersection((more, less)):
                errors.append(key + ' 假定执行已可行，分别说明多承担和少承担风险如何胜出。已有首选时只标执行限制')
            for field, text in (('反证', check.get('countercase')), ('增持依据', more), ('减量依据', less)):
                if _text(text):
                    challenges.setdefault((field, _text(text)), []).append(key)
            if key.startswith('monthly/') and not row.get('unranked_comparison', {}).get('increments'):
                errors.append(key + ' 缺已比较档位之间的增量估值或实际覆盖缺口')
            if key.startswith('topup/') and not row.get('entry_test'):
                errors.append(key + ' 缺首批增量比较或实际覆盖缺口')
            if key.startswith('topup/') and 'decision_review' in portfolio:
                saved = (portfolio.get('decision_review') or {}).get(key) or {}
                entry = row.get('entry_test')
                selected = check.get('joint_test')
                if selected or saved.get('joint_test'):
                    target = _joint_cases(entry).get(check['asset'], {}).get(check.get('risk_cash'), {}).get(check.get('paired_with'))
                    if not selected or selected != target or saved.get('joint_test') != selected or (
                            not _text(check.get('outcome')) or check['outcome'] != saved.get('outcome')):
                        errors.append(key + ' 核同额联动压力下首批与留存的比较、原始费用和采用结果')
                if joint_review(saved, entry) and not selected:
                    errors.append(key + ' 两次观察后仍未按同一成本和正常返还比较联动承压，须重排首批和留现')
                order, _ = _fee_review({}, entry)
                if saved.get('fee_order') != order or (saved.get('fee_change') and (
                        not _text(check.get('outcome')) or check['outcome'] != saved.get('outcome'))):
                    errors.append(key + ' 核同配比扣款下的排序、复核结果及组合采用')
                if (saved.get('increment_test') and
                        shared_increment(members, key.split('/', 1)[1]) != saved['increment_test']) or (
                        saved.get('increment_reviewed') and (not saved.get('increment_test') or
                        saved.get('reviewed_increment') != _increment_basis(saved['increment_test']) or
                        not saved.get('reviewed_size_tradeoff') or
                        _size_review(check, saved['increment_test']) != saved.get('reviewed_size_tradeoff') or
                        _size_review(saved, saved['increment_test']) != saved['reviewed_size_tradeoff'])):
                    errors.append(key + ' 核同一风险下定投未追加金额与当下首批的对照及复核结果')
            if key.startswith('holding/') and check.get('issue') == 'EXPOSURE':
                test = row.get('exit_test') or {}
                if test.get('quantity'):
                    errors.append(key + ' 已核数量或两份签名数量折算同一美分，重评共同数量。单列对账和执行限制')
                unit = test.get('per_unit') or {}
                if unit.get('quantity_gap') or unit.get('conditional_only'):
                    errors.append(key + ' 已有每份基础和压力价值。单列份额与报价缺口，按单位经济依据重评条件方向')
            if key.startswith('holding/') and not row.get('exit_test'):
                errors.append(key + ' 缺同量有利退出与持有的比较或实际覆盖缺口')
            if key.startswith('holding/') and 'decision_review' in portfolio:
                saved = (portfolio.get('decision_review') or {}).get(key) or {}
                order = release_orders(spot.get('release_tests'), check.get('asset'))
                case = check.get('release_case')
                selected = _release_reference(spot, check.get('asset'), case)
                if (order != saved.get('release_order', {}) or saved.get('release_ref') != selected
                        or case != saved.get('release_case') or (case and not selected)
                        or (saved.get('release_change') and
                            (case not in saved['release_change'] or not _text(check.get('outcome'))
                             or check['outcome'] != saved.get('outcome')))):
                    errors.append(key + ' 核同量逐档退出、买回代价和本次复核结果')
        if not check:
            errors.append(key + ' 缺针对未决的反向比较、取证和下一次复核')
        elif not valid_check(check, assets):
            errors.append(key + ' 未决依据不完整或超出标的范围')
        elif at and millis(check['review_at']) <= millis(at):
            errors.append(key + ' 复评已到期')
        if key.startswith('topup/'):
            monthly = decisions.get(key.split('/', 1)[1]) or {}
            if row.get('gap') and _text(monthly.get('gap')) == _text(row['gap']):
                errors.append(key + ' 补仓直接复用了定投缺口，分别比较首批、等价格和等证据的边际得失')
        if key.startswith('monthly/'):
            comparison = row.get('unranked_comparison', {})
            if len({b['amount'] for b in comparison.get('branches', [])}) < 2:
                errors.append(key + ' 缺能翻转排序的两个不同金额')
    for (field, _), keys in challenges.items():
        if len(keys) > 1:
            errors.append('、'.join(keys) + ' 共用了' + field + '。按各自资产、金额和用途判断备选的得失')
    choice = portfolio.get('choice', {})
    if choice.get('response_needed') is None and not any(
            valid_check(row.get('exception'), assets) for _, row, assets in _exception_rows(portfolio, members)):
        errors.append('风险应对缺判断。仅实质未决可使对应风险暂时无法排序，到账、开盘和支付限制须单列')
    preferred = choice.get('preferred') or portfolio.get('conclusion') or ''
    # The adopted members are authoritative. Do not let the lead overwrite a
    # decision. Unrelated hedge/position language must remain independent.
    if decisions and not any(d['decision'] in ('DEFER', 'SKIP') for d in decisions.values()):
        for clause in re.split(r'[。！？；\n]', preferred):
            if (re.search(r'定投|每月|当月|本月|计划日|[一二三四五六七八九十\d]+月\d+日|三组|全部组', clause)
                    and re.search(r'暂缓|延后|延期|暂停|停止定投|本期不投', clause)
                    and not re.search(r'不(?:再|应|宜|必)?(?:暂缓|延后|延期|暂停)|无需(?:暂停|延期)', clause)):
                errors.append('首选与定投决定冲突，原币、休市和缺数不能代替延期或停投决定')
                break
    return errors


def valid_check(check, assets):
    if not isinstance(check, dict) or check.get('asset') not in assets:
        return False
    fields = {_text(check.get(k)) for k in ('tested', 'countercase', 'flip', 'next')}
    return (check.get('issue') in ('VALUE', 'RIGHTS', 'PRINCIPAL', 'EXPOSURE', 'CONFLICT') and
            len(fields) == 4 and '' not in fields and isinstance(check.get('review_at'), str))


def exception(row, assets, at, end, *, path, entry_test=None):
    """A known temporary market closure is not an investment exception."""
    item = row.get('exception')
    # When no earlier check was chosen, expiration is the next mandatory
    # review. It never proves that a market opened or a filing arrived.
    if isinstance(item, dict) and 'review_at' not in item and isinstance(end, str):
        item = {**item, 'review_at': end}
    if not valid_check(item, assets):
        raise Conflict(path + ' 如确实无法排序，给 exception={asset,issue:VALUE/RIGHTS/PRINCIPAL/EXPOSURE/CONFLICT,'
                       'tested,countercase,flip,next}。先核可得原件和替代估值，说明相反选择怎样成立、'
                       '改变排序的边界和明确取证时点。仅执行条件未齐须保留经济首选。')
    if not millis(at) < millis(item['review_at']) <= millis(end):
        raise Conflict(path + ' 给仍有效的下一次核查时间，不能晚于本判断的有效期')
    if _text(item['tested']) in {_text(row.get(k)) for k in ('reason', 'gap', 'limitations')}:
        raise Conflict(path + ' tested 要说明实测过的边界或独立来源，不能重复缺口')
    check = {k: item[k].strip() for k in ('asset', 'issue', 'tested', 'countercase', 'flip', 'next', 'review_at')}
    if isinstance(item.get('if_clear'), dict):
        check['if_clear'] = {k: item['if_clear'][k].strip() for k in ('more', 'less')
                             if _text(item['if_clear'].get(k))}
    if isinstance(item.get('conflict'), dict):
        check['conflict'] = {k: item['conflict'][k].strip()
                             for k in ('more', 'less', 'balance', 'missing', 'alternative', 'ground')
                             if _text(item['conflict'].get(k))}
    if _text(item.get('outcome')):
        check['outcome'] = item['outcome'].strip()
    test = ((entry_test or {}).get('quoted_exit') or {}).get('cash_comparison')
    if test and check['issue'] in ('VALUE', 'CONFLICT'):
        outcome = check.get('outcome')
        if (not outcome or _only_gap(outcome)
                or _text(outcome) in {_text(check[k]) for k in ('tested', 'countercase', 'flip', 'next')}
                or not _boundary_assessed(test, outcome, check['countercase'])):
            raise Conflict(path + ' 先用实测重排。仍冲突时在 exception.outcome 解释两侧经营依据如何翻转首批，'
                           '与 countercase 合计写同档压力及最强反例的带符号净差，精确到分。')
    if 'loss_reason' in item:
        if not entry_test or item['issue'] not in ('VALUE', 'CONFLICT'):
            raise Conflict(path + ' 首批压力取舍限本组额外风险比较')
        check['loss_reason'] = dec._text(item['loss_reason'], 'why the measured loss at this size is unacceptable')
    if 'size_tradeoff' in item:
        if not entry_test or item['issue'] not in ('VALUE', 'CONFLICT') or not _text(item['size_tradeoff']):
            raise Conflict(path + ' size_tradeoff 只用于核同风险下的首批与定投未追加部分')
        check['size_tradeoff'] = item['size_tradeoff'].strip()
    if 'release_case' in item:
        case = item['release_case']
        if (entry_test or item['issue'] not in ('VALUE', 'CONFLICT') or not isinstance(case, str)
                or not case.strip() or not check.get('outcome')):
            raise Conflict(path + ' release_case 仅引本轮持仓的逐档退出比较，另给 outcome 说明实际影响')
        check['release_case'] = case.strip()
    if 'risk_source' in item:
        trial = (entry_test or {}).get('single_risk') or {}
        driver = item['risk_source']
        if (check['issue'] not in ('VALUE', 'CONFLICT') or not isinstance(driver, str)
                or driver not in trial.get('others_at_base', {}) or not check.get('outcome')
                or _text(check['outcome']) in {_text(check.get(k)) for k in ('tested','flip','countercase','next')}):
            raise Conflict(path + ' risk_source 只引本组首批 single_risk.others_at_base 中的完整估值键。'
                           '独立说明其余保持基准时为何两边仍有可能胜出，不用压力损失代替选择')
        from .codec import identity
        check.update(risk_source=driver, single_risk_ref=identity(entry_test['increment'], entry_test['period'], trial))
    if 'matched_start' in item:
        trial = (((entry_test or {}).get('quoted_exit') or {}).get('relative_cash') or {}).get('paired_moves') or {}
        start = item['matched_start']
        path_row = next((r for r in trial.get('rows', ()) if r['from'] == start), None)
        if (check['issue'] not in ('VALUE','CONFLICT') or check['asset'] not in ('BTC','BNB')
                or not path_row or not check.get('outcome') or 'pair_cash' in item or 'risk_cash' in item
                or _text(check['outcome']) in {_text(check[k]) for k in ('tested','flip','countercase','next')}):
            raise Conflict(path + ' matched_start 须指向本组同量联动测算的一项起日，另写 outcome 说明联动和单腿的差别如何改变取舍')
        from .codec import identity
        check.update(matched_start=start, paired_moves_ref=identity(trial))
    if 'pair_cash' in item:
        quoted = (entry_test or {}).get('quoted_exit') or {}
        pair = quoted.get('two_leg_exit') or {}
        cash = dec._decimal(item['pair_cash'], path + ' exception.pair_cash')
        if (item['issue'] != 'VALUE' or 'risk_cash' in item or cash <= 0 or not pair
                or check['asset'] not in pair.get('net_if_flat', {})
                or cash != Decimal(quoted['amount']) or not check.get('outcome')
                or _text(check['outcome']) in {_text(check.get(k)) for k in ('tested','flip','countercase','next')}):
            raise Conflict(path + ' pair_cash 仅用于同组首批、同额的两项退出试算。'
                           '另写 outcome 说明另一项价格不变和无回收时的取舍，不能替代独立经营证据')
        from .codec import identity
        check.update(pair_cash=dec._amount_text(cash), two_leg_exit_ref=identity(quoted))
    if 'risk_cash' in item:
        # Optional attribution to an actual all-in historical size. The two
        # stress tests are one method, never two fresh observations. A price
        # comparison supplements the independent conflict, not its sources.
        sizes = ((entry_test or {}).get('purchase_costs') or {}).get('sizes', [])
        cash = dec._decimal(item['risk_cash'], path + ' exception.risk_cash')
        trials = [(r.get('single_risk_at_same_exit_fee') or {}).get(check['asset'])
                  for r in sizes if Decimal(r['cash']) == cash]
        if (item['issue'] not in ('VALUE','CONFLICT') or len(trials) != 1 or not trials[0]
                or not check.get('outcome') or _text(check['outcome']) in {
                    _text(check.get(k)) for k in ('tested', 'flip', 'countercase', 'next')}):
            raise Conflict(path + ' risk_cash 只选本组有唯一同额费表和单项风险测算的历史金额。'
                           '用独立 outcome 对照其余腿两种情景，解释当前风险是否跨过打平点')
        check.update(risk_cash=dec._amount_text(cash), single_risk_at_same_exit_fee=trials[0])
    if 'paired_with' in item:
        peer = item['paired_with']
        rows = _joint_cases(entry_test).get(check['asset'], {}).get(check.get('risk_cash'), {})
        if not isinstance(peer, str) or peer not in rows or peer not in assets:
            raise Conflict(path + ' paired_with 与 risk_cash 须引用同组同档、基础为正且联动转负的另一项')
        check.update(paired_with=peer, joint_test=rows[peer])
    if item.get('event_at') is not None:
        if (not isinstance(item['event_at'], str) or not _text(item.get('event_basis')) or
                millis(item['event_at']) <= millis(at)):
            raise Conflict(path + ' 仅有确切开放或披露依据才登记未来事件，已到期直接复核')
        check.update(event_at=item['event_at'], event_basis=item['event_basis'].strip())
        check['review_at'] = min(check['review_at'], check['event_at'], key=millis)
    return check


def _source(value, asset):
    return next((v for k, v in value.items()
                 if k.startswith('valuation/') and asset in v.get('assets', [])), {})


def _opportunity(ex, market, view, at):
    """Only non-overlapping economic observations count. Runs and prices do not."""
    asset = ex['asset']
    if ex['issue'] == 'EXPOSURE':
        holding = view.get('holdings', {}).get(asset) or {}
        if (holding.get('quantity_basis') == 'VERIFIED_WALLETS' and not holding.get('newer_component_change')
                and holding.get('as_of') and millis(holding['as_of']) <= millis(at) and holding.get('quantity') is not None):
            instant = utc(holding['as_of']).isoformat()
            return ['RECONCILED_HOLDING', instant, instant, dec._amount_text(Decimal(holding['quantity']))]
        return None
    if ex['issue'] != 'VALUE':
        return None
    inputs = _source(market, asset)
    test = (inputs.get('value_drivers') or {}).get('operating_test') or {}
    if test.get('period_start') and test.get('period_end') and test.get('basis'):
        if (test['period_start'] <= test['period_end'] <= utc(at).date().isoformat()
                and test.get('known_at') and millis(test['known_at']) <= millis(at)):
            return [test['basis'], test['period_start'], test['period_end']]
        return None
    obs = view.get('economic_exits', {}).get(asset, {}).get('observation', {})
    if obs.get('day') and obs['day'] < utc(at).date().isoformat():
        return ['COMPLETED_DAY', obs['day'], obs['day']]
    mark = inputs.get('reference_mark') or {}
    if mark.get('kind') in ('FUND_REGULAR', 'PRIOR_CLOSE') and mark.get('observed_ms') and mark['observed_ms'] <= millis(at):
        session = datetime.fromtimestamp(mark['observed_ms'] / 1000, timezone.utc).date().isoformat()
        return ['SESSION', session, session]
    return None


def _observed_basis(asset, market, view, at):
    """Detect materially different evidence, separate from independent observations.

    A new source may answer an old question in the same observation
    period. Refresh the question immediately without incrementing its
    independent-sample count for a repeat capture or a changed price.
    """
    from .codec import identity
    data = {}
    terms = _source(market, asset)
    if history := terms.get('historical_comparison'):
        data['historical_comparison'] = {k: history[k] for k in ('period', 'value', 'unit', 'metric')}
    drivers = terms.get('value_drivers') or {}
    for name, fact in (drivers.get('facts') or {}).items():
        if isinstance(fact, dict) and fact.get('value') is not None:
            data[name] = {k: fact[k] for k in ('value', 'unit', 'period_start', 'period_end') if k in fact}
    op = drivers.get('operating_test') or {}
    if op.get('known_at') and millis(op['known_at']) <= millis(at):
        data['operating'] = {k: op[k] for k in ('basis', 'period_end', 'change_pct', 'revenue', 'operating_outflow',
                                                  'equipment_purchases', 'cash', 'bank_debt') if k in op}
    # Price sensitivity can reverse a short-window inference without
    # supplying another observation of on-chain demand.
    sensitivity = op.get('fee_prices') or {}
    if sensitivity.get('known_at') and millis(sensitivity['known_at']) <= millis(at):
        data['fee_prices'] = {k: sensitivity[k]['change_pct'] for k in ('vs_previous_7d', 'vs_previous_83d')}
    # The financing note can change the economics immediately. It is
    # neither another operating period nor a source of operating cash.
    statement = op.get('statement') or {}
    if (statement.get('financing') and statement.get('known_at') and millis(statement['known_at']) <= millis(at)):
        data['issuer_financing'] = statement['financing']
    if statement.get('known_at') and millis(statement['known_at']) <= millis(at):
        cash = op.get('cash_flow') or {}
        if cash.get('known_at') and millis(cash['known_at']) <= millis(at):
            data['cash_statement'] = {k: cash[k] for k in _CASH_FIELDS if k in cash}
        filings = {k: [v['as_of'], v['amounts']] for k, v in op.get('capital_filings', {}).items()
                   if millis(v['known_at']) <= millis(at)}
        if filings:
            data['capital_filings'] = filings
        if movement := statement.get('working_capital'):
            data['issuer_movements'] = movement
            data['working_capital_stress'] = op.get('working_capital_stress')
    if drivers.get('gas_sample'):
        data['measured_gas'] = True
    for name, row in (drivers.get('supply_tests') or {}).items():
        if millis(row['known_at']) <= millis(at):
            data[name + '_history'] = row.get('days') or row.get('residual_bnb')
    listed = drivers.get('listed_comparison') or {}
    if listed.get('until'):
        data['listed'] = utc(listed['until']).date().isoformat()
    estimate = terms.get('holding_estimate') or {}
    mark = terms.get('planning_mark') or {}
    if mark.get('kind') == 'FUND_SESSION_TRADE' and millis(mark['received_at']) <= millis(at):
        # Revisit the decision at a new session or a crossed valuation.
        # Quotes within one session are not independent earnings periods.
        data['session'] = mark['session']
        if estimate.get('currency') == mark['currency']:
            data['crossed'] = [k for k in ('base', 'adverse', 'risk_value')
                               if estimate.get(k) is not None and Decimal(mark['price']) >= Decimal(estimate[k])]
    if estimate:
        data['holding'] = {k: estimate[k] for k in ('asset', 'horizon_days', 'base', 'adverse', 'risk_value')
                           if k in estimate}
    # A wallet transfer can change the route without changing total
    # exposure or creating another independent valuation period.
    holding = view.get('holdings', {}).get(asset) or {}
    if (holding.get('quantity_basis') == 'VERIFIED_WALLETS' and not holding.get('newer_component_change')
            and holding.get('as_of') and millis(holding['as_of']) <= millis(at) and holding.get('wallets')):
        # A small reward changing the balance is not itself a new use.
        data['wallets'] = {name: ('UNMEASURED' if w.get('available') is None else
                                  'ALL' if w['available'] == w.get('quantity') else
                                  'PART' if Decimal(w['available']) > 0 else 'NONE')
                           for name, w in holding['wallets'].items()}
    # A newly reconciled fee changes the historical sensitivity, not the
    # number of holding periods. Ignore a repeat capture of the same posting.
    charges = {charge['digest'] for row in (holding.get('acquisition_cost') or {}).get('settlements', ())
               if row.get('settlement_status') == 'MATCHED_ACTUAL_CASH'
               and (charge := row.get('purchase_charges')) and charge.get('through')
               and millis(charge['through']) <= millis(at)}
    if charges:
        data['historical_purchase_costs'] = sorted(charges)
    # Do not carry private wallet observations into the public stage.
    economic = (view.get('economic_exits') or {}).get(asset) or {}
    if economic:
        data['comparison'] = 'SAME_CENT_ONLY' if economic.get('comparison_only') else 'RECONCILED'
        if economic.get('stress'):
            data['stress_day'] = economic['stress']['to']
        obs = economic.get('observation') or {}
        if obs.get('day'):
            data['use'] = [obs['day'], bool(obs.get('network')), obs.get('below_par_days')]
        if economic.get('receipts'):
            data['reward_end'] = {k: r.get('last_at') for k, r in economic['receipts'].items()}
        if obs.get('use') == 'MARGIN_ELIGIBLE':
            settled = obs.get('settled') or {}
            data['redemption'] = [obs['unit'], obs['gross_units'], settled.get('last_credit')]
            if settled.get('closed_cash'):
                data['closed_cash'] = settled['closed_cash']
        if (obs.get('booked_reward') or {}).get('last_at'):
            data['reward_at'] = obs['booked_reward']['last_at']
    return identity(asset, data) if data else None


def _check_scope(market, view, at, assets):
    # An entry decision must reopen if evidence on another leg changes,
    # even when the reported gap on the focus instrument is unchanged.
    return {a: value for a in sorted(assets)
            if (value := _observed_basis(a, market, view, at))}


def _new_sample(current, periods):
    if not current:
        return False
    if not periods:
        return True
    last = periods[-1]
    if current[0] != last[0] or current[1] <= last[2]:
        return False
    return current[0] != 'RECONCILED_HOLDING' or current[3] != last[3]


def _used_comparisons(bound, asset):
    """Count actual uses of distinct economic tests, never a refresh or a list of available facts."""
    if not bound or 'missing' in bound:
        return set()
    groups = {'circulating_change_7d': 'circulation', 'circulating_change_28d': 'circulation',
              'pool_residual': 'pool_after_rewards',
              'placement_net': 'financing', 'placement_dilution': 'financing',
              'historical_exit_fee': 'settled_exit', 'closed_cash': 'net_receipts',
              'issuance_90d_net_over_stock_pct': 'net_issuance'}
    groups.update({k: 'cash_statement' for k in _CASH_FIELDS})
    groups.update({k: 'capital_structure' for k in _CAPITAL_FIELDS})
    groups.update({code: 'working_capital' for code in _ISSUER_MOVEMENTS.get(asset, {}).values()})
    return {label for field, label in groups.items() if asset + '.' + field in bound}


def _focus(row):
    return row['asset'] + '/' + row['issue']


def _focus_record(row):
    # Keep sample identities and used methods separate for each question.
    # A changed label is neither a new sample nor a restart of the decision.
    return {k: row[k] for k in ('periods', 'used_comparisons', 'without_progress') if k in row}


def _earlier_focus(db, record, reviews):
    """Recover a lost start only across a verified, contiguous change of question.

    Older decisions used the first sighting of the current issue as their
    start. Look up that exact boundary once, not the full version history.
    The current assessment remains authoritative for later research.
    """
    from .entities import Entities
    objects = Entities(db)
    checked, openings = dict(reviews), {}
    for key, row in reviews.items():
        start = row.get('first_seen')
        if not key.startswith('topup/') or not start or row.get('focus_since'):
            continue
        if start not in openings:
            opened = objects.get('PLAN', record['object_id'], as_of=start)
            before = None
            if (opened and opened['known_ms'] == millis(start) and opened['version'] <= record['version']
                    and opened['recorded_ms'] <= record['recorded_ms']):
                before = objects.get('PLAN', record['object_id'], version=opened['version'] - 1)
            openings[start] = (opened, before)
        opened, before = openings[start]
        if not before or before['recorded_ms'] > opened['recorded_ms']:
            continue
        old, first = [r['payload'].get('decision_review', {}).get(key) or {} for r in (before, opened)]
        if (not old.get('first_seen') or first.get('first_seen') != start or _focus(first) != _focus(row)
                or _focus(old) == _focus(row) or millis(old['first_seen']) >= millis(start)):
            continue
        name = key.split('/', 1)[1]
        try:
            groups = [dec._bound_record(objects, r['payload']['decisions']['basket-topup'])
                      ['payload']['result']['topup']['groups'][name] for r in (before, opened, record)]
        except (KeyError, ValueError, Conflict):
            continue  # No inference across a retired or mismatched dependency.
        if any(g.get('decision') != 'UNRESOLVED' or conditional_preference(g)
               or g['weights'] != groups[0]['weights'] or g['currency'] != groups[0]['currency'] for g in groups):
            continue
        checked[key] = {**row, 'first_seen': old['first_seen'], 'focus_since': start,
                        'past_focus': {_focus(old): _focus_record(old)}}
    return checked


def _unweighed_lot(group):
    # Older submissions could cite a gross rally or only a cash hurdle.
    # Reopen the economic comparison without rewriting the old judgement.
    ex = group.get('exception') or {}
    if group.get('decision') != 'UNRESOLVED' or ex.get('issue') not in ('VALUE', 'CONFLICT'):
        return
    q = ((group.get('entry_test') or {}).get('quoted_exit') or {})
    test = q.get('cash_comparison')
    if not test:
        cases = group.get('cases') or []
        if not cases or not q.get('loss_test') or not group.get('weights'):
            return
        small = min(cases, key=lambda r: Decimal(r['amount']))
        measured = _quoted_exit_test(small, group['weights'], group['currency'])
        if (not measured or any(q.get(k) != v for k, v in measured.items())
                or _paid_loss_test(small, measured) != q['loss_test']
                or not any(_covered_loss(small, q, a) for a in group['weights'])):
            return
        boundary = _cash_boundary(small, q)
        if not boundary:
            return
        test = {**boundary, 'countercase': _peak_move(q, Decimal(0))}
    if not _boundary_assessed(test, ex.get('outcome'), ex.get('countercase')):
        loss = Decimal(test['scenarios']['ADVERSE']['net_minus_cash'])
        other = Decimal(test['countercase']['net_minus_cash'])
        return (f"上轮首批 {q['amount']} {q['currency']} 缺同档压力 {loss:+.2f} 和最强反例 {other:+.2f} 的净额取舍。"
                "按本轮实测重排，比较两侧适用依据，单列执行条件")


def _fee_corrections(db, current, reviews):
    ref = (current.get('decisions') or {}).get('basket-topup')
    if not ref or not any(k.startswith('topup/') for k in reviews):
        return reviews
    from .entities import Entities
    try:
        groups = dec._bound_record(Entities(db), ref)['payload']['result']['topup']['groups']
    except (Conflict, ValueError, KeyError):
        return reviews
    checked = dict(reviews)
    for name, group in groups.items():
        key = 'topup/' + name
        if key not in reviews or group.get('decision') != 'UNRESOLVED':
            continue
        if _unjustified_hurdle(group):
            checked[key] = {**reviews[key], 'pressure_review':
                            '上轮把压力打平当作首批门槛。先用当前小档核基础净差与留现，比较能承受的损失和错过的收益'}
        if gap := _unweighed_lot(group):
            row = checked[key]
            checked[key] = {**row, 'pressure_review': '。'.join(filter(None, (row.get('pressure_review'), gap)))}
        if correction := _entry_correction(group):
            row = {**checked[key], 'fee_scope_correction': correction}
            # Reopen the sizing comparison without losing the original
            # question, test history, review dates or period count.
            row.pop('reviewed_increment', None)
            row.pop('reviewed_size_tradeoff', None)
            checked[key] = row
    return checked


def review_input(db, record):
    """Recover an unfinished comparison from the same unresolved question.

    A citation is not an evaluated method. Older reviews may have recorded
    a first citation during a process investigation before recording its
    outcome. Verify that transition against the actual preceding assessment.
    Do not rewrite either assessment or count a new observation.
    """
    current = (record or {}).get('payload') or {}
    reviews = current.get('decision_review') or {}
    if not reviews or not record.get('object_id') or not isinstance(record.get('version'), int):
        return current
    reviews = _fee_corrections(db, current, _earlier_focus(db, record, reviews))
    current = {**current, 'decision_review': reviews}
    candidates = {key: row for key, row in reviews.items()
                  if row.get('investigate_process') and row.get('used_comparisons')
                  and not row.get('outcome') and not row.get('new_comparisons')}
    if not candidates:
        return current
    from .entities import Entities
    prior = Entities(db).get('PLAN', record['object_id'], version=record['version'] - 1)
    if not prior or prior['recorded_ms'] > record['recorded_ms']:
        return current
    checked = dict(reviews)
    for key, row in candidates.items():
        old = (prior['payload'].get('decision_review') or {}).get(key) or {}
        if (not old.get('investigate_process') or not row.get('first_seen')
                or any(old.get(k) != row.get(k) for k in ('asset', 'issue', 'first_seen', 'periods'))
                or _text(old.get('tested')) == _text(row.get('tested'))):
            continue
        seen = set(old.get('used_comparisons', ())) | _used_comparisons(old.get('observations'), row['asset'])
        first = _used_comparisons(row.get('observations'), row['asset']) - seen
        if first:
            checked[key] = {**row, 'awaiting_outcome': sorted(first)}
    return {**current, 'decision_review': checked}


def _cash_order(changes):
    """Order the measured sizes with unspent cash at par. Preserve ties."""
    levels = {Decimal(0): ['0']}
    for cash, net in changes.items():
        levels.setdefault(net, []).append(cash)
    return [sorted(levels[gain], key=Decimal) for gain in sorted(levels, reverse=True)]


def _exit_hurdles(comparison, amount, group, entry):
    """Use the same order books and exit fee convention for both incremental lots.

    For non-negative unit proceeds a joint break-even varies between the
    two extremes that assign all proceeds to one unvalued constituent.
    Those endpoints are bounds, never independent forecasts or prices.
    """
    from .trading_comparison import same_horizon
    spot = comparison.get('current_spot') or {}
    delta = (spot.get('full_minus') or {}).get(amount) or {}
    trial = entry.get('quoted_exit') or {}
    books, sources = spot.get('books') or {}, group.get('book_sources') or {}
    assets = trial.get('assets') or []
    if (not assets or sorted(assets) != sorted(delta.get('unvalued', ()))
            or sorted(assets) != sorted(entry.get('unpriced', ()))
            or trial.get('amount') != entry.get('increment') or not same_horizon(delta, trial) or spot.get('cash_assumption') != 'PAR'
            or (trial.get('horizon_days') and trial['horizon_days'] != entry.get('period'))
            or spot.get('exit_assumption') != 'SAME_TAKER_RATE' or trial.get('basis') != 'SAME_VERIFIED_RATE_AND_FX'
            or trial.get('currency') != spot.get('currency') or trial['currency'] != entry.get('currency')
            or not sources or sources.keys() != books.keys() or sources.keys() != group['weights'].keys()
            or any(not source or books[a].get('source') != source for a, source in sources.items())):
        return
    cases = [row for row in group.get('cases', ()) if row['amount'] == trial['amount']
             and row['pct'] == entry.get('pct')]
    if len(cases) != 1:
        return
    case = cases[0]
    for a, book in books.items():
        fee = case.get('exit_terms', {}).get(a) or {}
        if (fee.get('currency') != trial['currency'] or Decimal(fee.get('minimum', '-1')) != 0
                or Decimal(fee.get('quote_units_per_settlement', '0')) != 1 or not fee.get('rate_pct')
                or Decimal(fee['rate_pct']) != Decimal(book.get('taker_pct', '-1'))):
            return
    earlier = {a: Decimal(delta['net_quantity'].get(a, '0')) for a in assets}
    now = {a: Decimal(case['leg_values'][a].get('net_quantity') or '0') for a in assets}
    if min(min(earlier.values()), min(now.values())) <= 0:
        return
    result = {}
    for scenario in ('base', 'adverse'):
        prior = Decimal(delta['unvalued_proceeds_to_match'][scenario])
        first = Decimal(trial['required_net_exit'][scenario.upper()])
        if min(prior, first) <= 0:
            return
        change = {a: 100 * (first * earlier[a] / (prior * now[a]) - 1) for a in assets}
        row = {'required_change_pct': [_rounded_sizing(v) for v in (min(change.values()), max(change.values()))]}
        if len(assets) == 1:
            a = assets[0]
            row.update(plan_net_per_unit=_rounded_sizing(prior / earlier[a]),
                       first_net_per_unit=_rounded_sizing(first / now[a]))
        result[scenario] = row
    return {'assets': assets, 'first_debit': trial['debit'], 'plan_debit': delta['extra_spent'], **result}


def _rounded_sizing(value):
    return dec._amount_text(value.quantize(Decimal('0.000001')))


def compare_increments(comparison, group, budget, amount):
    """Separate current, smaller exposure from the unchosen plan increment.

    The common mark explains size, not timing. For unmatched lots never
    extrapolate a fee, assume settlement, or make up a residual valuation.
    """
    entry = group.get('entry_test') or {}
    study = comparison.get('reference_scenarios') or {}
    risks = (entry.get('single_risk') or {}).get('others_at_base') or {}
    paths = study.get('by_amount') or {}
    if (not risks or not budget or amount is None or amount not in paths or budget not in paths
            or not entry.get('period') or entry['period'] != study.get('period')
            or not entry.get('currency') or entry['currency'] != study.get('currency')
            or not entry.get('basis') or entry['basis'] != study.get('basis')
            or entry.get('coverage_pct') != study.get('covered_weight_pct')
            or set(entry.get('unpriced') or ()) != set(study.get('unpriced') or ())
            or (set(study.get('legs', {})) | set(study.get('unpriced', ()))) != group.get('weights', {}).keys()
            or not set(risks).intersection(leg['valuation'] for leg in study.get('legs', {}).values())):
        return
    held = Decimal(budget) - Decimal(amount)
    if held <= 0:
        return
    difference = {s: Decimal(paths[budget][s]['covered_change']) - Decimal(paths[amount][s]['covered_change'])
                  for s in ('base', 'adverse')}
    if difference['adverse'] >= 0:
        return
    if entry.get('unit_only'):
        costs = entry.get('purchase_costs') or {}
        if entry.get('unpriced') or not costs.get('cost_basis_id') or costs != study.get('purchase_costs'):
            return
        sizes = [s for s in costs['sizes'] if 0 < Decimal(s['cash']) < held]
        if not sizes:
            return
        smaller = min(sizes, key=lambda s: Decimal(s['cash']))
        if sum(Decimal(s['cash']) == Decimal(smaller['cash']) for s in sizes) != 1:
            return
        conditions = {'historical_cash': smaller['cash'], 'paid_fee': smaller['paid_fee'],
                      'after_same_exit_fee': {k: _rounded_sizing(Decimal(smaller['scenarios'][k]['same_exit_fee']))
                                              for k in difference}}
        size = Decimal(smaller['cash'])
    else:
        limits = _exit_hurdles(comparison, amount, group, entry)
        if not limits:
            return
        conditions = {'net_hurdles': limits}
        size = Decimal(entry['increment'])
    if not 0 < size < held:
        return
    return {'plan_amount': amount, 'unselected': dec._amount_text(held), 'first': dec._amount_text(size),
            'currency': entry['currency'], 'period': entry['period'], 'coverage_pct': entry['coverage_pct'],
            'first_pct_of_unselected': _rounded_sizing(100 * size / held),
            'covered_before_costs': {s: [_rounded_sizing(v), _rounded_sizing(v * size / held)]
                                     for s, v in difference.items()}, **conditions}


def shared_increment(members, name):
    """Rebuild from this portfolio's two adopted members, never from a prior plan."""
    monthly, topup = members.get(name) or {}, members.get('basket-topup') or {}
    result = monthly.get('result') or {}
    policy = monthly.get('policy') or {}
    choice = result.get('comparison_at_price') or {}
    risk = choice.get('risk_tradeoff') or {}
    group = (topup.get('result') or {}).get('topup', {}).get('groups', {}).get(name) or {}
    first = group.get('entry_test') or {}
    drivers = (first.get('single_risk') or {}).get('others_at_base') or {}
    if (not monthly.get('market') or monthly['market'] != topup.get('market')
            or not result.get('planned_date') or result.get('decision') not in ('CONTINUE', 'SKIP')
            or policy.get('kind') != 'MONTHLY' or policy.get('weights') != group.get('weights')
            or choice.get('departure_basis') != 'MARGINAL_RISK' or risk.get('source') not in drivers
            or risk.get('period') != first.get('period') or risk.get('currency') != first.get('currency')
            or risk.get('basis') != first.get('basis') or group.get('decision') != 'UNRESOLVED'
            or (group.get('exception') or {}).get('issue') not in ('VALUE', 'CONFLICT')):
        return
    test = compare_increments(choice, group, policy['budget'], result['amount'])
    if test and test['unselected'] == risk.get('amount'):
        return {'planned_date': result['planned_date'], 'source': risk['source'], **test}


def _increment_basis(trial):
    # Keep only the choice being questioned across gaps. A missing
    # order book must never restore prices from a prior comparison.
    return {k: trial[k] for k in ('planned_date', 'source', 'plan_amount', 'unselected')}


def cash_tokens(reason):
    # Ignore grouping marks and percentages using the same digits.
    tokens = re.findall(r'(?<![\d.])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?!\d|\.\d|\s*[%％])', reason)
    return {Decimal(token.replace(',', '')) for token in tokens}


def _size_review(check, trial):
    """Bind one comparison to both amounts. A generic fee or data update cannot sign it."""
    if not trial:
        return
    reason = check.get('size_tradeoff', check.get('outcome'))
    if (not _text(reason) or _text(reason) in {_text(check.get(k)) for k in ('tested', 'countercase', 'next', 'flip')}
            or _text(reason) == _text((check.get('conflict') or {}).get('balance'))):
        return
    cash = cash_tokens(reason)
    if {Decimal(trial['first']), Decimal(trial['unselected'])} <= cash:
        return reason


def _fee_review(previous, entry):
    """Detect ranking changes, never turn sensitivity into an order or a new period."""
    study = (entry or {}).get('purchase_costs') or {}
    rows = study.get('isolated_net')
    basis = study.get('cost_basis_id')
    if not rows or not basis:
        return None, None
    fees = {r['cash']: Decimal(r['paid_fee']) for r in study['sizes']}
    if len(fees) != len(study['sizes']) or any(set(sizes) != fees.keys() for sizes in rows.values()):
        return None, None
    old = previous.get('fee_order') or {}
    same = old.get('basis') == basis
    orders, changes = {}, {}
    for asset, sizes in rows.items():
        net = {cash: Decimal(test['change_vs_cash']) for cash, test in sizes.items()}
        current = orders[asset] = _cash_order(net)
        prior = (old.get('orders') or {}).get(asset) if same else None
        if prior and current != prior:
            changes[asset] = {'previous': prior, 'current': current}
        elif not prior and asset in entry.get('fund_repricing', {}).get('order_change', {}):
            changes[asset] = entry['fund_repricing']['order_change'][asset]
        elif not prior:
            # No comparable earlier calculation. A change attributable to
            # the assumed exit charge is a different, within-sample test.
            paid = _cash_order({cash: gain + fees[cash] for cash, gain in net.items()})
            if paid != current:
                changes[asset] = {'after_buy': paid, 'same_exit_fee': current}
            elif not old and 'single_risk_at_same_exit_fee' in previous.get('used_comparisons', ()):
                # The earlier method evaluated break-even percentages. It
                # had no ordering for all the debits under one common shock.
                changes[asset] = {'first_comparison': current}
    return {'basis': basis, 'orders': orders}, changes or None


def follow_up(portfolio, members, previous, market, view, at, *, observations=None):
    prior = (previous or {}).get('decision_review', {})
    pending, errors, outcomes = {}, [], {}
    for key, row, assets in _exception_rows(portfolio, members):
        ex = row['exception']
        prior_review = prior.get(key) or {}
        plan_date = row.get('planned_date') if key.startswith('monthly/') else None
        if ((prior_review.get('affected_assets') and prior_review['affected_assets'] != sorted(assets))
                or (plan_date and prior_review.get('planned_date') not in (None, plan_date))):
            prior_review = {}
        fee_order = fee_change = matched = None
        if key.startswith('topup/'):
            matched = shared_increment(members, key.split('/', 1)[1])
            fee_order, fee_change = _fee_review(prior_review, row.get('entry_test'))
            if not prior_review:
                fee_change = None
        evidence = _check_scope(market, view, at, assets)
        same_basis = bool(evidence and evidence == prior_review.get('observed_basis'))
        capital = prior_review and not same_basis and _capital_review(market, assets, at)
        same_asset = prior_review.get('asset') == ex['asset']
        old = prior_review if same_asset and prior_review.get('issue') == ex['issue'] else {}
        past = dict(prior_review.get('past_focus', {}))
        if prior_review and not old:
            past[_focus(prior_review)] = _focus_record(prior_review)
        matching = old or past.pop(_focus(ex), {})
        current = _opportunity(ex, market, view, at)
        periods = list(matching.get('periods', []))
        observed = _new_sample(current, periods)
        # The initial sample of a different issue cannot by itself clear
        # an overdue investigation. A later independent sample still can.
        changed = observed and (not prior_review or bool(matching))
        if observed:
            periods = [*periods[-1:], current]
        event = old.get('event_at')
        event_due = bool(event and millis(event) <= millis(at))
        due = bool(prior_review and (millis(prior_review['review_at']) <= millis(at) or event_due))
        before_event = bool(event and not event_due)
        second = bool(changed and len(periods) >= 2)
        joint_due = None
        joint = ex.get('joint_test')
        if key.startswith('topup/') and not before_event and prior_review:
            joint_due = joint_review(prior_review, row.get('entry_test'), second=second)
        if joint:
            trial = _joint_cases(row.get('entry_test')).get(ex['asset'], {}).get(ex.get('risk_cash'), {}).get(ex.get('paired_with'))
            if not trial or trial != joint:
                raise Conflict(key + ' 联动压力对照与本轮首批、费用或估值不符')
        if old and changed and _text(ex['tested']) == _text(old['tested']):
            errors.append(key + ' 新核验机会已到。核原问题的实际结果，再写本次比较，不能顺延旧理由')
        diagnosis = prior_review.get('investigate_process') and not before_event
        release_order, release_change, sensitivity = {}, {}, {}
        seen_orders = prior_review.get('last_release_orders') or {}
        release_case = ex.get('release_case')
        if release_case and not key.startswith('holding/'):
            raise Conflict(key + ' release_case 只用于持仓的逐档退出比较')
        if key.startswith('holding/'):
            studies = portfolio['spot_discipline'].get('release_tests') or {}
            release_order = release_orders(studies, ex['asset'])
            for case in release_order:
                wallet, unit = case.rsplit('/', 1)
                comparison = studies[ex['asset']][wallet][unit]['holding_comparison']
                if method := (comparison.get('sensitivity') or {}).get('basis'):
                    sensitivity[case] = method
            if release_case and release_case not in release_order:
                errors.append(key + ' release_case 已失效或不匹配。核本轮持仓和最新有效盘口，不能使用旧价格')
            if old and not before_event and ex['issue'] in ('VALUE', 'CONFLICT'):
                previous_methods = prior_review.get('used_comparisons', ())
                release_change = {k: v for k, v in release_order.items() if seen_orders.get(k) != v
                                  or (k in sensitivity and sensitivity[k] not in previous_methods)}
        outcome = _text(ex.get('outcome'))
        if (due or diagnosis) and not (fee_change or release_change) and not changed and not before_event and not outcome:
            errors.append(key + ' 流程诊断或到期复核尚无结果。用 exception.outcome 写实测对排序的影响及剩余冲突')
        bound = _conflict(ex, key, assets, observations) if observations is not None else None
        history = prior_review if same_asset else {}
        seen = set(history.get('used_comparisons', ())) | _used_comparisons(history.get('observations'), ex['asset'])
        seen.update(matching.get('used_comparisons', ()))
        used = _used_comparisons(bound, ex['asset'])
        if key.startswith('topup/'):
            # This is one joint test for this basket, regardless of which
            # leg remains the focus of the next review.
            seen.update({'paired_moves', 'two_leg_exit', 'single_risk', 'shared_declines'} & set(prior_review.get('used_comparisons', ())))
            if ex.get('single_risk_ref'):
                from .codec import identity
                entry = row.get('entry_test') or {}
                single = entry.get('single_risk') or {}
                if (ex.get('risk_source') not in single.get('others_at_base', {}) or ex['single_risk_ref'] !=
                        identity(entry.get('increment'), entry.get('period'), single)):
                    raise Conflict(key + ' 复核的单项风险须与本组首批、期限和原情景相同')
            if ex.get('paired_moves_ref'):
                from .codec import identity
                q = (row.get('entry_test') or {}).get('quoted_exit') or {}
                moves = (q.get('relative_cash') or {}).get('paired_moves')
                if (not moves or identity(moves) != ex['paired_moves_ref']
                        or ex.get('matched_start') not in {r['from'] for r in moves.get('rows', ())}):
                    raise Conflict(key + ' 联动比较必须使用本组同一金额和同一段原始期间')
            if ex.get('two_leg_exit_ref'):
                from .codec import identity
                trial = (row.get('entry_test') or {}).get('quoted_exit')
                if (not trial or not trial.get('two_leg_exit') or identity(trial) != ex['two_leg_exit_ref']):
                    raise Conflict(key + ' 退出测算与本轮首批不符，核对同额和实际假设')
        if (key.startswith('topup/') and ex.get('outcome')
                and (not old or _text(ex['tested']) != _text(old.get('tested')))
                and _text(ex.get('outcome')) != _text(old.get('outcome'))):
            if ex.get('single_risk_at_same_exit_fee'):
                used.add('single_risk_at_same_exit_fee')
            if joint:
                used.add('paired_net')
                if _decline_assessed(joint, outcome):
                    used.add('shared_declines')
            if ex.get('two_leg_exit_ref'):
                used.add('two_leg_exit')
            if ex.get('paired_moves_ref'):
                used.add('paired_moves')
            if ex.get('single_risk_ref'):
                used.add('single_risk')
        # Credit only the new test actually selected, with a distinct
        # assessment. A refreshed quote or FX minute is not a new method.
        if (release_case in sensitivity and outcome and outcome != _text(old.get('outcome'))
                and _text(ex['tested']) != _text(old.get('tested'))):
            used.add(sensitivity[release_case])
        # Solving a process gap and observing a second period are distinct.
        # An available but uncited comparison, a new quote or the same test on
        # a different rolling window must not erase a missed checkpoint.
        first = used - seen if _text(ex['tested']) != _text(prior_review.get('tested')) else set()
        recovered = used.intersection(old.get('awaiting_outcome', ())) if diagnosis else set()
        evaluated = first | recovered
        repeated = {_text(ex.get(k)) for k in ('tested', 'next', 'flip', 'countercase')}
        repeated.update(_text(prior_review.get(k)) for k in ('outcome', 'tested', 'next', 'flip', 'countercase'))
        repeated.add(_text((prior_review.get('conflict') or {}).get('balance')))
        if release_change and (release_case not in release_change or not outcome or outcome in repeated
                               or _text(ex['tested']) == _text(old.get('tested'))):
            errors.append(key + ' 已有新的同量逐档退出比较。先重评持有、部分减少与退出。仍无法排序时'
                          '从 ' + '、'.join(release_change) + ' 选实际比较的 exception.release_case，'
                          '在 tested 比原钱包参考和同量试算，另用 outcome 说明净额、买回代价以及已有供给或融资比较怎样影响取舍')
        # Older records marked all outcomes as sizing reviews. Ask once
        # unless the original comparison actually covered both amounts.
        last_reason = prior_review.get('reviewed_size_tradeoff')
        last_increment = prior_review.get('reviewed_increment') if last_reason else None
        sizing_due = bool(prior_review and matched and not before_event and _increment_basis(matched) != last_increment)
        sizing = _size_review(ex, matched) if matched and not before_event else None
        if sizing_due and (not sizing or _text(sizing) in repeated or _text(sizing) == _text(last_reason)):
            errors.append(key + ' 同一风险已使定投减档。比较定投未追加部分 ' + matched['unselected'] +
                          ' 和首批 ' + matched['first'] + '。有首选就给方向，主动等候用 WAIT 和独立 risk_tradeoff。'
                          '仍相持时在 exception.outcome 或 size_tradeoff 中引用两笔金额，说明规模、单位补偿或时点'
                          '为何能改变取舍及改判点。勿只复述首批、费用或执行限制')
        if sizing_due and sizing:
            outcomes.setdefault(_text(sizing), {})[key] = ex['asset']
        if capital and (not outcome or outcome in repeated):
            errors.append(key + ' ' + '、'.join(capital) + ' 请按本次核实的现金、营运资金或股本资料，结合现有敞口和本次用途重排，'
                          '仍冲突用独立 exception.outcome 说明对排序的影响及改判点。原期复算不增加经营期')
        if prior_review.get('pressure_review') and (not outcome or outcome in repeated):
            errors.append(key + ' ' + prior_review['pressure_review'] + '。仍相持时在 exception.outcome 写实际取舍及改判点')
        if prior_review.get('fee_scope_correction') and (not outcome or outcome in repeated):
            errors.append(key + ' ' + prior_review['fee_scope_correction'] + '。仍相持时用独立 exception.outcome 写改判依据')
        elif fee_change and (not outcome or outcome in repeated):
            errors.append(key + ' 额外投入有新的单项压力与费用对照。先重比各档与等待。'
                          '仍有冲突时用独立的 exception.outcome 说明变化对取舍的影响和改判点')
        elif diagnosis and evaluated and outcome and outcome in repeated:
            errors.append(key + ' 复核结果重复上轮或本次输入，核实新比较对当前取舍的具体影响')
        advanced = bool(prior_review and evaluated and outcome and outcome not in repeated)
        if outcome and (fee_change or capital or prior_review.get('fee_scope_correction') or prior_review.get('pressure_review')
                        or release_change or advanced
                        or ((due or diagnosis) and not changed and not before_event)):
            outcomes.setdefault(outcome, {})[key] = ex['asset']
        no_progress = 0 if changed or advanced else prior_review.get('without_progress', 0)
        if due and not (changed or advanced or before_event):
            no_progress += 1
        # An unresolved cash comparison must confront the actual competing
        # outcomes. A changed quotation or a restatement is not progress.
        test = ((row.get('entry_test') or {}).get('quoted_exit') or {}).get('cash_comparison')
        if (diagnosis and key.startswith('topup/') and test and ex['issue'] in ('VALUE','CONFLICT')
                and not changed and (not outcome or outcome in repeated
                    or not _boundary_assessed(test, ex.get('outcome'), ex.get('countercase'))
                    or _only_gap(ex.get('outcome')))):
            errors.append(key + ' 连续到期后仍无新事实。先比较有据的主动等待和条件首批。仍相持才在 exception.outcome '
                          '解释两侧经营依据为什么无法排序，结合 countercase 写本档压力及最强反例带正负号的净差，精确到分。')
        if (joint_due and ex['asset'] != prior_review['asset'] and (not outcome or outcome in repeated)):
            errors.append(key + ' 换关注项前先用 outcome 核原风险项的单项与联动压力怎样影响了首批排序')
        if joint_due and ex['asset'] == prior_review['asset'] and ex['issue'] in ('VALUE','CONFLICT'):
            if not joint or not outcome or outcome in repeated:
                errors.append(key + ' 在正常返还和同档固定费用下重排首批与等待。按实测风险主动等待可用 WAIT 和 '
                              'risk_tradeoff，倾向有条件首批可核 reference_cash。仍相持才填 exception.risk_cash、'
                              'paired_with 和独立 outcome，说明单项与联动压力如何改变取舍')
            elif joint.get('shared_declines') and 'shared_declines' not in seen and not _decline_assessed(joint, outcome):
                errors.append(key + ' 相同两项下跌时整组有过相反结果。先重排首批与留现，缺实际费用单列。'
                              '仍相持时在 outcome 引用 shared_declines 同档各一笔带正负号的净差，解释其余持仓的抵消与失效')
        # A new session or an edited "next" is not an analytical method.
        method_due = bool(second or (prior_review and _method_pending(prior_review)))
        method_changed = advanced
        joint_assessed = bool(joint and outcome and outcome not in repeated)
        method_due = method_due and not (method_changed or joint_assessed or
                                         (old.get('reviewed_joint') and not joint_due and not second))
        # Reusing the same evidence may bring a review forward, never push it out.
        check = {**ex, 'affected_assets': sorted(assets),
                 'focus_since': old.get('focus_since', old.get('first_seen', at))}
        if (second and method_due and not before_event
                and _text(ex['next']) == _text(prior_review.get('next'))):
            errors.append(key + ' 已有两次独立观察，尚无不同方法的有效结果。先核替代来源或重做对照，'
                          '仍需新材料时明确改查什么。仅更新下一步不会记作完成')
        # Keep historical coverage apart from this run's matched depth.
        # A missing quote cannot restore an old price or reset a missed check.
        if joint_assessed:
            check['reviewed_joint'] = joint
        elif old.get('reviewed_joint'):
            check['reviewed_joint'] = old['reviewed_joint']
        if release_order:
            check['release_order'] = release_order
        if release_order or seen_orders:
            check['last_release_orders'] = {**seen_orders, **release_order}
        if release_change:
            check['release_change'] = release_change
        if release_case:
            check['release_ref'] = _release_reference(portfolio['spot_discipline'], ex['asset'], release_case)
        if matched and not before_event:
            check['increment_test'] = matched
            if sizing and _text(sizing) not in repeated and _increment_basis(matched) != last_increment:
                check['increment_reviewed'] = True
                last_increment, last_reason = _increment_basis(matched), sizing
        if last_increment:
            check['reviewed_increment'] = last_increment
            check['reviewed_size_tradeoff'] = last_reason
        if fee_order:
            check['fee_order'] = fee_order
        if fee_change:
            check['fee_change'] = fee_change
        if past:
            check['past_focus'] = past
        if plan_date:
            check['planned_date'] = plan_date
        if evidence:
            check['observed_basis'] = evidence
        if old and evidence and old.get('observed_basis') and not same_basis and _text(ex['tested']) == _text(old['tested']):
            errors.append(key + ' 已有新的实测比较。结合新增资料重算原矛盾，不可直接照搬上次未决')
        if observations is not None:
            check['observations'] = bound
        if used or seen:
            check['used_comparisons'] = sorted(seen | used)
        if advanced:
            check['new_comparisons'] = sorted(evaluated)
            if recovered:
                check['completed_prior_comparisons'] = sorted(recovered)
            check['prior_missed_checks'] = prior_review.get('without_progress', 0)
        if prior_review and not (due or changed):
            check['review_at'] = min(ex['review_at'], prior_review['review_at'], key=millis)
        if before_event and not changed and (not ex.get('event_at') or millis(ex['event_at']) > millis(event)):
            check.update(event_at=event, event_basis=old['event_basis'])
        if check.get('event_at'):
            check['review_at'] = min(check['event_at'], check['review_at'], key=millis)
        pending[key] = {**check, 'periods': periods, 'first_seen': prior_review.get('first_seen', at),
                        'without_progress': no_progress, 'investigate_process': no_progress >= 2,
                        'second_observation': second, 'method_review_due': method_due,
                        'method_changed': method_changed}
    # A shared observation can answer two questions about the same security.
    # An overdue review across unrelated instruments requires separate findings.
    for group in outcomes.values():
        if len(set(group.values())) > 1:
            errors.append('、'.join(group) + ' 跨标的共用复核结果。outcome 按各自实测和剩余冲突填写')
    if errors:
        raise Conflict('。'.join(errors))
    return pending


def changed_fee_orders(previous, screens):
    changes = {}
    for key, check in previous.get('decision_review', {}).items():
        if key.startswith('topup/'):
            _, movement = _fee_review(check, screens.get(key.split('/', 1)[1]))
            if movement:
                changes[key] = movement
    return changes


def next_reviews(previous, market, view, at, *, entry_screens=None):
    result = {}
    fee_changes = changed_fee_orders(previous, entry_screens or {})
    rankings = _balance_review(previous.get('decision_review', {}))
    for key, check in previous.get('decision_review', {}).items():
        current = _opportunity(check, market, view, at)
        periods = check.get('periods')
        fresh = _new_sample(current, periods)
        due = millis(check['review_at']) <= millis(at)
        action = ('CHANGE_METHOD' if fresh and periods else 'RECHECK' if fresh else
                  'DIAGNOSE' if check.get('investigate_process') else
                  'SCHEDULED' if check.get('event_at') and millis(check['event_at']) > millis(at) else
                  'RECHECK' if due else 'REUSE_UNLESS_CHANGED')
        result[key] = {k: check[k] for k in ('asset', 'issue', 'tested', 'flip', 'next', 'review_at',
                                             'outcome', 'event_at', 'event_basis', 'without_progress',
                                             'used_comparisons', 'new_comparisons', 'awaiting_outcome',
                                             'risk_cash', 'single_risk_at_same_exit_fee', 'pair_cash', 'risk_source', 'matched_start',
                                             'last_release_orders')
                       if k in check}
        if check.get('reviewed_increment') and check.get('reviewed_size_tradeoff'):
            result[key]['prior_increment'] = check['reviewed_increment']
            result[key]['prior_size_reason'] = check['reviewed_size_tradeoff']
        if check.get('past_focus'):
            result[key].update(first_seen=check['first_seen'], focus_since=check['focus_since'],
                               earlier_issues=sorted(check['past_focus']))
        prior = check.get('observed_basis') or {}
        observed = _check_scope(market, view, at, check.get('affected_assets') or [check['asset']])
        changes = [a for a in sorted(observed.keys() | prior.keys()) if observed.get(a) != prior.get(a)]
        if changes:
            result[key]['changed' if prior else 'check_basis'] = changes
            if capital := _capital_review(market, changes, at):
                result[key].update(working_capital_review=capital, required_if_unresolved='exception.outcome')
            result[key]['reassess'] = '有新增或需复核的比较依据。核原件实际变化，不把同期更新当独立样本'
            if action in ('REUSE_UNLESS_CHANGED', 'SCHEDULED'):
                action = 'REASSESS'
        if (key.startswith('holding/') and check['issue'] == 'EXPOSURE'
                and (view.get('economic_exits') or {}).get(check['asset'], {}).get('quantity')):
            result[key]['reassess'] = '原数量问题已有可比范围，按共同数量重评持有与释放，保留账户差异'
            if action == 'REUSE_UNLESS_CHANGED':
                action = 'REASSESS'
        elif (key.startswith('holding/') and check['issue'] == 'EXPOSURE'
              and any(any((group.get(check['asset']) or {}).get(k) for k in ('quantity_gap', 'conditional_only'))
                      for group in (view.get('assessment_scope') or {}).get('by_unit', {}).values())):
            result[key]['reassess'] = ('已有每份两档价值。按 by_unit 重排持有与倾向减量，缺当期标价只作条件比较。'
                                       '分别核实数量和退出条件，净额门槛不计为可卖数量')
            if action in ('REUSE_UNLESS_CHANGED', 'SCHEDULED'):
                action = 'REASSESS'
        elif invalid := holding_conflicts(check, market):
            result[key]['reassess'] = ('、'.join(invalid) + ' 仅为报价或已不适用。先根据估值、实际需求、同量成本与承受力'
                                       '比较当下首选。仅真实经济冲突仍不可排序才保留局部未决，不能用价格本身支撑。')
            if action in ('REUSE_UNLESS_CHANGED', 'SCHEDULED'):
                action = 'REASSESS'
        elif not check.get('observations'):
            result[key]['reassess'] = '缺已核正反依据，本轮先重新选经济首选，不沿用旧未决'
            if action == 'REUSE_UNLESS_CHANGED':
                action = 'REASSESS'
        if (_unverified_claim(check, key) or (check.get('issue') in ('PRINCIPAL', 'RIGHTS')
                                              and not (check.get('conflict') or {}).get('missing'))):
            result[key]['reassess'] = ('原反证未区分本金和执行。先按正常到账比较保留用途与同量净回收。'
                                       '已有首选给 HOLD 或附净额门槛的 PREFER_REDUCTION，留执行条件。'
                                       '确属持仓权利或本金争议才用 conflict.ground，复核实质损失及改判边界')
            if action == 'REUSE_UNLESS_CHANGED':
                action = 'REASSESS'
        if key.startswith('topup/') and action != 'SCHEDULED':
            screen = (entry_screens or {}).get(key.split('/',1)[1])
            joint = joint_review(check, screen, second=bool(fresh and periods))
            if joint:
                result[key].update(joint_review=joint, required_if_unresolved='exception.outcome')
                if 'shared_declines' not in check.get('used_comparisons', ()):
                    cases = _joint_cases(screen)[check['asset']]
                    contrasts = {cash: {peer: t['shared_declines'] for peer, t in peers.items()
                                        if t.get('shared_declines')} for cash, peers in cases.items()}
                    if any(contrasts.values()):
                        result[key]['shared_declines'] = {c: v for c, v in contrasts.items() if v}
                action = 'CHANGE_METHOD'
        if _method_pending(check) and action not in ('SCHEDULED', 'CHANGE_METHOD'):
            result[key]['method_review_due'] = True
            action = 'DIAGNOSE'
        if movement := fee_changes.get(key):
            if action in ('SCHEDULED', 'REUSE_UNLESS_CHANGED'):
                action = 'REASSESS'
            result[key].update(fee_change=movement, required_if_unresolved='exception.outcome',
                countercase=check.get('countercase'), balance=(check.get('conflict') or {}).get('balance'),
                fee_scope='仅列出的一项承压，按历史同配比实扣试算。各档从优到劣，同列为相等，0 表示留现金。'
                          'first_comparison 表示首次测算，previous/current 是同费用下前后两次排序。reference/session 分别为原参考价和本次常规盘美元卖一。after_buy/same_exit_fee 只比较本次是否假设另付等额卖费。'
                          '对照基础、共同承压和等待代价。重新确定选择和改判金额，仍冲突才写独立结果。')
        for issue in ('pressure_review', 'fee_scope_correction'):
            if check.get(issue):
                if action in ('SCHEDULED', 'REUSE_UNLESS_CHANGED'):
                    action = 'REASSESS'
                result[key].update({issue: check[issue], 'required_if_unresolved': 'exception.outcome'})
        if key in rankings:
            result[key].update(balance_review=rankings[key], required_if_unresolved='exception.outcome')
            action = 'DIAGNOSE'
        if action in ('DIAGNOSE', 'CHANGE_METHOD'):
            result[key]['compare_again'] = (
                '在现有持仓上，比较保留用途和同量释放净额。单列最大损失与重买成本' if key.startswith('holding/') else
                '独立比较额外首批相对不加仓的压力损失与等待错过的收益，检验未估部分越过打平点的可能' if key.startswith('topup/') else
                '用已测压力和未估部分打平条件选择本期金额，分开比较延期和小额')
        result[key]['action'] = action
        if fresh:
            result[key]['new_observation'] = True
        elif (due or action == 'DIAGNOSE') and not (check.get('event_at') and millis(check['event_at']) > millis(at)):
            result[key]['required_if_unresolved'] = 'exception.outcome'
            result[key]['outcome_scope'] = ('先重排本项首选。仍未解决时说明用过的方法如何影响排序、为何仍冲突。'
                                            'awaiting_outcome 是已引用但尚未评定的比较，复用有效实测，勿重取或改写成新观察')
    return result


def _fee_reference(screen):
    """Compare the smallest actual same-weight debit with par cash, without quoting a lot."""
    costs = screen.get('purchase_costs') or {}
    sizes = costs.get('sizes') or []
    if (not sizes or screen.get('unpriced') or screen.get('covered_weight_pct') != '100'
            or screen.get('cash') != 'PAR' or screen.get('fx') != 'FIXED_USD_PARITY'
            or costs.get('basis') != 'HISTORICAL_BUY_COMMISSION_FIXED_USD_PARITY'
            or costs.get('period') != screen.get('period') or costs.get('currency') != screen.get('currency')
            or not costs.get('cost_basis_id') or len({s['cash'] for s in sizes}) != len(sizes)):
        return
    # purchase_costs binds the actual principal and paid fees per leg to this
    # valuation. Neither interpolate a new tier nor reapply the fee to gross cash.
    small = min(sizes, key=lambda s: Decimal(s['cash']))
    cash, fee = small['cash'], Decimal(small['paid_fee'])
    if fee <= 0 or Decimal(small['principal']) + fee != Decimal(cash):
        return
    result = {'cash': cash, 'paid_fee': small['paid_fee'], 'cost_basis_id': costs['cost_basis_id']}
    for key in ('base', 'adverse'):
        case = small['scenarios'][key]
        if abs(Decimal(case['after_buy']) - fee - Decimal(case['same_exit_fee'])) > Decimal('1e-12'):
            return
        result[key] = case['same_exit_fee']
    history = costs.get('matched_returns') or {}
    if history.get('basis') == 'ADJUSTED_LEGS_SAME_EXIT_FEE' and history.get('rows'):
        best = max(history['rows'], key=lambda r: Decimal(r['net_vs_cash'][cash]))
        if Decimal(best['net_vs_cash'][cash]) > max(Decimal(result['base']), 0):
            result['historical_upside'] = {'from': best['from'], 'to': best['to'], 'net': best['net_vs_cash'][cash]}
    return result


def _increment_screen(terms, weights, currency, amount, at, fund_asks, *, account=None, reference=False):
    from .trading_comparison import monthly_paths, planning_scenarios
    policy = {'currency': currency, 'inputs': {'weights': weights},
              'account_view': account, 'fund_asks': fund_asks}
    paths = monthly_paths(weights, amount, {'amount': amount})
    screen = planning_scenarios(policy, terms, paths, at, reference_stress=reference)
    if reference and (sample := _fee_reference(screen)):
        screen['fee_reference'] = sample
    return screen


def risk_tradeoff(raw, terms, weights, currency, amount, anchor, at, *, fund_asks=None, reference_screen=None, cash_comparison=None):
    """A voluntary exposure comparison, never permission to purchase or proof of a net loss.

    Test marginal capital using common-horizon estimates and matched marks. If a leg is
    missing, show the return *required* for that part, not an assumed zero.
    """
    from .trading_comparison import measured_risk_legs
    if not isinstance(raw, dict) or not isinstance(anchor, dict):
        raise ValueError('risk_tradeoff requires a frozen valuation and a comparison of the marginal exposure')
    quantity = dec._amount_text(Decimal(amount))
    if Decimal(quantity) <= 0:
        raise ValueError('compare a positive amount of incremental risk')
    screen = reference_screen if reference_screen is not None else _increment_screen(
        terms, weights, currency, quantity, at, fund_asks)
    driver = anchor['source']
    measured = screen.get('by_amount', {}).get(quantity)
    if not measured or Decimal(measured['adverse']['covered_change']) >= 0:
        raise Conflict('test the actual marginal exposure on one horizon, with a loss in the covered stress case')
    drivers = measured_risk_legs(screen, terms, quantity)
    quoted_driver = (cash_comparison and driver in cash_comparison['drivers'].values()
                     and cash_comparison['amount'] == quantity and cash_comparison['currency'] == currency
                     and str(cash_comparison['horizon_days']) == str(screen['period'])
                     and set(cash_comparison.get('unpriced', cash_comparison['drivers'])) == set(screen['unpriced']))
    if quoted_driver and 'unpriced' in cash_comparison:
        asset = next(a for a, key in cash_comparison['drivers'].items() if key == driver)
        leg = screen['legs'].get(asset) or {}
        if (leg.get('valuation') != driver or asset in screen['unpriced']
                or Decimal(leg.get('gross_pct', {}).get('adverse', 0)) >= 0):
            raise Conflict('独立压力须来自同一已估成员的本期实测，不能用未估成员缺口代替')
    if ((driver not in drivers.values() and not quoted_driver) or not terms[driver].get('assessment')
            or anchor.get('quote') != terms[driver]['assessment']):
        raise Conflict('用同档已核压力来源和原估值。无报价的补仓可核同期间下行与本组边际损失。')
    # A risk preference is the author's decision under these numbers, not an
    # automatic trigger based on a ratio or an invented probability.
    answers = {k: dec._text(raw.get(k), 'risk_tradeoff.' + k) for k in
               ('why', 'countercase', 'flip')}
    if 'loss_reason' in raw:
        answers['loss_reason'] = dec._text(raw['loss_reason'], 'why the measured loss at this size is unacceptable')
    if _only_gap(answers['why']):
        raise Conflict('未核实的条件本身不能决定风险取舍。按已核增量损失、替代用途和错过的收益重比')
    if 'loss_reason' in answers and _only_gap(answers['loss_reason']):
        raise Conflict('不能因条件未知要求保本。以本档承压或永久损失解释为何不接受')
    if screen['unpriced']:
        answers['residual'] = dec._text(raw.get('residual'),
            'compare the unpriced share at its break-even return, and explain why the measured risk still dominates')
    if quoted_driver:
        if (_only_gap(answers['residual']) or _only_gap(answers['countercase'])):
            raise Conflict('用原配比的经营证据解释补偿差距与首批胜出的情形，不能凭缺数推导等待')
        if not _boundary_assessed(cash_comparison, answers['why'], answers['residual'], answers['countercase']):
            raise Conflict('核 cash_comparison 的首批基础、压力及最强反例，用 risk_tradeoff 分析两侧实测差额及改变取舍的经济依据')
    # Optional fields add independent evidence. Counting a fixed number of
    # unique strings accepted copied reasons and rejected complete ones.
    arguments = [_text(x) for x in (*answers.values(), anchor['quote'])]
    if not all(arguments) or len(set(arguments)) != len(arguments):
        raise Conflict('区分风险、首批反证、翻转条件和原估值。未估部分和保本要求如适用，各给独立理由')
    history = (screen.get('purchase_costs') or {}).get('stress_from_declines')
    if history and reference_screen is not None:
        asset = next(a for a, source in drivers.items() if source == driver)
        if asset in history['assets']:
            answers['reference_stress'] = {'asset': asset, 'asset_period': history['asset_period']}
    if quoted_driver:
        answers['cash_comparison'] = cash_comparison
    elif reference_screen is not None and screen.get('fee_reference'):
        answers['fee_reference'] = screen['fee_reference']
    return {**answers, 'source': driver, 'amount': quantity, 'currency': currency,
            'basis': screen['basis'], 'period': screen['period'], 'covered_weight_pct': screen['covered_weight_pct'],
            'unpriced': screen['unpriced'], 'comparison': measured}


def _quoted_exit_test(case, weights, unit):
    """Keep the conditional break-even from actual lots, separately from the mark screen.

    Payment may be unverified. Never let it erase a measured counterfactual
    or let a counterfactual supply funds, imply a forecast or qualify an order.
    """
    gaps = case.get('execution_gaps')
    charges = case.get('charges') or {}
    study = case.get('attribution') or {}
    missing = study.get('missing') or []
    if (not isinstance(gaps, dict) or set(gaps) - {'funding'}
            or ('funding' in gaps and (not gaps['funding'] or
                set(gaps['funding']) - {'VERIFY_AVAILABLE_FUNDS', 'SETTLEMENT_CURRENCY'}))
            or case.get('price_basis') != 'OFFER' or case.get('depth_covers_size') is not True
            or any(g['kind'] != 'IDEAL' for g in (case.get('price_gaps') or {}).values())
            or case.get('exit_assumption') != 'SAME_VERIFIED_RATE_AND_FX'
            or study.get('fee_basis') != 'QUOTED_SIZE' or charges.get('funding_unit') != unit
            or charges.get('conversion') or not missing or not set(missing) < set(weights)
            or set(case.get('fee_basis') or {}) != set(weights)
            or any(basis != 'MAIN' for basis in case['fee_basis'].values())
            or set(study.get('principal', {})) != set(weights)):
        return None
    scenarios = study.get('missing_exit_break_even') or {}
    base = scenarios.get('BASE')
    if not base or 'ADVERSE' not in scenarios:
        return None
    # The scenarios share a single purchase. The unspent lot remainder
    # cancels against cash retention and must not be credited a second time.
    required = {}
    for name in ('BASE', 'ADVERSE', 'HOLDING_RISK'):
        item = scenarios.get(name)
        if item is None:
            continue
        if (item['currency'] != unit or item['debit'] != base['debit'] or item['unspent'] != base['unspent']
                or Decimal(item['debit']) + Decimal(item['unspent']) != Decimal(case['amount'])):
            return None
        required[name] = item['required_net_exit']
    return {'amount': case['amount'], 'currency': unit, 'assets': missing,
            'horizon_days': case.get('horizon_days'),
            'basis': case['exit_assumption'], 'debit': base['debit'], 'unspent': base['unspent'],
            'funding_conditions': gaps.get('funding', []), 'required_net_exit': required}


def _flat_exits(case, quoted, *, all_legs=False):
    """Return net proceeds at the paid prices only for verified proportional fees."""
    from .trading_recovery import _entry_debit, exit_cost
    # For a whole-lot sensitivity all prices use the fill currency. A
    # fundamental forecast may be denominated in a different currency.
    assets = sorted(case['fills']) if all_legs else quoted['assets']
    unit = quoted['currency']
    terms, charges = case.get('exit_terms') or {}, case.get('charges') or {}
    if (not assets or len(set(assets)) != len(assets) or unit not in ('USDC', 'USDT')
            or not quoted.get('horizon_days') or not charges.get('trade_debit')
            or Decimal(charges['trade_debit']) != Decimal(quoted['debit'])
            or case.get('exit_assumption') != 'SAME_VERIFIED_RATE_AND_FX'
            or charges.get('funding_unit') != unit or charges.get('conversion')):
        return
    flat = {}
    total = Decimal(0)
    for a in assets:
        fill = (case.get('fills') or {}).get(a) or {}
        leg = (case.get('leg_values') or {}).get(a) or {}
        term = terms.get(a) or {}
        receipt = (charges.get('received_fees') or {}).get(a)
        if (not fill.get('covered') or not fill.get('quantity') or not fill.get('notional')
                or not leg.get('net_quantity') or not leg.get('entry') or not fill.get('vwap')
                or any(x.get('currency') != unit for x in (fill, term))
                or (leg.get('currency') != unit and not (all_legs and leg.get('currency') == 'USD'))
                or (charges.get('fees_by_asset') or {}).get(a) is None
                or Decimal(charges['fees_by_asset'][a]) < 0
                or term.get('rate_pct') is None or not 0 <= Decimal(term['rate_pct']) < 100
                or term.get('minimum') is None or Decimal(term['minimum']) != 0
                or Decimal(term.get('quote_units_per_settlement') or '0') != 1
                or Decimal((charges.get('quote_units_per_settlement') or {}).get(a) or '0') != 1):
            return
        rate = Decimal(term['rate_pct']) / 100
        if (bool(charges.get('received_fees')) != (receipt is not None)
                or Decimal(charges['fees_by_asset'][a]) != Decimal(fill['notional']) * rate):
            return
        if receipt is not None and (receipt.get('scope') != 'MAIN' or not receipt.get('as_of')
                or any(receipt.get(k) is None for k in ('rate_pct', 'fee_quantity', 'net_quantity'))
                or Decimal(receipt['rate_pct']) != Decimal(term['rate_pct'])
                or Decimal(receipt['fee_quantity']) != Decimal(fill['quantity']) * rate
                or Decimal(receipt['fee_quantity']) + Decimal(receipt['net_quantity']) != Decimal(fill['quantity'])):
            return
        paid, net = _entry_debit(charges, a, fill)
        total += paid
        entry = Decimal(fill['vwap'] if all_legs else leg['entry'])
        gross = entry * net
        if (paid <= 0 or min(net, entry) <= 0 or net > Decimal(fill['quantity'])
                or net != Decimal(leg['net_quantity']) or entry != Decimal(fill['vwap'])
                or (all_legs and abs(Decimal(fill['quantity'])*entry-Decimal(fill['notional'])) > Decimal('1e-12'))
                or gross != Decimal(case['attribution']['principal'][a])):
            return
        flat[a] = gross - exit_cost(terms, {a: gross})
        if flat[a] <= 0:
            return

    if all_legs and total != Decimal(quoted['debit']):
        return
    return flat


def _paid_loss_test(case, quoted):
    """Use the actual lot and one cash comparator, never a recovery forecast or a loss limit."""
    flat = _flat_exits(case, quoted)
    if not flat:
        return
    observed = case['attribution']['missing_exit_break_even']
    combined = sum(flat.values())
    debit = Decimal(quoted['debit'])
    changes = {}
    for key, required in quoted['required_net_exit'].items():
        receipt = observed[key].get('known_net_exit')
        if receipt is None or abs(Decimal(receipt) + Decimal(required) - debit) > Decimal('0.00000001'):
            return
        # Unspent cash is the same on both sides. A total loss here is
        # confined to the unpriced assets, not to the entire basket.
        net = Decimal(receipt) - debit
        changes[key] = {'if_flat': _rounded_sizing(net + combined), 'if_lost': _rounded_sizing(net)}
    # Compare the actual small order with unused cash at the same time.
    # Do not convert a stress boundary or an unpriced leg into a policy.
    flat_delta = {k: combined - Decimal(v) for k, v in quoted['required_net_exit'].items()}
    base, adverse = flat_delta.get('BASE'), flat_delta.get('ADVERSE')
    if base is None or adverse is None:
        return
    order = ('CASH_AHEAD' if max(flat_delta.values()) < 0 else
             'LOT_AHEAD' if min(flat_delta.values()) > 0 else
             'MIXED' if min(flat_delta.values()) < 0 < max(flat_delta.values()) else 'TOUCHES_PAR')
    comparison = {'net_if_flat': _rounded_sizing(combined), 'flat_order': order}
    # Only interpolate the two named scenarios. There is no probability model.
    if base > 0 > adverse:
        comparison['base_adverse_crossover_pct'] = _rounded_sizing(base * 100 / (base - adverse))
    return {'basis': 'QUOTED_NET_UNPRICED_SCENARIOS', 'changes': changes, **comparison}


def _two_exit_test(case, quoted):
    """What would each unvalued leg have to earn if its peer exits flat or at zero?"""
    assets = quoted['assets']
    if len(assets) != 2 or not (flat := _flat_exits(case, quoted)):
        return

    def needed(required, asset):
        # If the other legs already cover the debit, avoid an impossible loss >100%.
        return dec._amount_text(max(Decimal('-100'), (required / flat[asset] - 1) * 100))

    scenarios = {}
    for name, total in quoted['required_net_exit'].items():
        target = Decimal(total)
        row = case['attribution']['missing_exit_break_even'][name]
        if (row.get('known_net_exit') is None or
                abs(Decimal(row['known_net_exit']) + target - Decimal(quoted['debit'])) > Decimal('0.00000001')):
            return
        scenarios[name] = {
            'change_if_both_flat': dec._amount_text(sum(flat.values()) - target),
            'return_at_par_pct': {a: {'peer_flat': needed(target - flat[other], a),
                                      'peer_no_recovery': needed(target, a)}
                                  for a, other in (assets, assets[::-1])}}
    return {'net_if_flat': {a: dec._amount_text(x) for a, x in flat.items()}, 'scenarios': scenarios}


def _paired_moves(case, quoted, history):
    """Replay aligned *changes* at the lot's paid quotes, never a forecast.

    This varies BTC and BNB/BTC together. The fixed BTC terminal value and
    historical BNB/BTC *level* in relative_cash answer a different question.
    Assume unchanged stablecoin basis. No pooling across overlapping filters.
    """
    try:
        return _aligned_changes(case, quoted, history)
    except (KeyError, ValueError, AttributeError, TypeError, DecimalException):
        # An incomplete historical series cannot stand in for matched lots.
        return


def _aligned_changes(case, quoted, history):
    unit = quoted.get('currency')
    pair = {'BTC', 'BNB'}
    fills = case.get('fills') or {}
    legs = case.get('leg_values') or {}
    fees = case.get('charges') or {}
    terms = case.get('exit_terms') or {}
    days = history.get('horizon_days')
    if (quoted.get('horizon_days') != days or days != case.get('horizon_days') or not case.get('depth_covers_size')
            or set(fills) != pair or set(terms) != pair or set(legs) != pair
            or not quoted.get('loss_test') or not fees.get('received_fees')):
        return
    flat = _flat_exits(case, quoted, all_legs=True)
    changes = _matched_windows(history)
    if not flat or not changes:
        return
    debit = Decimal(quoted['debit'])
    checks = history['direction_checks']
    def display(d):
        return dec._amount_text(d.quantize(Decimal('0.000001')))

    observations = []
    for start, end, btc, relative in changes:
        net_at_flat_btc = flat['BTC'] + flat['BNB'] * relative
        if net_at_flat_btc <= 0:
            return
        observations.append({'from': start, 'to': end,
            'btc_pct': display((btc-1)*100), 'ratio_pct': display((relative-1)*100),
            'btc_to_tie_pct': display((debit/net_at_flat_btc-1)*100),
            'if_btc_flat': display(net_at_flat_btc-debit),
            'joint_net': display(net_at_flat_btc*btc-debit)})
    return {'basis': 'MATCHED_CHANGES_UNCHANGED_FX', 'currency':unit, 'amount':quoted['amount'],
            'horizon_days':days, 'rows':observations,
            'by_filter':[c['starts'] for c in checks]}


def _matched_windows(history):
    """Only the aligned prices are shared. Cash, costs and quantities are separate."""
    src = history.get('sources') or []
    days = history.get('horizon_days')
    checks = history.get('direction_checks') or []
    by_date = history.get('windows') or []
    current = (history.get('current') or {}).get('from')
    if (not current or not by_date or not checks or type(days) is not int or days <= 0
            or any(s.get('type') != 'BLOB' or not s.get('digest') for s in src)
            or len({s['digest'] for s in src}) != len(src) or len(src)<2):
        return
    # A row can enter several direction filters. Use each dated pair once.
    if any(check.get('count') != len(set(check.get('starts', ())))
           or check.get('count') != len(check.get('starts', ())) for check in checks):
        return
    starts = {k for check in checks for k in check['starts']}
    windows = {w['from']: w for w in by_date}
    if not starts or not starts <= windows.keys() or len(windows) != len(by_date):
        return
    observations = []
    last_end = None
    for start in sorted(starts):
        period = windows[start]
        end = period['to']
        if ((date.fromisoformat(end) - date.fromisoformat(start)).days != days
                or date.fromisoformat(end) > date.fromisoformat(current) or (last_end and start < last_end)):
            return
        last_end = end
        b0, b1, r0, r1 = [Decimal(period[k]) for k in
            ('btc_start_usdt','btc_end_usdt','start_btc_per_bnb','end_btc_per_bnb')]
        if not all(v.is_finite() and v > 0 for v in (b0,b1,r0,r1)):
            return
        btc, relative = b1 / b0, r1 / r0
        observations.append((start,end,btc,relative))
    return observations


def monthly_history(snapshot, market, account, at):
    """Unlevered paired returns for dated scenarios, without using the top-up decision."""
    if (not account or not market or snapshot.get('account_snapshot') != account or
            snapshot.get('market_binding') != market):
        return
    try:
        series = snapshot['holding_inputs']['BNB']['relative_history']
        if (date.fromisoformat(series['current']['from']) > utc(at).date() or
                any(not re.fullmatch(r'(?:sha256:)?[0-9a-f]{64}', s['digest']) for s in series['sources'])):
            return
        rows = _matched_windows(series)
        if not rows:
            return
        def percent(v):
            return ((v-1)*100).quantize(Decimal('0.000001'))
        samples = {}
        for start, end, btc, relative in rows:
            # Use the displayed price moves as published. Retain their
            # product without further rounding, independently of lot fills.
            b, r = percent(btc), percent(relative)
            samples[start] = {'to':end, 'ratio_pct':dec._amount_text(r),
                              'returns_pct':{'BTC':dec._amount_text(b), 'BNB':dec._amount_text(b+r+b*r/100)}}
        return {'days':series['horizon_days'], 'samples':samples, 'sources':series['sources']}
    except (KeyError, ValueError, AttributeError, TypeError, DecimalException):
        return


def _relative_cash_test(case, history, scenarios):
    """Value one missing leg at matched historical ratios, holding the other leg's scenario fixed.

    Changing the window alignment is a sensitivity check, not more independent
    observations. Fees use the same lot, conversion terms and settlement currency.
    """
    from .trading_recovery import exit_cost
    if (not history or not case.get('horizon_days') or case['horizon_days'] != history.get('horizon_days')
            or not history.get('sources') or not history.get('direction_checks')):
        return
    checks = history['direction_checks']
    output, terms = {}, case.get('exit_terms') or {}
    if set(terms) != {'BTC', 'BNB'}:
        return
    for name in ('BASE', 'ADVERSE', 'HOLDING_RISK'):
        row = scenarios.get(name) or {}
        pair = row.get('relative_exit') or {}
        counts = pair.get('observations_at_or_above') or []
        if (row.get('asset') != 'BNB' or pair.get('unit') != 'BTC/BNB' or not pair.get('required_ratio')
                or len(counts) != len(checks) or pair.get('assumption') != case['exit_assumption']
                or row['net_quantity'] != case['leg_values']['BNB']['net_quantity']):
            continue
        anchor = Decimal(pair['anchor_price']) * Decimal(row['net_quantity'])
        # Compare with the entire budget. Unspent cash is identical on
        # both sides and already removed from required_net_exit.
        def net_change(ratio):
            gross = anchor * Decimal(ratio)
            return gross - exit_cost(terms, {'BNB': gross}) - Decimal(row['required_net_exit'])

        if anchor <= 0 or abs(net_change(pair['required_ratio'])) > Decimal('0.00000001'):
            continue
        observed = []
        for check, hits in zip(checks, counts):
            shifted = check.get('start_sensitivity') or {}
            if not 0 <= hits <= check['count'] or check['count'] != len(check.get('starts', [])):
                return
            prices = {'original_high': check.get('high_btc_per_bnb'), 'peak': shifted.get('highest_high'),
                      'outside_peak': shifted.get('high_without_peak_overlap')}
            observed.append({'at_or_above': hits,
                             **{key: dec._amount_text(net_change(v)) for key, v in prices.items() if v}})
        output[name] = {'required_ratio': pair['required_ratio'], 'net_minus_cash': observed}
        if 'required_ratio_vs_wait' in pair and row.get('wait_route') and 'wait_gain' in row:
            output[name].update(required_ratio_vs_wait=pair['required_ratio_vs_wait'], wait_gain=row['wait_gain'])
    if 'BASE' not in output or 'ADVERSE' not in output:
        return
    groups = []
    for check in checks:
        shifted = check.get('start_sensitivity') or {}
        groups.append({'match': check['same_direction'], 'count': check['count'],
                       **({'original_high': check['high_btc_per_bnb']} if check.get('high_btc_per_bnb') else {}),
                       **{k: shifted[k] for k in ('peak_from', 'peak_to', 'highest_high',
                                                  'high_without_peak_overlap') if k in shifted}})
    return {'unit': 'BTC/BNB', 'filters': groups, 'scenarios': output}


def _quoted_risks(case, quoted, drivers):
    """Reconcile to both whole-lot exits before changing one known leg at a time."""
    from .trading_recovery import exit_cost
    flat = _flat_exits(case, quoted)
    if not flat:
        return
    known = case['attribution']['principal'].keys() - flat.keys()
    if not drivers.keys() <= known:
        return
    endpoints, debit = {}, Decimal(quoted['debit'])
    for side in ('base', 'adverse'):
        proceeds = {}
        for asset in known:
            leg = case['leg_values'].get(asset) or {}
            if (leg.get(side) is None or Decimal(leg.get('entry') or 0) <= 0
                    or asset not in case.get('exit_terms', {})):
                return
            gross = Decimal(case['attribution']['principal'][asset]) * Decimal(leg[side]) / Decimal(leg['entry'])
            proceeds[asset] = gross - exit_cost(case['exit_terms'], {asset: gross})
        target = Decimal(quoted['required_net_exit'][side.upper()])
        if abs(sum(proceeds.values()) + target - debit) > Decimal('0.00000001'):
            return
        endpoints[side] = proceeds
    return debit, sum(flat.values()), endpoints


def _single_risk(study, terms, amount, case, quoted):
    """Stress one observed exposure, holding all other priced legs at base.

    Use actual net units and the verified fee assumption when available.
    Otherwise show only frozen gross contributions. A partial reference
    has no whole-basket result unless the missing returns are stipulated.
    """
    from .trading_comparison import measured_risk_legs
    drivers = measured_risk_legs(study, terms, amount)
    if not drivers or len(set(drivers.values())) != len(drivers):
        return
    row = study['by_amount'][dec._amount_text(Decimal(amount))]
    missing = study.get('unpriced', [])
    timed = quoted and quoted.get('horizon_days') == study['period']
    lot = (_quoted_risks(case, quoted, drivers)
           if timed and sorted(quoted['assets']) == missing else None)
    if lot:
        debit, residual, legs = lot
        base = sum(legs['base'].values()) + residual - debit
        basis = 'QUOTED_NET_UNPRICED_FLAT'
    else:
        residual = Decimal(row['unpriced_principal'])
        legs = {side: {a: Decimal(v) for a, v in row[side]['contribution'].items()}
                for side in ('base', 'adverse')}
        base = Decimal(row['base']['covered_change'])
        basis = study['basis']

    def rounded(num):
        return dec._amount_text(num.quantize(Decimal('0.0001')))

    def result(change):
        data = {'change_vs_cash' if lot or not missing else 'covered_change': rounded(change)}
        if missing and residual > 0:
            if change > residual:
                data['surplus_without_recovery'] = rounded(change - residual)
            else:
                data['unpriced_move_to_par_pct'] = rounded(-100 * change / residual)
        return data

    alternatives = {source: result(base + legs['adverse'][a] - legs['base'][a])
                    for a, source in drivers.items()}
    return {'basis': basis, 'base': result(base), 'others_at_base': alternatives}


def _signed_amounts(*reasons, currency=None):
    named = ' '.join(t for t in reasons if t).translate(str.maketrans('＋−－', '+--'))
    amounts = set()
    for match in re.finditer(r'(?<![\d.])[+-]\s*\d+\.\d{2,}(?!\d|\.\d|\s*[%％])', named):
        if currency:
            unit = re.match(r'\s*([a-z]+|万|千|亿|倍|基点|个百分点)', named[match.end():], re.I)
            if unit and unit[1].upper() != currency:
                continue
        amounts.add(Decimal(re.sub(r'\s+', '', match[0])))
    return amounts


def _shows_amount(amounts, expected):
    target = Decimal(expected)
    return any(v * target > 0 and abs(v - target) <= Decimal(5).scaleb(v.as_tuple().exponent - 1)
               for v in amounts)


def _boundary_assessed(study, *reasons):
    """Match a conditional downside and its strongest measured alternative, allowing ordinary cent rounding."""
    expected = [study['scenarios']['ADVERSE']['net_minus_cash'], study['countercase']['net_minus_cash']]
    amounts = _signed_amounts(*reasons)
    return all(_shows_amount(amounts, n) for n in expected)


def historical_countercase_issue(risk, *, matched=None, entry=None):
    """Check specific claims against the selected lot or the same historical debit, never mix them."""
    text = risk.get('countercase') if isinstance(risk, dict) else None
    if not isinstance(text, str) or not text.strip():
        return
    if matched and matched.get('case') == 'MATCHED_CHANGES':
        # _matched_windows rejects overlapping periods and ends every observation before
        # the current comparison. Membership of two filters does not duplicate a return.
        for clause in re.split(r'[，。；！？\n]', text):
            if (re.search(r'(?:来自|源于|取自|属于|采用|是|为|与|跟|和|存在|发生).{0,16}重叠', clause)
                    and re.search(r'压力|价格路径|本期|当前|本轮|回报窗', clause)
                    and not re.search(r'非|不|未|没有|无|并未|避免|不能|是否|可能|假设|如果|若|假如|筛选|过滤', clause)):
                return (f"首档反例为 {matched['from']} 至 {matched['to']} 的历史共同变动。"
                        "已核样本不交叠，当前压力为另一个情景。若另指其他对照，区分来源、两段日期及实际关联")
        return
    if not entry or not entry.get('unit_only'):
        return
    ref = entry.get('fee_reference') or {}
    best = ref.get('historical_upside')
    if not best or not re.search(r'历史|上行季度|同费|同额卖费|同等卖费|同配比|同一费率', text):
        return
    # A more recent period can be more relevant. Require the comparison only when
    # a different measured return was quoted as the countercase, not for a base case.
    values = _signed_amounts(text, currency=entry['currency'])
    if not values or _shows_amount(values, best['net']):
        return
    values = {v for v in values if not _shows_amount([v], ref['base'])}
    if not values:
        return
    history = (entry.get('purchase_costs') or {}).get('matched_returns') or {}
    if history.get('basis') != 'ADJUSTED_LEGS_SAME_EXIT_FEE':
        return
    for row in history.get('rows', ()):
        net = row['net_vs_cash'][ref['cash']]
        if Decimal(net) > 0 and _shows_amount(values, net):
            return (f"同费反例对应 {row['from']} 至 {row['to']}。同配比 {ref['cash']} {entry['currency']} "
                    f"最强上行在 {best['from']} 至 {best['to']}，净差 {Decimal(best['net']):+.2f}。"
                    "核最强反例和等待代价。侧重近期可保留，分列两段及取舍依据")


def _lot_text(test, reason=''):
    paths = test['scenarios']
    net = lambda k: Decimal(paths[k]['net_minus_cash'])
    label = '、'.join(test.get('unpriced', test['drivers']))
    text = (f"首档 {test['amount']} {test['currency']}，同费率、汇率不变且 {label} 按买价退出时，"
            f"{test['horizon_days']} 天")
    if reason and _boundary_assessed(test, reason):
        return text + '按同档留现比较。' + reason
    text += f"基础情景较留现 {net('BASE'):+.2f}，压力 {net('ADVERSE'):+.2f}。"
    other = test['countercase']
    if other['case'] == 'MATCHED_CHANGES':
        text += (f"按 {other['from']} 至 {other['to']} 的共同变动试算，"
                 f"首批可多得 {Decimal(other['net_minus_cash']):.2f} {test['currency']}。")
    return text + reason


def _cash_boundary(case, quote):
    """Keep the observed units fixed. The cost to tie is not a new executable quote."""
    flat = _flat_exits(case, quote)
    if not flat or (net := sum(flat.values())) <= 0:
        return
    debit = Decimal(quote['debit'])
    scenarios = {}
    for path, exit_required in quote['required_net_exit'].items():
        shortfall = Decimal(exit_required) - net
        scenarios[path] = {
            'net_minus_cash': _rounded_sizing(-shortfall),
            'unpriced_move_to_tie_pct': _rounded_sizing(100 * shortfall / net),
            'debit_to_tie': _rounded_sizing(debit - shortfall)}
    return {'amount': quote['amount'], 'debit': quote['debit'], 'scenarios': scenarios}


def _peak_move(quoted, base):
    moves = (quoted.get('relative_cash') or {}).get('paired_moves') or {}
    if (moves.get('basis') == 'MATCHED_CHANGES_UNCHANGED_FX' and moves.get('rows')
            and moves.get('currency') == quoted['currency'] and moves.get('amount') == quoted['amount']
            and str(moves.get('horizon_days')) == str(quoted['horizon_days'])):
        peak = max(moves['rows'], key=lambda r: Decimal(r['joint_net']))
        if Decimal(peak['joint_net']) > max(base, 0):
            return {'case': 'MATCHED_CHANGES', 'net_minus_cash': peak['joint_net'],
                    'from': peak['from'], 'to': peak['to']}


def _covered_loss(case, quoted, asset):
    # Use the loss on the priced leg only when both paths are below its own
    # quote. A missing terminal value on the other leg cannot cause that loss.
    legs = case['leg_values']
    row = legs.get(asset) or {}
    moves = ((quoted.get('relative_cash') or {}).get('paired_moves') or {}).get('rows') or []
    return (set(legs) - set(quoted['assets']) == {asset}
            and row.get('state') in ('OPEN_RISK', 'INTACT')
            and row.get('currency') == quoted['currency'] and row.get('horizon_days') == quoted['horizon_days']
            and all(row.get(k) is not None for k in ('base', 'adverse', 'entry'))
            and Decimal(row['adverse']) <= Decimal(row['base']) < Decimal(row['entry'])
            and quoted['loss_test']['flat_order'] == 'CASH_AHEAD'
            and any(Decimal(r['joint_net']) < 0 for r in moves) and _peak_move(quoted, Decimal(0)) is not None)


def _supply_sensitivity(value, net):
    # Replay the observed change once, at unchanged aggregate balance demand.
    # It is not a terminal estimate. Pool flows need not be sales or new float.
    supply = ((value.get('value_drivers') or {}).get('supply_tests') or {}).get('circulation') or {}
    if (supply.get('basis') != 'CMC_CIRCULATING_ESTIMATE' or not supply.get('source')
            or not supply.get('end') or not supply.get('end_bnb')):
        return
    end = Decimal(supply['end_bnb'])
    effects = {}
    for days, row in (supply.get('days') or {}).items():
        start = Decimal(row['start_bnb'])
        if start <= 0 or end <= 0 or end - start != Decimal(row['net_change_bnb']):
            continue
        change = start / end - 1
        effects[days] = {'price_change_pct': _rounded_sizing(100 * change),
                         'net_change': _rounded_sizing(net * change)}
    if effects:
        return {'end': supply['end'], 'days': effects}


def _lot_comparison(terms, weights, small, cases, quoted):
    """Keep valuation evidence separate from the assets repriced at cost."""
    if not (quoted or {}).get('loss_test'):
        return
    assets = quoted['assets']
    drivers = {}
    covered = None

    def valuation(a):
        matches = [(k, v) for k, v in terms.items() if k.startswith('valuation/') and v.get('assets') == [a]]
        if len(matches) == 1:
            key, value = matches[0]
            evidence = value.get('holding_case') or {}
            if (evidence.get('state') == small['leg_values'][a].get('state') and evidence.get('observation')
                    and evidence.get('transmission') and value.get('price_implication') and value.get('assessment')):
                return key, value
        return None, {}

    for asset in assets:
        key, value = valuation(asset)
        operating = (value.get('value_drivers') or {}).get('operating_test') or {}
        if not key or not operating.get('source') or not operating.get('period_end'):
            return
        if small['leg_values'][asset].get('state') == 'OPEN_RISK':
            drivers[asset] = key
        elif len(assets) == 1 and small['leg_values'][asset].get('state') == 'UNESTABLISHED':
            priced = set(weights) - set(assets)
            if len(priced) != 1 or not _covered_loss(small, quoted, (focus := next(iter(priced)))):
                return
            source, priced_value = valuation(focus)
            estimate = priced_value.get('holding_estimate') or {}
            if (not source or estimate.get('asset') != focus or not estimate.get('premise')
                    or any(estimate.get(k) != small['leg_values'][focus].get(k)
                           for k in ('horizon_days', 'currency', 'base', 'adverse'))):
                return
            drivers[focus] = source
            covered = value
        else:
            return
    test = _cash_boundary(small, quoted)
    if not test:
        return
    paths = test['scenarios']
    base = Decimal(paths['BASE']['net_minus_cash'])
    adverse = Decimal(paths['ADVERSE']['net_minus_cash'])
    if adverse >= 0:
        return
    counter = {'case': 'BASE', 'net_minus_cash': paths['BASE']['net_minus_cash']} if base > 0 else None
    counter = _peak_move(quoted, base) or counter
    if not counter:
        return
    result = {**test, 'currency': quoted['currency'], 'horizon_days': quoted['horizon_days'],
              'drivers': drivers, 'countercase': counter}
    if covered:
        result['unpriced'] = list(assets)
        if assets == ['BNB'] and (effect := _supply_sensitivity(covered, Decimal(quoted['loss_test']['net_if_flat']))):
            result['constant_balance'] = effect
    larger = min((r for r in cases if Decimal(r['amount']) > Decimal(small['amount'])),
                 key=lambda r: Decimal(r['amount']), default=None)
    if larger:
        other = _quoted_exit_test(larger, weights, quoted['currency'])
        if (other and other['assets'] == assets and other['horizon_days'] == quoted['horizon_days']
                and _paid_loss_test(larger, other) and Decimal(other['debit']) > Decimal(quoted['debit'])):
            result['larger'] = _cash_boundary(larger, other)
    return result


def small_entry_test(result, terms, cases, at, *, history=None, account=None, fund_asks=None, reference_screen=None):
    from .trading_comparison import marginal_test
    small = min(cases, key=lambda c: Decimal(c['amount'])) if cases else None
    amount = small['amount'] if small else '100'
    study = reference_screen if small is None and reference_screen is not None else _increment_screen(
        terms, result['weights'], result['currency'], amount, at, fund_asks, account=account, reference=small is None)
    quoted = _quoted_exit_test(small, result['weights'], result['currency']) if small else None
    if quoted and (changes := _paid_loss_test(small, quoted)):
        quoted['loss_test'] = changes
    if quoted and len(quoted['assets']) == 2:
        if pair := _two_exit_test(small, quoted):
            quoted['two_leg_exit'] = pair
    if quoted and quoted['assets'] == ['BNB']:
        comparison = _relative_cash_test(small, history or result.get('relative_history'),
                                         small['attribution']['missing_exit_break_even'])
        if comparison:
            quoted['relative_cash'] = comparison
            if history and (moves := _paired_moves(small, quoted, history)):
                comparison['paired_moves'] = moves
    if comparison := _lot_comparison(terms, result['weights'], small, cases, quoted):
        quoted['cash_comparison'] = comparison
    risks = _single_risk(study, terms, amount, small, quoted)
    return {**marginal_test(study, amount), 'unit_only': not small,
            **({'fund_repricing': study['fund_repricing'], 'fund_asks': fund_asks} if 'fund_repricing' in study else {}),
            **({'single_risk': risks} if risks else {}),
            **({'purchase_costs': study['purchase_costs']} if study.get('purchase_costs') else {}),
            **({'fee_reference': study['fee_reference']} if not small and study.get('fee_reference') else {}),
            **({'quoted_exit': quoted} if quoted else {}), **({'pct': small['pct']} if small else {})}


def topup_tradeoff(row, result, terms, cases, at, *, fund_asks=None, account=None, history=None):
    """Match the alternative to a tested small lot, or show unit economics only."""
    raw = row['recovery']
    if 'risk_tradeoff' not in raw:
        return
    review = result['recovery']
    if result['decision'] != 'WAIT' or review['stance'] not in ('WAIT_PRICE', 'WAIT_EVIDENCE', 'REVALUE'):
        raise Conflict('a risk comparison can support a deliberate wait, not a purchase, pause or unresolved direction')
    reference = lot = None
    if cases:
        pct = dec._decimal(raw.get('alternative_pct'), 'competing small tranche')
        candidate = next((c for c in cases if Decimal(c['pct']) == pct), None)
        if not candidate:
            raise Conflict('select an observed alternative_pct to test the incremental exposure')
        amount = candidate['amount']
        if candidate is min(cases, key=lambda c: Decimal(c['amount'])):
            result['entry_test'] = small_entry_test(result, terms, cases, at, history=history, account=account, fund_asks=fund_asks)
            lot = result['entry_test'].get('quoted_exit', {}).get('cash_comparison')
    else:
        # Keep the gross unit screen independent of any historical net
        # sensitivity. Neither gives a proposed or tradable amount.
        amount = '100'
        # Only this no-lot branch can use the matched returns from the
        # current frozen account. Share the exact study with the final test.
        reference = _increment_screen(terms, result['weights'], result['currency'], amount, at,
                                      fund_asks, account=account, reference=True)
    comparison = risk_tradeoff(raw['risk_tradeoff'], terms, result['weights'], result['currency'],
                               amount, review.get('basis'), at, fund_asks=fund_asks,
                               reference_screen=reference, cash_comparison=lot)
    comparison['unit_only'] = not cases
    review['risk_tradeoff'] = comparison
    return reference


def _fee_text(study, explanation, prices):
    """Retain the investor's argument. Supply only missing legs of its own signed fee test."""
    sample, unit = study['fee_reference'], study['currency']
    cash = sample['cash']
    compact = re.sub(r'\s+', '', explanation).translate(str.maketrans('＋−－', '+--'))
    # An amount from the monthly decision, a single-leg shock or a past
    # return is not this basket's current same-fee scenario.
    marker = re.search(r'(?<![\d.+-])' + re.escape(cash + unit)
                       + r'(?=[^。！？]{0,12}(?:同费|相同费|同额卖费))', compact)
    scope = ''
    if marker and '历史' in compact[max(marker.start()-4, 0):marker.end()+12]:
        scope = re.split(r'(?<![\d.+-])\d+(?:\.\d+)?(?:USDC|USDT|USD)|每百|费前|其他档|另一档|若改投',
                         compact[marker.end():], maxsplit=1)[0]
    missing = []
    for case, label in (('base', '基础'), ('adverse', '压力')):
        shown = f"{Decimal(sample[case]):+.2f}"
        prefix = r'(?:^|[，。、：]|整组|共同|四腿)' if case == 'adverse' else ''
        if not re.search(prefix + label + r'(?:情景)?(?:净差|差额|较留现)?(?:约|为)?'
                         + re.escape(shown) + r'(?![\d.%％]|[Bb][Pp])', scope):
            missing.append(label + ' ' + shown)
    used = len(missing) < 2
    rate = f"历史买费 {sample['paid_fee']} {unit}，假设卖费相同、汇率不变。试算不占款。"
    if not missing:
        return f"{explanation} 同档净差按{prices}和 {study['period']} 天留现比较。{rate}"
    start = explanation + ' 同档' if used else f'按历史同配比扣款 {cash} {unit}，'
    return (f"{start}以{prices}试算 {study['period']} 天，较留现"
            + '、'.join(missing) + f" {unit}。{rate}")


def risk_text(study, *, explanation=''):
    r = study['comparison']
    amount, currency = study['amount'], study['currency']
    if test := study.get('cash_comparison'):
        other = test['countercase']
        historical = other['net_minus_cash'] if other['case'] == 'MATCHED_CHANGES' else None
        cases = test['scenarios']
        if (explanation and '首档' in explanation and re.search('同价|原价|买价', explanation)
                and not re.search('费前|毛利|单项压力|单腿压力', explanation)
                and dec.displayed_scenario_pair(explanation, test['amount'], test['currency'],
                    cases['BASE']['net_minus_cash'], cases['ADVERSE']['net_minus_cash'], historical=historical)):
            # Keep the complete reason and the opposing case in the required
            # passage. Supply the missing scope, without restating the payoffs.
            label = '、'.join(test.get('unpriced', test['drivers']))
            detail = (f"以上为首档相对留现的 {test['horizon_days']} 天净差，假设 {label} 按买价退出，"
                      "费率和汇率不变。")
            if historical is not None:
                detail += f"历史反例取 {other['from']} 至 {other['to']} 的共同变动。"
            return explanation + ' ' + detail
        return _lot_text(test)
    base, stress = r['base'], r['adverse']
    unit = '每 ' if study.get('unit_only') else '比较首批 '
    prices = '同一常规盘的美元卖一' if study.get('basis') == 'FUND_SESSION_ASK_BEFORE_COSTS' else '冻结参考价'
    if study.get('unit_only') and study.get('fee_reference'):
        result = _fee_text(study, explanation, prices)
    else:
        result = (f"{unit}{amount} {currency}，按{prices}与固定汇率，"
                  f"可估部分费前基础 {Decimal(base['covered_change']):+.2f}、"
                  f"压力 {Decimal(stress['covered_change']):+.2f} {currency}。")
        if (study.get('unit_only') and '费前' in explanation
                and re.search(r'每\s*100\s*' + re.escape(currency), explanation)
                and dec.displayed_scenario_pair(explanation, amount, currency,
                                                base['covered_change'], stress['covered_change'])):
            result = f"{explanation} 按{prices}与固定汇率计算，仅含可估值部分。"
    if history := study.get('reference_stress'):
        start, end = history['asset_period']
        result += f"{history['asset']} 在 {start} 至 {end} 的含分配回报为负，持有依据仍成立。"
    if study['unpriced']:
        result += ('、'.join(study['unpriced']) + ' 合计在压力情景下需回报 '
                   + f"{Decimal(stress['unpriced_break_even_pct']):+.2f}% 才能让整组打平。")
    return result
