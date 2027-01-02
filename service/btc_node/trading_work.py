"""Build one bounded worksheet per phase and bind explicitly reviewed edits to its exact sources."""
from __future__ import annotations

import re

from . import trading_decisions as dec
from .codec import Conflict, encode, millis


def select(row, *keys):
    return {k: row[k] for k in keys if k in row}


def omit(row, *keys):
    return {k: v for k, v in row.items() if k not in keys}


def proofs(value):
    if isinstance(value, list):
        for item in value:
            yield from proofs(item)
    elif isinstance(value, dict):
        if value.get('type') in ('BLOB', 'OBSERVATION', 'ENTITY'):
            yield value
        else:
            for item in value.values():
                yield from proofs(item)


def unique(rows):
    return list({encode(row): row for row in rows}.values())


def _series(item):
    # Derived outputs can be read as evidence of the previous decision, but
    # must never be used as new scenario assumptions or current price inputs.
    return select(item, 'assets', 'assessment', 'basis', 'reference', 'price_implication',
                  'holding_case', 'holding_value_gap', 'holding_estimate', 'holding_bounds',
                  'thesis_keys', 'condition_ids', 'value_zone', 'nav_comparison')


def live_premises(db, run, snapshot, record):
    """Withdraw stale dependencies before displaying or applying a reviewed edit.

    Keep the immutable market identity for condition and scenario attribution.
    No historical quote is a current comparison, even during its old validity.
    """
    from .trading import source_available
    if not record or snapshot.get('market_binding'):
        return record, {}
    result = record['payload']['result']
    values = dict(result.get('valuations') or {})
    renew, status = {}, {}
    now = millis()
    for name, row in values.items():
        withdrawn = {}
        for key, part in _series(row).items():
            if key in ('holding_estimate', 'holding_bounds') and isinstance(part, dict):
                if part.get('valid_until') and millis(part['valid_until']) <= now:
                    withdrawn[key] = 'TERM_ENDED'
            for ref in proofs(part):
                if ref.get('type') != 'BLOB':
                    continue
                digest = ref['digest'].removeprefix('sha256:')
                if digest not in status:
                    meta = db.metadata('trading.public.' + digest) or {}
                    ok = source_available(db, run, digest, meta, snapshot=snapshot)
                    status[digest] = None if ok else ('QUOTE_REQUIRED' if meta.get('direct_book_receipt')
                                                       else 'SOURCE_UNAVAILABLE')
                if status[digest]:
                    withdrawn[key] = status[digest]
        if 'holding_case' not in withdrawn:
            from .trading_valuation import fund_price_issue
            assets = row.get('assets') or [name]
            history = (snapshot.get('fund_histories') or {}).get(assets[0]) if len(assets) == 1 else None
            if history and fund_price_issue(db, assets[0], (row.get('holding_case') or {}).get('observation'), history):
                withdrawn['holding_case'] = 'USE_INDEPENDENT_HOLDING_EVIDENCE'
        if not withdrawn:
            continue
        if 'holding_case' in withdrawn:
            for field in ('holding_estimate', 'holding_bounds', 'value_drivers'):
                if field in row:
                    withdrawn[field] = 'REASSESS_HOLDING'
        if withdrawn.keys() & {'reference', 'holding_case', 'holding_estimate', 'holding_bounds', 'nav_comparison'}:
            for field in ('basis', 'assessment', 'price_implication', 'value_zone'):
                if field != 'value_zone' or field in row:
                    withdrawn[field] = 'REASSESS_PRICE'
        renew[name] = withdrawn
        values[name] = omit(row, *withdrawn, 'evidence')
    rate = result.get('rate_expectation')
    if rate:
        from .trading_macro import check_rate_quote
        try:
            check_rate_quote(db, rate)
            for ref in rate['evidence']:
                if ref['type'] == 'BLOB':
                    digest = ref['digest'].removeprefix('sha256:')
                    meta = db.metadata('trading.public.' + digest) or {}
                    if not source_available(db, run, digest, meta, snapshot=snapshot):
                        raise ValueError('rate evidence unavailable. Reassess from active sources')
        except ValueError as issue:
            result = omit(result, 'rate_expectation')
            renew['rate_expectation'] = str(issue)
    if not renew:
        return record, renew
    payload = {**record['payload'], 'result': {**result, 'valuations': values}}
    return {**record, 'payload': payload}, renew


def _reusable_gaps(base, request):
    """Economic observations may be unchanged while a price assessment has expired."""
    previous = (base or {}).get('value_drivers') or {}
    gaps = previous.get('gaps')
    if (gaps and (request.get('progress') or {}).get('action') == 'REUSE_UNCHANGED_FINDINGS'
            and set(gaps) == set(request.get('missing') or ())):
        return gaps


