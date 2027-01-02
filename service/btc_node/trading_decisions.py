"""Decisions and their subsequent reviews, stored by their business subject.

The service owns the transaction, the frozen run context, and the selection of
the applicable policy and evidence. This module owns decision applicability.
"""
from __future__ import annotations

import re
import unicodedata
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import trading_fund_flows
from .codec import Conflict, encode, identity, millis, utc
from .contracts import CONDITION_OUTCOMES
from .entities import Entities, key as entity_key
from .trading_accounts import MAIN_POSITION_SOURCES, STABLECOINS
from .trading_policy import POSITION_SUBJECT


MARKET_PREFIX = 'trading/market/'
PERSONAL_PREFIX = 'trading/personal/'
REVIEW_PREFIX = 'trading/review/'
PRICE_BASELINE_DIRECTIONAL = 'PRICE_BASELINE_DIRECTIONAL'
CONTRACT_DIRECTIONAL = 'CONTRACT_DIRECTIONAL'
ALLOCATION_METHOD = 'PORTFOLIO_VALUE_AND_EXECUTION_V20'
MARKET_METHOD = 'BOUNDED_DRIVER_VALUATION_V5'
SHORT_REVIEW = 'BINANCE_SPOT_HEDGE_ADVICE'
SHORT_DIRECTIONS = {'INCREASE', 'KEEP', 'REDUCE'}
POSITION_ACTIONS = {'KEEP', 'REDUCE', 'EXIT'}
CHOICES = {
    'MONTHLY': {'CONTINUE', 'DEFER', 'SKIP', 'UNRESOLVED'},
    'OPPORTUNITY': {'PARTICIPATE', 'WAIT', 'AVOID', 'UNRESOLVED'},
    'TOPUP': {'WAIT', 'BUY', 'UNRESOLVED'},
    'POSITION': POSITION_ACTIONS | {'INCREASE', 'HEDGE', 'NO_POSITION', 'UNRESOLVED'},
}
OUTCOMES = frozenset(CONDITION_OUTCOMES)


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + ' is required')
    return value.strip()


def _object_id(prefix, subject):
    name = _text(subject, 'decision subject')
    if len(name) > 240 or name != subject:
        raise ValueError('invalid decision subject')
    return prefix + name


