"""Source-bound views of the confirmed policy, resolved by investment subject.

Views reflect confirmed local policy without changing files or confirming an
execution. The existing short's opening-price reference is held by this projection.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .codec import Conflict, encode, fingerprint, utc
from .entities import Entities
from .fact_views import NAMES


AGREEMENT = '投资方式与执行偏好.json'
SECTIONS = ('目标与期限', '风险偏好', '职责与依据', '资金与成本', '定投取舍', '价值与反证',
            '额外投入', '存量取舍', '保护取舍', '复评与纠正', '报告偏好', '协议维护')
SPECIAL = {'定投取舍': {'MONTHLY', 'TOPUP'}, '额外投入': {'TOPUP'}, '保护取舍': {'POSITION'},
           '报告偏好': set(), '协议维护': set()}
PREFIX = 'trading/policy/'
POSITION_SUBJECT = 'existing-position'
POSITION_OWNER = PREFIX + POSITION_SUBJECT
KINDS = {'MONTHLY', 'OPPORTUNITY', 'POSITION', 'TOPUP'}
FIELDS = {
    'MONTHLY': {'weights', 'budget', 'currency', 'calendar', 'day_of_month', 'purpose', 'constraints'},
    'OPPORTUNITY': {'asset', 'product', 'budget', 'minimum', 'currency', 'calendar', 'limit', 'purpose', 'constraints'},
    'POSITION': {'position', 'baseline', 'purpose', 'constraints'},
    'TOPUP': {'reserve_periods', 'sizing', 'opportunity_basis', 'hard_limits', 'reserves', 'first_basket', 'first_amount', 'first_currency', 'purpose', 'constraints'},
}
DECLARATION = re.compile(r'^## (\d{4}-\d{2}-\d{2}) (END )?(MONTHLY|POSITION|OPPORTUNITY|TOPUP) ([a-z0-9][a-z0-9-]*)$', re.MULTILINE)
NUM = r'(?:[0-9]+(?:,[0-9]{3})*)(?:\.[0-9]+)?'
OPENING_PRICE = re.compile(
    r'(?:[-*]\s*)?(?:用户告知\s*)?[「“"]?\s*(?:空单\s*)?'
    r'(?:开(?:仓|单)(?:参考)?价(?:格)?|开仓参考|opening price|entry price)\s*(?:为|是|[:：=])?\s*'
    + NUM + r'(?:\s*[A-Z]+)?\s*[」”"]?', re.IGNORECASE,
)
PRICE_CACHE_SCOPE = re.compile(r'按已有\s*\w+\s*分析范围[，,]\s*以\s*[A-Z]+\s*缓存该价格条件')


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + ' is required')
    return value.strip()


def _number(value, label):
    if type(value) not in (str, int, float):
        raise ValueError(label + ' requires a positive number')
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(label + ' requires a positive number') from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(label + ' requires a positive number')
    return number


def _normalized(number):
    if abs(number.adjusted()) > 30:
        return str(number)
    text = format(number, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _calendar(value):
    answer = _text(value, 'confirmed planning calendar')
    try:
        ZoneInfo(answer)
    except ZoneInfoNotFoundError as exc:
        raise ValueError('unknown planning calendar') from exc
    return answer


def _policy(kind, fields):
    if kind not in KINDS or not isinstance(fields, dict):
        raise ValueError('confirmed investment purpose and fields are required')
    if not fields.keys() <= FIELDS[kind] | {'effective_from'}:
        raise ValueError('policy fields must describe this investment subject')
    values = dict(fields)
    if 'effective_from' in values:
        start = date.fromisoformat(_text(values['effective_from'], 'effective policy date'))
        values['effective_from'] = start.isoformat()
        for key in ('purpose', 'constraints'):
            values[key] = _text(values.get(key), 'the applicable confirmed ' + key)
    view = {'kind': kind}
    if 'opportunity_basis' in values and (values['opportunity_basis'] != 'DISCOUNT_RECOVERY'
                                          or values.get('sizing') != 'AVAILABLE_CASH_PERCENT'):
        raise ValueError('the discount and recovery mandate uses the shared available-cash percentage')
    if kind == 'MONTHLY':
        weights = values.get('weights')
        if not isinstance(weights, dict) or not weights:
            raise ValueError('the confirmed basket needs constituent weights')
        weights = {_text(product, 'product'): _number(weight, 'weight') for product, weight in weights.items()}
        if len(weights) != len(values['weights']) or sum(weights.values()) != 100:
            raise ValueError('weights must total 100 percent within the confirmed basket')
        view.update(budget=_normalized(_number(values.get('budget'), 'basket budget')),
                    currency=_text(values.get('currency'), 'planning currency'),
                    calendar=_calendar(values.get('calendar')))
        values.update({k: view[k] for k in ('budget', 'currency', 'calendar')},
                      weights={symbol: _normalized(weight) for symbol, weight in weights.items()})
        if 'day_of_month' in values:
            day = values['day_of_month']
            if type(day) is not int or not 1 <= day <= 31:
                raise ValueError('day_of_month must be a calendar day from 1 to 31')
            view['day_of_month'] = day
    elif kind == 'OPPORTUNITY' and 'budget' in values:
        budget = _number(values['budget'], 'opportunity maximum')
        minimum = _number(values['minimum'], 'opportunity minimum') if 'minimum' in values else None
        if minimum is not None and minimum > budget:
            raise ValueError('opportunity amount range is inverted')
        view.update(budget=_normalized(budget), currency=_text(values.get('currency'), 'opportunity currency'))
        if minimum is not None:
            view['minimum'] = _normalized(minimum)
        if values.get('calendar') is not None:
            view['calendar'] = _calendar(values['calendar'])
        values.update({k: v for k, v in view.items() if k != 'kind'})
    elif kind == 'TOPUP' and 'sizing' in values:
        if 'reserve_periods' in values:
            periods = values['reserve_periods']
            if type(periods) is not int or periods < 1:
                raise ValueError('state a positive count of future contribution periods')
            printed = '两' if periods == 2 else str(periods)
            values['constraints'] = values['constraints'].replace('{reserve_periods}', printed)
        if 'hard_limits' in values:
            limits = values['hard_limits']
            if (not isinstance(limits, dict) or not limits or any(
                    not re.fullmatch('[A-Z0-9_.-]{1,48}', a) or not isinstance(term, dict)
                    or set(term) != {'max', 'currency'} or not re.fullmatch('[A-Z]{2,10}', term['currency'])
                    or _number(term['max'], 'hard price limit') <= 0 for a, term in limits.items())):
                raise ValueError('bind each user price maximum to an asset and currency')
        if values['sizing'] != 'AVAILABLE_CASH_PERCENT' or values.keys() & {'reserves', 'first_basket', 'first_amount', 'first_currency'}:
            raise ValueError('use one sizing policy for the active whole baskets')
    elif kind == 'TOPUP':
        reserves = values.get('reserves')
        from .trading_accounts import STABLECOINS, STABLE_POOL
        if not isinstance(reserves, dict) or not reserves or not (reserves.keys() <= set(STABLECOINS) or reserves.keys() == {STABLE_POOL}):
            raise ValueError('fund the whole-basket reserve only from the confirmed USDC and USDT currencies')
        values['reserves'] = {_text(unit, 'settlement currency'): _normalized(_number(amount, 'reserve'))
                              for unit, amount in reserves.items()}
        unit = _text(values.get('first_currency'), 'first tranche currency')
        amount = _number(values.get('first_amount'), 'first planned tranche')
        if unit not in STABLECOINS or amount > sum(Decimal(v) for v in values['reserves'].values()):
            raise ValueError('the first tranche must fit the shared reserve')
        values.update(first_basket=_text(values.get('first_basket'), 'first scheduled basket'), first_amount=_normalized(amount))
    elif kind == 'POSITION':
        position = values.get('position') or {}
        if not isinstance(position, dict):
            raise ValueError('identify the contract under assessment')
        values.pop('baseline', None)
        values['position'] = {k: position[k] for k in ('instrument', 'product', 'direction', 'currency')
                              if k in position and position[k] is not None}
    view['basis'] = fingerprint(encode({'kind': kind, 'inputs': values}))
    return {**view, 'inputs': values}


def _source_directory(db):
    project = Path(db.settings['project'])
    policy_file = project / NAMES[0]
    if policy_file.is_symlink():
        original = policy_file.readlink()
        if original.is_absolute() and original.parent.name == 'current':
            policy_directory = original.parent.with_name('policy-current')
            if policy_directory.is_dir():
                return policy_directory
    return project


def _files(db):
    project = _source_directory(db)
    try:
        return {AGREEMENT: (project / AGREEMENT).read_bytes()}
    except FileNotFoundError as error:
        raise Conflict('the complete investment agreement is unavailable') from error


def _live_refs(refs, files):
    if not isinstance(refs, list) or not refs:
        raise ValueError('cite the literal confirmed source of this policy')
    result = []
    for ref in refs:
        if not isinstance(ref, dict) or set(ref) != {'file', 'line_start', 'line_end', 'quote'}:
            raise ValueError('literal source references need file, line range and quote')
        quote = _text(ref['quote'], 'literal confirmed quote')
        if ref['file'] not in NAMES or ref['file'] not in files:
            raise Conflict('confirmed source file is unavailable')
        raw = files[ref['file']].decode('utf-8')
        lines = raw.splitlines()
        first, last = ref['line_start'], ref['line_end']
        if type(first) is not int or type(last) is not int or not 1 <= first <= last:
            raise ValueError('invalid literal source line range')
        if last <= len(lines) and quote in '\n'.join(lines[first-1:last]):
            result.append({**ref, 'quote': quote})
        elif raw.count(quote) == 1:
            # A unique literal may move with surrounding edits; its meaning is
            # the same and its location has no bearing on applicability.
            first = raw[:raw.index(quote)].count('\n') + 1
            result.append({**ref, 'quote': quote, 'line_start': first, 'line_end': first + quote.count('\n')})
        else:
            raise Conflict('confirmed policy clause changed or became ambiguous')
    return result


def _plain(value):
    return value.translate(str.maketrans({'*': '', '`': '', '％': '%'}))


def _number_tokens(value):
    return {Decimal(token.replace(',', '')) for token in re.findall(r'(?<![\d.,])' + NUM + r'(?![\d.,])', _plain(value))}


def _has_unit(text, unit):
    return re.search(r'(?<![A-Za-z])' + re.escape(unit) + r'(?![A-Za-z0-9])', _plain(text)) is not None


def _basket_in(quote, fields):
    text = _plain(quote)
    budget = Decimal(fields['budget'])
    unit = re.escape(fields['currency'])
    units = re.findall(r'(?<![\d.,])(' + NUM + r')\s*' + unit + r'(?![A-Za-z0-9])', text)
    if budget not in {Decimal(number.replace(',', '')) for number in units}:
        return False
    for product, weight in fields['weights'].items():
        name = re.escape(product)
        values = re.findall(r'(?<![A-Za-z0-9_.])' + name + r'(?![A-Za-z0-9_.])'
                            r'[^\w%\n。；;]*(?:(?:占比?|权重|为|Weight)[^\w%\n。；;]*)*('
                            + NUM + r')\s*%', text, re.IGNORECASE)
        if Decimal(weight) not in {Decimal(number.replace(',', '')) for number in values}:
            return False
    return True


def _verify_fields(policy, refs):
    source = '\n'.join(ref['quote'] for ref in refs)
    inputs = policy['inputs']
    if 'effective_from' in inputs:
        for key in ('purpose', 'constraints', 'effective_from'):
            if not any(inputs[key] in ref['quote'] for ref in refs):
                raise Conflict('cite the confirmed wording for policy ' + key)
    if policy['kind'] == 'TOPUP' and 'sizing' in inputs:
        limits = [json.loads(line.removeprefix('- 用户硬限价 ')) for line in source.splitlines()
                  if line.startswith('- 用户硬限价 ')]
        if limits != ([inputs['hard_limits']] if 'hard_limits' in inputs else []):
            raise Conflict('a user limit must match its confirmed allocation policy')
        if source.splitlines().count('- 补仓定额 ' + inputs['sizing']) != 1:
            raise Conflict('bind proportional sizing to the confirmed basket policy')
        if 'opportunity_basis' in inputs and source.splitlines().count('- 机会判断 ' + inputs['opportunity_basis']) != 1:
            raise Conflict('bind the opportunity comparison to its confirmed policy edition')
    elif policy['kind'] == 'TOPUP':
        rows = [line for line in source.splitlines() if line.startswith('- 初始补仓参数 ')]
        if len(rows) != 1 or json.loads(rows[0].removeprefix('- 初始补仓参数 ')) != {
                k: inputs[k] for k in ('reserves', 'first_basket', 'first_amount', 'first_currency')}:
            raise Conflict('bind the exact confirmed basket and currency reserves in the policy section')
    if policy['kind'] == 'MONTHLY' and not _basket_in(source, policy['inputs']):
        raise Conflict('basket budget and product weights need their actual confirmed wording')
    if policy.get('day_of_month') is not None:
        if not re.search(r'每月\s*' + str(policy['day_of_month']) + r'\s*[日号]', source):
            raise Conflict('cite the confirmed monthly contribution day')
    if policy['kind'] == 'OPPORTUNITY' and 'budget' in policy:
        amounts = {Decimal(policy[key]) for key in ('budget', 'minimum') if key in policy}
        if not amounts <= _number_tokens(source) or not _has_unit(source, policy['currency']):
            raise Conflict('independent contribution range needs its actual confirmed wording')


def _effective_sections(terms, refs, files):
    # Use the actual heading inside the cited span, including a multi-line citation.
    for ref in refs:
        if terms['effective_from'] not in ref['quote']:
            continue
        lines = files[ref['file']].decode().splitlines()
        for index in range(ref['line_start'] - 1, ref['line_end']):
            title = re.match(r'^(#{1,6})\s+', lines[index])
            if not title or terms['effective_from'] not in lines[index]:
                continue
            boundary = next((i for i in range(index + 1, len(lines))
                             if re.match(r'^#{1,' + str(len(title[1])) + r'}\s+', lines[i])), len(lines))
            yield ref['file'], lines, index, boundary


def _verify_effective_section(terms, refs, files):
    sections = list(_effective_sections(terms, refs, files))
    for name, lines, start, end in sections:
        for clause in refs:
            if clause['file'] == name and terms['constraints'] in clause['quote']:
                span = lines[max(start, clause['line_start'] - 1):min(end, clause['line_end'])]
                if terms['constraints'] in '\n'.join(span):
                    return
    if sections:
        raise Conflict('cite the adjustment constraints in the effective policy section')


def _declared_basket_purpose(policy, refs, files):
    """A use declared on the effective basket mandate also binds profiles captured before it was labelled."""
    if policy['kind'] != 'MONTHLY' or 'effective_from' not in policy['inputs']:
        return policy, refs
    found = {}
    for name, lines, start, end in _effective_sections(policy['inputs'], refs, files):
        for index in range(start, end):
            line = lines[index]
            match = re.search(r'(?:^|[。；]\s*)(?:定投)?资金用途(?:为|[：:])\s*([^。；\n]+。?)', line)
            if match and _basket_in(line, policy['inputs']):
                found[match[1].strip()] = {'file': name, 'line_start': index + 1, 'line_end': index + 1,
                                          'quote': match.group().lstrip('。； ').strip()}
    if len(found) > 1:
        raise Conflict('resolve the conflicting declared capital uses for this effective basket')
    if not found:
        return policy, refs
    purpose, source = next(iter(found.items()))
    if purpose != policy['inputs'].get('purpose'):
        policy = _policy('MONTHLY', {**policy['inputs'], 'purpose': purpose})
    if not any(r['file'] == source['file'] and r['line_start'] <= source['line_start'] <= r['line_end']
               and source['quote'] in r['quote'] for r in refs):
        refs = [*refs, source]
    return policy, refs


def _store(db, *, subject, kind, policy, refs, files, expected_version, run, active, agreement_hash, ended_on=None, ended_reason=None):
    objects = Entities(db)
    object_id = PREFIX + subject
    previous = objects.get('PROFILE', object_id)
    if isinstance(expected_version, str):
        from .business_versions import resolve
        expected_version = resolve(db, 'PROFILE', object_id, expected_version)
    if previous and previous['payload']['kind'] != kind:
        raise Conflict('a confirmed subject cannot change investment purpose by relabeling')
    held = previous['version'] if previous else 0
    if type(expected_version) is not int or held != expected_version:
        raise Conflict('the source view changed before submission')
    payload = {'subject': subject, 'kind': kind, 'policy': policy, 'refs': refs, 'applicable': active}
    payload['agreement_hash'] = agreement_hash
    if ended_reason:
        payload.update(ended_reason=ended_reason, ended_on=ended_on)
    objects.put({'kind': 'PROFILE', 'object_id': object_id, 'scope': 'PERSONAL', 'payload': payload,
                 'change_reason': 'capture confirmed policy wording for one investment subject',
                 'source_ref': run['ref'], 'observed_at': run['known_at'], 'known_at': run['known_at'],
                 'method_version': run['method_version'],
                 'dependencies': [{'type': 'BLOB', 'digest': db.put_blob(files[name]), 'relation': 'LOCAL_POLICY_SOURCE'}
                                  for name in sorted({r['file'] for r in refs})]},
                expected_version=expected_version, trusted_projection=True)
    return objects.get('PROFILE', object_id)


def _verify_unchanged(db, original, refs):
    project = _source_directory(db)
    try:
        changed = any((project / name).read_bytes() != original[name] for name in {r['file'] for r in refs})
    except FileNotFoundError as exc:
        raise Conflict('a cited source disappeared during policy capture') from exc
    if changed:
        raise Conflict('a cited source changed during policy capture')


def require_current_topup(inputs):
    # Past policy sections are facts about the commitments issued on their
    # dates. They cannot supply a sizing rule for a new choice.
    if (inputs.get('sizing') != 'AVAILABLE_CASH_PERCENT'
            or inputs.get('opportunity_basis') != 'DISCOUNT_RECOVERY'
            or inputs.keys() & {'reserves', 'first_basket', 'first_amount', 'first_currency'}):
        raise Conflict('use the confirmed whole-basket policy, dated cash and separate discount assessments')


def _clauses(references):
    return [{**ref, 'quote': part.strip()} for ref in references
            for part in re.split(r'[。；;\n]', ref['quote']) if part.strip()]


def _position_refs(refs):
    """Leave standalone legacy price wording to the stored price's audit."""
    if not isinstance(refs, list):
        return refs
    result = []
    for ref in refs:
        if (not isinstance(ref, dict) or set(ref) != {'file', 'line_start', 'line_end', 'quote'}
                or not isinstance(ref['quote'], str)):
            result.append(ref)
            continue
        clauses = _clauses([ref])
        nonprice = [part for part in clauses if not
                    (OPENING_PRICE.fullmatch(_plain(part['quote'])) or PRICE_CACHE_SCOPE.fullmatch(_plain(part['quote'])))]
        result.extend(nonprice if len(nonprice) < len(clauses) else [ref])
    return result


