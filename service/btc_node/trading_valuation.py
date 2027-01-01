"""Product-specific economic inputs, priced separately from the investor's access to the product."""
from __future__ import annotations

from decimal import Decimal
import re

from .codec import Conflict, millis
from . import trading_decisions as dec

# A gap is an explicit input. Do not infer demand from turnover, collections
# from contracts, or the rights of a token holder from the underlying quote.
EQUITY = ('cash_cost', 'capex', 'cash_runway', 'net_debt', 'diluted_shares',
          'shares_per_token', 'fx_to_quote', 'exit_haircut_pct', 'fcf_multiple')
DRIVERS = {
    'BNB': ('paying_demand', 'holding_demand', 'staking_net', 'circulating', 'burn', 'release'),
    'MINIMAXB': ('paid_conversion', 'collections', 'inference_cost', 'gross_margin', *EQUITY),
    'ZHIPUB': ('api_collections', 'deployment_collections', 'receivable_days', 'gross_margin', *EQUITY),
}
CASES = ('base', 'adverse', 'delayed')


def reference_mark(db, valuation, at):
    """Identify a frozen research price, never an executable order or an accounting mark."""
    from urllib.parse import parse_qs, urlsplit
    from .binance_prices import PUBLIC_FUNDS, fund_url
    from .trading_outcomes import _public_history
    assets, ref = valuation['assets'], valuation.get('reference')
    if len(assets) != 1 or not ref:
        return None
    asset = assets[0]
    try:
        # A labelled raw quote must still match the original ETF field.
        # Do not extract arbitrary numbers from narrative or executable quotes.
        labelled = asset in PUBLIC_FUNDS and re.fullmatch(
            r'"regularMarketPrice"\s*:\s*((?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?)', str(ref['quote']))
        price = dec._decimal(labelled[1] if labelled else ref['quote'], 'research price')
        if price <= 0:
            return None
        url, content, received = _public_history(db, ref['source'], valuation['evidence'], millis(at))
        link = urlsplit(url)
        if labelled and url != fund_url(asset):
            return None
        if asset in PUBLIC_FUNDS and url == fund_url(asset):
            series, = content['chart']['result']
            meta = series['meta']
            marked = int(meta['regularMarketTime']) * 1000
            if (meta['symbol'] != asset or meta['currency'] != 'USD' or meta['instrumentType'] != 'ETF'
                    or marked > received):
                return None
            regular = Decimal(str(meta['regularMarketPrice']))
            if regular != price:
                if labelled:
                    return None
                last = series['indicators']['quote'][0]['close'][-1]
                tick = Decimal(1).scaleb(-meta['priceHint'])
                if last != price or abs(price - regular) > tick / 2:
                    return None
            kind, currency = 'FUND_REGULAR', 'USD'
        elif asset in PUBLIC_FUNDS and link.hostname == 'nbstream.binance.com':
            from .trading_entry import ask
            proof = db.value(ref['source']['digest'].removeprefix('sha256:'))
            terms = {**ref, 'asset': asset, 'currency': 'USD', 'price': ref['quote'], 'quote': proof['content']}
            offer = ask(db, terms, valuation, asset, at, 0)
            if not offer.get('session_verified'):
                return None
            kind, currency, marked = 'FUND_ASK', 'USD', offer['observed_ms']
        elif link.hostname == 'api.binance.com' and link.path == '/api/v3/depth':
            pair, = parse_qs(link.query)['symbol']
            if pair not in (asset + 'USDT', asset + 'USDC') or Decimal(content['asks'][0][0]) != price:
                return None
            meta = db.metadata('trading.public.' + ref['source']['digest'].removeprefix('sha256:'))
            if (meta.get('execution_basis') or (meta.get('direct_book_receipt') or {}).get('url') != url):
                return None
            kind, currency, marked = 'PUBLIC_ASK', pair[len(asset):], millis(meta['observed_at'])
        else:
            return None
    except (Conflict, ValueError, TypeError, ArithmeticError, KeyError, IndexError):
        return None
    return {'price': dec._amount_text(price), 'currency': currency, 'kind': kind, 'observed_ms': marked}


def _historical_comparison(asset, history, snapshot, at):
    """Service-owned measurements. A closing price alone is not a holding argument."""
    from datetime import date
    from .codec import utc
    if asset == 'BTC':
        row = (snapshot or {}).get('holding_inputs', {}).get('BTC', {}).get('realized_cost') or {}
        fields = ('mvrv', 'price_usd', 'implied_realized_price_usd')
        if (row.get('day') and row['day'] < utc(at).date().isoformat() and row.get('source')
                and all(row.get(f) is not None for f in fields)):
            return {'source': row['source'], 'period': row['day'], 'metric': 'realized_cost',
                    'unit': 'USD_PER_BTC', 'value': {f: row[f] for f in fields}}
        return
    if not history.get('source') or not history.get('periods'):
        return
    period = history['periods'][0]
    end = history.get('periods_through') or history.get('last_session')
    if (not end or period.get('to') != end or not period.get('from') or period.get('total_return_pct') is None
            or end > utc(at).date().isoformat()
            or not 90 <= (date.fromisoformat(end) - date.fromisoformat(period['from'])).days <= 97):
        return
    # The adjusted return already includes distributions. The last ex-date
    # gives context, not another cash amount to add to the historical return.
    data = {'total_return_pct': period['total_return_pct']}
    paid = [x for x in history.get('distributions', ()) if period['from'] < x['ex_date'] <= end]
    if paid:
        data['last_distribution'] = max(paid, key=lambda x: x['ex_date'])
    # The same completed, adjusted series can test common basket moves
    # without fetching again or adding distributions a second time.
    return {'source': history.get('periods_source') or history['source'], 'metric': 'adjusted_return', 'unit': 'PERCENT',
            **({'periods': history['periods']} if len(history['periods']) > 1 else {}),
            'period': [period['from'], end], 'value': data}


