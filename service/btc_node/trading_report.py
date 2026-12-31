"""Compose the displayed investment report from the destination's confirmed edition."""
from __future__ import annotations

import re
from decimal import Decimal
from zoneinfo import ZoneInfo

from .codec import Conflict, utc
from .trading_policy import POSITION_SUBJECT


SECTIONS = {
    'market': ('核心判断与当前定价', ('BTC', 'SPX', 'NDX')),
    'outlook': ('中期展望与情景', ('primary', 'alternative')),
    'opportunities': ('投资机会与风险收益', ('comparison',)),
    'allocation': ('资产配置与持仓纪律', ()),
    'crosschecks': ('交叉验证与分歧', ('evidence',)),
    'risks': ('关键风险与失效条件', ('conditions',)),
}
TOKYO = ZoneInfo('Asia/Tokyo')
MARKET_LABELS = {'BTC': 'BTC', 'SPX': '标普 500（SPX）', 'NDX': '纳指 100（NDX）'}


def _display_time(value):
    return utc(value).astimezone(TOKYO).strftime('%Y-%m-%d %H:%M JST')


def expired_risks(document, at):
    moment = utc(at)
    return {note['event_ref'] for note in document['risk_updates']
            if note.get('valid_until') and utc(note['valid_until']) <= moment}


def replace_passage(prior, change):
    if isinstance(change, str) and change.strip():
        return change
    if not isinstance(change, dict) or set(change) != {'from', 'to'}:
        raise ValueError('supply new report text or one exact {from,to} passage replacement')
    old, new = change['from'], change['to']
    if not isinstance(old, str) or not old.strip() or not isinstance(new, str):
        raise ValueError('a passage edit needs the original text and its replacement')
    start = prior.find(old) if prior is not None else -1
    if start < 0 or prior.find(old, start + 1) >= 0:
        raise Conflict('the original passage must occur exactly once in the confirmed report item')
    result = prior.replace(old, new, 1)
    if not result.strip():
        raise ValueError('a report item cannot be emptied')
    return result


# Source references stay with the displayed copy, but they do not constitute a retained investment judgement.
_REFERENCES = re.compile(
    r'!?\[(?:\\.|[^\]\\\n])*\]\((?:\\.|[^()\\\n]|\([^()\n]*\))*\)'
    r'|!?\[[^\]\n]*\]\[[^\]\n]*\]|\[\^[^\]\n]+\]|^\s*\[[^\]\n]+\]:[^\n]*'
    r'|<a\b[^>]*>[^<]*</a>|</?[a-z][\w:-]*(?:\s+[^<>]*)?\s*/?>'
    r'|https?://[^\s<>\[\]()。，；！？、]+|&(?:#\d+|#x[\da-f]+|[a-z]+);', re.I | re.M)


def edit_item(prior, change, *, allow_full=False):
    """Apply independent edits against the same original. The author validates any whole-item exception."""
    if prior is None:
        if isinstance(change, str) and change.strip():
            return change
        raise ValueError('a missing report item needs its independently supported initial text')
    if isinstance(change, dict) and set(change) == {'replace_all', 'source', 'reason'}:
        if not allow_full or not isinstance(change['reason'], str) or not change['reason'].strip():
            raise Conflict('replace a whole report item only for a verified invalidation or substantive correction')
        text = change['replace_all']
        if not change['source'] or not isinstance(text, str) or not text.strip() or text == prior:
            raise ValueError('identify why the whole prior item is obsolete and its actual new text and source')
        return text
    if isinstance(change, dict) and set(change) == {'from', 'to'}:
        edits = [change]
    elif isinstance(change, dict) and set(change) == {'edits'} and isinstance(change['edits'], list):
        edits = change['edits']
    else:
        raise ValueError('edit an existing report item with exact {from,to} replacements against its original text')
    if not edits:
        raise ValueError('omit an unchanged item from the report edits')
    spans = []
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {'from', 'to'}:
            raise ValueError('each edit needs the exact from and to text')
        old, new = edit['from'], edit['to']
        if not isinstance(old, str) or not old.strip() or not isinstance(new, str) or new == old:
            raise ValueError('each edit needs a real change to a nonempty original passage')
        start = prior.find(old)
        if start < 0 or prior.find(old, start + 1) >= 0:
            raise Conflict('each original passage must occur exactly once before any edits')
        spans.append((start, start + len(old), new))
    # Mask the original offsets, so even keeping half of a URL cannot disguise a whole-item rewrite.
    judgement = _REFERENCES.sub(lambda match: ' ' * len(match[0]), prior)
    source_end, retained_judgement, parts = 0, [], []
    for start, end, replacement in sorted(spans):
        if start < source_end:
            raise Conflict('report edits overlap in the original text')
        untouched = prior[source_end:start]
        retained_judgement.append(judgement[source_end:start])
        parts.extend([untouched, replacement])
        source_end = end
    retained_judgement.append(judgement[source_end:])
    if not any(c.isalnum() for c in ''.join(retained_judgement)):
        raise Conflict('the edits consume the whole original judgement; verify a full replacement explicitly')
    result = ''.join(parts) + prior[source_end:]
    if not result.strip() or result == prior:
        raise ValueError('supply a material change to the cited passages')
    return result


_SENTENCE_END = re.compile(r"""(?:[。！？!?]+|\.(?=[”’」』）"'*_]*(?:\s|$)))[”’」』）"'*_]*|\n\s*\n""")


def _sentence_spans(source):
    # Keep offsets while preventing punctuation in a URL or its link label from making a boundary.
    prose = _REFERENCES.sub(lambda match: 'x' * len(match[0]), source)
    cuts = [0, *(m.end() for m in _SENTENCE_END.finditer(prose)), len(source)]
    for left, right in zip(cuts, cuts[1:]):
        unit = source[left:right]
        if unit.strip():
            yield left + len(unit) - len(unit.lstrip()), left + len(unit.rstrip())


def sentences(source):
    """Return the original display units, excluding citation-only tails."""
    units = (source[start:end] for start, end in _sentence_spans(source))
    return [unit for unit in units if any(c.isalnum() for c in _REFERENCES.sub('', unit))]