def _scope_refs(view, files):
    refs = _position_refs(view['refs']) if view['subject'] == POSITION_SUBJECT else view['refs']
    if view['kind'] == 'POSITION' and view['applicable']:
        # Holding confirmations can expire or move independently of a contract mandate.
        terms = view['policy']['inputs']
        confirmed = [terms[k] for k in ('purpose', 'constraints') if k in terms and 'effective_from' in terms]
        refs = [r for r in refs if r['file'] != NAMES[1] and
                (any(value in r['quote'] for value in confirmed)
                 or not re.search(r'实际仓位状态|若原单|首批已|首批未|已平仓|已开仓|实际持有|部分执行', r['quote']))]
    if view['subject'] == POSITION_SUBJECT and view['applicable'] and not refs:
        for number, line in enumerate(files.get(NAMES[0], b'').decode().splitlines(), 1):
            if line.strip().startswith('- BTCUSDT 保护性空单用于保护月度现货积累'):
                refs.append({'file': NAMES[0], 'line_start': number, 'line_end': number, 'quote': line.strip()})
        if not refs:
            raise Conflict('confirm the purpose of the protective contract independently of any execution record')
    return _live_refs(refs, files)


def _scheduled_policy(view, refs, files):
    policy = view['policy']
    if policy['kind'] != 'MONTHLY' or 'day_of_month' in policy:
        return _declared_basket_purpose(policy, refs, files)
    # Earlier profiles store the budget and basket. Bind the date to the same
    # authoritative project document before projecting or persisting a new policy.
    name = NAMES[0]
    matches = []
    for line_no, line in enumerate(files.get(name, b'').decode().splitlines(), 1):
        match = re.fullmatch(r'- 常规定投日为北京时间每月\s*(\d{1,2})\s*[日号]。', line.strip())
        if match and policy['calendar'] == 'Asia/Shanghai':
            matches.append((int(match[1]), {'file': name, 'line_start': line_no,
                                           'line_end': line_no, 'quote': line.strip()}))
    if len(matches) != 1:
        raise Conflict('capture the applicable monthly contribution day with its confirmed wording')
    day, source = matches[0]
    return _declared_basket_purpose(_policy('MONTHLY', {**policy['inputs'], 'day_of_month': day}), [*refs, source], files)