def valuation_review(context, changes):
    """One answer for the worksheet, exact-path reads and the adopting transaction."""
    from .trading_valuation import product_observations
    products = product_observations(context)
    current = context.get('current_market') or {}
    prior = current.get('payload', {}).get('result', {}).get('valuations') or {}
    review = context.get('review') or {}
    reasons = [name for name, applies in (
        ('NO_PRIOR', not prior), ('METHOD_CHANGED', review.get('method_reassessment')),
        ('EXPIRED', changes['expired_inputs'])) if applies]
    reviewable = [] if reasons else sorted(k for k, row in prior.items() if row)
    replace = review.get('replace_inputs') or {}
    scope = {}
    for key, request in context.get('driver_requests', {}).items():
        names = [name for name, item in prior.items() if key in (item.get('assets') or [name])] or [key]
        for name in names:
            earlier = (prior.get(name, {}).get('value_drivers') or {}).get('entry')
            scope.setdefault(name, {})[key] = {'entry': request['entry'],
                                                'changed': earlier != request['entry'],
                                                'reuse_gaps_with_review': bool(name in reviewable and
                                                    _reusable_gaps(prior.get(name), request)),
                                                'missing': request.get('missing', [])}
            progress = request.get('progress') or {}
            if progress.get('missing_inputs') or progress.get('restored_inputs'):
                scope[name][key].update(changed=True, source_review=progress['next_test'])
            if progress.get('financing_changed'):
                scope[name][key].update(changed=True, financing_review=progress['next_test'])
            if progress.get('working_capital_changed'):
                scope[name][key].update(changed=True, working_capital_review=progress['next_test'])
            if progress.get('supply_changed'):
                scope[name][key].update(changed=True, supply_review=progress['next_test'])
    uncovered = {}
    for name, question in (review.get('valuation_questions') or {}).items():
        # The mandatory driver comparison already consumes and retests those
        # observations. Only flag the additional work needed before freeze.
        assets = [a for a in question.get('unresearched_assets', []) if a not in scope.get(name, {})]
        if assets:
            uncovered[name] = assets
    return {'mode': 'REBUILD' if reasons else 'REVIEW', 'reasons': reasons, 'reviewable': reviewable,
            **({'prior_unpriced_states': context['prior_unpriced_states'],
                'risk_change': '上轮分类只供核对。仍无终值时，已观察重大经营风险但影响难定用 OPEN_RISK，'
                               '持有机制缺依据用 UNESTABLISHED。两者切换须在该项 valuations 另给 risk_change，'
                               '说明本次实测如何改变风险判断或为何纠正原判断。终值缺口单列，勿按缺价切换。'}
               if context.get('prior_unpriced_states') else {}),
            **({'unassessed': uncovered,
                'before_freeze': 'unassessed 不能仅写 reviewed。比较新的 holding_case.observation 和 transmission，'
                                 '按可核依据给估值、边界或经营检验。仍缺实证才对具体资产及原件登记 PUBLIC 研究。'
                                 '未出结果只影响对应缺口。已登记无需重复。'} if uncovered else {}),
            'required': {name: sorted(parts.keys() & {'reference', 'holding_case', 'basis', 'price_implication', 'assessment'})
                         for name, parts in replace.items() if name in reviewable and isinstance(parts, dict)},
            'driver_inputs': scope,
            **({'driver_gaps': 'progress 表示经营事实进度。仅当本标的 reuse_gaps_with_review 为真且明确 reviewed，'
                               '才可用 reuse_gaps 复用同一缺口。重建时按 missing 逐项给当前 gaps，实测和重估另核。'}
               if scope else {}),
            **({'products': products,
                'product_review': '逐项写 valuations[产品]={assessment,basis,price_implication,holding_case:'
                                  '{state,horizon,transmission,countercase},holding_value_gap}，可定价用 holding_estimate 替代缺口。'
                                  '仅 products 内的标的可省 reference 和 holding_case.observation，绑定表内收盘和实测值。'
                                  '偏离面值、成交区间、供给和活动均不保证未来回款。'} if products else {}),
            'directions': '逐项重估 driver_inputs。value_drivers 写判断与证据，省略自动绑定的 entry。'
                          'return_pct 无法量化填 null，0 仅测打平。return_basis 写缺口或同期限回报依据。'
                          '其他标的完整重评须给 holding_case.observation，仍适用才引 valuation_facts[名称].observation。'
                          'holding_estimate.asset 从该项 assets 取实际标的，勿拿估值键代替。OPEN_RISK 的 risk_value、risk_basis 同放 holding_estimate。'
                          '剩余风险按同单位同期限单独估价，adverse ≤ risk_value ≤ base。'
                          '叠加压力若更差，说明依据。直接估值可给 ranges.adverse={low,high}，adverse 取同一 low 计损失预算，high 保留较轻情景。'
                          '实际交易费和退出滑点另核。不得为通过校验而缩小损失。'
                          'BTC 实现成本与 BNB 单块实付直接用本轮 h.inputs 的 calculated[系列名]，不拿卖一代替。'
                          '产品内仅用 thesis_keys 引相关论点。对所有产品都无影响的论点只写 result.unlinked_theses[论点键]。rate_expectation.as_of 给带时区的实际截止时刻。'
                          '产品估值放 valuations，其他独立判断只用 assessments[名称]=正文。',
            **({'reviewed': 'Nonempty string per product explaining why its prior premise still holds. '
                            'Put changed fields next to reviewed, never inside it.'} if reviewable else {})}


