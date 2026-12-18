"""Handle native Mac reads and verified manual GitHub artifacts in the local fact bridge."""
from __future__ import annotations

from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import subprocess
import zipfile

from btc_node import binance_portfolio
from btc_node.codec import Blobs, encode


def receiver(mode, data=b''):
    # Keep the key and decrypted result off the command line and out of Docker.
    program = Path(__file__).with_name('binance_receiver.mjs')
    reply = subprocess.run(['node', str(program), mode], input=data, capture_output=True,
                           env={'HOME': str(Path.home()), 'PATH': os.environ['PATH']}, timeout=12)
    if reply.returncode:
        raise ValueError('check the local receiver key, artifact and recipient address')
    return reply.stdout


def verified_receipt(args):
    """The expected digest comes from GitHub's artifact record, never from the downloaded file."""
    expected = (args.sha256 or '').removeprefix('sha256:')
    if not re.fullmatch('[a-f0-9]{64}', expected) or not args.run_id or not args.attempt:
        raise ValueError('supply GitHub artifact SHA-256, run ID and attempt')
    if not args.artifact.is_file() or args.artifact.stat().st_size > 1024 ** 2:
        raise ValueError('expected the original GitHub ZIP under 1 MiB')
    content = args.artifact.read_bytes()
    if sha256(content).hexdigest() != expected:
        raise ValueError('artifact differs from the GitHub digest')
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            files = archive.infolist()
            if (len(files) != 1 or files[0].filename != 'futures.jwe' or files[0].flag_bits & 1
                    or files[0].file_size > 700 * 1024):
                raise ValueError('unexpected artifact contents')
            encrypted = archive.read(files[0])
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
        raise ValueError('invalid encrypted artifact archive') from None
    try:
        body = json.loads(receiver('--open', encrypted))
    except (json.JSONDecodeError, UnicodeError):
        raise ValueError('invalid receipt encoding') from None
    if not isinstance(body, dict) or body.get('run_id') != args.run_id or body.get('attempt') != args.attempt:
        raise ValueError('artifact does not belong to this workflow attempt')
    receipt = {'artifact_sha256': expected, 'body': body}
    binance_portfolio.validate_origin(receipt)
    return encode(receipt)


def sync(args, config, command):
    if not args.artifact and (args.sha256 or args.run_id or args.attempt):
        raise ValueError('provide run details together with --artifact')
    if (args.setup_keychain or args.keychain_status or args.prepare_keychain or args.refresh_keychain
            or args.authorize_reader or args.adopt_reader):
        from local_futures import manage
        return manage(args, config, command)
    if args.recipient:
        return receiver('--recipient').decode('ascii').strip()
    folder = Path(config['docker_service']['fact_bridge_dir']) / 'binance-portfolio'
    if folder.is_symlink():
        raise ValueError('unexpected fact bridge link')
    blobs = Blobs(folder)
    if folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        raise ValueError('the portfolio bridge must be private to the current user')
    if args.resume:
        digest = args.resume
        receipt = json.loads(blobs.get(digest))
        if (isinstance(receipt, dict) and receipt.get('binding') == 'ON_DEMAND'
                and isinstance(receipt.get('body'), dict)):
            from local_futures import import_on_demand
            return json.dumps(import_on_demand(command, digest, receipt['body']), ensure_ascii=False)
    else:
        digest = blobs.put(verified_receipt(args))
    request = {'method': 'trading.import_portfolio_accounts', 'params': {'receipt': digest},
               'operation_id': 'binance-portfolio:' + digest}
    reply = subprocess.run(command, input=encode(request), capture_output=True)
    try:
        result = json.loads(reply.stdout)
    except (json.JSONDecodeError, UnicodeError):
        result = {}
    if not result.get('ok'):
        # The bridge is immutable. Retrying a known digest never requires another hosted run.
        error = 'import failed, check the local service and original account identity'
        if result.get('message') == 'the Binance main account identity does not match':
            error = result['message']
        raise ValueError(error + ' (receipt ' + digest + ')')
    return json.dumps(result['result'], ensure_ascii=False)