def explicit_mandates(files, at, *, declarations=None):
    """Resolve typed reserve and retirement clauses from the node's own confirmed policy."""
    lines = files.get(NAMES[0], b'').decode().splitlines()
    for subject, decl in (declared_scopes(files, at) if declarations is None else declarations).items():
        if not decl.get('ended') and decl['kind'] != 'TOPUP':
            continue
        start = decl['line_start']
        refs = [{'file': NAMES[0], 'line_start': start, 'line_end': start, 'quote': lines[start-1]}]
        terms = {}
        for n, line in enumerate(lines[start:], start+1):
            if line.startswith('## '):
                break
            prefix, _, content = line.partition(' ')
            if prefix != '-' or not content:
                continue
            if decl.get('ended'):
                terms['reason'] = content
            else:
                key, _, value = content.partition(' ')
                if key == '初始补仓参数':
                    terms.update(json.loads(value))
                elif key == '用户硬限价':
                    terms['hard_limits'] = json.loads(value)
                elif key == '补仓定额':
                    terms['sizing'] = value
                elif key == '机会判断':
                    terms['opportunity_basis'] = value
                elif key in ('用途', '约束'):
                    terms[{'用途': 'purpose', '约束': 'constraints'}[key]] = value
                else:
                    continue
            refs.append({'file': NAMES[0], 'line_start': n, 'line_end': n, 'quote': line})
            if decl.get('ended'):
                break
        if decl.get('ended'):
            yield subject, decl['kind'], None, refs, _text(terms.get('reason'), 'confirmed retirement reason')
        else:
            policy = _policy('TOPUP', {**terms, 'effective_from': decl['effective_from']})
            _verify_fields(policy, refs)
            yield subject, 'TOPUP', policy, refs, None