def _fund_stress(histories, cutoff):
    """Translate completed drawdowns to one historical share, without choosing a forecast."""
    from datetime import date
    from decimal import Decimal, DecimalException, ROUND_HALF_UP
    from .codec import utc
    if not histories or not cutoff:
        return
    until = utc(cutoff).date()
    comparison = {}
    for name, history in histories.items():
        # A reference close and a distribution-adjusted series can have
        # different clocks and originals. Never backdate the newer quote.
        if not history.get('source') or not history.get('periods'):
            continue
        try:
            session = date.fromisoformat(history['last_session'])
            end = date.fromisoformat(history.get('periods_through') or history['last_session'])
            close = dec._decimal(history['close_usd'], 'historical close')
            if not close or not end <= session <= until:
                continue
            losses = []
            for i, period in enumerate(history['periods']):
                start, stop = (date.fromisoformat(period[k]) for k in ('from', 'to'))
                move = dec._decimal(period['total_return_pct'], 'adjusted return', signed=True)
                if stop > end or (not i and stop != end) or not 90 <= (stop - start).days <= 97 or move <= -100:
                    break
                end = start
                if move < 0:
                    value = (close * (1 + move / 100)).quantize(Decimal('0.01'), ROUND_HALF_UP)
                    losses.append([period['from'], period['to'], period['total_return_pct'], str(value)])
            else:
                if losses:
                    comparison[name] = {'session': history['last_session'], 'close_usd': history['close_usd'],
                                        'windows': len(history['periods']), 'declines': losses}
        except (KeyError, TypeError, ValueError, DecimalException):
            continue
    if comparison:
        return {'fields': ['from', 'to', 'total_return_pct', 'replay_usd'], 'funds': comparison,
                'use': 'fund_histories 同品种收盘价重算各段约90天负回报后的每份总值。复权已含分派，勿重复相加。'
                       '只比较情景，不推定概率或可成交价。说明哪项当前风险支持所选区间，换用另一段是否改变判断。'
                       '近期下跌和更深回撤分开解释。无新证据不要把选窗差异写成市场变化。'}


def _fund_history_review(histories, valuations):
    """Find listed funds that have observations but no individual prior view."""
    from decimal import Decimal
    from .trading_accounts import COMMON_EXPOSURES

    def windows(history):
        # fund_observations already returns completed, disjoint intervals.
        return {(v['from'], v['to']): Decimal(str(v['total_return_pct']))
                for v in history.get('periods', [])}

    individual = set()
    for name, row in valuations.items():
        assets = row.get('assets') or [name]
        if len(assets) == 1:
            individual.add(assets[0])
    pending = {}
    for symbol, history in histories.items():
        if symbol in individual or not history.get('source'):
            continue
        row = select(history, 'last_session', 'source', 'close_usd', 'periods_source', 'periods_through')
        pending[symbol] = row
        periods = windows(history)
        row['periods'] = len(periods)
        for index, members in COMMON_EXPOSURES.items():
            if symbol not in members:
                continue
            for peer in members:
                if peer not in individual or peer not in histories:
                    continue
                other = histories[peer]
                source = other.get('periods_source') or other.get('source')
                if not source or source == (history.get('periods_source') or history['source']):
                    continue
                compared = windows(other)
                dates = sorted(periods.keys() & compared.keys())
                if not dates:
                    continue
                spread = [periods[date] - compared[date] for date in dates]
                row.setdefault('history_comparison', {})[peer] = {
                    'index': index, 'source': source, 'matched_periods': len(dates),
                    'from': dates[0][0], 'to': dates[-1][1],
                    'own_minus_peer_pp': {'min': str(min(spread)), 'max': str(max(spread)),
                                          'latest': str(spread[-1])}}
    return pending


def _prior_public_pairs(values):
    # Only the instrument and currency of a validated research ask survive.
    # The original book, mark and valuation can all have expired by now.
    pairs = {}
    for name, row in values.items():
        mark = row.get('reference_mark') or {}
        assets = row.get('assets')
        if (mark.get('kind') == 'PUBLIC_ASK' and mark.get('currency') in ('USDC', 'USDT')
                and isinstance(assets, list) and len(assets) == 1 and isinstance(assets[0], str)
                and re.fullmatch('[A-Z0-9]{1,28}', assets[0])):
            pairs[name] = assets[0] + mark['currency']
    return pairs