def bind_fund_history(values, histories, evidence, *, at=None, snapshot=None):
    """Separate the valuation anchor, current-session sensitivity and completed return series."""
    from .binance_prices import PUBLIC_FUNDS
    latest = max((row.get('missing_close') or row.get('last_session') or '' for row in histories.values()), default='')
    refs = list(evidence)
    for value in values.values():
        value.pop('planning_mark', None)
        value.pop('historical_comparison', None)
        if len(value['assets']) != 1:
            continue
        asset = value['assets'][0]
        history = histories.get(asset) or {}
        if at and (asset in PUBLIC_FUNDS or asset == 'BTC'):
            if comparison := _historical_comparison(asset, history, snapshot, at):
                value['historical_comparison'] = comparison
                for pool in (refs, value.setdefault('evidence', [])):
                    if comparison['source'] not in pool:
                        pool.append(comparison['source'])
        if asset not in PUBLIC_FUNDS or not history.get('source'):
            continue
        mark = value.get('reference_mark') or {}
        trade = history.get('session_trade')
        if (at and trade and mark.get('kind') in (None, 'FUND_REGULAR', 'PRIOR_CLOSE')
                and (mark or not value.get('reference'))
                and mark.get('observed_ms', 0) < millis(trade['as_of']) <= millis(trade['received_at'])
                <= millis(at) < millis(trade['valid_until'])
                and (not mark.get('session') or mark['session'] < trade['session'])):
            value['planning_mark'] = {'kind': 'FUND_SESSION_TRADE', 'price': trade['price_usd'], 'currency': 'USD',
                                      'session': trade['session'], 'observed_ms': millis(trade['as_of']),
                                      'received_at': trade['received_at'], 'source': history['source']}
            if history['source'] not in refs:
                refs.append(history['source'])
        if (mark or value.get('reference') or not latest or history.get('last_session') != latest
                or history.get('missing_close')):
            continue
        close = history.get('regular_close') or {}
        price = close.get('price_usd') or history.get('close_usd')
        if price is None or dec._decimal(price, 'historical close') <= 0:
            continue
        mark = {'kind': 'PRIOR_CLOSE', 'price': str(price), 'currency': 'USD', 'session': latest,
                'source': history['source']}
        if close.get('confirmed_source'):
            mark['confirmed_source'] = close['confirmed_source']
        value['reference_mark'] = mark
        for ref in (mark['source'], mark.get('confirmed_source')):
            if ref and ref not in refs:
                refs.append(ref)
    return refs


def _research_ask(snapshot, books, asset):
    """Select only the same run's active, public USDT ask, before account pricing."""
    symbol = asset + 'USDT'
    if asset != 'BNB' and (snapshot.get('bstocks') or {}).get('spot_pairs', {}).get(asset) != symbol:
        return
    expected = (snapshot.get('latest_books') or {}).get('research/spot/' + symbol)
    if not expected or snapshot.get('market_binding'):
        return
    for book in books:
        if (book.get('symbol') != symbol or book.get('currency') not in (None, 'USDT')
                or book.get('source') != expected or not book.get('observed_at')):
            continue
        try:
            mark = book['quote']['asks'][0][0]
            if (isinstance(mark, str) and Decimal(mark).is_finite() and Decimal(mark) > 0
                    and millis(book['observed_at']) <= millis(book['received_at']) < millis(book['valid_until'])):
                return mark, expected, book['observed_at'], 'PUBLIC_ASK'
        except (KeyError, IndexError, TypeError, ArithmeticError, ValueError):
            continue


def requests(snapshot, *, books=(), frozen=None):
    out = {}
    for asset, fields in DRIVERS.items():
        item = snapshot.get('holding_inputs', {}).get(asset, {})
        if asset == 'BNB':
            fact = item.get('BNBUSDT') or {}
            mark, source, observed, basis = fact.get('close'), fact.get('source'), fact.get('day'), 'DAILY_CLOSE'
        else:
            fact = (snapshot.get('bstocks') or {}).get('quotes', {}).get(asset) or {}
            mark, source = fact.get('askPrice'), fact.get('evidence')
            observed, basis = fact.get('observed_at'), 'ASK_BEFORE_COSTS'
        # A close or the opening ticker provides the initial comparison.
        # After an actual book read, use that offer for the entire bridge.
        if ask := _research_ask(snapshot, books, asset):
            mark, source, observed, basis = ask
        entry = {'value': mark, 'unit': 'USDT', 'source': source, 'basis': 'REFERENCE',
                 'quote': str(mark)} if mark is not None and source else None
        if frozen is not None and asset in frozen:
            # Never relabel the opening ticker as the assessment's quote,
            # nor replace it with a private or newer book after freezing.
            entry = frozen[asset].get('entry')
            mark, source = ((entry or {}).get(k) for k in ('value', 'source'))
            observed, basis = frozen[asset].get('entry_observed_at'), 'FROZEN_REFERENCE'
        out[asset] = {'entry': entry, 'drivers': list(fields), 'available': sorted(item), 'currency': 'USDT',
                      **({'listed_comparison': item['listed_minute']} if item.get('listed_minute') else {}),
                      **({'gas_sample': item['gas_sample']} if item.get('gas_sample') else {}),
                      **{k: item[k] for k in ('supply_tests', 'pool_window', 'pool_gap', 'circulation_gap') if k in item},
                      'price': mark, 'observed': observed, 'source': source, 'basis': basis,
                      'fee_exclusive_break_even': mark,
                      'unit': 'USDT', 'per_unit': asset,
                      'bridge': ('Non-overlapping persistent paying and holding balances in USDT, divided by '
                                 'circulating BNB after release and burns. Staking change tests persistence only.'
                                 if asset == 'BNB' else
                                 'Annual collections less cash costs and capital spending, valued at an evidenced '
                                 'FCF multiple, less net debt, per diluted share. Convert rights, FX and exit discount.')}
    return out