def _unique_fields(items):
    result = dict(items)
    if len(items) != len(result):
        raise ValueError('duplicate agreement key')
    return result


def _date(raw):
    value = date.fromisoformat(_text(raw, 'policy date')).isoformat()
    if raw != value:
        raise ValueError('use ISO calendar dates in the investment agreement')
    return value


def read_agreement(files):
    """Validate all sections, including future and retired clauses, together."""
    doc = json.loads(files[AGREEMENT], object_pairs_hook=_unique_fields)
    if (not isinstance(doc, dict) or set(doc) != {'effective_from', 'principles', 'mandates'}
            or not isinstance(doc['principles'], dict) or set(doc['principles']) != set(SECTIONS)
            or not isinstance(doc['mandates'], list) or not doc['mandates']):
        raise ValueError('review the complete investment agreement with all sections and explicit retirements')
    _date(doc['effective_from'])
    for key in SECTIONS:
        _text(doc['principles'][key], key)
    identities, kinds = set(), {}
    for row in doc['mandates']:
        if not isinstance(row, dict):
            raise ValueError('an agreement clause must identify one subject')
        subject, kind = row.get('subject'), row.get('kind')
        if (not isinstance(subject, str) or not re.fullmatch('[a-z0-9][a-z0-9-]{0,199}', subject)
                or kind not in KINDS or kinds.setdefault(subject, kind) != kind
                or (kind == 'POSITION') != (subject == POSITION_SUBJECT)):
            raise ValueError('invalid subject or conflicting purpose in the agreement')
        if 'ended_on' in row:
            if set(row) != {'subject', 'kind', 'ended_on', 'reason'}:
                raise ValueError('separate a retirement from any active mandate')
            start = _date(row['ended_on'])
            _text(row['reason'], 'confirmed retirement reason')
        else:
            terms = row.get('terms')
            if (set(row) - {'subject', 'kind', 'terms', 'first_plan_date'} or not isinstance(terms, dict)
                    or 'baseline' in terms or ('first_plan_date' in row and kind != 'MONTHLY')):
                raise ValueError('invalid terms in the investment agreement')
            start = _date(terms.get('effective_from'))
            policy = _policy(kind, terms)
            if kind == 'MONTHLY':
                if 'day_of_month' not in policy:
                    raise ValueError('missing monthly plan day')
                if 'first_plan_date' in row:
                    from calendar import monthrange
                    first = date.fromisoformat(_date(row['first_plan_date']))
                    if first < date.fromisoformat(start) or first.day != min(policy['day_of_month'], monthrange(first.year, first.month)[1]):
                        raise ValueError('first plan date must be an applicable contribution day')
            if kind == 'TOPUP':
                require_current_topup(terms)
                if 'reserve_periods' not in terms or terms['constraints'].count('{reserve_periods}') != 1:
                    raise ValueError('bind the reserve horizon to the complete funding clause')
            if kind == 'POSITION':
                position = terms.get('position') or {}
                if set(position) != {'instrument', 'product', 'direction', 'currency'}:
                    raise ValueError('bind the hedge to a contract identity without any execution state')
                for label, value in position.items():
                    _text(value, label)
        if (subject, start) in identities:
            raise ValueError('ambiguous effective date in the investment agreement')
        identities.add((subject, start))
    return doc