def public(context, changes):
    current = context.get('current_market') or {}
    prior = current.get('payload', {}).get('result', {})
    cycle = {}
    for key, item in context.get('theses', {}).items():
        thesis = item['thesis']
        check = (item.get('review') or {}).get('payload', {})
        cycle[key] = {'target': dec.binding(thesis), 'premise': omit(thesis['payload'], 'replaces'),
                      'latest': select(check, 'outcome', 'reason', 'observed_response', 'pending', 'assessed_at')}
    assessments = prior.get('assessments', {})
    eligibility = valuation_review(context, changes)
    values = prior.get('valuations') or {}
    histories = context.get('fund_histories') or {}
    if stress := _fund_stress(histories, context.get('market_cutoff')):
        eligibility['fund_stress'] = stress
    unpriced = _fund_history_review(histories, values)
    if unpriced:
        eligibility['funds_without_prior_valuation'] = unpriced
    # Expose the original observations separately. Recomputing the thesis
    # must not force another network request or silently adopt an old view.
    facts = {}
    for name, row in values.items():
        if name not in eligibility['reviewable']:
            case = row.get('holding_case') or {}
            facts[name] = {**select(row, 'assets', 'reference', 'thesis_keys'),
                           **select(case, 'observation')}
    # REBUILD still requires new judgements. Return only the earlier
    # operating hypotheses which survived withdrawal, outside valuation_facts.
    # These are comparisons, never current prices or new measurements.
    prior_tests = {}
    if eligibility['mode'] == 'REBUILD':
        for name, row in values.items():
            case = row.get('holding_case') or {}
            if case:
                prior_tests[name] = {'holding_case': omit(case, 'observation'),
                                     **select(row, 'holding_estimate', 'holding_bounds', 'holding_value_gap')}
    summary = {**({'prior_tests': prior_tests} if prior_tests else {}),
               **select(prior, 'scenario_sources', 'cross_market', 'conditions', 'valid_until'),
               'assessments': select(assessments, 'BTC', 'SPX', 'NDX', 'BTCUSDT-PERP'),
               'valuations': {k: _series(values[k]) for k in eligibility['reviewable']}}
    # Carry the exact edition and citations already read for this pass.
    # The prior assessment is context, not a fresh subscription/redemption.
    index = context.get('source_index') or {}
    active = (current and index.get('market') == dec.binding(current)
              and not (changes.get('expired') or changes.get('expired_inputs')))
    if active:
        if prior.get('fund_flow'):
            summary['assessments'].update(select(assessments, 'BTC_ETF'))
            summary['fund_flow'] = prior['fund_flow']
        summary.update(select(prior, 'fund_flow_window', 'rate_expectation'))
    review = context.get('review')
    if not active and review and 'rate_evidence_clocks' in review:
        # Validity may end between collecting the context and projecting it.
        from .trading_macro import rate_review
        review = {**omit(review, 'rate_evidence_clocks'), **rate_review(values, None)}
    separate = list(dec.research_paragraphs(summary['assessments'], {}))
    return {'previous': summary, 'cycle': cycle, 'review': review, 'report_timing': dec.interim_patterns(),
            **({'research_paragraphs': separate} if separate else {}),
            **({'source_index': select(index, 'market', 'macro_sources', 'fund_flow_sources',
                                       'unreadable_source_digests'),
                **select(context, 'fund_flow_basis')} if active else {}),
            'valuation_review': eligibility, 'valuation_facts': facts,
            'prior_public_pairs': _prior_public_pairs(values),
            'market_binding': dec.binding(current) if current else None,
            'other_assessments': list(omit(assessments, *summary['assessments'])),
            **select(context, 'holding_inputs', 'fund_histories', 'run_originals', 'live_books', 'regular_closes')}


def _check_estimate_scope(name, fields):
    # Check the expanded row, including a reviewed estimate. Collect these
    # independent errors before resolving drivers or a relative valuation.
    estimate = fields.get('holding_estimate')
    assets = fields.get('assets', [name])
    problems = []
    if fields.keys() & {'risk_basis', 'risk_value'}:
        problems.append('仅 OPEN_RISK 才可定价剩余风险。risk_value、risk_basis 应放在 holding_estimate 内')
    if isinstance(estimate, dict) and isinstance(assets, list):
        products = [k.strip() for k in assets if isinstance(k, str) and k.strip()]
        if products and estimate.get('asset') not in products:
            problems.append('holding_estimate.asset 须为该项实际标的（' + '、'.join(products) + '），核对计价单位')
    if problems:
        raise ValueError('。'.join(problems))
    dec.check_risk_state(fields.get('holding_case'), estimate)