def passage_span(source, quote):
    """Return the unique range only when both ends are sentence boundaries."""
    if not isinstance(quote, str) or not quote.strip():
        return None
    spans = list(_sentence_spans(source))
    ends = {end for _, end in spans}
    matches = [(start, start + len(quote)) for start, _ in spans
               if source.startswith(quote, start) and start + len(quote) in ends]
    return matches[0] if len(matches) == 1 else None


def exact_passage(source, quote):
    return passage_span(source, quote) is not None


def fully_allocated_budget(terms):
    balances = terms.get('cash')
    return bool(balances and all(isinstance(row, dict) and row and
                all(value is not None and Decimal(value) == 0 for value in row.values()) for row in balances.values())
                and not any(term.get('unavailable') for term in terms.values()))


def _retained_range(allocation, month, unit):
    """Bounds on this period's unused budget, never the account's free cash."""
    from .trading_accounts import STABLECOINS, STABLE_POOL
    used = remaining = open_budget = Decimal(0)
    for row in allocation.values():
        if row.get('kind') != 'MONTHLY' or row.get('month') != month or row.get('unavailable'):
            continue
        currency = row.get('currency')
        if (STABLE_POOL if currency in STABLECOINS else currency) != unit:
            continue
        if row.get('budget') is None:
            return None
        budget = Decimal(row['budget'])
        if not budget.is_finite() or budget < 0:
            return None
        if row.get('amount') is None:
            if row.get('decision') != 'UNRESOLVED':
                return None
            open_budget += budget
        else:
            amount = Decimal(row['amount'])
            if not amount.is_finite() or not 0 <= amount <= budget:
                return None
            used += amount
            remaining += budget - amount
    if open_budget:
        return used, remaining, remaining + open_budget


def cash_summary(balances, *, allocation=None, legacy=False):
    def display(unit, amount, month=None):
        if amount is not None:
            return amount + ' ' + unit
        limits = _retained_range(allocation, month, unit) if allocation and month and not legacy else None
        if not limits:
            return unit + ' 待核定'
        used, low, high = limits
        known = f'，已定投入 {used:f} {unit}' if used else ''
        return f'{low:f} 至 {high:f} {unit}（未定组按预算上下限测算{known}）'
    if any(isinstance(v, dict) for v in balances.values()):
        label = ' 规划留存 ' if legacy else ' 按计划投入后，月度预算预计留存 '
        return '。'.join(month + label + '、'.join(display(u, n, month) for u, n in values.items())
                        for month, values in balances.items()) + '。'
    return '、'.join(display(unit, amount) for unit, amount in balances.items())