def _applicable(doc, owners, today, plan_date, scheduled):
    """Apply a dated amendment only to the period it governs."""
    rows = {}
    for row in doc['mandates']:
        subject = row['subject']
        day = (plan_date or scheduled.get(subject, today)) if row['kind'] == 'MONTHLY' else today
        start = row.get('ended_on') or row['terms']['effective_from']
        if start <= day and start > rows.get(subject, ('',))[0]:
            rows[subject] = (start, row)
    if doc['effective_from'] > today:
        raise Conflict('the investment agreement is not yet effective')
    for subject, owner in owners.items():
        view = owner['payload']
        if subject not in rows:
            if (not plan_date and (not view['applicable'] or view['policy']['inputs'].get('effective_from', '') <= today)):
                raise Conflict('do not drop an existing mandate without an explicit dated retirement')
            continue
        if view['kind'] != rows[subject][1]['kind']:
            raise Conflict('a mandate changed its investment purpose')
        if not view['applicable'] and 'ended_on' not in rows[subject][1] and rows[subject][0] <= _end_date(owner) and not plan_date:
            raise Conflict('an ended mandate requires a new effective date to resume')
    return {subject: row for subject, (_, row) in rows.items()}


def _resolved(files, owners, today, plan_date, scheduled, *, include_guide=False):
    doc = read_agreement(files)
    digest = fingerprint(files[AGREEMENT])
    registry = {owner['payload']['subject']: owner for owner in owners}
    rows = _applicable(doc, registry, today, plan_date, scheduled)
    policies, ended = {}, {}
    for subject, row in rows.items():
        if 'ended_on' in row:
            ended[subject] = row['ended_on']
            continue
        if plan_date and row.get('first_plan_date', '') > plan_date:
            continue
        kind = row['kind']
        policy = _policy(kind, row['terms'])
        if kind == 'MONTHLY' and any(item['subject'] == subject and
                (item.get('ended_on') or item['terms']['effective_from']) > row['terms']['effective_from']
                for item in doc['mandates']):
            policy['dated_changes'] = True
        applicable = {k: v for k, v in doc['principles'].items() if kind in SPECIAL.get(k, KINDS)}
        policy['basis'] = fingerprint(encode([policy['basis'], applicable, row.get('first_plan_date')]))
        if 'first_plan_date' in row:
            policy['first_plan_date'] = row['first_plan_date']
        owner = registry.get(subject)
        if owner and owner['payload'].get('agreement_hash') == digest and owner['payload']['policy'] == policy:
            policy['source'] = {k: owner[k] for k in ('kind', 'object_id', 'version', 'digest')}
        policies[subject] = policy
    status = {'state': 'CURRENT' if policies or ended else 'NO_CONFIRMED_POLICY', 'unavailable': {},
              'ended': sorted(ended), 'ended_dates': ended, 'agreement': {
                  'effective_from': doc['effective_from'], 'principles': fingerprint(encode(doc['principles']))}}
    if include_guide:
        status['principles'] = {key: doc['principles'][key] for key in SECTIONS}
    return policies, status, rows