def _listed_history_reference(snapshot, name, fields, at):
    """Only bind an author's exact USD comparison to its own completed stock series."""
    basis = fields.get('basis')
    if ('reference' in fields or 'reviewed' in fields or fields.get('assets', [name]) != [name]
            or not isinstance(basis, str)):
        return
    listings = (snapshot.get('bstocks') or {}).get('underlyings') or {}
    matches = []
    for token, data in snapshot.get('holding_inputs', {}).items():
        stock = data.get('underlying') or {}
        history = stock.get('historical_price') or {}
        listing = listings.get(token) or {}
        quote = history.get('price_usd')
        if (not quote or token == name or listing.get('symbol') != name or listing.get('market') != 'US'
                or stock.get('symbol') != name or stock.get('currency') != 'USD' or stock.get('regular_close')
                or stock.get('missing_close') or not stock.get('source') or not history.get('volume_conflict')
                or history.get('session') != stock.get('last_session')
                or not millis(history['as_of']) <= millis(history['received_at']) <= millis(at) < millis(history['valid_until'])):
            continue
        cited = re.escape(history['session']) + r'|上(?:一)?次常规盘|前一交易日|日线|历史收盘|前收'
        if re.search(r'(?:' + cited + r')[\s约价为在收盘:：]*' + re.escape(quote) + r'\s*(?:美元|USD\b)', basis):
            matches.append({'source': stock['source'], 'quote': quote})
    if len(matches) == 1:
        return matches[0]


def _valuation(db, run, snapshot, context, name, proposal, base):
    """Only an explicit review can carry a still-applicable per-product premise."""
    from .trading import source_available
    if not isinstance(proposal, dict):
        raise ValueError('each reviewed valuation needs an edit or an explicit confirmation')
    fields = dict(proposal)
    if reference := _listed_history_reference(snapshot, name, fields, run['known_at']):
        fields['reference'] = reference
    # Bind measurements, not the assessment. A prior price, horizon or
    # economic judgment must never be relabelled as a new one on a different day.
    if name in ('BFUSD', 'TRX'):
        from .trading_valuation import product_observations
        measured = product_observations(snapshot).get(name)
        if measured:
            quote = measured['reference']['quote']
            if (fields.get('reference') is None and fields.get('assets', [name]) == [name]
                    and isinstance(fields.get('basis'), str) and fields['basis'].strip()):
                fields['reference'] = measured['reference']
                if quote not in fields['basis']:
                    fields['basis'] = measured['day'] + ' 收盘 ' + quote + ' USDT。' + fields['basis']
            case = fields.get('holding_case')
            if isinstance(case, dict) and ('observation' not in case or
                    (case.get('state') == 'UNESTABLISHED' and case['observation'] is None)):
                # Bind an available product measurement even when the causal
                # link is uncertain. Never substitute the old holding state.
                fields['holding_case'] = {**case, 'observation': measured['observation']}
    # Bind an omitted research quote only when the author has supplied
    # a new assessment of the exact ask. Never move a reviewed-only thesis.
    price_input = context.get('driver_requests', {}).get(name, {})
    offer = price_input.get('entry') or {}
    if ('reference' not in fields and price_input.get('basis') == 'PUBLIC_ASK' and offer.get('quote')
            and (fields.get('assets') or [name]) == [name] and isinstance(fields.get('basis'), str)
            and re.search(r'(?<![\d.])' + re.escape(offer['quote']) + r'(?![\d.])', fields['basis'])):
        fields['reference'] = select(offer, 'quote', 'source')
    if 'reviewed' in fields:
        dec._text(fields.pop('reviewed'), 'reviewed (text explaining why this product premise still holds)')
        if not base:
            raise Conflict('supply the full valuation without reviewed. See work.valuation_review and work.valuation_facts')
        renew = ((context.get('review') or {}).get('replace_inputs') or {}).get(name, {})
        missing = sorted((renew.keys() & {'reference', 'holding_case', 'basis', 'price_implication', 'assessment'})
                         - fields.keys())
        if missing:
            raise Conflict(name + ' needs a new assessment including ' + ', '.join(missing))
        fields = {**_series(base), **fields}
        # A rolling history has a new receipt even when the latest cash
        # event has not changed. Only an inherited, reviewed observation
        # may use the new proof. Explicit sources must stand on their own.
        case = base.get('holding_case') or {}
        obs = case.get('observation') or {}
        assets = base.get('assets') or [name]
        if ('holding_case' not in proposal and len(assets) == 1 and fields.get('assets', assets) == assets
                and obs.get('metric') == 'amount_usd_per_share'):
            history = (snapshot.get('fund_histories') or {}).get(assets[0]) or {}
            source = history.get('periods_source') or history.get('source')
            if source and source != obs.get('source'):
                from .trading_valuation import holding_measurement
                # Recheck fund, event date, amount and unit against the raw
                # series before replacing the citation, never the thesis.
                updated = holding_measurement(db, assets, {**obs, 'source': source}, snapshot, None, run['known_at'])
                fields['holding_case'] = {**case, 'observation': updated}
        for k in ('holding_estimate', 'holding_bounds', 'holding_value_gap', 'nav_comparison', 'value_zone'):
            if fields.get(k) is None:
                fields.pop(k, None)
        if proposal.get('holding_estimate'):
            fields.pop('holding_value_gap', None)
            fields.pop('holding_bounds', None)
        if proposal.get('holding_value_gap'):
            fields.pop('holding_estimate', None)
        for key in ('holding_estimate', 'holding_bounds'):
            bound = fields.get(key) or {}
            if bound.get('valid_until') and millis(bound['valid_until']) <= millis(run['known_at']):
                raise Conflict(name + ' needs a current ' + key + ' or an explicit economic gap')
    _check_estimate_scope(name, fields)
    refs = fields.pop('evidence', [])
    if not isinstance(refs, list):
        raise ValueError('supply valuation evidence as a list')
    assets = fields.get('assets') or [name]
    for asset in assets:
        request = context['driver_requests'].get(asset)
        if not request:
            continue
        drivers = fields.get('value_drivers')
        if isinstance(drivers, dict) and drivers.get('reuse_gaps') is True:
            gaps = _reusable_gaps(base, request)
            if 'reviewed' not in proposal or not gaps or 'gaps' in drivers or drivers.get('facts'):
                raise Conflict('不能沿用旧经营缺口。仅本轮可复评且已写 reviewed、缺项相同、经营事实不变时，'
                               '方可单独用 reuse_gaps。重建时按 driver_requests.missing 逐项给 gaps 并重新估值。')
            # Never carry a quotation, assumption, multiple or prior monetary result.
            drivers = {**omit(drivers, 'reuse_gaps'), 'facts': {}, 'gaps': gaps}
        if not isinstance(drivers, dict):
            raise ValueError('Supply valuations.' + name + '.value_drivers even when reviewed. '
                             'Use driver_requests.' + asset + ' to assess current economics and the return for waiting.')
        price = request['entry']
        if 'entry' in drivers and drivers['entry'] != price:
            raise Conflict('the price or evidence changed for ' + name)
        fields['value_drivers'] = {**drivers, 'entry': price}
    # Retain only cited economic originals. A pile of past quote packets or
    # attachments on a prior decision is never carried along with the wording.
    sources = unique([*refs, *proofs(fields)])
    dec._evidence(sources, required=False)
    for ref in sources:
        if ref.get('type') == 'BLOB':
            digest = ref['digest'].removeprefix('sha256:')
            meta = db.metadata('trading.public.' + digest)
            if not meta or not source_available(db, run, digest, meta, snapshot=snapshot):
                raise Conflict(name + ' needs a new observation in place of ' + digest[:12])
    return {**fields, 'evidence': sources}