def account_statement_text(statement, pool):
    def money(value):
        if value is None:
            return '待核'
        n = Decimal(value)
        if 0 < abs(n) < Decimal('.01'):
            return '负值，绝对值不足 0.01' if n < 0 else '不足 0.01'
        return f'{n:,.2f}'

    def when(value):
        return utc(value).astimezone(TOKYO).strftime('%m-%d %H:%M') if value else '时点待核'

    def quantity(value):
        if value is None:
            return '待核'
        n = Decimal(value)
        if n and abs(n) < Decimal('0.0000000001'):
            return format(n, '.3g')
        return format(n, '.10f').rstrip('0').rstrip('.') or '0'

    lines = []
    if pool:
        lines.append(f"USDC＋USDT 按 1:1 合计，账户余额 {money(pool['balance'])}（{when(pool.get('balance_as_of'))}），已核可调配 {money(pool['eligible'])}，"
                     f"余额外未结占用 {money(pool['outstanding'])}。")
        for unit, source in pool.get('sources', {}).items():
            if source.get('included') is not None:
                parts = [f"现货可用 {money(source['spot_free'])}"] if source.get('spot_free') is not None else []
                if source.get('spot_recheck'):
                    parts.append(f"同轮较早读到现货可用 {money(source['spot_recheck']['original_free'])}，已取较低值，待核资金变动")
                if source.get('funding_recheck'):
                    parts.append("钱包分项已变化，可用额和条件试算均已剔除未核清部分")
                if source.get('redeemable') is not None:
                    label = '活期可赎中计入' if source.get('unpaired_earn') or source.get('funding_recheck') else '活期可赎'
                    parts.append(f"{label} {money(source['redeemable'])}，按当日到账计，支付前核到账与报价")
                if source.get('earn_overlap_held'):
                    parts.append(f"活期中可能与在途或到期款重合的 {money(source['earn_overlap_held'])} 已留出")
                if Decimal(source.get('planning_extra') or '0'):
                    if source.get('unpaired_earn'):
                        parts.append(f"另有理财 {money(source['planning_extra'])} 需先核实与现货没有重叠，仅作条件测算")
                    elif source.get('gap') == 'RECONCILE_EARN_SHARES' and source.get('redeemable') is not None:
                        parts.append(f"可赎额与份额相差 {money(source['planning_extra'])}，仅作条件测算")
                    else:
                        parts.append(f"另有理财 {money(source['planning_extra'])} 待核可赎额度与到账时间")
                for wallet, value in source.get('transferable_wallets', {}).items():
                    parts.append(f"{wallet}可转 {money(value['quantity'])}")
                lines.append(f"{unit} 计入 {money(source['included'])}，" + '，'.join(parts) + '。')
            elif Decimal(source.get('planning_extra') or '0'):
                lines.append(f"{unit} 可用额待核，理财 {money(source['planning_extra'])} 仅作条件测算。")
    if not statement:
        return ' '.join(lines)
    items = statement['holdings']
    covered = sum(v.get('known_unrealized_usd') is not None for v in items.values())
    scope = '全账户持仓' if statement.get('status') == 'COMPLETE' else f'已核成本及报价部分（{covered}/{len(items)} 项有可计入份额）'
    lines.append(f"{scope}浮盈亏 {money(statement.get('known_unrealized_usd'))} 美元，已核已实现净损益 "
                 f"{money(statement.get('known_realized_usd'))} 美元。")
    previous = statement.get('last_reconciled_valuation')
    if previous:
        lines.append(f"供对照，上次账本按当时已核份额计算的浮盈亏为 {money(previous['known_unrealized_usd'])} 美元，"
                     f"最近估值 {when(previous.get('latest_mark_at'))}，当时已核已实现净损益 {money(previous.get('known_realized_usd'))} 美元。")
    fees = statement.get('fees')
    if fees:
        detail = '，另有费用待核' if fees['unpriced_or_missing'] else ''
        lines.append(f"已计入成本或结算的手续费 {money(fees['known_usd'])} 美元{detail}。")
        redemptions = fees.get('rwusd_redemptions')
        if redemptions:
            lines.append(f"其中 {redemptions['count']} 笔 RWUSD 赎回实扣 {redemptions['fee_usdc']} USDC，"
                         "按到账净额记入现金。")
    booked = statement.get('booked_cash_results', {})
    income = [row for name, row in booked.items() if name not in
              ('Realized Profit and Loss', 'Fee', 'Funding Fee', 'Insurance Fund Refund', 'Strategy Trading Fee Rebate')]
    if income:
        lines.append(f"已核利息、分红及其他收益净额 {money(sum(Decimal(r['known_usd']) for r in income))} 美元。")
        if any(r['unpriced'] for r in income):
            pending = [quantity(q) + ' ' + unit for r in income for unit, q in r.get('unpriced_original', {}).items()]
            lines.append('部分原币收益缺少当期美元报价，已核净额只含可折算的流水。' +
                         ('待折算收益含 ' + '、'.join(pending) + '。' if pending else ''))
        rwusd = booked.get('RWUSD - Distribution') or {}
        if 'RWUSD' in rwusd.get('original', {}) and not rwusd.get('unpriced'):
            lines.append(f"其中 RWUSD 派息 {quantity(rwusd['original']['RWUSD'])} 份，按派息时每份可赎 1 USDC "
                         f"及同期汇率折合 {money(rwusd['known_usd'])} 美元。")
    if 'flexible_reward_windows' in statement:
        windows = statement['flexible_reward_windows']
        if not windows:
            lines.append('活期理财另有直接累积在持仓内的实时收益，逐日原件待同步。')
        else:
            spans = '、'.join(when(start) + ' 至 ' + when(end) for start, end in windows)
            lines.append(f'活期奖励已核区间为 {spans}。实时收益按原币逐日计量，按当日收盘折价，阶梯奖励与现货到账逐笔对账。')
    if items:
        lines.append('持仓明细（金额为美元，时间为日本时间）。')
    for asset, row in sorted(items.items()):
        qty = row.get('quantity')
        known = row.get('priced_cost_quantity')
        price = row.get('price_usd')
        value = Decimal(qty) * Decimal(price) if qty is not None and price is not None else None
        cost = row.get('open_cost_usd') if known is not None and Decimal(known) > 0 else None
        line = (f"{asset} 数量 {quantity(qty)}（{when(row.get('quantity_as_of'))}），已核成本 {money(cost)}，"
                f"估值 {money(value)}（{when(row.get('mark_as_of'))}），已核浮盈亏 {money(row.get('known_unrealized_usd'))}")
        if qty is None:
            if row.get('last_verified_quantity') is not None:
                line += '，上次核实数量 ' + quantity(row['last_verified_quantity'])
            bot = row.get('last_verified_bot')
            if bot:
                line += '，机器人钱包最近核实 ' + quantity(bot['quantity']) + '（' + when(bot['as_of']) + '）'
            line += '，余额待对账'
        else:
            if known is not None and Decimal(known) < Decimal(qty):
                line += '，已折算成本的数量 ' + quantity(known)
            balance = row.get('balance_reconciliation') or {}
            if balance.get('status') == 'UNRECONCILED':
                line += ('，两次余额间有 ' + quantity(balance['unexplained_quantity']) + ' ' + asset
                         + ' 尚未由期内流水解释，当前成本待核')
            elif row.get('unknown_quantity') is not None and Decimal(row['unknown_quantity']) > 0:
                line += '，原始成本待追溯 ' + quantity(row['unknown_quantity'])
            if known is not None and Decimal(known) < Decimal(row.get('known_quantity') or '0'):
                line += '，部分原币成本待折价'
        if row.get('missing_valuation_pair'):
            line += '，缺 ' + row['missing_valuation_pair'] + ' 报价'
        if row.get('missing_history'):
            names = {'spot_trades': '现货成交', 'bot_trades': '机器人成交', 'stock_orders': '证券成交', 'account_activity': '资金流水'}
            line += '，待补' + '、'.join(names.get(k,k) + '（已核至 ' + when(t) + '）'
                                        for k,t in row['missing_history'].items())
        prior = row.get('last_reconciled_basis')
        if prior:
            line += (f"，上次已核 {quantity(prior['priced_cost_quantity'])} 的成本为 {money(prior['open_cost_usd'])}"
                     f"（{when(prior.get('quantity_as_of'))}）")
        lines.append(line + '。')
    derivatives = statement.get('derivatives', {})
    for symbol, position in derivatives.get('positions', {}).items():
        lines.append(f"{symbol} 合约数量 {quantity(position.get('quantity'))}，开仓价 {position.get('entry_price') or '待核'}，"
                     f"标记价 {position.get('price') or '待核'}（{when(position.get('mark_as_of'))}），"
                     f"浮盈亏 {money(position.get('pnl_usd'))} 美元。")
    if derivatives and not derivatives['complete']:
        lines.append('合约持仓或其估值仍有缺项。')
    return '\n'.join(lines)


