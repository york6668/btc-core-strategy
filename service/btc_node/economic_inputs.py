"""Resolve observed drivers from bound public originals, separate from forward estimates."""
from __future__ import annotations

import calendar
from datetime import datetime, timezone
from decimal import Decimal
import json
import re
from urllib.parse import urlsplit

from .codec import Conflict, millis, stamp, encode, fingerprint
from . import binance_prices, hkex_statements

# Only parse supported, attributed issuer extracts. The accounting period is
# part of the datum. A disclosure's retrieval date cannot advance its period.
ISSUERS = {'MINIMAXB': ('MiniMax', 'USD'), 'ZHIPUB': ('Z.AI', 'RMB')}
MONTHS = {name: n for n, name in enumerate(calendar.month_name) if name}


def _issuer(asset, ref, document):
    if (document.get('source') != 'Official issuer disclosure'
            or urlsplit(document.get('url', '')).hostname != 'www1.hkexnews.hk'):
        return None
    body = document.get('content', '')
    name, unit = ISSUERS[asset]
    header = re.match(re.escape(name) + r' ([A-Z][a-z]+)-([A-Z][a-z]+) (\d{4}) \(' + unit + r' thousands\): ', body)
    if not header or any(m not in MONTHS for m in header.group(1, 2)):
        return None
    first, last = map(MONTHS.get, header.group(1, 2))
    year = int(header[3])
    if not 1900 <= year <= 9999 or first > last:
        return None
    end = datetime(year, last, calendar.monthrange(year, last)[1], tzinfo=timezone.utc)
    if millis(end) > millis(document['observed_at']):
        return None
    fields = {
        'gross_margin': (r'\bgross margin (-?\d+(?:\.\d+)?)%', 'PERCENT'),
        'capex': (r'\bPPE purchases (\d{1,3}(?:,\d{3})*|\d+)(?![\d,]|\.\d)', unit + '_THOUSANDS'),
    }
    found = {}
    for field, (pattern, currency) in fields.items():
        matches = list(re.finditer(pattern, body, re.IGNORECASE))
        if len(matches) != 1:
            continue
        match, = matches
        found[field] = {'source': ref, 'quote': match[0], 'value': match[1].replace(',', ''), 'unit': currency,
                        'period_start': f'{year:04d}-{first:02d}-01', 'period_end': end.date().isoformat(),
                        'basis': 'HISTORICAL_PPE_PURCHASES' if field == 'capex' else 'REPORTED_GROSS_MARGIN',
                        'known_at': document['known_at']}
    return found


def _original(db, run, snapshot, ref):
    from .trading import source_available
    if not isinstance(ref, dict) or ref.get('type') != 'BLOB' or 'sample' in ref:
        return None
    digest = ref['digest'].removeprefix('sha256:')
    meta = db.metadata('trading.public.' + digest)
    if (not meta or meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL' or meta.get('direct_book_receipt')
            or not source_available(db, run, digest, meta, snapshot=snapshot)):
        return None
    length = db.one('SELECT byte_length FROM blobs WHERE digest=%s', (digest,))
    if not length or length['byte_length'] > 1024 * 1024:
        return None
    row = db.value(digest)
    if (not isinstance(row, dict) or row.get('known_at') != meta.get('known_at')
            or row.get('observed_at') != meta.get('observed_at')
            or not row.get('observed_at') or millis(row['observed_at']) > millis(row['known_at'])):
        return None
    return row


def _stake(doc):
    if doc.get('url') != binance_prices.BSC_RPC or doc.get('source') != 'BNB staking':
        raise Conflict('use the original finalized BNB observations')
    row = binance_prices.staking_snapshot({**doc, 'retrieved_at': doc['known_at']}, doc['observed_at'])
    if millis(row['chain_as_of']) != millis(doc['observed_at']):
        raise Conflict('staking balance is not from the referenced block')
    return row


def stake_change(current, before, source, prior):
    now, then = _stake(current), _stake(before)
    if (millis(then['chain_as_of']) >= millis(now['chain_as_of']) or
            int(then['block'], 16) >= int(now['block'], 16) or then['metric'] != now['metric']):
        raise Conflict('require two ordered, comparable finalized staking receipts')
    change = Decimal(now['balance_bnb']) - Decimal(then['balance_bnb'])
    return {'source': source, 'prior': prior, 'quote': now['quote'], 'prior_quote': then['quote'],
            'basis': 'FINALIZED_POOL_DELTA_INCLUDING_REWARDS', 'unit': 'BNB', 'value': format(change, 'f'),
            'period_start': then['chain_as_of'], 'period_end': now['chain_as_of'],
            'known_at': max((current['known_at'], before['known_at']), key=millis)}


def _bnb(db, run, snapshot):
    result = {}
    bnb = snapshot.get('holding_inputs', {}).get('BNB', {})
    market = bnb.get('open_interest') or {}
    source = market.get('source')
    original = _original(db, run, snapshot, source)
    data = market.get('circulating_supply') or {}
    if (original and original.get('source') == 'BNB open_interest' and data.get('unit') == 'BNB'
            and data.get('metric') == 'CMCCirculatingSupply' and data.get('observations')
            and urlsplit(original.get('url', '')).hostname == 'fapi.binance.com'):
        point, value = data['observations'][-1]
        rows = json.loads(original['content'])
        quotes = {r['CMCCirculatingSupply'] for r in rows
                  if r.get('symbol') == 'BNBUSDT' and r.get('timestamp') == point and r.get('CMCCirculatingSupply')}
        if (quotes == {value} and Decimal(value) > 0
                and point <= min(millis(snapshot['public_cutoff']), millis(original['known_at']))):
            result['circulating'] = {'source': source, 'quote': value, 'unit': 'BNB', 'value': value,
                                     'observed_at': stamp(datetime.fromtimestamp(point / 1000, timezone.utc)),
                                     'known_at': original['known_at'], 'basis': 'CMCCirculatingSupply'}
    stake = bnb.get('staking') or {}
    source, prior = stake.get('source'), (stake.get('prior') or {}).get('source')
    if source and prior:
        now, then = _original(db, run, snapshot, source), _original(db, run, snapshot, prior)
        if now and then:
            change = stake_change(now, then, source, prior)
            if Decimal(change['value']) != Decimal(stake['balance_change_bnb']):
                raise Conflict('the projected staking change differs from the finalized pools')
            result['staking_net'] = change
    return result


def _issuer_test(asset, fields, document):
    """A single-period sensitivity, never a forecast of collections or equity value."""
    margin = fields.get('gross_margin')
    if not margin:
        return None
    body = document['content'].split(': ', 1)[-1]
    number = r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?'
    def observed(label, suffix):
        matches = re.findall(label + '(' + number + ')' + suffix, body, re.IGNORECASE)
        if len(matches) == 1:
            return Decimal(matches[0].replace(',', ''))

    revenue = observed(r'(?:^|; )revenue ', r';')
    loss = observed(r'(?:^|; )adjusted net loss ', r';')
    if not revenue or loss is None:
        return None
    return _sensitivity(asset, fields, revenue, loss,
                        observed(r'(?:^|; )net operating cash outflow ', r';'),
                        observed(r'\bversus ', r'% prior year\b'),
                        observed(r'; ', r'% of revenue from Open platform and API\b'))