def product_observations(snapshot):
    """Standalone public measurements. Neither balances nor the investor's product use enter here."""
    from datetime import timedelta
    from .codec import utc
    from .network_activity import network_trends
    cutoff = snapshot.get('market_cutoff') or snapshot.get('public_cutoff')
    if not cutoff:
        return {}
    day = str(utc(cutoff).date() - timedelta(days=1))
    result = {}
    for name in ('BFUSD', 'TRX'):
        src = (snapshot.get('holding_inputs') or {}).get(name) or {}
        item = src.get(name + 'USDT') or {}
        if (item.get('day') != day or not item.get('source') or not item.get('close')
                or item.get('missing_complete_through') or len(item.get('close_range_90d') or []) != 2):
            continue
        price = Decimal(item['close'])
        low, high = map(Decimal, item['close_range_90d'])
        if not all(n.is_finite() for n in (price, low, high)) or not 0 < low <= price <= high:
            continue

        def move(level):
            return dec._amount_text((100 * (level / price - 1)).quantize(Decimal('0.0001')))

        observed = {'day': day, 'close_usdt': item['close'], 'min_max_90d': item['close_range_90d'],
                    'return_to_low_high_pct': [move(low), move(high)],
                    'reference': {'source': item['source'], 'quote': item['close']},
                    'observation': {'source': item['source'], 'quote': item['close_range_90d'][0]}}
        if name == 'BFUSD':
            if item.get('below_par_days') is None:
                continue
            observed.update(below_par_days=item['below_par_days'], return_to_par_pct=move(Decimal(1)))
        else:
            supply = src.get('net_issuance') or {}
            if supply.get('day') == day and supply.get('source') and supply.get('circulating'):
                trend = network_trends(supply, src.get('network_activity') or {})
                if trend:
                    observed.update(network=trend, circulating=supply['circulating'],
                                    observation={'source': supply['source'], 'quote': str(supply['circulating'])})
        result[name] = observed
    return result



def check_prices(snapshot, valuations, *, books=()):
    # Prices absent from the original snapshot never become zeros. A stale
    # public reference cannot displace an available observation for the asset.
    current = requests(snapshot, books=books)
    for product in product_observations(snapshot):
        view = valuations.get(product) or {}
        if (not isinstance(view, dict) or view.get('assets', [product]) != [product]
                or not view.get('reference') or not view.get('holding_case') or not view.get('price_implication')):
            raise Conflict('review valuations.' + product + ' independently using work.valuation_review.products. '
                           'Supply assessment, basis, price_implication, holding_case and holding_estimate '
                           'or holding_value_gap. Current price and observation can be bound by work')
    for name, valuation in valuations.items():
        if not isinstance(valuation, dict):
            raise ValueError('valuation must be an object')
        for asset in set(valuation.get('assets', [name])) & current.keys():
            actual = current[asset]['entry']
            entry = (valuation.get('value_drivers') or {}).get('entry')
            if actual and (not entry or entry.get('basis') != 'REFERENCE' or (
                    entry.get('source') != actual['source'] or entry.get('unit') != actual['unit']
                    or dec._decimal(entry.get('value'), 'same observation') != Decimal(str(actual['value'])))):
                raise Conflict('compare current trading.public.driver_requests.' + asset + '.entry, before investor-specific costs')
            if current[asset]['basis'] == 'PUBLIC_ASK':
                ref = valuation.get('reference') or {}
                # BNB can have an additional separate USDC quote. That
                # amount cannot be used as the input of the USDT comparison.
                other = (snapshot.get('latest_books') or {}).get('research/spot/BNBUSDC')
                if asset == 'BNB' and other and ref.get('source') == other:
                    continue
                if ref.get('source') != actual['source'] or ref.get('quote') != actual['quote']:
                    raise Conflict(asset + ' 现价与经营反推须引用同一本轮公开卖一。按 driver_requests.' +
                                   asset + '.entry 的 quote、source 和当次测算重核，不沿用开场价')


def _numbers(values):
    return {k: dec._decimal(v, k, signed=k in ('net_debt','staking_net','gross_margin')) for k,v in values.items()}


def ranges(estimate, drivers):
    # The service, not the caller, computes the value from scenario inputs.
    # Reject a supplied duplicate that disagrees with the calculated result.
    asset = estimate.get('asset')
    if asset not in DRIVERS or not isinstance(drivers, dict) or not drivers.get('cases'):
        return estimate
    intervals = dict(estimate.get('ranges', {}))
    for label in CASES:
        raw = drivers['cases'].get(label)
        if not isinstance(raw, dict):
            raise ValueError('supply all three economic scenarios')
        result = {}
        for side in ('low', 'high'):
            values = raw.get(side)
            if not isinstance(values, dict) or set(values) != set(DRIVERS[asset]):
                raise ValueError('each scenario endpoint requires every operating assumption')
            supported = _required(asset, _numbers(values), Decimal(0))['supported_value']
            if label in intervals and dec._decimal(intervals[label].get(side), 'endpoint') != supported:
                raise Conflict('supplied range disagrees with the economic inputs')
            result[side] = dec._amount_text(supported)
        intervals[label] = result
    return {**estimate, 'ranges': intervals}