def check_allocation_amounts(item, text, terms, *, allocation=None):
    """Check the actual final copy against the amounts known for this allocation."""
    if terms.get('unavailable') or item == POSITION_SUBJECT:
        return
    if terms.get('kind') == 'TOPUP' and 'groups' in terms:
        from .trading_proportional import action_text
        if any(action_text(group) not in text for group in terms['groups'].values()):
            raise Conflict('show each adopted basket action')
        # A previously frozen edition retains its original, exact cash clause.
        required = terms['required_clauses'] if 'required_clauses' in terms else [terms.get('retained_text')]
        if not isinstance(required, list) or any(not isinstance(line, str) or not line.strip() or line not in text
                                                 for line in required):
            raise Conflict('preserve the adopted payment constraints and outstanding order exposure')
        if any(clause not in text for clause in terms.get('required_details', ())):
            raise Conflict('preserve the adopted entry, material risk limits and conditional action')
        return
    if item == 'cash':
        if any(isinstance(v, dict) for v in terms.values()):
            expected = cash_summary(terms, allocation=allocation)
            if expected not in text and (expected != cash_summary(terms) or cash_summary(terms, legacy=True) not in text):
                raise Conflict('show the separate planning balances for the respective months')
            return
        required = terms.items()
    else:
        keys = ('amount', 'budget', 'runner_up_amount') if terms.get('kind') == 'MONTHLY' and not terms.get('report_selected_amount') else ('amount',)
        required = [(terms.get('currency'), terms[key]) for key in keys if key in terms]
    if terms.get('kind') == 'TOPUP' and terms.get('decision') == 'BUY':
        required.extend(terms['remaining'].items())
        if not all(re.search(r'(?<![A-Za-z0-9])' + re.escape(asset) + r'(?![A-Za-z0-9])', text, re.IGNORECASE)
                   for asset in terms['weights']):
            raise Conflict('show the adopted whole basket for the top-up')
    prose = _REFERENCES.sub(' ', text)
    number = r'\d+(?:,\d{3})*(?:\.\d+)?'
    amounts = number + r'(?:\s*(?:、|，|/|／|和|与|或)\s*' + number + r')*'
    for currency, amount in required:
        if amount is None or not currency:
            continue
        pattern = r'(?<![\d.,−-])(' + amounts + r')\s*' + re.escape(currency) + r'(?![A-Za-z])'
        if not any(Decimal(value.replace(',', '')) == Decimal(str(amount))
                   for group in re.findall(pattern, prose, flags=re.IGNORECASE) for value in re.findall(number, group)):
            raise Conflict('show the adopted amount and its currency in the allocation item: ' + item)


def _report_item(document, path):
    if isinstance(path, str):
        section, _, item = path.partition('.')
        source = document['modules'].get(section, {}).get(item)
        if source is not None:
            return section, item, source
    raise ValueError('select an item from this complete report edition')


def lead_excerpts(presentation):
    lead = presentation.get('lead')
    return [lead, *presentation.get('additional_lead', [])] if lead is not None else []


def position_lead(document, line):
    # Do not turn a stop, price or conditional statement in the middle
    # of this item into an independent investment recommendation.
    path = 'allocation.' + POSITION_SUBJECT
    if (not line or document.get('limited') or not document.get('position_explanation')
            or path in document.get('pending_review', ())
            or document['modules']['allocation'].get(POSITION_SUBJECT) != line):
        return {}
    # A chosen prefix ends at a sentence boundary. Use the text itself
    # across Python and JS, not a byte or character offset.
    return {'position_lead_path': path}


def present(document, presentation):
    """Bind this edition's display to exact excerpts without modifying its complete authored copy."""
    if presentation is None:
        return document
    if not isinstance(presentation, dict) or presentation.keys() - {'lead', 'additional_lead'}:
        raise ValueError('write the final wording in its report item; presentation selects only the lead')
    additional = presentation.get('additional_lead', [])
    if not isinstance(additional, list) or len(additional) > 2:
        raise ValueError('select up to two additional lead excerpts')
    if additional and (document['limited'] or presentation.get('lead') is None):
        raise ValueError('additional excerpts require a regular report lead')
    lead_paths = set()
    for lead in lead_excerpts(presentation):
        if not isinstance(lead, dict) or set(lead) != {'path', 'quote'} or not isinstance(lead['path'], str):
            raise ValueError('select the lead by its report item and exact quote')
        path = lead['path']
        if path in lead_paths:
            raise ValueError('select one continuous lead excerpt per report item')
        lead_paths.add(path)
        if document['limited']:
            event = next((n for n in document['risk_updates'] if path == 'risk_updates.' + n['event_ref']), None)
            if not event or not event.get('valid_until') or utc(event['valid_until']) <= utc(document['assessed_at']):
                raise Conflict('the public risk lead must come from a verified current risk event')
            source = event['text']
        else:
            section, item, source = _report_item(document, path)
            if path in document['pending_review']:
                raise Conflict('this judgement must stay with its status in the original report item')
            if section == 'allocation' and item == POSITION_SUBJECT:
                explanation = document.get('position_explanation')
                if not explanation or not isinstance(lead['quote'], str) or not source.startswith(lead['quote']):
                    raise Conflict('lead with the bound position direction and its applicable premise. '
                                   '先省略 presentation 取 const v=await h.preview(w,args)，核 v.draft.position_line。'
                                   '可摘录时用 v.positionLead(末句原文或唯一结尾)，从首句起保留方向和前提')
        quote = lead['quote']
        if not isinstance(quote, str) or not any(c.isalnum() for c in _REFERENCES.sub('', quote)):
            raise ValueError('select a substantive lead from the adopted item')
        if not exact_passage(source, quote):
            raise Conflict('select unambiguous complete sentences from the adopted item')
    return {**document, 'presentation': presentation}


def display_edits(document):
    """Only intraday cuts omit content. Deduplication keeps the material in this edition."""
    presentation = document.get('presentation') or {}
    return {**presentation.get('shorten', {}), **presentation.get('deduplicated', {})}


def displayed_modules(document):
    """Text actually shown under each item, independent of the full decision copy and the lead."""
    shorten = display_edits(document)
    sections = document['modules']
    if shorten:
        sections = {name: {item: '\n\n'.join(shorten[name + '.' + item]) if name + '.' + item in shorten else text
                           for item, text in entries.items()} for name, entries in sections.items()}
    if document.get('omit_budget_balance') and 'allocation.cash' not in document['pending_review']:
        sections = {**sections, 'allocation': {**sections['allocation'], 'cash': ''}}
    return sections


def terminal_amount_action(condition, unit):
    # Only match a terminal action on this exact conditional
    # amount. A return threshold, fee or quote is still evidence.
    return re.search(
        r'(?:[，,]\s*|(?<=时)|(?<=后))(?P<verb>(?:本期)?(?:提高至|降本期为|恢复至?|改为?|降至|上调至|下调至)'
        r'|(?:则|才|再)?(?:重比|重新比较|改比|比较)(?:足额)?)\s*'
        r'(?P<value>\d+(?:,\d{3})*(?:\.\d+)?)\s*' + re.escape(unit) + '$', condition)


