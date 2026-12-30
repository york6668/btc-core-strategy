"""Native response verification and immutable fact generations for the current Docker service."""
from __future__ import annotations

import hashlib
import json
import os
import uuid


class NodeTransportError(ValueError):
    """Safe evidence about this client invocation, never a remote retry decision."""

    def __init__(self, reason, *, operation_id=None, process=None, error=None, stage=None):
        diagnostic = {'stage': stage or ('PROCESS_START' if error is not None else 'CLIENT_RESPONSE'),
                      'operation_id': operation_id, 'effect': 'UNKNOWN', 'reason': reason}
        if error is not None:
            diagnostic.update(error_type=type(error).__name__, errno=getattr(error, 'errno', None))
        if process is not None:
            diagnostic['child_exit_code'] = process.returncode
            for name in ('stdout', 'stderr'):
                value = getattr(process, name, '') or ''
                data = value.encode('utf-8') if isinstance(value, str) else value
                diagnostic[name + '_bytes'] = len(data)
                diagnostic[name + '_sha256'] = hashlib.sha256(data).hexdigest()
            stderr = process.stderr or ''
            if isinstance(stderr, bytes):
                stderr = stderr.decode('utf-8', errors='replace')
            diagnostic['stderr_class'] = (
                'DOCKER_UNIX_SOCKET_PERMISSION_DIAGNOSTIC'
                if 'permission denied while trying to connect to the docker API at unix://' in stderr
                else 'CLIENT_DIAGNOSTIC_PRESENT' if stderr else 'NO_CLIENT_DIAGNOSTIC')
        self.diagnostic = diagnostic
        # Do not copy stderr, argv, environment or payload into errors: they may
        # contain credentials. A CLI permission message is not proof of its cause.
        super().__init__('node transport outcome unknown: ' + json.dumps(diagnostic, sort_keys=True))


def decode_node_response(process, operation_id=None):
    """Require both a successful client exit and an explicit node success."""
    try:
        response = json.loads(process.stdout)
    except (TypeError, ValueError):
        raise NodeTransportError('INVALID_JSON', operation_id=operation_id, process=process) from None
    if not isinstance(response, dict) or type(response.get('ok')) is not bool:
        raise NodeTransportError('INVALID_ENVELOPE', operation_id=operation_id, process=process)
    if response['ok']:
        if type(process.returncode) is not int or process.returncode != 0:
            raise NodeTransportError('CLIENT_EXIT_NOT_SUCCESSFUL', operation_id=operation_id, process=process)
        if 'result' not in response:
            raise NodeTransportError('MISSING_RESULT', operation_id=operation_id, process=process)
    # An explicit application rejection remains a rejection even if its CLI
    # exits nonzero. It cannot become a success or authorize another operation.
    return response


def sync_facts(project, directory, *, allow_missing=False, policy_only=False):
    """Atomically expose a frozen generation; original files remain authority."""
    names = ('投资方式与执行偏好.json', '资产配置.md', '纠正记录.md')
    if not policy_only:
        names += ('操作记录.md',)
    def current_file(name):
        try:
            return (project / name).read_bytes()
        except FileNotFoundError:
            if not allow_missing:
                raise
            return None

    contents = {name: current_file(name) for name in names}
    contents = {name: value for name, value in contents.items() if value is not None}
    hashes = {name: hashlib.sha256(value).hexdigest() for name,value in contents.items()}
    generation = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    target = directory / generation
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, value in contents.items():
        path = target / name
        if path.exists() and path.read_bytes() != value:
            raise ValueError('confirmed fact generation changed')
        if not path.exists():
            with path.open('xb') as handle:
                handle.write(value); handle.flush(); os.fsync(handle.fileno())
    if any(current_file(name) != contents.get(name) for name in names):
        raise ValueError('confirmed files changed during native capture; retry')
    link = directory / ('policy-current' if policy_only else 'current')
    if policy_only and link.is_symlink() and os.readlink(link) == generation:
        return hashes
    temporary = directory / ('.current-' + uuid.uuid4().hex)
    temporary.symlink_to(generation, target_is_directory=True)
    os.replace(temporary, link)
    return hashes