def _independent_assessments(assessments, valuations):
    # Do not silently choose between two different judgements of one product.
    result = {}
    for name, part in assessments.items():
        text = part['assessment'] if isinstance(part, dict) and set(part) == {'assessment'} else part
        if name not in valuations:
            result[name] = text
        elif not isinstance(text, str) or not text.strip() or text != valuations[name].get('assessment'):
            raise ValueError('conflicting judgement for ' + name + '. Use only valuations for the product')
    return result


def _independent_market_checks(db, run, snapshot, body):
    """Offer additional diagnostics only when expansion has already failed.

    Reuse production checks on direct claims and literal fund quotes. They
    need neither a successful operating model nor an inferred valuation.
    """
    from .trading_valuation import holding_measurement
    checks, passages = {}, {}
    findings = body.get('findings')
    if isinstance(findings, dict):
        rows = {k: findings.get(k) for k in ('opportunities', 'crosscheck')}
        markets = findings.get('markets')
        if isinstance(markets, dict):
            rows.update({'markets.' + k: v for k, v in markets.items()})
        for label, item in rows.items():
            fields = ('conclusion', 'tradeoff' if label == 'opportunities' else 'reason')
            if isinstance(item, dict) and set(item) == set(fields) and all(isinstance(item[k], str) for k in fields):
                passages['findings.' + label] = dec.finding_text(item)

    def timing():
        if issue := dec.interim_issue(passages):
            raise ValueError(issue)

    checks['findings'] = timing
    histories = snapshot.get('fund_histories') or {}
    for name, item in body['valuations'].items():
        if not isinstance(item, dict):
            continue
        assets = item.get('assets') or [name]
        case = item.get('holding_case')
        obs = case.get('observation') if isinstance(case, dict) else None
        if (isinstance(assets, list) and len(assets) == 1 and isinstance(assets[0], str)
                and assets[0] in histories and isinstance(obs, dict)
                and (set(obs) == {'source', 'quote'} or obs.get('metric') == 'amount_usd_per_share')):
            checks['valuations.' + name] = lambda a=assets, o=obs: holding_measurement(
                db, a, o, snapshot, None, run['known_at'])
    return checks