def _compare(low, high, target, rate):
    if rate is None:
        return 'UNRESOLVED'
    if high < target:
        return 'BELOW_THRESHOLD'
    if low < target:
        return 'STRADDLES_THRESHOLD'
    return 'ABOVE_THRESHOLD' if rate else 'COVERS_COST_ONLY'


def _supply_test(facts, price, currency):
    """Current supply is a sensitivity. It already includes historical burns."""
    observation = facts.get('circulating') or {}
    if observation.get('unit') != 'BNB':
        return None
    supply = Decimal(observation['value'])
    if supply <= 0:
        raise ValueError('circulating supply must be positive')
    return {'required_balances': dec._amount_text(price * supply), 'currency': currency,
            'per_additional_bnb': dec._amount_text(price)}


def funding_hurdle(asset, drivers, price, currency, *, at=None):
    if asset not in ('MINIMAXB', 'ZHIPUB') or currency != 'USDT':
        return
    try:
        return _cash_hurdle(asset, drivers, price, at)
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
        # Incomplete historical inputs cannot establish a reverse hurdle.
        # The original observations and sale comparison remain usable.
        return


def _cash_hurdle(asset, drivers, price, at):
    """Reverse a quote into the value needed beyond a static cash sensitivity.

    No terminal multiple, current conversion right, exit haircut, or future
    receipt is inferred. The amounts use one reported six-month period.
    """
    unit = {'MINIMAXB': 'USD_THOUSANDS', 'ZHIPUB': 'RMB_THOUSANDS'}.get(asset)
    if not price.is_finite() or price <= 0:
        return
    op = drivers.get('operating_test') or {}
    statement = op.get('statement') or {}
    post = op.get('post_period') or {}
    translation = post.get('translation') or {}
    fx = translation.get('token_fx') or {}
    ratio = (drivers.get('facts') or {}).get('shares_per_token') or {}
    if (ratio.get('basis') != 'HISTORICAL_CONVERSION_UNIT' or ratio.get('unit') != 'LISTED_SHARE_PER_TOKEN'
            or not ratio.get('source') or op.get('unit') != unit
            or statement.get('basis') != 'HKEX_INTERIM_RECONCILED'
            or post.get('basis') != 'AFTER_PLACEMENT_STATIC_SENSITIVITY'
            or not op.get('period_end') or not fx.get('minute_end') or not translation.get('minute_end')):
        return
    from .economic_inputs import capital_stress, financing_stress
    basis = 'ISSUED_CLASS_A_AND_B' if asset == 'MINIMAXB' else 'APPROX_JUNE_CAPITAL_OVER_PAR_PLUS_PLACING'
    if (post.get('share_basis') != basis or post != financing_stress(statement, statement['financing'], translation)
            or any(not v.get('source') or not v.get('known_at') or (at and millis(v['known_at']) > millis(at))
                   for v in (op, statement, translation, fx, ratio))
            or millis(fx['minute_end']) > millis(fx['known_at'])
            or not millis(fx['minute_end']) <= millis(translation['minute_end']) <= millis(translation['known_at'])):
        return
    factor = Decimal(ratio['value'])
    sales = Decimal(statement['revenue'])
    cash = Decimal(statement['cash_less_bank_debt_and_leases'])
    flow = op.get('cash_flow') or {}
    if flow:
        if (asset != 'ZHIPUB' or flow.get('basis') != 'INTERIM_CASH_STATEMENT'
                or not flow.get('source') or not flow.get('known_at') or (at and millis(flow['known_at']) > millis(at))
                or not 0 <= flow['restricted_cash'] <= statement['cash']
                or flow['cash_equivalents'] + flow['restricted_cash'] != statement['cash']
                or flow['after_debt_and_leases'] != cash - flow['restricted_cash']):
            return
        cash = Decimal(flow['after_debt_and_leases'])
    shares = Decimal(post['post_shares'])
    usd = list(map(Decimal, fx['usd_per_usdt']))
    hkd = list(map(Decimal, fx['hkd_per_usd']))
    if (len(usd) != 2 or len(hkd) != 2 or not all(n.is_finite() for n in (cash, sales, factor, shares, *usd, *hkd))
            or min(factor, sales, shares, *usd, *hkd) <= 0
            or usd[0] > usd[1] or hkd[0] > hkd[1]):
        return
    # Price each share count with its corresponding cash path. The RMB
    # rate is an issuer illustration, not a live exchange rate. A known
    # discrepancy must not silently restore an older issued-share count.
    revised = op.get('capital_update')
    if revised:
        if revised != capital_stress(asset, op, at):
            return
        counts = {'reserve_principal': revised['issued'], 'initial_full_conversion': revised['if_converted']}
        proceeds_key = 'incremental_net_hkd' if asset == 'MINIMAXB' else 'july_and_september_net_thousand_rmb'
        paths = {k: (Decimal(n), Decimal(revised[k][proceeds_key])) for k, n in counts.items()}
        if asset == 'ZHIPUB':
            if not flow:
                return
            rmb = Decimal(revised['september_report_ratio_rmb_per_hkd'])
    elif op.get('capital_filings') or op.get('capital_gaps'):
        return
    elif asset == 'MINIMAXB':
        paths = {k: (shares + Decimal(post[k]['additional_shares']), Decimal(post[k]['incremental_net_hkd']))
                 for k in ('reserve_principal', 'initial_full_conversion')}
    else:
        rmb = Decimal(post['reported_rmb_per_hkd'])
        paths = {'placement': (shares, Decimal(post['placement_net_hkd']))}
    show = dec._amount_text
    cases = {}
    for key, (count, proceeds) in paths.items():
        gap = []
        for u in usd:
            for h in hkd:
                equity = price * u * count / (1000 * factor)
                if asset == 'MINIMAXB':
                    residual = equity - cash - proceeds / (1000 * h)
                else:
                    residual = equity * h * rmb - cash - (proceeds if revised else proceeds * rmb / 1000)
                gap.append(residual)
        cases[key] = {'above_cash_thousands': [show(min(gap)), show(max(gap))],
                      'over_half_year_sales': [show(min(gap) / sales), show(max(gap) / sales)]}
    return {'basis': 'HISTORICAL_UNIT_STATIC_CASH', 'price_usdt': show(price),
            'shares_per_token': show(factor), 'share_basis': revised['basis'] if revised else post['share_basis'],
            **({'shares_as_of': revised['as_of']} if revised else {}),
            'unit': unit, 'sales': show(sales), 'period_end': op['period_end'],
            **({'excluded_restricted_cash': flow['restricted_cash']} if flow else {}),
            'fx_minute_end': fx['minute_end'], 'cases': cases}