def _time(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(label + ' requires a timezone-qualified time')
    return millis(value)


def _decimal(value, label, *, signed=False):
    if type(value) not in {str, int, float}:
        raise ValueError(label + ' requires an amount')
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(label + ' requires an amount') from exc
    if not amount.is_finite() or (not signed and amount < 0):
        raise ValueError(label + (' requires a finite amount' if signed else ' requires a finite nonnegative amount'))
    return amount


def _amount_text(amount):
    if amount == 0:
        return '0'
    # Expanding very large exponents would allocate memory proportional to the
    # exponent, not the input. Scientific form is lossless in those cases.
    if abs(amount.adjusted()) > 30:
        return str(amount)
    value = format(amount, 'f')
    return value.rstrip('0').rstrip('.') if '.' in value else value


def _evidence(value, *, required=True):
    if not isinstance(value, list) or (required and not value):
        raise ValueError('decision or factual review requires frozen evidence')
    fields = {
        'OBSERVATION': {'product', 'series', 'item_key', 'observation_key'},
        'ENTITY': {'kind', 'object_id', 'version', 'digest'},
        'BLOB': {'digest'},
    }
    for i, reference in enumerate(value):
        kind = reference.get('type') if isinstance(reference, dict) else None
        if not isinstance(kind, str) or kind not in fields:
            raise ValueError(f'evidence[{i}] needs type BLOB, ENTITY or OBSERVATION, not a bare binding')
        for name in sorted(fields[kind]):
            field = reference.get(name)
            if not ((isinstance(field, str) and field.strip()) or
                    (name == 'version' and type(field) is int and field > 0)):
                raise ValueError(f'evidence[{i}] needs the exact frozen {name}')
        if kind in ('BLOB', 'ENTITY'):
            digest = reference['digest']
            if kind == 'BLOB':
                digest = digest.removeprefix('sha256:')
            if not re.fullmatch(r'[0-9a-f]{64}', digest):
                raise ValueError(f'evidence[{i}].digest is malformed. Take the full {kind} reference '
                                 'from the current receipt instead of copying the digest')
    return value


def _condition_reference(value):
    if not isinstance(value, dict) or set(value) != {'target', 'condition_id', 'reason'}:
        raise ValueError('a condition transition needs its original target, condition_id and reason')
    if not isinstance(value['target'], dict) or set(value['target']) != {'kind', 'object_id', 'version', 'digest'}:
        raise ValueError('a condition transition needs an exact decision reference')
    return {'target': value['target'], 'condition_id': _text(value['condition_id'], 'prior condition identity'),
            'reason': _text(value['reason'], 'condition transition reason')}


def live_window(condition, at):
    """Only a prospectively bounded observation can generate follow-up work."""
    close = condition.get('close_at')
    return bool(close and condition.get('observation_end') and millis(at) < millis(close))


def _conditions(values, *, valid_until, personal=False, allow_empty=False):
    if not isinstance(values, list) or (not values and not allow_empty):
        raise ValueError('a decision needs a testable review condition')
    ids, observed = set(), set()
    conditions = []
    for value in values:
        if not isinstance(value, dict):
            raise ValueError('a review condition needs an identity, criterion and time')
        condition_id = _text(value.get('id'), 'condition identity')
        review_at = _time(value.get('review_at'), 'condition review time')
        if condition_id in ids or review_at > valid_until:
            raise ValueError('review conditions need unique identities and times within the decision horizon')
        ids.add(condition_id)
        condition = {'id': condition_id, 'criterion': _text(value.get('criterion'), 'review criterion'),
                     'review_at': value['review_at']}
        if personal:
            condition['review_of'] = _text(value.get('review_of'), 'review_of for personal condition ' + condition_id)
            if 'market_condition' in value:
                condition['market_condition'] = value['market_condition']
        end = _time(value.get('observation_end'), 'last qualifying observation')
        close = _time(value.get('close_at'), 'final useful check')
        if review_at >= close or end > close:
            raise ValueError('review_at must precede close_at and observation_end cannot be later than close_at')
        subject = (condition.get('review_of'), ' '.join(condition['criterion'].split()), end)
        if subject in observed:
            raise ValueError('use one condition id for the same decision, fact and observation window')
        observed.add(subject)
        condition.update(observation_end=value['observation_end'], close_at=value['close_at'])
        if 'predecessor' in value:
            condition['predecessor'] = _condition_reference(value['predecessor'])
        conditions.append(condition)
    return conditions


def _horizon(result, run, *, personal=False, allow_empty=False):
    cutoff = _time(run.get('known_at'), 'frozen knowledge cutoff')
    expiry = _time(result.get('valid_until'), 'decision expiry')
    if expiry <= cutoff or expiry <= millis():
        raise ValueError('a new decision must have a future expiry')
    horizon = {'valid_until': result['valid_until'],
               'conditions': _conditions(result.get('conditions'), valid_until=expiry,
                                         personal=personal, allow_empty=allow_empty)}
    if any(millis(item['close_at']) <= max(cutoff, millis()) for item in horizon['conditions']):
        raise Conflict('a closed observation cannot enter a new decision')
    if 'retired_conditions' in result:
        if not isinstance(result['retired_conditions'], list):
            raise ValueError('retired conditions must be a list of original conditions and reasons')
        horizon['retired_conditions'] = [_condition_reference(item) for item in result['retired_conditions']]
    return horizon


def analysis_view(record, at):
    """A scoped read model. Binding and source digest always identify the original, unchanged record."""
    if not record or not isinstance(record.get('payload'), dict):
        return record
    from .retention import live_links
    payload = live_links(record, millis(at))['payload']
    # A portfolio stores its market summary directly, without a result
    # wrapper. Its old comparison and review links expire all the same.
    if not isinstance(payload.get('result'), dict):
        return {**record, 'payload': payload} if record.get('kind') == 'PLAN' else record
    result = dict(payload['result'])
    if record.get('kind') == 'DECISION' and result.get('assessments'):
        result['assessments'] = trading_fund_flows.usable_assessments(result)
    ids = {c['id'] for c in result.get('conditions', ())}
    def active(value):
        if isinstance(value, dict):
            return {k: ([cid for cid in v if cid in ids] if k == 'condition_ids' and isinstance(v, list)
                        else active(v)) for k, v in value.items() if k != 'retired_conditions'}
        if isinstance(value, list):
            return [active(v) for v in value]
        return value
    payload['result'] = active(result)
    if 'market_inputs' in payload:
        cleaned = {}
        for k,v in payload['market_inputs'].items():
            if isinstance(v, dict) and isinstance(v.get('conditions'), dict):
                v = {**v, 'conditions': {cid: c for cid,c in v['conditions'].items() if live_window(c, at)}}
            cleaned[k] = v
        payload['market_inputs'] = cleaned
    return {**record, 'payload': payload}


def current_market(database, subject, *, as_of=None):
    return Entities(database).get('DECISION', _object_id(MARKET_PREFIX, subject), as_of=as_of)


def current_decision(database, subject, *, as_of=None):
    return Entities(database).get('PLAN', _object_id(PERSONAL_PREFIX, subject), as_of=as_of)


def binding(record):
    return {key: record[key] for key in ('kind', 'object_id', 'version', 'digest')}


def _bound_record(objects, reference, *, current=False):
    if not isinstance(reference, dict):
        raise ValueError('an exact trading decision reference is required')
    kind, object_id = reference.get('kind'), reference.get('object_id')
    prefixes = {'DECISION': MARKET_PREFIX, 'PLAN': PERSONAL_PREFIX}
    if (kind not in prefixes or not isinstance(object_id, str) or not object_id.startswith(prefixes[kind])
            or type(reference.get('version')) is not int or not isinstance(reference.get('digest'), str)):
        raise ValueError('invalid trading decision reference')
    record = objects.get(kind, object_id, version=None if current else reference['version'])
    if (record is None or any(record[key] != reference[key] for key in ('version', 'digest'))
            or (current and not record['active'])):
        raise Conflict('bound trading decision does not match its saved record')
    return record


# These refer to the investor's execution, as distinct from publicly observed order flow.
_ACCOUNT_PREMISE = re.compile(
    r'(?:原(?:有)?(?:空单|仓位|持仓|单)|该笔空单)(?:若|如|如果|是否|尚|仍|还)*(?:在仓|仍在|还在|持有|已平|存在)'
    r'|(?:若|如|如果|假如|假设|倘若)[^，。；\n]{0,8}(?:原单|原空单|原仓|该笔仓位)(?:尚|仍|还|已|未|在)'
    r'|(?:若|如|如果|是否|你|您|用户|首批|第一批|上批|上一笔|首笔|前一批|前次|上次建议)(?:你|您|已|未|尚未|已经|仍未|仅|部分|全部|完全|经|做了|曾|还没|尚无){1,5}'
    r'(?:执行|采纳|操作|回补|成交|买入|卖出|下单|平仓|减仓|减持|加仓|做|买|卖)'
    r'|(?:若|如果|假设|倘若|如)(?:你|您|用户|当前|目前|原本|仍然|仍|还|尚)*(?:有仓|无仓|空仓|持有该合约|持有原单)'
    r'|是否(?:已经|已|部分|全部)?(?:执行|采纳|回补|买入|卖出|成交|平仓)|(?:已执行|未执行|部分执行)(?:者|的用户|的话|则|时)'
    r'|(?:实际(?:在仓|仓位|持仓)|(?:确认|核实)(?:您的|你的|实际|当前)?(?:余仓|剩余仓位|剩余张数)|(?:您的|你的|用户的)(?:执行情况|成交情况))'
    r"|\b(?:if|unless|assuming|whether)\s+(?:(?:you|the investor)\s+(?:have\s+|had\s+|already\s+|not\s+|partially\s+)*(?:bought|sold|filled|executed|covered|accepted|declined|still hold)"
    r"|(?:the |your |original |first |prior |short |hedge |position |tranche |order |is |was |remains |has |been |not |already |partially |still )+(?:open|closed|held|filled|covered|executed))\b",
    re.IGNORECASE)


_ORIGINAL_SHORT = r'(?:主账户的?)?原(?:有)?\s*(?:BTCUSDT\s*)?(?:保护性?)?(?:空单|空仓|仓位|仓|单)'
_SHORT_SCOPE = re.compile(
    r'(?:若|如果|如)' + _ORIGINAL_SHORT + r'(?:仍在|尚在|还在|仍存续)|'
    + _ORIGINAL_SHORT + r'(?:若|如|如果)(?:仍在|尚在|还在|仍存续)|'
    + r'以' + _ORIGINAL_SHORT + r'(?:仍在|尚在|还在|仍存续)为前提', re.I)


def account_premise(value, *, measured=False, allow_position_scope=True):
    if isinstance(value, str):
        text = unicodedata.normalize('NFKC', value)
        if _SHORT_SCOPE.search(text):
            if not allow_position_scope:
                return True
            text = _SHORT_SCOPE.sub('', text)
        if measured:
            text = re.sub(r'实际(?=持仓|仓位)', '', text)
        return bool(_ACCOUNT_PREMISE.search(text))
    if isinstance(value, dict):
        return any(account_premise(v, measured=measured, allow_position_scope=allow_position_scope and k not in
                                   {'conditions', 'criterion', 'reassess_when', 'switch_when', 'plan_steps'})
                   for k, v in value.items() if k not in {'source', 'target', 'quote', 'id'})
    return isinstance(value, (list, tuple)) and any(
        account_premise(v, measured=measured, allow_position_scope=allow_position_scope) for v in value)


def require_economic_reason(value, *, measured=False, allow_position_scope=True):
    if account_premise(value, measured=measured, allow_position_scope=allow_position_scope):
        raise ValueError('base the recommendation and every review condition on policy and public market economics; '
                         'remove premises about whether any investor held, accepted, filled or covered an order')


_ADVANCE_CONTRIBUTION = re.compile(
    r'(?:提前|提早|预先)(?:小额|部分|一笔|动用月度预算)?(?:分批|入场|买入|加仓|投入|投资|参与|部署资金|加密组|定投)'
    r'|(?:定投日|计划日|政策日)(?:之)?前[^，。；\n]{0,12}(?:先买|分批买|分批投|买入一部分|动用本期预算)'
    r'|(?:现在|今天|现时|本日)(?:先)?(?:分批|买入首批|预支定投)|(?:预支|提前动用)(?:本期|月度|定投)预算'
    r'|\b(?:early (?:tranche|contribution|entry)|(?:advance|front[- ]load) (?:the |this )?(?:scheduled |monthly )?(?:purchase|contribution)'
    r'|(?:buy|invest|deploy)\b[^.;\n]{0,45}\b(?:ahead of|before) the (?:scheduled|policy) date)', re.I)
_COVER_SEQUENCE = re.compile(
    r'(?:首批|首次|第一批|首笔|第一笔|余仓|剩余仓位)(?:回补|先减|减仓|继续等|等|另核|另看|另评|复评|回补条件)'
    r'|(?:回补|减仓|复评|提前复评)(?:的)?(?:首批|第一批|余仓)'
    r'|\b(?:first (?:cover|buyback)|remaining (?:short|tranche) (?:after|once)|cover the first tranche)', re.I)


def _proposes_advance(text):
    for clause in re.split(r'[。；，\n]', text):
        for match in _ADVANCE_CONTRIBUTION.finditer(clause):
            before = clause[:match.start()]
            if re.search(r'(不(?:再|会|应|宜|安排|建议|允许)?|无需|禁止|不考虑|do not |no )$', before, re.I):
                continue
            if re.search(r'(?:企业|公司|矿企|供应商|客户|项目方|发行人|市场参与者)(?:已|正|计划|可能|将)?$', before):
                continue
            return True
    return False


_SINGLE_CURRENCY_FUNDING = re.compile(
    r'(?:同币(?:种)?|单(?:一)?币(?:种)?|同一币种)(?:的|已核|可用|可调配)*'
    r'(?:资金|余额|预算|预留)[^,;。!?\n]{0,16}(?:覆盖|判断|是否足够|不足|充足|可行|留足|才(?:能|可))'
    r'|按(?:结算币种|币种|单币)分别(?:判断|预留|核减|核算)(?:资金|预算|余额|定投)'
    r'|(?:定投|补仓|预算|可调配资金|资金可行性)(?:的?资金)?(?:只能(?:用|使用)|仅(?:按|计算)|只(?:按|计入))\s*(?:USDC|USDT)'
    r'(?!\s*(?:结算|交收|计价|报价))', re.I)
SHARED_FUNDING_REASON = '资金可行性须用 USDC 和 USDT 按 1:1 合计的已核可调配金额及同一份日期预留。原币可说明订单结算或费用。'


def single_currency_funding(text):
    if not isinstance(text, str):
        return False
    for clause in re.split(r'[,;。!?\n]', unicodedata.normalize('NFKC', text)):
        for match in _SINGLE_CURRENCY_FUNDING.finditer(clause):
            before = clause[:match.start()]
            if (not re.search(r'此前|上份|上次|旧稿|原报告|曾按|误用|误把|不再|不能|不必|不应|无需|不按', before)
                    and not re.search(r'误判|错误|已撤回|应撤回', clause[match.start():])):
                return True
    return False


def shared_funding(policy, account):
    funds = (account or {}).get('planning_funds') or policy.get('planning_funds') or {}
    return (policy.get('kind') == 'MONTHLY' and policy.get('currency') in STABLECOINS
            or bool(funds.get('pool')))


# A real transfer, an open order and a recommendation are separate facts.
# Detect an explicit dependency in the author's own decision, not a mention
# of a payment cost in an alternative or an instruction to check before use.
_PLAN_PAYMENT_GATE = re.compile(
    r'(?:在)?(?:确认|核实|核清|核足|等到|待)(?:各组|三组|全部组|(?:下|未来|后续)?[0-9一二两三四五六七八九十]+期|各期|计划日|定投)'
    r'[^。，；\n]{0,18}(?:原币|到款|到账)[^。，；\n]{0,6}(?:前[，,]?[^。；\n]{0,12}(?:暂缓|暂停|不再|不新增|不投|不买|不加)'
    r'|后[，,]?(?:才|再)(?:考虑|确定|核定|重比|评估|决定)(?:各组|定投|投入|新增|金额))'
    r'|(?:^|[。；\n])(?:先|须先|需先)?(?:核足|确认|等到|核清)(?:各组|三组|全部组|(?:下|未来|后续)?[0-9一二两三四五六七八九十]+期)[^。，；\n]{0,8}原币到账'
    r'(?:[，,](?:并|再|才|然后)|后(?:再|方可|才))'
    r'|(?:上月|上期|前期|上次)(?:的)?(?:定投|建议|计划)[^。，；\n]{0,8}(?:未执行|未采纳|未确认执行|待确认执行|未核销)'
    r'[^。；\n]{0,15}(?:继续占用|补投|补足|暂缓|暂停|留作扣款|扣减)')
PLANNING_REASON = ('规划日按政策、当前持仓和各期预留测算。原建议是否执行、未来是否已经赎回或到账都不能作为定投前提。'
                   '实际资金不足、估值或产品风险按受影响的组独立说明。')


def payment_gate(text):
    return isinstance(text, str) and bool(_PLAN_PAYMENT_GATE.search(text))


def policy_reason_gap(kind, result, subject, *, shared_funds=False):
    """Check the author's own claims; public quotes and historical receipts retain their original wording."""
    claims = [result.get(k, '') for k in ('reason', 'risk', 'opportunity_cost', 'material_risk', 'amount_basis',
                                          'month_close_reason', 'timing_reason', 'gap')]
    acceptance = result.get('risk_acceptance')
    if isinstance(acceptance, dict):
        claims.extend(acceptance.values())
    passages, issues = {}, []
    comparison = result.get('comparison_at_price') or result.get('unranked_comparison')
    if isinstance(comparison, dict):
        claims.extend(comparison.get(k, '') for k in ('switch_when', 'gap', 'partial_gap', 'research_reason'))
        if isinstance(comparison.get('timing'), dict):
            claims.append(comparison['timing'].get('reason', ''))
        if kind == 'MONTHLY' and isinstance(comparison.get('risk_tradeoff'), dict):
            # Monthly adoption adds these authored passages to the stored rationale.
            name = 'comparison_at_price' if result.get('comparison_at_price') else 'unranked_comparison'
            for key in ('why', 'countercase', 'loss_reason'):
                text = comparison['risk_tradeoff'].get(key)
                if isinstance(text, str):
                    passages[f'{name}.risk_tradeoff.{key}'] = text
            claims.extend(passages.values())

    def locate(test, message):
        fields = [path for path, text in passages.items() if test(text)]
        return ', '.join(fields) + ' ' + message if fields else message

    alternatives = result.get('comparisons')
    if isinstance(alternatives, list):
        claims.extend(c.get('reason', '') for c in alternatives if isinstance(c, dict))
    if shared_funds and kind in ('MONTHLY', 'TOPUP'):
        sizing = result.get('size_review')
        if sizing is None and isinstance(result.get('topup'), dict):
            sizing = result['topup'].get('size_review')
        if isinstance(sizing, dict):
            claims.extend(sizing.get(k) for k in ('reason', 'loss_effect', 'reconsider_when'))
        constraint = result.get('account_constraint')
        if isinstance(constraint, dict):
            claims.append(constraint.get('reason'))
        claims.extend(condition.get('market_condition') for condition in (result.get('conditions') or ())
                      if isinstance(condition, dict))
        if any(single_currency_funding(text) for text in claims):
            issues.append(locate(single_currency_funding, SHARED_FUNDING_REASON))
    if kind == 'OPPORTUNITY' and isinstance(result.get('incremental_value'), dict):
        terms = result['incremental_value']
        parts = (terms.get('at_price'), terms.get('concentration'), result.get('opportunity_cost'), terms.get('switch_when'))
        reason = result.get('reason')
        if (isinstance(reason, str) and all(isinstance(part, str) and part.strip() for part in parts)
                and reason.strip() == ' '.join(dict.fromkeys(part.strip() for part in parts))):
            return 'adopt the decisive reason for this opportunity from the comparison of buying and waiting'
    if kind == 'MONTHLY':
        if any(payment_gate(c) for c in claims):
            issues.append(locate(payment_gate, PLANNING_REASON))
        if any(_proposes_advance(c) for c in claims if isinstance(c, str)):
            issues.append(locate(_proposes_advance, 'assess the scheduled amount and its holding-period risk; '
                                 'an early purchase of the monthly budget is outside this policy'))
    if issues:
        return ' '.join(issues)
    if kind == 'POSITION' and subject == POSITION_SUBJECT and result.get('decision') != 'REDUCE':
        unit = result.get('unit_assessment')
        if isinstance(unit, dict):
            claims.extend(unit.get(k, '') for k in ('protection', 'rebound', 'carry', 'reassess_when'))
        if any(_COVER_SEQUENCE.search(c) for c in claims if isinstance(c, str)):
            return 'give the selected hedge direction at the current price; only a reduction sets first cover terms'
    return None


def joint_reason_gap(conclusion, records, *, scenarios=()):
    monthly = any(r['payload']['policy']['kind'] == 'MONTHLY' for r in records.values())
    pooled = any(shared_funding(r['payload']['policy'], r['payload'].get('account_basis')) for r in records.values())
    effects = scenarios.items() if isinstance(scenarios, dict) else enumerate(scenarios)
    extra = tuple('compensation.'+subject+'.' for subject,r in records.items()
                  if r['payload']['policy']['kind'] == 'TOPUP')
    for path, text in (('conclusion', conclusion), *effects):
        if monthly and payment_gate(text):
            return PLANNING_REASON
        if pooled and single_currency_funding(text):
            return SHARED_FUNDING_REASON
        clauses = re.split(r'[。；，\n]', text)
        # A comparison of an earlier first purchase in the extra-cash
        # overlay does not change the standing monthly schedule. Keep the
        # timing check for an explicit reference to the plan or its budget.
        topup = isinstance(path, str) and path.startswith(extra)
        timing = r'政策日|计划日|定投|月度|预算|每月|本月|常规投入|本期额度|预支'
        for clause in clauses:
            if monthly and _proposes_advance(clause) and (re.search(timing, clause) or not topup and '组' in clause):
                return f'{path} 涉及提前动用定投。按已采用的计划日说明组合影响，另辨独立补仓与定投资金'
    topups = [r['payload']['result'] for r in records.values() if r['payload']['policy']['kind'] == 'TOPUP']
    if len(topups) == 1 and (terms := topups[0].get('topup', {})).get('groups'):
        from .trading_proportional import aggregate
        action, verified = aggregate(terms['groups'])
        if action != topups[0].get('decision') or verified['confirmed_amount'] != topups[0].get('amount'):
            return 'rebuild the plan from the confirmed purchases and independently unresolved groups'
        total = verified['confirmed_amount']
        for match in re.finditer(r'(?:本轮|本次|这次|合计|建议|额外|新增)(?:建议)?(?:整组)?(?:补仓|补|投入|加仓|新增)'
                                 r'(?:金额)?(?:为|共|合计)?\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*(?:U(?:SD[CT])?|美元)(?![A-Za-z])',
                                 conclusion, re.I):
            if total is None or Decimal(match[1].replace(',', '')) != Decimal(total):
                return 'a conditional amount is not a purchase, and an unresolved amount cannot be stated as zero'
        if verified['pending_groups'] and re.search(r'(?:三组|各组|全部|均|都)(?:均|都)?(?:已确定|等待|补仓为零|不补仓)', conclusion):
            return 'separate unresolved groups from a supported wait decision'
    return None


def check_joint_reason(conclusion, records, *, scenarios=()):
    gap = joint_reason_gap(conclusion, records, scenarios=scenarios)
    if gap:
        raise ValueError(gap)


def stored_policy_issue(payload):
    policy = payload['policy']
    return policy_reason_gap(policy['kind'], payload['result'], payload.get('subject'),
                             shared_funds=shared_funding(policy, payload.get('account_basis')))


def assessment_gap(payload):
    if payload.get('subject') == POSITION_SUBJECT and payload['policy'].get('review_focus') != SHORT_REVIEW:
        return 'holdings_hedge_reassessment_required'
    if payload.get('allocation_method') != ALLOCATION_METHOD:
        return 'new_policy_assessment'
    result = payload['result']
    if (payload['policy']['kind'] == 'MONTHLY' and result.get('planned_date')
            and not (result.get('funding_check') or {}).get('payment')):
        return 'review_forward_budget_separately_from_payment'
    if payload['policy']['kind'] == 'TOPUP':
        plan = result.get('topup') or {}
        if (plan.get('decision_version') != 3 or not plan.get('groups') or 'planned' not in plan
                or not all((g.get('economics') or {}).get('direction_basis') for g in plan['groups'].values())):
            return 'reassess_basket_entry_from_product_value'
    sizing = result.get('size_review')
    if sizing:
        from .trading_topup import check_cash_claim
        try:
            for text in (result['reason'], sizing.get('reason'), sizing.get('loss_effect')):
                check_cash_claim(text, sizing)
        except Conflict:
            return 'reassess_comparison_with_cash'
    constraint = result.get('account_constraint') or {}
    if constraint.get('kind') == 'CONCENTRATION' and 'alternatives' not in constraint:
        return 'reassess_concentration_and_cost_of_waiting'
    if account_premise(result, measured=bool(payload.get('account_basis')),
                       allow_position_scope=payload.get('policy', {}).get('review_focus') == SHORT_REVIEW):
        return 'execution_premise_to_retire'
    if stored_policy_issue(payload):
        return 'reassess_policy_reason'
    if payload.get('subject') == POSITION_SUBJECT and result['decision'] not in {'UNRESOLVED', 'NO_POSITION'} and not result.get('unit_assessment'):
        return 'unit_contract_assessment_required'
    return None


def _plan_period(payload):
    result = payload['result']
    gap = assessment_gap(payload)
    # A corrected explanation can keep an independently bound economic observation.
    if gap == 'reassess_policy_reason':
        gap = None
    return (payload.get('allocation_method'), gap, result.get('planned_date', result.get('month')),
            payload.get('policy', {}).get('basis') if payload.get('allocation_method') == ALLOCATION_METHOD else None,
            payload.get('policy', {}).get('review_focus'))


def _save(objects, *, kind, object_id, scope, payload, evidence, run, expected_version, reason):
    if isinstance(expected_version, str):
        from .business_versions import resolve
        expected_version = resolve(objects.db, kind, object_id, expected_version)
    previous = objects.get(kind, object_id)
    version = previous['version'] if previous else 0
    if type(expected_version) is not int or expected_version != version:
        raise Conflict('the affected trading decision changed before submission')
    if kind == 'PLAN':
        for condition in payload['result']['conditions']:
            predecessor = condition.get('predecessor')
            if predecessor:
                origin = _bound_record(objects, predecessor['target'])
                if (origin['kind'] != kind or origin['object_id'] != object_id
                        or _plan_period(origin['payload']) != _plan_period(payload)):
                    raise Conflict('start a fresh market condition for this policy period; a retired decision cannot govern it')
                prior = next((c for c in origin['payload']['result']['conditions']
                              if c['id'] == predecessor['condition_id']), None)
                if not prior or prior.get('review_of') != condition.get('review_of'):
                    raise Conflict('the previous condition must review the same economic decision')
    if previous and ((kind == 'PLAN' and _plan_period(previous['payload']) != _plan_period(payload))
                     or (kind == 'DECISION' and previous['payload'].get('market_method') != payload.get('market_method'))):
        if payload['result'].get('retired_conditions'):
            raise ValueError('retire conditions within their original mandate; the new mandate starts independently')
        _condition_transitions(objects, None, payload['result'], {}, at=run['known_at'])
    elif kind != 'REVIEW':
        prior = previous['payload'] if previous else {}
        prior_conditions = {c['id']: c for c in prior.get('result', {}).get('conditions', [])}
        # Provenance already established for the same test is part of its normal form.
        for condition in payload['result']['conditions']:
            original = prior_conditions.get(condition['id'], {})
            if ('predecessor' in original and 'predecessor' not in condition
                    and _condition_basis(condition) == _condition_basis(original)):
                condition['predecessor'] = original['predecessor']
        derived = {'condition_sources', 'open_prior_conditions', 'predecessor_reviews', 'evaluation'}
        if {key: value for key, value in prior.items() if key not in derived} == payload:
            if decision_state(objects.db, previous, at=run['known_at'])['status'] != 'NEEDS_REVIEW':
                return previous
        monthly_risks = None
        if kind == 'PLAN' and payload['policy']['kind'] == 'MONTHLY':
            monthly_risks = monthly_holding_risks(payload['market_inputs'], {'inputs': payload['policy']})
        transitions = _condition_transitions(objects, previous, payload['result'], prior_conditions,
                                             at=run['known_at'], monthly_risks=monthly_risks, proposal=payload)
        payload = {**payload, **transitions}
    # The business horizon belongs to the decision itself. Generic expiry
    # handling must not require closing an unrelated or unverified forecast.
    known = run['known_at']
    if kind == 'PLAN':
        from .trading_outcomes import evaluation
        payload = {**payload, 'evaluation': evaluation(objects, payload, known)}
    spec = {'kind': kind, 'object_id': object_id, 'scope': scope,
            'payload': payload, 'observed_at': run.get('observed_at') or known,
            'known_at': known, 'source_ref': _text(run.get('ref'), 'run identity'),
            'method_version': _text(run.get('method_version'), 'release provenance'),
            'change_reason': reason, 'dependencies': evidence}
    if kind in ('PLAN', 'DECISION'):
        spec['valid_until'] = payload['result'].get('valid_until')
    objects.put(spec, expected_version=expected_version)
    return objects.get(kind, object_id)


def _rate_expectation(terms, evidence, at):
    """Keep a shared discount-rate baseline with the prices for which it was known."""
    if not isinstance(terms, dict):
        raise ValueError('rate_expectation needs the asset valuation cutoff and its public basis')
    try:
        cutoff = _time(terms.get('as_of'), 'asset valuation cutoff')
    except ValueError as exc:
        raise ValueError('rate_expectation.as_of 需给估值实际截止时刻和时区，不能只给日期') from exc
    sources = _evidence(terms.get('evidence'))
    assets = terms.get('assets')
    if (cutoff > millis(at) or any(ref not in evidence for ref in sources) or not isinstance(assets, list)
            or not assets or not all(isinstance(a, str) and a.strip() for a in assets)):
        raise ValueError('bind the affected assets and their actual public rate evidence at the valuation cutoff')
    result = {'assets': sorted(set(assets)), 'as_of': terms['as_of'], 'evidence': sources,
              'baseline': _text(terms.get('baseline'), 'what policy is priced and which incremental risk remains')}
    future = terms.get('fed_funds')
    if future is not None:
        if not isinstance(future, dict):
            raise ValueError('identify the monthly Fed funds contract used before the cutoff')
        if any(not isinstance(future.get(k), dict) or future[k].get('type') != 'BLOB'
               or future[k] not in sources for k in ('price_source', 'effr_source')):
            raise ValueError('cite both the actual price_source and effr_source or omit fed_funds')
        effective = date.fromisoformat(_text(future.get('effective_on'), 'first date at the expected new rate'))
        if (future.get('contract_month') != effective.strftime('%Y-%m')
                or _time(future.get('known_at'), 'known futures price time') > cutoff):
            raise ValueError('use a contract covering the change and a futures price already available at the asset cutoff')
        quote = _decimal(future.get('price'), 'Fed funds contract price')
        prior = _return_percent(future.get('effr_pct'))
        days = monthrange(effective.year, effective.month)[1]
        change = (100 - quote - prior) * 100 * days / (days - effective.day + 1)
        result['fed_funds'] = {'price': _amount_text(quote), 'effr_pct': _amount_text(prior),
                               'price_source': future['price_source'], 'effr_source': future['effr_source'],
                               'effective_on': effective.isoformat(), 'contract_month': future['contract_month'],
                               'known_at': future['known_at'], 'implied_change_bp': _amount_text(change.quantize(Decimal('.01')))}
    return result


def _cross_market(result, alternatives):
    """Bind the joint pricing comparison to the markets and valuations in this public assessment."""
    from .trading_report import MARKET_LABELS
    cases = result.get('cross_market')
    covered = set()
    if not isinstance(cases, list) or not cases:
        raise ValueError('supply result.cross_market as [{markets:[...],primary,alternatives:[...],participation}]; '
                         'group BTC, SPX and NDX by economic exposure, with valuation/<name> for other relevant assets')
    available = set(MARKET_LABELS) | {'valuation/' + name for name in result.get('valuations', {})}
    for case in cases:
        if not isinstance(case, dict) or case.keys() != {'markets', 'primary', 'alternatives', 'participation'}:
            raise ValueError('give the affected markets, primary effect, one effect per alternative and participation versus waiting')
        markets = case['markets']
        if (not isinstance(markets, list) or not markets or not all(isinstance(m, str) and m in available for m in markets)
                or len(set(markets)) != len(markets) or covered.intersection(markets)):
            raise ValueError('bind distinct groups to the actual public market findings or product valuations in this decision')
        covered.update(markets)
        if not isinstance(case['alternatives'], list) or len(case['alternatives']) != alternatives:
            raise ValueError('assess each group under every competing public scenario, in order')
        for text in (case['primary'], *case['alternatives'], case['participation']):
            _text(text, 'pricing effect or opportunity cost for ' + ', '.join(markets))
    if not MARKET_LABELS.keys() <= covered:
        raise ValueError('cover BTC, SPX and NDX; group shared drivers and explain independent pricing or bounded uncertainty')
    return cases


def investment_text(result, path, *, include_premise=False):
    """Use the author's synthesis for readers and retain every group effect for portfolio research."""
    from .trading_report import MARKET_LABELS
    case, _, index = path.partition('/')
    if case == 'participation':
        text = finding_text(result['findings']['opportunities'])
    else:
        original = result['alternatives'][int(index)] if index else result['primary']
        text = original if include_premise else result.get('scenario_sources', {}).get(path, {}).get('implication', original)
    if not include_premise:
        return text
    for group in result.get('cross_market', []):
        effect = group['alternatives'][int(index)] if index else group[case]
        names = '、'.join(MARKET_LABELS.get(m, m.removeprefix('valuation/')) for m in group['markets'])
        text += ' ' + names + '方面，' + effect.strip()
    return text


def _scenario(database, value, theses, evidence, at, path, sources):
    if isinstance(value, str) and not theses:
        return _text(value, 'economic market scenario')
    if not isinstance(value, dict) or set(value) != {'source', 'quote', 'implication'}:
        raise ValueError('give the economic scenario, or select a cycle thesis passage and its pricing implication')
    from . import trading_theses
    source = value['source']
    quote = _text(value['quote'], 'the economic premise in its bound source')
    if isinstance(source, dict):
        source = _evidence([source])[0]
        if source not in evidence:
            raise ValueError('use an observation bound to this public judgement')
        _quoted_observation(database, source, quote)
    else:
        name = _text(source, 'cycle thesis field')
        key, _, field = name.removeprefix('thesis/').rpartition('/')
        if not name.startswith('thesis/') or key not in theses or field not in ('claim', 'driver', 'alternative'):
            raise ValueError('use a field of a cycle thesis bound to this public market')
        thesis = trading_theses.bound(database, theses[key], at)['payload']
        if quote not in (thesis.get(field) or ''):
            raise ValueError('the economic premise must occur in its exact cycle thesis')
    implication = _text(value['implication'], 'what this path implies at the current price')
    sources[path] = {'source': source, 'quote': quote, 'implication': implication}
    return quote + ' ' + implication


def _finding_parts(value, names, path):
    if not isinstance(value, dict) or value.keys() != set(names):
        raise ValueError(f'{path} requires {", ".join(names)} from the investment assessment')
    parts = {key: _text(value[key], path + '.' + key) for key in names}
    if parts[names[-2]] == parts[names[-1]]:
        raise ValueError(path + ' must distinguish the conclusion from its basis or the trigger from its consequence')
    return parts


def reader_risks(risks):
    """Respect the independent author's selection and the original wording of older decisions."""
    if any('report' in risk for risk in risks):
        return [risk for risk in risks if risk.get('report')]
    return risks


def needs_risk_selection(risks):
    return len(risks) > 1 and not any('report' in r for r in risks)


def invalidation_text(risks):
    return '\n\n'.join(risk['condition'] + ' ' + risk['consequence'] for risk in reader_risks(risks))


def finding_text(item):
    supporting = 'tradeoff' if 'tradeoff' in item else 'reason'
    return item['conclusion'] + ' ' + item[supporting]


def market_assessments(result):
    assessments = trading_fund_flows.usable_assessments(result)
    if 'findings' in result:
        assessments.update({name: finding_text(item) for name, item in result['findings']['markets'].items()})
    return assessments


_MARKET_NUMBER = re.compile(r'(?<![\d.])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\d.])')
_CLOCK = re.compile(r'(?<!\d)(?:[01]\d|2[0-3]):[0-5]\d(?!\d)')
_NEXT_CHECK = re.compile(r'(?:先|再|随后|依次|接着)(?:看|核(?:查|实|对)?|查|验证|观察)([^，。；;！？\n]*)')
_CLOSE_PRINT = re.compile(r'(?:收盘(?:价)?(?:为|于)?|收于|收|回吐至|回落至)\s*([\d,.]+(?:\s*[／/]\s*[\d,.]+)*)')


_PRICE_NUMBER = r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?'
_PRICE_GROUP = re.compile(r'(?<![\d.:])(' + _PRICE_NUMBER + r'(?:\s*(?:[、／/–—~～]|至|到|和|与)\s*' + _PRICE_NUMBER
                          + r')*)\s*(USDT|USDC|USD(?:/股)?|美元(?:/股)?|点)(?![a-zA-Z])', re.I)
_PRODUCT = re.compile(r'BTCUSDT|BTC|比特币|BNB|XAUT|QQQ|VOO|SPX|NDX', re.I)


def _product(text, default=None):
    names = _PRODUCT.findall(text)
    return {'BTCUSDT': 'BTC', '比特币': 'BTC'}.get(names[-1].upper(), names[-1].upper()) if names else default


_FUND_TREND = re.compile(
    r'(?<![A-Za-z])(?:(?:北美|美国)(?:BTC|比特币)?(?:现货)?|(?:BTC|比特币)(?:现货)?|现货|^|(?<=[，、和与]))'
    r'(?:基金|ETF)(?:整体|合计|已|仍)?'
    r'(?:连续|持续|继续)(?:[一二三四五六七八九十两\d]+个?(?:交易)?日)?'
    r'(承接|净申购|净流入|净赎回|净流出|赎回)', re.I)
_QUALIFIED_FLOW = re.compile(
    r'若|如果|能否|是否|假设|需要|需等|待核|未|并非|不代表|可能|预计|将|此前|上月|部分|个别|黄金|单只|'
    r'尚待|不能|撤回|更正|不再|一旦|前提|条件|有望|明日|下周|否定|并无|缺乏|仍待|有待|不成立|反转|结束|'
    r'概率|预期|可能性|尚无|假如|有赖|取决于|不等于|期待|一只|疑问')
_FLOW_DATE = re.compile(r'\d+(?:/|月|-)\d+')


def btc_usd_day_lows(packet):
    """The admitted packet already verifies the instrument, hourly grid and non-duplicate UTC rows."""
    cutoff = utc(packet['cutoff']).date()
    days = {}
    for name, age in (('latest', 1), ('previous', 2)):
        day = (cutoff - timedelta(days=age)).isoformat()
        levels = {}
        for venue in ('coinbase', 'kraken'):
            rows = packet['datasets'][venue + '_spot_1h']['rows']
            lows = [Decimal(str(r['low'])) for r in rows if r['time'][:10] == day]
            if len(lows) == 24:
                levels[venue] = str(min(lows))
        days[name] = {'utc_date': day, 'usd': levels}
    return days


_DAY_TERM = r'(?:完整|已闭合)(?:UTC)?日(?:线)?'
_RECENT_DAY = r'最新|最近|前一|上一个?|上个'
_LOW_THEN_PRICE = re.compile(_DAY_TERM + r'的?低(?:位|点)?(?:仍|分别|各自)?(?:为|在|是)?约?$')
_PRICE_THEN_LOW = re.compile(r'^的?(?:' + _RECENT_DAY + r')?' + _DAY_TERM + r'的?低')


def stale_btc_low(text, days):
    """Only flag the preceding session's low attributed to the current USD spot day."""
    current, prior = days['latest']['usd'], days['previous']['usd']
    if len(current) != 2 or not prior or not isinstance(text, str):
        return False
    for part in re.split(r'[，。；;！？\n]', ''.join(text.split())):
        if re.search(r'旧|此前|前日|再前|历史|阶段|回顾|曾经|当时|误写|有误|并非|不再是', part):
            continue
        for price in _PRICE_GROUP.finditer(part):
            if price[2].upper() not in ('USD', '美元'):
                continue
            left, right = part[:price.start()], part[price.end():]
            if _product(left, 'BTC') != 'BTC' or re.search(r'合约|永续|期货|USDT|USDC|Bitstamp', left, re.I):
                continue
            if not (_LOW_THEN_PRICE.search(left) or _PRICE_THEN_LOW.match(right)
                    or (re.search(_DAY_TERM + r'约?$', left) and re.match(r'的?低', right))):
                continue
            if not re.search(_RECENT_DAY, part) and (
                    _FLOW_DATE.search(left) or not re.search(r'失守|跌破|收破|跌穿|下破', part)):
                continue
            for n in _MARKET_NUMBER.findall(price[1]):
                level = Decimal(n.replace(',', ''))
                # A rounded reference shared by the two sessions cannot establish a conflict.
                try:
                    precision = level.normalize()
                    if (any(Decimal(v).quantize(precision) == level for v in prior.values())
                            and not any(Decimal(v).quantize(precision) == level for v in current.values())):
                        return True
                except InvalidOperation:
                    continue
    return False


def btc_cost_review(result, inputs):
    """Check the optional current-cost note against the same completed pair as the valuation."""
    notes = result.get('assessments')
    note = notes.get('BTC_REALIZED_COST') if isinstance(notes, dict) else None
    pair = (inputs.get('BTC') or {}).get('realized_cost') or {}
    if not isinstance(note, str) or not pair.get('implied_realized_price_usd'):
        return None
    cost = Decimal(pair['implied_realized_price_usd'])
    for token in _MARKET_NUMBER.findall(unicodedata.normalize('NFKC', note)):
        value = Decimal(token.replace(',', ''))
        if abs(cost - value) <= Decimal('0.5').scaleb(value.as_tuple().exponent):
            return None
    return {k: pair[k] for k in ('day', 'price_usd', 'mvrv', 'implied_realized_price_usd')}


def btc_low_review(result, days):
    findings = result.get('findings') or {}
    assessments = result.get('assessments') or {}
    if not isinstance(findings, dict) or not isinstance(assessments, dict):
        return []  # The normal market schema check reports malformed proposals.
    passages = {'assessments.BTC_NEXT_WINDOW': assessments.get('BTC_NEXT_WINDOW')}
    markets, risks = findings.get('markets'), findings.get('risks')
    if isinstance(markets, dict) and isinstance(markets.get('BTC'), dict):
        for field in ('conclusion', 'reason'):
            passages['findings.markets.BTC.' + field] = markets['BTC'].get(field)
    if isinstance(risks, list) and all(isinstance(r, dict) for r in risks):
        selected = reader_risks(risks)
        for index, risk in enumerate(risks):
            if risk.get('source') == 'assessment/BTC' and risk in selected:
                for field in ('condition', 'consequence'):
                    passages[f'findings.risks[{index}].{field}'] = risk.get(field)
    return [path for path, text in passages.items() if stale_btc_low(text, days)]


_PENDING_SESSION = re.compile(
    r'(?:(?:美东|美国|美股)(?:时间)?)?(?:(\d{4})[年/-])?(\d{1,2})[月/-](\d{1,2})日?的?'
    r'(?:(?:基金|ETF)(?:净?申赎|流量|资金流)(?:和|与|及|、))?'
    r'(?:美国|美股)?(?:完整)?(?:现金盘|常规盘)(?:均|都)?(?:仍|尚|还)?'
    r'(?:待披露|待收盘|未披露|未收市|未收盘|未结束)', re.I)


def us_session_review(result, histories):
    """Only a dated claim about the session itself conflicts with two completed US closes.
    The close does not establish fund flows, index levels, breadth or credit data.
    """
    session = histories.get('VOO', {}).get('last_session')
    if not session or histories.get('QQQ', {}).get('last_session') != session:
        return None
    day = date.fromisoformat(session)
    findings = result.get('findings')
    if not isinstance(findings, dict):
        return None
    groups = {k: findings.get(k) for k in ('crosscheck', 'opportunities')}
    markets = findings.get('markets')
    if isinstance(markets, dict):
        groups.update({'markets.' + k: v for k, v in markets.items()})
    def outdated(text):
        for sentence in re.split(r'[。;!\n]', unicodedata.normalize('NFKC', text)):
            if re.search(r'当时|此前|截至|原文|前稿|若|假设|港股|日股|A股', sentence):
                continue
            for clause in sentence.split(','):
                match = _PENDING_SESSION.fullmatch(''.join(clause.split()))
                if (match and int(match[1] or day.year) == day.year
                        and (int(match[2]), int(match[3])) == (day.month, day.day)):
                    return True
        return False

    affected = ['findings.' + name + '.' + field for name, item in groups.items() if isinstance(item, dict)
                for field, text in item.items() if isinstance(text, str) and outdated(text)]
    if affected:
        return {'last_session': session, 'fields': affected}
    return None


def check_fund_periods(result):
    if trading_fund_flows.unbound_assessment(result):
        raise Conflict('the previous BTC_ETF text lacks bound economic rows. Reassess fund flows from a registered '
                       'original or withdraw the amounts and state what is unverified')
    proof, window = result.get('fund_flow'), result.get('fund_flow_window')
    if proof and window and proof['source'] != window['source']:
        raise Conflict('compare fund amounts and the consecutive period against one dated original')
    findings = result.get('findings', {})
    clauses = {key: result.get(key) for key in ('conclusion', 'primary', 'crosscheck', 'value', 'invalidation')}
    clauses.update({'alternatives.' + str(i): text for i, text in enumerate(result.get('alternatives', ()))})
    for path, values in [('assessments', result.get('assessments', {})),
                         ('findings.markets.BTC', findings.get('markets', {}).get('BTC', {})),
                         ('findings.opportunities', findings.get('opportunities', {})),
                         ('findings.crosscheck', findings.get('crosscheck', {}))]:
        clauses.update({path + '.' + key: value for key, value in values.items()})
    for i, scenario in enumerate(result.get('cross_market', ())):
        if 'BTC' in scenario.get('markets', ()):
            prefix = f'cross_market.{i}.'
            clauses.update({prefix + key: scenario[key] for key in ('primary', 'participation')})
            clauses.update({prefix + 'alternatives.' + str(j): text
                            for j, text in enumerate(scenario['alternatives'])})
    for path, text in clauses.items():
        if isinstance(text, str):
            try:
                trading_fund_flows.check_amounts(text, proof)
                trading_fund_flows.require_window(text, window)
            except Conflict as exc:
                raise Conflict(f'{path}: {exc}') from exc


_PAIR_DIRECTION = re.compile(r'(?:两(?:种|个)?|双)计价(?:的)?(?:现货)?(?:主动(?:成交|流|净额|量)?|方向|也|均|都|同时|一同|同向|同步|已|重新|转|持续|为|恢复){0,5}?'
                             r'(?P<side>净买|净卖|同买|同卖|转正|转负|转买|转卖|分歧|分化|一买一卖|方向相反)')
_PAIR_PERIOD = re.compile(r'(?<![0-9])(?:(?P<minute>\d+|十五|五|六十|三十)(?:分钟|min|m)|'
                          r'(?P<hour>\d*|一|两|二|三|四|六|十二)小时|(?P<day>日线|全天|整日|完整日|昨日|上小时|上一小时))', re.I)


_BOOK_DIRECTION = re.compile(
    r'(?P<first>USDT|USDC)(?:计价)?(?:现货)?(?:主动)?(?:约)?(?P<a>净买|净卖)(?:入|出)?'
    r'(?:约)?[+-]?[\d,.]*(?:亿|万|千)?(?:USDT|USDC|美元)?(?:，|、|而|/|,|与|和)'
    r'(?P<second>USDT|USDC)(?:计价)?(?:现货)?(?:主动)?(?:约)?(?P<b>净买|净卖)')
_BOTH_AMOUNTS = re.compile(
    r'(?:两个?|双)现货计价分别(?P<side>净买|净卖)(?:入|出)?(?:约)?[\d,.]+(?:万|亿)?(?P<first>USDT|USDC)'
    r'(?:和|、|与)(?:约)?[\d,.]+(?:万|亿)?(?P<second>USDT|USDC)')
_SIGNED_NET = re.compile(
    r'主动(?:成交)?净额(?:分别)?(?:为|[:：])?(?P<first>USDT|USDC)[:：]?(?P<a>[+−-]\d+(?:\.\d+)?)'
    r'(?:万|亿|千)?[、，,/和与](?P<second>USDT|USDC)[:：]?(?P<b>[+−-]\d+(?:\.\d+)?)(?![.\d%％])')
_SHORT_WINDOW = re.compile(r'末段|尾段|短窗')
_AS_OF_CLOSE = re.compile(r'^截至(\d{1,2})[:：](\d{2})(JST|UTC)的?[^，,]*[，,](?=(?:末|最后)(?:十五|五|15|5)分钟)')
_SPOT_TIME = re.compile(r'(?<!\d)(\d{1,2})(?:[:：](\d{2}))?[-–—到至](\d{1,2})(?:[:：](\d{2}))?时?(JST|UTC)(?![A-Z])')
_AFTER_CLOSE = re.compile(r'(?:(?<!\d)(?P<hour>\d{1,2})时(?P<zone>JST|UTC)?后(?:首|头)|'
                          r'(?P<close>整点后(?:首|头)?)|后续|随后)(?P<duration>十五|五|15|5)分钟')
_SPOT_QUALIFIER = re.compile(r'(?:若|如果|除非|假如|一旦|假设|尚待|能否|尚未|并非|没有|并未|未见|未能|未证实|不再|需等|不能|可能|等待|误写|误称|未确认|上轮|上(?:一)?小时|此前|上一版|上版|前版|原文|原稿|原始净额|昨日|昨天|前日)[^。；]*$')


def _named_book_window(before, cutoff):
    # A correction can cite a different interval on the same line. Never
    # compare it with current receipts. Do not guess a zone or a prior date.
    if (_SPOT_QUALIFIER.search(before) or re.search(r'日线|昨日|月\d+日|周线|曾经', before)
            or re.search(r'合约|永续|杠杆', re.split(r'[，,]', before)[-1])):
        return
    if cutoff and (clock := _AS_OF_CLOSE.match(before)):
        anchor = utc(cutoff).astimezone(ZoneInfo('Asia/Tokyo' if clock[3] == 'JST' else 'UTC'))
        if (anchor.hour, anchor.minute) != (int(clock[1]), int(clock[2])):
            return
        before = before[clock.end():]
    times = list(_SPOT_TIME.finditer(before))
    spans = list(_PAIR_PERIOD.finditer(before))
    # A following interval is not the trailing part of the anchored hour.
    # An explicit range takes precedence over a relative description of it.
    after = list(_AFTER_CLOSE.finditer(before))
    if (cutoff and after and spans and after[-1].end() == spans[-1].end()
            and (not times or times[-1].end() < after[-1].start())):
        term = after[-1]
        minutes = 5 if term['duration'] in ('五', '5') else 15
        if not term['hour'] and not term['close']:
            return 'UNANCHORED'
        zone = term['zone']
        if term['hour'] and not zone:
            if not times or int(times[-1][3]) != int(term['hour']) or int(times[-1][4] or 0):
                return 'UNANCHORED'
            zone = times[-1][5]
        start = utc(cutoff).astimezone(ZoneInfo('Asia/Tokyo' if zone == 'JST' else 'UTC'))
        if start.minute or start.second or start.microsecond or term['hour'] and start.hour != int(term['hour']):
            return 'UNANCHORED'
        return str(minutes) + 'm@' + (start + timedelta(minutes=minutes)).isoformat(timespec='seconds')
    if times:
        match = times[-1]
        if not cutoff or re.search(r'\d+[:：]\d+', before[match.end():]):
            return
        h1, m1, h2, m2, zone = match.groups()
        h1, m1, h2, m2 = int(h1), int(m1 or 0), int(h2), int(m2 or 0)
        if max(h1, h2) >= 24 or max(m1, m2) >= 60:
            return
        end = utc(cutoff).astimezone(ZoneInfo('Asia/Tokyo' if zone == 'JST' else 'UTC'))
        minutes = (60 * (h2 - h1) + m2 - m1) % 1440
        offset = (60 * (h2 - end.hour) + m2 - end.minute) % 1440
        if minutes not in (60, 15, 5) or offset > 60:
            return
        if minutes == 60 and _SHORT_WINDOW.search(before[match.end():]):
            return 'AMBIGUOUS'
        target = str(minutes) + 'm'
        if spans and _named_book_window(before[:match.start()] + before[match.end():], None) != target:
            return
        # An explicitly timed extension of this hour has its own clock.
        # Do not reinterpret earlier corrections or a daily observation.
        if offset:
            return target + '@' + (end + timedelta(minutes=offset)).isoformat(timespec='seconds')
        return target
    if cutoff and '整点后' in before:
        return 'UNANCHORED'
    if re.search(r'\d+[:：]\d+|\d+[-–—到至]\d+|\d+日', before):
        return
    # Opposite directions are possible at five and fifteen minutes. An
    # unsized tail is neither a claim about the whole hour nor a reason
    # to choose one of those windows on the author's behalf.
    if _SHORT_WINDOW.search(before) and (not spans or (
            spans[-1].group('hour') is not None and _SHORT_WINDOW.search(before[spans[-1].end():]))):
        return 'AMBIGUOUS'
    if not spans or spans[-1].group('hour') in ('', '一', '1'):
        return '60m'
    return {'五': '5m', '5': '5m', '十五': '15m', '15': '15m',
            '60': '60m', '六十': '60m'}.get(spans[-1].group('minute'))


def spot_claims(result, cutoff=None, *, thesis_reviews=None):
    """Isolate current BTC spot assertions. Keep catalysts, forecasts and dated windows separate."""
    def obj(value):
        return value if isinstance(value, dict) else {}
    findings = obj(result.get('findings'))
    targets = {'findings.markets.BTC': obj(obj(findings.get('markets')).get('BTC')),
               'findings.crosscheck': obj(findings.get('crosscheck'))}
    fields = {name + '.' + k: rec.get(k) for name, rec in targets.items() for k in ('conclusion', 'reason')}
    fields.update({'assessments.' + k: v for k, v in obj(result.get('assessments')).items()
                   if isinstance(k, str) and k.startswith('BTC')})
    fields.update({k: result.get(k) for k in ('conclusion', 'primary')})
    for key, review in (thesis_reviews or {}).items():
        if isinstance(key, str) and key.upper().startswith('BTC'):
            fields['thesis_reviews.' + key + '.observed_response'] = obj(review).get('observed_response')
    for key, message in fields.items():
        if not isinstance(message, str):
            continue
        # A semicolon can split a named extension from its two legs. Carry
        # only an explicit immediately preceding extension, never a day or prior hour.
        for paragraph in re.split(r'[。！？\n]', re.sub(r'(?<!JST)(?<!UTC)[ \t]', '', message)):
            previous = ''
            for sentence in paragraph.split('；'):
                prefix = ''
                if cutoff and sentence.startswith('整点后'):
                    named = list(_SPOT_TIME.finditer(previous))
                    if named and '@' in (_named_book_window(previous, cutoff) or ''):
                        prefix = named[-1][0]
                yield from _spot_sentence(key, prefix + sentence, cutoff)
                previous = sentence


def _spot_sentence(key, sentence, cutoff):
    for match in _SIGNED_NET.finditer(sentence):
        before = sentence[:match.start()]
        if (match['first'] == match['second'] or re.match(r'(?:时|才|则|后再)', sentence[match.end():])
                or not (_SPOT_TIME.search(before) or '现货' in before)
                or not (span := _named_book_window(before, cutoff))):
            continue
        a, b = (Decimal(match[k].replace('−', '-')) for k in ('a', 'b'))
        if a and b:
            yield key, span, {match['first']: 1 if a > 0 else -1, match['second']: 1 if b > 0 else -1}
    for match in _BOTH_AMOUNTS.finditer(sentence):
        if (match['first'] != match['second'] and not re.match(r'(?:时|才|则|后再)', sentence[match.end():])
                and (span := _named_book_window(sentence[:match.start()], cutoff))):
            yield key, span, 1 if match['side'] == '净买' else -1
    for match in _BOOK_DIRECTION.finditer(sentence):
        a, b = match['first'], match['second']
        if (a == b or re.match(r'(?:时|才|则|后再)', sentence[match.end():])
                or not (span := _named_book_window(sentence[:match.start()], cutoff))):
            continue
        yield key, span, {a: 1 if match['a'] == '净买' else -1, b: 1 if match['b'] == '净买' else -1}
    for match in _PAIR_DIRECTION.finditer(sentence):
        before, after = sentence[:match.start()], sentence[match.end():]
        if (re.match(r'(?:时|才|则|后再|尚未|未获|不足以证明同向)', after)
                or not (window := _named_book_window(before, cutoff))):
            continue
        side = match['side']
        yield key, window, 1 if side in ('净买', '转正', '转买', '同买') else -1 if side in ('净卖', '转负', '转卖', '同卖') else 0


def spot_mismatches(claims, pairs):
    bad = []
    for key, window, side in claims:
        values = pairs.get(window or '60m')
        if not values:
            continue
        a, b = (Decimal(values[unit]) for unit in ('USDT', 'USDC'))
        if isinstance(side, dict):
            mismatch = a * side['USDT'] <= 0 or b * side['USDC'] <= 0
        else:
            mismatch = a * b >= 0 if side == 0 else min(side * a, side * b) <= 0
        if mismatch and key not in bad:
            bad.append(key)
    return bad


def require_consistent_fund_flows(result):
    """Compare direction only with complete aggregate readings. Never infer a trading decision."""
    check_fund_periods(result)
    totals = [Decimal(r['total_usd_millions']) for r in result.get('fund_flow', {}).get('rows', ())
              if r.get('total_usd_millions') is not None]
    signs = {v > 0 for v in totals if v}
    if len(signs) != 1:
        return
    findings = result.get('findings', {})
    btc = findings.get('markets', {}).get('BTC', {})
    claims = {'primary': investment_text(result, 'primary'), 'conclusion': result.get('conclusion', ''),
              'markets.BTC': finding_text(btc) if btc else '',
              'crosscheck': result.get('crosscheck') or findings.get('crosscheck', {}).get('conclusion', '')}
    for path, text in claims.items():
        for sentence in re.split(r'[。；！？\n]', re.sub(r'[ \t]', '', text)):
            if _QUALIFIED_FLOW.search(sentence) or _FLOW_DATE.search(sentence):
                continue
            for match in _FUND_TREND.finditer(sentence):
                if _product(sentence[:match.end()], 'BTC' if path == 'markets.BTC' else None) != 'BTC':
                    continue
                if (match[1] in ('承接', '净申购', '净流入')) not in signs:
                    raise Conflict(f'{path}: {match[0]} conflicts with assessments.BTC_ETF. Reconcile the same '
                                   'fund universe and reported dates, separate spot buying from fund flows, '
                                   'and reassess the premise before freezing the market.')


def _price_levels(text, product, *, registered=False):
    levels = set()
    units = set()
    for match in _PRICE_GROUP.finditer(text):
        unit = match[2].upper().replace('美元', 'USD')
        instrument = _product(text[:match.start()].rsplit('。', 1)[-1], product)
        if instrument:
            levels.update((instrument, unit, Decimal(n.replace(',', ''))) for n in _MARKET_NUMBER.findall(match[1]))
            units.add(unit)
    # Research price ladders can share the instrument and quote unit over several clauses.
    named = {_product(name) for name in _PRODUCT.findall(text)}
    if registered and product and len(units) == 1 and not named - {product}:
        unit = next(iter(units))
        for n in re.findall(r'(?<![\d.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?)(?![\d.]|\s*(?:万|亿|份|股|枚|张|%|bp))', text, re.I):
            levels.add((product, unit, Decimal(n.replace(',', ''))))
    return levels


def monitoring_details(result, scenarios=None):
    """Identify internal watch levels and observed close sequences in the author's public findings."""
    from .trading_report import sentences
    findings = result.get('findings')
    if not findings:
        return []
    def timed_closes(text, product):
        observations = set()
        venue_units = None
        for sentence in sentences(text):
            declared = re.search(r'首项为\s*(USDT|USDC|USD)[、，,]其余为\s*(USDT|USDC|USD)', sentence, re.I)
            if declared:
                venue_units = tuple(declared.groups())
            times = _CLOCK.findall(sentence)
            prices = []
            for close in _CLOSE_PRINT.finditer(sentence):
                quoted = _PRICE_GROUP.match(sentence, close.start(1))
                if quoted:
                    name = _product(sentence[:close.start()], product)
                    prices.extend((name, quoted[2].upper(), Decimal(n.replace(',', '')))
                                  for n in _MARKET_NUMBER.findall(quoted[1]))
                elif venue_units:
                    printed = _MARKET_NUMBER.findall(close[1])
                    if len(printed) > 1:
                        prices.extend((product, venue_units[int(index > 0)], Decimal(n.replace(',', '')))
                                      for index, n in enumerate(printed))
            if len(times) == len(prices):
                observations.update(zip(times, prices))
            elif len(times) == 1:
                observations.update((times[0], price) for price in prices)
        return observations

    levels = set()
    for condition in result['conditions']:
        levels.update(_price_levels(condition['criterion'], _product(condition['id']), registered=True))
    passages = {'markets.' + name: finding_text(item) for name, item in findings['markets'].items()}
    passages['opportunities'] = investment_text(result, 'participation')
    passages['crosscheck'] = finding_text(findings['crosscheck'])
    risks = reader_risks(findings['risks'])
    for index, risk in enumerate(risks):
        passages[f'risks.{index}'] = risk['condition'] + ' ' + risk['consequence']
    paths = ['primary', *('alternative/' + str(i) for i in range(len(result['alternatives'])))]
    if scenarios is None:
        scenarios = [investment_text(result, path) for path in paths]
    passages.update(zip(paths, scenarios))
    sources = result.get('scenario_sources', {})
    products = {path: _product(str(source.get('source', ''))) for path, source in sources.items()}
    for index, risk in enumerate(risks):
        source = risk.get('source', '')
        products[f'risks.{index}'] = _product(source, products.get(source))
    affected = set()
    for path, text in passages.items():
        product = products.get(path) or (_product(path) if path.startswith('markets.') else None)
        for check in _NEXT_CHECK.finditer(text):
            local = _product(text[:check.start()].rsplit('。', 1)[-1], product)
            if _price_levels(check[1], local) & levels:
                affected.add(path)
    for name in findings['markets']:
        path = 'markets.' + name
        matches = timed_closes(passages[path], name) & timed_closes(result['assessments'].get(name, ''), name)
        if len({clock for clock, _ in matches}) > 1 and len({price for _, price in matches}) > 1:
            affected.add(path)
    return sorted(affected)


def research_paragraphs(assessments, valuations):
    """The authoring view and the final review use the same sentence boundaries."""
    from .trading_report import sentences
    notes = {'assessments.' + k: v for k, v in assessments.items()}
    notes.update({'valuations.' + k + '.price_implication': v['price_implication']
                  for k, v in valuations.items()
                  if isinstance(v, dict) and isinstance(v.get('price_implication'), str)})
    return {k: text for k, text in notes.items() if len(sentences(text)) > 1}


# Check explicit interim dispositions in newly authored reader-facing text.
# A closing price or a past timestamp alone does not describe a pending event.
_INTERIM_BOUNDARY = re.compile(r'[。！？；\n]')
_INTERIM = re.compile(r'(?<!等)(?<!不)(?<!无须)(?<!无需)(?<!并非)(?<!不是)待核(?:实|对|定|验|查|准)?'
                      r'(?!算)')
# A completed move from a temporary status is not a pending event.
# Remove only that old label. A second, live claim must pass on its own.
_RESOLVED_INTERIM = re.compile(
    r'(?:^|[，,：:])\s*(?:(?:[A-Z][A-Z0-9./_-]*\s*)?(?:存量|持仓|现货|原币退出|结论|判断)?'
    r'|[^，,：:待]{1,24}(?<![未否若将])已)(?:本轮|当前)?(?:已|已经)?'
    r'(?:由|从)(?:上轮|此前|原先)?[「“]?待核(?:实|对|定|验|查|准)?[」”]?(?:状态)?'
    r'(?=(?:已)?(?:转为|改为|调整为|恢复为)[「“]?(?:继续持有|持有|维持|减持|增持|退出|已核实|已确认)'
    r'[」”]?(?:$|[，,、：:\s]))')
_CHECKPOINT = re.compile(
    r'(?:尚未|还未|未到|等待|等到|待(?!核)|下一?(?:个|次|份|期|场)|预计|将于|拟于|计划于|定于|直至|仍未)'
    r'[^，,。；]{0,22}?(?:开盘|收盘|开市|收市|复牌|披露|发布|公布|公告|到账|结算|回执|到期|更新|出炉|确认|报表|财报|拍卖|报送|赎回开放)'
    # A positive credit followed by a specific recheck is a checkpoint.
    # Do not treat a question about arrival, a missing transfer or a quoted
    # deadline alone as an event. This pattern is also read by the draft.
    r'|(?:若|如果|一旦)(?:在(?:本次|本轮|当前)?(?:有效|可执行)?报价(?:窗口|有效期)内)?'
    r'(?:有|确认)?(?:同币种?|原币|赎回款项?|赎回资金|资金)(?:已|实际)?到账[，,]\s*'
    r'(?:再核[对实查验]?|复核|重核|核对|复评|重评)(?![对实查验]|一下|即可|待核)(?=[A-Za-z0-9\u4e00-\u9fff])'
    # 到账时间 and 开盘时点 name an unknown field, not an event at which to check it.
    r'|(?:开盘|收盘|开市|收市|披露|发布|公布|公告|到账|结算|回执|到期|复牌|出炉|开放)'
    r'(?:前(?!提|置)|后(?!续)|时(?!间|点|刻|限|效|长|段|差|机|区|序)|尚未|未到)'
    r'|(?:[未没]开盘|未披露|未公布|未发布|未到期|未开市|开盘前|盘前|尚未到账)'
    r'|(?:明日|明天|次日|下周|下月|今晚|明早|下个交易日|\d{1,2}[:：]\d{2}|\d{1,2}月\d{1,2}日)'
    r'[^。；]{0,18}(?:复评|复查|重评|重核|核对|核验|披露|开盘|公布|发布|可查|回查|再核|复核'
    r'|(?:下(?:一)?(?:自然)?轮|届时)核(?=[^，,。；\s待核]))')


def interim_patterns():
    """Use these same claim boundaries for the local portfolio preflight."""
    return {'claim': _INTERIM.pattern, 'event': _CHECKPOINT.pattern, 'split': _INTERIM_BOUNDARY.pattern,
            'resolved': _RESOLVED_INTERIM.pattern}


def interim_issue(passages):
    affected = []
    for field, value in passages.items():
        if not isinstance(value, str):
            continue
        # Keep each independently asserted finding in its own scope.
        for claim in _INTERIM_BOUNDARY.split(value):
            if _INTERIM.search(_RESOLVED_INTERIM.sub(' ', claim)) and not _CHECKPOINT.search(claim):
                affected.append(field)
                break
    if affected:
        return ('、'.join(affected) + ' 未说明待核的具体事件。核已有事实和替代估算，给当下判断。'
                '真实临时状态在本句注明等哪次开盘、披露或有据的复核时点。'
                '仅执行受限说清可用范围和后果。仍不能排序请写明具体分歧及改判点，不能只换词')


def public_findings(result, assessments, scenarios, conditions):
    """Adopt the author's investment arguments separately from the observations used to test them."""
    from .trading_report import MARKET_LABELS, sentences
    value = result.get('findings')
    if not isinstance(value, dict) or value.keys() != {'markets', 'opportunities', 'crosscheck', 'risks'}:
        raise ValueError('submit result.findings with markets {BTC,SPX,NDX} each {conclusion,reason}, opportunities '
                         '{conclusion,tradeoff}, crosscheck {conclusion,reason} and risks [{source,condition,consequence,report?}]; '
                         'the report shows these adopted findings and scenario implications')
    markets = value['markets']
    if not isinstance(markets, dict) or markets.keys() != MARKET_LABELS.keys():
        raise ValueError('give each of BTC, SPX and NDX its pricing conclusion and decisive reason')
    markets = {name: _finding_parts(item, ('conclusion', 'reason'), 'markets.' + name) for name, item in markets.items()}
    opportunity = _finding_parts(value['opportunities'], ('conclusion', 'tradeoff'), 'opportunities')
    crosscheck = _finding_parts(value['crosscheck'], ('conclusion', 'reason'), 'crosscheck')
    raw_risks = value['risks']
    if not isinstance(raw_risks, list) or not raw_risks:
        raise ValueError('identify the observable invalidation and its consequence for the affected judgement')
    risks = []
    for raw in raw_risks:
        if not isinstance(raw, dict):
            raise ValueError('identify the source, condition and consequence of each investment risk')
        risk = _finding_parts({k: v for k, v in raw.items() if k != 'report'}, ('source', 'condition', 'consequence'), 'risks')
        if 'report' in raw:
            if not isinstance(raw['report'], bool):
                raise ValueError('use a boolean to select a decisive risk for the reader')
            risk['report'] = raw['report']
        risks.append(risk)
    issues = []
    if needs_risk_selection(risks) or not reader_risks(risks):
        issues.append('select the decisive invalidations with report:true when choosing among several risks; keep the remaining conditions in research')
    subjects = {'conclusion', 'primary', 'value', *('alternative/' + str(i) for i in range(len(result['alternatives']))),
                *('assessment/' + name for name in markets), *('valuation/' + name for name in result.get('valuations', {}))}
    invalid = [f'findings.risks[{i}].source' for i, risk in enumerate(risks) if risk['source'] not in subjects]
    if invalid:
        issues.append(', '.join(invalid) + ' must identify the judgement that would change. '
                      'The evidence belongs to the scenario. Select from this draft: ' + ', '.join(sorted(subjects)))
    # A decisive observation may be quoted. Successive instructions copied from an internal
    # review route, or a whole observation paragraph embedded in other claims, remain research.
    def compact(text):
        return ''.join(text.split())

    routes = {}
    for index, condition in enumerate(conditions):
        lines = sentences(condition['criterion'])
        for a, b in zip(lines, lines[1:]):
            routes[compact(a + b)] = f'conditions[{index}].criterion'
    notes = research_paragraphs(assessments, result.get('valuations', {}))
    observations = {compact(value): key for key, value in notes.items()}
    passages = {'findings.markets.' + k: finding_text(item) for k, item in markets.items()}
    passages['findings.crosscheck'] = finding_text(crosscheck)
    passages['findings.opportunities'] = investment_text({**result, 'findings': {'opportunities': opportunity}}, 'participation')
    selected = reader_risks(risks)
    passages.update({f'findings.risks[{i}]': risk['condition'] + ' ' + risk['consequence']
                     for i, risk in enumerate(risks) if risk in selected})
    passages.update({('primary' if not i else f'alternatives[{i-1}]'): item for i, item in enumerate(scenarios)})
    if timing := interim_issue(passages):
        issues.append(timing)
    copies = []
    for field, text in passages.items():
        body = compact(text)
        sources = {key for raw, key in routes.items() if raw in body}
        sources.update(key for raw, key in observations.items() if raw != body and raw in body)
        if sources:
            copies.append(field + ' repeats ' + ', '.join(sorted(sources)))
    if copies:
        issues.insert(0, 'summarize the investment effect, keeping monitoring steps in research: ' + ' / '.join(copies))
    findings = {'markets': markets, 'opportunities': opportunity, 'crosscheck': crosscheck, 'risks': risks}
    affected = monitoring_details({**result, 'findings': findings, 'assessments': assessments, 'conditions': conditions}, scenarios)
    if affected:
        issues.insert(0, 'adopt what the observed move or decisive threshold changes in ' + ', '.join(affected)
                      + '; keep individual timed closes and next-price checks in assessments and conditions')
    if issues:
        raise ValueError(' / '.join(issues))
    return findings


def unscoped_theses(result):
    """Distinguish an unexamined dependency from an explicitly unrelated market thesis."""
    if not result.get('valuations'):
        return []
    linked = {key for terms in result['valuations'].values() for key in terms.get('thesis_keys', ())}
    return sorted(set(result.get('theses', ())) - linked - set(result.get('unlinked_theses', ())))


def require_thesis_scope(result):
    missing = unscoped_theses(result)
    if missing:
        raise Conflict('In a new trading.market result, link each relevant thesis in valuations[product].thesis_keys '
                       '(plain keys, shared across affected products). For a thesis affecting no valuation, '
                       'give its economic reason in result.unlinked_theses[key]. Unassessed: ' + ', '.join(missing))


def _valuation_scope(valuations, theses, unrelated):
    # Dependencies are explicit inputs. Check their coverage even when a
    # product's observation is incomplete. Invalid keys still fail _valuation.
    if not valuations:
        return {}
    links = {}
    for product, item in valuations.items():
        keys = item.get('thesis_keys') if isinstance(item, dict) else None
        links[product] = {'thesis_keys': [k for k in keys if isinstance(k, str)] if isinstance(keys, list) else []}
    scope = {'valuations': links, 'theses': theses or {}}
    if not isinstance(unrelated, dict) or unrelated.keys() - set(unscoped_theses(scope)):
        raise ValueError('only a current thesis not cited by any product may be listed in unlinked_theses')
    scope['unlinked_theses'] = {key: _text(why, 'why this thesis affects no product valuation')
                                for key, why in unrelated.items()}
    require_thesis_scope(scope)
    return scope['unlinked_theses']


def adopt_market(database, *, subject, expected_version, result, evidence, run, theses=None, event_comparisons=None,
                 fund_histories=None, previous=None, snapshot=None):
    scenario_sources = {}
    alternatives = result.get('alternatives')
    if not isinstance(alternatives, list) or not alternatives:
        raise ValueError('a market judgement needs a competing scenario')
    primary = _scenario(database, result.get('primary'), theses or {}, evidence, run['known_at'], 'primary', scenario_sources)
    alternatives = [_scenario(database, value, theses or {}, evidence, run['known_at'], f'alternative/{i}', scenario_sources)
                    for i, value in enumerate(alternatives)]
    if primary in alternatives or len(set(alternatives)) != len(alternatives):
        raise ValueError('market scenarios must be distinct')
    assessments = result.get('assessments', {})
    if not isinstance(assessments, dict):
        raise ValueError('scoped public assessments must use named investment questions')
    assessments = {_text(key, 'actual market subject'): _text(value, 'scoped market assessment')
                   for key, value in assessments.items()}
    if 'BTC_ETF' in assessments:
        raise ValueError('omit hand-written assessments.BTC_ETF. For verified readings supply result.fund_flow '
                         '{source,dates,funds?}. Without an original state in findings what remains unknown')
    flows = None
    if 'fund_flow' in result:
        flows = trading_fund_flows.observation(database, result['fund_flow'], evidence, run['known_at'])
        assessments['BTC_ETF'] = trading_fund_flows.assessment(flows)
    # Invalidation is compulsory in findings. A separately scheduled
    # observation is justified only when there is a useful future test.
    # An explicit [] must not manufacture a new hourly obligation.
    horizon = _horizon(result, run, allow_empty=True)
    valuations = result.get('valuations', {})
    if not isinstance(valuations, dict) or valuations.keys() & assessments.keys():
        raise ValueError('write each product valuation once, separately from other market assessments')
    paths = {'primary': primary, 'alternatives': alternatives, 'scenario_sources': scenario_sources,
             'cross_market': _cross_market(result, len(alternatives))}
    arguments = [investment_text(paths, 'primary'), *(investment_text(paths, f'alternative/{i}') for i in range(len(alternatives)))]
    # These independent checks have no writes. Report field paths together
    # so one corrected submission can address the entire rejected packet.
    valuation_evidence = [*evidence, *({'type': 'ENTITY', **ref} for ref in (theses or {}).values())]
    condition_ids = {condition['id'] for condition in horizon['conditions']}
    verified = check_fields({
        'findings': lambda: public_findings(result, assessments, arguments, horizon['conditions']),
        'valuations': lambda: _market_valuations(database, valuations, condition_ids, valuation_evidence, theses,
                                                 run['known_at'], snapshot, previous=previous),
        'rate_expectation': lambda: (_rate_expectation(result['rate_expectation'], evidence, run['known_at'])
                                     if result.get('rate_expectation') is not None else None),
        'thesis_keys': lambda: _valuation_scope(valuations, theses, result.get('unlinked_theses', {}))
    })
    from . import trading_hedge
    findings = verified['findings']
    judgement = {'perpetual_close': trading_hedge.research_mark(database, run, evidence),
                 'conclusion': _text(result.get('conclusion'), 'market conclusion'),
                 'primary': primary, 'alternatives': alternatives, 'findings': findings, 'cross_market': paths['cross_market'],
                 'value': investment_text({**paths, 'findings': findings}, 'participation'),
                 'crosscheck': finding_text(findings['crosscheck']),
                 'invalidation': invalidation_text(findings['risks']),
                 'assessments': assessments, **horizon}
    if scenario_sources:
        judgement['scenario_sources'] = scenario_sources
    if flows:
        judgement['fund_flow'] = flows
    if result.get('fund_flow_window') is not None:
        judgement['fund_flow_window'] = trading_fund_flows.derive(
            database, result['fund_flow_window'], evidence, run['known_at'])
    require_consistent_fund_flows(judgement)
    if event_comparisons:
        judgement['event_comparisons'] = event_comparisons
    if verified['rate_expectation'] is not None:
        judgement['rate_expectation'] = verified['rate_expectation']
    if theses:
        judgement['theses'] = theses
        evidence = valuation_evidence
    if valuations:
        judgement['valuations'] = verified['valuations']
        from . import economic_inputs, trading_theses, trading_valuation
        for item in judgement['valuations'].values():
            drivers = item.get('value_drivers') or {}
            if drivers.get('gaps'):
                asset, = item['assets']
                prior = economic_inputs.prior_drivers(previous, asset)
                drivers['progress'] = economic_inputs.progress(
                    asset, prior, drivers['gaps'], drivers.get('operating_test'), drivers.get('supply_tests'), snapshot=snapshot)
        evidence = trading_valuation.bind_fund_history(verified['valuations'], fund_histories or {}, evidence,
                                                        at=run['known_at'], snapshot=snapshot)
        if verified['thesis_keys']:
            judgement['unlinked_theses'] = verified['thesis_keys']
        # Recheck the actual normalized rows before binding the thesis evidence.
        require_thesis_scope(judgement)
        for key, ref in judgement.get('theses', {}).items():
            row = trading_theses.bound(database, ref, run['known_at'])
            if row['object_id'] != trading_theses.subject_id(key):
                raise Conflict('the valuation must refer to the named public thesis')
        if not any(v.get('holding_case') for v in judgement['valuations'].values()):
            raise ValueError('form the holding-period investment cases before using the asset valuations for policy; '
                             'record UNESTABLISHED where the original evidence cannot distinguish the explanations')
    return _save(Entities(database), kind='DECISION', object_id=_object_id(MARKET_PREFIX, subject), scope='PUBLIC',
                 payload={'subject': subject, 'market_method': MARKET_METHOD, 'result': judgement}, evidence=_evidence(evidence), run=run,
                 expected_version=expected_version, reason=judgement['conclusion'])


def _monthly(result, judgement, budget):
    compared = result.get('comparisons')
    if not isinstance(compared, list):
        raise ValueError('a basket needs a comparison of its available choices')
    choice = judgement['decision']
    selected = None if choice == 'UNRESOLVED' else _decimal(result.get('amount'), 'selected basket contribution')
    alternatives = {}
    for candidate in compared:
        if not isinstance(candidate, dict):
            raise ValueError('each comparison alternative needs its amount and reason')
        amount = _decimal(candidate.get('amount'), 'alternative amount')
        if amount in alternatives or amount > budget:
            raise ValueError('basket alternatives must be unique and fit its own budget')
        # A carried comparison must never supply a second rationale for the adopted amount.
        if amount == selected:
            alternatives[amount] = _text((judgement.get('risk_acceptance') or result).get('reason'),
                                         'reason for the selected contribution')
        else:
            alternatives[amount] = _text(candidate.get('reason'), 'trade-off at this contribution amount')
    if not {Decimal(0), budget} <= alternatives.keys():
        raise ValueError('a basket must compare its full contribution and skipping')
    judgement['comparisons'] = [{'amount': _amount_text(amount), 'reason': alternatives[amount]}
                               for amount in sorted(alternatives)]
    if choice == 'UNRESOLVED':
        if result.get('amount') is not None or result.get('runner_up_amount') is not None:
            raise ValueError('an unresolved basket has no selected amount or runner_up_amount. '
                             'Keep all proposed amounts and their reasons in comparisons')
        judgement['amount'] = None
        return
    if selected not in alternatives or ((selected == 0) != (choice in {'SKIP', 'DEFER'})):
        raise ValueError('the selected contribution must match the chosen basket alternative')
    judgement['amount'] = _amount_text(selected)
    other = alternatives.keys() - {selected}
    if 'runner_up_amount' in result:
        runner_up = _decimal(result['runner_up_amount'], 'next-best contribution')
    elif len(other) == 1:
        runner_up = next(iter(other))
    else:
        raise ValueError('identify the next-best compared contribution in runner_up_amount')
    if runner_up not in other:
        raise ValueError('the next-best contribution must be a different compared alternative')
    judgement['runner_up_amount'] = _amount_text(runner_up)
    if 0 < selected < budget:
        judgement['amount_basis'] = _text(result.get('amount_basis'), 'why a partial amount beats the full plan')


def needs_nav_review(name, value):
    # GLD's official fund NAV and its US closing quote normally have different fixings.
    return ('GLD' in value.get('assets', (name,)) and value.get('reference') is not None
            and 'nav_comparison' not in value)


def monthly_price_bases(selected, choice):
    """Bind the current-price judgements used to rank the basket. Raw observations stay in basis."""
    valuations = {key: v for key, v in selected.items() if key.startswith('valuation/')}
    sources = choice.get('price_basis')
    if sources is None:
        sources = [key for key, value in valuations.items() if value.get('price_implication') and not needs_nav_review(key, value)]
    elif not isinstance(sources, list):
        sources = [sources]
    supporting = choice.get('supporting_price_bases', [])
    if not isinstance(supporting, list):
        raise ValueError('supporting_price_bases must list the other bound price judgements')
    sources = [*sources, *supporting]
    if not sources:
        raise ValueError('a ranked basket needs a frozen judgement about the value at the compared price')
    anchors = {}
    for source in sources:
        name = source.get('valuation') if isinstance(source, dict) else source
        if not isinstance(name, str) or name not in valuations or name in anchors:
            raise ValueError('cite each decisive bound valuation once in price_basis')
        implication = valuations[name].get('price_implication')
        if not implication:
            raise ValueError('complete the current-price judgement for ' + name + ' before ranking the basket')
        if needs_nav_review(name, valuations[name]):
            raise ValueError('the fund price and NAV fixing have not been compared; rank from another decisive valuation '
                             'or reassess the fund without treating their difference as a cost')
        anchor = {'valuation': name, 'quote': implication}
        if isinstance(source, dict) and source != anchor:
            raise ValueError('price_basis must cite the current frozen price implication for ' + name)
        anchors[name] = anchor
    return list(anchors.values())


RANKING_FIELDS = ('assessment', 'basis', 'price_implication', 'driver', 'alternative',
                  'priced_in', 'claim', 'conclusion', 'reason', 'baseline')


def cycle_evidence(database, inputs, at):
    """Offer the same citations that a personal decision can bind, distinct from report field paths."""
    from . import trading_theses
    evidence = {}
    for name, ref in inputs.items():
        if name.startswith('thesis/'):
            thesis = trading_theses.bound(database, ref, at)['payload']
            evidence[name] = {k: {'source': name, 'quote': thesis[k]} for k in trading_theses.THESIS_FIELDS
                              if k in RANKING_FIELDS and isinstance(thesis.get(k), str) and thesis[k].strip()}
        elif name == 'primary' and isinstance(ref, str) and ref.strip():
            evidence[name] = {'source': name, 'quote': ref}
    return evidence


def _ranking_basis(database, selected, anchor, at, *, field='comparison_at_price.ranking_basis'):
    """Bind the reason for preferring an amount to a public input independent of the basket simulation."""
    if isinstance(anchor, dict) and 'state' in anchor and isinstance(anchor.get('source'), str):
        ref = selected.get(anchor['source'])
        if (anchor['source'].startswith('valuation/') and isinstance(ref, dict)
                and (ref.get('holding_case') or {}).get('state') == anchor['state']
                and ref.get('assessment') == anchor.get('quote')):
            anchor = {k: v for k, v in anchor.items() if k != 'state'}
    if not isinstance(anchor, dict) or set(anchor) != {'source', 'quote'}:
        raise ValueError('in ' + field + ' cite {source,quote} from a selected public market input')
    name = _text(anchor['source'], 'bound market input used to rank the amounts')
    quote = _text(anchor['quote'], 'decisive passage in the frozen market input')
    value = selected.get(name)
    if name.startswith('thesis/') and value:
        from . import trading_theses
        value = trading_theses.bound(database, value, at)['payload']
    if isinstance(value, dict):
        passages = [value.get(k) for k in RANKING_FIELDS]
    else:
        passages = value if isinstance(value, list) else [value]
    if not any(isinstance(p, str) and quote in p for p in passages):
        raise ValueError(field + ' quote must occur in the cited frozen market input from market_refs')
    return {'source': name, 'quote': quote}


def _monthly_reason(policy, choice, rationale):
    group = '／'.join(policy['inputs']['weights'])
    action = {'DEFER': '暂缓该期定投', 'SKIP': '跳过该期定投', 'CONTINUE': '按本轮计划投入'}[choice['decision']]
    unit = policy['currency']
    if choice['decision'] == 'SKIP':
        # The rendered action already supplies this exact standalone statement.
        rationale = re.sub(r'^(?:本期|当期)(?:不投|不投入|不定投|不参与定投)。\s*(?=\S)', '', rationale)
    deadline = '，复评期限 ' + choice['defer_until'] if choice.get('defer_until') else ''
    constraint = choice.get('account_constraint')
    if constraint and Decimal(choice['amount']) < Decimal(policy['budget']):
        difference = _amount_text(Decimal(policy['budget']) - Decimal(choice['amount']))
        cause = '本期可用资金不足' if constraint['kind'] == 'FUNDING' else constraint['exposure'] + ' 的敞口限制了新增投入'
        return (f"{choice['planned_date']} {group} 组{action}，{cause}，由 {policy['budget']} {unit} "
                f"调至 {choice['amount']} {unit}，减少 {difference} {unit}{deadline}。{rationale}")
    return f"{choice['planned_date']} {group} 组{action}，建议 {choice['amount']} {unit}{deadline}。{rationale}"


def _return_percent(value):
    try:
        rate = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError('give a scenario total return in percent') from error
    if not rate.is_finite() or rate < -100:
        raise ValueError('a cash or unlevered spot scenario return must be finite and at least -100 percent')
    return rate


def _dated_scenario(case, policy, horizon):
    """Bind two gross price moves, not an expected return or a settlement price."""
    start = case.get('matched_start')
    table = policy.get('price_windows') or {}
    days = table.get('days')
    if (not days or set(policy['inputs']['weights']) != {'BNB','BTC'} or
            policy['currency'] not in ('USDC','USDT') or case.get('net_returns') or
            not re.fullmatch(str(days)+r'\s*(?:天|日|days?)',horizon.strip(),re.I)):
        if start is not None:
            raise ValueError('matched_start 须取本组同期限的已核价格。horizon 用天数和单位，按费前涨跌另给 costs')
        return case, None
    rates = case.get('returns_pct')
    samples = table['samples']
    def matches(row):
        if not isinstance(rates,dict) or rates.keys() != row['returns_pct'].keys():
            return False
        return all(abs(_return_percent(rates[k])-Decimal(pct)) <= Decimal('0.0000005')
                   for k,pct in row['returns_pct'].items())
    if start is None:
        # A manual case can coincide with a known pair. Describe only the
        # numerical match, without claiming which research the author used.
        dates = [d for d,r in samples.items() if matches(r)]
        if len(dates)!=1:
            return case, None
        row = samples[dates[0]]
        return case, {'from':dates[0], 'to':row['to'], 'days':days, 'basis':'SAME_PRICE_MOVES'}
    if not isinstance(start,str) or start not in samples:
        raise ValueError('matched_start 只用本轮 price_windows.samples 的起日。没有同窗记录时另给独立假设')
    row = samples[start]
    if 'returns_pct' in case and not matches(row):
        raise Conflict('所给两项涨跌与 matched_start 原价格不符。同窗试算可省 returns_pct。独立假设不要标为原窗口')
    return {**case, 'returns_pct':row['returns_pct']}, {
        'from':start, 'to':row['to'], 'days':days, 'basis':'MATCHED_CHANGES_UNCHANGED_FX'}


def monthly_checkpoint(value, policy, planned_date):
    """Use the same policy-local date on the draft and the adopted comparison."""
    if value is None or value == '':
        return None
    message = ('comparison_at_price.checkpoint 用带时区的 ISO 日期时间。'
               '持有期写 holding_period，收益期限写 horizon')
    if not isinstance(value, str):
        raise ValueError(message)
    # The host's Python 3.9 accepts only extended ISO dates, times and offsets.
    # Expand the compact spellings the service accepts, without inferring any zone.
    match = re.fullmatch(r'(\d{4}-\d{2}-\d{2}|\d{8})[Tt ](\d{2}(?::\d{2}(?::\d{2})?)?|\d{4}|\d{6})'
                         r'(?:[.,](\d+))?(Z|[+-]\d{2}(?::?\d{2})?)', value)
    if match:
        day, clock, fraction, zone = match.groups()
        if len(day) == 8:
            day = f'{day[:4]}-{day[4:6]}-{day[6:]}'
        if ':' not in clock:
            clock = ':'.join(clock[i:i+2] for i in range(0, len(clock), 2))
        if len(zone) in (3, 5):
            zone = zone[:3] + ':' + (zone[3:] or '00')
        value = day + 'T' + clock + ('.' + fraction if fraction else '') + zone
    try:
        point = utc(value)
    except (ValueError, OverflowError):
        raise ValueError(message) from None
    if not planned_date or not policy.get('calendar'):
        raise ValueError('comparison_at_price.checkpoint 缺本组计划日或政策时区，先核当期定投安排')
    if point.astimezone(ZoneInfo(policy['calendar'])).date().isoformat() <= planned_date:
        raise ValueError(f"comparison_at_price.checkpoint 按本组 {policy['calendar']} 时区须晚于计划日 {planned_date}")
    return point.isoformat()


def _basket_comparison(raw, policy, judgement):
    from .trading_comparison import monthly_outcomes, monthly_paths
    if not isinstance(raw, dict):
        raise ValueError('supply the investment holding period, what would reverse the choice and any comparable cases')
    holding = _text(raw.get('holding_period'), 'holding_period for the investment purpose (next review belongs in conditions)')
    comparison = {'holding_period': holding,
                  'horizon': _text(raw.get('horizon', holding), 'common time horizon of the scenario returns'),
                  'switch_when': _text(raw.get('switch_when'), 'observable change that would reverse the choice')}
    point = monthly_checkpoint(raw.get('checkpoint'), policy, judgement['planned_date'])
    if point:
        comparison['checkpoint'] = point
    elif not raw.get('gap'):
        raise ValueError('set checkpoint after the planned date for the return test, or explain the evidence gap')
    cases = raw.get('cases', [])
    if not isinstance(cases, list):
        raise ValueError('cases must be a list of comparable scenarios')
    weights = policy['inputs']['weights']
    # An open question has no winning amount. Measure scenarios from the
    # policy budget without turning that reference into an investment call.
    unranked = judgement['decision'] == 'UNRESOLVED'
    reference = _amount_text(Decimal(policy['budget'] if unranked else judgement['amount']))
    if unranked and len(judgement['comparisons']) < 3:
        comparison['partial_gap'] = _text(raw.get('partial_gap'), 'why no partial amount can be tested')
    paths = monthly_paths(weights, policy['budget'], judgement, raw.get('research_amounts'))
    comparison['paths'] = paths
    tests = raw.get('branches')
    if tests is not None:
        if not isinstance(tests, list) or not tests:
            raise ValueError('branches are conditional alternatives [{when,amount}] using the measured amounts')
        branches = []
        for test in tests:
            if not isinstance(test, dict) or set(test) != {'when', 'amount'}:
                raise ValueError('each amount switch has one observable when and one compared amount')
            when = _text(test['when'], 'which observable outcome changes the contribution')
            amount = _amount_text(_decimal(test['amount'], 'conditional amount'))
            if (amount not in paths or amount == judgement.get('amount')
                    or any(branch['when'] == when for branch in branches)):
                raise ValueError('each distinct test must select a different measured alternative to the current plan')
            branches.append({'when': when, 'amount': amount})
        comparison['branches'] = branches
    if unranked and len({b['amount'] for b in comparison.get('branches', ())}) < 2:
        raise ValueError('show which two distinct outcomes can reverse this amount in comparison_at_price.branches '
                         '[{when,amount}]. If they select the same amount, rank it and isolate payment constraints')
    if 'research' in paths:
        comparison['research_reason'] = _text(raw.get('research_reason'), 'why this changed mix merits research only')
    if 'risk_tradeoff' in raw:
        if unranked or Decimal(judgement['amount']) >= Decimal(policy['budget']):
            raise ValueError('use risk_tradeoff only for a chosen reduction in the dated contribution')
        comparison['risk_tradeoff'] = raw['risk_tradeoff']
    if raw.get('gap'):
        comparison['gap'] = _text(raw['gap'], 'missing comparison evidence and what would close it')
    if len(cases) < 2 and not comparison.get('gap'):
        raise ValueError('test the cost of waiting and the risk of investing or identify the missing comparison evidence in gap')
    def period_key(value):
        if isinstance(value, str):
            return re.sub(r'^(\d+)\s*(?:天|日|days?)$', r'\1天', value.strip(), flags=re.I)

    reported = set()
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError('each measured scenario needs an assumption and comparable net returns')
        if any(period_key(case[key]) != period_key(comparison[key]) for key in case.keys() & {'horizon', 'holding_period'}):
            raise ValueError('各收益情景须以同一期间比较。持有安排填 comparison_at_price.holding_period，'
                             '收益期限统一填 comparison_at_price.horizon，不能在 cases 内另设期限')
        assumption = _text(case.get('assumption'), 'basis and assumptions of the scenario')
        tested, period = _dated_scenario(case, policy, comparison['horizon'])
        measured = monthly_outcomes(paths, reference, tested)
        if period:
            measured['price_window'] = period
        if unranked:
            if 'report_as' in case:
                raise ValueError('report_as requires a selected and a runner-up amount')
            measured['full_minus'] = measured.pop('selected_minus')
            comparison.setdefault('cases', []).append(dict(measured, assumption=assumption))
            continue
        if 'report_as' in case:
            label = case['report_as']
            if label not in ('BASE', 'STRESS') or label in reported:
                raise ValueError('identify one BASE and one STRESS case for the reported contribution difference')
            reported.add(label)
            measured['report_as'] = label
        runner = judgement['runner_up_amount']
        difference = Decimal(measured['selected_minus'][runner]['net'])
        advantage = difference if Decimal(reference) > Decimal(runner) else -difference
        comparison.setdefault('cases', []).append(dict(measured, assumption=assumption,
                                                        more_invested_advantage=_amount_text(advantage)))
    return comparison


def _monthly_amount_pair(text, unit):
    amount = r'(?<![\d.])[+＋−-]\s*\d+(?:,\d{3})*(?:\.\d+)?\s*'
    currency = re.escape(unit)
    pair = amount + '(?:' + currency + r'\s*)?[／/、，,和与]\s*' + amount + currency
    # An explicit label on each leg may share the final currency. Do
    # not join unrelated numbers, percentages or different currencies.
    labelled = (r'基础\s*' + amount + '(?:' + currency + r'\s*)?[／/、，,和与]\s*'
                r'(?:压力|不利)\s*' + amount + currency + r'(?![A-Z%％])')
    if re.search(pair, text, re.I) or re.search(labelled, text, re.I):
        return True
    return any('基础' in line and ('压力' in line or '不利' in line)
               and len(re.findall(amount + currency, line, re.I)) >= 2
               for line in re.split(r'[。！？\n]', text))


def manual_spot_pair(comparison, unit):
    """The preview and adoption must recognize the same signed amounts."""
    gap = comparison.get('gap') if isinstance(comparison, dict) else None
    return bool(unit and isinstance(gap, str) and gap and _monthly_amount_pair(gap, unit))


def _bind_monthly_spot(comparison, view):
    if view is None:
        return
    if view.get('summary') and manual_spot_pair(comparison, view['currency']):
        raise ValueError('keep comparison_at_price.gap for missing evidence and its impact only. '
                         'Remove the manual amount pair. Compare full_minus, partial_minus_cash and the '
                         'pre-fee reference_scenarios separately in the monthly preview')
    comparison['current_spot'] = view


def displayed_scenario_pair(text, amount, unit, base, stress, *, historical=None):
    """Only recognize a fully labelled, signed pair on the one stated principal.

    This is a rendering check, never evidence for a choice. Multiple lots,
    percentages, unsigned levels and opposing estimates need the full table.
    """
    text = re.sub(r'\s+', '', text).translate(str.maketrans('＋−－', '+--'))
    if not text or not amount or not unit:
        return False
    currency = re.escape(unit)
    principal = _amount_text(Decimal(amount))
    sized = re.escape(principal) + (r'0*' if '.' in principal else r'(?:\.0+)?')
    marker = re.search(r'(?<![\d.+-])' + sized + currency + r'(?![A-Z])', text)
    if not marker or re.search(r'其他档|另一档|更大|加倍|翻倍|另投|大档|每股|每份|若改投', text):
        return False
    # A second principal before the payoffs makes the attribution ambiguous.
    signed = r'[+-]\d+\.\d{2,}(?![\d.%％]|[Bb][Pp])'
    money = r'(?:' + currency + r')?(?![A-Za-z])'
    values = list(re.finditer(signed + money, text))
    if len(values) != (3 if historical is not None else 2):
        return False
    principals = re.findall(r'(?<![\d.+-])\d+(?:\.\d+)?(?:USDC|USDT|USD)(?![A-Z])', text[:values[-1].start()])
    if len(principals) != 1 or values[0].start() < marker.end():
        return False

    def shown(label, expected, start):
        results = list(re.finditer(label + r'(' + signed + ')' + money, text[start:]))
        return (len(results) == 1 and Decimal(results[0][1]) != 0
                and results[0][1] == f'{Decimal(expected):+.2f}')

    return (shown(r'基础(?:情景)?(?:净差|差额)?(?:约|为)?', base, marker.end())
            and shown(r'压力(?:情景)?(?:净差|差额)?(?:约|为)?', stress, marker.end())
            and (historical is None or shown(r'历史[^。！？；\d+-]{0,14}反例(?:同档)?', historical, marker.end())))


def _flat_scenario_note(tests):
    # monthly_outcomes uses a return for every asset. A fee or execution
    # gap does not turn a full scenario into a partial valuation. Report
    # only an actual assumption common to both displayed scenarios.
    if any(case.get('price_window') for case in tests.values()):
        return ''
    rates = [case.get('returns_pct') or {} for case in tests.values()]
    flat = sorted(asset for asset in rates[0] if all(asset in row and Decimal(row[asset]) == 0 for row in rates))
    return '两种情景均假设 ' + '、'.join(flat) + ' 的回报率为 0%。' if flat else ''


def legacy_monthly_pair(choice, tests, generated):
    """Recognize the old machine sentence without changing a saved reason."""
    if generated and (choice.get('comparison_at_price') or {}).get('gap'):
        return ' 只比较可估值部分。' + generated.removeprefix(' ' + _flat_scenario_note(tests))


def paired_amount_issue(reason, unit):
    if isinstance(reason, str) and unit and any(
            '基础' in s and '压力' in s and (_monthly_amount_pair(s, unit) or '基础情景净差约' in s)
            for s in re.split(r'[。！？\n]', reason)):
        return '使用 report_as 时，定投 reason 只写取舍，移除手写的基础和压力两笔净差。正式金额按本轮备选与费用计算'


def _monthly_rationale(policy, judgement, reason):
    """Use the actual runner-up, direction, cash return and fees of the frozen decision."""
    comparison = judgement['comparison_at_price']
    runner = judgement['runner_up_amount']
    tests = {case['report_as']:case for case in comparison.get('cases', []) if 'report_as' in case}
    values = {k: Decimal(v['selected_minus'][runner]['net']) for k,v in tests.items()}
    if not values:
        return reason
    if values.keys() != {'BASE', 'STRESS'}:
        raise ValueError('pair the reported BASE and STRESS cases or omit both labels')
    unit = policy['currency']
    if issue := paired_amount_issue(reason, unit):
        raise ValueError(issue)
    def basis(case):
        if case.get('net_returns'):
            return '已扣费'
        if case.get('costs') and all(Decimal(case['costs'][key]) == 0 for key in (judgement['amount'], runner)):
            return '费前'
        return '扣除假定费用后'

    common = basis(tests['BASE']) if basis(tests['BASE']) == basis(tests['STRESS']) else ''

    def outcome(k, label):
        case = tests[k]
        if period := case.get('price_window'):
            label = f"{period['from']} 至 {period['to']}"
        fee = '' if common else basis(case)
        return f"{label} {fee}{values[k]:+.2f} {unit}"

    dated = sum(bool(case.get('price_window')) for case in tests.values())
    scope = '同一持有期内，'
    if dated:
        computed = all((case.get('price_window') or {}).get('basis') == 'MATCHED_CHANGES_UNCHANGED_FX'
                       for case in tests.values())
        scope = ('按历史涨跌、汇率不变试算，' if computed else
                 '所标日期为涨跌相同的历史区间。按汇率不变试算，')
    scope = _flat_scenario_note(tests) + scope
    return (f"{reason} {scope}{judgement['amount']} 相对 {runner} {unit} 的{common}差额分别为"
            f"{outcome('BASE', '基础情景')}、{outcome('STRESS', '压力情景')}。")


def _current_cash_test(view, choice, full):
    if not view:
        return
    selected, unit = choice['amount'], view.get('currency')
    trial = selected if selected != '0' else choice['runner_up_amount']
    delta = ((view.get('full_minus') or {}).get('0') if trial == full else
             (view.get('partial_minus_cash') or {}).get(trial)) or {}
    loss = delta.get('loss_test')
    if not loss or not unit or not delta.get('unvalued'):
        return
    names = '、'.join(delta['unvalued'])
    term = delta.get('horizon_days')
    horizon = f"{term} 天" if term else '同一持有期'
    words = (f"按本轮卖盘和同档买卖费率，若 {names} 原价退出，投入 {trial} {unit} 相对留现，"
             f"{horizon}基础净差 {Decimal(loss['base']['if_flat']):+.2f}、"
             f"压力净差 {Decimal(loss['adverse']['if_flat']):+.2f} {unit}。")
    hurdle = delta.get('unvalued_proceeds_to_match') or {}
    if 'base' in hurdle and Decimal(hurdle['base']) > 0:
        words += f"基础情景下 {names} 净回款约需 {Decimal(hurdle['base']):.2f} {unit} 才打平。"
    return words


def basket_update(base, payload):
    if not base or payload['policy']['kind'] != 'TOPUP':
        return None
    from .trading_proportional import group_update, payment_transitions
    prior = base.get('allocation_terms', {}).get(payload['subject'], {})
    plan = payload['result']['topup']
    group = group_update(prior.get('groups'), plan)
    payments = payment_transitions(prior.get('payment'), plan)
    if not payments:
        return group
    impact = 'PLAN' if group and group[0] == 'PLAN' else 'RISK'
    return impact, (group[1] if group else '') + ''.join(payments)


def allocation_decision_text(payload, *, base=None):
    choice = payload['result']
    if payload['policy']['kind'] == 'TOPUP':
        from .trading_proportional import summary
        if choice['topup'].get('decision_version') != 3 or not choice['topup'].get('groups'):
            return None
        update = basket_update(base, payload)
        return (update[1] + ' ' if update else '') + summary(choice)
    if payload['policy']['kind'] == 'OPPORTUNITY' and payload.get('allocation_method') == ALLOCATION_METHOD:
        policy = payload['policy']
        action = {'WAIT': '等待', 'PARTICIPATE': '参与', 'AVOID': '回避', 'UNRESOLVED': '待复评'}[choice['decision']]
        asset = policy.get('asset', '')
        amount = choice.get('amount')
        size = ('，建议 ' + amount + ' ' + policy['currency']) if amount is not None else ''
        name = f'独立 {asset} 现货机会' if asset else '独立现货机会'
        return f"{choice.get('month', '')} {name}{action}{size}。".lstrip() + choice['reason']
    return monthly_decision_text(choice)


def monthly_explanation(choice):
    """Present the same comparison once. Do not edit the adopted rationale."""
    reason = choice['reason']
    comparison = choice.get('comparison_at_price') or {}
    study = comparison.get('risk_tradeoff') or {}
    why, unit = study.get('why'), study.get('currency')
    runner = choice.get('runner_up_amount')
    if (choice.get('amount') != '0' or not runner or not why or not unit or reason.count(why) != 1
            or re.search('相对|少投|差额|留现|费后|净差', why)):
        return reason
    # The observed profit of investing and the cost of skipping are
    # opposite signs of one comparison only at the same horizon and cost.
    tests = {c['report_as']: c for c in comparison.get('cases', []) if c.get('report_as')}
    if tests.keys() != {'BASE','STRESS'}:
        return reason
    for case in tests.values():
        if (case.get('price_window') or case.get('net_returns') or case.get('cash_pct') is None
                or Decimal(case['cash_pct']) or any(Decimal((case.get('costs') or {}).get(k,'1')) for k in ('0',runner))
                or (case.get('selected_minus') or {}).get(runner,{}).get('net') is None):
            return reason
    base, stress = (-Decimal(tests[k]['selected_minus'][runner]['net']) for k in ('BASE','STRESS'))
    if not displayed_scenario_pair(why, runner, unit, base, stress):
        return reason
    # Remove only the exact generated sentence, never an authored passage.
    generated = _monthly_rationale({'currency': unit}, choice, '')
    if generated and generated not in reason:
        generated = legacy_monthly_pair(choice, tests, generated)
    if not generated or reason.count(generated) != 1 or reason.index(generated) < reason.index(why) + len(why):
        return reason
    intro = _flat_scenario_note(tests) + '以下是投入相对留现的费前差额。'
    return reason.replace(generated, '', 1).replace(why, intro + why, 1)


def monthly_decision_text(choice):
    if 'planned_date' in choice:
        comparison = choice.get('comparison_at_price') or {}
        research = comparison.get('paths', {}).get('research')
        reason = monthly_explanation(choice)
        if not research:
            return reason
        amount = _amount_text(sum(Decimal(x) for x in research['assets'].values()))
        text = reason + ' 仅作对照，改配后合计 ' + amount + '，' + comparison['research_reason']
        spot = comparison.get('current_spot', {})
        change = spot.get('full_minus', {}).get('research', {})
        if change.get('net_quantity'):
            units = '、'.join(f"{a} {Decimal(n):+f}" for a, n in change['net_quantity'].items())
            text += (f" 按本轮盘口和费率试算，基准相对改配的支出差 {Decimal(change['extra_spent']):+.2f} "
                     f"{spot['currency']}，扣费后数量差为 {units}。计划日需重核。")
        return text
    comparison = choice.get('comparison_at_price')
    if not comparison:
        return None
    if 'holding_period' in comparison:
        return choice['reason']
    # Earlier decisions stored the adopted explanation in separate passages.
    parts = [choice['reason']]
    for sentence in (choice['opportunity_cost'], comparison['switch_when'], choice.get('month_close_reason')):
        if sentence and not any(sentence in part for part in parts):
            parts.append(sentence)
    return '\n\n'.join(parts)


def _next_month(day):
    year, month = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    return date(year, month, 1)


def contribution_schedule(policy, at, previous=None, *, run_ref=None):
    zone = ZoneInfo(policy['calendar'])
    today = utc(at).astimezone(zone).date()
    day = policy['day_of_month']
    anchor = today.replace(day=min(day, monthrange(today.year, today.month)[1]))
    first = policy.get('first_plan_date')
    if first and anchor < date.fromisoformat(first):
        return {'planned_date': first}
    payload = (previous or {}).get('payload', {})
    prior = payload.get('result', {})
    if (run_ref is not None and previous and previous.get('source_ref') == run_ref
            and prior.get('settled_deferral') and prior.get('planned_date') == anchor.isoformat()):
        return {'planned_date': prior['planned_date']}
    until = None
    if (prior.get('decision') == 'DEFER' and payload.get('allocation_method') == ALLOCATION_METHOD
            and previous.get('known_ms', 0) <= millis(at)):
        if prior.get('planned_date') == anchor.isoformat():
            mandate = payload.get('policy', {})
            same_budget = all(mandate.get(k) == policy.get(k) for k in ('budget', 'currency', 'calendar', 'day_of_month'))
            if same_budget and mandate.get('weights') == policy['inputs']['weights']:
                until = prior.get('defer_until')
    following = _next_month(anchor)
    boundary = datetime(following.year, following.month, 1, tzinfo=zone)
    if until and utc(at) < utc(until) <= boundary and utc(until).astimezone(zone).date() >= anchor:
        return {'planned_date': anchor.isoformat(), 'deferred_until': until}
    if today > anchor:
        anchor = following.replace(day=min(day, monthrange(following.year, following.month)[1]))
    return {'planned_date': anchor.isoformat()}


def in_month_window(policy, schedule, at):
    """Remaining calendar dates for this contribution, never a presumed market session."""
    zone = ZoneInfo(policy['calendar'])
    target = date.fromisoformat(schedule['planned_date'])
    last = target.replace(day=monthrange(target.year, target.month)[1])
    deadline = schedule.get('deferred_until')
    if deadline:
        last = min(last, utc(deadline).astimezone(zone).date())
    first = max(target, utc(at).astimezone(zone).date())
    return {'calendar': policy['calendar'], 'planned_date': target.isoformat(),
            'last_date': last.isoformat(), 'later_dates': max(0, (last - first).days),
            **({'prior_deadline': deadline} if deadline else {})}


def _timing_comparison(policy, schedule, at, result, choice):
    """Zero units now can preserve this month's option or close it. Keep price paths unique."""
    action = choice['decision']
    reason = _text(result.get('timing_reason'), 'result.timing_reason 需比较计划日投入、月内延期复评与本期不投，说明可改变排序的事实及等待代价')
    window = in_month_window(policy, schedule, at)
    # Gross exposure at the delayed review, relative to keeping the same
    # cash at par. This is a sensitivity, never a forecast or a hurdle.
    amounts = [row['amount'] for row in choice['comparisons'] if Decimal(row['amount']) > 0]
    timing = {'window': window, 'reason': reason, 'currency': policy['currency'],
              'gross_per_pct_vs_cash': {n: _amount_text(Decimal(n) / 100) for n in amounts}}
    if action == 'DEFER':
        end = utc(choice['defer_until'])
        zone = ZoneInfo(policy['calendar'])
        target = date.fromisoformat(choice['planned_date'])
        start = datetime(target.year, target.month, target.day, tzinfo=zone)
        if end <= start:
            raise ValueError('defer_until must leave time to review this contribution on or after the plan date')
        # Before the plan date a short-lived market assessment must be
        # revisited before expiry. Such a check never discharges the
        # actual in-month review if the deferral is still preferred then.
        expiry = utc(choice['valid_until'])
        dates = [utc(c['review_at']) for c in choice['conditions']]
        reviews = [d for d in dates if utc(at) < d <= min(end, expiry)]
        pending = [d for d in reviews if start <= d and d.astimezone(zone).date() < _next_month(target)]
        rolling = utc(at) < expiry < start
        if not pending and not (rolling and reviews):
            raise ValueError('DEFER 须在计划日或之后、本月内且不晚于 defer_until 留有真实复评，判断提前到期时先在有效期内复核')
        timing.update(defer_until=choice['defer_until'], review_at=min(pending or reviews).isoformat(),
                      review_stage='BEFORE_PLAN' if rolling else 'IN_MONTH')
    elif result.get('defer_until') is not None:
        raise ValueError('only an adopted DEFER may reserve an in-month deferral deadline')
    return timing


def planned_date(policy, at, previous=None):
    return contribution_schedule(policy, at, previous)['planned_date']


def contribution_funding(funds, unit, day, at):
    """Scheduled principal and current settlement capacity answer different questions."""
    from .trading_accounts import STABLECOINS, STABLE_POOL
    from .trading_topup import cash_forecast
    pool = funds.get('pool') or {}
    immediate = (funds.get('eligible') or {}).get(unit)
    source = (funds.get('cash_sources') or {}).get(unit, {})
    hold = Decimal(pool.get('holds_by_currency', {}).get(unit, '0'))

    def net(value):
        return _amount_text(max(Decimal(0), Decimal(value) - hold)) if value is not None else None

    immediate = net(immediate)
    payment = {'currency': unit, 'available_now': net(source.get('spot_free')),
               'verified_with_transfers': immediate, 'status': 'UNVERIFIED',
               'gaps': dict(pool.get('funding_gaps', {})), 'holds': dict(pool.get('hold_gaps', {}))}
    result = {'planned_date': day, 'currency': STABLE_POOL if unit in STABLECOINS else unit,
              'scheduled': None, 'capacity': None, 'status': 'UNVERIFIED', 'payment': payment}
    if unit in STABLECOINS:
        dates = pool.get('scheduled_dates') or {}
        result['scheduled'] = dates.get(day)
        if not at or pool.get('outstanding') is None or day not in dates:
            return result
        scheduled = Decimal(dates[day])

        def capacity(planning):
            rows = cash_forecast(funds, Decimal(pool['outstanding']), Decimal(0), at, planning=planning)
            row = next((r for r in rows or () if r['date'] == day), None)
            return max(Decimal(0), scheduled + Decimal(row['balance'])) if row else None

        verified, projected = capacity(False), capacity(True)
        complete = pool.get('complete') is True and not pool.get('hold_gaps')
        planning_complete = pool.get('planning_complete', complete) is True and not pool.get('hold_gaps')
        result['currency'] = pool.get('currency', STABLE_POOL)
        payment['dated_currency'] = result['currency']
    else:
        result['scheduled'] = (funds.get('monthly') or {}).get(unit)
        if result['scheduled'] is None or immediate is None:
            return result
        scheduled = Decimal(result['scheduled'])
        verified = projected = Decimal(immediate)
        complete = planning_complete = (funds.get('funding_coverage') or {}).get(unit) is True
    if verified is not None:
        payment['dated_floor'] = _amount_text(verified)
        payment['status'] = 'COVERED' if verified >= scheduled else 'SHORTFALL' if complete else 'UNVERIFIED'
    if projected is not None:
        result['capacity'] = _amount_text(projected)
        if projected >= scheduled:
            result['status'] = 'COVERED' if payment['status'] == 'COVERED' else 'PROJECTED'
        elif planning_complete:
            result['status'] = 'SHORTFALL'
    return result


def concentration_paths(policy, requested, amounts):
    """Use one set of marks for the numerator, denominator and proposed outlay."""
    from .trading_accounts import risk_groups
    funds = (policy.get('account_view') or {}).get('planning_funds') or {}
    if not requested or not isinstance(requested, str):
        return
    group = next((name for name, members in risk_groups(funds).items() if requested in members), requested)
    exposure = funds.get('exposures', {}).get(group)
    if not exposure or exposure.get('value_usd') is None:
        return
    current = funds.get('wallet_mark')
    # A partial refresh must never manufacture a whole-account percentage.
    if not current and (exposure.get('distinct_wallet_times') or
                        any(a in funds.get('prior_quantity_times', {}) for a in exposure['assets'])):
        return
    unit = policy['currency']
    total = (current or funds).get('total_usd')
    rate = (current or funds).get('usd_per_unit', {}).get(unit)
    if not rate or Decimal(rate) <= 0 or not total or Decimal(total) <= 0:
        return
    weights = policy['inputs']['weights']
    fraction = sum((Decimal(str(weights.get(a, 0))) for a in exposure['assets']), Decimal(0)) / 100
    if fraction <= 0:
        return
    held = Decimal(exposure['value_usd'])
    paths = {}
    for amount in sorted(amounts):
        value = held + amount * Decimal(rate) * fraction
        paths[_amount_text(amount)] = {'value_usd': _amount_text(value),
                                       'account_pct': _amount_text(value * 100 / Decimal(total))}
    return {'exposure': group, 'assets': exposure['assets'], 'current_usd': exposure['value_usd'],
            'total_usd': total, 'alternatives': paths,
            **({'wallet_mark': current} if current else {})}


def account_constraint(result, policy, selected=None, *, at=None):
    constraint = result.get('account_constraint')
    if constraint is None:
        return None
    view = policy.get('account_view', {})
    funds = view.get('planning_funds', {})
    if not isinstance(constraint, dict) or not view.get('basis') or constraint.get('basis') != view['basis']:
        raise Conflict('bind the account exception to the reconciled whole-account snapshot')
    kind = constraint.get('kind')
    unit = policy['currency']
    if kind in ('FUNDING', 'FUNDING_GAP'):
        facts = contribution_funding(funds, unit, result.get('planned_date'), at)
        if kind == 'FUNDING_GAP':
            if (result.get('decision') != 'UNRESOLVED' or result.get('amount') is not None
                    or facts['status'] != 'UNVERIFIED'):
                raise ValueError('FUNDING_GAP requires an uncertain source of planning principal that changes '
                                 'the amount. A redemption limit or pending payment alone cannot stop a plan. '
                                 'For investment risk use case_basis and material_risk')
        elif facts['status'] != 'SHORTFALL':
            raise ValueError('a confirmed funding shortfall requires complete dated coverage')
    elif kind == 'CONCENTRATION':
        amounts = {_decimal(c.get('amount'), 'compared contribution') for c in result.get('comparisons', ())}
        budget = Decimal(policy['budget'])
        if (not {Decimal(0), budget} <= amounts or not any(0 < a < budget for a in amounts)
                or any(a > budget for a in amounts)):
            raise ValueError('compare full, reduced and zero contributions for the affected risk exposure')
        facts = concentration_paths(policy, constraint.get('exposure'), amounts)
        if not facts:
            raise Conflict('identify the measured risk group, whole-account value and settlement-currency valuation')
        group, paths, weights = facts['exposure'], facts['alternatives'], policy['inputs']['weights']
        limit = constraint.get('policy_limit_pct')
        if limit is not None:
            cap = _decimal(limit, 'confirmed exposure capacity in percent')
            if not 0 < cap <= 100 or not re.search(re.escape(group) + r'\s*(?:风险上限|敞口上限|exposure limit)\s*'
                    + re.escape(_amount_text(cap)) + r'\s*[%％]', str(policy['inputs'].get('constraints', '')), re.I):
                raise Conflict('use the actual group limit in the confirmed mandate')
            if Decimal(paths[_amount_text(budget)]['account_pct']) <= cap:
                raise Conflict('full investment is already inside this risk capacity')
            feasible = [a for a in amounts if Decimal(paths[_amount_text(a)]['account_pct']) <= cap]
            if result.get('amount') is not None and _decimal(result['amount'], 'selected amount') != max(feasible, default=Decimal(0)):
                raise Conflict('select the largest compared contribution consistent with the stated capacity')
            facts['policy_limit_pct'] = _amount_text(cap)
        else:
            basis = _decision_case(selected or {}, constraint.get('risk_basis'), policy, states={'IMPAIRED', 'OPEN_RISK'})
            if set(facts['assets']).isdisjoint((selected or {})[basis['source']]['assets']):
                raise Conflict('the cited risk must affect this actual correlated holding')
            scenarios = (result.get('comparison_at_price') or {}).get('cases', [])
            if len(scenarios) < 2:
                raise ValueError('compare the loss avoided and the upside foregone across the adverse and recovery cases')
            gaps = []
            for case in scenarios:
                rates = case.get('returns_pct', {})
                if rates.keys() != weights.keys():
                    raise ValueError('use the same original basket for each concentration outcome')
                gaps.append(sum(Decimal(str(w)) * _return_percent(rates[a]) / 100 for a,w in weights.items())
                            - _return_percent(case.get('cash_pct')))
            if min(gaps) >= 0 or max(gaps) <= 0:
                raise ValueError('show both the material risk of adding and the opportunity cost of waiting')
            facts.update(risk_basis=basis, risk_tradeoff=_text(constraint.get('risk_tradeoff'),
                         'why the selected exposure is tolerable and the extra concentration outweighs the cost of waiting'))
    else:
        raise ValueError('select the observed funding or concentration constraint')
    return {'kind': kind, 'basis': view['basis'], **facts,
            'reason': _text(constraint.get('reason'), 'how this exposure or cash constraint changes the contribution')}


def unresolved_contribution(target, group, budget, unit, risk, reason, gap, opportunity_cost):
    """Keep the amount and each distinct whole statement of this one decision."""
    from .trading_report import _sentence_spans
    parts = [f"{target} {group} 组基准 {budget} {unit}，以下条件会改变金额。"]
    seen = set()
    for source in (risk, reason, gap, opportunity_cost):
        for left, right in _sentence_spans(source):
            line = source[left:right]
            if line not in seen:
                seen.add(line)
                parts.append(line)
    return ' '.join(parts)


def bounded_stress_upper_pct(study, full, source):
    # Stress must actually be adverse both for the basket and for the
    # cited driver. Never value uncovered principal at zero.
    leg = next((v for v in study.get('legs', {}).values() if v['valuation'] == source), None)
    stress = study.get('by_amount', {}).get(full, {}).get('adverse', {}).get('range')
    if leg and stress:
        affected = leg.get('bounds_pct') or leg['range_pct']['adverse']
        if Decimal(affected['high']) < 0 and Decimal(stress['high']) < 0:
            return affected['high']
    return None


def bounded_stress(study, full, source):
    return bounded_stress_upper_pct(study, full, source) is not None


def _risk_departure(selected, policy, anchor, comparison, judgement, at):
    """A negative scenario can justify less exposure without a broken holding thesis."""
    from .trading_comparison import planning_scenarios
    basis = _decision_case(selected, anchor, policy, states={'IMPAIRED', 'OPEN_RISK', 'INTACT'})
    if basis['state'] == 'IMPAIRED':
        comparison.pop('risk_tradeoff', None)
        return basis
    if len(judgement['comparisons']) < 3 or not comparison.get('branches'):
        raise ValueError('compare a smaller tranche with full and zero. Give the observable condition and '
                         'revised amount in comparison_at_price.branches for a risk-based departure')
    full = _amount_text(Decimal(policy['budget']))
    if 'risk_tradeoff' in comparison:
        from .trading_quality import risk_tradeoff
        comparison['risk_tradeoff'] = risk_tradeoff(
            comparison['risk_tradeoff'], selected, policy['inputs']['weights'], policy['currency'],
            Decimal(full) - Decimal(judgement['amount']), basis, at, fund_asks=policy.get('fund_asks'))
        comparison['departure_basis'] = 'MARGINAL_RISK'
        return basis
    study = planning_scenarios(policy, selected, comparison['paths'], at)
    if bounded_stress(study, full, basis['source']):
        comparison['departure_basis'] = 'BOUNDED_STRESS'
        return basis
    cases = comparison.get('cases') or []
    assets = selected[basis['source']]['assets']
    # A sound long-term thesis need not justify the full increment today.
    # For an intact thesis require both a measured forward loss and two
    # original, same-horizon joint histories with opposite net consequences.
    matched = basis['state'] == 'INTACT'
    if matched:
        from .trading_comparison import matched_risk_sources
        eligible = matched_risk_sources(study, selected, full, policy.get('price_windows'))
        cases = [c for c in cases if (c.get('price_window') or {}).get('basis') == 'MATCHED_CHANGES_UNCHANGED_FX']
        if basis['source'] not in eligible:
            cases = []
    if comparison.get('checkpoint'):
        saved = [c for c in cases if Decimal(c['selected_minus'][full]['net']) > 0
                 and any(Decimal(c['returns_pct'][a]) < Decimal(c['cash_pct'])
                         for a in assets if a in c['returns_pct'])]
        missed = [c for c in cases if Decimal(c['selected_minus'][full]['net']) < 0]
        for down in saved:
            for up in missed:
                if down['assumption'] == up['assumption']:
                    continue
                if matched:
                    if down['price_window']['from'] == up['price_window']['from']:
                        continue
                    comparison['matched_tradeoff'] = {
                        'avoided_loss': down['price_window'], 'foregone_gain': up['price_window']}
                comparison['departure_basis'] = 'NET_TRADEOFF'
                return basis
        if saved and missed:
            raise Conflict('loss avoided and foregone upside require different supported cases[].assumption'
                           + (' and distinct matched_start dates on opposite sides' if matched else ''))
    raise Conflict('a missing quote or an open question cannot cut the contribution. Show the affected holding '
                   'risk, the same-horizon loss avoided and foregone upside, or a verified account constraint')


def bind_alternative(judgement, comparison):
    """Keep the full deviation in risk_tradeoff, and the actual second choice in the same comparison."""
    trade = comparison.get('risk_tradeoff')
    if not trade or judgement.get('runner_up_amount') is None or judgement.get('amount') is None:
        return
    trial, = comparison['increments']
    if trial.get('gap'):
        return
    chosen, other = judgement['amount'], judgement['runner_up_amount']
    if ({trial['from'], trial['to']} != {chosen, other} or trial['currency'] != trade['currency']
            or trial['period'] != trade['period'] or trial['basis'] != trade['basis']):
        raise Conflict('核本期首选与最强备选增量的期限、金额和估值口径')
    # The alternative may reduce exposure. Reverse both signed differences
    # together. Unpriced assets staying flat or being written off are tests.
    direction = Decimal(1) if other == trial['to'] else Decimal(-1)

    def signed(row):
        return {k: _amount_text(direction * Decimal(v)) for k, v in row.items()}

    data = {'selected': chosen, 'alternative': other, 'increment': trial['increment'],
            'covered_change': signed(trial['covered_change'])}
    if trial.get('unpriced'):
        data.update(unpriced_principal=trial['unpriced_principal'],
                    if_unpriced_lost=signed(trial['if_unpriced_lost']))
    trade['alternative_minus_selected'] = data


def monthly_alternatives(result):
    """Compare economic amounts, independently of the order or wording of the tests."""
    priced = result.get('comparison_at_price') or result.get('unranked_comparison') or {}
    runner = result.get('runner_up_amount')
    amounts = {_decimal(b['amount'], 'conditional amount') for b in priced.get('branches', ())}
    return {'runner_up_amount': _amount_text(_decimal(runner, 'next-best contribution')) if runner is not None else None,
            'conditional_amounts': [_amount_text(a) for a in sorted(amounts)]}


def monthly_reassessment(previous, current):
    """A changed alternative to the same recommendation warrants its own reason."""
    if (not previous.get('planned_date') or previous.get('planned_date') != current.get('planned_date')
            or previous.get('decision') != current.get('decision')
            or any(r.get('amount') is None or r.get('runner_up_amount') is None or
                   not r.get('comparison_at_price') for r in (previous, current))
            or _decimal(previous['amount'], 'prior amount') != _decimal(current['amount'], 'current amount')):
        return {}
    before, after = monthly_alternatives(previous), monthly_alternatives(current)
    return {k: {'before': before[k], 'after': after[k]} for k in before if before[k] != after[k]}


def _monthly_switch_text(choice, unit):
    comparison = choice.get('comparison_at_price') or choice.get('unranked_comparison') or {}
    branches = comparison.get('branches') or []
    if branches:
        if choice['decision'] == 'UNRESOLVED':
            return '条件试算。' + '。'.join(
                f"{b['amount']} {unit} 对应条件为{b['when'].rstrip('。，')}" for b in branches) + '。'
        def switch(branch):
            condition = branch['when'].rstrip('。， ')
            from .trading_report import terminal_amount_action
            ending = terminal_amount_action(condition, unit)
            if ending and Decimal(ending['value'].replace(',', '')) == Decimal(branch['amount']):
                prefix = condition[:ending.start()].rstrip('，, ')
                if prefix:
                    action = '重比' if '比' in ending['verb'] else '改为'
                    return f"{prefix}，{action} {branch['amount']} {unit}"
            return f"{condition}，改为 {branch['amount']} {unit}"
        return '。'.join(switch(b) for b in branches) + '。'
    return ''


def scheduled_contribution(database, result, judgement, policy, selected, run, previous):
    schedule = contribution_schedule(policy, run['known_at'], previous, run_ref=run['ref'])
    _scheduled_amount(database, result, judgement, policy, selected, run, previous, schedule)
    comparison = judgement.get('comparison_at_price') or judgement['unranked_comparison']
    timing = _timing_comparison(policy, schedule, run['known_at'], result, judgement)
    comparison['timing'] = timing
    if judgement['decision'] in ('DEFER', 'SKIP') and timing['reason'].rstrip('。') not in judgement['reason']:
        judgement['reason'] = judgement['reason'].rstrip('。') + '。' + timing['reason']
    if timing.get('review_stage') == 'BEFORE_PLAN':
        judgement['reason'] = judgement['reason'].rstrip('。') + '。计划日前先复核，届时再确认是否仍需延期。'


def _scheduled_amount(database, result, judgement, policy, selected, run, previous, schedule):
    target = schedule['planned_date']
    if result.get('planned_date') != target:
        raise Conflict('assess the contribution for the policy date ' + target)
    choice = judgement['decision']
    group = '／'.join(policy['inputs']['weights'])
    budget, unit = _amount_text(Decimal(policy['budget'])), policy['currency']
    judgement.update(planned_date=target, month=target[:7])
    if utc(run['known_at']).astimezone(ZoneInfo(policy['calendar'])).date().isoformat() == target:
        judgement['assessed_on_policy_date'] = True
    previous_payload = (previous or {}).get('payload', {})
    if schedule.get('deferred_until') and previous_payload.get('allocation_method') != ALLOCATION_METHOD:
        judgement['deferred_from'] = {'decision': binding(previous), 'until': schedule['deferred_until']}
    elif previous_payload.get('result', {}).get('planned_date') == target:
        origin = previous_payload['result'].get('deferred_from')
        if origin:
            judgement['deferred_from'] = origin
    if target < utc(run['known_at']).astimezone(ZoneInfo(policy['calendar'])).date().isoformat() and choice != 'DEFER':
        judgement['settled_deferral'] = True
    judgement['funding_check'] = contribution_funding(
        (policy.get('account_view') or {}).get('planning_funds') or policy.get('planning_funds') or {},
        unit, target, run['known_at'])
    constraint = account_constraint(result, policy, selected, at=run['known_at'])
    if constraint:
        judgement['account_constraint'] = constraint
    if choice == 'UNRESOLVED':
        _monthly(result, judgement, Decimal(budget))
        risk = _text(result.get('material_risk') or (constraint or {}).get('reason'),
                     'which material risk could reverse the scheduled allocation')
        if not constraint:
            judgement['case_basis'] = _decision_case(selected, result.get('case_basis'), policy,
                                                    states=UNRESOLVED_HOLDING_STATES)
        reason = _text(result.get('reason'), 'why the outstanding risk could change the scheduled amount')
        raw = result.get('comparison_at_price')
        if not isinstance(raw, dict):
            raise ValueError('compare this unresolved group over its holding_period and state switch_when')
        comparison = _basket_comparison({'gap': judgement['gap'], **raw}, policy, judgement)
        if raw.get('ranking_basis') is not None:
            # An exact risk anchor can support a comparison, never a ranking.
            basis = _decision_case(selected, raw['ranking_basis'], policy)
            if basis != judgement.get('case_basis'):
                raise ValueError('an unranked comparison needs no ranking_basis. Cite the unresolved risk in case_basis')
        if result.get('price_basis') is not None or result.get('supporting_price_bases'):
            comparison['price_bases'] = monthly_price_bases(selected, result)
        from .trading_quality import exception
        check = exception(result, policy['inputs']['weights'], run['known_at'], judgement['valid_until'], path=group)
        if check['issue'] == 'PRINCIPAL' and judgement['funding_check']['status'] in ('PROJECTED', 'COVERED'):
            raise Conflict('规划本金已有依据。原币支付与下期投资金额分开判断')
        if not constraint and check['asset'] not in selected[judgement['case_basis']['source']]['assets']:
            raise Conflict('未决必须关联到能翻转该组金额的实际产品')
        judgement['exception'] = check
        judgement['unranked_comparison'] = comparison
        judgement.update(material_risk=risk, amount_reason=reason, reason=unresolved_contribution(
            target, group, budget, unit, risk, reason, judgement['gap'], judgement['opportunity_cost']))
        return
    amount = _decimal(result.get('amount'), 'recommended contribution')
    if choice == 'CONTINUE' and amount == Decimal(budget):
        risks = monthly_holding_risks(selected, policy)
        if risks:
            acceptance = result.get('risk_acceptance')
            if not isinstance(acceptance, dict):
                raise ValueError('explain why the dated basket can bear its material holding risk and what would change its amount')
            judgement['risk_acceptance'] = {k: _text(acceptance.get(k), label) for k, label in (
                ('reason', 'why this exposure is tolerable at the scheduled date given its weight and holding period'),
                ('switch_when', 'what observable change would alter the scheduled amount'))}
            reason = judgement['risk_acceptance']['reason']
        else:
            reason = _text(result.get('reason'), 'why the scheduled contribution remains appropriate')
        judgement['amount'] = budget
        _monthly(result, judgement, Decimal(budget))
        comparison = _basket_comparison(result.get('comparison_at_price'), policy, judgement)
        if len(judgement['comparisons']) < 3 and not comparison.get('gap'):
            raise ValueError('compare a defensible smaller tranche as well as waiting, or explain why it cannot be sized')
        if (risks or result.get('material_risk')) and not comparison.get('branches'):
            raise ValueError('identify which observation would change the accepted risk and the resulting '
                             'alternative amount in comparison_at_price.branches')
        if result.get('price_basis') or not comparison.get('gap'):
            primary, *supporting = monthly_price_bases(selected, result)
            judgement['price_basis'] = primary
            if supporting:
                judgement['supporting_price_bases'] = supporting
        if result.get('material_risk'):
            judgement['material_risk'] = _text(result['material_risk'], 'material holding risk accepted')
        anchor = result['comparison_at_price'].get('ranking_basis')
        if anchor:
            comparison['ranking_basis'] = _ranking_basis(database, selected, anchor, run['known_at'])
        elif judgement.get('case_basis'):
            comparison['ranking_basis'] = {k: judgement['case_basis'][k] for k in ('source', 'quote')}
        elif judgement.get('price_basis'):
            price = judgement['price_basis']
            comparison['ranking_basis'] = {'source': price['valuation'], 'quote': price['quote']}
        elif constraint:
            comparison['ranking_basis'] = {'source': 'account', 'quote': constraint['reason']}
        elif not comparison.get('gap'):
            raise ValueError('identify the frozen premise used to accept the full policy amount')
        judgement.update(comparison_at_price=comparison, report_selected_amount=True)
        reason = _monthly_rationale(policy, judgement, reason)
        if risks:
            reason = ' '.join(dict.fromkeys((reason, judgement['risk_acceptance']['switch_when'])))
        judgement['reason'] = f"{target} {group} 组按定投基准安排 {budget} {unit}。" + reason
        return
    risk = _text(result.get('material_risk'), 'identify the material risk left uncompensated at the current price')
    judgement['material_risk'] = risk
    _monthly(result, judgement, Decimal(budget))
    if choice == 'SKIP':
        judgement['month_close_reason'] = _text(result.get('month_close_reason', result.get('timing_reason')),
                                                'why skip the scheduled contribution instead of deferring it')
    if choice == 'DEFER':
        end = utc(_text(result.get('defer_until'), 'deadline of this scheduled risk exception'))
        zone = ZoneInfo(policy['calendar'])
        following = _next_month(date.fromisoformat(target))
        boundary = datetime(following.year, following.month, 1, tzinfo=zone)
        if (end <= utc(run['known_at']) or end.astimezone(zone).date().isoformat() < target or end > boundary
                or not any(millis(run['known_at']) < millis(c['review_at']) <= millis(end) for c in judgement['conditions'])
                or (schedule.get('deferred_until') and end > utc(schedule['deferred_until']))):
            raise ValueError('use an outstanding review within the original in-month deferral window')
        judgement['defer_until'] = result['defer_until']
    if not constraint or result.get('price_basis'):
        primary, *supporting = monthly_price_bases(selected, result)
        judgement['price_basis'] = primary
        if supporting:
            judgement['supporting_price_bases'] = supporting
    comparison = _basket_comparison(result.get('comparison_at_price'), policy, judgement)
    anchor = result['comparison_at_price'].get('ranking_basis')
    if constraint:
        comparison.pop('risk_tradeoff', None)
        comparison['ranking_basis'] = {'source': 'account', 'quote': constraint['reason']}
    else:
        judgement['case_basis'] = _risk_departure(selected, policy, anchor, comparison, judgement, run['known_at'])
        comparison['ranking_basis'] = {k: judgement['case_basis'][k] for k in ('source', 'quote')}
    judgement['comparison_at_price'] = comparison
    rationale = _text(result.get('reason'), 'why the measured risk or constraint warrants this departure from the '
                      'standing contribution despite the strongest case for investing; use scenarios to test the cost')
    judgement['report_selected_amount'] = True
    if measured := comparison.get('risk_tradeoff'):
        rationale = ' '.join(dict.fromkeys(filter(None, (
            rationale, measured['why'], measured['countercase'], measured.get('loss_reason')))))
    judgement['reason'] = _monthly_reason(policy, judgement, _monthly_rationale(policy, judgement, rationale))


def _monthly_window(policy, judgement, run):
    try:
        tz = ZoneInfo(_text(policy.get('calendar'), 'applicable planning calendar'))
    except ZoneInfoNotFoundError as exc:
        raise ValueError('unknown planning calendar') from exc
    decided = utc(run['known_at']).astimezone(tz)
    year, month = (decided.year + 1, 1) if decided.month == 12 else (decided.year, decided.month + 1)
    month_end = millis(datetime(year, month, 1, tzinfo=tz))
    if millis(judgement['valid_until']) > month_end:
        raise ValueError('a monthly choice cannot outlive the confirmed planning month')
    if judgement['decision'] == 'DEFER' and not any(
            millis(run['known_at']) < millis(c['review_at']) < month_end for c in judgement['conditions']):
        raise ValueError('deferring this contribution needs an outstanding review within the planning month')
    return decided.strftime('%Y-%m')


def _opportunity(judgement, policy, result, budget):
    choice = judgement['decision']
    if choice == 'UNRESOLVED':
        if result.get('amount') is not None:
            raise ValueError('an unresolved opportunity has no selected amount')
        judgement['amount'] = None
        return
    amount = _decimal(result.get('amount'), 'opportunity amount')
    minimum = _decimal(policy.get('minimum', 0), 'minimum opportunity amount')
    if amount > budget or ((amount > 0) != (choice == 'PARTICIPATE')) or (amount and amount < minimum):
        raise ValueError('the opportunity amount must fit the chosen action and its confirmed range')
    judgement['amount'] = _amount_text(amount)
    zone = result.get('value_zone')
    if zone is None and choice != 'PARTICIPATE':
        return
    judgement['value_zone'] = _value_zone(zone)


def _value_zone(zone):
    if not isinstance(zone, dict):
        raise ValueError('an established value zone needs its bounds, quote unit and basis')
    low = _decimal(zone.get('lower'), 'value zone lower bound')
    high = _decimal(zone.get('upper'), 'value zone upper bound')
    if not 0 < low < high:
        raise ValueError('established value zone needs ordered positive bounds')
    return {'lower': _amount_text(low), 'upper': _amount_text(high),
            'quote_unit': _text(zone.get('quote_unit'), 'value zone quote unit'),
            'basis': _text(zone.get('basis'), 'value zone evidence basis')}


def _quoted_observation(database, source, quote, *, valuation=False, with_time=False, numeric=False):
    """Bind the economic datum used by the author to the original frozen observation."""
    timing = None
    if source['type'] == 'ENTITY':
        if valuation and source['object_id'].startswith('trading/forecast/'):
            raise ValueError('use the asset economic observation as the primary valuation reference')
        record = Entities(database).get(source['kind'], source['object_id'], version=source['version'])
        if not record or record['scope'] != 'PUBLIC' or record['digest'] != source['digest']:
            raise ValueError('use the exact public research or observation for the valuation')
        value = record['payload']
    elif source['type'] == 'OBSERVATION':
        row = database.one('SELECT digest,observed_ms,known_ms FROM observations WHERE product=%s AND series=%s '
                           'AND item_key=%s AND observation_key=%s',
                           tuple(source[k] for k in ('product', 'series', 'item_key', 'observation_key')))
        if not row:
            raise ValueError('the cited valuation observation is unavailable')
        value = database.value(row['digest'])
        if with_time:
            timing = {k: row[k] for k in ('observed_ms', 'known_ms')}
    elif 'sample' in source:
        from .trading_theses import packet_observation
        meta = database.metadata('trading.public.' + source['digest'].removeprefix('sha256:'))
        _, value, timing = packet_observation(database, source, meta)
    else:
        value = database.value(source['digest'].removeprefix('sha256:'))
    if isinstance(value, dict) and 'content' in value:
        from urllib.parse import urlsplit
        host = urlsplit(value.get('url', '')).hostname or ''
        if valuation and (host == 'polymarket.com' or host.endswith('.polymarket.com')):
            raise ValueError('use the asset economic observation as the primary valuation reference')
        if with_time and value.get('observed_at'):
            timing = {'observed_ms': millis(value['observed_at']), **({'known_ms':millis(value['known_at'])} if value.get('known_at') else {})}
        value = value['content']
    original = value if isinstance(value, str) else encode(value).decode('utf-8')
    if quote not in original:
        raise ValueError('the quoted observation must occur in its frozen original')
    if numeric:
        # A clipped excerpt such as '10' from '210.4' is not the cited number.
        left = r'(?<![\d.+-])(?<!\d,)' if quote[:1].isdigit() else ''
        right = r'(?!\d|[.,]\d)' if quote[-1:].isdigit() else ''
        if not re.search(left + re.escape(quote) + right, original):
            raise ValueError('the quoted number is a fragment of a different observation')
    return timing if with_time else None


def check_fields(checks):
    """Collect independent validation failures only. Never catch transport or database faults."""
    results, issues = {}, {}
    conflict = False
    for field, check in checks.items():
        try:
            results[field] = check()
        except ValueError as error:
            if type(error) not in (ValueError, Conflict):
                raise
            conflict |= isinstance(error, Conflict)
            issues.setdefault(str(error), []).append(field)
    if issues:
        messages = [', '.join(fields) + ': ' + message for message, fields in issues.items()]
        raise (Conflict if conflict else ValueError)(' / '.join(messages))
    return results


_UNPRICED_STATES = frozenset(('OPEN_RISK', 'UNESTABLISHED'))


def unpriced_states(previous):
    """Previous classifications only. Expired evidence cannot price this round."""
    prior = (previous or {}).get('payload', {}).get('result', {}).get('valuations') or {}
    grouped = {}
    for key, value in prior.items():
        assets = value.get('assets') or [key]
        if len(assets) == 1:
            grouped.setdefault(assets[0], []).append(value)
    result = {}
    for asset, items in grouped.items():
        if len(items) != 1:
            continue
        old, = items
        state = (old.get('holding_case') or {}).get('state')
        if state in _UNPRICED_STATES and old.get('holding_value_gap') and not old.get('holding_estimate'):
            result[asset] = state
    return result


def _risk_change(item, prior, explanation):
    # No presumption that the previous judgement was correct. The same
    # facts can support a correction, but no terminal estimate is required
    # to identify material business risk in either round.
    from .trading_quality import _only_gap, _text as normalized
    assets = item.get('assets') or []
    old = prior.get(assets[0]) if len(assets) == 1 else None
    case = item.get('holding_case') or {}
    state = case.get('state')
    if (old not in _UNPRICED_STATES or state not in _UNPRICED_STATES or old == state
            or item.get('holding_estimate') or not item.get('holding_value_gap')):
        if explanation is not None:
            raise Conflict('risk_change 只比较仍未定价的同一产品在 OPEN_RISK 与 UNESTABLISHED 间的改判')
        return
    reason = normalized(explanation)
    # A repeated state label, missing terminal, or a new quotation alone
    # cannot distinguish a change in economics from a change in coverage.
    placeholder = re.fullmatch(
        r'(?:仅因|因为|由于|因|本轮|当前|仍|尚|暂|仅|只)*(?:'
        r'(?:无|没有|缺|缺乏|缺少|缺失|未取得|未给出|无法确定)(?:终值|估值|定价)|'
        r'(?:终值|终值估计|终值估值|估值|价格|定价|报价|样本)(?:仍|尚)?'
        r'(?:不足|缺失|不明|未知|未定|变化|更新|改变|变动|不同|未建立|未取得|无法确定)|'
        r'未定价|待定|未决|OPEN_RISK|UNESTABLISHED|N/A|NONE|NULL)', reason, re.I)
    if (not reason or placeholder or _only_gap(explanation)
            or reason in {normalized(row) for row in (
                item.get('holding_value_gap'), item.get('assessment'), case.get('transmission'),
                case.get('countercase'), item.get('price_implication'))}):
        raise Conflict(f"{assets[0]} 上轮 {old}，本轮 {state}。两轮均缺终值。用本轮实测复核持有期重大风险。"
                       "确需改判时另给 valuations 本项的 risk_change，指出改变依据或上轮误判及其影响。"
                       "缺估值、仅换报价或单次样本不能独自说明风险产生或消失。")
    item['risk_change'] = {'from': old, 'to': state, 'reason': explanation.strip()}


def _market_valuations(database, valuations, condition_ids, evidence, theses, at, snapshot=None, *, previous=None):
    """Resolve denominators in this judgement only, independent of the order supplied by the analyst."""
    direct, relative = {}, {}
    for name, terms in valuations.items():
        key = _text(name, 'valuation subject')
        estimate = terms.get('holding_estimate') if isinstance(terms, dict) else None
        bounds = terms.get('holding_bounds') if isinstance(terms, dict) else None
        if any(isinstance(value, dict) and 'relative_terms' in value for value in (estimate, bounds)):
            relative[key] = terms
        else:
            direct[key] = terms

    prior = unpriced_states(previous)

    def verify(group, anchors=None):
        def assess(key, raw):
            terms = dict(raw) if isinstance(raw, dict) else raw
            explanation = terms.pop('risk_change', None) if isinstance(terms, dict) else None
            item = _valuation(database, key, terms, condition_ids, evidence, theses,
                              anchors=anchors, at=at, snapshot=snapshot)
            _risk_change(item, prior, explanation)
            return item
        return check_fields({key: lambda k=key, v=value: assess(k, v) for key, value in group.items()})

    checked = verify(direct)
    checked.update(verify(relative, checked))
    seen = {}
    for key, item in checked.items():
        if change := item.get('risk_change'):
            from .trading_quality import _text as normalized
            reason = normalized(change['reason'])
            if reason in seen:
                raise Conflict(key + ' 和 ' + seen[reason] + ' 共用 risk_change。分别核该产品实测和原改判原因')
            seen[reason] = key
    return checked


def _relative_estimate(database, estimate, state, sources, anchors, at):
    """Convert an evidenced ratio (anchor units per product) using matched economic cases, never spot."""
    from .trading_entry import expired_value
    spec = estimate['relative_terms']
    cases = {'base', 'adverse', 'risk_value', 'delayed'}
    if (not isinstance(spec, dict) or not {'anchor', 'unit', 'source', 'quote', 'basis', 'base', 'adverse'} <= spec.keys()
            or spec.keys() - cases - {'anchor', 'unit', 'source', 'quote', 'basis', 'offset_basis'}
            or 'share_terms' in estimate or 'linear_driver' in estimate):
        raise ValueError('use one relative valuation with anchor, unit, source, quote, basis and matched ratios')
    anchor = (anchors or {}).get(_text(spec['anchor'], 'anchor valuation key')) or {}
    parent = anchor.get('holding_estimate') or {}
    if (not parent or parent['asset'] == estimate['asset'] or parent['currency'] != estimate['currency']
            or spec['unit'] != parent['asset'] + '/' + estimate['asset'] or expired_value(parent, at)):
        raise ValueError('use a current independent anchor in the same currency with anchor/product units')
    if (estimate.get('checkpoint') or parent.get('checkpoint')):
        aligned = (estimate.get('checkpoint') and parent.get('checkpoint')
                   and utc(estimate['checkpoint']) == utc(parent['checkpoint'])
                   and not estimate.get('horizon_days') and not parent.get('horizon_days'))
    else:
        aligned = parent.get('horizon_days') and parent['horizon_days'] == estimate.get('horizon_days')
    if not aligned:
        raise ValueError('match the frozen valuation checkpoint or the explicit holding period')
    _text(spec['basis'], 'why this relative value follows from product economics and comparable periods')
    if spec['source'] not in sources:
        raise ValueError('cite original evidence for the relative valuation')
    _quoted_observation(database, spec['source'], _text(spec['quote'], 'relative evidence'), valuation=True)
    result = dict(estimate)
    if parent.get('valid_until') and (not result.get('valid_until')
            or utc(parent['valid_until']) < utc(result['valid_until'])):
        result['valid_until'] = parent['valid_until']
    parent_state = anchor.get('holding_case', {}).get('state')
    if parent_state not in ('INTACT', 'OPEN_RISK'):
        raise ValueError('the anchor must have a supported holding thesis')
    if parent_state == 'OPEN_RISK' and state == 'INTACT':
        _text(spec.get('offset_basis'), 'explain how the shared unresolved risk is offset for this product')
        if 'risk_value' not in spec:
            raise ValueError('show the ratio under the anchor risk before treating the product as intact')
    if (cases.intersection(result) | set(result.get('ranges') or {})) - spec.keys():
        raise ValueError('each relative scenario needs its own ratio')
    if state == 'INTACT' and parent_state == 'INTACT' and 'risk_value' in spec:
        raise ValueError('identify the open risk before adding a residual ratio')
    bands = {}
    for case in sorted(cases.intersection(spec)):
        anchor_case = 'base' if case == 'risk_value' and parent_state == 'INTACT' else case
        if anchor_case not in parent:
            raise ValueError('missing matched anchor scenario: ' + case)
        ratio = _decimal(spec[case], 'anchor units per product')
        if case == 'base' and not ratio:
            raise ValueError('use a positive base ratio')
        value = Decimal(parent[anchor_case]) * ratio
        if case == 'risk_value' and state == 'INTACT':
            floor = parent.get('ranges', {}).get('risk_value', {}).get('low', parent['risk_value'])
            if Decimal(floor) * ratio < Decimal(result['base']) or 'risk_value' in estimate:
                raise ValueError('a residual loss needs OPEN_RISK and a supported risk value')
            continue
        if case in result and _decimal(result[case], 'relative unit value') != value:
            raise ValueError('use the calculated value from the matching anchor scenario: ' + case)
        result[case] = _amount_text(value)
        if anchor_case in parent.get('ranges', {}):
            bands[case] = {k: _amount_text(Decimal(v) * ratio) for k, v in parent['ranges'][anchor_case].items()}
    if result.get('ranges') and result['ranges'] != bands:
        raise ValueError('propagate the anchor range or use separately justified direct estimates')
    if bands:
        result['ranges'] = bands
        if parent.get('base_method') == 'SUPPORTED_LOWER_BOUND':
            result.pop('base_basis', None)
        elif 'base' in bands:
            result['base_basis'] = spec['basis']
        if parent.get('risk_method') == 'SUPPORTED_LOWER_BOUND' and 'risk_value' in bands:
            result['risk_method'] = 'SUPPORTED_LOWER_BOUND'
    return result


def _relative_bounds(database, bounds, state, sources, anchors, at):
    """Use complete, jointly supported endpoints without promoting them to a central estimate."""
    from .trading_entry import expired_value
    spec = bounds['relative_terms']
    if (not isinstance(spec, dict) or set(spec) != {'anchor', 'unit', 'source', 'quote', 'basis', 'pairs'}
            or not isinstance(spec['pairs'], list) or len(spec['pairs']) < 2):
        raise ValueError('give jointly supported anchor and ratio pairs and evidence for both limits')
    anchor = (anchors or {}).get(_text(spec['anchor'], 'independent anchor')) or {}
    parent = anchor.get('holding_estimate') or {}
    parent_state = (anchor.get('holding_case') or {}).get('state')
    if (not parent or parent['asset'] == bounds['asset'] or parent['currency'] != bounds['currency']
            or spec['unit'] != parent['asset'] + '/' + bounds['asset']
            or state not in ('INTACT', 'OPEN_RISK') or parent_state not in ('INTACT', 'OPEN_RISK')
            or expired_value(parent, at) or expired_value(bounds, at)):
        raise ValueError('bind supported products, common currency and current anchor/product units')
    if parent.get('checkpoint') or bounds.get('checkpoint'):
        aligned = (parent.get('checkpoint') and bounds.get('checkpoint')
                   and utc(parent['checkpoint']) == utc(bounds['checkpoint'])
                   and not parent.get('horizon_days') and not bounds.get('horizon_days'))
    else:
        aligned = parent.get('horizon_days') and parent['horizon_days'] == bounds.get('horizon_days')
    if not aligned or spec['source'] not in sources:
        raise ValueError('bind the original evidence and same expiry or explicit holding period')
    _text(spec['basis'], 'why the paired scenarios cover both limits')
    _quoted_observation(database, spec['source'], _text(spec['quote'], 'observed relative evidence'), valuation=True)
    key = 'risk_value' if parent_state == 'OPEN_RISK' else 'base'
    if key not in parent:
        raise ValueError('a shared open risk requires a priced anchor under that risk')
    band = parent.get('ranges', {}).get(key, {})
    lo, hi = (Decimal(band.get(side, parent[key])) for side in ('low', 'high'))
    pairs, seen, values = [], set(), []
    for row in spec['pairs']:
        if not isinstance(row, dict) or set(row) != {'anchor_value', 'ratio', 'basis'}:
            raise ValueError('bind each ratio to its own anchor value and economic basis')
        amount = _decimal(row['anchor_value'], 'supported anchor value')
        ratio = _decimal(row['ratio'], 'anchor units per product')
        if not lo <= amount <= hi or (amount, ratio) in seen:
            raise ValueError('use distinct pairs inside the same supported anchor case')
        seen.add((amount, ratio))
        values.append(amount * ratio)
        pairs.append({'anchor_value': _amount_text(amount), 'ratio': _amount_text(ratio),
                      'basis': _text(row['basis'], 'paired economic assumption')})
    if not {lo, hi} <= {v for v, _ in seen}:
        raise ValueError('cover both ends of the matching anchor range')
    result = {**bounds, 'relative_terms': {**spec, 'pairs': pairs}}
    for side, value in (('low', min(values)), ('high', max(values))):
        if side in bounds and _decimal(bounds[side], 'derived endpoint') != value:
            raise ValueError('do not cross anchor and ratio endpoints')
        result[side] = _amount_text(value)
    if parent.get('valid_until') and utc(result['valid_until']) > utc(parent['valid_until']):
        result['valid_until'] = parent['valid_until']
    return result


def _share_scenarios(database, terms, sources):
    """Optional enterprise-to-equity bridge. Base shares and debt exclude the instruments itemised below."""
    if not isinstance(terms, dict):
        raise ValueError('supply the underlying share terms')
    if 'capital_cases' not in terms:
        return terms
    rows = terms['capital_cases']
    cases = {'base', 'adverse', 'risk_value', 'delayed'}
    bounds = terms.get('ranges', {})
    if (not isinstance(rows, dict) or not isinstance(bounds, dict) or not {'base', 'adverse'} <= rows.keys() <= cases
            or ((terms.keys() & cases) | bounds.keys()) - rows.keys()):
        raise ValueError('supply enterprise scenarios for every estimated share value')
    result, instruments = dict(terms), None
    for scenario, row in rows.items():
        fields = {'enterprise_value', 'cash', 'debt', 'shares', 'convertibles', 'basis', 'source', 'quote'}
        if (not isinstance(row, dict) or row.keys() != fields or not isinstance(row['convertibles'], dict)
                or row['source'] not in sources):
            raise ValueError('bind each enterprise case, cash, debt, share count and convertible treatment to evidence')
        _text(row['basis'], 'drivers, costs, capital requirements and dilution for this issuer')
        _quoted_observation(database, row['source'], _text(row['quote'], 'original operating evidence'), valuation=True)
        ev, cash, debt, shares = (_decimal(row[k], k) for k in ('enterprise_value', 'cash', 'debt', 'shares'))
        if not shares:
            raise ValueError('use a positive outstanding share count before the specified conversions')
        if instruments is not None and instruments != row['convertibles'].keys():
            raise ValueError('account for the same convertible obligations in each case')
        instruments = row['convertibles'].keys()
        for name, treatment in row['convertibles'].items():
            _text(name, 'distinct convertible obligation')
            if not isinstance(treatment, dict) or set(treatment) not in ({'repayment'}, {'new_shares'}):
                raise ValueError('model each convertible as either repayment or dilution exactly once')
            if 'repayment' in treatment:
                debt += _decimal(treatment['repayment'], 'cash repayment')
            else:
                shares += _decimal(treatment['new_shares'], 'new shares on conversion')
        value = max(Decimal(0), ev + cash - debt) / shares
        if scenario in terms and _decimal(terms[scenario], 'share value') != value:
            raise ValueError('use the calculated equity value per diluted share')
        result[scenario] = _amount_text(value)
    result['base_basis'] = rows['base']['basis']
    return result


def check_risk_state(case, estimate):
    if not isinstance(case, dict) or not isinstance(estimate, dict) or case.get('state') == 'OPEN_RISK':
        return
    if (estimate.get('risk_value') is not None
            or any(isinstance(estimate.get(k), dict) and 'risk_value' in estimate[k]
                   for k in ('ranges', 'share_terms'))):
        raise ValueError('risk_value only prices OPEN_RISK. Keep the independently assessed holding state, '
                         'replace the estimate without residual terms or explain the value gap')


def _valuation(database, name, terms, condition_ids, evidence, theses=None, *, anchors=None, at=None, snapshot=None):
    allowed = {'assessment', 'basis', 'reference', 'evidence', 'assets', 'value_zone', 'condition_ids', 'thesis_keys',
               'value_drivers',
               'price_implication', 'nav_comparison', 'holding_case', 'holding_estimate', 'holding_value_gap', 'holding_bounds'}
    if not isinstance(terms, dict):
        raise ValueError('each product in result.valuations must be an object')
    unsupported = terms.keys() - allowed
    if unsupported:
        names = sorted(k for k in unsupported if isinstance(k, str) and re.fullmatch('[a-zA-Z_][a-zA-Z0-9_]{0,47}', k))
        hint = ('。产品内仅用 thesis_keys 引用相关论点。完全不影响任何产品的论点，才按论点键写入 '
                'result.unlinked_theses[论点键]。保留有效的价格引用和观察'
                if 'unlinked_theses' in unsupported else '。按 result.valuations 的字段定义核对')
        raise ValueError('估值项不支持以下字段 ' + (', '.join(names[:8]) or '（无效字段名）') + hint)
    if 'reference' not in terms:
        raise ValueError('identify the factual value comparison for this product, or explicitly record reference=null')
    basis = _text(terms.get('basis'), 'the independent value comparison that supports this price judgement')
    sources = list(_evidence(terms.get('evidence', []), required=False))
    reference = terms['reference']
    if reference is not None:
        if not isinstance(reference, dict) or set(reference) != {'source', 'quote'}:
            raise ValueError('a valuation reference identifies its decisive observation with source and quote')
        source = _evidence([reference['source']])[0]
        if source not in evidence:
            raise ValueError('cite valuation evidence from this frozen market judgement')
        quote = _text(reference['quote'], 'the observed value used in the price comparison')
        _quoted_observation(database, source, quote, valuation=True)
        if quote not in basis:
            raise ValueError('basis must contain the exact reference.quote for this observation')
        reference = {'source': source, 'quote': quote}
        if source not in sources:
            sources.append(source)
    if not sources or any(source not in evidence for source in sources):
        raise ValueError('cite valuation evidence from this frozen market judgement')
    assets = terms.get('assets', [name])
    if not isinstance(assets, list) or not assets or any(not isinstance(a, str) or not a.strip() for a in assets):
        raise ValueError('identify the products covered by this valuation')
    refs = terms.get('condition_ids', [])
    if (not isinstance(refs, list) or any(not isinstance(key, str) or key not in condition_ids for key in refs)
            or len(refs) != len(set(refs))):
        raise ValueError('a valuation must cite distinct conditions of this market judgement')
    item = {'assessment': _text(terms.get('assessment'), 'price attractiveness over the investment horizon'),
            'basis': basis, 'reference': reference,
            'evidence': sources, 'assets': sorted(set(a.strip() for a in assets))}
    if 'thesis_keys' in terms:
        keys = terms['thesis_keys']
        if (not isinstance(keys, list) or not keys or not theses
                or any(not isinstance(key, str) or key not in theses for key in keys) or len(keys) != len(set(keys))):
            raise ValueError('cite distinct stable thesis keys from this frozen market for the product')
        item['thesis_keys'] = sorted(keys)
    if 'holding_case' in terms:
        case = terms['holding_case']
        if not isinstance(case, dict) or set(case) != {'state', 'horizon', 'observation', 'transmission', 'countercase'}:
            raise ValueError('holding_case needs state,horizon,observation,transmission,countercase')
        state = case['state']
        if state not in ('INTACT', 'IMPAIRED', 'OPEN_RISK', 'UNESTABLISHED'):
            raise ValueError('assess the uncompensated economic risk over the investment horizon')
        observation = case['observation']
        if observation is not None:
            if (not isinstance(observation, dict) or 'source' not in observation
                    or not isinstance(observation['source'], dict) or observation['source'] not in evidence
                    or observation['source'].get('type') not in {'BLOB', 'OBSERVATION'}):
                raise ValueError('bind the directly observed fact to its original frozen public source')
            from .trading_valuation import holding_measurement
            calculated = holding_measurement(database, item['assets'], observation, snapshot, terms.get('value_drivers'), at)
            if calculated:
                observation = calculated
            elif set(observation) == {'source', 'quote'}:
                quote = _text(observation['quote'], 'original observed fact supporting the holding case')
                _quoted_observation(database, observation['source'], quote)
            else:
                raise ValueError('use an original holding observation or this product and its current h.inputs calculated value')
            if observation['source'] not in sources:
                sources.append(observation['source'])
        elif state != 'UNESTABLISHED':
            raise ValueError('a conditional payout or unobserved scenario cannot establish a holding-period mechanism')
        item['holding_case'] = {'state': state, 'observation': observation,
                                **{k: _text(case[k], 'economic holding case ' + k)
                                   for k in ('horizon', 'transmission', 'countercase')}}
    if terms.get('holding_estimate') is not None:
        estimate = terms['holding_estimate']
        if (not isinstance(estimate, dict) or not isinstance(estimate.get('currency'), str)
                or not re.fullmatch('[A-Z][A-Z0-9]{1,9}', estimate['currency'])
                or estimate.get('asset') not in item['assets'] or not (item.get('holding_case') or {}).get('observation')):
            raise ValueError('bind the projected holding value to the actual public product, unit and economic evidence')
        from .trading_recovery import estimate_ranges
        if 'relative_terms' in estimate:
            estimate = _relative_estimate(database, estimate, item['holding_case']['state'], sources, anchors, at)
        from . import trading_valuation
        estimate = estimate_ranges(trading_valuation.ranges(estimate, terms.get('value_drivers')))
        share_terms = estimate.get('share_terms')
        if share_terms is not None:
            share_terms = estimate_ranges(_share_scenarios(database, share_terms, sources))
            # The issuer's unit and its conversion to token value belong to valuation, not trade expenses.
            share_unit = _text(share_terms.get('currency'), 'underlying reporting currency')
            target_unit = estimate['currency']
            underlying = _text(share_terms.get('underlying'), 'listed underlying share class')
            rights = share_terms.get('rights')
            def observed_ratio(item):
                if not isinstance(item, dict) or type(item.get('inverse', False)) is not bool:
                    raise ValueError('provide actual per-token rights and the direction of each observed ratio')
                ref = item.get('source')
                quote = _text(item.get('quote'), 'original conversion or rights observation')
                ratio = _decimal(item.get('value'), 'observed units per input unit')
                if ratio <= 0 or ref not in sources:
                    raise ValueError('bind a positive conversion to the original valuation evidence')
                _quoted_observation(database, ref, quote, valuation=True)
                if ratio not in [Decimal(v.replace(',', '')) for v in re.findall(r'(?<![\d.])\d[\d,]*(?:\.\d+)?', quote)]:
                    raise ValueError('cite the numerical ratio as published, with inverse=true for the opposite direction')
                return 1 / ratio if item.get('inverse') is True else ratio
            factor = observed_ratio(rights)
            unit = share_unit
            conversions = share_terms.get('fx', [])
            if not isinstance(conversions, list):
                raise ValueError('give the actual sequence of exchange rates')
            for leg in conversions:
                if (not isinstance(leg, dict) or leg.get('from') != unit or leg.get('to') == unit
                        or not isinstance(leg.get('to'), str)):
                    raise ValueError('match each consecutive underlying valuation currency')
                factor *= observed_ratio(leg)
                unit = leg['to']
            if unit != target_unit:
                raise ValueError('finish the valuation conversion in the quoted token unit')
            estimate = dict(estimate)
            cases = ['base', 'adverse'] + [k for k in ('delayed', 'risk_value') if k in share_terms]
            if (estimate.keys() & {'delayed', 'risk_value'}) - set(cases):
                raise ValueError('derive the token cases from the same underlying share and rights')
            for k in ('base_method', 'base_basis', 'risk_method', 'risk_basis', 'delay_basis'):
                if k in share_terms:
                    estimate[k] = share_terms[k]
            for k in cases:
                value = _decimal(share_terms.get(k), 'terminal per listed share') * factor
                if k in estimate and _decimal(estimate[k], 'terminal per token') != value:
                    raise ValueError('use the calculated per-token terminal value, or omit it')
                estimate[k] = _amount_text(value)
                if k in share_terms.get('ranges', {}):
                    converted = {side: _amount_text(_decimal(v, 'underlying range') * factor)
                                 for side, v in share_terms['ranges'][k].items()}
                    if k in estimate.get('ranges', {}) and estimate['ranges'][k] != converted:
                        raise ValueError('convert the full range using the same observed token rights and FX')
                    estimate.setdefault('ranges', {})[k] = converted
            share_terms = {**share_terms, 'underlying': underlying, 'factor': _amount_text(factor)}
        base = _decimal(estimate.get('base'), 'central per-unit holding value including distributions')
        adverse = _decimal(estimate.get('adverse'), 'adverse per-unit holding value')
        if adverse > base:
            raise ValueError('order the adverse and central holding values')
        item['holding_estimate'] = {'asset': estimate['asset'], 'currency': estimate['currency'], 'base': _amount_text(base),
                                    'adverse': _amount_text(adverse), 'horizon': _text(estimate.get('horizon'), 'estimate horizon'),
                                    'premise': _text(estimate.get('premise'), 'observed drivers and valuation assumptions')}
        if estimate.get('ranges'):
            item['holding_estimate']['ranges'] = estimate['ranges']
            for k in ('base_method', 'base_basis', 'risk_method'):
                if k in estimate:
                    item['holding_estimate'][k] = estimate[k]
        if estimate.get('base_basis') and not estimate.get('ranges', {}).get('base'):
            item['holding_estimate'].update(base_method='SUPPORTED_CENTRAL',
                base_basis=_text(estimate['base_basis'], 'economic drivers of the central estimate'))
        if estimate.get('checkpoint'):
            item['holding_estimate']['checkpoint'] = utc(estimate['checkpoint']).isoformat()
        if estimate.get('valid_until'):
            item['holding_estimate']['valid_until'] = utc(estimate['valid_until']).isoformat()
        if estimate.get('ideal_price') is not None:
            ideal = _decimal(estimate['ideal_price'], 'non-binding research entry target')
            if not 0 < ideal < base or not estimate.get('valid_until') or estimate.get('discount_ceiling') is not None:
                raise ValueError('use one expiring research target below supported value, keeping legacy ceilings separate')
            item['holding_estimate'].update(ideal_price=_amount_text(ideal), ideal_basis=_text(
                estimate.get('ideal_basis'), 'evidence for the preferred price, distinct from a user limit'))
        if estimate.get('discount_ceiling') is not None:
            ceiling = _decimal(estimate['discount_ceiling'], 'entry price compensating for valuation uncertainty')
            if not 0 < ceiling < base or not estimate.get('valid_until'):
                raise ValueError('supply an expiring, positive price below conservative holding value')
            item['holding_estimate'].update(discount_ceiling=_amount_text(ceiling), discount_basis=_text(
                estimate.get('discount_basis'), 'why the discount covers the remaining uncertainty'))
        check_risk_state(item['holding_case'], estimate)
        if estimate.get('risk_value') is not None:
            residual = _decimal(estimate['risk_value'], 'remaining value conditional on the open risk')
            residual_range = estimate.get('ranges', {}).get('risk_value', {})
            if (not adverse <= residual <= base
                    or not adverse <= Decimal(residual_range.get('low', residual)) <= residual
                    or not residual <= Decimal(residual_range.get('high', residual)) <= base):
                raise ValueError(f'OPEN_RISK 现填 {residual}。须核 {adverse} ≤ 剩余风险区间及点值 ≤ {base}。'
                                 '剩余风险单独估价。更差的联合压力另核 adverse。直接估值可用 ranges.adverse，'
                                 'adverse=low 计入损失预算，high 保留较轻的压力情景，premise 给依据。不得为通过校验而缩小损失。')
            item['holding_estimate'].update(risk_value=_amount_text(residual), risk_basis=_text(
                estimate.get('risk_basis'), 'economic basis for residual value, distinct from stress'))
        if 'delayed' in estimate:
            delayed = _decimal(estimate['delayed'], 'unit value if the recovery is delayed at the same checkpoint')
            item['holding_estimate'].update(delayed=_amount_text(delayed), delay_basis=_text(
                estimate.get('delay_basis'), 'what delays recovery and how it changes value at that checkpoint'))
        if share_terms is not None:
            item['holding_estimate']['share_terms'] = share_terms
        if 'relative_terms' in estimate:
            item['holding_estimate']['relative_terms'] = estimate['relative_terms']
        driver = estimate.get('linear_driver')
        if driver is not None:
            # A price-implied operating threshold is meaningful only for an explicitly linear scenario bridge.
            ref = driver.get('source')
            if ref not in sources:
                raise ValueError('cite the frozen operating observation used to calibrate this driver')
            quote = _text(driver.get('quote'), 'original operating evidence')
            _quoted_observation(database, ref, quote, valuation=True)
            item['holding_estimate']['linear_driver'] = {
                key: _text(driver.get(key), key) for key in ('metric', 'unit', 'assumption')}
            item['holding_estimate']['linear_driver'].update(
                base=_amount_text(_decimal(driver.get('base'), 'base driver', signed=True)),
                adverse=_amount_text(_decimal(driver.get('adverse'), 'adverse driver', signed=True)), source=ref, quote=quote)
        if 'horizon_days' in estimate:
            days = estimate['horizon_days']
            if type(days) is not int or days <= 0:
                raise ValueError('freeze a positive calendar-day count for the investment period')
            item['holding_estimate']['horizon_days'] = days
    if ('holding_case' in item and not item.get('holding_estimate') and not terms.get('holding_value_gap')):
        raise ValueError('provide the common-horizon unit valuation or state the actual missing economic input for '+name)
    if terms.get('holding_value_gap'):
        if item.get('holding_estimate'):
            raise ValueError('use the supported estimate or identify the missing economic input')
        item['holding_value_gap'] = _text(terms['holding_value_gap'], 'missing original evidence for the horizon value')
    if terms.get('holding_bounds') is not None:
        bounds = terms['holding_bounds']
        if (not isinstance(bounds, dict) or not item.get('holding_value_gap')
                or not (item.get('holding_case') or {}).get('observation') or bounds.get('asset') not in item['assets']
                or not re.fullmatch('[A-Z][A-Z0-9]{1,9}', _text(bounds.get('currency'), 'bound currency'))):
            raise ValueError('bind partial value bounds to the product, observation and unresolved economic input')
        if 'relative_terms' in bounds:
            _text(bounds.get('valid_until'), 'expiry of the bounds')
            bounds = _relative_bounds(database, bounds, item['holding_case']['state'], sources, anchors, at)
        low, high = (_decimal(bounds.get(k), 'supported partial valuation bound') for k in ('low', 'high'))
        days = bounds.get('horizon_days')
        checkpoint = bounds.get('checkpoint')
        if low > high or (not checkpoint and (type(days) is not int or days < 1)) or (checkpoint and days is not None):
            raise ValueError('order the unit bounds and give one common calendar horizon or checkpoint')
        item['holding_bounds'] = {'low': _amount_text(low), 'high': _amount_text(high), 'asset': bounds['asset'],
                                  'currency': bounds['currency'], 'horizon_days': days,
                                  'premise': _text(bounds.get('premise'), 'why the evidence limits both tails'),
                                  'valid_until': utc(_text(bounds.get('valid_until'), 'expiry of the bounds')).isoformat()}
        if checkpoint:
            item['holding_bounds']['checkpoint'] = utc(checkpoint).isoformat()
        if 'relative_terms' in bounds:
            item['holding_bounds']['relative_terms'] = bounds['relative_terms']
    from . import trading_valuation
    targeted = set(item['assets']).intersection(trading_valuation.DRIVERS)
    if targeted:
        if len(item['assets']) != 1:
            raise Conflict('price each operating model separately')
        asset, = targeted
        item['value_drivers'] = trading_valuation.assess(database, asset, terms.get('value_drivers'), sources, item, at)
    elif 'value_drivers' in terms:
        raise ValueError('attach the operating bridge to its actual product')
    if 'price_implication' in terms:
        item['price_implication'] = _text(terms['price_implication'], 'what this price requires and what remains at risk')
    if 'nav_comparison' in terms:
        nav = terms['nav_comparison']
        if nav is not None:
            if not isinstance(nav, dict) or not {'market_at', 'nav_at'} <= nav.keys():
                raise ValueError('supply the actual price and NAV fixing instants, or nav_comparison=null')
            same = _time(nav['market_at'], 'market price fixing') == _time(nav['nav_at'], 'fund NAV fixing')
            nav = {'market_at': nav['market_at'], 'nav_at': nav['nav_at'], 'same_time': same}
        item['nav_comparison'] = nav
    if refs:
        item['condition_ids'] = sorted(refs)
    if 'value_zone' in terms:
        item['value_zone'] = _value_zone(terms['value_zone'])
    if mark := trading_valuation.reference_mark(database, item, at):
        item['reference_mark'] = mark
    elif (reference and len(item['assets']) == 1 and item['assets'][0] in ((snapshot or {}).get('fund_histories') or {})
          and '"regularMarketPrice"' in reference['quote']):
        raise Conflict('核该基金收盘字段的原件、价格和时间。可用 h.inputs(v).closes[代码]，并在 basis 保留原文价格')
    return item


def product_valuations(result):
    """Expose a single judgement per product, including historical split-format assessments."""
    return {name: terms if 'assessment' in terms else {**terms, 'assessment': result['assessments'][name]}
            for name, terms in result.get('valuations', {}).items()}


def _decision_case(selected, anchor, policy, *, states=None, subject=None):
    """Use the public economic conclusion for the affected asset, formed before allocation."""
    if not isinstance(anchor, dict) or set(anchor) - {'state'} != {'source', 'quote'} or not isinstance(anchor['source'], str):
        raise ValueError('cite case_basis {source:"valuation/<name>",quote:<its full assessment>}')
    name = anchor['source']
    valuation = selected.get(name, {}) if name.startswith('valuation/') else {}
    case = valuation.get('holding_case')
    if (not case or anchor['quote'] != valuation['assessment']
            or ('state' in anchor and anchor['state'] != case['state'])):
        raise ValueError('cite the complete adopted holding-period assessment for the relevant product; '
                         'a price observation, simulated outcome or excerpt cannot rank the choices')
    fields = policy.get('inputs', {})
    assets = set(fields.get('weights', {}))
    if policy['kind'] == 'OPPORTUNITY' and fields.get('asset'):
        assets = {fields['asset']}
    elif subject in {POSITION_SUBJECT, 'independent-opportunity'}:
        assets = {'BTC'}
    if assets and assets.isdisjoint(valuation['assets']):
        raise ValueError('the economic reason must cover an asset in this policy')
    if states and case['state'] not in states:
        raise ValueError(name + ' is ' + case['state'] + ', this choice requires ' + ' or '.join(sorted(states))
                         + '. Use the actual affected product. Reconcile a funding gap separately from investment risk.')
    return {**anchor, 'state': case['state']}


def basket_valuations(market_inputs, policy, *, risk_funds=None):
    assets = set(policy['inputs']['weights'])
    if risk_funds:
        from .trading_accounts import risk_members
        assets = risk_members(assets, risk_funds)
    return {source: value for source, value in market_inputs.items()
            if source.startswith('valuation/') and not assets.isdisjoint(value.get('assets', ()))}


def overlay_thesis_valuations(inputs, subject, policy):
    """A new underlying thesis matters even if the previous advice only cited the contract."""
    asset = 'BTC' if subject in (POSITION_SUBJECT, 'independent-opportunity') else policy['inputs'].get('asset')
    return {source: value for source, value in inputs.items() if source.startswith('valuation/')
            and value.get('thesis_refs') and asset in value['assets']}


def valuation_theses(result, terms):
    # Resolve through this market's frozen bindings. Never look up the latest thesis by name.
    return {key: result['theses'][key] for key in terms.get('thesis_keys', ())}


UNRESOLVED_HOLDING_STATES = frozenset({'IMPAIRED', 'OPEN_RISK', 'UNESTABLISHED'})


def monthly_risk_sources(inputs, policy):
    return {key: value['holding_case']['state'] for key, value in basket_valuations(inputs, policy).items()
            if (value.get('holding_case') or {}).get('state') in UNRESOLVED_HOLDING_STATES}


def monthly_holding_risks(inputs, policy):
    return {key: value for key, value in basket_valuations(inputs, policy).items()
            if value.get('holding_case', {}).get('state') in UNRESOLVED_HOLDING_STATES}


def applies_to_monthly_risk(condition, risks):
    if condition.get('review_of') in {'policy_date', 'account'}:
        return True
    valuation = risks.get(condition.get('review_of'))
    return bool(valuation and ('market_condition' not in condition
                               or condition['market_condition'] in valuation.get('conditions', {})))


def _monthly_reminder(payload, condition):
    """Identify the service-derived recheck of one open public test, never an independent deadline."""
    policy, result = payload.get('policy', {}), payload['result']
    source = condition.get('review_of', '')
    cid = condition.get('market_condition')
    if (policy.get('kind') != 'MONTHLY' or not cid or not source.startswith('valuation/')
            or condition['id'] != source + '/' + cid or not result.get('planned_date')
            or condition.get('predecessor')):
        return None
    terms = payload.get('market_inputs', {}).get(source, {})
    public = terms.get('conditions', {}).get(cid, {})
    origin = public.get('origin')
    if (not origin or origin.get('kind') != 'DECISION' or public.get('close_at') != condition.get('close_at')
            or public.get('observation_end') != condition.get('observation_end') or not public.get('pending')
            or payload.get('allocation_method') != ALLOCATION_METHOD or not policy.get('basis')
            or result.get('amount') is None or not policy.get('currency')
            or terms.get('holding_case', {}).get('state') not in ('OPEN_RISK', 'IMPAIRED')
            or (condition['id'] not in payload.get('condition_sources', {})
                and public.get('next_review_at') != condition['review_at'])
            or condition['criterion'] != f"{public['criterion']} 据此复核 {result['planned_date']} 本组定投金额。"):
        return None
    return (payload['allocation_method'], policy['basis'], result['planned_date'], policy['currency'],
            result['decision'], result.get('amount'), condition['id'], condition['criterion'],
            terms.get('holding_case', {}).get('state'), origin['object_id'], origin['version'], origin['digest'])


def _linked_window(value, observed):
    """A reference to one public test cannot extend or recreate it as a personal test."""
    if not observed.get('pending'):
        raise ValueError('this market_condition is settled. Use a new personal trigger only for a new decision question')
    item = dict(value)
    for field in ('observation_end', 'close_at'):
        limit = observed[field]
        if millis(item.setdefault(field, limit)) > millis(limit):
            raise ValueError('the linked market_condition cannot extend ' + field)
    if observed.get('next_review_at'):
        item.setdefault('review_at', observed['next_review_at'])
    return item


def monthly_review_conditions(result, policy, risks, target, at):
    """A monthly review can reconsider only this dated contribution, from its date or its frozen holding risks."""
    values = result.get('conditions')
    if not isinstance(values, list):
        raise ValueError('use an empty conditions list when only the standing schedule applies')
    values = list(values)
    if any(not isinstance(v, dict) or not isinstance(v.get('review_of'), str)
           or ('market_condition' in v and not isinstance(v['market_condition'], str)) for v in values):
        raise ValueError('a monthly condition must identify the policy date or an applicable frozen holding risk')
    explicit = {(v['review_of'], v.get('market_condition')) for v in values}
    for scope, risk in risks.items():
        for cid, check in risk.get('conditions', {}).items():
            due = check.get('next_review_at')
            if ((scope, cid) in explicit or (scope, None) in explicit or not due or not check.get('pending')
                    or check.get('observation_closed') or not millis(at) < millis(due) <= millis(result['valid_until'])):
                continue
            condition = {'id': scope + '/' + cid, 'review_of': scope, 'market_condition': cid, 'review_at': due}
            condition.update(observation_end=check['observation_end'], close_at=check['close_at'])
            values.append(condition)
    conditions = []
    for value in values:
        scope = value.get('review_of')
        market_id = value.get('market_condition')
        if scope == 'policy_date':
            day = utc(_text(value.get('review_at'), 'policy date review time')).astimezone(ZoneInfo(policy['calendar'])).date()
            if day.isoformat() != target or market_id is not None:
                raise ValueError('a policy_date review belongs on its scheduled local date')
            criterion = f'在计划日 {target} 复核本组定投金额。'
        elif scope == 'account' and result.get('account_constraint') and not market_id:
            criterion = f'依据主账户的资金与已有敞口复核 {target} 本组定投金额。'
        elif isinstance(scope, str) and scope in risks:
            public = risks[scope]
            if market_id is None:
                trigger = '复核' + '／'.join(public['assets']) + '的持有期判断是否改变。'
            else:
                observed = public.get('conditions', {}).get(market_id)
                if not observed:
                    raise ValueError('market_condition must belong to the selected public holding risk')
                value = _linked_window(value, observed)
                trigger = observed['criterion']
            criterion = f'{trigger} 据此复核 {target} 本组定投金额。'
        else:
            raise ValueError('a monthly condition must review the policy date or an applicable frozen holding risk')
        if value.get('criterion', criterion) != criterion:
            raise ValueError('the service derives the monthly criterion from its dated policy and frozen market input')
        conditions.append({**value, 'criterion': criterion})
    return conditions


def position_review_criterion(trigger):
    return trigger + ' 据此重估币安实际现货的净保护价值。'


def overlay_review_conditions(result, policy, selected, subject):
    """Use a frozen economic observation to reopen the overlay's own choice."""
    unit = result.get('unit_assessment') or {}
    if not isinstance(unit, dict):
        raise ValueError('unit_assessment must bind the adopted contract and cycle observations')
    short = subject == POSITION_SUBJECT
    anchors = [unit.get('cycle_basis'), unit.get('basis'), result.get('case_basis')]
    sources = [anchor['source'] for anchor in anchors if isinstance(anchor, dict) and isinstance(anchor.get('source'), str)]
    if any(key.startswith('thesis/') and key not in selected for key in sources):
        raise ValueError('use the exact cycle_evidence entry for the chosen passage and include its source '
                         'in market_refs. Report field paths are not personal market inputs')
    values = result.get('conditions')
    if not isinstance(values, list):
        raise ValueError('supply the economic review conditions for this investment purpose')
    asset = policy['inputs'].get('asset') or policy['inputs'].get('product')
    if not asset and subject in (POSITION_SUBJECT, 'independent-opportunity'):
        asset = 'BTC'
    allowed = {name for name, item in selected.items() if not sources or name in sources
               or (name.startswith('valuation/') and asset in item.get('assets', ()))}
    conditions = []
    for value in values:
        if not isinstance(value, dict):
            raise ValueError('identify the frozen observation that reopens the overlay decision')
        source = value.get('review_of', sources[0] if sources else None)
        if not isinstance(source, str) or source not in allowed:
            raise ValueError('choose review_of from the frozen basis or its underlying valuation in market_refs: '
                             + ', '.join(sorted(allowed)) + '. For a standalone trigger with a basis omit review_of')
        observed = selected[source]
        cid = value.get('market_condition')
        if cid is None:
            if short:
                trigger = unit.get('reassess_when') or result.get('gap') or '复核本周期的新市场证据。'
            else:
                trigger = '复核该现货估值的折价和需求是否改变。' if policy['kind'] == 'OPPORTUNITY' else '复核该合约的下行保护、反弹损失及持有成本。'
        else:
            check = observed.get('conditions', {}).get(cid) if isinstance(observed, dict) and isinstance(cid, str) else None
            if not check:
                raise ValueError('use a pending market_condition from market_inputs[review_of].conditions '
                                 'with that valuation in market_refs, or omit it for an independent trigger')
            value = _linked_window(value, check)
            trigger = check['criterion']
        if short:
            criterion = position_review_criterion(trigger)
        else:
            target = '本月独立现货的追加价值' if policy['kind'] == 'OPPORTUNITY' else '当前合约的单位保护方向'
            criterion = trigger + ' 据此重估' + target + '。'
        supplied = value.get('criterion', criterion)
        # A literal copy of this hedge's own trigger adds no second condition.
        if supplied != criterion and not (short and cid is None and supplied == trigger == unit.get('reassess_when')):
            raise ValueError('omit criterion for an overlay review and use its own trigger or market_condition')
        conditions.append({**value, 'review_of': source, 'criterion': criterion})
    return conditions


def legacy_valuation_names(record):
    return [name for name, value in record['payload']['result'].get('valuations', {}).items() if 'reference' not in value]


def covers_spot_policy(subject, policy, selected, *, choice, at):
    if policy['kind'] == 'MONTHLY' and choice == 'UNRESOLVED':
        # The gap and available inputs are saved on this member. No amount is ranked.
        return True
    return not spot_coverage_gap(subject, policy, selected, at=at, participating=choice == 'PARTICIPATE')


def spot_coverage_gap(subject, policy, selected, *, at, participating=False):
    """Check the original valuation evidence, before the private worksheet omits it."""
    scoped = {key: value for key, value in selected.items() if key.startswith('valuation/') and value
              and value.get('evidence') and 'reference' in value}
    covered = {asset for value in scoped.values() for asset in value['assets']}
    fields = policy.get('inputs', {})
    required = set(fields.get('weights', {}))
    asset = fields.get('asset') or fields.get('product')
    if asset:
        required.add(asset)
    elif policy['kind'] == 'OPPORTUNITY' and subject == 'independent-opportunity':
        # The original separately budgeted BTC policy predates an explicit asset field.
        required.add('BTC')
    if missing := required - covered:
        return '缺本组有原件的估值。核 ' + '、'.join(sorted(missing)) + ' 的冻结标的、来源和参考价字段'
    if not covered:
        return '本组没有可核原件的产品估值'
    if participating or policy['kind'] == 'MONTHLY':
        relevant = required or covered
        measured = {asset for value in scoped.values() if value['reference'] for asset in value['assets']}
        if not measured.intersection(relevant):
            if policy['kind'] != 'MONTHLY':
                return '缺本标的的价格依据，定投参考价不能作为加仓报价'
            from .trading_comparison import _planning_leg
            # A verified planning price supports a future contribution, but not an entry quote.
            if not any(len(value['assets']) == 1 and (asset := value['assets'][0]) in relevant
                       and isinstance(_planning_leg(key, value, asset, at), dict)
                       for key, value in scoped.items()):
                return '定投缺可比价格。核本组冻结参考价，或同品种的规划价格、有效估值和可比币种。不能借用其他组的价格'
    return None


def standing_contribution(policy, result):
    return (policy['kind'] == 'MONTHLY' and result.get('decision') == 'CONTINUE'
            and _decimal(result.get('amount'), 'contribution') == Decimal(policy['budget']))


def market_inputs(database, record, *, at, state=None):
    result = record['payload']['result']
    inputs = {**{key: result[key] for key in ('conclusion', 'primary', 'alternatives', 'value')},
              **{'assessment/' + key: val for key, val in market_assessments(result).items()},
              **{'thesis/' + key: ref for key, ref in result.get('theses', {}).items()}}
    if result.get('cross_market'):
        inputs['value'] = investment_text(result, 'participation', include_premise=True)
        inputs['primary'] = investment_text(result, 'primary', include_premise=True)
        inputs['alternatives'] = [investment_text(result, f'alternative/{i}', include_premise=True)
                                  for i in range(len(result['alternatives']))]
    inputs.update({k: result[k] for k in ('crosscheck', 'invalidation') if k in result})
    if result.get('perpetual_close'):
        from .trading_hedge import PERPETUAL_MARK
        inputs[PERPETUAL_MARK] = result['perpetual_close']
    for name, comparison in result.get('event_comparisons', {}).items():
        inputs['forecast/' + name] = {key: comparison[key] for key in ('conclusion', 'reason', 'probability')}
    if result.get('rate_expectation'):
        inputs['rate_expectation'] = result['rate_expectation']
    valuations = product_valuations(result)
    checks = {}
    if any(terms.get('condition_ids') for terms in valuations.values()):
        if state is None:
            state = decision_state(database, record, at=at)
        for condition in state['conditions']:
            if not condition.get('from_prior_version'):
                check = {key: condition[key] for key in ('criterion', 'origin', 'observation_end', 'close_at', 'pending', 'next_review_at')
                         if key in condition}
                if condition.get('observation_closed'):
                    check['observation_closed'] = True
                check['outcome'] = (condition['review'] or {}).get('outcome')
                checks[condition['id']] = (check, condition.get('review_ref'))
    for name, terms in valuations.items():
        value = {key: terms[key] for key in ('assessment', 'basis', 'reference', 'assets', 'evidence',
                                             'value_zone', 'price_implication', 'nav_comparison', 'holding_case',
                                             'holding_estimate', 'holding_value_gap', 'holding_bounds', 'value_drivers',
                                             'reference_mark', 'planning_mark', 'historical_comparison', 'risk_change') if key in terms}
        if 'condition_ids' in terms:
            value['conditions'] = {key: {**checks[key][0], 'review_ref': checks[key][1]}
                                   if 'evidence' in terms else checks[key][0] for key in terms['condition_ids'] if key in checks}
        if terms.get('thesis_keys'):
            value['thesis_refs'] = valuation_theses(result, terms)
        inputs['valuation/' + name] = value
        # Previously adopted report items can still cite the old assessment path.
        inputs.setdefault('assessment/' + name, value['assessment'])
    return inputs


def position_choice(result):
    """Direction and rationale for the contract under evaluation."""
    held = result.get('conditional_actions', {}).get('PRESENT')
    return {**result, **held} if held else result


def _contract_basis(database, selected, citation, at, instrument):
    basis = _ranking_basis(database, selected, citation, at, field='value_zone.basis')
    source, quote = basis['source'], basis['quote']
    product = r'永续|合约|期货|perp|futures?|swap|derivative'
    if (source.startswith('valuation/') or not any(instrument.upper() in passage.upper()
            and re.search(product, passage, re.I) for passage in (source, quote))
            or (re.search(r'现货|\bspot\b', quote, re.I) and not re.search(product, quote, re.I))):
        raise ValueError('cite the frozen quote for the same perpetual contract')
    return basis


def _contract_prices(basis, currency):
    quote = re.sub(r'(?<=\d)\s*-\s*(?=\d)', '–', basis['quote'])
    # The cited excerpt starts at the relevant quote. A spot/index price or scenario later in it is a different basis.
    other = r'现货|指数|資金費|资金费|\bspot\b|\bindex\b|\bfunding\b'
    excerpt = re.split(other, quote, maxsplit=1, flags=re.I)[0]
    return {n for product, unit, n in _price_levels(excerpt, 'BTC') if product == 'BTC' and unit == currency}


def _cover_terms(database, result, selected, at, instrument, currency):
    timing = result.get('cover_timing')
    zone = result.get('value_zone')
    if timing not in ('NOW', 'AT_ZONE', 'ON_SIGNAL') or (zone is not None) != (timing == 'AT_ZONE'):
        raise ValueError('choose NOW, AT_ZONE with an evidenced first cover range, or ON_SIGNAL to wait for reassessment')
    if zone is None:
        return {'cover_timing': timing}
    if not isinstance(zone, dict) or zone.get('quote_unit') != currency:
        raise ValueError('price a first cover range in the currency of the protective contract')
    basis = _contract_basis(database, selected, zone.get('basis'), at, instrument)
    values = _value_zone({**zone, 'basis': basis['quote']})
    bounds = {Decimal(values['lower']), Decimal(values['upper'])}
    mentions_range = re.search(r'区间|价带|支撑区|承接区|回补区|range|band|zone', basis['quote'], re.I)
    if not mentions_range or not bounds <= _contract_prices(basis, currency):
        raise ValueError('cite the identified contract range and both endpoints for the first cover')
    return {'cover_timing': timing, 'value_zone': {**values, 'basis': basis}}


def hedge_input_issues(result, *, at, native_draft=False):
    """Check independent fields together. No price selection or inferred cost."""
    unit = result.get('unit_assessment')
    if not isinstance(unit, dict):
        return ['unit_assessment 需给保护期限、成本、情景依据及改判条件']
    issues = []
    extras = unit.keys() - {'horizon', 'cycle_basis', 'reassess_when', 'costs',
                            'scenarios', 'protection', 'decision_quote', 'quote_gap', 'switch_prices'}
    if native_draft:
        # The native adapter validates a nested KEEP excerpt and moves it to
        # result.report_focus before submission. Never accept it on the wire.
        extras.discard('report_focus')
    if extras:
        detail = 'unit_assessment 不接受字段 ' + '、'.join(sorted(extras))
        if 'basis_sensitivity' in extras:
            detail += '。基差敏感度由服务按同窗情景计算，在 btc_sensitivity.scenarios 核对'
        if extras & {'basis', 'research_price', 'current_price'}:
            detail += '。研究价按冻结的合约收盘绑定，决策价按本轮盘口另核'
        issues.append(detail)
    if 'cycle_basis' not in unit:
        issues.append('unit_assessment.cycle_basis 需独立的周期依据及原句')
    if bool(unit.get('decision_quote')) == bool(unit.get('quote_gap')):
        issues.append('unit_assessment 需本轮合约盘口 decision_quote 或明确的 quote_gap，二选一')
    terms = unit.get('protection')
    if not isinstance(terms, dict):
        terms = {}
    if 'scenarios' in terms:
        issues.append('情景数组只放在 unit_assessment.scenarios。核对 protection 中的重复或错位内容，保留一份原始情景')
    for key, purpose in (('horizon', '保护期限与用途'), ('reassess_when', '复评条件'),
                         ('costs', '资金费、手续费、滑点的依据或缺口及影响，逐项金额和 null 只放对应情景')):
        if not isinstance(unit.get(key), str) or not unit[key].strip():
            issues.append('unit_assessment.' + key + ' 用一段文字说明' + purpose)
    for key, value in (('result.valid_until', result.get('valid_until')),
                       ('protection.until', terms.get('until'))):
        try:
            end = _time(value, key)
        except (ValueError, TypeError, OverflowError):
            issues.append(key + ' 用带时区的 ISO 8601 时刻，期限说明另放 unit_assessment.horizon')
        else:
            if end <= at:
                issues.append(key + ' 已到期，按新时点重新评估保护窗口')
    rows = unit.get('scenarios', [])
    if 'scenarios' in unit and (not isinstance(rows, list) or not rows):
        return issues + ['scenarios 给非空情景数组，无法估值时省略并在 protection.gap 说明影响']
    roles = set()
    for i, row in enumerate(rows):
        where = f'scenarios[{i}] '
        if not isinstance(row, dict):
            issues.append(where + '分别给情景名称、价格和每 BTC 成本')
            continue
        extras = row.keys() - {'case', 'role', 'exit_price', 'funding', 'fees_slippage', 'hold_cost_difference',
                               'spot_change', 'spot_sale_cost'}
        if extras:
            issues.append(where + '不接受字段 ' + '、'.join(sorted(extras)))
        role = row.get('role')
        if 'role' in row or row.keys() & {'spot_change', 'spot_sale_cost'} or 'exit_price' not in row:
            if role not in ('RETEST', 'CONTINUATION', 'REBOUND'):
                issues.append(where + '同窗须另给 role（RETEST、CONTINUATION、REBOUND），case 只是名称')
            elif role in roles:
                issues.append(where + role + ' 在同一窗口重复')
            else:
                roles.add(role)
                if role in ('RETEST', 'CONTINUATION') and terms.get('recent_low') is None:
                    issues.append(where + role + ' 需同一合约的 protection.recent_low')
        if not isinstance(row.get('case'), str) or not row['case'].strip():
            issues.append(where + '缺 case 情景名称')
        if 'exit_price' not in row and role != 'RETEST':
            issues.append(where + '缺 exit_price，仅明确 RETEST 才能沿用 recent_low')
        for field in ('funding', 'fees_slippage'):
            if field not in row:
                issues.append(where + '缺 ' + field + '，确实未知时显式填 null 并说明影响')
        for field in ('exit_price', 'funding', 'fees_slippage', 'hold_cost_difference', 'spot_change', 'spot_sale_cost'):
            if field not in row or (field != 'exit_price' and row[field] is None):
                continue
            try:
                price = _decimal(row[field], field, signed=field in ('funding', 'spot_change', 'hold_cost_difference'))
                if field == 'exit_price' and not price:
                    raise ValueError('exit_price must be positive')
            except ValueError as exc:
                issues.append(where + str(exc))
    return issues


def hedge_scenarios(current_price, scenarios, *, recent_low=None):
    """Incremental P&L per BTC from now, in the quote currency of the linear short."""
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError('provide the priced scenarios or omit scenarios when no price is established')
    result = []
    for scenario in scenarios:
        if isinstance(scenario, dict) and scenario.get('role') == 'RETEST' and 'exit_price' not in scenario:
            if recent_low is None:
                raise ValueError('RETEST requires the same contract low in protection.recent_low')
            # The chosen role identifies this exact price, never a rounded or synthetic level.
            scenario = {**scenario, 'exit_price': recent_low}
        required = {'case', 'exit_price', 'funding', 'fees_slippage'}
        if (not isinstance(scenario, dict) or not required <= scenario.keys()
                or scenario.keys() - required - {'role', 'spot_change', 'spot_sale_cost', 'hold_cost_difference'}):
            raise ValueError('identify the scenario, exit price, signed net funding and incremental costs per BTC')
        exit_price = _decimal(scenario['exit_price'], 'scenario exit price')
        funding = _decimal(scenario['funding'], 'signed funding', signed=True) if scenario['funding'] is not None else None
        costs = _decimal(scenario['fees_slippage'], 'fees and slippage') if scenario['fees_slippage'] is not None else None
        if exit_price <= 0 or costs is not None and costs < 0:
            raise ValueError('scenario price must be positive and trading costs nonnegative')
        gross = current_price - exit_price
        net = gross + funding - costs if funding is not None and costs is not None else None
        result.append({'case': _text(scenario['case'], 'scenario basis'), 'exit_price': _amount_text(exit_price),
                       'funding': _amount_text(funding) if funding is not None else None,
                       'fees_slippage': _amount_text(costs) if costs is not None else None,
                       'gross_per_btc': _amount_text(gross), 'net_per_btc': _amount_text(net) if net is not None else None})
        if scenario.get('hold_cost_difference') is not None:
            result[-1]['hold_cost_difference'] = _amount_text(_decimal(
                scenario['hold_cost_difference'], 'future cover costs less immediate cover costs', signed=True))
        if 'role' in scenario:
            result[-1]['role'] = _text(scenario['role'], 'same-window stress role')
            for key in ('spot_change', 'spot_sale_cost'):
                value = scenario.get(key)
                result[-1][key] = None if value is None else _amount_text(_decimal(value, key, signed=key == 'spot_change'))
        elif 'spot_change' in scenario or 'spot_sale_cost' in scenario:
            raise ValueError('name the same-window scenario role for the spot comparison')
    return result


def _flat_hedge_focus(result, judgement):
    from .trading_report import exact_passage
    selected = judgement['direction_comparison']['KEEP']
    focus = result.get('report_focus')
    if focus is None:
        focus = {'reason': judgement['reason'], 'reassess_when': judgement['risk']}
    reason_sources = (selected, judgement['reason'])
    if (not isinstance(focus, dict) or set(focus) != {'reason', 'reassess_when'}
            or not any(exact_passage(source, focus['reason']) for source in reason_sources)
            or not exact_passage(judgement['risk'], focus['reassess_when'])):
        raise ValueError('select report_focus.reason from the adopted reason or KEEP comparison and '
                         'report_focus.reassess_when from the principal economic risk, using complete sentences '
                         'that explain why protection stays at zero and which economic observation would change it')
    return dict(focus)


def position_options(view, *, original):
    main_contract = (view.get('account'), view.get('wallet'), view.get('instrument')) == ('MAIN', 'USDⓈ-M', 'BTCUSDT')
    absent = view.get('status') == 'ABSENT' and (not original or main_contract)
    feasible = {'KEEP', 'INCREASE'} if absent else SHORT_DIRECTIONS | {'EXIT'}
    return main_contract, absent, feasible


def _position(database, judgement, applied_policy, policy, result, *, subject, market_inputs, at,
              market=None, run_ref=None):
    from . import trading_hedge
    choice = judgement['decision']
    view = policy.get('account_view', {})
    original = subject == POSITION_SUBJECT
    confirmation = policy.get('position_confirmation') if original else None
    confirmed_closed = confirmation is not None and confirmation['status'] == 'ABSENT'
    can_cover = choice == 'REDUCE' and not confirmed_closed
    main_contract, absent, feasible = position_options(view, original=original)
    observed = bool(confirmation and main_contract and confirmation.get('source') in MAIN_POSITION_SOURCES
                    and confirmation.get('status') == view.get('status') and view.get('status') in ('PRESENT', 'ABSENT'))
    if original and (choice == 'NO_POSITION' or absent and not observed):
        raise ValueError('compare opening and staying flat from direct, current main-wallet evidence')
    if original and not observed and choice in feasible:
        judgement['conditional_actions'] = trading_hedge.conditional_actions(result.get('conditional_actions'), choice)
    elif result.get('conditional_actions') is not None:
        raise ValueError('conditional branches are only for an unconfirmed main-account short')
    if original and not can_cover and (result.get('value_zone') is not None or result.get('cover_timing') is not None):
        raise ValueError('first cover terms require an adopted reduction and a short that may still be open')
    if original:
        if choice not in feasible | {'UNRESOLVED', 'NO_POSITION'}:
            raise ValueError('assess increasing, keeping or reducing the spot hedge')
        if choice in feasible:
            assets = result.get('hedged_assets')
            if (not isinstance(assets, list) or not all(isinstance(a, str) for a in assets)
                    or len(set(assets)) != len(assets) or (choice == 'INCREASE' or choice == 'KEEP' and not absent
                       or judgement.get('conditional_actions', {}).get('ABSENT', {}).get('decision') == 'INCREASE') and not assets
                    or any(view['holdings'].get(a, {}).get('status') != 'NONZERO' for a in assets)):
                raise ValueError('identify observed nonzero underlying assets in account_view.holdings, once per asset')
            accounts = view.get('accounts', {})
            overview = accounts.get('web_overview', {})
            if accounts.get('main_spot', {}).get('status') != 'CURRENT' and not (
                    overview.get('last_complete_at') and overview['last_complete_at'] == overview.get('as_of')
                    and set(assets) <= overview.get('holdings', {}).keys()):
                raise ValueError('identify a dated complete main-account overview or current spot holdings for the hedge')
            comparison = result.get('direction_comparison')
            if not isinstance(comparison, dict) or comparison.keys() != feasible:
                raise ValueError('compare feasible hedge actions for this position: ' + ', '.join(sorted(feasible)))
            proxies = result.get('exposure_basis', {})
            if not isinstance(proxies, dict) or proxies.keys() != set(assets) - {'BTC'}:
                raise ValueError('cite the frozen exposure relationship for each non-BTC asset counted in the hedge')
            if proxies:
                verified = {}
                for asset, anchor in proxies.items():
                    citation = _ranking_basis(database, market_inputs, anchor, at, field='exposure_basis.' + asset)
                    marked = market_inputs[citation['source']]
                    if (asset not in citation['quote'].upper() and
                            not (isinstance(marked, dict) and asset in marked.get('assets', ()))):
                        raise ValueError('the hedge exposure citation must identify the observed asset ' + asset)
                    verified[asset] = citation
                judgement['exposure_basis'] = verified
            judgement['hedged_assets'] = sorted(assets)
            judgement['direction_comparison'] = {action: _text(reason, 'net hedge trade-off at this price')
                                                for action, reason in comparison.items()}
    if original and choice in feasible:
        unit = result.get('unit_assessment')
        if issues := hedge_input_issues(result, at=millis(at)):
            raise ValueError('。'.join(issues))
        contract = policy['inputs']['position']
        instrument = contract.get('instrument') or 'BTCUSDT'
        currency = contract.get('currency') or 'USDT'
        mark = market_inputs.get(trading_hedge.PERPETUAL_MARK) or {}
        if (not mark.get('close') or mark['instrument'] != instrument + '-PERP' or mark['currency'] != currency):
            raise Conflict('verified perpetual close unavailable. Review its gap and assess UNRESOLVED if material')
        basis = {'source': trading_hedge.PERPETUAL_MARK, 'quote': mark['assessment']}
        price = _decimal(mark['close'], 'verified perpetual close')
        cycle = _ranking_basis(database, market_inputs, unit['cycle_basis'], at, field='cycle_basis')
        price_sentence = re.split(r'[。；;\n]', basis['quote'], maxsplit=1)[0]
        if (cycle == basis or cycle['quote'] in price_sentence
                or cycle['source'] == 'alternatives'
                or re.fullmatch(r'[\d,.\s–—/-]+(?:USDT|USD)?', cycle['quote'], re.I)
                or re.match(r'^(若|如果|假设|倘若|一旦|if\b|assuming\b)', cycle['quote'], re.I)):
            raise ValueError('cite a distinct cycle observation beyond the contract quote; the two excerpts may share a source')
        cycle_value = market_inputs[cycle['source']]
        if cycle['source'] == trading_hedge.PERPETUAL_MARK:
            raise ValueError('a frozen close cannot supply its own independent cycle evidence')
        if cycle['source'].startswith('valuation/') and 'BTC' not in cycle_value.get('assets', ()):
            raise ValueError('use a cycle observation applicable to BTC')
        horizon = _text(unit['horizon'], 'how long or under what market conditions the observed spot exposure needs protection')
        trigger = _text(unit['reassess_when'], 'next observation that calls for reassessing protection')
        measured = judgement['unit_assessment'] = {'decision_version': 2, 'basis': basis, 'research_price': _amount_text(price),
                                        'research_at': mark['observed_at'], 'research_interval_seconds': mark['interval_seconds'],
                                        'horizon': horizon,
                                        'cycle_basis': cycle, 'reassess_when': trigger,
                                        'costs': _text(unit['costs'], 'funding, fees and slippage over the stated horizon')}
        if unit.get('decision_quote'):
            quote = trading_hedge.decision_quote(database, unit['decision_quote'], market, run_ref, at,
                                                   policy_basis=policy['basis'])
            measured['decision_quote'] = quote
            price = Decimal(quote['bidPrice'])
        else:
            measured['quote_gap'] = _text(unit['quote_gap'], 'missing decision book and condition for acting')
            if result.get('cover_timing') == 'NOW':
                raise Conflict('do not use a research quote to recommend covering now')
        measured['current_price'] = _amount_text(price)
        terms = unit.get('protection')
        if 'scenarios' in unit:
            low = terms.get('recent_low') if isinstance(terms, dict) else None
            measured['scenarios'] = hedge_scenarios(price, unit['scenarios'], recent_low=low)
        from .trading_comparison import protection
        ask = Decimal(measured['decision_quote']['askPrice']) if 'decision_quote' in measured else None
        measured['protection'] = protection(terms, price, feasible, choice, measured.get('scenarios', []), ask=ask)
        until = unit['protection'].get('until')
        if _time(until, 'end of the original hedge comparison') <= millis(at):
            raise ValueError('compare future hedge outcomes over a prospective window')
        measured['protection']['until'] = until
        partial_cover = unit['protection'].get('partial_cover_btc')
        if partial_cover is not None and (not observed or absent or 'BTC' not in judgement['hedged_assets']):
            raise Conflict('size the partial comparison against directly observed BTC exposure and short only')
        if 'decision_quote' in measured:
            measured['readback_limits'] = trading_hedge.scenario_limits(measured.get('scenarios', []))
            trading_hedge.hedge_effects(measured.get('scenarios', []), measured['decision_quote'])
            if observed and 'BTC' in judgement['hedged_assets']:
                measured['protection'].update(trading_hedge.btc_sensitivity(
                    view.get('futures_refresh'), measured['decision_quote'], measured.get('scenarios', []), partial_cover))
        measured['switch_prices'] = trading_hedge.switch_prices(unit.get('switch_prices', []), measured)
        if observed and 'BTC' in judgement['hedged_assets']:
            trading_hedge.validate_direction(choice, view.get('futures_refresh'), measured, partial_cover)
        if can_cover:
            if result.get('cover_timing') == 'NOW' and not trading_hedge.can_cover_now(view.get('futures_refresh'), measured):
                raise Conflict('confirm the position, both order scopes, remaining cover and decision ask before NOW')
            judgement.update(_cover_terms(database, result, market_inputs, at, instrument, currency))
        judgement['reason'] = _text(result.get('reason'), 'why this hedge direction fits now and what would change it')
        if observed and absent and choice == 'KEEP':
            judgement['report_focus'] = _flat_hedge_focus(result, judgement)
    entry = policy.get('entry_reference')
    applied_policy['analysis_mode'] = PRICE_BASELINE_DIRECTIONAL if entry else CONTRACT_DIRECTIONAL
    if original:
        applied_policy.update(position_account='MAIN', position_status=view['status'] if main_contract else 'UNKNOWN',
                              review_focus=SHORT_REVIEW)
        if confirmation:
            applied_policy.update(position_confirmation=confirmation, position_status=confirmation['status'])
        if view.get('last_verified_position'):
            applied_policy['last_verified_position'] = view['last_verified_position']
        if view.get('futures_refresh'):
            applied_policy['futures_refresh'] = view['futures_refresh']
        applied_policy['position_coverage'] = view.get('coverage', 'UNKNOWN')
    elif view:
        applied_policy.update(position_status=view['status'], position_account=view['account'])
    if entry:
        applied_policy['entry_reference'] = entry


def _include_fund_sources(evidence, marks):
    # The service has verified the book, market, run, session and account.
    # Keep each consumed source in the same decision's retention graph.
    present = {ref['digest'].removeprefix('sha256:') for ref in evidence if ref.get('type') == 'BLOB'}
    return [*evidence, *(m['source'] for m in marks.values()
                         if m['source']['digest'].removeprefix('sha256:') not in present)]


def adopt_personal(database, public, inputs, /, *, subject, expected_version, policy, result, evidence, run,
                   market_refs=('conclusion',)):
    require_economic_reason(result, measured=bool(policy.get('account_view')), allow_position_scope=subject == POSITION_SUBJECT)
    objects = Entities(database)
    # Portfolio members share a single verified view inside the serialized writer.
    # Standalone decisions must still resolve the original binding and all live checks.
    if inputs is None:
        public = _bound_record(objects, binding(public), current=True)
    if public['kind'] != 'DECISION' or public['scope'] != 'PUBLIC' or not public['active']:
        raise ValueError('personal decisions require an independently frozen public judgement')
    as_of = _time(run.get('known_at'), 'frozen knowledge cutoff')
    if public['known_ms'] > as_of or _time(public['payload']['result']['valid_until'], 'market expiry') <= as_of:
        raise Conflict('the public judgement is outside the applicable decision window')
    if inputs is None:
        state = decision_state(database, public, at=run['known_at'])
        if state['status'] != 'CURRENT':
            raise Conflict('the public judgement requires reassessment before personal adoption')
        inputs = market_inputs(database, public, at=run['known_at'], state=state)

    def references():
        if (not isinstance(market_refs, (list, tuple)) or not market_refs
                or not all(isinstance(k, str) for k in market_refs) or len(set(market_refs)) != len(market_refs)):
            raise ValueError('select distinct references from work.market_keys')
        unknown = [str(i) for i, name in enumerate(market_refs) if name not in inputs]
        if unknown:
            raise ValueError('missing from work.market_keys at indexes ' + ', '.join(unknown))
        return {field: inputs[field] for field in market_refs}

    checked = check_fields({
        'market_refs': references,
        'result.risk': lambda: _text(result.get('risk'), 'principal risk'),
        'result.opportunity_cost': lambda: _text(result.get('opportunity_cost'), 'forgone opportunity'),
        'result.valid_until': lambda: _time(result.get('valid_until'), 'decision expiry'),
    })
    kind = policy.get('kind')
    reason_gap = policy_reason_gap(kind, result, subject, shared_funds=shared_funding(policy, policy.get('account_view')))
    if reason_gap:
        raise ValueError(reason_gap)
    fields = policy['inputs']
    if not all(fields.get(key) for key in ('purpose', 'constraints', 'effective_from')):
        raise Conflict('capture this policy with its effective date, purpose and constraints before deciding this subject')
    if fields['effective_from'] > utc(run['known_at']).astimezone(ZoneInfo(policy.get('calendar', 'UTC'))).date().isoformat():
        raise Conflict('the mandate was not yet effective at this decision cutoff')
    selected = checked['market_refs']
    if kind == 'POSITION' and subject == POSITION_SUBJECT:
        from .trading_hedge import PERPETUAL_MARK
        if PERPETUAL_MARK in inputs:
            selected[PERPETUAL_MARK] = inputs[PERPETUAL_MARK]
    rate = inputs.get('rate_expectation')
    if kind == 'MONTHLY' and rate and set(policy.get('inputs', {}).get('weights', ())).intersection(rate['assets']):
        selected['rate_expectation'] = rate
    choice = result.get('decision')
    standing = standing_contribution(policy, result)
    if kind == 'MONTHLY':
        selected.update(basket_valuations(inputs, policy))
        risks = monthly_holding_risks(inputs, policy)
        previous = current_decision(database, subject)
        target = contribution_schedule(policy, run['known_at'], previous, run_ref=run['ref'])['planned_date']
        result = {**result, 'conditions': monthly_review_conditions(result, policy, risks, target, run['known_at'])}
    elif kind == 'TOPUP':
        for basket in policy['baskets'].values():
            selected.update(basket_valuations(inputs, {'inputs': basket}, risk_funds=policy.get('planning_funds')))
        if 'conditions' not in result:
            result = {**result, 'conditions': []}
    elif kind in ('OPPORTUNITY', 'POSITION'):
        selected.update(overlay_thesis_valuations(inputs, subject, policy))
        result = {**result, 'conditions': overlay_review_conditions(result, policy, selected, subject)}
    linked = {key for name, value in selected.items() if name.startswith('valuation/')
              for key in value.get('thesis_refs', {})}
    selected.update({'thesis/' + key: inputs['thesis/' + key] for key in sorted(linked)})
    if not standing and not (kind == 'MONTHLY' and result.get('account_constraint')) and kind in {'MONTHLY', 'OPPORTUNITY'} and not covers_spot_policy(
            subject, policy, selected, choice=choice, at=run['known_at']):
        raise ValueError('cover the products and cite a supported price comparison when ranking monthly capital or adding exposure')
    if kind not in CHOICES or choice not in CHOICES[kind]:
        raise ValueError('the choice must match its investment purpose')
    applied_policy = {'kind': kind, 'basis': _text(policy.get('basis'), 'applicable policy and facts'),
                      **{key: fields[key] for key in ('purpose', 'constraints', 'effective_from')}}
    if kind == 'TOPUP' and 'sizing' in fields:
        applied_policy['sizing'] = fields['sizing']
        if 'opportunity_basis' in fields:
            applied_policy['opportunity_basis'] = fields['opportunity_basis']
    if policy.get('source'):
        applied_policy['source'] = policy['source']
    ranked_monthly = kind == 'MONTHLY' and choice != 'UNRESOLVED'
    judgement = {'decision': choice,
                 'risk': checked['result.risk'],
                 'opportunity_cost': checked['result.opportunity_cost'],
                 **_horizon(result, run, personal=True, allow_empty=kind in {'MONTHLY', 'TOPUP'} or choice in {'UNRESOLVED', 'NO_POSITION'})}
    ranked_short = kind == 'POSITION' and subject == POSITION_SUBJECT and choice in SHORT_DIRECTIONS
    if not (ranked_monthly or ranked_short):
        judgement['reason'] = _text(result.get('reason'), 'decisive reason')
    steps = result.get('plan_steps', {})
    if not isinstance(steps, dict) or steps:
        raise ValueError('a condition reopens its economic decision; submit the new choice after reassessment')
    judgement['plan_steps'] = {}
    if checked['result.valid_until'] > millis(public['payload']['result']['valid_until']):
        raise ValueError('the personal decision cannot outlive its frozen market judgement')
    if choice == 'UNRESOLVED':
        judgement['gap'] = _text(result.get('gap'), 'missing evidence that could change the choice')
    if standing and (risks or result.get('case_basis')):
        judgement['case_basis'] = _decision_case(risks or selected, result.get('case_basis'), policy)
    if ((kind == 'OPPORTUNITY' and choice != 'UNRESOLVED')
            or (kind in ('OPPORTUNITY', 'POSITION') and result.get('case_basis'))):
        states = {'INTACT', 'IMPAIRED', 'OPEN_RISK'} if choice not in {'WAIT', 'UNRESOLVED'} else None
        judgement['case_basis'] = _decision_case(selected, result.get('case_basis'), policy, states=states, subject=subject)
    if kind == 'MONTHLY' or (kind == 'OPPORTUNITY' and 'budget' in policy):
        budget = _decimal(policy.get('budget'), 'applicable budget')
        if budget <= 0:
            raise ValueError('an applicable contribution policy needs a positive budget')
        applied_policy.update(budget=_amount_text(budget), currency=_text(policy.get('currency'), 'policy currency'))
        if kind == 'MONTHLY':
            applied_policy.update(calendar=policy['calendar'], day_of_month=policy['day_of_month'], weights=policy['inputs']['weights'])
            scheduled_contribution(database, result, judgement, policy, selected, run, previous)
            comparison = judgement.get('comparison_at_price') or judgement.get('unranked_comparison')
            if comparison and comparison.get('paths'):
                from .trading_comparison import monthly_spot, planning_scenarios, planning_summary
                study = planning_scenarios(policy, selected, comparison['paths'], run['known_at'])
                comparison['reference_scenarios'] = study
                if study.get('fund_repricing'):
                    evidence = _include_fund_sources(evidence, policy['fund_asks'])
                from .trading_comparison import marginal_test
                amounts = sorted(Decimal(row['amount']) for row in judgement['comparisons'])
                if choice == 'UNRESOLVED':
                    # Compare the entire unresolved band including its cheapest
                    # trial. The presented conditional branches are not orders.
                    comparison['increments'] = [marginal_test(study, b, a) for a, b in zip(amounts, amounts[1:])]
                elif judgement.get('runner_up_amount') is not None:
                    lo, hi = sorted((Decimal(judgement['amount']), Decimal(judgement['runner_up_amount'])))
                    comparison['increments'] = [marginal_test(study, hi, lo)]
                    bind_alternative(judgement, comparison)
                view = monthly_spot(database, run, binding(public), policy, selected, comparison['paths'],
                                    _evidence(evidence, required=False),
                                    chosen=judgement.get('amount'), runner=judgement.get('runner_up_amount'))
                _bind_monthly_spot(comparison, view)
                dated = [c for c in comparison.get('cases', ()) if c.get('price_window')]
                if dated:
                    present = {r.get('digest','').removeprefix('sha256:') for r in evidence if r.get('type')=='BLOB'}
                    evidence = [*evidence, *(r for r in policy['price_windows']['sources']
                                             if r['digest'].removeprefix('sha256:') not in present)]
                if any(c.get('report_as') for c in dated):
                    # Historical changes and a current entry versus retaining
                    # cash answer different questions. Keep both accountable.
                    now = _current_cash_test(view, judgement, applied_policy['budget'])
                    if not now and (view or {}).get('preference'):
                        now = view['preference'].get('summary')
                    if not now:
                        now = planning_summary(study, applied_policy['budget'], chosen=judgement.get('amount'),
                                               runner=judgement.get('runner_up_amount'))
                    if now:
                        judgement['reason'] += ' ' + now
                elif not any(c.get('report_as') for c in comparison.get('cases', ())):
                    preference = (view or {}).get('preference') or {}
                    explanation = (preference.get('summary') or
                                   (not preference and (view or {}).get('summary')) or
                                   planning_summary(study, applied_policy['budget'], chosen=judgement.get('amount'),
                                                    runner=judgement.get('runner_up_amount'),
                                                    test_debits=not comparison.get('cases')))
                    if explanation:
                        judgement['reason'] += ' ' + explanation
                switch = _monthly_switch_text(judgement, applied_policy['currency'])
                if not switch and comparison['switch_when'] not in judgement['reason']:
                    switch = comparison['switch_when']
                if switch:
                    judgement['reason'] += ' ' + switch
        else:
            if 'calendar' in policy:
                judgement['month'] = _monthly_window(policy, judgement, run)
            _opportunity(judgement, policy, result, budget)
            if choice != 'UNRESOLVED':
                extra = result.get('incremental_value')
                if not isinstance(extra, dict):
                    raise ValueError('assess the incremental spot purchase at its own price against the dated basket')
                judgement['incremental_value'] = {k: _text(extra.get(k), label) for k, label in (
                    ('at_price', 'the value of adding at the current spot price relative to waiting'),
                    ('concentration', 'the additional concentration over the standing monthly allocation'),
                    ('switch_when', 'the price or demand evidence that would change the incremental choice'))}
            if fields.get('asset') or subject == 'independent-opportunity':
                applied_policy['asset'] = fields.get('asset') or 'BTC'
    if kind == 'OPPORTUNITY' and 'limit' in policy.get('inputs', {}):
        applied_policy['limit'] = policy['inputs']['limit']
    if kind == 'TOPUP':
        from . import trading_proportional
        trading_proportional.assess(database, policy, result, judgement, selected, binding(public),
                                    current_decision(database, subject), run['known_at'], run_ref=run['ref'])
        for group in judgement['topup'].get('groups', {}).values():
            if asks := (group.get('entry_test') or {}).get('fund_asks'):
                evidence = _include_fund_sources(evidence, asks)
            for check in group.get('economics', {}).get('access', {}).values():
                if check.get('source') and check['source'] not in evidence:
                    from .trading import public_evidence
                    evidence = [*evidence, *public_evidence(database, [check['source']], run=run)]
    if kind == 'POSITION':
        _position(database, judgement, applied_policy, policy, result, subject=subject, market_inputs=selected,
                  at=run['known_at'], market=binding(public), run_ref=run['ref'])
        source = judgement.get('unit_assessment', {}).get('decision_quote', {}).get('source')
        if source and source not in evidence:
            evidence = [*evidence, source]
        if subject != POSITION_SUBJECT and result.get('value_zone') is not None:
            held_action = judgement.get('conditional_actions', {}).get('PRESENT', judgement)
            if held_action['decision'] != 'REDUCE':
                raise ValueError('a short cover zone applies to a partial reduction of an existing position')
            judgement['value_zone'] = _value_zone(result['value_zone'])
    account_view = policy.get('account_view')
    account_basis = {}
    if account_view:
        effect = result.get('account_effect')
        if not isinstance(effect, dict) or effect.get('basis') != account_view['basis']:
            raise Conflict('assess this member against the current account_view and bind result.account_effect.basis')
        from . import trading_accounts
        assessment = _text(effect.get('assessment'), 'effect of account coverage on this choice')
        unsupported = trading_accounts.unbacked_spot(account_view, trading_accounts.member_claims(result, assessment))
        if unsupported:
            raise ValueError('the current account snapshot does not support the stated holding or weight for ' + unsupported)
        account_basis = {'account_basis': {'basis': account_view['basis'], 'basis_revision': trading_accounts.BASIS_REVISION,
                                           'snapshot': account_view['snapshot'], 'assessment': assessment,
                                           **({'planning_funds': account_view['planning_funds']} if kind == 'TOPUP' else {}),
                                           'holdings': {a: account_view['holdings'][a] for a in account_view['assets']}}}
    in_position = judgement.get('conditional_actions', {}).get('PRESENT')
    evidence_required = choice != 'UNRESOLVED' or (in_position is not None and in_position['decision'] != 'UNRESOLVED')
    payload = {'subject': subject, 'allocation_method': ALLOCATION_METHOD,
               **({'scenario_cost_display': 'ASSUMPTIONS'} if subject == POSITION_SUBJECT else {}),
               'market': binding(public), 'policy': applied_policy, **account_basis,
               'market_inputs': selected, 'result': judgement}
    # Check the actual assembled rationale against the same rule as report readiness.
    if kind == 'MONTHLY' and (issue := stored_policy_issue(payload)):
        raise ValueError(subject + ' ' + issue)
    return _save(objects, kind='PLAN', object_id=_object_id(PERSONAL_PREFIX, subject), scope='PERSONAL',
                 payload=payload,
                 evidence=[{'type': 'BLOB', 'digest': public['digest'], 'relation': 'FROZEN_MARKET_BASIS'},
                           *([{'type': 'BLOB', 'digest': account_view['snapshot']['digest'], 'relation': 'ACCOUNT_SCOPE_AT_ADOPTION'}]
                             if account_view else []),
                           *_evidence(evidence, required=evidence_required)], run=run,
                 expected_version=expected_version, reason=judgement['reason'])


def _review_id(record, condition_id):
    return REVIEW_PREFIX + identity(record['kind'], record['object_id'], record['version'], condition_id)


def _condition_basis(condition):
    return {key: value for key, value in condition.items() if key not in {'original_review', 'predecessor'}}


def _condition_version(objects, owner, version, versions, *, target=None):
    """Share immutable versions only within one history read. Reviews still use their own cutoff."""
    if type(version) is not int:
        raise ValueError('a condition needs the exact decision version')
    key = (owner['kind'], owner['object_id'], version)
    if key not in versions:
        record = objects.get(*key[:2], version=version)
        if record:
            # Historical plans include entire books, accounts and previous carry lists. Do not
            # retain those per version or recompute their policy period for every public trigger.
            payload = record['payload']
            scope = {'condition_sources': payload.get('condition_sources', {})}
            scope['result'] = {'conditions': payload['result']['conditions']}
            if payload.get('policy', {}).get('kind') == 'MONTHLY':
                scope['reminders'] = {c['id']: _monthly_reminder(payload, c) for c in scope['result']['conditions']}
            record = {**binding(record), 'scope': record['scope'],
                      'known_ms': record['known_ms'], 'recorded_ms': record['recorded_ms'],
                      'payload': scope}
        versions[key] = record
    record = versions[key]
    if target is not None and (not record or target != binding(record)):
        raise Conflict('the condition reference must match its original decision and scope')
    return record


def _original_reminder(objects, owner, check, versions):
    def key(ref):
        if ref == binding(owner):
            return _monthly_reminder(owner['payload'], check)
        record = _condition_version(objects, owner, ref['version'], versions, target=ref)
        return record['payload'].get('reminders', {}).get(check['id'])

    original = key(check['origin'])
    if check['target'] != check['origin'] and key(check['target']) != original:
        return None
    return original


def _reminder_key(objects, owner, check, versions):
    if (not check['due'] or check.get('predecessor') or check.get('observation_closed')
            or (check.get('review') or {}).get('revision_required')
            or (check.get('review_known_ms') or 0) >= millis(check['next_review_at'])):
        return None
    return _original_reminder(objects, owner, check, versions)


def _group_reminders(objects, owner, checks, versions):
    """Offer exact optional co-reviews. All due rows remain visible until actually reviewed."""
    groups = {}
    for check in checks:
        key = _reminder_key(objects, owner, check, versions)
        if key:
            groups.setdefault(key, []).append(check)
    for group in groups.values():
        if len(group) > 1:
            first, *earlier = sorted(group, key=lambda c: c['origin']['version'], reverse=True)
            first['also_due'] = [c['target'] for c in earlier]


def _condition_review_sources(objects, record, condition, versions):
    condition_id = condition['id']
    source = record['payload'].get('condition_sources', {}).get(condition_id)
    if source:
        origin = _condition_version(objects, record, source['target']['version'], versions, target=source['target'])
        if (origin['kind'] != record['kind'] or origin['object_id'] != record['object_id']
                or origin['version'] >= record['version']):
            raise Conflict('a carried condition must refer to the original scope')
        return origin, [_review_id(origin, condition_id)], source.get('prior_review')
    return record, [_review_id(record, condition_id)], None


def _condition_history(objects, record, condition, *, at, versions):
    origin, names, archived = _condition_review_sources(objects, record, condition, versions)
    reviews = [objects.get('REVIEW', name, as_of=at) for name in names]
    if archived:
        prior = objects.get('REVIEW', archived['object_id'], version=archived['version'])
        if not prior or binding(prior) != archived:
            raise Conflict('the recovered review does not match its exact recorded result')
        if prior['known_ms'] <= millis(at):
            reviews.append(prior)
    latest = max((review for review in reviews if review),
                 key=lambda r: (r['known_ms'], r['recorded_ms']), default=None)
    return origin, latest


def _linked_condition(objects, ref, *, owner, max_version, versions, strictly_earlier=False):
    if owner is None:
        raise ValueError('a condition transition needs a previous decision')
    record = _condition_version(objects, owner, ref['target']['version'], versions, target=ref['target'])
    if record['version'] > max_version or (strictly_earlier and record['version'] == max_version):
        raise ValueError('condition transitions must refer to an earlier version of the same decision')
    condition = next((c for c in record['payload']['result']['conditions'] if c['id'] == ref['condition_id']), None)
    if condition is None:
        raise ValueError('the prior condition does not exist in its referenced decision')
    return record, condition


def _owned_checks(rows):
    """One entry per original test, including a displaced child's independent predecessor."""
    checks = {}
    for row in rows:
        for check in (row, row.get('prior_check')):
            if check:
                key = check['origin']['version'], check['id']
                if key not in checks or checks[key]['target']['version'] < check['target']['version']:
                    checks[key] = check
    return checks.values()


def _owned_check(checks, target, cid):
    if type(target.get('version')) is int:
        for check in checks:
            if cid == check['id'] and target in (check['target'], check['origin']):
                return check
    raise Conflict('no open condition on the current decision points to this version')


def _condition_transitions(objects, previous, result, prior, *, at, monthly_risks=None, proposal=None):
    """Keep still-open, displaced tests visible at their original version and clock."""
    carried, versions, handled, retired = {}, {}, set(), set()
    predecessor_reviews = {}
    rows = decision_state(objects.db, previous, at=at)['conditions'] if previous else []
    active = {c['id']: c for c in rows if not c.get('from_prior_version')}
    existing = _owned_checks(rows)

    def prior_result(ref, *, require_open=False):
        check = _owned_check(existing, ref['target'], ref['condition_id'])
        if not live_window(check, None) or (require_open and not check['pending']):
            raise Conflict('a closed condition cannot impose a successor obligation')
        return (check['origin']['version'], check['id']), check['review_ref']

    for ref in result.get('retired_conditions', []):
        key, _ = prior_result(ref)
        if key in retired:
            raise ValueError('a condition can be retired only once in a decision')
        retired.add(key)
    for condition in result['conditions']:
        cid = condition['id']
        original = prior.get(cid)
        if (monthly_risks and original and cid in active and proposal and original['review_at'] != condition['review_at']
                and not original.get('predecessor') and active[cid]['pending']
                and millis(original['review_at']) <= millis(condition['review_at'])
                and millis(active[cid]['next_review_at']) <= millis(condition['review_at'])):
            # A later public check cannot extend a personal deadline or create a second
            # obligation for the same public observation. Only a real review can reschedule it.
            reminder = _monthly_reminder(proposal, condition)
            if reminder and reminder == _original_reminder(objects, previous, active[cid], versions):
                condition['review_at'] = original['review_at']
        same_test = original is not None and _condition_basis(condition) == _condition_basis(original)
        if same_test and (cid not in active or not active[cid]['pending']):
            raise Conflict('a completed test cannot be carried into another decision')
        if original and not same_test and original.get('close_at') and all(
                condition.get(k) == original.get(k) for k in ('criterion', 'observation_end')):
            raise Conflict('a new review date or close_at cannot extend an existing test')
        if not live_window(condition, at):
            raise Conflict('replace expired conditions with current decision-relevant questions')
        parent_key = None
        if same_test and 'predecessor' in original:
            if (original['predecessor'] != condition.get('predecessor')
                    and prior_result(original['predecessor'])[0] != prior_result(condition['predecessor'])[0]):
                raise ValueError('the predecessor of an existing test cannot silently change')
            if not (active[cid].get('prior_check') or {}).get('pending'):
                condition.pop('predecessor', None)
        if 'predecessor' in condition:
            parent_key, predecessor_reviews[cid] = prior_result(condition['predecessor'], require_open=True)
            handled.add(parent_key)
        if same_test:
            origin, review = _condition_history(objects, previous, original, at=at, versions=versions)
            if parent_key is not None and parent_key[0] >= origin['version']:
                raise ValueError('a predecessor must precede formation of the actual test')
            source = {'target': binding(origin)}
            if review and review['known_ms'] == millis(at) and review['payload'].get('revision_required'):
                # A bundled review and the decision consuming it share a knowledge cutoff.
                source['review_at_adoption'] = binding(review)
            if review and review['object_id'] != _review_id(origin, cid):
                source['prior_review'] = binding(review)
            carried[cid] = source
            handled.add((origin['version'], cid))
        elif (millis(condition['review_at']) <= millis(at) or
              (condition.get('observation_end') and millis(condition['observation_end']) <= millis(at))):
            raise ValueError('a newly formed condition must use a prospective review time and observation cutoff')
    if handled.intersection(retired):
        raise ValueError('a continued condition cannot also be retired')
    derived = {'condition_sources': carried} if carried else {}
    if predecessor_reviews:
        derived['predecessor_reviews'] = predecessor_reviews
    if previous:
        open_refs = []
        continuing = {(check['review_ref']['object_id'], check['review_ref']['version'], check['review_ref']['digest'])
                      for check in existing
                      if check.get('review_ref') and check['pending']
                      and (monthly_risks is None or applies_to_monthly_risk(check, monthly_risks))
                      and (check['origin']['version'], check['id']) not in retired}
        for check in existing:
            key = check['origin']['version'], check['id']
            if monthly_risks is not None and not applies_to_monthly_risk(check, monthly_risks):
                continue
            # Each original clock has its own assessment. Only the identical follow-up,
            # explicitly shared in that same transaction, belongs to the lead assessment.
            follow = (check.get('review') or {}).get('shared_followup')
            if follow and (follow['object_id'], follow['version'], follow['digest']) in continuing:
                continue
            if check['pending'] and key not in handled and key not in retired:
                review = check.get('review_ref')
                open_refs.append({'target': check['target'], 'condition_id': check['id'],
                                  'observation_end': check['observation_end'], 'close_at': check['close_at'],
                                  'review_version': review['version'] if review else 0,
                                  **({'review_at_adoption': review} if review else {})})
        if open_refs:
            derived['open_prior_conditions'] = open_refs
    return derived


def _later_evidence(database, objects, evidence, *, original, cutoff, observation_end=None):
    for reference in evidence:
        if reference['type'] == 'OBSERVATION':
            sample = database.one('SELECT observed_ms,known_ms FROM observations WHERE observation_key=%s '
                                  'AND product=%s AND series=%s AND item_key=%s',
                                  tuple(reference[k] for k in ('observation_key', 'product', 'series', 'item_key')))
        elif reference['type'] == 'ENTITY' and reference['kind'] == 'PRICE_EVENT':
            sample = objects.get(reference['kind'], reference['object_id'], version=reference['version'])
        elif reference['type'] == 'BLOB':
            tagged = database.metadata('trading.public.' + reference['digest'].removeprefix('sha256:'))
            if tagged and 'sample' in reference:
                from .trading_theses import packet_sample
                _, _, sample = packet_sample(database, reference, tagged)
            elif tagged and tagged['provider'] == 'PUBLIC_SOURCE_RETRIEVAL' and tagged.get('clock') != 'RETRIEVAL_ONLY':
                sample = {'observed_ms': millis(tagged['observed_at']), 'known_ms': millis(tagged['known_at'])}
            else:
                continue  # The newest packet clock cannot date its constituent observations.
        else:
            continue  # An undated blob or a prior judgement is supporting material only.
        if (sample and original < sample['observed_ms'] <= sample['known_ms'] <= cutoff
                and (observation_end is None or sample['observed_ms'] <= millis(observation_end))):
            return True
    return False


def monthly_public_checks(db, plan, checks, inputs, run, independent):
    """Match a due amount reminder to its own public observation, never to another price test."""
    if not plan or not independent or plan.get('source_ref') == run['ref']:
        return
    payload = plan['payload']
    result = payload['result']
    source = (result.get('case_basis') or {}).get('source')
    if (payload['policy']['kind'] != 'MONTHLY' or result.get('decision') != 'CONTINUE'
            or not result.get('risk_acceptance') or result.get('account_constraint')
            or not source or source not in payload.get('market_inputs', {})):
        return
    previous = payload['market_inputs'][source]
    current = inputs.get(source, {})
    state = (previous.get('holding_case') or {}).get('state')
    if (state not in ('OPEN_RISK', 'IMPAIRED') or (current.get('holding_case') or {}).get('state') != state
            or current.get('assets') != previous.get('assets')):
        return
    verified = {r['object_id']: r for r in independent}
    objects, versions = Entities(db), {}
    known = millis(run['known_at'])
    for check in checks:
        last = check.get('review')
        if (check.get('from_prior_version') or check.get('review_of') != source or check.get('also_due')
                or not check.get('market_condition')
                or (last and (last['outcome'] != 'PARTIAL' or last['impact'] != 'KEEP'
                              or last.get('benchmark_comparison') or last.get('shared_followup')))
                or not _reminder_key(objects, plan, check, versions)):
            continue
        cid = check['market_condition']
        before = previous['conditions'][cid]
        after = current.get('conditions', {}).get(cid, {})
        ref = after.get('review_ref')
        next_at = after.get('next_review_at')
        if (not ref or verified.get(ref['object_id']) != ref or not after.get('pending')
                or after.get('outcome') != 'PARTIAL' or after.get('observation_closed')
                or not next_at or not known < millis(next_at) < millis(check['close_at'])
                or after['origin'] != before['origin'] or after['criterion'] != before['criterion']
                or not before.get('next_review_at')
                or millis(check['next_review_at']) != millis(before['next_review_at'])):
            continue
        observation = objects.get('REVIEW', ref['object_id'], version=ref['version'])
        if (not observation or binding(observation) != ref or observation['scope'] != 'PUBLIC'
                or observation['source_ref'] != run['ref']
                or not millis(check['next_review_at']) <= observation['known_ms'] <= known):
            continue
        finding = observation['payload']
        if (finding['condition_id'] != cid or finding['subject'] != after['origin']
                or (finding.get('revision_reviewed_ms') or 0) > plan['known_ms']
                or finding['outcome'] != 'PARTIAL' or finding['impact'] != 'KEEP'
                or finding['next_review_at'] != next_at):
            continue
        # Do not defer a private deadline on the strength of an already used observation.
        since = max(plan['known_ms'], plan['recorded_ms'], check.get('review_known_ms') or 0)
        if _later_evidence(db, objects, observation['dependencies'], original=since, cutoff=observation['known_ms']):
            yield check, observation


def apply_monthly_checks(db, prior, adopted, run, independent):
    """Record the effect of an actual same-period decision on each independently verified reminder."""
    proposal = adopted['payload']
    result = proposal['result']
    link = db.one('SELECT previous_version FROM revision_index WHERE entity_key=%s AND version=%s',
                  (entity_key(adopted['kind'], adopted['object_id']), adopted['version']))
    if (adopted['object_id'] != prior['object_id'] or not link or link['previous_version'] != prior['version']
            or adopted['source_ref'] != run['ref'] or adopted['known_ms'] != millis(run['known_at'])
            or _plan_period(prior['payload']) != _plan_period(proposal)
            or not result.get('case_basis') or not result.get('risk_acceptance') or result.get('account_constraint')):
        return []
    conditions = {c['id']: c for c in result['conditions']}
    checks = decision_state(db, prior, at=run['known_at'])['conditions']
    objects, applied = Entities(db), []
    for check, observation in monthly_public_checks(db, prior, checks, proposal['market_inputs'], run, independent):
        cid = check['id']
        origin = check['origin']
        if (cid not in conditions or proposal.get('condition_sources', {}).get(cid, {}).get('target') != origin
                or result['case_basis']['source'] != check['review_of']
                or _monthly_reminder(proposal, conditions[cid]) != _monthly_reminder(prior['payload'], check)):
            continue
        oid = _review_id(origin, cid)
        last = check.get('review_ref')
        if last and last['object_id'] != oid:
            continue
        finding = observation['payload']
        acceptance = result['risk_acceptance']
        reason = (f"{finding['explanation']}\n{result['planned_date']} 本组维持 "
                  f"{result['amount']} {proposal['policy']['currency']}。"
                  f"{acceptance['reason']} {acceptance['switch_when']}")
        payload = {'subject': origin, 'condition_id': cid, 'outcome': 'PARTIAL', 'impact': 'KEEP',
                   'revision_required': False, 'revision_reviewed_ms': None, 'explanation': reason,
                   'next_review_at': finding['next_review_at'], 'public_review': binding(observation),
                   'monthly_decision': binding(adopted)}
        refs = [{'type': 'BLOB', 'digest': origin['digest'], 'relation': 'ORIGINAL_JUDGEMENT'},
                {'type': 'BLOB', 'digest': observation['digest'], 'relation': 'PUBLIC_CONDITION_REVIEW'},
                {'type': 'BLOB', 'digest': adopted['digest'], 'relation': 'MONTHLY_DECISION'}]
        saved = _save(objects, kind='REVIEW', object_id=oid, scope=prior['scope'], payload=payload,
                      evidence=refs, run=run, expected_version=last['version'] if last else 0, reason=reason)
        applied.append(binding(saved))
    return applied


def _realized_comparison(record, observed, known):
    policy, result = record['payload']['policy'], record['payload']['result']
    if policy.get('kind') != 'MONTHLY' or result.get('amount') is None or 'planned_date' not in result:
        raise ValueError('compare a priced recommendation with its scheduled monthly benchmark')
    start, end = utc(observed['start_at']), utc(observed['end_at'])
    if (millis(start) < record['known_ms'] or not millis(start) < millis(end) <= known
            or start.astimezone(ZoneInfo(policy['calendar'])).date().isoformat() < result['planned_date']):
        raise ValueError('use comparable prices after the recommendation and scheduled date, within the known window')
    from .trading_comparison import monthly_outcomes, monthly_paths
    paths = (result.get('comparison_at_price') or {}).get('paths')
    if not paths:
        paths = monthly_paths(policy['weights'], policy['budget'], result)
    selected = _amount_text(Decimal(result['amount']))
    measured = monthly_outcomes(paths, selected, observed)
    baseline = _amount_text(Decimal(policy['budget']))
    excess = measured['selected_minus'][baseline]['net'] if selected != baseline else '0'
    return {**measured, 'kind': 'MONTHLY', 'target': binding(record), 'planned_date': result['planned_date'],
            'start_at': observed['start_at'], 'end_at': observed['end_at'], 'hypothetical': True,
            'currency': policy['currency'], 'hypothetical_excess': excess,
            'basis': _text(observed.get('basis'), 'source and timing of the public total returns')}


def _review_change(database, record, change, at):
    """Resolve the economic claim that the new evidence would actually change."""
    if not isinstance(change, dict) or set(change) != {'source', 'after'}:
        raise ValueError('REVISE needs judgement_change {source,after} identifying the investment conclusion '
                         'that changed. Record corroboration, new figures and open conditions with KEEP.')
    result = record['payload']['result']
    if record['kind'] == 'PLAN':
        claims = {k: result[k] for k in ('reason', 'risk', 'opportunity_cost') if k in result}
        for group, row in result.get('topup', {}).get('groups', {}).items():
            if row.get('reason'):
                claims['basket/' + group] = row['reason']
        require_economic_reason(change, measured=bool(record['payload'].get('account_basis')))
    else:
        claims = {k: result[k] for k in ('conclusion', 'primary', 'value', 'crosscheck', 'invalidation') if k in result}
        if 'findings' in result:
            claims.update({'assessment/' + name: finding_text(item) for name, item in result['findings']['markets'].items()})
        claims.update({'alternative/' + str(i): value for i, value in enumerate(result['alternatives'])})
        if result.get('cross_market'):
            for path in ('primary', *('alternative/' + str(i) for i in range(len(result['alternatives'])))):
                claims[path] = investment_text(result, path, include_premise=True)
        for name, terms in product_valuations(result).items():
            claims['valuation/' + name] = terms['assessment']
            if terms.get('price_implication'):
                claims['valuation/' + name + '/price_implication'] = terms['price_implication']
        if isinstance(change.get('source'), str) and change['source'].startswith('thesis/'):
            from . import trading_theses
            claims.update(trading_theses.field_sources(database, record, at))
    name = _text(change.get('source'), 'original economic claim')
    after = _text(change.get('after'), 'changed investment implication of the observed fact')
    before = claims.get(name)
    if not before or before.strip() == after:
        raise ValueError('identify a different economic judgement about price, the holding period or allocation '
                         'from this target; record an unchanged judgement with KEEP')
    return {'target': binding(record), 'source': name, 'before': before, 'after': after}


def _also_due(objects, current, selected, condition, others, run, evidence):
    """Validate every recipient of an explicitly shared finding against its own original test."""
    cid = condition['id']
    if (not current or current['kind'] != 'PLAN' or current['payload']['policy']['kind'] != 'MONTHLY'
            or not isinstance(others, list) or not others):
        raise ValueError('also_due needs the other exact versions of a monthly risk check')
    live = {(r['target']['version'], r['condition_id']) for r in current['payload'].get('open_prior_conditions', ())}
    live.update((current['version'], c['id']) for c in current['payload']['result']['conditions'])
    versions, originals = {}, []
    primary = None
    after = 0
    for target in (binding(selected), *others):
        if (not isinstance(target, dict) or type(target.get('version')) is not int
                or (target['version'], cid) not in live):
            raise Conflict('review only the pending monthly reminders listed on this decision')
        live.remove((target['version'], cid))
        record, test = _linked_condition(objects, {'target': target, 'condition_id': cid},
                                         owner=current, max_version=current['version'], versions=versions)
        if not live_window(test, None):
            raise Conflict('the shared observation is closed to further review')
        check = _condition_check(objects, record, test, at=run['known_at'], versions=versions)
        key = _reminder_key(objects, current, check, versions)
        if not key or (primary is not None and (key != primary or
                check['origin']['version'] >= originals[0]['version'] or record['version'] == current['version'])):
            raise Conflict('review changed questions, deadlines, revisions or scopes separately')
        primary = key
        original = _condition_version(objects, current, check['origin']['version'], versions, target=check['origin'])
        originals.append(original)
        after = max(after, original['known_ms'], original['recorded_ms'], check.get('review_known_ms') or 0)
    if (len({r['version'] for r in originals}) != len(originals)
            or not _later_evidence(objects.db, objects, evidence, original=after,
                                   cutoff=millis(run['known_at']), observation_end=None)):
        raise Conflict('each distinct reminder requires a common subsequent observation')
    return originals[1:]


def review_target(objects, target, outcome, comparison):
    from . import trading_portfolio
    if isinstance(target, dict) and target.get('object_id') == trading_portfolio.OBJECT_ID:
        if outcome != 'MEASURED' or not isinstance(comparison, dict) or comparison.get('kind') != 'SPOT':
            raise ValueError('a portfolio target can only measure the original spot assessment')
        return trading_portfolio.bound(objects, target)
    return _bound_record(objects, target)


def record_review(database, *, target, condition_id, outcome, explanation, evidence, run,
                  impact='KEEP', next_review_at=None, benchmark_comparison=None, judgement_change=None, also_due=None):
    selected = review_target(Entities(database), target, outcome, benchmark_comparison)
    return _review_bound(database, selected, None, target=target, condition_id=condition_id, outcome=outcome,
                         explanation=explanation, evidence=evidence, run=run, impact=impact, next_review_at=next_review_at,
                         benchmark_comparison=benchmark_comparison, judgement_change=judgement_change, also_due=also_due)


def _live_review(objects, selected, current, condition, *, at, run_ref=None):
    """Resolve an operational check from its current owner, independently of quote and return clocks."""
    from . import trading, trading_policy
    if not live_window(condition, at) or not live_window(condition, None):
        raise Conflict('the observation is closed to further review')
    if current is None:
        current = objects.get(selected['kind'], selected['object_id'])
    if (not current or not current['active'] or current['scope'] != selected['scope']
            or current['known_ms'] > millis(at) or selected['known_ms'] > millis(at)):
        raise Conflict('read the current assessment before reviewing its conditions')
    head = current['payload']
    latest = binding(current) == binding(selected)
    if current['kind'] == 'PLAN':
        policies = trading.policies(objects.db, None)
        if (not trading_policy.matches_current(current, policies)
                or assessment_gap(head) not in (None, 'reassess_policy_reason')
                or not latest and _plan_period(head) != _plan_period(selected['payload'])):
            raise Conflict('the original plan no longer supplies reviews under the current mandate')
        policy = policies[0][head['subject']]
        if policy['kind'] == 'MONTHLY':
            day = contribution_schedule(policy, at, current, run_ref=run_ref)['planned_date']
            if head['result'].get('planned_date') != day:
                raise Conflict('this contribution period no longer supplies reviews')
    elif any(p.get('market_method') != MARKET_METHOD for p in (head, selected['payload'])):
        raise Conflict('the original market method no longer supplies reviews')
    if latest:
        return current, _condition_detail(objects, current, condition, at=at, versions={})
    # An old id or time window alone never creates a task. Follow the same
    # original, displaced and predecessor bindings used by the work queue.
    checks = _owned_checks(decision_state(objects.db, current, at=at)['conditions'])
    check = _owned_check(checks, binding(selected), condition['id'])
    if not check['pending']:
        raise Conflict('no open condition on the current decision points to this version')
    return current, check


def _review_bound(database, selected, current, /, *, target, condition_id, outcome, explanation, evidence, run,
                  impact='KEEP', next_review_at=None, benchmark_comparison=None, judgement_change=None, also_due=None):
    """Apply the same evidence and revision rules to a single check and each public check bundled with adoption."""
    from . import trading_outcomes, trading_portfolio
    objects = Entities(database)
    if selected['object_id'] == trading_portfolio.OBJECT_ID:
        # A measurement is separate from the member's next economic review. Never borrow its deadline.
        condition = trading_outcomes.spot_condition(objects, selected, condition_id)
    else:
        condition = next((item for item in selected['payload']['result']['conditions'] if item['id'] == condition_id), None)
    if also_due is not None and (impact != 'KEEP' or outcome in ('UNKNOWN', 'MEASURED') or benchmark_comparison is not None
                                 or (outcome == 'PARTIAL' and next_review_at is None)):
        raise ValueError('share only an evidenced monthly review, with a common next check for an open issue')
    if outcome == 'MEASURED':
        # A return observation is not evidence that a business condition resolved. In particular,
        # its horizon can be much longer than the next scheduled check on that condition.
        if (not condition or selected['scope'] != 'PERSONAL' or selected['kind'] != 'PLAN'
                or impact != 'KEEP' or judgement_change is not None or next_review_at is not None
                or not isinstance(benchmark_comparison, dict)):
            raise ValueError('measure only a personal plan, separately from its condition and any revision')
        from . import trading_comparison
        known = _time(run.get('known_at'), 'measurement cutoff')
        window = trading_outcomes.require_window(selected, condition_id, benchmark_comparison, known)
        if millis(benchmark_comparison['end_at']) != window['due_ms']:
            raise Conflict('use the original economic horizon')
        refs = _evidence(evidence, required=True)
        comparison = trading_comparison.review(objects, selected, condition, benchmark_comparison, known,
                                               evidence=refs)
        key = identity(selected['digest'], condition_id, comparison['kind'], comparison['clock'],
                       comparison.get('report_id', ''), comparison.get('basket', ''), comparison.get('pct', ''),
                       comparison.get('asset', ''), comparison['end_at'])
        object_id = REVIEW_PREFIX + 'measurement/' + key
        previous = objects.get('REVIEW', object_id)
        payload = {'subject': target, 'condition_id': condition_id, 'outcome': outcome,
                   'benchmark_comparison': comparison, 'explanation': _text(explanation, 'measurement explanation')}
        return _save(objects, kind='REVIEW', object_id=object_id, scope='PERSONAL', payload=payload,
                     evidence=_benchmark_refs(selected, comparison, refs), run=run, reason=payload['explanation'],
                     expected_version=previous['version'] if previous else 0)
    if condition is None:
        raise ValueError('review.target and condition_id must identify the same original condition')
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        raise ValueError('review.outcome must be one of ' + ', '.join(CONDITION_OUTCOMES)
                         + '. Check the original threshold, supporting evidence and remaining uncertainty. '
                         'MEASURED records the separate personal benchmark only.')
    if impact not in ('KEEP', 'REVISE'):
        raise ValueError('review.impact must be KEEP or REVISE')
    if outcome == 'UNKNOWN' and impact != 'KEEP':
        raise ValueError('missing evidence cannot revise the original judgement by itself')
    if judgement_change is not None and impact != 'REVISE':
        raise ValueError('record a change of economic judgement with REVISE')
    known = _time(run.get('known_at'), 'review knowledge cutoff')
    current, check = _live_review(objects, selected, current, condition, at=run['known_at'], run_ref=run.get('ref'))
    if not check['pending']:
        raise Conflict('this condition has already been settled')
    change = None
    if impact == 'REVISE':
        change = _review_change(database, selected, judgement_change, run['known_at'])
    if next_review_at is not None and millis(next_review_at) >= millis(condition['close_at']):
        raise ValueError('next_review_at must be before the original close_at')
    original = selected if check['origin'] == binding(selected) else _bound_record(objects, check['origin'])
    formed = max(original['known_ms'], original['recorded_ms'])
    if selected['known_ms'] > known or known <= formed:
        raise ValueError('a review must occur after the original judgement was formed')
    references = _evidence(evidence, required=outcome != 'UNKNOWN')
    if outcome != 'UNKNOWN' and not _later_evidence(
            database, objects, references, original=formed, cutoff=known, observation_end=condition.get('observation_end')):
        raise ValueError('a factual outcome requires actual later observations within the original condition window')
    if next_review_at is not None:
        if outcome not in {'PARTIAL', 'NOT_TRIGGERED', 'UNKNOWN'} or _time(next_review_at, 'next review') <= known:
            raise ValueError('only open review outcomes can have a later recheck')
    object_id = _review_id(original, condition_id)
    previous = objects.get('REVIEW', object_id)
    if previous and previous['known_ms'] > known:
        raise Conflict('a later review already exists for this observation')
    last = check['review']
    prior_revision = (last.get('revision_reviewed_ms', check['review_known_ms'])
                      if last and last['revision_required'] else None)
    revision_reviewed = known if impact == 'REVISE' else prior_revision
    meaning = {'subject': binding(original), 'condition_id': condition_id, 'outcome': outcome, 'impact': impact,
               'revision_required': revision_reviewed is not None, 'revision_reviewed_ms': revision_reviewed,
               'explanation': _text(explanation, 'review explanation'), 'next_review_at': next_review_at}
    if original['kind'] == 'PLAN' and original['payload'].get('subject') == POSITION_SUBJECT:
        from .trading_hedge import review_trades, trade_disagreement, trade_summary
        levels = review_trades(database, original, condition, references, known)
        if levels:
            if trade_disagreement(levels, meaning['explanation']):
                raise Conflict('原窗口实测与成交触线判断冲突，复评尚未登记。' + trade_summary(levels)
                               + ' 按原证据重比保护，明确盘口及其他条件的影响。')
            meaning['perp_levels'] = levels
    if benchmark_comparison is not None:
        if outcome == 'UNKNOWN' or not references:
            raise ValueError('a hypothetical benchmark comparison needs subsequent public evidence')
        if not isinstance(benchmark_comparison, dict) or not benchmark_comparison.get('end_at'):
            raise ValueError('give the comparison end time')
        from . import trading_comparison
        meaning['benchmark_comparison'] = trading_comparison.review(
            objects, selected, condition, benchmark_comparison, known, evidence=references)
        references = _benchmark_refs(selected, meaning['benchmark_comparison'], references)
    if impact == 'REVISE':
        if change:
            meaning['judgement_change'] = change
    elif last and last.get('impact') == 'REVISE':
        meaning['revision_review_version'] = check['review_ref']['version']
    elif last and 'revision_review_version' in last:
        meaning['revision_review_version'] = last['revision_review_version']
    related = (_also_due(objects, current, selected, condition, also_due, run, references)
               if also_due is not None else [])

    def save(origin, old, payload):
        refs = [{'type': 'BLOB', 'digest': origin['digest'], 'relation': 'ORIGINAL_JUDGEMENT'}, *references]
        if payload.get('shared_followup'):
            refs.append({'type': 'BLOB', 'digest': payload['shared_followup']['digest'], 'relation': 'MONTHLY_FOLLOWUP'})
        return _save(objects, kind='REVIEW', object_id=_review_id(origin, condition_id), scope=origin['scope'],
                     payload=payload, evidence=refs,
                     run=run, expected_version=old['version'] if old else 0, reason=payload['explanation'])

    primary = save(original, previous, meaning)
    checked = []
    for other in related:
        earlier = objects.get('REVIEW', _review_id(other, condition_id))
        linked = {**meaning, 'subject': binding(other)}
        if next_review_at:
            linked['shared_followup'] = binding(primary)
        checked.append(binding(save(other, earlier, linked)))
    return {**primary, 'also_reviewed': checked} if checked else primary


def _benchmark_refs(record, comparison, references):
    refs = [*references, {'type': 'BLOB', 'digest': record['digest'], 'relation': 'BENCHMARK_TARGET'}]
    if comparison.get('sample_digest'):
        refs.append({'type': 'BLOB', 'digest': comparison['sample_digest'], 'relation': 'BENCHMARK_SAMPLE'})
    return refs


def _condition_check(objects, record, condition, *, at, versions):
    origin, review = _condition_history(objects, record, condition, at=at, versions=versions)
    last = review['payload'] if review else None
    deadline = last['next_review_at'] if last and last['next_review_at'] else condition['review_at']
    original_deadline = millis(condition['review_at']) if condition['review_at'] else None
    open_check = (last is None and 'original_review' not in condition
                  or last is not None and (last['outcome'] in {'PARTIAL', 'UNKNOWN'} or bool(last['next_review_at'])
                                           or (last['outcome'] == 'NOT_TRIGGERED' and
                                               (original_deadline is None or review['known_ms'] < original_deadline))))
    now = millis(at)
    if not live_window(condition, at):
        open_check = False
    if last and last['outcome'] in {'UNKNOWN', 'PARTIAL'} and not last.get('next_review_at'):
        open_check = False
    window = {'observation_closed': millis(condition['observation_end']) <= now} if condition.get('observation_end') else {}
    if (open_check and window.get('observation_closed') and origin['kind'] == 'PLAN'
            and origin['object_id'] == PERSONAL_PREFIX + POSITION_SUBJECT):
        from .trading_hedge import trade_window
        # A successor can carry an older condition. Use its original decision clock.
        if bounds := trade_window(origin, condition, now):
            window['perp_window'] = bounds
    return {**condition, **window, 'target': binding(record), 'origin': binding(origin), 'next_review_at': deadline, 'review': last,
            'pending': open_check, 'due': open_check and deadline is not None and millis(deadline) <= now,
            'prior_due_unchecked': original_deadline is not None and original_deadline <= now and review is None,
            'reviewed_ms': review['recorded_ms'] if review else None,
            'review_ref': binding(review) if review else None, 'review_known_ms': review['known_ms'] if review else None}


def _condition_detail(objects, record, condition, *, at, versions):
    check = _condition_check(objects, record, condition, at=at, versions=versions)
    if 'predecessor' in condition:
        prior, original = _linked_condition(objects, condition['predecessor'], owner=record,
                                             max_version=record['version'], strictly_earlier=True, versions=versions)
        if live_window(original, at):
            check['prior_check'] = _condition_check(objects, prior, original, at=at, versions=versions)
            check['prior_review_at_adoption'] = record['payload'].get('predecessor_reviews', {}).get(condition['id'])
    return check


def _revised_since(check, reviewed_version, record):
    last = check['review'] or {}
    if last.get('impact') == 'REVISE' and check.get('review_ref'):
        return check['review_ref']['version'] > reviewed_version
    if 'revision_review_version' in last:
        return last['revision_review_version'] > reviewed_version
    return bool(last.get('revision_required') and
                last.get('revision_reviewed_ms', check['review_known_ms']) >= record['known_ms'])


def condition_detail(database, *, target, condition_id, scope, at, run_ref=None):
    objects = Entities(database)
    record = _bound_record(objects, target)
    if record['scope'] != scope or record['known_ms'] > millis(at):
        raise ValueError('condition is outside the current phase and knowledge time')
    condition = next((c for c in record['payload']['result']['conditions'] if c['id'] == condition_id), None)
    if condition is None:
        raise ValueError('condition is not on the referenced decision')
    _, check = _live_review(objects, record, None, condition, at=at, run_ref=run_ref)
    return {'condition': check}


def decision_state(database, record, *, at, policy=None):
    """Return applicability and scoped due conditions under the requested clock."""
    if record is None:
        return {'status': 'NOT_FORMED', 'conditions': []}
    if record.get('active') is False:
        return {'status': 'INACTIVE', 'conditions': []}
    as_of = _time(at, 'applicability time')
    objects = Entities(database)
    payload = record['payload']
    result = payload['result']
    if record['known_ms'] > as_of:
        return {'status': 'NOT_YET_KNOWN', 'conditions': []}
    checks = []
    requires_revision = False
    versions = {}
    unbounded = 0
    for condition in result['conditions']:
        if not live_window(condition, at):
            if not condition.get('close_at') or not condition.get('observation_end'):
                unbounded += 1
            continue
        check = _condition_detail(objects, record, condition, at=at, versions=versions)
        last = check['review']
        if last and last['revision_required']:
            source = payload.get('condition_sources', {}).get(condition['id'], {})
            seen = source.get('review_at_adoption')
            if seen and seen['object_id'] == check['review_ref']['object_id']:
                requires_revision |= _revised_since(check, seen['version'], record)
            else:
                requires_revision |= last.get('revision_reviewed_ms', check['review_known_ms']) >= record['known_ms']
        if 'prior_check' in check:
            seen = check['prior_review_at_adoption'] or {}
            requires_revision |= _revised_since(check['prior_check'], seen.get('version', 0), record)
        checks.append(check)
    for ref in payload.get('open_prior_conditions', []):
        if not live_window(ref, at):
            continue
        prior, original = _linked_condition(objects, ref, owner=record, max_version=record['version'], strictly_earlier=True, versions=versions)
        check = _condition_check(objects, prior, original, at=at, versions=versions)
        changed = _revised_since(check, ref.get('review_version', 0), record)
        requires_revision |= changed
        if changed or check['pending']:
            checks.append({**check, 'from_prior_version': True})
    expired = millis(result['valid_until']) <= as_of
    applied_policy = payload.get('policy', {})
    policy_changed = policy is not None and applied_policy.get('basis') != policy.get('basis')
    if policy is not None and policy.get('kind') == 'POSITION':
        entry = policy.get('entry_reference')
        mode = PRICE_BASELINE_DIRECTIONAL if entry else CONTRACT_DIRECTIONAL
        policy_changed |= applied_policy.get('entry_reference') != entry or applied_policy.get('analysis_mode') != mode
        policy_changed |= applied_policy.get('position_confirmation') != policy.get('position_confirmation')
        if payload['subject'] == POSITION_SUBJECT and result.get('decision') not in {'UNRESOLVED', 'NO_POSITION'}:
            if applied_policy.get('review_focus') in {SHORT_REVIEW, 'CYCLE_TAIL_REDUCTION'}:
                requires_revision |= not result.get('unit_assessment', {}).get('cycle_basis')
            else:
                requires_revision |= 'direction_comparison' not in result
    if expired:
        status = 'EXPIRED'
    elif policy_changed or requires_revision or unbounded:
        status = 'NEEDS_REVIEW'
    elif result.get('decision') == 'UNRESOLVED':
        status = 'UNRESOLVED'
    else:
        status = 'CURRENT'
    if applied_policy.get('kind') == 'MONTHLY':
        _group_reminders(objects, record, checks, versions)
    state = {'status': status, 'conditions': checks}
    if unbounded:
        state['rebuild_conditions'] = {'unbounded': unbounded,
                                       'reason': 'replace with current tests and explicit observation_end and close_at'}
    if payload.get('market'):
        source = payload['market']
        market = objects.get('DECISION', source['object_id'], as_of=at)
        state['market_changed'] = bool(market and binding(market) != source)
    return state
