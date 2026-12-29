#!/usr/bin/env python3
"""Read the effective policy from the installed trading service for its fixed public file and private mirror."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from decimal import Decimal
import re
import tempfile
from datetime import datetime, timezone
from urllib.parse import quote


PUBLIC_TERMS = {
    'effective_from', 'purpose', 'constraints', 'weights', 'budget', 'currency',
    'calendar', 'day_of_month', 'asset', 'product', 'minimum', 'limit',
    'reserves', 'first_basket', 'first_amount', 'first_currency', 'sizing', 'opportunity_basis', 'reserve_periods',
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def policy_snapshot(at=None, plan_date=None, *, private=False):
    from btc_node import trading, trading_policy
    from btc_node.database import Database

    settings = json.loads(Path(os.environ['BTC_SERVICE_CONFIG']).read_bytes())
    db = Database(settings)
    try:
        db.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        if at:
            objects = trading_policy.Entities(db)
            owners = [view for row in trading_policy._owners(db)
                      if (view := objects.get('PROFILE', row['object_id'], as_of=at))]
            files = trading_policy._known_files(db, objects, owners, at)
            name = trading_policy.AGREEMENT if trading_policy.AGREEMENT in files else trading_policy.NAMES[0]
        else:
            name, files = trading_policy.AGREEMENT, trading_policy._files(db)
        release = (Path(settings['release_root']).parent / 'current').resolve(strict=True)
        def edition(target, effective=None):
            policies, state = trading_policy.inputs(db, release, at=at, plan_date=target, effective_date=effective)
            report_policies, report_state = trading.policies(db, release, at=at, plan_date=target, effective_date=effective)
            binding = report_state['policy_version']
            scopes = {}
            for subject, policy in sorted(report_policies.items()):
                original = policies[subject]
                terms = {k: v for k, v in original['inputs'].items() if k in PUBLIC_TERMS}
                scopes[subject] = {'kind': policy['kind'], 'basis': original['basis'], 'terms': terms,
                                   'report_basis': policy['basis'], 'first_plan_date': policy.get('first_plan_date')}
            return {'source_file': name, 'source_sha256': digest(files[name]), 'version': binding['version'],
                    'effective_from': binding['effective_from'], 'cutoff': at, 'plan_date': target,
                    'state': report_state['state'], 'unavailable': report_state['unavailable'],
                    'scopes': scopes, 'ended': sorted(state['ended']), 'ended_dates': state['ended_dates']}

        result = edition(plan_date)
        if at is None and plan_date is None:
            from zoneinfo import ZoneInfo
            today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
            # The immutable file must carry already-confirmed changes even if nobody
            # confirms another policy on the day they become applicable.
            doc = trading_policy.read_agreement(files)
            dates = {day for row in doc['mandates']
                     if (day := row.get('ended_on') or row['terms']['effective_from']) > today}
            if private:
                from btc_node import trading_delivery
                route = trading_delivery.receiver(db, trading.destination(db))
                thread = route['receiver']['thread_id']
                if not re.fullmatch('[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', thread):
                    raise ValueError('missing verified private recipient')
                result['private'] = {'principles': {k: doc['principles'][k] for k in trading_policy.SECTIONS},
                                     'mandates': doc['mandates'], 'receiver': thread,
                                     'generation': route['receiver_generation']}
            if dates:
                current = edition(today, today)
                periods = [(today, current)] + [(day, edition(day, day)) for day in sorted(dates)]
                result['dated_versions'] = [{'from': day, 'policy': policy} for day, policy in periods]
        if not at and trading_policy._files(db).get(name) != files[name]:
            raise ValueError('policy source changed during the read')
        return result
    finally:
        db.connection.rollback()
        db.close()


def read_node(config_path, at=None, plan_date=None, *, private=False):
    config = json.loads(config_path.read_bytes())
    service = config['docker_service']
    compose = [service['binary'], 'compose', '-p', service['project'], '--env-file',
               service['env_file'], '-f', service['compose_file']]
    for override in service.get('override_files', []):
        compose.extend(['-f', override])
    args = ['--at', at] if at else []
    if private:
        args += ['--mirror']
    if plan_date:
        args += ['--plan-date', plan_date]
    result = subprocess.run(compose + ['exec', '-T', 'core', 'python', '-', '--inside', *args],
                            input=Path(__file__).read_bytes(), stdout=subprocess.PIPE, check=True)
    snapshot = json.loads(result.stdout)
    original = Path(config['project_dir']) / snapshot['source_file']
    if not at and digest(original.read_bytes()) != snapshot['source_sha256']:
        raise ValueError('the confirmed source and the running service differ; refresh the policy bridge')
    destination = config['policy_publication']
    return {**{key: destination[key] for key in ('page_url', 'repository', 'branch', 'path') if key in destination},
            **snapshot}


def _reserve_terms(snapshot):
    return {scope: (item['terms']['budget'], item['terms']['currency'],
                    item['terms']['day_of_month'], item['first_plan_date'])
            for scope, item in snapshot['scopes'].items() if item['kind'] == 'MONTHLY'}


def public_markdown(snapshot, *, show_amounts=False, _changing_schedule=False):
    if snapshot['state'] != 'CURRENT' or snapshot['unavailable']:
        raise ValueError('cannot publish incomplete terms: ' + ', '.join(sorted(snapshot['unavailable'])))
    # A confirmed change can fall inside the displayed reserve horizon. An
    # edition's current budget alone cannot price the later instalments.
    changing = _changing_schedule or any(_reserve_terms(x['policy']) != _reserve_terms(snapshot)
                                         for x in snapshot.get('dated_versions', []))
    scopes = snapshot['scopes']
    groups = {s: p['terms'] for s, p in scopes.items() if p['kind'] == 'MONTHLY'}
    labels = {'basket-bbb31e53212abf64dfd4': '美股与黄金',
              'basket-557f70cff0106ce45574': '加密现货', 'basket-bstocks': '币安股票代币',
              'independent-opportunity': '独立 BTC 月度追加'}
    name = lambda s: labels.get(s, s)
    lines = ['# 投资方式与执行偏好', '',
             '策略版本 ' + snapshot['version'][:12] + ' · 北京时间生效日 ' + snapshot['effective_from'],
             '', '## 常规定投', '',
             '| 组别 | 每期预算 | 组内基准 | 定投日 | 条款生效日 |',
             '|---|---:|---|---|---|']
    for s in sorted(groups, key=lambda key: list(labels).index(key) if key in labels else len(labels)):
        t = groups[s]
        weights = '、'.join(f'{asset} {weight}%' for asset, weight in sorted(t['weights'].items(),
                                                                          key=lambda item: -Decimal(item[1])))
        if show_amounts:
            lines[6] = '| 组别 | 每期预算 | 组内比例与对应金额 | 定投日 | 条款生效日 |'
            lines[7] = '| --- | --- | --- | --- | --- |'
            weights = '、'.join(f"{asset} {weight}%（{Decimal(t['budget']) * Decimal(weight) / 100:f} {t['currency']}）"
                                for asset, weight in sorted(t['weights'].items(), key=lambda item: -Decimal(item[1])))
        day = f"每月 {t['day_of_month']} 日（{t['calendar']}）"
        if scopes[s]['first_plan_date']:
            day += '，首期 ' + scopes[s]['first_plan_date']
        lines.append(f"| {name(s)} | {t['budget']} {t['currency']} | {weights} | {day} | {t['effective_from']} |")
    for item in dict.fromkeys(t[key] for t in groups.values() for key in ('purpose', 'constraints')):
        lines.extend(['', item])
    for s, p in scopes.items():
        t = p['terms']
        if p['kind'] == 'MONTHLY':
            continue
        if p['kind'] == 'TOPUP':
            lines.extend(['', '## 整组低点补仓', '', t['purpose'], '', t['constraints']])
            proportional = t.get('sizing') == 'AVAILABLE_CASH_PERCENT'
            if not proportional:
                reserve = '、'.join(f'{value} {unit}' for unit, value in t['reserves'].items())
                lines.extend(['', f"初始补仓预算 {reserve}，已含首笔 {t['first_amount']} {t['first_currency']}，先评{name(t['first_basket'])}。"])
            n = t.get('reserve_periods')
            if n and groups and (changing or any(g['currency'] not in ('USDC', 'USDT') for g in groups.values())):
                lines.extend(['', f'后续 {n} 期按各计划日生效的预算和币种逐期预留。已终止用途不再扣减。'])
            elif n and groups:
                total = sum(Decimal(g['budget']) for g in groups.values()) * n
                lines.extend(['', f'按上表每期预算，后续 {n} 期合计优先预留 {total:,f} U。'])
        elif p['kind'] == 'POSITION':
            lines.extend(['', '## 合约保护', '', t['purpose'], '', t['constraints']])
        elif p['kind'] == 'OPPORTUNITY':
            lines.extend(['', '## ' + name(s), '', t['purpose'], '', t['constraints']])
            if 'budget' in t:
                amounts = '–'.join(str(t[k]) for k in ('minimum', 'budget') if k in t)
                lines.extend(['', amounts + ' ' + t['currency']])
    if snapshot['ended']:
        lines.extend(['', '## 已终止条款'])
        for s in snapshot['ended']:
            lines.extend(['', name(s) + '自 ' + snapshot['ended_dates'][s] + ' 起终止。'])
    for interval in snapshot.get('dated_versions', []):
        policy = interval['policy']
        day = interval['from']
        heading = '## 自 ' + day + ' 起适用的已确认条款'
        if policy['version'] == snapshot['version']:
            lines.extend(['', heading, '', '适用上列版本 ' + policy['version'][:12] + '。'])
        else:
            body = public_markdown(policy, show_amounts=show_amounts, _changing_schedule=changing).split('\n', 2)[-1]
            lines.extend(['', heading, '', body.replace('\n## ', '\n### ')])
    return '\n'.join(lines)


def mirror_blocks(snapshot):
    """Render a complete personal copy. This value must never enter public_markdown."""
    extra = snapshot['private']
    public = public_markdown(snapshot, show_amounts=True).split('\n\n')
    link = 'https://github.com/' + snapshot['repository'] + '/blob/' + quote(snapshot['branch']) + '/' + quote(snapshot['path'])
    sections = {}
    for part in public[2:]:
        if part.startswith('## '):
            section = sections.setdefault(part[3:], [])
        else:
            section.append(part)
    labels = {'定投取舍': '常规定投', '额外投入': '整组低点补仓', '保护取舍': '合约保护'}
    blocks = [public[1] + '。本页与研究条款、个人决定均由交易系统的完整投资协议生成。']
    for row in extra['mandates']:
        terms = row.get('terms') or {}
        if 'ended_on' in row:
            label = '已终止条款' if snapshot['ended_dates'].get(row['subject']) == row['ended_on'] else '已确认的变更'
            sections.setdefault(label, []).append('终止依据（' + row['ended_on'] + '）' + row['reason'])
        elif row['kind'] == 'POSITION':
            position = terms['position']
            sections.setdefault('合约保护', []).insert(0, '自 ' + terms['effective_from'] + ' 起适用的保护对象为 ' +
                ' · '.join(position[k] for k in ('instrument', 'product', 'direction', 'currency')) + '。')
        elif row['kind'] == 'TOPUP':
            bucket = sections.setdefault('整组低点补仓', [])
            bucket.insert(0, '补仓条款自 ' + terms['effective_from'] + ' 起生效。')
            for asset, limit in terms.get('hard_limits', {}).items():
                bucket.append(asset + ' 的补仓价格上限为 ' + str(limit['max']) + ' ' + limit['currency'] + '。')
    for heading, text in extra['principles'].items():
        if heading == '协议维护':
            for label, extra_blocks in sections.items():
                blocks.extend(['## ' + label, *extra_blocks])
        label = labels.get(heading, heading)
        blocks.extend(['## ' + label, text, *sections.pop(label, [])])
    blocks.append('研究使用[正式公开条款](' + link + ')，按当时版本与生效日复核。'
                  '[当前正式日报接收会话](https://chatgpt.com/c/' + extra['receiver'] +
                  ')沿用同一账户已核实的接收关系。历史报告保留原出处。')
    return blocks


def mirror_payload(path, snapshot, ack=None):
    config = json.loads(path.read_bytes())['policy_publication']
    expected = config['private_page']
    blocks = mirror_blocks(snapshot)
    signature = digest(json.dumps([expected['page_id'], expected['owner'], blocks],
                                  ensure_ascii=False, separators=(',', ':')).encode())
    receipt = path.with_name('policy-page-receipt.json')
    saved = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
    if saved.get('page_id') != expected['page_id']:
        saved = {}
    version = saved.get('sequence', expected['sequence'])
    now = datetime.now(timezone.utc)
    if ack:
        previous, actual, wanted = ack
        if wanted != signature or int(previous) != version or int(actual) < version:
            raise ValueError('policy or private page changed during readback')
        data = {'page_id': expected['page_id'], 'signature': signature, 'sequence': int(actual),
                'verified': now.isoformat(), 'policy': snapshot['version'], 'generation': snapshot['private']['generation']}
        with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as fh:
            json.dump(data, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(fh.name, receipt)
        return {'sequence': int(actual), 'signature': signature}
    checked = datetime.fromisoformat(saved['verified']) if saved.get('verified') else None
    expired = not checked or now.date() != checked.date()
    return {'target': {**expected, 'page_url': config['page_url'], 'sequence': version},
            'changed': signature != saved.get('signature'), 'check': expired,
            'signature': signature, 'blocks': blocks, 'version': snapshot['version'],
            'sources': config.get('sources', {}), 'confirmed_replies': config.get('confirmed_replies', {})}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--node', type=Path, help='original workstation node configuration')
    group.add_argument('--inside', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--at', help='research cutoff including UTC offset')
    parser.add_argument('--plan-date', help='target contribution date in the planning calendar')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--markdown', action='store_true', help='only the approved public projection')
    mode.add_argument('--mirror', action='store_true', help='private, same-account Pages projection')
    mode.add_argument('--verified', nargs=3, metavar=('PREVIOUS', 'SEQUENCE', 'SIGNATURE'),
                      help='record complete private readback under the original revision')
    args = parser.parse_args()
    private = bool(args.mirror or args.verified)
    if private and (args.at or args.plan_date or (args.inside and args.verified)):
        parser.error('the private copy uses the current effective edition only')
    result = (policy_snapshot(args.at, args.plan_date, private=private) if args.inside else
              read_node(args.node, args.at, args.plan_date, private=private))
    if private and not args.inside:
        result = mirror_payload(args.node, result, args.verified)
    print(public_markdown(result) if args.markdown else json.dumps(result, ensure_ascii=False, sort_keys=not private, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