def monthly_scope_issues(document, members):
    """Only challenge a partial-scope label on a verified displayed pair."""
    from .trading_decisions import _monthly_rationale, legacy_monthly_pair
    lines = displayed_modules(document)['allocation']
    issues = {}
    for member in members:
        name, choice = member.get('subject'), member.get('result') or {}
        line = lines.get(name, '')
        comp = choice.get('comparison_at_price') or {}
        study = comp.get('reference_scenarios') or {}
        paths = comp.get('paths') or {}
        runner = choice.get('runner_up_amount')
        assets = (paths.get(choice.get('amount')) or {}).get('assets') or {}
        if (not assets or not runner or not choice.get('reason') or choice['reason'] not in line
                or '只比较可估值部分。' not in choice['reason'] or not isinstance(study.get('unpriced'), list)):
            continue
        tests = {case.get('report_as'): case for case in comp.get('cases', ()) if case.get('report_as')}
        policy = member.get('policy') or {}
        if tests.keys() != {'BASE', 'STRESS'} or policy.get('kind') != 'MONTHLY' or not policy.get('currency'):
            continue
        deltas = [(row.get('selected_minus', {}).get(runner) or {}).get('assets_vs_cash', {})
                  for row in tests.values()]
        if any(row.keys() != assets.keys() for row in deltas):
            continue
        old = legacy_monthly_pair(choice, tests, _monthly_rationale(policy, choice, ''))
        if not old or old not in choice['reason']:
            continue
        missing = set(study['unpriced'])
        group = '／'.join(sorted(assets))
        if not missing and study.get('covered_weight_pct') == '100':
            issues[name] = f'上一份将 {group} 组的定投测算写成只覆盖部分资产。参考估值和两种情景均计入了全组。'
        elif included := sorted(k for k in missing & assets.keys() if any(Decimal(row[k]) for row in deltas)):
            counted = '、'.join(included)
            source = ('历史涨跌' if all((row.get('price_window') or {}).get('basis') == 'MATCHED_CHANGES_UNCHANGED_FX'
                                     for row in tests.values()) else '情景回报')
            issues[name] = (f'上一份将 {group} 组的定投差额写成只计入有估值的资产。'
                            f'差额已计入 {counted} 的{source}，缺少的是独立终值估计。')
    return issues


