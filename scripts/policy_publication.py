#!/usr/bin/env python3
"""Read the effective policy from the installed trading service for its private publisher."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


PUBLIC_TERMS = {
    'effective_from', 'purpose', 'constraints', 'weights', 'budget', 'currency',
    'calendar', 'day_of_month', 'asset', 'product', 'minimum', 'limit',
    'reserves', 'first_basket', 'first_amount', 'first_currency',
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def policy_snapshot():
    from btc_node import trading, trading_policy
    from btc_node.database import Database

    settings = json.loads(Path(os.environ['BTC_SERVICE_CONFIG']).read_bytes())
    db = Database(settings)
    try:
        db.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        name = trading_policy.NAMES[0]
        files = trading_policy._files(db)
        release = (Path(settings['release_root']).parent / 'current').resolve(strict=True)
        policies, state = trading_policy.inputs(db, release)
        report_policies, report_state = trading.policies(db, release)
        for status in (state, report_state):
            if status['state'] != 'CURRENT' or status['unavailable']:
                raise ValueError('effective policy is incomplete: ' + ', '.join(sorted(status['unavailable'])))
        if trading_policy._files(db).get(name) != files[name]:
            raise ValueError('policy source changed during the read')
        ended = sorted(state['ended'])
        source_sha = digest(files[name])
        basis = {subject: policy['basis'] for subject, policy in policies.items()}
        identity = {'source_sha256': source_sha, 'policies': basis, 'ended': ended}
        version = digest(json.dumps(identity, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode())
        scopes = {}
        dates = []
        for subject, policy in sorted(policies.items()):
            terms = {k: v for k, v in policy['inputs'].items() if k in PUBLIC_TERMS}
            scopes[subject] = {'kind': policy['kind'], 'basis': policy['basis'],
                               'report_basis': report_policies[subject]['basis'], 'terms': terms}
            if 'effective_from' in terms:
                dates.append(terms['effective_from'])
        if ended and hasattr(trading_policy, 'declared_scopes'):
            declarations = trading_policy.declared_scopes(files, None)
            dates.extend(declarations[s]['effective_from'] for s in ended if s in declarations)
        return {'source_file': name, 'source_sha256': source_sha, 'version': version,
                'effective_from': max(dates, default=None), 'scopes': scopes, 'ended': ended}
    finally:
        db.connection.rollback()
        db.close()


def read_node(config_path):
    config = json.loads(config_path.read_bytes())
    service = config['docker_service']
    compose = [service['binary'], 'compose', '-p', service['project'], '--env-file',
               service['env_file'], '-f', service['compose_file']]
    for override in service.get('override_files', []):
        compose.extend(['-f', override])
    result = subprocess.run(compose + ['exec', '-T', 'core', 'python', '-', '--inside'],
                            input=Path(__file__).read_bytes(), stdout=subprocess.PIPE, check=True)
    snapshot = json.loads(result.stdout)
    original = Path(config['project_dir']) / snapshot['source_file']
    if digest(original.read_bytes()) != snapshot['source_sha256']:
        raise ValueError('the confirmed source and the running service differ; refresh the policy bridge')
    return {'page_url': config['policy_publication']['page_url'], **snapshot}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--node', type=Path, help='original workstation node configuration')
    group.add_argument('--inside', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    result = policy_snapshot() if args.inside else read_node(args.node)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