def _schedule(db, owners, at):
    from .trading_decisions import current_decision, planned_date
    result = {}
    for owner in owners:
        view = owner['payload']
        policy = view.get('policy') or {}
        if policy.get('kind') == 'MONTHLY' and policy.get('day_of_month'):
            name = view['subject']
            result[name] = planned_date(policy, at, current_decision(db, name, as_of=at))
    return result


def persist_agreement(db, run):
    """Capture one immutable original for all applicable subjects in this transaction."""
    at, files = run['known_at'], _files(db)
    objects = Entities(db)
    owners = [objects.get('PROFILE', row['object_id']) for row in _owners(db)]
    today = utc(at).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
    scope, _, rows = _resolved(files, owners, today, None, _schedule(db, owners, at))
    digest = fingerprint(files[AGREEMENT])
    raw = files[AGREEMENT].decode()
    for subject, row in rows.items():
        owner = objects.get('PROFILE', PREFIX + subject)
        old = owner['payload'] if owner else {}
        policy = {k: v for k, v in scope[subject].items() if k != 'source'} if subject in scope else None
        if (old.get('agreement_hash') == digest and old.get('policy') == policy
                and old.get('ended_on') == row.get('ended_on')):
            continue
        # Locate the exact structured clause, irrespective of wrapping or key order.
        decoder = json.JSONDecoder()
        for match in re.finditer(r'\{', raw):
            try:
                content, end = decoder.raw_decode(raw, match.start())
            except ValueError:
                continue
            if content == row:
                refs = [{'file': AGREEMENT, 'line_start': raw.count('\n', 0, match.start()) + 1,
                         'line_end': raw.count('\n', 0, end) + 1, 'quote': raw[match.start():end]}]
                break
        else:
            raise Conflict('the cited mandate could not be located')
        _store(db, subject=subject, kind=row['kind'], policy=policy, refs=refs, files=files,
               expected_version=owner['version'] if owner else 0, run=run, active=policy is not None,
               agreement_hash=digest, ended_reason=row.get('reason'), ended_on=row.get('ended_on'))
    _verify_unchanged(db, files, [{'file': AGREEMENT}])
    return digest


def _owners(db):
    return db.rows("SELECT object_id FROM entities WHERE kind='PROFILE' AND scope='PERSONAL' "
                   'AND LEFT(object_id,%s)=%s ORDER BY object_id', (len(PREFIX), PREFIX))


def _end_date(owner):
    view = owner['payload']
    if view.get('ended_on'):
        return view['ended_on']
    pattern = r'^## (\d{4}-\d{2}-\d{2}) END ' + re.escape(view['kind'] + ' ' + view['subject']) + r'$'
    for ref in view['refs']:
        match = re.search(pattern, ref['quote'], flags=re.MULTILINE)
        if match:
            return match[1]
    # Legacy unlabelled retirements took effect when the user decision was recorded.
    from datetime import datetime, timezone
    return datetime.fromtimestamp(owner['known_ms'] / 1000, timezone.utc).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()