def market(db, run, params):
    """Expand a review inside the original market transaction, before any writes."""
    from . import trading, trading_brief
    snapshot = trading.material(db, run)
    if snapshot.get('market_binding'):
        raise Conflict('read the existing frozen decision for this run')
    context = trading.public_context(db, run)
    key = params['work']
    changes = trading_brief.delta(db, run, snapshot, context)
    if changes['expired'] or changes['key'] != key:
        raise Conflict('public facts or review window changed. Read trading.public with view=work')
    current = context.get('current_market')
    old = current['payload']['result'] if current else {}
    packet = omit(params, 'work')
    refs = [context['market_evidence'], *params.get('evidence', [])]
    reviews = {}
    for k, v in params.get('thesis_reviews', {}).items():
        target = old.get('theses', {}).get(k)
        if not target or ('target' in v and v['target'] != target):
            raise Conflict('cycle subject changed: ' + k)
        reviews[k] = {**v, 'target': target}
    packet['thesis_reviews'] = reviews
    if 'result' not in packet:
        if not current or 'market' in packet and packet['market'] != dec.binding(current):
            raise Conflict('reuse requires the exact current market')
        return {**packet, 'market': dec.binding(current), 'evidence': unique(refs)}
    version = current['version'] if current else 0
    if 'market' in packet or packet.get('expected_version', version) != version:
        raise Conflict('the assessment is not based on the current public decision')
    body = dict(packet['result'])
    values = body.get('valuations')
    if not isinstance(values, dict) or not values:
        raise ValueError('review each applicable product independently')
    # No implicit carry of old conditions, research notes, or execution paths.
    if body.keys() & {'scenario_sources', 'crosscheck', 'invalidation', 'value'}:
        raise ValueError('submit scenarios and findings. Derived prose is supplied by the decision service')
    prior = old.get('valuations', {})
    reviewable = valuation_review(context, changes)['reviewable']
    try:
        expanded = dec.check_fields({name: lambda k=name, value=item: _valuation(
            db, run, snapshot, context, k, value, prior[k] if k in reviewable else None)
            for name, item in values.items()})
    except ValueError as initial:
        if type(initial) not in (Conflict, ValueError):
            raise
        try:
            dec.check_fields(_independent_market_checks(db, run, snapshot, body))
        except ValueError as independent:
            if type(independent) not in (Conflict, ValueError):
                raise
            category = Conflict if Conflict in (type(initial), type(independent)) else ValueError
            raise category(str(initial) + ' / ' + str(independent)) from initial
        raise
    body['valuations'] = expanded
    if isinstance(body.get('assessments'), dict):
        body['assessments'] = _independent_assessments(body['assessments'], expanded)
    refs.extend(proofs(body))
    return {**packet, 'result': body, 'expected_version': version, 'evidence': unique(refs)}


def _previous(record):
    payload = (record or {}).get('payload') or {}
    result = payload.get('result') or {}
    if not result:
        return None
    previous = select(result, 'decision', 'amount', 'reason', 'risk', 'opportunity_cost', 'valid_until',
                      'conditions', 'planned_date', 'gap', 'invalidation')
    if result.get('unranked_comparison'):
        # Expose the reasoning for reappraisal, not old executable quotes.
        previous['comparisons'] = result['comparisons']
        previous['unranked_comparison'] = select(result['unranked_comparison'], 'holding_period', 'horizon',
                                                 'switch_when', 'gap', 'partial_gap', 'branches', 'timing')
    if result.get('comparison_at_price'):
        previous['comparison_at_price'] = select(result['comparison_at_price'], 'holding_period', 'horizon',
                                                  'switch_when', 'branches', 'checkpoint', 'timing')
        previous['runner_up_amount'] = result.get('runner_up_amount')
        previous['currency'] = (payload.get('policy') or {}).get('currency')
    return previous


