"""Decision checks shared by the live portfolio, the next review and retrospective acceptance.

No order is inferred here. The decision maker ranks the alternatives. These
checks keep a missing observation from silently becoming the recommendation.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import re

from .codec import Conflict, millis, utc
from . import trading_decisions as dec


def economic_exits(view, snapshot, at):
    """Mark an existing exposure and an explicit competing use, not a sale receipt.

    An eligible margin balance and an earn position are distinct economic
    uses. A quote does not establish release, redemption, title or a fill.
    """
    from .trading_portfolio import _observed_position
    x = {}
    for asset, routes in view.get('sale_capacity', {}).items():
        wallets = routes.get('non_spot', {})
        if not wallets or asset not in view.get('holdings', {}):
            continue
        position = _observed_position(view, asset, at=at, size_only=True)
        if not position:
            continue
        qty, mark = Decimal(position['quantity']), Decimal(position['price_usd'])
        if qty <= 0 or mark <= 0:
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
        if fees:
            base['release_at_mark'] = fees
        costs = (view.get('risk_account') or {}).get('cost_account') or {}
        rewards = {kind: data['original'][asset] for kind, data in (costs.get('booked_cash_results') or {}).items()
                   if kind.startswith('Simple Earn ') and asset in (data.get('original') or {})}
        if rewards:
            base['booked_units'] = rewards
            base['reward_windows'] = costs.get('flexible_reward_windows', [])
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
        if asset == 'BFUSD' and (wallets.get('margin') or {}).get('eligible') is True:
            reward = (costs.get('booked_cash_results') or {}).get('BFUSD Daily Reward')
            if reward:
                observation['booked_reward'] = {k: reward[k] for k in ('first_at', 'original') if k in reward}
            observation.update(below_par_days=series.get('below_par_days'),
                               mark_to_par_usd=dec._amount_text(qty * (1 - mark)))
        elif asset == 'TRX' and wallets.get('earn'):
            supply = inputs.get('net_issuance') or {}
            if supply.get('day') != series['day'] or not supply.get('source') or not supply.get('issuance_90d'):
                x[asset] = base
                continue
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


def conditional_preference(group):
    # A tested size alone does not establish a preference.
    return (group.get('recovery', {}).get('conditional') and
            group.get('economics', {}).get('direction_basis') == 'CONDITIONAL_ENTRY')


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
        case = value.get('holding_case') or {}
        obs = case.get('observation') or {}
        if case.get('state') in ('INTACT', 'OPEN_RISK', 'IMPAIRED'):
            add(asset, 'holding', obs.get('quote'), 'ORIGINAL', obs.get('source'), None)
        drivers = value.get('value_drivers') or {}
        for name, fact in (drivers.get('facts') or {}).items():
            if fact.get('known_at') and millis(fact['known_at']) <= millis(at):
                if fact.get('basis') == 'HISTORICAL_CONVERSION_UNIT':
                    continue  # A disclosed denomination alone supports neither side.
                add(asset, name, fact.get('value'), fact.get('unit'), fact.get('source'),
                    fact.get('period_end') or fact.get('observed_at'))
        op = drivers.get('operating_test') or {}
        if not op.get('known_at') or millis(op['known_at']) > millis(at):
            continue
        day = op.get('period_end')
        if not day or day > utc(at).date().isoformat():
            continue
        add(asset, 'change_pct', op.get('change_pct'), 'PERCENT', op.get('source'), day)
        statement = op.get('statement') or {}
        for field in ('cash', 'bank_debt', 'operating_outflow', 'receivables_net_change',
                      'revenue', 'adjusted_net_loss'):
            add(asset, field, op.get(field, statement.get(field)), op.get('unit'), op.get('source'), day)
    for asset, terms in view.get('economic_exits', {}).items():
        obs = terms.get('observation') or {}
        day = obs.get('day')
        if day and day < utc(at).date().isoformat():
            add(asset, 'below_par_days', obs.get('below_par_days'), 'DAYS_90', obs.get('source'), day, held=True)
            add(asset, 'issuance_90d_net_over_stock_pct', obs.get('issuance_90d_net_over_stock_pct'),
                'PERCENT', (obs.get('supply') or {}).get('source'), day, held=True)
        reward = obs.get('booked_reward') or {}
        if reward.get('first_at') and millis(reward['first_at']) <= millis(at):
            add(asset, 'booked_reward', (reward.get('original') or {}).get(asset), asset,
                view.get('snapshot'), {'since': reward['first_at']}, held=True)
        if terms.get('booked_units') and terms.get('reward_windows'):
            add(asset, 'booked_units', terms['booked_units'], asset,
                view.get('snapshot'), terms['reward_windows'], held=True)
    return facts


def _conflict(check, path, assets, evidence):
    """Bind both sides to actual, in-scope observations or isolate a real lack of data."""
    conflict = check.get('conflict') or {}
    balance = _text(conflict.get('balance'))
    previous = {_text(check.get(k)) for k in ('tested', 'countercase', 'flip', 'next')}
    previous.update(_text((check.get('if_clear') or {}).get(k)) for k in ('more', 'less'))
    if not balance or balance in previous:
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
                'available': {k: allowed[k]['proof'] for k in sorted(focus)}}
    if (not all(_text(r) and r in allowed for r in refs) or refs[0] == refs[1]
            or not set(refs).intersection(focus)):
        return None
    return {k: allowed[k]['proof'] for k in refs}


def issues(portfolio, members, *, at=None, observations=None):
    """Also read earlier methods without treating their sequence numbers as acceptance."""
    errors = []
    decisions, risk_choices = {}, {}
    for subject, payload in members.items():
        data = payload['result']
        if payload['policy']['kind'] == 'MONTHLY':
            decisions[subject] = data
            risk_choices['monthly/' + subject] = data.get('comparison_at_price') or {}
        elif payload['policy']['kind'] == 'TOPUP':
            for name, group in data.get('topup', {}).get('groups', {}).items():
                risk_choices['topup/' + name] = group.get('recovery') or {}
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
            if all(reasons):
                reused.setdefault(reasons, []).append(name)
    for names in reused.values():
        if len(names) > 1:
            errors.append('、'.join(names) + ' 完整复用了同一风险取舍。按各自期限、增量敞口与最强备选重评')
    challenges = {}
    for name, item in portfolio.get('spot_discipline', {}).get('assessments', {}).items():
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
            if not grounded:
                errors.append(key + ' 未说明两项现有经济事实为何相抵、改小金额或附条件仍不能排序。先比较有据首选，'
                              '仅实质冲突填 exception.conflict={more,less,balance}，两边分别引本组实测键')
            elif check['conflict'].get('balance'):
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
            if key.startswith('holding/') and not row.get('exit_test'):
                errors.append(key + ' 缺同量有利退出与持有的比较或实际覆盖缺口')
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


def exception(row, assets, at, end, *, path):
    """A known temporary market closure is not an investment exception."""
    item = row.get('exception')
    if not valid_check(item, assets):
        raise Conflict(path + ' 如确实无法排序，给 exception={asset,issue:VALUE/RIGHTS/PRINCIPAL/EXPOSURE/CONFLICT,'
                       'tested,countercase,flip,next,review_at}。先核可得原件和替代估值，说明相反选择怎样成立、'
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
                             for k in ('more', 'less', 'balance', 'missing', 'alternative')
                             if _text(item['conflict'].get(k))}
    if _text(item.get('outcome')):
        check['outcome'] = item['outcome'].strip()
    if item.get('event_at') is not None:
        if not _text(item.get('event_basis')) or millis(item['event_at']) <= millis(at):
            raise Conflict(path + ' 仅有确切开放或披露依据才登记未来事件，已到期直接复核')
        check.update(event_at=item['event_at'], event_basis=item['event_basis'].strip())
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


def _new_sample(current, periods):
    if not current:
        return False
    if not periods:
        return True
    last = periods[-1]
    if current[0] != last[0] or current[1] <= last[2]:
        return False
    return current[0] != 'RECONCILED_HOLDING' or current[3] != last[3]


def follow_up(portfolio, members, previous, market, view, at, *, observations=None):
    prior = (previous or {}).get('decision_review', {})
    pending, errors = {}, []
    for key, row, assets in _exception_rows(portfolio, members):
        ex = row['exception']
        old = prior.get(key) or {}
        if old.get('asset') != ex['asset'] or old.get('issue') != ex['issue']:
            old = {}
        current = _opportunity(ex, market, view, at)
        periods = list(old.get('periods', []))
        changed = _new_sample(current, periods)
        if changed:
            periods = [*periods[-1:], current]
        event = old.get('event_at')
        event_due = bool(event and millis(event) <= millis(at))
        due = bool(old and (millis(old['review_at']) <= millis(at) or event_due))
        before_event = bool(event and not event_due)
        switched = False
        if old and changed and _text(ex['tested']) == _text(old['tested']):
            errors.append(key + ' 新核验机会已到。核原问题的实际结果，再写本次比较，不能顺延旧理由')
        if due and not changed and (event_due or not before_event) and not _text(ex.get('outcome')):
            errors.append(key + ' 已到复核时间，用 exception.outcome 写本次原来源核查结果，勿顺延旧结论')
        # A missed resolution checkpoint is a process signal, never a new
        # piece of market evidence. Scheduled non-disclosure is not a miss.
        no_progress = 0 if changed else old.get('without_progress', 0)
        # A new plan of investigation is not a new observation. Rewording
        # the next step must not erase missed checkpoints or count as evidence.
        if due and not changed and not before_event:
            no_progress += 1
        if len(periods) >= 2 and changed:
            if _text(ex['next']) == _text(old['next']):
                errors.append(key + ' 两次独立有效核验仍未解决，改用新来源或不同分析方法')
            switched = True
        # Reusing the same evidence may bring a review forward, never push it out.
        check = dict(ex)
        if observations is not None:
            check['observations'] = _conflict(ex, key, assets, observations)
        if old and not (due or changed):
            check['review_at'] = min(ex['review_at'], old['review_at'], key=millis)
        if before_event and not changed and (not ex.get('event_at') or millis(ex['event_at']) > millis(event)):
            check.update(event_at=event, event_basis=old['event_basis'])
        if check.get('event_at'):
            check['review_at'] = min(check['event_at'], check['review_at'], key=millis)
        pending[key] = {**check, 'periods': periods, 'first_seen': old.get('first_seen', at),
                        'without_progress': no_progress, 'investigate_process': no_progress >= 2,
                        'second_observation': switched, 'method_changed': switched or bool(old.get('method_changed'))}
    if errors:
        raise Conflict('。'.join(errors))
    return pending


def next_reviews(previous, market, view, at):
    result = {}
    for key, check in previous.get('decision_review', {}).items():
        current = _opportunity(check, market, view, at)
        prior = check.get('periods')
        fresh = _new_sample(current, prior)
        due = millis(check['review_at']) <= millis(at)
        action = ('CHANGE_METHOD' if fresh and prior else 'RECHECK' if fresh else
                  'DIAGNOSE' if check.get('investigate_process') else
                  'SCHEDULED' if check.get('event_at') and millis(check['event_at']) > millis(at) else
                  'RECHECK' if due else 'REUSE_UNLESS_CHANGED')
        result[key] = {k: check[k] for k in ('asset', 'issue', 'tested', 'flip', 'next', 'review_at',
                                             'outcome', 'event_at', 'event_basis', 'without_progress') if k in check}
        if not check.get('observations'):
            result[key]['reassess'] = '缺已核正反依据，本轮先重新选经济首选，不沿用旧未决'
            if action == 'REUSE_UNLESS_CHANGED':
                action = 'REASSESS'
        result[key]['action'] = action
        if fresh:
            result[key]['new_observation'] = True
        elif due and action != 'SCHEDULED':
            result[key]['required_if_unresolved'] = 'exception.outcome'
    return result


def risk_tradeoff(raw, terms, weights, currency, amount, anchor, at):
    """A voluntary exposure comparison, never permission to purchase or proof of a net loss.

    Test the marginal capital at frozen common-horizon marks. If a leg is
    missing, show the return *required* for that part, not an assumed zero.
    """
    from .trading_comparison import monthly_paths, planning_scenarios
    if not isinstance(raw, dict) or not isinstance(anchor, dict):
        raise ValueError('risk_tradeoff requires a frozen valuation and a comparison of the marginal exposure')
    policy = {'currency': currency, 'inputs': {'weights': weights}}
    quantity = dec._amount_text(Decimal(amount))
    if Decimal(quantity) <= 0:
        raise ValueError('compare a positive amount of incremental risk')
    paths = monthly_paths(weights, quantity, {'amount': quantity})
    screen = planning_scenarios(policy, terms, paths, at)
    driver = anchor['source']
    leg = next((v for v in screen.get('legs', {}).values() if v['valuation'] == driver), None)
    source = terms.get(driver) or {}
    state = source.get('holding_case') or {}
    if (not leg or not state.get('observation') or state.get('state') != 'OPEN_RISK'
            or not source.get('price_implication') or anchor.get('quote') != source.get('assessment')
            or 'gross_pct' not in leg or Decimal(leg['gross_pct']['adverse']) >= 0):
        raise Conflict('cite one priced constituent with an observed OPEN_RISK and a measured adverse loss')
    measured = screen.get('by_amount', {}).get(quantity)
    if not measured or Decimal(measured['adverse']['covered_change']) >= 0:
        raise Conflict('test the actual marginal exposure on one horizon, with a loss in the covered stress case')
    # A risk preference is the author's decision under these numbers, not an
    # automatic trigger based on a ratio or an invented probability.
    answers = {k: dec._text(raw.get(k), 'risk_tradeoff.' + k) for k in
               ('why', 'countercase', 'flip')}
    if len({_text(x) for x in (*answers.values(), anchor['quote'])}) != 4:
        raise Conflict('distinguish the cost of risk, the strongest upside for a small entry and when that wins')
    if screen['unpriced']:
        answers['residual'] = dec._text(raw.get('residual'),
            'compare the unpriced share at its break-even return, and explain why the measured risk still dominates')
        if _text(answers['residual']) in {_text(v) for v in (answers['why'], answers['countercase'], answers['flip'])}:
            raise Conflict('test whether the unpriced component could overcome the measured drawback')
    return {**answers, 'source': driver, 'amount': quantity, 'currency': currency,
            'basis': screen['basis'], 'period': screen['period'], 'covered_weight_pct': screen['covered_weight_pct'],
            'unpriced': screen['unpriced'], 'comparison': measured}


def small_entry_test(result, terms, cases, at):
    from .trading_comparison import monthly_paths, planning_scenarios, marginal_test
    small = min(cases, key=lambda c: Decimal(c['amount'])) if cases else None
    amount = small['amount'] if small else '100'
    policy = {'currency': result['currency'], 'inputs': {'weights': result['weights']}}
    paths = monthly_paths(result['weights'], amount, {'amount': amount})
    study = planning_scenarios(policy, terms, paths, at)
    return {**marginal_test(study, amount), 'unit_only': not small,
            **({'pct': small['pct']} if small else {})}


def topup_tradeoff(row, result, terms, cases, at):
    """Match the alternative to a tested small lot, or show unit economics only."""
    raw = row['recovery']
    if 'risk_tradeoff' not in raw:
        return
    review = result['recovery']
    if result['decision'] != 'WAIT' or review['stance'] not in ('WAIT_PRICE', 'WAIT_EVIDENCE', 'REVALUE'):
        raise Conflict('a risk comparison can support a deliberate wait, not a purchase, pause or unresolved direction')
    if cases:
        pct = dec._decimal(raw.get('alternative_pct'), 'competing small tranche')
        candidate = next((c for c in cases if Decimal(c['pct']) == pct), None)
        if not candidate:
            raise Conflict('select an observed alternative_pct to test the incremental exposure')
        amount = candidate['amount']
    else:
        # In a closed market compare per 100 of capital. This is a return
        # normalization, not a tradable or suggested size.
        amount = '100'
    comparison = risk_tradeoff(raw['risk_tradeoff'], terms, result['weights'], result['currency'],
                               amount, review.get('basis'), at)
    comparison['unit_only'] = not cases
    review['risk_tradeoff'] = comparison


def risk_text(study):
    r = study['comparison']
    amount, currency = study['amount'], study['currency']
    base, stress = r['base'], r['adverse']
    unit = '每 ' if study.get('unit_only') else '比较首批 '
    result = (f"{unit}{amount} {currency}，按冻结参考价与固定汇率，"
              f"可估部分费前基础 {Decimal(base['covered_change']):+.2f}、"
              f"压力 {Decimal(stress['covered_change']):+.2f} {currency}。")
    if study['unpriced']:
        result += ('、'.join(study['unpriced']) + ' 合计在压力情景下需回报 '
                   + f"{Decimal(stress['unpriced_break_even_pct']):+.2f}% 才能让整组打平。")
    return result