def confirmed_scope_end(db, subject):
    owner = Entities(db).get('PROFILE', PREFIX + subject)
    if (not owner or owner['payload'].get('applicable') is not False or not owner['payload'].get('ended_reason')
            or _end_date(owner) > utc().astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()):
        return None
    files = _files(db)
    if owner['payload'].get('agreement_hash') != fingerprint(files[AGREEMENT]):
        return None
    _, state = inputs(db, None)
    return owner if state['ended_dates'].get(subject) == _end_date(owner) else None


def declared_scopes(files, at, *, plan_date=None, scheduled=None, effective_date=None):
    """Explicit subject headings in the private policy extend or revise its active scope."""
    result = {}
    today = effective_date or utc(at).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
    for index, line in enumerate(files.get(NAMES[0], b'').decode().splitlines(), 1):
        match = DECLARATION.fullmatch(line)
        if match:
            start, end, kind, subject = match.groups()
            day = (plan_date or (scheduled or {}).get(subject, today)) if kind == 'MONTHLY' else today
            if start > day:
                continue
            if start >= result.get(subject, {}).get('effective_from', ''):
                result[subject] = {'kind': kind, 'effective_from': start, 'file': NAMES[0], 'line_start': index, **({'ended': True} if end else {})}
    return result


def _known_files(db, objects, owners, at):
    if at is None:
        return _files(db)
    # Prefer the newest immutable original that was already witnessed at the cutoff.
    # One profile may witness a declaration before its own subject is registered.
    sources = {}
    for name in (NAMES[0], NAMES[2]):
        record = objects.get('FACT_PROJECTION', name, as_of=at)
        digest = (record or {}).get('payload', {}).get('file_hash')
        if digest:
            sources[name] = (record['known_ms'], digest.removeprefix('sha256:'))
    for owner in owners:
        view = owner['payload']
        names = sorted({ref['file'] for ref in view['refs']})
        blobs = [dep['digest'] for dep in owner['dependencies'] if dep.get('relation') == 'LOCAL_POLICY_SOURCE']
        if len(blobs) == len(names):
            for name, digest in zip(names, blobs):
                if owner['known_ms'] >= sources.get(name, (-1, None))[0]:
                    sources[name] = (owner['known_ms'], digest)
    files = {}
    for name, (_, digest) in sources.items():
        try:
            files[name] = db.blobs.get(digest)
        except (FileNotFoundError, Conflict):
            # The reference checks below retain the gap for the affected subjects.
            continue
    return files


def _first_plan(terms, refs, files):
    for _, lines, start, end in _effective_sections(terms, refs, files):
        for line in lines[start + 1:end]:
            match = re.match(r'^- 自\s*(\d{4}-\d{2}-\d{2})\s*起[，,].*每月', line)
            if match:
                return date.fromisoformat(match[1]).isoformat()
    return None


def _confirmed_revision(objects, subject, clause, files):
    """Later extraction is admissible only when every term matches the earlier original."""
    candidate = objects.get('PROFILE', PREFIX + subject)
    while candidate:
        view = candidate['payload']
        policy = view.get('policy')
        if policy and view['applicable'] and policy['inputs'].get('effective_from') == clause['effective_from']:
            try:
                refs = _scope_refs(view, files)
                _verify_fields(policy, refs)
                _verify_effective_section(policy['inputs'], refs, files)
            except ValueError:
                pass
            else:
                return {**policy, 'source_clauses': refs}
        candidate = objects.adjacent('PROFILE', PREFIX + subject, candidate['version'])


def ended_plans(db, at):
    """A changed file alone cannot retire a current plan from recovery."""
    when = utc(at)
    current, local = inputs(db, None, effective_date=when.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat())
    if not local['ended']:
        return set()
    applied, witnessed = inputs(db, None, at=at)
    return {subject for subject in local['ended']
            if subject in witnessed['ended'] and subject not in current and subject not in applied
            and subject not in local['unavailable'] and subject not in witnessed['unavailable']
            and local['ended_dates'][subject] == witnessed['ended_dates'][subject]}


def matches_current(record, policies):
    """Only the confirmed mandate and the plans made under it are current."""
    from . import trading_decisions, trading_portfolio
    scope, status = policies
    payload = record['payload']
    if record['object_id'] == trading_portfolio.OBJECT_ID:
        adopted = (payload.get('policy_status') or {}).get('policy_version') or {}
        return bool(adopted.get('version') and adopted['version'] == status['policy_version']['version'])
    name = payload.get('subject')
    policy = scope.get(name)
    if not policy:
        return False
    if record['kind'] == 'PROFILE':
        return (payload.get('applicable') is True and record['object_id'] == PREFIX + name
                and policy.get('source') == trading_decisions.binding(record))
    return (record['object_id'] == trading_decisions.PERSONAL_PREFIX + name
            and (payload.get('policy') or {}).get('basis') == policy['basis'])


def version(policies, state):
    """Identify the applicable mandates independently of balances and unrelated edits."""
    basis = {s: {'basis': p['basis'], 'first_plan_date': p.get('first_plan_date')}
             for s, p in policies.items()}
    ends = {s: state.get('ended_dates', {}).get(s) for s in state['ended']}
    dates = [p['inputs'].get('effective_from') for p in policies.values()] + list(ends.values())
    edition = {'mandates': basis, 'ended': ends}
    if 'agreement' in state:
        edition['agreement'] = state['agreement']
        dates.append(state['agreement']['effective_from'])
    return {'version': fingerprint(encode(edition)),
            'effective_from': max((d for d in dates if d), default=None),
            'report_bases': {s: p['basis'] for s, p in policies.items()}}