def _sensitivity(asset, fields, revenue, loss, outflow, earlier, mix):
    from .trading_decisions import _amount_text as amount
    margin = fields['gross_margin']
    gm = Decimal(margin['value'])
    # One lever at a time. Hold all items below gross profit fixed,
    # including tax and adjustments, for the same reporting interval.
    test = {'basis': 'REPORTED_PERIOD_FIXED_OTHER_ITEMS', 'unit': ISSUERS[asset][1] + '_THOUSANDS',
            'period_start': margin['period_start'], 'period_end': margin['period_end'],
            'revenue': amount(revenue), 'adjusted_net_loss': amount(loss), 'gross_margin_pct': amount(gm),
            'balance_margin_at_same_revenue_pct': amount(gm + 100 * loss / revenue),
            'adjusted_improvement_per_margin_point': amount(revenue / 100),
            'uncovered_at_zero_cost_of_sales': amount(max(Decimal(0), loss - revenue * (1 - gm / 100))),
            'extra_revenue_at_same_margin': amount(100 * loss / gm) if gm > 0 else None}
    if asset == 'MINIMAXB':
        purchases = fields.get('capex')
        if outflow is not None and purchases and purchases['source'] == margin['source']:
            # This is the combined cash shortfall of two reported lines.
            # Do not add the adjusted loss or label it full free cash flow.
            gap = outflow + Decimal(purchases['value'])
            test.update(operating_outflow=amount(outflow), equipment_purchases=purchases['value'],
                        improvement_to_cover_operations_and_equipment=amount(gap),
                        cash_improvement_as_pct_of_reported_revenue=amount(gap * 100 / revenue))
    elif asset == 'ZHIPUB':
        if earlier is not None:
            test.update(prior_margin_pct=amount(earlier),
                        adjusted_result_at_prior_margin=amount(revenue * (earlier - gm) / 100 - loss))
        if mix is not None and 0 <= mix <= 100:
            test['platform_and_api_revenue_pct'] = amount(mix)
            # A cash timing sensitivity at the disclosed period's average
            # sales pace. Neither segment collections nor DSO are observed.
            days = (datetime.fromisoformat(margin['period_end']) -
                    datetime.fromisoformat(margin['period_start'])).days + 1
            test['platform_and_api_timing'] = {
                'basis': 'UNIFORM_REPORTED_SALES_PACE', 'days': days,
                'cash_tied_up_per_extra_collection_day': amount(revenue * mix / (100 * days))}
    return test


def _fee_prices(doc, prices, price_ref, test, cutoff):
    """Reprice the *same* BSC USD fees. Not native charges or a second demand observation."""
    from datetime import date, timedelta
    from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN
    sources = binance_prices.holding_sources({})
    if (not prices or prices.get('source') != 'BNB BNBUSDT' or
            prices.get('url') != sources['spot_BNBUSDT']['url'] or
            doc.get('url') != sources['BNB_fees']['url']):
        return None
    end = date.fromisoformat(test['period_end'])
    start = end - timedelta(days=89)
    last = int(datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc).timestamp())
    if (str(start) != test['period_start'] or last * 1000 > min(millis(cutoff),
            millis(doc['observed_at']), millis(prices['observed_at']))):
        return None

    amounts, candles = {}, {}
    for ts, fee in json.loads(doc['content'], parse_float=Decimal)['totalDataChart']:
        if not last - 90 * 86400 <= ts < last:
            continue
        if type(ts) is not int or ts % 86400 or ts in amounts or type(fee) not in (int, Decimal):
            return None
        amounts[ts] = Decimal(fee)
        if not amounts[ts].is_finite() or amounts[ts] < 0:
            return None
    for row in json.loads(prices['content'], parse_float=Decimal):
        ms = row[0]
        if not (last - 90 * 86400) * 1000 <= ms < last * 1000:
            continue
        ts = ms // 1000
        if (type(ms) is not int or ms % 86400000 or ts in candles or row[6] != ms + 86399999
                or type(row[8]) is not int or row[8] <= 0):
            return None
        opened, high, low, close, volume = [Decimal(str(x)) for x in row[1:6]]
        if (not all(x.is_finite() and x > 0 for x in (opened, high, low, close, volume))
                or not low <= min(opened, close) <= max(opened, close) <= high):
            return None
        candles[ts] = high, close, low
    if len(amounts) != 90 or amounts.keys() != candles.keys():
        return None

    def mean(offset, size):
        period = [last - i * 86400 for i in range(offset + 1, offset + 1 + size)]
        return [sum(amounts[t] / candles[t][i] for t in period) / size for i in range(3)]

    def measured(values):
        return {key: format(v.quantize(Decimal('0.000001'), rounding=mode), 'f')
                for key, v, mode in zip(('low', 'close', 'high'), values,
                                        (ROUND_FLOOR, ROUND_HALF_EVEN, ROUND_CEILING))}

    recent = mean(0, 7)
    def comparison(n):
        prior = mean(7, n)
        return {'prior': measured(prior),
                'change_pct': measured([100 * (r / p - 1) for r, p in zip(recent, reversed(prior))])
                if prior[0] > 0 else None}

    return {'basis': 'USD_FEES_AT_DAILY_BNBUSDT_RANGE_USDT_PAR', 'unit': 'BNB_EQUIVALENT_PER_DAY',
            'source': price_ref, 'known_at': max(prices['known_at'], test['known_at'], key=millis),
            'recent_7d': measured(recent),
            'vs_previous_7d': comparison(7), 'vs_previous_83d': comparison(83)}


def operating_sources(test):
    fx = (test.get('post_period') or {}).get('translation') or {}
    return tuple(row for row in (test, test.get('fee_prices'), test.get('statement'), test.get('cash_flow'),
                                  fx, fx.get('token_fx'), *(test.get('capital_filings') or {}).values()) if row)


def _fees_test(db, run, snapshot):
    """Check non-overlapping paid USD fee windows. No coin balances are inferred."""
    from .trading_decisions import _amount_text as amount
    fees = snapshot.get('holding_inputs', {}).get('BNB', {}).get('dailyFees') or {}
    ref = fees.get('source')
    if not fees.get('total_90d_usd') or not fees.get('total_7d_usd') or not snapshot.get('public_cutoff'):
        return
    doc = _original(db, run, snapshot, ref)
    if not doc or doc.get('source') != 'BNB dailyFees':
        return
    spec = binance_prices.holding_sources({})['BNB_fees']
    try:
        observed = binance_prices.holding_observations(
            spec, {**doc, 'retrieved_at': doc['observed_at']}, snapshot['public_cutoff'])
    except binance_prices.ERRORS:
        return
    if {**observed, 'source': ref} != fees:
        return
    recent = Decimal(fees['total_7d_usd'])
    earlier = Decimal(fees['total_90d_usd']) - recent
    test = {'basis': 'BSC_DOLLAR_FEES_ONLY', 'source': ref, 'known_at': doc['known_at'],
            'period_start': fees['first_day'], 'period_end': fees['day'], 'unit': 'USD_PER_DAY',
            'recent_7d': amount(recent / 7), 'preceding_83d': amount(earlier / 83),
            'change_pct': amount(100 * (recent * 83 / (7 * earlier) - 1)) if earlier > 0 else None}

    price_ref = (snapshot['holding_inputs']['BNB'].get('BNBUSDT') or {}).get('source')
    prices = _original(db, run, snapshot, price_ref)
    try:
        sensitivity = _fee_prices(doc, prices, price_ref, test, snapshot['public_cutoff'])
    except binance_prices.ERRORS:
        sensitivity = None
    if sensitivity:
        test['fee_prices'] = sensitivity
    return test


def _matches(terms, parsed):
    """The interim edition and its headline totals must tie out before adding detail."""
    rows = parsed['amounts']
    checks = [('revenue', 'revenue'), ('adjusted_net_loss', 'adjusted_net_loss'),
              ('operating_outflow', 'operating_outflow'), ('equipment_purchases', 'ppe_purchases')]
    return (all(Decimal(terms[key]) == rows.get(column) for key, column in checks if key in terms)
            and abs(Decimal(terms['gross_margin_pct']) - Decimal(rows['gross_margin_pct'])) <= Decimal('.05')
            and terms['period_start'] == parsed['period_start'] and terms['period_end'] == parsed['period_end']
            and terms['unit'] == parsed['unit'])


def _cash_match(test, doc):
    return (doc.get('basis') == 'INTERIM_CASH_STATEMENT'
            and doc.get('asset') == 'ZHIPUB'
            and all(test[k] == doc[k] for k in ('period_start', 'period_end', 'unit'))
            and all(test['statement'][k] == doc['amounts'][k] for k in ('cash', 'revenue', 'gross_profit')))