def _offer_test(asset, drivers, levels, rate, target):
    """Reprice the operating hurdle at the actual order size. Never infer a fair value."""
    result = {'basis': 'RETURN_UNRESOLVED' if rate is None else 'REQUIRED_RETURN' if rate else 'COST_ONLY'}
    currency = levels['currency']
    if asset == 'BNB':
        test = _supply_test(drivers.get('facts', {}), target, currency)
        if test:
            result['flat_supply_sensitivity'] = test
    if test := funding_hurdle(asset, drivers, target, currency):
        result['funding_hurdle'] = test
    entry = drivers['entry']
    if entry['unit'] == currency:
        # This compares a reference with the actual fill and both fees.
        # Spread and price movement are not interchangeable with commission.
        result['break_even_vs_reference_pct'] = dec._amount_text(
            (Decimal(levels['break_even_after_fees']) / Decimal(entry['value']) - 1) * 100)
    if not drivers.get('cases') or entry['unit'] != currency:
        return result
    thresholds = ('required_sticky_balances',) if asset == 'BNB' else (
        'required_free_cash_flow', 'required_collections')
    hurdle = {}
    for scenario, case in drivers['cases'].items():
        hurdle[scenario] = {}
        for end in ('low', 'high'):
            computed = _required(asset, _numbers(case[end]['assumptions']), target)
            hurdle[scenario][end] = {k: dec._amount_text(computed[k]) for k in thresholds}
    result['required_by_scenario'] = hurdle
    return result


def compare_offer(terms, case):
    """The fee-free public reference can never stand in for the live leg's net cost."""
    from .trading_recovery import terminal_cost
    outcome = {}
    for item in terms.values():
        drivers = item.get('value_drivers') or {}
        if not drivers.get('entry') or 'return_pct' not in drivers:
            continue
        estimate = item.get('holding_estimate') or {}
        asset = estimate.get('asset') or next(iter(item.get('assets', [])), None)
        if asset not in case.get('leg_values', {}) and asset not in case.get('fills', {}):
            continue
        rate = Decimal(drivers['return_pct']) if drivers['return_pct'] is not None else None
        levels = terminal_cost(case, asset, rate)
        outcome[asset] = {**levels, 'comparison': 'UNRESOLVED'}
        if levels.get('gap'):
            continue
        target = Decimal(levels['minimum_terminal_value'] or levels['break_even_after_fees'])
        outcome[asset]['operating_hurdle'] = _offer_test(asset, drivers, levels, rate, target)
        if not drivers.get('cases'):
            continue
        if estimate.get('currency') != levels['currency']:
            outcome[asset]['gap'] = 'TERMINAL_CURRENCY_MISMATCH'
            continue
        ceiling = max(Decimal(c['high']['supported_value']) for c in drivers['cases'].values())
        floor = min(Decimal(c['low']['supported_value']) for c in drivers['cases'].values())
        outcome[asset]['comparison'] = _compare(floor, ceiling, target, rate)
    return outcome


def _required(asset, values, entry):
    """Reverse the supported bridge, without manufacturing a valuation from the price."""
    if asset == 'BNB':
        supply = values['circulating'] + values['release'] - values['burn']
        if supply <= 0:
            raise ValueError('effective circulating supply must be positive')
        return {'effective_supply': supply, 'required_sticky_balances': entry * supply,
                'supported_value': (values['paying_demand'] + values['holding_demand']) / supply}
    shares = values['diluted_shares']
    factor = (values['shares_per_token'] * values['fx_to_quote']
              * (1 - values['exit_haircut_pct'] / 100))
    multiple = values['fcf_multiple']
    if min(shares, factor, multiple) <= 0:
        raise ValueError('require positive diluted shares, product conversion and supported FCF multiple')
    receipts = (values['collections'] if asset == 'MINIMAXB' else
                values['api_collections'] + values['deployment_collections'])
    # Inference cost is already inside cash costs. Collections already
    # reflect actual settlement and working capital. Never subtract either twice.
    expenses = values['cash_cost'] + values['capex']
    if values.get('inference_cost', 0) > values['cash_cost']:
        raise ValueError('cash costs must include the full inference expense')
    required = (entry / factor * shares + values['net_debt']) / multiple
    equity = (receipts - expenses) * multiple - values['net_debt']
    return {'required_free_cash_flow': required, 'required_collections': required + expenses,
            'supported_value': max(Decimal(0), equity) / shares * factor}


