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


PUBLIC_TERMS = {
    'effective_from', 'purpose', 'constraints', 'weights', 'budget', 'currency',
    'calendar', 'day_of_month', 'asset', 'product', 'minimum', 'limit',
    'reserves', 'first_basket', 'first_amount', 'first_currency',
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def policy_snapshot(at=None, plan_date=None):
    from btc_node import trading, trading_policy
    from btc_node.database import Database

    settings = json.loads(Path(os.environ['BTC_SERVICE_CONFIG']).read_bytes())
    db = Database(settings)
    try:
        db.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        name = trading_policy.NAMES[0]
        files = trading_policy._files(db)
        release = (Path(settings['release_root']).parent / 'current').resolve(strict=True)
        policies, state = trading_policy.inputs(db, release, at=at, plan_date=plan_date)
        report_policies, report_state = trading.policies(db, release, at=at, plan_date=plan_date)
        if trading_policy._files(db).get(name) != files[name]:
            raise ValueError('policy source changed during the read')
        binding = report_state['policy_version']
        scopes = {}
        for subject, policy in sorted(report_policies.items()):
            original = policies[subject]
            terms = {k: v for k, v in original['inputs'].items() if k in PUBLIC_TERMS}
            scopes[subject] = {'kind': policy['kind'], 'basis': original['basis'], 'terms': terms,
                               'report_basis': policy['basis'], 'first_plan_date': policy.get('first_plan_date')}
        return {'source_file': name, 'source_sha256': digest(files[name]), 'version': binding['version'],
                'effective_from': binding['effective_from'], 'cutoff': at, 'plan_date': plan_date,
                'state': report_state['state'], 'unavailable': report_state['unavailable'],
                'scopes': scopes, 'ended': sorted(state['ended']), 'ended_dates': state['ended_dates']}
    finally:
        db.connection.rollback()
        db.close()


def read_node(config_path, at=None, plan_date=None):
    config = json.loads(config_path.read_bytes())
    service = config['docker_service']
    compose = [service['binary'], 'compose', '-p', service['project'], '--env-file',
               service['env_file'], '-f', service['compose_file']]
    for override in service.get('override_files', []):
        compose.extend(['-f', override])
    args = ['--at', at] if at else []
    if plan_date:
        args += ['--plan-date', plan_date]
    result = subprocess.run(compose + ['exec', '-T', 'core', 'python', '-', '--inside', *args],
                            input=Path(__file__).read_bytes(), stdout=subprocess.PIPE, check=True)
    snapshot = json.loads(result.stdout)
    original = Path(config['project_dir']) / snapshot['source_file']
    if digest(original.read_bytes()) != snapshot['source_sha256']:
        raise ValueError('the confirmed source and the running service differ; refresh the policy bridge')
    destination = config['policy_publication']
    return {**{key: destination[key] for key in ('page_url', 'repository', 'branch', 'path') if key in destination},
            **snapshot}


def public_markdown(snapshot):
    if snapshot['state'] != 'CURRENT' or snapshot['unavailable']:
        raise ValueError('cannot publish incomplete terms: ' + ', '.join(sorted(snapshot['unavailable'])))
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
            reserve = '、'.join(f'{value} {unit}' for unit, value in t['reserves'].items())
            lines.extend(['', '## 整组低点补仓', '', t['purpose'], '', t['constraints'], '',
                          f"初始补仓预算 {reserve}，已含首笔 {t['first_amount']} {t['first_currency']}，先评{name(t['first_basket'])}。"])
            periods = re.search(r'后续(两|一|二|三|\d+)期定投', t['constraints'])
            if periods and set(t['reserves']) == {'USDC+USDT'} and all(g['currency'] in ('USDC', 'USDT') for g in groups.values()):
                n = {'一': 1, '两': 2, '二': 2, '三': 3}.get(periods[1])
                n = int(periods[1]) if n is None else n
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
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--node', type=Path, help='original workstation node configuration')
    group.add_argument('--inside', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--at', help='research cutoff including UTC offset')
    parser.add_argument('--plan-date', help='target contribution date in the planning calendar')
    parser.add_argument('--markdown', action='store_true', help='render the publishable mandate only')
    args = parser.parse_args()
    result = policy_snapshot(args.at, args.plan_date) if args.inside else read_node(args.node, args.at, args.plan_date)
    print(public_markdown(result) if args.markdown else json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