def _cash_report(test, announcement, editions, requests):
    """Keep the signed cash statement separate from accruals in the preliminary results."""
    from .trading_decisions import _amount_text as num
    found = []
    for ref, row in editions:
        doc = json.loads(row['content'])
        if (doc.get('basis') == 'INTERIM_CASH_STATEMENT' and doc.get('period_end') == test['period_end']):
            if (row.get('url') != hkex_statements.CASH_REPORTS.get((announcement, test['period_end']))
                    or not _cash_match(test, doc)):
                test['cash_gap'] = 'CHECK_SAME_PERIOD_CASH_TOTALS'
                return
            found.append((ref, row, doc))
    if not found:
        report = hkex_statements.CASH_REPORTS.get((announcement, test['period_end']))
        if report and requests is not None and 'issuer_document' not in requests['ZHIPUB']:
            requests['ZHIPUB']['issuer_document'] = {'cash_statement': True, 'url': report,
                                                    'announcement': announcement, 'period_end': test['period_end']}
        return
    if len({d['pdf_sha256'] for _, _, d in found}) != 1:
        test['cash_gap'] = 'CHECK_SAME_PERIOD_CASH_EDITIONS'
        return
    ref, row, doc = max(found, key=lambda v: millis(v[1]['known_at']))
    a = doc['amounts']
    use = -a['net_operating'] - a['asset_payments']
    statement = test['statement']
    # Exclude restricted cash exactly once. The operating statement already
    # includes working capital. The asset line is a payment, not additions.
    balance = a['equivalents'] - statement['bank_debt'] - statement['lease_liabilities']
    check = {'net_operating_cash': a['net_operating'],
             'asset_payments_including_deposits': a['asset_payments'],
             'operating_and_asset_use': use, 'restricted_cash': -a['restricted'],
             'cash_equivalents': a['equivalents'], 'after_debt_and_leases': balance,
             'net_financing_cash': a['net_financing']}
    if use > 0:
        check['months_before_placement'] = num(6 * Decimal(max(0, balance)) / use)
        if (test.get('post_period') or {}).get('estimated_thousand_rmb_at_report_ratio'):
            placed = Decimal(test['post_period']['estimated_thousand_rmb_at_report_ratio'])
            check['months_with_placement_at_report_ratio'] = num(6 * max(0, placed + balance) / use)
    test['cash_flow'] = {'source': ref, 'known_at': row['known_at'], 'basis': doc['basis'],
                         'pages': sorted({v['page'] for v in doc['rows']}), **check}
    test['balance_stress'] = balance_stress({**statement, 'cash_less_bank_debt_and_leases': balance})
    test['balance_stress']['basis'] = 'EXCLUDE_RESTRICTED_RESERVE_DEBT_AND_LEASES'


def _link_statement(asset, test, original, editions, requests, fx=None):
    url = original['url']
    try:
        hkex_statements.address(url)
    except ValueError:
        return
    if not test['period_end'].endswith('-06-30') or not test['period_start'].endswith('-01-01'):
        return
    versions = []
    for ref, row in editions:
        if row['url'] != url:
            continue
        parsed = json.loads(row['content'])
        if parsed['asset'] == asset and parsed['period_end'] == test['period_end']:
            versions.append((ref, row, parsed))
    if versions and (len({v['pdf_sha256'] for _, _, v in versions}) != 1
                     or any(not _matches(test, v) for _, _, v in versions)):
        test['statement_gap'] = 'CHECK_CONFLICTING_ISSUER_ORIGINALS'
        return
    # Retry the same cited PDF only for a missing extraction, never for
    # a known coverage gap. A parser update is not a new issuer period.
    if not versions or any(all(k not in p and k + '_gap' not in p for _, _, p in versions)
                           for k in ('financing', 'working_capital')):
        if requests is not None:
            requests[asset]['issuer_document'] = {'url': url, 'period_end': test['period_end']}
            if versions:
                requests[asset]['issuer_document']['pdf_sha256'] = versions[0][2]['pdf_sha256']
        if not versions:
            return
    ref, row, parsed = max(versions, key=lambda x: millis(x[1]['known_at']))
    amounts = parsed['amounts']
    test['statement'] = {'source': ref, 'known_at': row['known_at'], 'basis': 'HKEX_INTERIM_RECONCILED',
                         'pages': sorted({line['page'] for line in parsed['rows']}), **amounts}
    test['balance_stress'] = balance_stress(amounts)
    if parsed.get('working_capital'):
        test['statement']['working_capital'] = parsed['working_capital']
        if parsed.get('capital_additions'):
            test['statement']['capital_additions'] = parsed['capital_additions']
        test['working_capital_stress'] = working_capital_stress(asset, test['statement'])
    elif parsed.get('working_capital_gap'):
        test['working_capital_gap'] = parsed['working_capital_gap']
    if parsed.get('financing'):
        test['statement']['financing'] = parsed['financing']
        test['post_period'] = financing_stress(amounts, parsed['financing'], fx)
    else:
        test['statement_gap'] = parsed.get('financing_gap', 'RECHECK_FINANCING_NOTE')
    if asset == 'ZHIPUB':
        _cash_report(test, url, editions, requests)
        # The exact segment amounts supersede a rounded revenue mix. Do not
        # count the API and cloud series as two separate sources of revenue.
        days = (datetime.fromisoformat(test['period_end']) - datetime.fromisoformat(test['period_start'])).days + 1
        test['platform_and_api_timing'] = {
            'basis': 'UNIFORM_REPORTED_SALES_PACE', 'days': days,
            'cash_tied_up_per_extra_collection_day': amounts['api_daily_sales_pace']}


def financing_stress(amounts, funding, fx=None):
    """Use disclosed net cash once. Separate financing, operating recovery and the value of one share."""
    from .trading_decisions import _amount_text as num
    sale = Decimal(funding['net_hkd'])
    count = Decimal(funding['after'])
    cash = Decimal(amounts['cash_less_bank_debt_and_leases'])
    result = {'basis': 'AFTER_PLACEMENT_STATIC_SENSITIVITY', 'issued_at': funding['date'],
              'share_basis': funding['basis'], 'new_shares': funding['shares'],
              'post_shares': funding['after'], 'ownership_reduction_pct': funding['ownership_reduction_pct'],
              'placement_net_hkd': funding['net_hkd'], 'net_hkd_per_post_share': num(sale / count)}
    note = funding.get('convertible')
    if not note:
        # The announcement gives an approximate RMB equivalent of gross
        # proceeds, not a second funding source or a net RMB bank balance.
        rate = Decimal(funding['gross_rmb_equivalent']) / Decimal(funding['gross_hkd'])
        net = rate * sale / 1000
        result.update(estimated_thousand_rmb_at_report_ratio=num(net),
                      reported_rmb_per_hkd=num(rate),
                      additional_funding_over_half_year_sales=num(net / Decimal(amounts['revenue'])))
        if fx and fx.get('token_fx'):
            result['translation'] = fx
        return result
    principal, borrowed = Decimal(note['principal_hkd']), Decimal(note['net_hkd'])
    converted = principal / Decimal(note['initial_hkd'])
    burn = Decimal(amounts['operating_and_ppe_shortfall'])
    # Reference the original six-month use. Neither scenario establishes
    # remaining cash, a maturity payoff amount or a future conversion.
    result.update(due_year=note['due_year'], convertible_principal_hkd=note['principal_hkd'],
                  convertible_net_hkd=note['net_hkd'], initial_conversion_hkd=note['initial_hkd'])
    for name, net, total in (('reserve_principal', sale + borrowed - principal, count),
                            ('initial_full_conversion', sale + borrowed, count + converted)):
        test = {'incremental_net_hkd': num(net), 'net_hkd_per_share': num(net / total),
                'additional_shares': num(total - count),
                'additional_ownership_reduction_pct': num(100 * (total - count) / total)}
        gap = 2 * burn - cash
        if gap > 0 and net > 0:
            test['twelve_month_break_even_hkd_per_usd'] = num(net / (1000 * gap))
        if fx and burn > 0:
            # Revalue only the financing increment, never the old cash.
            amounts_usd = sorted(cash + net / (1000 * Decimal(v)) for v in fx['hkd_per_usd'])
            test['months_from_period_end_at_same_use'] = [num(6 * v / burn) for v in amounts_usd]
            test['surplus_thousand_usd_after_twelve_months'] = [num(v - 2 * burn) for v in amounts_usd]
        result[name] = test
    if fx:
        result['translation'] = fx
    return result