def _read(db, term, sources, at):
    source = term.get('source')
    if not isinstance(source, dict) or source not in sources or source.get('type') not in ('BLOB', 'OBSERVATION'):
        raise Conflict('driver needs an original observation of this product')
    quote = dec._text(term.get('quote'), 'original operating fact')
    timing = dec._quoted_observation(db, source, quote, valuation=True, with_time=True,
                                     numeric=term.get('value') is not None)
    if timing and max(timing.values()) > millis(at):
        raise Conflict('the observation was unavailable at the assessment cutoff')
    if source.get('type') == 'BLOB':
        meta = db.metadata('trading.public.' + source['digest'].removeprefix('sha256:'))
        if not meta or millis(meta['known_at']) > millis(at):
            raise Conflict('driver source was unavailable at the market cutoff')
    if term.get('value') is not None:
        value = dec._decimal(term['value'], 'actual economic observation', signed=True)
        if value not in [Decimal(n.replace(',', '')) for n in re.findall(r'(?<![\d.-])-?\d+(?:,\d{3})*(?:\.\d+)?(?!\d|[.,]\d)', quote)]:
            raise Conflict('numeric operating input differs from its original citation')
        dec._text(term.get('unit'), 'original measurement unit')


def _fund_distribution(db, asset, observation, history, snapshot, at):
    """Bind an elected cash observation to the dated event in the same adjusted series."""
    from .binance_prices import fund_url, fund_observations
    from .codec import utc
    source = history.get('periods_source') or history.get('source')
    if (not source or source.get('type') != 'BLOB' or observation.get('source') != source
            or not history.get('distributions')):
        raise Conflict('use a verified distribution from this fund and series')
    digest = source['digest'].removeprefix('sha256:')
    meta = db.metadata('trading.public.' + digest) or {}
    if meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL' or meta.get('digest') != digest:
        raise Conflict('use the registered public series for this fund')
    proof = db.value(digest)
    if (proof.get('url') != fund_url(asset) or not proof.get('known_at')
            or any(meta.get(k) != proof.get(k) for k in ('known_at','observed_at'))
            or proof.get('observed_at') != proof['known_at'] or millis(proof['known_at']) > millis(at)):
        raise Conflict('the fund or time of the original payment record differs')
    original = fund_observations(asset, {**proof, 'retrieved_at':proof['known_at']}, snapshot['public_cutoff'])
    through = history.get('periods_through') or history.get('last_session')
    events = original.get('distributions') or []
    if (not through or through > utc(at).date().isoformat() or not events
            or through != (original.get('periods_through') or original.get('last_session'))
            or events != history['distributions']):
        raise Conflict('reconcile the distribution and the last completed day of the adjusted series')
    latest = events[-1]
    if (latest['ex_date'] > through or any(r['ex_date'] >= latest['ex_date'] for r in events[:-1])
            or Decimal(str(latest['amount_usd_per_share'])) <= 0):
        raise Conflict('use one verified ex-date and a positive cash amount per share')
    selected = {'source': source, 'metric': 'amount_usd_per_share', 'ex_date': latest['ex_date'],
                'value': dec._amount_text(Decimal(str(latest['amount_usd_per_share'])))}
    calculated = {**selected, 'unit': 'USD_PER_SHARE'}
    if observation not in (selected, calculated):
        raise Conflict('use h.inputs(v).distributions for the same ex-date and amount per share')
    return calculated


def fund_price_issue(db, asset, observation, history):
    """A literal labelled price is still a price. Restrict the check to the actual price series."""
    if not history or not isinstance(observation, dict) or set(observation) != {'source', 'quote'}:
        return
    source = observation['source']
    if not isinstance(source, dict) or source.get('type') != 'BLOB':
        return
    raw = str(observation['quote']).strip()
    labelled = re.search(r'"(?:regularMarketPrice|regularMarketPreviousClose|chartPreviousClose|previousClose|close|adjclose)"\s*:', raw)
    scalar = re.fullmatch(r'[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?(?:[Ee][+-]?\d+)?%?', raw)
    if not labelled and not scalar:
        return
    entry = history.get('source')
    periods = history.get('periods_source') or entry

    def same(row):
        return bool(row and (source == row or (isinstance(source.get('digest'), str) and
                    source['digest'].removeprefix('sha256:') == row.get('digest','').removeprefix('sha256:'))))

    number = Decimal(raw.rstrip('%').replace(',', '')) if scalar else None
    closes = (history.get('close_usd'), (history.get('regular_close') or {}).get('price_usd'))
    is_close = labelled or any(p is not None and number == Decimal(str(p)) for p in closes)
    current = same(entry) or same(periods)
    if not current and re.fullmatch(r'(?:sha256:)?[a-f0-9]{64}', str(source.get('digest'))):
        # A previous series may be cited after the close has changed. Compare
        # against that receipt, not an unrelated issuer or today's close.
        from .binance_prices import fund_url
        import json
        digest = source['digest'].removeprefix('sha256:')
        meta = db.metadata('trading.public.' + digest) or {}
        if meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL' or meta.get('digest') != digest:
            return
        original = db.value(digest)
        if original.get('url') != fund_url(asset):
            return
        try:
            series, = json.loads(original['content'], parse_float=Decimal)['chart']['result']
            if series['meta']['symbol'] != asset:
                return
            marks = (series['meta']['regularMarketPrice'], series['indicators']['quote'][0]['close'][-1])
            is_close = labelled or number in marks
            current = True
        except (ValueError, KeyError, IndexError, TypeError):
            return
    if current and is_close:
        if asset == 'GLD':
            return ('基金收盘仅用于比价。核黄金持有依据时从 h.inputs(v).realYields 选实际利率原件，'
                    '核经济日、取得时间与需求。没有原件时补取 DFII10 或独立事实，不引用收盘。')
        return ('基金收盘仅用于比价。持有依据用发行人事实或实际除息。核实有分派才用 h.inputs(v).distributions.'
                + asset)
    period = (history.get('periods') or [{}])[0]
    if (same(periods) and period.get('total_return_pct') is not None and number is not None
            and number == Decimal(str(period['total_return_pct']))):
        return ('复权回报已按同窗核算为 historical_comparison，不是原文逐字引用。'
                '请引独立持有事实。黄金可核 FRED 原件的 real_yield')