def inputs(db, release, *, at=None, plan_date=None, effective_date=None, include_guide=False):
    """Applicable policies and source gaps, without requiring whole-file equality."""
    if plan_date is not None:
        plan_date = date.fromisoformat(plan_date).isoformat()
    today = (date.fromisoformat(effective_date).isoformat() if effective_date else
             utc(at).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat())
    objects = Entities(db)
    owners = [owner for row in _owners(db) if (owner := objects.get('PROFILE', row['object_id'], as_of=at))]
    files = _known_files(db, objects, owners, at)
    scheduled = {} if plan_date else _schedule(db, owners, at)
    if AGREEMENT in files:
        return _resolved(files, owners, today, plan_date, scheduled, include_guide=include_guide)[:2]
    if at is None or any(owner['payload'].get('agreement_hash') for owner in owners):
        raise Conflict('unavailable investment agreement at the policy cutoff')
    # Only dated, pre-migration reports can use the originals witnessed at that time.
    current, gaps, capture = {}, {}, {}
    ended, end_dates = [], {}
    declarations = declared_scopes(files, at, plan_date=plan_date, scheduled=scheduled, effective_date=today)
    monthly_refs = {}
    for registered in owners:
        owner = registered
        while owner:
            view = owner['payload']
            terms = (view.get('policy') or {}).get('inputs', {})
            applicable_date = (plan_date or scheduled.get(view['subject'], today)) if view['kind'] == 'MONTHLY' else today
            if view['applicable'] and terms.get('effective_from', '') <= applicable_date:
                break
            if not view['applicable'] and _end_date(owner) <= applicable_date:
                break
            owner = objects.adjacent('PROFILE', owner['object_id'], owner['version'])
        if not owner:
            continue
        view = owner['payload']
        subject = view['subject']
        current.pop(subject, None)
        gaps.pop(subject, None)
        try:
            refs = _scope_refs(view, files)
            if view['applicable']:
                policy, refs = _scheduled_policy(view, refs, files)
                if policy['kind'] == 'MONTHLY':
                    monthly_refs[subject] = refs
                if 'effective_from' not in policy['inputs']:
                    capture[subject] = owner['version']
                if policy == view['policy']:
                    source = {'source': {k: owner[k] for k in ('kind', 'object_id', 'version', 'digest')}}
                else:
                    source = {'source_clauses': [r for r in refs if r not in view['refs']]}
                current[subject] = {**policy, **source}
        except ValueError:
            gaps[subject] = 'the confirmed wording of this scope needs review'
            if view['applicable']:
                capture[subject] = owner['version']
        else:
            if view['applicable']:
                continue
            elif view.get('ended_reason') and refs:
                ended.append(subject)
                end_dates[subject] = _end_date(owner)
            else:
                gaps[subject] = 'the original confirmed basis for ending this scope needs review'
    for subject, kind, policy, refs, reason in explicit_mandates(files, at, declarations=declarations):
        capture.pop(subject, None)
        gaps.pop(subject, None)
        if reason:
            current.pop(subject, None)
            end_dates[subject] = declarations[subject]['effective_from']
            if subject not in ended:
                ended.append(subject)
        else:
            if subject in ended:
                ended.remove(subject)
                end_dates.pop(subject, None)
            if current.get(subject, {}).get('basis') != policy['basis']:
                current[subject] = {**policy, 'source_clauses': refs}
    for subject, clause in declarations.items():
        policy = current.get(subject, {})
        if subject in ended and not clause.get('ended') and clause['effective_from'] > end_dates[subject]:
            ended.remove(subject)
            end_dates.pop(subject)
        if subject in ended or (policy.get('kind') == clause['kind']
                                and policy.get('inputs', {}).get('effective_from', '') >= clause['effective_from']):
            continue
        recovered = _confirmed_revision(objects, subject, clause, files)
        if recovered:
            current[subject] = recovered
            monthly_refs.pop(subject, None)
            gaps.pop(subject, None)
            capture.pop(subject, None)
            continue
        owner = objects.get('PROFILE', PREFIX + subject, as_of=at)
        capture[subject] = owner['version'] if owner else 0
        gaps[subject] = 'capture the effective declaration in the confirmed policy document'
    for subject, policy in list(current.items()):
        if policy['kind'] != 'MONTHLY' or 'effective_from' not in policy['inputs']:
            continue
        refs = policy.get('source_clauses') if subject not in monthly_refs else monthly_refs[subject]
        if not refs:
            continue
        first = _first_plan(policy['inputs'], refs, files)
        if first and plan_date and plan_date < first:
            del current[subject]
            capture.pop(subject, None)
            gaps.pop(subject, None)
        elif first:
            policy['first_plan_date'] = first
    known_applicability = bool(current or (owners and ended and not gaps))
    status = 'PARTIAL' if current and gaps else 'CURRENT' if known_applicability else (
        'CONFIRMED_POLICY_REQUIRES_RECHECK' if gaps else 'NO_CONFIRMED_POLICY')
    capture.update({s: 0 for s, p in current.items()
                    if s not in capture and 'effective_from' not in p['inputs']})
    result = {'state': status, 'unavailable': gaps, 'ended': ended, 'ended_dates': end_dates}
    if capture:
        result['capture_policy_terms'] = capture
        result['declarations'] = {s: declarations[s] for s in capture if s in declarations}
    return current, result