def working_capital_stress(asset, statement):
    """Keep the signed cash-flow test separate from changes in selected balances."""
    from .trading_decisions import _amount_text as number
    bridge = statement['working_capital']
    moves = bridge['movements']
    sales = Decimal(statement['revenue'])
    if asset == 'MINIMAXB' and bridge['basis'] == 'SIGNED_OPERATING_CASH_FLOWS':
        before = Decimal(bridge['before_movements']) + Decimal(bridge['interest_received'])
        actual = -Decimal(statement['operating_outflow'])
        if actual != before + sum(Decimal(v) for v in moves.values()):
            raise ValueError('reconcile the operating cash-flow bridge')
        # Remove both uses while retaining all inflows, then reverse *all*
        # movements. Both tests exclude equipment purchases and financing.
        relieved = actual - moves['trade_receivables'] - moves['prepayments_and_other_assets']
        return {'basis': 'OPERATIONS_BEFORE_EQUIPMENT_AND_FINANCING',
                'net_operating_cash': number(actual),
                'net_without_receivable_and_prepayment_drains': number(relieved),
                'net_without_all_movements': number(before),
                'improvement_to_cover_flat_balances_pct_sales': number(100 * max(0, -before) / sales)}
    if asset == 'ZHIPUB' and bridge['basis'] == 'BALANCE_CHANGES_ONLY':
        # Contract liabilities can offset a receivable build. The wider
        # prepayment line includes other items, so do not infer net GPU costs,
        # cash collection, cost of sales or the issuer's total cash movement.
        customer = Decimal(statement['receivables_net_change']) + moves['contract_assets'] - moves['contract_liabilities']
        prepaid = Decimal(moves['prepaid_computing_and_others'])
        payable = Decimal(moves['computing_payable'])
        result = {'basis': 'CUSTOMER_BALANCES_AND_PREPAYMENTS_ONLY',
                  'customer_balance_increase': number(customer),
                  'customer_balance_increase_pct_sales': number(100 * customer / sales),
                  'prepayment_increase_less_computing_payable_increase': number(prepaid - payable)}
        if prepaid > 0 and payable > 0:
            result['prepayment_share_to_match_payable_pct'] = number(100 * payable / prepaid)
        if capex := statement.get('capital_additions'):
            result['capital_additions'] = capex
        return result
    raise ValueError('match issuer and statement method')


def balance_stress(amounts):
    """Static financing and collections tests on the same reported six months."""
    from .trading_decisions import _amount_text as number
    revenue = Decimal(amounts['revenue'])
    cash = Decimal(amounts['cash_less_bank_debt_and_leases'])
    receivables = Decimal(amounts['receivables_net'])
    result = {'basis': 'RESERVE_ALL_BANK_DEBT_AND_LEASES',
              'net_cash_to_half_year_sales': number(cash / revenue),
              'receivable_change_over_sales_pct': number(100 * Decimal(amounts['receivables_net_change']) / revenue),
              'net_receivables_over_sales_pct': number(100 * receivables / revenue)}
    # Debt dates need not coincide. Do not present the reserve stress as
    # available cash, net asset value or a prediction of financing needs.
    gap = amounts.get('operating_and_ppe_shortfall')
    if gap is not None and Decimal(gap) > 0:
        repeat = Decimal(gap)
        result.update(months_after_reserves_at_same_use=number(6 * max(Decimal(0), cash) / repeat),
                      twelve_month_gap_at_same_use=number(max(Decimal(0), 2 * repeat - cash)))
    return result


def conditional_gets(db, run, current, requests):
    """Offer only a validator for the exact named file. Do not import an expired valuation."""
    from . import trading
    if (not current or current.get('scope') != 'PUBLIC' or current.get('kind') != 'DECISION'
            or not current.get('active') or not current.get('source_ref')):
        return
    wanted = {}
    for issuer in ISSUERS:
        driver = requests.get(issuer) or {}
        if item := driver.get('issuer_document'):
            wanted[issuer + ('/cash' if item.get('cash_statement') else '')] = item
        for edition, item in driver.get('capital_documents', {}).items():
            wanted[issuer + '/' + edition] = item
    if not wanted:
        return
    prior = db.metadata(trading.material_key(current['source_ref'])) or {}
    if (prior.get('market_binding') or {}).get('digest') != current.get('digest'):
        return
    values = current['payload']['result'].get('valuations') or {}
    reader = hkex_statements.reader_revision()
    for slot, lookup in wanted.items():
        issuer, _, suffix = slot.partition('/')
        # The last assessment may have used a still-current public
        # citation directly. In that case there is no new HTTP receipt
        # on its worksheet. Follow the signed calculation's exact slot.
        value = values.get(issuer) or {}
        test = (value.get('value_drivers') or {}).get('operating_test') or {}
        part = (test.get('statement' if not suffix else 'cash_flow') if suffix in ('', 'cash')
                else (test.get('capital_filings') or {}).get(suffix))
        linked = (part or {}).get('source') if value.get('assets') == [issuer] else None
        ref = (prior.get('issuer_statements') or {}).get(slot, linked)
        if (not isinstance(ref, dict) or ref.get('type') != 'BLOB' or (linked and ref != linked)
                or not re.fullmatch('[a-f0-9]{64}', str(ref.get('digest', '')))
                or ref not in value.get('evidence', ())):
            continue
        digest = ref['digest']
        meta = db.metadata('trading.public.' + digest) or {}
        http = meta.get('issuer_http') or {}
        if (meta.get('digest') != digest or meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL'
                or meta.get('direct_book_receipt') or meta.get('valid_until')
                or not meta.get('known_at') or millis(meta['known_at']) > millis(run['known_at'])
                or http.get('status') != 200 or http.get('reader') != reader or http.get('slot') != slot
                or not hkex_statements.modification_date(http.get('last_modified'), meta['known_at'])):
            continue
        cap = suffix not in ('', 'cash')
        prefix = hkex_statements.CAPITAL_SOURCE if cap else hkex_statements.SOURCE
        try:
            row = db.value(digest)
            if (not isinstance(row, dict) or fingerprint(encode(row)) != digest
                    or row.get('known_at') != meta['known_at'] or row.get('observed_at') != meta.get('observed_at')
                    or row.get('observed_at') != row['known_at']
                    or row.get('source') != prefix + issuer or row.get('url') != lookup['url']):
                continue
            doc = json.loads(row['content'])
        except (OSError, KeyError, ValueError, TypeError):
            continue
        if (not isinstance(doc, dict) or doc.get('asset') != issuer
                or not re.fullmatch('[a-f0-9]{64}', str(doc.get('pdf_sha256', '')))
                or lookup.get('pdf_sha256', doc['pdf_sha256']) != doc['pdf_sha256']
                or (cap and (doc.get('basis') != 'HKEX_CAPITAL_DISCLOSURE' or doc.get('edition') != suffix
                             or doc.get('as_of') != lookup.get('as_of')))
                or (not cap and (doc.get('period_end') != lookup.get('period_end')
                                 or (doc.get('basis') == 'INTERIM_CASH_STATEMENT') != (suffix == 'cash')))):
            continue
        lookup['conditional_get'] = {'digest': digest, 'last_modified': http['last_modified']}
        # Keep the validated PDF separate from the digest of its parsed
        # receipt. An old reader can still use the unmodified HTTP validator.
        lookup['checked_pdf_sha256'] = doc['pdf_sha256']