def holding_measurement(db, assets, observation, snapshot, raw_drivers, at):
    """Recognize only exact, current calculated observations. Quotes remain literal elsewhere."""
    if len(assets) != 1 or not snapshot:
        return
    asset = assets[0]
    if observation.get('metric') == 'DFII10':
        if asset not in ('GLD', 'XAUT'):
            raise Conflict('以实际利率核黄金的持有机会成本，其他标的另核投资依据')
        from .trading_macro import checked_real_yield
        return checked_real_yield(db, observation, at)
    history = (snapshot.get('fund_histories') or {}).get(asset)
    if observation.get('metric') == 'amount_usd_per_share':
        return _fund_distribution(db, asset, observation, history or {}, snapshot, at)
    if issue := fund_price_issue(db, asset, observation, history):
        raise Conflict(issue)
    if asset == 'BTC':
        series, metric, currency = 'realized_cost', 'implied_realized_price_usd', 'USD_PER_BTC'
    elif asset == 'BNB':
        series, metric, currency = 'gas_sample', 'fees_bnb', 'BNB'
    else:
        return
    row = snapshot.get('holding_inputs', {}).get(asset, {}).get(series) or {}
    source = row.get('source')
    if (not source or source != observation.get('source') or source.get('type') != 'BLOB'
            or not row.get(metric) or not snapshot.get('public_cutoff')):
        return
    # A complete, unrounded legacy value may be normalized. Never rescue
    # arbitrary fragments, prose, different dates or a price reference.
    direct = set(observation) == {'source', 'quote'} and observation['quote'] == row[metric]
    if not direct and observation.get('metric') != metric:
        return
    if asset == 'BTC':
        from . import binance_prices
        doc = db.value(source['digest'].removeprefix('sha256:'))
        if (doc.get('source') != 'BTC realized_cost' or not millis(doc['observed_at']) <= millis(doc['known_at']) <= millis(at)):
            raise Conflict('check the original BTC cost observation and its clock')
        values = binance_prices.holding_observations(
            binance_prices.holding_sources({})['BTC'], {**doc, 'retrieved_at': doc['known_at']},
            snapshot['public_cutoff'])
        if any(row.get(k) != values[k] for k in ('day', 'price_usd', 'mvrv', metric)):
            raise Conflict('reconcile the USD price, MVRV and implied cost of the same closed UTC date')
        components = {k: values[k] for k in ('day', 'price_usd', 'mvrv')}
    else:
        # assess() below independently replays the receipt gas, gas price and
        # block totals against the finalized height and both bound sources.
        if not isinstance(raw_drivers, dict) or row != raw_drivers.get('gas_sample') or not row.get('finality'):
            raise Conflict('use the current finalized block and all gas receipts')
        components = {k: row[k] for k in ('block', 'block_hash', 'chain_as_of', 'gas_used', 'transactions',
                                           'paying_transactions', 'finality')}
    calculated = {'source': source, 'metric': metric, 'value': row[metric],
                  'unit': currency, 'inputs': components}
    if (not direct and observation != calculated
            and observation != {'source': source, 'metric': metric}
            and observation != {'source': source, 'metric': metric, 'value': row[metric]}):
        raise Conflict('use the exact observed metric, value and scope from this public snapshot')
    return calculated


