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

from .codec import Conflict, encode, fingerprint, identity, utc
from .entities import Entities
from .fact_views import NAMES


PREFIX = 'trading/policy/'
SEED = 'trading.policy.bootstrap'
POSITION_SUBJECT = 'existing-position'
POSITION_OWNER = PREFIX + POSITION_SUBJECT
KINDS = {'MONTHLY', 'OPPORTUNITY', 'POSITION', 'TOPUP'}
FIELDS = {
    'MONTHLY': {'weights', 'budget', 'currency', 'calendar', 'day_of_month', 'purpose', 'constraints'},
    'OPPORTUNITY': {'asset', 'product', 'budget', 'minimum', 'currency', 'calendar', 'limit', 'purpose', 'constraints'},
    'POSITION': {'position', 'baseline', 'purpose', 'constraints'},
    'TOPUP': {'sizing', 'opportunity_basis', 'hard_limits', 'reserves', 'first_basket', 'first_amount', 'first_currency', 'purpose', 'constraints'},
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
    result = {}
    for name in (NAMES[0], NAMES[2]):
        try:
            result[name] = (project / name).read_bytes()
        except FileNotFoundError:
            continue
    return result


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


def _store(db, *, subject, kind, policy, refs, files, expected_version, run, active, ended_reason=None):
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
    if ended_reason:
        payload['ended_reason'] = ended_reason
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


def record(db, *, subject, kind, fields, refs, expected_version, run, active=True):
    subject = _text(subject, 'stable policy subject')
    if len(subject) > 240 or kind not in KINDS or type(active) is not bool or not isinstance(fields, dict):
        raise ValueError('invalid policy subject, purpose or scope status')
    ended_reason = _text(fields.get('reason'), 'why the confirmed scope ended') if not active else None
    existing_short = subject == POSITION_SUBJECT and kind == 'POSITION'
    if kind == 'POSITION' and active:
        supplied = fields.get('position') or {}
        if not isinstance(supplied, dict):
            raise ValueError('invalid confirmed position state')
        if supplied.keys() - {'instrument', 'product', 'direction', 'currency'}:
            raise ValueError('register contract identity and purpose separately from a trade confirmation')
        owner = Entities(db).get('PROFILE', POSITION_OWNER) if existing_short else None
        previous = ((owner or {}).get('payload', {}).get('policy') or {}).get('inputs', {}).get('position', {})
        position = {k: previous[k] for k in ('instrument', 'product', 'direction', 'currency') if k in previous}
        position.update(supplied)
        if position or 'position' in fields:
            fields = {**fields, 'position': position}
    policy = _policy(kind, fields) if active else None
    if active:
        inputs = policy['inputs']
        if 'effective_from' not in inputs:
            raise ValueError('bind effective_from, purpose and constraints to the current confirmed clauses')
    if active and kind == 'MONTHLY' and 'day_of_month' not in policy:
        raise ValueError('include the confirmed day_of_month for this monthly policy')
    files = _files(db)
    if existing_short:
        refs = _position_refs(refs)
    refs = _live_refs(refs, files)
    if policy:
        declared, refs = _declared_basket_purpose(policy, refs, files)
        if declared['inputs']['purpose'] != policy['inputs']['purpose']:
            raise Conflict('use the declared capital purpose from the effective basket mandate: ' + declared['inputs']['purpose'])
        day = utc(run['known_at']).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
        declared_scope = declared_scopes(files, run['known_at'], effective_date=max(day, inputs['effective_from'])).get(subject)
        if declared_scope:
            if declared_scope.get('ended'):
                raise Conflict('this mandate ended in the effective policy')
            start = declared_scope['line_start']
            lines = files[declared_scope['file']].decode().splitlines()
            end = next((n for n, line in enumerate(lines[start:], start) if re.match(r'^#{1,2} ', line)), len(lines))
            scoped_refs = [r for r in refs if r['file'] == declared_scope['file'] and start <= r['line_start']
                           and r['line_end'] <= end]
            if (declared_scope['kind'] != kind or inputs['effective_from'] != declared_scope['effective_from']
                    or not any(r['line_start'] == start for r in scoped_refs)):
                raise Conflict('cite the effective subject declaration in its own policy section')
            _verify_fields(policy, scoped_refs)
        else:
            _verify_fields(policy, refs)
        _verify_effective_section(policy['inputs'], refs, files)
    result = _store(db, subject=subject, kind=kind, policy=policy, refs=refs, files=files,
                    expected_version=expected_version, run=run, active=active, ended_reason=ended_reason)
    _verify_unchanged(db, files, refs)
    return result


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


def _legacy_views(db, release, files):
    from .execution import load_methods
    load_methods(release)
    from v4.position_analysis import analysis_refs, economic_projection, latest, validate_spec

    project = Path(db.settings['project'])
    owner = latest(project / '.strategy/v4')
    if not owner:
        return {}, {}
    raw = owner['position_analysis']
    validate_spec(raw)
    economic = economic_projection(raw)
    plan = economic.get('monthly_plan')
    clauses = _clauses(owner['source_refs'])
    scopes, gaps = {}, {}

    def verify(subject, kind, fields, refs):
        try:
            policy = _policy(kind, fields)
            sources = _live_refs(refs, files)
            _verify_fields(policy, sources)
        except ValueError:
            gaps[subject] = 'the confirmed wording of this scope needs review'
        else:
            scopes[subject] = (policy, sources)

    if not plan:
        if economic.get('baseline'):
            verify('existing-position', 'POSITION', {'baseline': economic['baseline']}, analysis_refs(raw))
        return scopes, gaps

    for basket in plan.get('regular_baskets', []):
        weights = basket['weights']
        subject = basket.get('id') or 'basket-' + identity(sorted(weights))[:20]
        scoped = {'weights': weights, 'budget': basket['amount'], 'currency': plan['currency'],
                  'calendar': plan['month_timezone']}
        fields = _policy('MONTHLY', scoped)['inputs']
        references = [ref for ref in clauses if _basket_in(ref['quote'], fields)]
        verify(subject, 'MONTHLY', scoped, references)

    extra = {'budget': plan['extra_max'], 'minimum': plan['extra_min'], 'limit': plan['extra_limit'],
             'calendar': plan['month_timezone'], 'currency': plan.get('extra_currency', plan['currency'])}
    bounds = {Decimal(str(extra['budget'])), Decimal(str(extra['minimum']))}
    verify('independent-opportunity', 'OPPORTUNITY', extra,
           [ref for ref in clauses if bounds <= _number_tokens(ref['quote']) and _has_unit(ref['quote'], extra['currency'])])

    short = economic.get('short_position')
    if short:
        # The archived record distinguishes purpose, presence and a price-only
        # reference. Losing the latter cannot erase the actual position scope.
        source = raw['short_position']
        refs = [*source['source_refs'], *[ref for ref in clauses if '空单' in ref['quote']
                                         and any(term in ref['quote'] for term in ('补偿', '动态条件'))]]
        short.pop('entry_reference', None)
        verify(POSITION_SUBJECT, 'POSITION', {'position': short, 'purpose': plan['short_objective']}, refs)
    return scopes, gaps


def seed(db, release, run):
    """Bring forward source-verified scopes once, after the public freeze."""
    if db.metadata(SEED) is not None:
        return
    files = _files(db)
    try:
        scopes, gaps = _legacy_views(db, release, files)
    except (ValueError, OSError):
        scopes, gaps = {}, {'existing-policy': 'the previous confirmed policy requires source review'}
    objects = Entities(db)
    for subject, (policy, refs) in scopes.items():
        if objects.get('PROFILE', PREFIX + subject) is None:
            _store(db, subject=subject, kind=policy['kind'], policy=policy, refs=refs, files=files,
                   expected_version=0, run=run, active=True)
            _verify_unchanged(db, files, refs)
    db.metadata(SEED, {'unavailable': gaps}, write=True)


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


def persist_monthly_terms(db, run):
    files = _files(db)
    objects = Entities(db)
    for subject, kind, policy, refs, reason in explicit_mandates(files, run['known_at']):
        owner = objects.get('PROFILE', PREFIX + subject)
        old = owner['payload'] if owner else {}
        if old.get('refs') == refs and old.get('policy') == policy and old.get('ended_reason') == reason:
            continue
        _store(db, subject=subject, kind=kind, policy=policy, refs=refs, files=files,
               expected_version=owner['version'] if owner else 0, run=run, active=policy is not None, ended_reason=reason)
        _verify_unchanged(db, files, refs)
    for row in _owners(db):
        owner = objects.get('PROFILE', row['object_id'])
        view = owner['payload']
        if not (view['applicable'] and view['kind'] == 'MONTHLY'):
            continue
        try:
            policy, refs = _scheduled_policy(view, _scope_refs(view, files), files)
        except ValueError:
            continue  # inputs() reports the gap for this group only.
        if policy == view['policy'] and refs == view['refs']:
            continue
        _store(db, subject=view['subject'], kind='MONTHLY', policy=policy, refs=refs, files=files,
               expected_version=owner['version'], run=run, active=True)
        _verify_unchanged(db, files, refs)


def _owners(db):
    return db.rows("SELECT object_id FROM entities WHERE kind='PROFILE' AND scope='PERSONAL' "
                   'AND LEFT(object_id,%s)=%s ORDER BY object_id', (len(PREFIX), PREFIX))


def _end_date(owner):
    view = owner['payload']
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
    try:
        refs = _scope_refs(owner['payload'], _files(db))
    except ValueError:
        return None
    return owner if refs else None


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
        candidate = (objects.get('PROFILE', PREFIX + subject, version=candidate['version'] - 1)
                     if candidate['version'] > 1 else None)


def version(policies, state):
    """Identify the applicable mandates independently of balances and unrelated edits."""
    basis = {s: {'basis': p['basis'], 'first_plan_date': p.get('first_plan_date')}
             for s, p in policies.items()}
    ends = {s: state.get('ended_dates', {}).get(s) for s in state['ended']}
    dates = [p['inputs'].get('effective_from') for p in policies.values()] + list(ends.values())
    return {'version': fingerprint(encode({'mandates': basis, 'ended': ends})),
            'effective_from': max((d for d in dates if d), default=None),
            'report_bases': {s: p['basis'] for s, p in policies.items()}}


def inputs(db, release, *, at=None, plan_date=None, effective_date=None):
    """Applicable policies and source gaps, without requiring whole-file equality."""
    if plan_date is not None:
        plan_date = date.fromisoformat(plan_date).isoformat()
    today = (date.fromisoformat(effective_date).isoformat() if effective_date else
             utc(at).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat())
    objects = Entities(db)
    owners = [owner for row in _owners(db) if (owner := objects.get('PROFILE', row['object_id'], as_of=at))]
    files = _known_files(db, objects, owners, at)
    marker = db.metadata(SEED)
    if marker is None:
        try:
            old, gaps = _legacy_views(db, release, files)
        except (ValueError, OSError):
            old, gaps = {}, {'existing-policy': 'the previous confirmed policy requires source review'}
        current = {}
        for subject, (policy, refs) in old.items():
            try:
                current[subject], _ = _scheduled_policy({'policy': policy}, refs, files)
            except ValueError as error:
                gaps[subject] = str(error)
    else:
        current, gaps = {}, dict(marker['unavailable'])
    ended = []
    end_dates = {}
    capture = {}
    from .trading_decisions import current_decision, planned_date
    scheduled = {}
    for owner in owners:
        view = owner['payload']
        policy = view.get('policy') or {}
        if not plan_date and policy.get('kind') == 'MONTHLY' and policy.get('day_of_month'):
            subject = view['subject']
            scheduled[subject] = planned_date(policy, at, current_decision(db, subject, as_of=at))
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
            owner = (objects.get('PROFILE', owner['object_id'], version=owner['version'] - 1)
                     if owner['version'] > 1 else None)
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
    known_applicability = bool(current or (marker is not None and owners and not gaps))
    status = 'PARTIAL' if current and gaps else 'CURRENT' if known_applicability else (
        'CONFIRMED_POLICY_REQUIRES_RECHECK' if gaps else 'NO_CONFIRMED_POLICY')
    capture.update({s: 0 for s, p in current.items()
                    if s not in capture and 'effective_from' not in p['inputs']})
    result = {'state': status, 'unavailable': gaps, 'ended': ended, 'ended_dates': end_dates}
    if capture:
        result['capture_policy_terms'] = capture
        result['declarations'] = {s: declarations[s] for s in capture if s in declarations}
    return current, result