def personal(context, snapshot, *, at=None):
    """One copy of common wallet, payment and exposure facts, never a new account total."""
    from .trading_proportional import PRODUCT_EVIDENCE, capital, required_clauses
    from .trading_portfolio import CHOICE_FIELDS
    members = {}
    policy_set = context['policies']
    current = context['current']
    portfolio = context.get('portfolio')
    holdings = context.get('spot_holdings') or {}
    groups, plans, funds = {}, {}, {}
    reserves = {}
    for subject, policy in policy_set.items():
        row = current.get(subject)
        members[subject] = {'subject': subject, 'expected_version': row['version'] if row else 0,
                            'policy_basis': policy['basis'], 'account_basis': (policy.get('account_view') or {}).get('basis'),
                            'previous': _previous(row)}
        if policy['kind'] == 'MONTHLY' and at:
            # No evidence list survives _series. Resolve the scope on the full frozen inputs.
            selected = dec.basket_valuations(context['market_inputs'], policy)
            if gap := dec.spot_coverage_gap(subject, policy, selected, at=at):
                members[subject]['valuation_gap'] = gap
        plans[subject] = omit(policy, 'planning_funds', 'account_view', 'prior_topup', 'fund_asks')
        if policy.get('planning_funds'):
            view = omit(policy['planning_funds'], 'cost_account')
            # Project the dated reserve from the same account and policy before any
            # discretionary choice. Orders and the post-buy floor still belong to pricing.
            if at and policy.get('kind') == 'TOPUP' and 'reserve_periods' in (view.get('pool') or {}):
                cash, _ = capital(view, {}, at)
                clauses = required_clauses({'cash': cash, 'groups': {}})
                if clauses:
                    reserves[subject] = clauses
            if not funds:
                funds = view
            elif funds != view:
                plans[subject]['planning_funds'] = view
        if policy.get('prior_topup'):
            topup = policy['prior_topup']
            groups = {**omit(topup, 'groups'), 'groups': {
                name: {**select(value, 'decision', 'amount', 'reason', 'watch', 'economics', 'order'),
                       'decisive_source': ((value['recovery'].get('basis') or {}).get('source')
                                           if (value.get('recovery') or {}).get('assessment') else None)}
                for name, value in topup.get('groups', {}).items()}}
    hedge = context['hedge_advice']
    advice = dict(hedge)
    if hedge.get('policy'):
        from .trading_policy import POSITION_SUBJECT
        from .trading_decisions import position_options
        policy = hedge['policy']
        _, _, feasible = position_options(policy.get('account_view') or {}, original=True)
        advice['directions'] = sorted(feasible)
        advice.update(subject=POSITION_SUBJECT,
                      expected_version=(hedge.get('current') or {}).get('version', 0), policy_basis=policy['basis'],
                      policy=omit(policy, 'account_view'),
                      account=omit(policy.get('account_view') or {}, 'accounts', 'holdings'))
    values = context['market_inputs']
    selected = {k: v for k, v in values.items() if not k.startswith(('valuation/', 'assessment/')) or
                k in ('assessment/BTC', 'assessment/SPX', 'assessment/NDX', 'assessment/BTCUSDT-PERP')}
    # Public condition ids alone cannot authorize a personal linkage. Expose
    # the exact valuation key, live clocks and review state used by adoption.
    selected.update({k: {**_series(v), **select(v, 'conditions', 'thesis_refs', 'reference_mark', 'planning_mark', 'historical_comparison', 'value_drivers', 'risk_change')}
                     for k, v in values.items() if k.startswith('valuation/')})
    account = context.get('account_snapshot') or {}
    holding = {**select(holdings, 'open_questions', 'repair_due', 'decision_reviews', 'comparison_review', 'economic_exits', 'release_tests', 'conflict_evidence', 'snapshot', 'basis', 'assets', 'native_spot', 'accounts', 'forward_scenarios', 'assessment_scope', 'sale_capacity'),
               'holdings': {asset: omit(row, 'acquisition_cost') for asset, row in holdings.get('holdings', {}).items()}}
    costs = account.get('cost_account') or {}
    return {'members': members, 'expected_version': (portfolio or {}).get('version', 0),
            'report_timing': {**dec.interim_patterns(), 'choices': list(CHOICE_FIELDS)},
            **({'reserve_review': reserves} if reserves else {}),
            'market': context['market'], 'evidence': [{'type': 'BLOB', 'digest': snapshot['market']}],
            'market_inputs': selected, 'market_keys': list(values),
            'market_valid_until': context.get('market_valid_until'),
            'previous_available': {'members': [k for k, member in members.items() if member['previous']],
                                   'hedge': bool((advice.get('current') or {}).get('payload')),
                                   'portfolio': bool((portfolio or {}).get('payload'))},
            'policies': plans, 'planning_funds': funds, 'prior_topup': groups, 'hedge': advice, 'spot': holding,
            'account': select(account, 'reference', 'scopes', 'evidence_checks', 'account_window_start',
                              'position_owner', 'trading_bots_refresh', 'valuation_marks'),
            'cost_account': omit(costs, 'positions'), 'review': context['review'],
            'prior_topup_sources': context.get('prior_topup_sources', {}),
            'comparison_basis': context.get('comparison_basis'),
            'previous_choice': (portfolio or {}).get('payload', {}).get('choice'),
            'displayed_topup': context.get('displayed_topup'),
            **({'product_evidence': PRODUCT_EVIDENCE} if any(p.get('kind') == 'TOPUP' for p in policy_set.values()) else {}),
            **select(context, 'spot_comparisons', 'entry_screens', 'product_observations', 'fund_quote_groups',
                     'equity_references', 'cloud_reviews', 'closed_review_sources', 'scenario_review', 'cycle_evidence')}