def allocation_repetitions(document, *, members=()):
    """Inspect only visible allocation lines. Do not compare different groups or the lead."""
    from .trading_decisions import monthly_explanation
    from .trading_proportional import _basket_explanation, action_text
    from .trading_quality import risk_text
    choices = {m['subject']: m['result'] for m in members if m.get('subject') and m.get('result')}
    allocation = displayed_modules(document)['allocation']
    issues = []
    for item, term in document.get('allocation_terms', {}).items():
        text = allocation.get(item, '')
        choice = choices.get(item) or {}
        if term.get('kind') == 'MONTHLY' and (unit := term.get('currency')):
            if (choice.get('reason') and choice['reason'] in text
                    and monthly_explanation(choice) != choice['reason']):
                issues.append(f'allocation.{item} 同期投入与留现的同笔费前差额正反各列一次')
            for match in re.finditer(r'[，,]\s*改为\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*'
                                     + re.escape(unit) + r'(?=[。！？\n]|$)', text):
                action = terminal_amount_action(text[:match.start()].rstrip(), unit)
                if action and Decimal(action['value'].replace(',', '')) == Decimal(match[1].replace(',', '')):
                    issues.append(f'allocation.{item} 同一条件重复改到同一金额')
                    break
        if term.get('kind') != 'TOPUP':
            continue
        markers = []
        for group, row in term['groups'].items():
            head = action_text(row) + '。'
            if text.count(head) == 1:
                markers.append((text.index(head), group))
        if len(markers) != len(term['groups']):
            continue
        markers.sort()
        for (start, group), (end, _) in zip(markers, markers[1:] + [(len(text), None)]):
            passage = text[start:end]
            row = ((choice.get('topup') or {}).get('groups') or {}).get(group) or {}
            risk = (row.get('recovery') or {}).get('risk_tradeoff')
            if risk and risk_text(risk) in passage:
                reason = _basket_explanation(row)
                if reason in passage and risk_text(risk, explanation=reason).startswith(reason + ' '):
                    issues.append(f'allocation.{item}.{group} 已在本组理由说明的同档测算重复出现')
            units = [line.strip() for line in sentences(passage)]
            if any(units[i:i+n] == units[i+n:i+2*n]
                   for i in range(len(units)) for n in range(1, (len(units)-i)//2 + 1)):
                issues.append(f'allocation.{item}.{group} 同一补仓理由连续出现')
    return issues


def _item_label(name, item):
    if name == 'market':
        return '**' + MARKET_LABELS[item] + '**　'
    if name == 'outlook':
        return '**主情景**　' if item == 'primary' else '**竞争情景**　'
    return ''


RESPONSE_LEADS = {True: '当前风险需要应对。', False: '当前无需为风险另作调整。', None: '是否需要应对风险仍待核。'}


def response_text(choice):
    """Use the author's portfolio judgement. An unchanged holding can imply any of the three."""
    return RESPONSE_LEADS[choice['response_needed']] + choice['risk'].strip()


def _lead_reason(choice, document):
    # A standalone two-period total may be repeated by the dated payment
    # clause. Keep the adopted choice and all consequential language intact.
    reason = choice['reason']
    if not document or document.get('limited'):
        return reason
    terms = document.get('allocation_terms') or {}
    allocation = (document.get('modules') or {}).get('allocation') or {}
    day = r'\d{4}-\d\d-\d\d'
    amount = r'([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(\.[0-9]+)?\s*(USD[CT])'

    def amounts(text):
        # Both lists must be complete and unambiguous. No approximate
        # figures, totals converted into one currency or extra conditions.
        values = {}
        for part in re.split(r'\s*[、及和]\s*', text):
            item = re.fullmatch(amount, part)
            if not item or item[3] in values:
                return None
            values[item[3]] = Decimal(item[1].replace(',', '') + (item[2] or ''))
        return values

    for key, row in choice['members'].items():
        detail = terms.get(key) or {}
        if row['kind'] != 'TOPUP' or detail.get('kind') != 'TOPUP':
            continue
        for clause in detail.get('required_clauses') or ():
            if not clause or clause not in allocation.get(key, ''):
                continue
            matched = re.match(rf'^({day})、({day}) 各预留 ([^。]+)。', clause)
            if not matched or matched[1] >= matched[2]:
                continue
            scheduled = amounts(matched[3])
            if not scheduled:
                continue
            periods = rf"(?:两期|{re.escape(matched[1])}、{re.escape(matched[2])})\s*各"
            spans = []
            for left, right in _sentence_spans(reason):
                stated = re.fullmatch(periods + r'(?:预留|规划)\s*([^。]+)。?', reason[left:right])
                if stated and amounts(stated[1]) == scheduled:
                    spans.append((left, right))
            for left, right in reversed(spans):
                shorter = (reason[:left] + reason[right:]).strip()
                if shorter:
                    reason = shorter
    return reason


def choice_text(choice, *, document=None):
    """The joint author chooses the action. Execution terms are never inferred from prose."""
    from .trading_portfolio import spot_action

    def sentence(text):
        text = text.strip()
        return text if text.endswith(('。', '！', '？', '.')) else text + '。'

    structured = choice.get('action_source') == 'MEMBERS'
    actions, pending, schedule = [], [], {}
    for row in choice['members'].values():
        if row['kind'] == 'TOPUP':
            approved, wait = [], {}
            for name, member in row['groups'].items():
                label = member['label']
                if member['decision'] == 'BUY':
                    approved.append(label + ' ' + member['amount'] + ' U（至 ' + _display_time(member['valid_until']) + '）')
                elif member['decision'] == 'UNRESOLVED':
                    conditional = (row.get('conditional_amounts') or {}).get(name)
                    if conditional:
                        actions.append(label + ' 首选条件金额 ' + conditional + ' U，条件兑现前不占款。')
                    else:
                        pending.append(label)
                else:
                    stance = {'WAIT_PRICE': '等待价格改善', 'WAIT_EVIDENCE': '等待关键证据',
                              'REVALUE': '重新估值后再比较', 'PAUSED': '因持有逻辑受损暂停'}.get(member.get('stance'), '等待')
                    wait.setdefault(stance, []).append(label)
            if approved:
                actions.append('额外补仓' + '、'.join(approved) + '，确认合计 ' + row['confirmed_amount'] + ' U。')
            for stance, labels in wait.items():
                actions.append('、'.join(labels) + '的额外补仓' + stance + '。')
        elif row['kind'] == 'MONTHLY':
            day = row['planned_date'] or '日期待核'
            if row['decision'] == 'UNRESOLVED':
                phrase = '规划资金来源待核，金额未定' if row.get('funding_unverified') else '金额未定'
            elif row['decision'] == 'SKIP':
                phrase = '本期不投'
            elif row['decision'] == 'DEFER':
                phrase = '暂缓' + ('至 ' + row['defer_until'] if row.get('defer_until') else '')
            else:
                phrase = row['amount'] + ' ' + row['currency']
            schedule.setdefault((day, phrase), []).append(row['label'])
        elif row['kind'] == 'OPPORTUNITY':
            if row['decision'] == 'PARTICIPATE':
                actions.append(row['asset'] + ' 新增 ' + row['amount'] + ' ' + row['currency']
                               + '，有效至 ' + _display_time(row['valid_until']) + '。')
            else:
                actions.append(row['asset'] + {'WAIT': '等待', 'AVOID': '回避', 'UNRESOLVED': '金额未定'}[row['decision']] + '。')
    if pending:
        actions.append('、'.join(pending) + '的额外补仓金额未定' + ('，本次不新增占款。' if structured else '。'))
    by_day = {}
    for (day, phrase), labels in schedule.items():
        unit = '各' if len(labels) > 1 and phrase[0].isdigit() else ' '
        by_day.setdefault(day, []).append('、'.join(labels) + unit + phrase)
    actions[:0] = [day + ' 定投建议为' + '，'.join(values) + '。' for day, values in by_day.items()]
    actions.append(spot_action(choice['spot']))
    # A reworded action or a second set of rounded totals can contradict
    # the actual date, amount or restriction. Do not parse the author's
    # prose to recover these terms. Earlier choices retain their own lead.
    first = '' if structured else sentence(choice['preferred'])
    details = ''.join(line for line in actions if line not in first)
    return (first + details + '\n\n' + sentence(_lead_reason(choice, document)) + sentence(choice['switch_when'])
            + '\n\n' + sentence(response_text(choice))
            + '\n\n备选是' + sentence(choice['alternative']) + sentence(choice['opportunity_cost']))


def portfolio_lead(joint):
    text = joint['text']
    reason = joint.get('reason')
    return text + ' ' + reason if reason and reason not in text else text


def spot_lead_passages(document):
    """Spot evidence actually displayed in the adopted lead, even after shortening the item."""
    from .trading_portfolio import spot_action
    joint = document.get('portfolio_conclusion') or {}
    terms = (document.get('allocation_terms') or {}).get('spot') or {}
    if document.get('limited') or joint.get('placement') != 'lead' or not terms.get('decision'):
        return ()
    lead = portfolio_lead(joint)
    # A readback base carries the item as actually displayed. It can
    # already omit these lines. Anchor them to the adopted terms and the
    # verbatim lead, independently of the shortened allocation section.
    candidates = [spot_action(terms), *(row.get('report_impact') for row in terms.get('assessments', {}).values())]
    return tuple(text for text in dict.fromkeys(candidates)
                 if text and exact_passage(lead, text))


def intraday_leads(document, notices):
    """Move the verified change from its adopted item to the first screen of an intraday edition."""
    sections = displayed_modules(document)
    leads = []
    for notice in notices:
        change = notice['change']
        if change['impact'] == 'PLAN_READY':
            continue
        path = change['path']
        section, item = path.split('.', 1)
        source = sections[section].get(item, '')
        excerpt = change['after']
        start = source.find(excerpt)
        if start < 0 or path in document['pending_review']:
            continue
        spans = [(a, b) for a, b in _sentence_spans(source) if a < start + len(excerpt) and b > start]
        if not spans:
            continue
        left = 0 if item == POSITION_SUBJECT else spans[0][0]
        lead = next((item for item in lead_excerpts(document.get('presentation', {}))
                     if item['path'] == path and excerpt in item['quote']), {'path': path, 'quote': source[left:spans[-1][1]]})
        if lead not in leads:
            leads.append(lead)
    return leads


def policy_binding(status, records):
    binding = status['policy_version']
    used = {subject: record['payload']['policy']['basis'] for subject, record in records.items()}
    if any(binding['report_bases'].get(subject) != value for subject, value in used.items()):
        raise Conflict('the adopted decision and its policy version differ; recover the frozen decision')
    result = {k: binding[k] for k in ('version', 'effective_from')}
    result['members'] = used
    result['research_cutoff'] = binding['research_cutoff']
    if binding.get('policy_cutoff'):
        result['policy_cutoff'] = binding['policy_cutoff']
    result['plan_dates'] = {s: r['payload']['result']['planned_date'] for s, r in records.items()
                            if r['payload']['result'].get('planned_date')}
    if status['unavailable']:
        result['unavailable'] = sorted(status['unavailable'])
    return result


def _review_notice(document, path, marked):
    source = document['judgement_times'].get(path)
    until = document.get('valid_until', {}).get(path)
    position = path == 'allocation.' + POSITION_SUBJECT
    title = 'BTC 保护' if position else '原判断'
    note = '**' + title + '待复评**　标记于 ' + _display_time(marked) + '。'
    note += '下段原文采纳于 ' + _display_time(source) if source else '下段原文的采纳时点待核'
    if until and utc(until) <= utc(document['assessed_at']):
        note += '，已于 ' + _display_time(until) + ' 到期'
    note += '。'
    if position:
        note += '仓位与报价仅对应原时点。'
    return note


def _common_expiry(document, sections):
    # Keep per-item warnings whenever the items do not share the same
    # review state, marking time and elapsed validity window.
    if not (document.get('limited') and document.get('event_first') and document.get('pending_before_text')):
        return
    paths = {name + '.' + item for name, rows in sections.items() for item in rows}
    pending = document['pending_review']
    if (not paths or paths != pending.keys() or set(pending.values()) != {document['assessed_at']}
            or not all(document['judgement_times'].get(path) for path in paths)):
        return
    ends = {document.get('valid_until', {}).get(path) for path in paths}
    if len(ends) == 1:
        end, = ends
        if end and utc(end) <= utc(document['assessed_at']):
            return end


def render(document):
    sections = displayed_modules(document)
    common_end = _common_expiry(document, sections)
    moment = _display_time(document['assessed_at'])
    if document['limited']:
        heading = '公开风险更新于 ' + moment
        last_review = document['reviewed_at']
        if document.get('pending_before_text'):
            if last_review:
                heading += '。组合底稿评估于 ' + _display_time(last_review)
            heading += '。' if common_end else '。待复评的原文仅供回顾。'
        elif last_review:
            heading += '。其余判断沿用 ' + _display_time(last_review) + ' 的组合评估。'
    else:
        heading = '评估时间 ' + moment
    parts = [heading]
    if document.get('correction_reason'):
        parts.append('**更正**　' + document['correction_reason'])
    joint = document.get('portfolio_conclusion') or {}
    joint_leads = not document['limited'] and joint.get('placement') == 'lead'
    changes = document.get('change_leads', [])
    summary = document.get('change_summary')
    if joint_leads:
        parts.append('**当前安排**　' + portfolio_lead(joint))
    if summary:
        parts.append('**本轮变化**　' + summary)
    featured = {}
    for change in changes:
        name, item = change['path'].split('.', 1)
        if summary:
            if change['quote'] not in summary or item == POSITION_SUBJECT:
                continue
        else:
            parts.append('**本轮变化**　' + (_item_label(name, item) if name == 'market' else '') + change['quote'])
        featured.setdefault(change['path'], []).append(change['quote'])
    featured_event = None
    for lead in lead_excerpts(document.get('presentation', {})):
        if document['limited']:
            event = next(n for n in document['risk_updates'] if lead['path'] == 'risk_updates.' + n['event_ref'])
            parts.append('**' + _display_time(event['at']) + ' 风险更新（有效至 '
                         + _display_time(event['valid_until']) + '）。** ' + lead['quote'])
            if lead['quote'] == event['text']:
                featured_event = event['event_ref']
        else:
            # A scenario or market-specific observation still needs its attribution above the modules.
            name, item = lead['path'].split('.', 1)
            if any(lead['quote'] in quote for quote in featured.get(lead['path'], [])):
                continue
            if not joint_leads or lead['quote'] not in portfolio_lead(joint):
                parts.append(_item_label(name, item) + lead['quote'])
            if document.get('decision_display'):
                featured.setdefault(lead['path'], []).append(lead['quote'])
    if common_end:
        parts.append('**以下为上次判断，已于 ' + _display_time(common_end) + ' 全部到期。** '
                     '六个模块仅供回顾，仓位和报价仅对应原采纳时点。当前组合需重新评估。')
    prior_time = None
    for name, (title, items) in SECTIONS.items():
        parts.append('## ' + title)
        if name == 'allocation' and not document['limited'] and joint and joint.get('placement', 'allocation') == 'allocation':
            parts.append(portfolio_lead(joint))
        order = document['member_order'] if name == 'allocation' else items
        for item in order:
            path = name + '.' + item
            passage = sections[name][item]
            for quote in featured.get(path, ()):
                passage = passage.replace(quote, '', 1).strip()
            marked = document['pending_review'].get(path)
            if not passage and not marked:
                continue
            paragraph = _item_label(name, item) + passage
            if marked:
                if common_end:
                    source_at = _display_time(document['judgement_times'][path])
                    if source_at != prior_time:
                        paragraph = '**原判断 · ' + source_at + '**　' + paragraph
                        prior_time = source_at
                elif document.get('pending_before_text'):
                    parts.append(_review_notice(document, path, marked))
                elif 'judgement_times' in document:
                    source_at = document['judgement_times'].get(name + '.' + item)
                    origin = ('原判断采纳于 ' + _display_time(source_at) + '。'
                              if source_at else '该项原判断的采纳时点待核。')
                    paragraph += '\n\n' + origin + _display_time(marked) + ' 标记为待复评。'
                else:
                    paragraph += '\n\n截至 ' + _display_time(marked) + '，此项待复评。'
            parts.append(paragraph)
            if name == 'allocation':
                for update in document.get('execution_updates', []):
                    if update['subject'] == item:
                        parts.append('**已采纳原计划的条件复核。** ' + _display_time(update['formed_at'])
                                     + ' 提出的原安排已有核验结果。' + update['judgement'] + ' ' + update['execution'])
        if name == 'risks':
            expired = expired_risks(document, document['assessed_at'])
            for update in document['risk_updates']:
                if update['event_ref'] == featured_event:
                    continue
                formed = _display_time(update['at'])
                until = update.get('valid_until')
                window = ('有效至 ' + _display_time(until)) if until else '原有效期未核实'
                if not until or update['event_ref'] in expired:
                    label = '此前风险提示已到复核时点。' if until else '此前风险提示的有效期待核。'
                    original = '\n'.join('> ' + line for line in update['text'].split('\n'))
                    parts.append('**' + label + '** ' + formed + ' 的原提示（' + window + '）\n\n' + original)
                else:
                    parts.append('**' + formed + ' 风险更新（' + window + '）。** ' + update['text'])
    policy = document.get('policy_version')
    if policy:
        suffix = '；部分条款待核' if policy.get('unavailable') else ''
        parts.append('策略版本 ' + policy['version'][:12] + ' · 北京时间生效日 '
                     + (policy['effective_from'] or '待核') + suffix)
    return '\n\n'.join(parts)


def compose(base, changes, assessed_at, position_line=None, limited=False, *, members=None,
            pending_review=(), event_ref=None, position_reviewed=False, risk_valid_until=None,
            source_times=None, reviewed_unchanged=(), risk_event_at=None):
    """Return exact rendered text and the complete edition that produced it."""
    if not isinstance(assessed_at, str) or not assessed_at:
        raise ValueError('report assessment time is required')
    moment = utc(assessed_at)
    if base and moment < utc(base['assessed_at']):
        raise Conflict('the destination has a later assessment; review its edition before updating')
    if not isinstance(changes, dict) or changes.keys() - SECTIONS.keys():
        raise ValueError('report changes must address the defined investment sections')
    if limited:
        if (set(changes) != {'risks'} or not isinstance(changes['risks'], dict)
                or set(changes['risks']) != {'conditions'} or not isinstance(event_ref, str) or not event_ref):
            raise ValueError('limited feedback needs its verified event and the public risk update')
        if not isinstance(risk_valid_until, str) or utc(risk_valid_until) <= moment:
            raise ValueError('the public risk update needs its own future validity boundary')
        if not base or not base.get('seeded'):
            raise Conflict('a public risk report needs the complete edition of its adopted decisions')
        if risk_event_at is not None and utc(risk_event_at) > moment:
            raise ValueError('risk wording cannot be assessed after its reporting time')
        order = list(base['member_order'])
    else:
        if (not isinstance(members, (list, tuple)) or not all(isinstance(s, str) and s for s in members)
                or len(set(members)) != len(members) or 'cash' not in members):
            raise ValueError('specify the adopted allocation members in display order, including cash')
        order = list(members)
    if not isinstance(pending_review, (list, tuple)):
        raise ValueError('identify the specific report items affected by unresolved evidence')
    if not limited and pending_review:
        raise ValueError('new risk review markers belong to a verified public risk update')
    seeded = bool(base and base['seeded'])
    prior = base['modules'] if base else {}
    pending = dict(base['pending_review']) if base else {}
    prior_times = (base or {}).get('judgement_times', {})
    judgement_times = {}
    updates = list(base['risk_updates']) if base else []
    modules = {}
    paths = set()
    for name, (_, default_items) in SECTIONS.items():
        items = order if name == 'allocation' else default_items
        edits = changes.get(name, {})
        if not isinstance(edits, dict) or edits.keys() - set(items):
            raise ValueError('unknown report item in ' + name)
        section = {}
        for item in items:
            path = name + '.' + item
            paths.add(path)
            old = prior.get(name, {}).get(item)
            if name == 'allocation' and item == POSITION_SUBJECT and not limited:
                if item in edits:
                    raise ValueError('the original protective short is displayed from its adopted direction')
                section[item] = position_line or '原 BTCUSDT 保护性空单：当前方向待复评。'
                if position_line and position_reviewed:
                    pending.pop(path, None)
            elif item in edits and not limited:
                section[item] = replace_passage(old, edits[item])
                pending.pop(path, None)
            elif old is not None and (limited or seeded):
                section[item] = old
            else:
                raise Conflict('supply the current adopted assessment for report item ' + path)
            source_at = prior_times.get(path)
            if not limited and (item in edits or (path in reviewed_unchanged and path not in pending)
                                or (name == 'allocation' and item == POSITION_SUBJECT)):
                source_at = (source_times or {}).get(path)
            if source_at is not None:
                judgement_times[path] = source_at
        modules[name] = section
    if any(not isinstance(path, str) or path not in paths for path in pending_review):
        raise ValueError('pending review must identify an applicable report item')
    pending = {path: time for path, time in pending.items() if path in paths}
    pending.update({path: assessed_at for path in pending_review})
    if limited:
        previous = next((u for u in updates if u['event_ref'] == event_ref), None)
        risk = replace_passage(previous['text'] if previous else None, changes['risks']['conditions'])
        prior_until = previous.get('valid_until') if previous else None
        if prior_until and utc(risk_valid_until) > utc(prior_until):
            raise Conflict('a continuing public risk needs new evidence to extend its original window')
        if previous is None or previous['text'] != risk or not prior_until or utc(prior_until) != utc(risk_valid_until):
            updates = [u for u in updates if u['event_ref'] != event_ref]
            updates.append({'event_ref': event_ref, 'at': risk_event_at or assessed_at,
                            'valid_until': risk_valid_until, 'text': risk})
    elif 'conditions' in changes.get('risks', {}):
        # An explicit regular risk assessment reconciles outstanding public events.
        updates = []
    document = {'base_report_id': base['report_id'] if base else None, 'modules': modules,
                'assessed_at': assessed_at, 'reviewed_at': (base or {}).get('reviewed_at') if limited else assessed_at,
                'limited': limited, 'seeded': seeded or not limited, 'member_order': order,
                'pending_review': pending, 'risk_updates': updates, 'judgement_times': judgement_times}
    if limited:
        document['event_first'] = True
    if pending:
        # Re-render previously frozen editions with their original notice placement.
        document['pending_before_text'] = True
        if limited and base.get('valid_until'):
            document['valid_until'] = dict(base['valid_until'])
    body = render(document)
    if '{{existing_position}}' in body or (position_line and body.count(position_line) != 1):
        raise ValueError('the adopted original position belongs only in its allocation item')
    return body, document