def assess(db, asset, raw, sources, valuation, at):
    if not isinstance(raw, dict):
        raise ValueError('supply independent value_drivers for ' + asset)
    facts = raw.get('facts')
    gaps = raw.get('gaps')
    required = set(DRIVERS[asset])
    if (not isinstance(facts, dict) or not isinstance(gaps, dict) or facts.keys() & gaps.keys()
            or facts.keys() | gaps.keys() != required):
        raise ValueError('cover each ' + asset + ' driver once in value_drivers.facts or gaps: ' + ','.join(DRIVERS[asset]))
    for key, term in facts.items():
        if not isinstance(term, dict):
            raise ValueError('each operating fact requires source and quote')
        if key == 'staking_net' and term.get('basis') == 'FINALIZED_POOL_DELTA_INCLUDING_REWARDS':
            from .economic_inputs import stake_change
            left, right = term['prior'], term['source']
            if left not in sources or right not in sources:
                raise Conflict('the staking delta requires both finalized BNB observations')
            start, end = [db.value(ref['digest'].removeprefix('sha256:')) for ref in (left, right)]
            if (term != stake_change(end, start, right, left)
                    or max(millis(x['known_at']) for x in (start, end)) > millis(at)):
                raise Conflict('use the actual change of the two comparable pools known by this cutoff')
        else:
            _read(db, term, sources, at)
    for term in gaps.values():
        dec._text(term, 'what observation could close the economic gap')
    output = {'facts': facts, 'gaps': gaps, 'test': dec._text(raw.get('test'), 'independent countercase or threshold test')}
    if test := raw.get('operating_test'):
        from .economic_inputs import operating_sources
        for report in operating_sources(test):
            if report['source'] not in sources or millis(report['known_at']) > millis(at):
                raise Conflict('the operating comparison needs its exact available original')
        output['operating_test'] = test
    if tests := raw.get('supply_tests'):
        from .network_activity import check_supply
        if asset != 'BNB':
            raise Conflict('BNB supply observations are product-specific')
        output['supply_tests'] = check_supply(db, tests, sources, at)
    if sample := raw.get('gas_sample'):
        from .economic_inputs import _stake
        from .network_activity import gas_sample
        if asset != 'BNB' or sample.get('source') not in sources or sample.get('finality') not in sources:
            raise Conflict('bind BSC execution receipts and the finalized staking block together')
        doc, stake = (db.value(sample[k]['digest'].removeprefix('sha256:')) for k in ('source', 'finality'))
        point = _stake(stake)
        original = gas_sample({**doc, 'retrieved_at': doc['known_at']}, doc['observed_at'])
        if (doc.get('source') != 'BNB gas_sample' or max(millis(x['known_at']) for x in (stake, doc)) > millis(at)
                or millis(original['chain_as_of']) != millis(doc['observed_at'])
                or any(point[k] != original[k] for k in ('block', 'block_hash', 'chain_as_of'))
                or any(v != sample.get(k) for k, v in original.items() if k != 'after_market_cutoff')):
            raise Conflict('fee sample differs from the original finalized BSC block')
        output['gas_sample'] = sample
    if pair := raw.get('listed_comparison'):
        if (pair.get('basis') != 'TRADED_MINUTE_BEFORE_COSTS' or millis(pair['until']) > millis(at)
                or len(pair['sources']) != 4 or any(ref not in sources for ref in
                                                   [*pair['sources'], pair['session_source']])):
            raise Conflict('bind the minute, both products, both currency ranges and the actual session')
        output['listed_comparison'] = pair
    if raw.get('limitations'):
        output['limitations'] = {k: dec._text(v, 'limitation of the available measurement')
                                 for k, v in raw['limitations'].items() if k in facts}
    price = raw.get('entry')
    if price is None:
        output['price_gap'] = dec._text(raw.get('price_gap'), 'why a comparable price is unavailable')
        if not valuation.get('holding_value_gap'):
            raise Conflict('identify the missing executable price and decision threshold')
        if valuation.get('holding_estimate') or raw.get('cases'):
            raise Conflict('bind the reference unit before using the price bridge')
        return output
    if not isinstance(price, dict) or price.get('basis') != 'REFERENCE':
        raise ValueError('use the public reference before comparing executable private offers')
    _read(db, price, sources, at)
    if price['source'].get('type') == 'BLOB':
        meta = db.metadata('trading.public.' + price['source']['digest'].removeprefix('sha256:'))
        if meta and meta.get('direct_book_receipt') and meta.get('observed_at'):
            output['entry_observed_at'] = meta['observed_at']
    mark = dec._decimal(price.get('value'), 'observed price')
    # An explicitly unpriced risk premium still permits a break-even test.
    # Omission is ambiguous and must not silently select that assumption.
    if 'return_pct' not in raw:
        raise ValueError('state return_pct as an evidenced percentage, 0 for cost parity or null with a reason')
    rate = None if raw['return_pct'] is None else dec._decimal(raw['return_pct'], 'return required to change the decision')
    if mark <= 0 or price.get('unit') not in ('USDT', 'USDC', 'USD'):
        raise ValueError('price must be positive and tied to one actual pricing currency')
    target = mark if rate is None else mark * (1 + rate / 100)
    if rate is None:
        output.update(return_status='RETURN_UNRESOLVED', comparison='UNRESOLVED')
    output.update(entry=price, return_pct=dec._amount_text(rate) if rate is not None else None,
                  return_basis=dec._text(raw.get('return_basis'), 'economic compensation for risk and waiting'),
                  fee_exclusive_break_even=dec._amount_text(mark),
                  minimum_terminal_value=dec._amount_text(target) if rate else None)
    if target <= 0:
        raise ValueError('the minimum terminal value must be positive')
    if asset == 'BNB' and (test := _supply_test(facts, target, price['unit'])):
        output['flat_supply_sensitivity'] = test
    if test := funding_hurdle(asset, output, target, price['unit'], at=at):
        output['funding_hurdle'] = test
    cases = raw.get('cases', {})
    if gaps:
        if not valuation.get('holding_value_gap'):
            raise Conflict('state the decision-changing economic gap for ' + asset)
        if cases or valuation.get('holding_estimate'):
            raise Conflict('incomplete drivers cannot support a point estimate')
        # Dated facts are not forward flows. Apply changes to supply only
        # in independently supported scenarios with an explicit horizon.
        return output
    if not isinstance(cases, dict) or set(cases) != set(CASES):
        raise ValueError('give base, adverse and delayed ranges on the same economic horizon')
    estimate = valuation.get('holding_estimate') or {}
    if (estimate.get('asset') != asset or estimate.get('currency') != price.get('unit')
            or not (estimate.get('checkpoint') or estimate.get('horizon_days'))):
        raise Conflict('use the same product, horizon and quote currency for economic and execution comparisons')
    output['cases'] = {}
    for case, inputs in cases.items():
        basis = dec._text(inputs.get('basis'), 'economic basis for ' + case)
        endpoints = {}
        for endpoint in ('low', 'high'):
            values = inputs.get(endpoint)
            if not isinstance(values, dict) or set(values) != required:
                raise ValueError('bind the complete scenario, including cash, supply and dilution assumptions')
            numbers = _numbers(values)
            result = _required(asset, numbers, target)
            bound = estimate.get('ranges', {}).get(case, {}).get(endpoint)
            if bound is None or Decimal(bound) != result['supported_value']:
                raise Conflict('use the calculated product value in the corresponding holding range')
            endpoints[endpoint] = {'assumptions': values,
                                   **{k: dec._amount_text(v) for k,v in result.items()}}
        if Decimal(endpoints['low']['supported_value']) > Decimal(endpoints['high']['supported_value']):
            raise Conflict('the low scenario cannot imply a higher unit value')
        output['cases'][case] = {'basis': basis, **endpoints}
    high = max(Decimal(v['high']['supported_value']) for v in output['cases'].values())
    low = min(Decimal(v['low']['supported_value']) for v in output['cases'].values())
    output['comparison'] = _compare(low, high, target, rate)
    return output