def statement_receipt(db, run, snapshot, asset, url, content, observed_at, retrieved_at, *, capital=False,
                      revalidated=None):
    from . import trading, trading_decisions, trading_valuation
    if (snapshot.get('market_binding') or asset not in ISSUERS or observed_at != retrieved_at
            or not isinstance(content, str) or len(content) > 7 + 4*((hkex_statements.CASH_LIMIT+2)//3)):
        raise ValueError('use the original issuer report in the open public phase')
    requests = trading_valuation.requests(snapshot)
    market = trading_decisions.current_market(db, trading.MARKET,
                                              as_of=snapshot.get('thesis_recap_at') or snapshot['public_known_at'])
    _, tests = observations(db, run, snapshot, market, requests=requests)
    if revalidated is not None:
        conditional_gets(db, run, market, requests)
        candidates = (requests[asset].get('capital_documents', {}).values() if capital
                      else [requests[asset].get('issuer_document')])
        validator = {k: v for k, v in revalidated.items() if k != 'status'}
        matched = next((item for item in candidates if item and item['url'] == url
                        and item.get('conditional_get') == validator), None)
        if (not matched or millis(retrieved_at) < millis(snapshot['public_known_at'])
                or not ((revalidated.get('status') == 304 and content == 'Not Modified')
                        or (revalidated.get('status') == 200 and matched.get('checked_pdf_sha256')
                            and content == 'sha256:' + matched['checked_pdf_sha256']))):
            raise Conflict('the named HKEX disclosure or its validator changed')
        original = db.value(revalidated['digest'])
        if millis(original['known_at']) > millis(retrieved_at):
            raise Conflict('the disclosure was not yet known at the time of revalidation')
        parsed = json.loads(original['content'])
        if not capital:
            selected = requests[asset]['issuer_document']
            if selected.get('cash_statement'):
                if not _cash_match(tests[asset], parsed):
                    raise Conflict('cash statement does not reconcile to the active results announcement')
            elif not selected.get('primary') and not _matches(tests[asset], parsed):
                raise Conflict('issuer totals disagree with the active disclosure')
        return encode(parsed).decode()
    if capital:
        for edition, request in requests[asset].get('capital_documents', {}).items():
            if request['url'] == url:
                return encode(hkex_statements.extract_capital(asset, edition, url, content, retrieved_at)).decode()
        raise Conflict('check the requested capital disclosure and existing receipts')
    selected = requests[asset].get('issuer_document')
    if selected and selected.get('cash_statement') and selected['url'] == url:
        parsed = hkex_statements.extract_cash(asset, url, selected, content, retrieved_at)
        if not _cash_match(tests[asset], parsed):
            raise Conflict('cash statement does not reconcile to the active results announcement')
        return encode(parsed).decode()
    if not selected or selected['url'] != url or len(content) > 7 + 4*((hkex_statements.MAX_BYTES+2)//3):
        raise Conflict('select the active issuer edition and check existing receipts')
    parsed = hkex_statements.extract(asset, url, selected['period_end'], content, retrieved_at)
    if selected.get('pdf_sha256') and parsed['pdf_sha256'] != selected['pdf_sha256']:
        raise Conflict('the cited issuer PDF changed, reconcile the two originals separately')
    if selected.get('primary'):
        if (asset != parsed['asset'] or (url, parsed['period_end']) != hkex_statements.INTERIM_REPORTS[asset]
                or not _primary_available(asset, retrieved_at)):
            raise Conflict('check issuer, original publication date and period')
    elif not _matches(tests[asset], parsed):
        raise Conflict('issuer totals disagree with the active disclosure. Resolve the difference before use')
    return encode(parsed).decode()


def progress(asset, prior, gaps, test, supply=None, *, snapshot=None):
    """Count independent operating comparisons, never attempts or valuations.

    A new quote, a new block, a corrected edition and a rolling window that
    overlaps the previous one cannot establish a second operating period.
    This measures a failed *method*, not independent evidence for any of the
    still missing drivers. Carry only the two periods needed to escalate.
    """
    if not gaps:
        return {}
    def interval(row):
        if not row:
            return None
        expected = 'BSC_DOLLAR_FEES_ONLY' if asset == 'BNB' else 'REPORTED_PERIOD_FIXED_OTHER_ITEMS'
        if row.get('basis') != expected:
            return None
        start, end = row.get('period_start'), row.get('period_end')
        if start and end and start <= end:
            return [start, end]

    same = set(prior.get('gaps', {})) == set(gaps)
    periods = []
    if same:
        periods = list((prior.get('progress') or {}).get('periods', []))
        if not periods and (old := interval(prior.get('operating_test'))):
            periods.append(old)
    fresh = interval(test)
    prior_check = prior.get('progress') or {}
    past = (snapshot or {}).get('issuer_periods', {}).get(asset)
    if asset in ISSUERS and not past:
        past = prior_check.get('last_reported_period')
    if not fresh:
        status = 'NO_VERIFIED_OBSERVATION'
    elif not periods and fresh == (past or interval(prior.get('operating_test'))):
        # A changed gap set or one interrupted read cannot turn the same
        # interim period into a new independent disclosure.
        periods, status = [fresh], 'SAME_PERIOD'
    elif not periods or fresh[0] > periods[-1][1]:
        periods = [*periods, fresh][-2:]
        status = 'NEW_PERIOD'
    elif fresh == periods[-1]:
        status = 'SAME_PERIOD'
    else:
        status = 'OVERLAPPING_OR_OLDER'
    # Even two independent fee tests do not establish durable coin demand.
    change = len(periods) == 2
    # Corrected coverage of the same filing can reverse a cash stress test.
    # Compare source terms, never a rolling FX mark or a repeat parsing date.
    previous = prior.get('operating_test') or {}
    previous_period = interval(previous) or past
    recovered_period = bool(fresh and past and fresh == past and not interval(previous))
    # Fee periods do not bound independently sourced BNB supply windows.
    continuing = asset == 'BNB' or not fresh or fresh == previous_period
    outstanding = set(prior_check.get('missing_inputs', ())) if continuing else set()
    missing, restored = set(outstanding), set()
    if asset in ISSUERS and not fresh and previous_period:
        missing.add('statement')
    if recovered_period:
        missing.discard('statement')
        restored.add('statement')

    def differences(old, new):
        # An omitted document is neither a zero nor a change in the business.
        # Keep a missing series open until it returns or its period is superseded.
        def measured(value):
            return value is not None and value != {} and value != []
        available = {k for k, v in new.items() if measured(v)}
        if continuing:
            missing.update(k for k, v in old.items() if measured(v) and k not in available)
        restored.update(available & outstanding)
        missing.difference_update(available)
        # A newly measured comparison with no prior result must be reviewed.
        # For a recovered source, review the restored comparison separately.
        return any(new[k] != old.get(k) for k in available - outstanding)

    def financing(row):
        return {'financing': (row.get('statement') or {}).get('financing'),
                **{'capital/' + k: v['amounts'] for k, v in row.get('capital_filings', {}).items()}}

    def movement(row):
        cash = {k: v for k, v in (row.get('cash_flow') or {}).items() if k not in ('source', 'known_at', 'pages')}
        return {'working_capital': (row.get('statement') or {}).get('working_capital'),
                'working_capital_stress': row.get('working_capital_stress'), 'cash_flow': cash}

    def supply_facts(row):
        circle = row.get('circulation') or {}
        pools = row.get('pools') or {}
        windows = {'circulation/' + days: (circle['end'], row) for days, row in circle.get('days', {}).items()
                   if circle.get('end') and row}
        return {**windows, 'distribution': (pools.get('distribution') or {}).get('block_hash')}

    funding_change = differences(financing(previous), financing(test or {})) and not recovered_period
    capital_change = differences(movement(previous), movement(test or {})) and not recovered_period
    supply_change = asset == 'BNB' and differences(supply_facts(prior.get('supply_tests') or {}), supply_facts(supply or {}))
    note = '核上次已取得而本轮缺少的原件。资料缺失不表示经营或供给变化，按仍有的证据先排序。' if missing else ''
    if restored:
        note += '重比恢复原件涉及的估值、个人选择和已发依据。取回原件本身不增加观察次数。'
    return {'periods': periods, 'observation': status, 'change_method': change,
            **({'financing_changed': True} if funding_change else {}),
            **({'supply_changed': True} if supply_change else {}),
            **({'working_capital_changed': True} if capital_change else {}),
            **({'missing_inputs': sorted(missing)} if missing else {}),
            **({'last_reported_period': previous_period} if asset in ISSUERS and previous_period and not fresh else {}),
            **({'restored_inputs': sorted(restored)} if restored else {}),
            'next_test': note + ('核原表现金流、受限现金或营运资金变化。经营消耗与融资分开，重比每份价值。'
                          if capital_change else '核期后配售与可转债，按每股重算原压力。分开比较净融资、还本、转股稀释和经营回款。'
                          if funding_change else
                          '核新增净锁定扣奖励、可售释放与持续用币需求。手续费金额不能替代持币需求。'
                          if asset == 'BNB' and (supply_change or not note) else
                          '' if note else '核新披露的回款、融资和稀释，分别测每份可归属现金、权益及退出折价。'),
            'action': ('CHECK_SOURCE' if missing else 'CHANGE_BASIS' if change else 'COMPARE'
                       if restored or status == 'NEW_PERIOD' or funding_change or supply_change or capital_change else
                       'CHECK_SOURCE' if not fresh else 'REUSE_UNCHANGED_FINDINGS')}


def prior_drivers(current, asset):
    values = (current or {}).get('payload', {}).get('result', {}).get('valuations', {})
    return next((v['value_drivers'] for k, v in values.items() if v.get('assets', [k]) == [asset]
                 and v.get('value_drivers')), {})


def _notice_claims(values):
    for value in values.values():
        terms = (value.get('holding_estimate') or {}).get('share_terms') or {}
        rights = terms.get('rights') or {}
        fact = (value.get('value_drivers') or {}).get('facts', {}).get('shares_per_token') or {}
        for term in (rights, fact):
            if not term or term.get('source') not in value.get('evidence', ()):
                continue
            if term is rights and terms.get('currency') != 'HKD':
                continue
            yield value.get('assets', ()), term, term is rights


def _historic_notice(db, run, ref):
    """Read an immutable exchange notice only to revalidate its historical denomination."""
    if not isinstance(ref, dict) or set(ref) != {'type', 'digest'} or ref['type'] != 'BLOB':
        return
    digest = ref['digest'].removeprefix('sha256:')
    meta = db.metadata('trading.public.' + digest)
    if (not meta or meta.get('digest') != digest or meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL'
            or meta.get('direct_book_receipt') or meta.get('valid_until') or not meta.get('observed_at')
            or not meta.get('known_at') or not millis(meta['observed_at']) <= millis(meta['known_at']) <= millis(run['known_at'])):
        return
    row = db.one('SELECT byte_length FROM blobs WHERE digest=%s', (digest,))
    if not row or row['byte_length'] > 8192:
        return
    try:
        doc = db.value(digest)
    except FileNotFoundError:
        return
    if (isinstance(doc, dict) and doc.get('observed_at') == meta['observed_at']
            and doc.get('known_at') == meta['known_at']
            and doc.get('source') == 'Binance Exchange official bStocks listing announcement'
            and doc.get('url') == 'https://www.binance.com/en/square/post/393847652421445'):
        return doc


def _listed_units(db, run, snapshot, previous, *, historical=False):
    """One verifiable denomination is not current conversion, a fee waiver or an exit."""
    listings = (snapshot.get('bstocks') or {}).get('underlyings', {})
    output = {}
    for assets, claim, rights in _notice_claims(previous):
        ref = claim.get('source')
        if (not ref or claim.get('inverse') or claim.get('value') != '1'
                or (not rights and claim.get('basis') != 'HISTORICAL_CONVERSION_UNIT')):
            continue
        doc = _historic_notice(db, run, ref) if historical else _original(db, run, snapshot, ref)
        if not doc:
            continue
        url = urlsplit(doc['url'])
        if (url.scheme != 'https' or url.hostname != 'www.binance.com'
                or not re.fullmatch(r'/en/(?:square/post/\d+|support/announcement/detail/[0-9a-f]{32})', url.path)
                or 'bstocks' not in doc.get('source', '').lower()):
            continue
        parsed = re.fullmatch(
            r'([A-Za-z0-9 .(),&/-]+)\. (Conversion is 1:1 between each underlying stock and its bStocks'
            r'(?:, with zero conversion fees)?\.)', doc['content'])
        if not parsed or (parsed[2] if rights else parsed[0]) != claim.get('quote'):
            continue
        tickers = re.findall(r'\(([A-Z0-9]{2,28})\)', parsed[1])
        if len(tickers) != len(set(tickers)) or not set(assets).intersection(tickers):
            continue
        for asset in ISSUERS.keys() & set(tickers):
            listing = listings.get(asset) or {}
            stock = snapshot.get('holding_inputs', {}).get(asset, {}).get('underlying') or {}
            if (listing.get('market') != 'HK' or not re.fullmatch('[0-9]{1,5}', listing.get('symbol', ''))
                    or stock.get('symbol') != f"{int(listing['symbol']):04d}.HK" or stock.get('currency') != 'HKD'):
                continue
            if historical and listing['symbol'].zfill(5) != {'MINIMAXB': '00100', 'ZHIPUB': '02513'}[asset]:
                continue
            if asset not in output or millis(doc['known_at']) > millis(output[asset]['known_at']):
                output[asset] = {'source': ref, 'value': '1', 'unit': 'LISTED_SHARE_PER_TOKEN',
                                 'basis': 'HISTORICAL_CONVERSION_UNIT', 'quote': doc['content'],
                                 'observed_at': doc['observed_at'], 'known_at': doc['known_at']}
    return output


def prepare_issuer_history(db, run, snapshot, prior):
    """Remember the reporting interval, never the expired judgement or its prices.

    The last decision may itself be the interrupted read. Check at most
    its immediate predecessor. Only the named historical disclosure can be
    admitted, with its original source clock and current listing identity.
    """
    from .entities import Entities
    if not prior or not ISSUERS.keys() & snapshot.get('holding_inputs', {}).keys():
        return
    periods, units = {}, {}
    required = ISSUERS.keys() & snapshot['holding_inputs'].keys()
    notice_seen = False
    for attempt in range(2):
        if not prior or prior.get('scope') != 'PUBLIC' or prior.get('kind') != 'DECISION' or not prior.get('active'):
            break
        values = prior['payload']['result'].get('valuations', {})
        for name in ISSUERS:
            op = prior_drivers(prior, name).get('operating_test') or {}
            if op.get('basis') == 'REPORTED_PERIOD_FIXED_OTHER_ITEMS' and op.get('period_start') and op.get('period_end'):
                periods.setdefault(name, [op['period_start'], op['period_end']])
        claims = list(_notice_claims(values))
        if claims and not notice_seen:
            # A token-unit notice can survive a lost operating table. Its
            # presence must not cut off the search for the reporting period.
            notice_seen = True
            if all(c.get('value') == '1' and not c.get('inverse') for _, c, _ in claims):
                units = _listed_units(db, run, snapshot, values, historical=True)
        if notice_seen and required <= periods.keys():
            break
        if attempt == 0 and prior.get('version', 0) > 1:
            prior = Entities(db).get('DECISION', prior['object_id'], version=prior['version'] - 1)
        else:
            break
    if periods:
        snapshot['issuer_periods'] = periods
    for name, unit in units.items():
        snapshot['holding_inputs'][name]['historical_unit'] = unit


def _primary_available(asset, cutoff):
    from .codec import utc
    url, _ = hkex_statements.INTERIM_REPORTS[asset]
    published = datetime.strptime(hkex_statements.ADDRESS.fullmatch(url)[3], '%Y%m%d').date()
    # The path specifies only a date. Do not assume an intraday publication time.
    return published < utc(cutoff).date()


def _primary(asset, editions, requests, cutoff):
    """Use a reconciled named PDF without depending on an analyst's excerpt."""
    url, period = hkex_statements.INTERIM_REPORTS[asset]
    if not _primary_available(asset, cutoff):
        return
    matches = []
    for ref, row in editions:
        doc = json.loads(row['content'])
        if doc.get('basis') == 'INTERIM_CASH_STATEMENT':
            continue
        if (row['url'] != url or doc.get('asset') != asset or doc.get('period_end') != period
                or not _primary_available(asset, row['known_at'])):
            return
        matches.append((ref, row, doc))
    if not matches:
        if requests is not None:
            requests[asset]['issuer_document'] = {'url': url, 'period_end': period, 'primary': True}
        return
    if len({doc['pdf_sha256'] for _, _, doc in matches}) != 1:
        return
    ref, row, doc = max(matches, key=lambda m: millis(m[1]['known_at']))
    a = doc['amounts']

    def fact(column, basis, unit):
        # Quote an exact field of the authenticated parser receipt, retaining
        # the table rows, unit and original accounting interval behind it.
        return {'source': ref, 'value': str(a[column]), 'unit': unit, 'basis': basis,
                'quote': encode({column: a[column]}).decode().strip()[1:-1], 'period_start': doc['period_start'],
                'period_end': period, 'known_at': row['known_at']}

    fields = {'gross_margin': fact('gross_margin_pct', 'RECONCILED_GROSS_PROFIT_OVER_REVENUE', 'PERCENT')}
    if asset == 'MINIMAXB':
        fields['capex'] = fact('ppe_purchases', 'HISTORICAL_PPE_PURCHASES', doc['unit'])
    revenue = Decimal(a['revenue'])
    test = _sensitivity(asset, fields, revenue, Decimal(a['adjusted_net_loss']),
                        Decimal(a['operating_outflow']) if 'operating_outflow' in a else None,
                        Decimal(a['prior_margin_pct']) if 'prior_margin_pct' in a else None,
                        Decimal(a['open_platform_api_revenue']) * 100 / revenue if 'open_platform_api_revenue' in a else None)
    return row, fields, test


def observations(db, run, snapshot, current, additions=None, *, requests=None):
    series = {'BNB': _bnb(db, run, snapshot)}
    tests = {}
    fees = _fees_test(db, run, snapshot)
    if fees:
        tests['BNB'] = fees
    previous = (current or {}).get('payload', {}).get('result', {}).get('valuations', {})
    units = _listed_units(db, run, snapshot, previous)
    for asset in ISSUERS:
        if unit := snapshot.get('holding_inputs', {}).get(asset, {}).get('historical_unit'):
            units.setdefault(asset, unit)
    for asset in ISSUERS:
        versions, statements, originals_by_id, editions = {}, {}, {}, []
        sources = [term for name, term in [*previous.items(), *(additions or {}).items()]
                   if isinstance(term, dict) and asset in term.get('assets', [name])]
        originals = {encode(r): r for v in sources for r in v.get('evidence', ()) if isinstance(r, dict)}
        capital = []
        for slot in (asset, asset + '/cash', *(asset + '/' + k for k in hkex_statements.CAPITAL_REPORTS[asset])):
            if captured := snapshot.get('issuer_statements', {}).get(slot):
                originals[encode(captured)] = captured
        for ref in originals.values():
            doc = _original(db, run, snapshot, ref)
            if doc and doc.get('source') == hkex_statements.CAPITAL_SOURCE + asset:
                capital.append((ref, doc))
                continue
            if doc and doc.get('source') == hkex_statements.SOURCE + asset:
                editions.append((ref, doc))
                continue
            fields = _issuer(asset, ref, doc) if doc else None
            if fields and 'gross_margin' in fields:
                originals_by_id[encode(ref)] = doc
                statements.setdefault(fields['gross_margin']['period_end'], []).append(_issuer_test(asset, fields, doc))
            for field, datum in (fields or {}).items():
                versions.setdefault(field, {}).setdefault(datum['period_end'], []).append(datum)
        # A disagreement between current excerpts cannot be bypassed by
        # selecting another source. On a missing baseline, reacquire only the
        # named historical report for a product actually in this worksheet.
        if not versions and (editions or asset in snapshot.get('holding_inputs', {})
                             or asset in (snapshot.get('bstocks') or {}).get('quotes', {})):
            if primary := _primary(asset, editions, requests, run['known_at']):
                row, fields, test = primary
                originals_by_id[encode(fields['gross_margin']['source'])] = row
                statements[test['period_end']] = [test]
                for field, datum in fields.items():
                    versions[field] = {datum['period_end']: [datum]}
        series[asset] = {'shares_per_token': units[asset]} if asset in units else {}
        for field, periods in versions.items():
            rows = periods[max(periods)]
            # Disagreement about the same reporting period needs resolution,
            # even when one excerpt was retrieved later than the other.
            if len({(x['value'], x['unit'], x['period_start']) for x in rows}) == 1:
                series[asset][field] = max(rows, key=lambda x: millis(x['known_at']))
        margin = series[asset].get('gross_margin')
        if margin:
            rows = statements[margin['period_end']]
            if rows[0] and all(row == rows[0] for row in rows):
                tests[asset] = {**rows[0], 'source': margin['source'], 'known_at': margin['known_at']}
                fx = snapshot.get('holding_inputs', {}).get(asset, {}).get('financing_fx')
                _link_statement(asset, tests[asset], originals_by_id[encode(margin['source'])], editions, requests, fx)
        if asset in tests or (requests is not None and requests[asset].get('issuer_document')):
            _capital_reports(asset, tests.get(asset), capital, requests, run['known_at'])
    return series, tests


def attach(db, run, snapshot, current, result, refs):
    """Bind available observations and retain the analyst's qualifications separately."""
    values = result.get('valuations') or {}
    series, tests = observations(db, run, snapshot, current, values)
    evidence = list(refs)
    terms = {}
    for key, value in values.items():
        raw = value.get('value_drivers') if isinstance(value, dict) else None
        assets = value.get('assets', [key]) if isinstance(value, dict) else []
        if not isinstance(raw, dict) or len(assets) != 1 or assets[0] not in series:
            terms[key] = value
            continue
        facts, gaps = dict(raw.get('facts', {})), dict(raw.get('gaps', {}))
        limits = {}
        local = list(value.get('evidence', []))
        for field, observed in series[assets[0]].items():
            # An exact citation of this observation may omit the source's
            # clocks and prior period. Bind them only from this run's original.
            citation = {k: observed[k] for k in ('source', 'quote', 'value', 'unit') if k in observed}
            exact = (len(citation) == 4 and field in facts and encode(facts[field]) == encode(citation))
            if field in facts and not exact and facts[field] != observed:
                # A separate, directly cited observation may have a different
                # reporting basis. Do not overwrite it with a historical proxy.
                if assets[0] == 'BNB':
                    raise Conflict('use driver_requests.BNB.observed.' + field + ' from this collection')
                continue
            if field in gaps:
                limits[field] = gaps.pop(field)
            facts[field] = observed
            # The worksheet exposes the full issuer row. If the analyst
            # chose that exact observation, keep its dates, units and value
            # in facts and verify the literal excerpt as the holding citation.
            case = value.get('holding_case')
            if (assets[0] in ISSUERS and isinstance(case, dict) and len(citation) == 4
                    and encode(case.get('observation')) == encode(observed)):
                value = {**value, 'holding_case': {**case, 'observation': {
                    'source': observed['source'], 'quote': observed['quote']}}}
            for ref in (observed['source'], observed.get('prior')):
                if ref:
                    if ref not in local:
                        local.append(ref)
                    if ref not in evidence:
                        evidence.append(ref)
        # Always recompute the service-owned comparison. A submitted copy
        # cannot supply or replace the identified issuer or network history.
        raw = {k: v for k, v in raw.items() if k not in ('operating_test', 'progress', 'listed_comparison', 'gas_sample', 'supply_tests')}
        inputs = snapshot.get('holding_inputs', {}).get(assets[0], {})
        if tests_bnb := inputs.get('supply_tests'):
            from .network_activity import test_sources
            raw['supply_tests'] = tests_bnb
            for ref in test_sources(tests_bnb):
                for pool in (local, evidence):
                    if ref not in pool:
                        pool.append(ref)
        if sample := inputs.get('gas_sample'):
            raw['gas_sample'] = sample
            for ref in (sample['source'], sample['finality']):
                for pool in (local, evidence):
                    if ref not in pool:
                        pool.append(ref)
        pair = inputs.get('listed_minute')
        if pair:
            raw['listed_comparison'] = pair
            for ref in [*pair['sources'], pair['session_source']]:
                for pool in (local, evidence):
                    if ref not in pool:
                        pool.append(ref)
        if test := tests.get(assets[0]):
            raw['operating_test'] = test
            for document in operating_sources(test):
                for pool in (local, evidence):
                    if document['source'] not in pool:
                        pool.append(document['source'])
        terms[key] = {**value, 'evidence': local,
                      'value_drivers': {**raw, 'facts': facts, 'gaps': gaps, 'limitations': limits}}
    return {**result, 'valuations': terms}, evidence


def _capital_reports(asset, test, originals, requests, at):
    """Keep the operating period fixed. An issue, a monthly return and a grant are distinct events."""
    if test and test.get('period_end') != '2026-06-30':
        return
    selected = dict(hkex_statements.capital_editions(asset, at))
    found, gaps = {}, {}
    for edition, (day, url) in selected.items():
        versions = []
        for ref, row in originals:
            doc = json.loads(row['content'])
            if doc.get('edition') != edition:
                continue
            if (row.get('url') != url or doc.get('basis') != 'HKEX_CAPITAL_DISCLOSURE'
                    or doc.get('asset') != asset or doc.get('as_of') != day or not doc.get('rows')
                    or (day, url) != dict(hkex_statements.capital_editions(asset, row['known_at'])).get(edition)):
                gaps[edition] = 'CHECK_EDITION'
                break
            versions.append((ref, row, doc))
        if edition in gaps:
            continue
        if not versions:
            if requests is not None:
                requests[asset].setdefault('capital_documents', {})[edition] = {'url': url, 'as_of': day}
            gaps[edition] = 'MISSING_ORIGINAL'
            continue
        if len({d['pdf_sha256'] for _, _, d in versions}) != 1:
            gaps[edition] = 'CHECK_ORIGINALS'
            continue
        ref, row, doc = max(versions, key=lambda x: millis(x[1]['known_at']))
        found[edition] = {'source': ref, 'known_at': row['known_at'], 'as_of': day,
                          'pages': sorted({r['page'] for r in doc['rows']}), 'amounts': doc['amounts']}
    if not test:
        return
    if found:
        test['capital_filings'] = found
        if update := capital_stress(asset, test, at):
            test['capital_update'] = update
        elif 'share_capital' in found:
            gaps['comparison'] = 'RECONCILE_FINANCING_AND_SHARES'
    if gaps:
        test['capital_gaps'] = gaps


def capital_stress(asset, test, at):
    """Reconcile July financing to November shares without counting debt or conversion twice."""
    from .trading_decisions import _amount_text as num
    filings = test.get('capital_filings') or {}
    post = test.get('post_period') or {}
    if (not post or test.get('period_end') != '2026-06-30' or 'share_capital' not in filings
            or (at and millis(test['statement']['known_at']) > millis(at))):
        return
    for name, filing in filings.items():
        day, _ = hkex_statements.CAPITAL_REPORTS[asset][name]
        if (not filing.get('source') or not filing.get('known_at') or filing['as_of'] != day
                or (at and millis(filing['known_at']) > millis(at))
                or name not in dict(hkex_statements.capital_editions(asset, filing['known_at']))):
            return
    month = filings['share_capital']
    amounts = month['amounts']
    issued, extra = amounts['issued'], amounts['potential_shares']
    full = issued + extra
    if min(issued, extra) <= 0:
        return
    result = {'basis': 'MONTHLY_ISSUED_AND_INITIAL_CONVERSION', 'as_of': month['as_of'],
              'issued': issued, 'conversion_hkd': amounts['conversion_hkd'],
              'if_converted': full, 'extra_if_converted': extra,
              'conversion_dilution_pct': num(100 * Decimal(extra) / full)}
    july = Decimal(post['post_shares'])
    if asset == 'MINIMAXB':
        principal = Decimal(amounts['principal_hkd'])
        if (issued != amounts['class_a'] + amounts['class_b'] or issued < july
                or principal != Decimal(post['convertible_principal_hkd'])
                or Decimal(amounts['conversion_hkd']) != Decimal(post['initial_conversion_hkd'])
                or extra != int(principal / Decimal(amounts['conversion_hkd']))):
            return
        # Additional listed shares do not establish additional cash receipts.
        result.update(issued_change_since_placing=int(issued - july), principal_hkd=amounts['principal_hkd'],
                      option_capacity_not_outstanding=amounts['option_capacity_not_outstanding'])
        for path, shares in [('reserve_principal', issued), ('initial_full_conversion', full)]:
            net = Decimal(post[path]['incremental_net_hkd'])
            result[path] = {'incremental_net_hkd': num(net), 'net_hkd_per_share': num(net / shares)}
        return result
    if not {'bond_terms', 'completion'} <= filings.keys():
        return
    terms, issue = (filings[k]['amounts'] for k in ('bond_terms', 'completion'))
    principal = Decimal(terms['principal_rmb'])
    # June capital was disclosed to thousands of RMB at RMB 0.10 par.
    if (issued != amounts['unlisted'] + amounts['h_shares'] or issued != issue['issued']
            or abs(july - issue['before']) > 5000 or issue['before'] + issue['new_h'] != issued
            or extra != issue['potential_shares'] or full != issue['if_converted']
            or Decimal(amounts['conversion_hkd']) != Decimal(issue['conversion_hkd'])
            or principal != Decimal(issue['principal_rmb']) or principal != Decimal(amounts['principal_rmb'])):
        return
    # Gross proceeds include the issue premium. Infer a scenario exchange
    # ratio only. The US dollar settlement at maturity is not known today.
    rate = principal * Decimal(terms['issue_pct']) / (100 * Decimal(issue['bond_gross_hkd']))
    proceeds = Decimal(issue['placement_net_hkd']) + Decimal(issue['bond_net_hkd'])
    net = Decimal(post['estimated_thousand_rmb_at_report_ratio']) + proceeds * rate / 1000
    result.update(principal_rmb=terms['principal_rmb'], issue_pct=terms['issue_pct'], due=terms['due'],
                  repayment=terms['repayment'], placement_net_hkd=issue['placement_net_hkd'],
                  bond_net_hkd=issue['bond_net_hkd'], september_report_ratio_rmb_per_hkd=num(rate),
                  september_placing_dilution_pct=num(Decimal(issue['new_h']) * 100 / issued),
                  unvested_at_month_end=amounts['unvested'])
    if 'awards' in filings:
        result['subsequent_grant'] = {'as_of': filings['awards']['as_of'], **filings['awards']['amounts']}
    flow = test.get('cash_flow') or {}
    for path, delta, shares in [('reserve_principal', net - principal / 1000, issued),
                                ('initial_full_conversion', net, full)]:
        case = {'july_and_september_net_thousand_rmb': num(delta),
                'net_rmb_per_share': num(1000 * delta / shares)}
        if flow and flow['operating_and_asset_use'] > 0 and (not at or millis(flow['known_at']) <= millis(at)):
            cash = Decimal(flow['after_debt_and_leases']) + delta
            case['months_from_period_end_at_same_use'] = num(6 * max(0, cash) / flow['operating_and_asset_use'])
        result[path] = case
    return result
