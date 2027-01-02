#!/usr/bin/env python3
"""Install immutable code releases and pin execution/recovery to one version.

Mutable data stays on the configured node. Installing code never updates
business records. Explicit account imports use the original Docker writer.
"""
from __future__ import annotations
import argparse
import ast
from contextlib import ExitStack, contextmanager, suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False, encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write('\n'); handle.flush(); os.fsync(handle.fileno())
        temporary = Path(handle.name)
    os.replace(str(temporary), str(path))


def node(path):
    config = read(path)
    if config.get('schema') != 'BTC_NODE_CONFIG_V1':
        raise ValueError('expected BTC_NODE_CONFIG_V1')
    for key in ('project_dir', 'release_root', 'python'):
        if not Path(config[key]).is_absolute():
            raise ValueError(key + ' must be an absolute node path')
    config['_path'] = str(Path(path).resolve())
    return config


@contextmanager
def locked(config):
    root = Path(config['release_root'])
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.release.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield root


def identity(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def record_path(root, kind, value):
    return root / kind / (identity(value) + '.json')


def version_dir(root, revision):
    if len(revision) != 40 or any(c not in '0123456789abcdef' for c in revision):
        raise ValueError('release must identify an exact Git commit')
    return root / 'releases' / revision


def manifest_files(required):
    files = required['files']
    entries = {'export-manifest.json', 'scripts/release.py', 'skill/btc-core-strategy/SKILL.md',
               'project-methods/AGENTS.md', 'tasks/hourly.md'}
    if not isinstance(files, list) or not all(isinstance(name, str) for name in files) or not entries.issubset(files):
        raise ValueError('release source manifest is missing its runtime or method entries')
    if len(files) != len(set(files)) or any(Path(name).is_absolute() or '..' in Path(name).parts for name in files):
        raise ValueError('release source manifest has duplicate or unsafe entries')
    return files


def check_sources(path):
    """Use the same source contract during installation and later entry."""
    root = path.resolve()
    required = read(path / 'export-manifest.json')
    files = manifest_files(required)
    for name in files:
        relative = Path(name)
        source = path / relative
        if (relative.is_absolute() or '..' in relative.parts or not source.is_file()
                or source.is_symlink() or root not in source.resolve().parents):
            raise ValueError('missing or unsafe release source: ' + name)
    return required


def check_candidate_contract(path, contract):
    """Check candidate declarations without executing a service on the host."""
    for module, fields in (('trading_decisions', {'MARKET_METHOD': 'market_method',
                                                   'ALLOCATION_METHOD': 'allocation_method'}),
                           ('backup', {'FORMAT': 'recovery'}), ('schema', {'VERSION': 'node_schema'})):
        source = path / 'service' / 'btc_node' / (module + '.py')
        declared = {item.targets[0].id: item.value.value for item in ast.parse(source.read_bytes()).body
                    if isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name)
                    and isinstance(item.value, ast.Constant)}
        for key, field in fields.items():
            if key not in declared or contract.get(field) != declared[key]:
                raise ValueError('export-manifest content_contract.' + field + ' differs from ' + module + '.' + key)


def check_release(path):
    metadata = read(path / 'RELEASE.json')
    if metadata['commit'] != path.name or metadata['data_schema'] != 'BTC_NODE_DIRECT':
        raise ValueError('release identity or data compatibility mismatch')
    contract = check_sources(path)['content_contract']
    if contract.get('node_schema') != 2 or contract != metadata.get('content_contract'):
        raise ValueError('select a release matching the active trading contract')
    return metadata


def selected(root):
    target = (root / 'current').resolve(strict=True)
    if target.parent != (root / 'releases').resolve():
        raise ValueError('current must point to an installed release')
    version_dir(root, target.name)
    return target


def current(root):
    target = selected(root)
    check_release(target)
    return target


def activate(config, revision):
    with locked(config) as root:
        target = version_dir(root, revision)
        metadata = check_release(target)
        service_status = installed_service_status(config)
        sources = (service_status.get('trading') or {}).get('service_sources') or {}
        if (service_status.get('schema') != metadata['content_contract']['node_schema'] or not sources
                or any(Path(name).name != name or hashlib.sha256(
                    (target / 'service/btc_node' / name).read_bytes()).hexdigest() != observed
                       for name, observed in sources.items())):
            raise ValueError('the running service does not match the candidate trading operations')
        if (service_status.get('writer') or {}).get('owner') != 'DOCKER' or service_status['pending_operations']:
            raise ValueError('current writer ownership or an unfinished operation must be reconciled before switching')
        previous = selected(root).name if (root / 'current').exists() else None
        if previous == revision:
            activation = read(root / 'activation.json') if (root / 'activation.json').exists() else {}
            return {'status': 'ACTIVE', 'commit': revision, 'release': str(target),
                    'previous': activation.get('previous') if activation.get('commit') == revision else None}
        active = [read(p) for p in (root / 'runs').glob('*.json') if read(p).get('status') == 'ACTIVE']
        if active:
            write(root / 'pending.json', {'commit': revision, 'status': 'WAITING_FOR_RUN_GAP'})
            return {'status': 'WAITING_FOR_RUN_GAP', 'commit': revision, 'active_runs': len(active)}
        link = root / ('.current-' + revision)
        if link.is_symlink():
            link.unlink()
        link.symlink_to(target)
        os.replace(str(link), str(root / 'current'))
        write(root / 'activation.json', {'commit': revision, 'previous': previous,
              'activated_at': datetime.now(timezone.utc).isoformat()})
        if (root / 'pending.json').exists():
            (root / 'pending.json').unlink()
        return {'status': 'ACTIVE', 'commit': revision, 'previous': previous, 'release': str(target)}


def install(config, source, ref='HEAD', *, activate_after=True):
    source = Path(source).resolve()
    revision = subprocess.check_output(['git', '-C', str(source), 'rev-parse', ref + '^{commit}'], text=True).strip()
    with locked(config) as root:
        destination = version_dir(root, revision)
        installed = destination.exists()
        if installed:
            check_release(destination)
    if not installed:
        # Validation must not hold the lease lock used by ordinary enter/finish.
        # Each installer owns its workspace; only a complete source package can be
        # atomically published under the short shared lock below.
        releases = root / 'releases'; releases.mkdir(exist_ok=True)
        workspace = Path(tempfile.mkdtemp(prefix='.install-', dir=releases)).resolve()
        stage = workspace / revision
        stage.mkdir()
        try:
            manifest = json.loads(subprocess.check_output(
                ['git', '-C', str(source), 'show', revision + ':export-manifest.json'], text=True))
            files = manifest_files(manifest)
            archive = workspace / 'source.tar'
            with archive.open('wb') as output:
                subprocess.run(['git', '--literal-pathspecs', '-C', str(source), 'archive', revision, '--', *files], stdout=output, check=True)
            with tarfile.open(archive) as package:
                exported = set()
                for member in package.getmembers():
                    relative = Path(member.name)
                    if relative.is_absolute() or '..' in relative.parts or member.issym() or member.islnk():
                        raise ValueError('release archive must contain only relative regular sources')
                    if member.isfile():
                        if member.name not in files or member.name in exported:
                            raise ValueError('release archive differs from its source manifest')
                        exported.add(member.name)
                    elif not member.isdir():
                        raise ValueError('release archive must contain only relative regular sources')
                if exported != set(files):
                    raise ValueError('release archive is missing declared sources')
                package.extractall(stage)
            archive.unlink()
            required = check_sources(stage)
            check_candidate_contract(stage, required['content_contract'])
            # Behavior regression belongs to the candidate's temporary validation,
            # not to the permanent package or the runtime admission contract.
            syntax_check = ('import ast,sys; from pathlib import Path; '
                            '[ast.parse(Path(p).read_bytes(), filename=p) for p in sys.argv[1:]]')
            subprocess.run([config['python'], '-B', '-c', syntax_check,
                            *(name for name in files if name.endswith('.py'))], cwd=stage, check=True)
            if required.get('entrypoint') != 'trading' or required.get('content_contract', {}).get('node_schema') != 2:
                raise ValueError('only current trading releases may be published')
            write(stage / 'RELEASE.json', {'commit': revision, 'data_schema': 'BTC_NODE_DIRECT',
                  'content_contract': required['content_contract'],
                  'source_validation': 'MANIFEST_AND_PYTHON_SYNTAX',
                  'python': config['python'], 'repository': 'york6668/btc-core-strategy'})
            with locked(config) as root:
                check_release(stage)
                destination = version_dir(root, revision)
                if destination.exists():
                    # Another installer may have published this exact commit.
                    # Validate and reuse it; never replace its immutable tree.
                    check_release(destination)
                else:
                    os.rename(str(stage), str(destination))
        finally:
            if workspace.exists():
                shutil.rmtree(workspace)
    return activate(config, revision) if activate_after else {'status': 'STAGED', 'commit': revision}


def enter(config, run_id, context=None):
    with locked(config) as root:
        run_file = record_path(root, 'runs', run_id)
        action = 'START_NEW_RUN'
        if run_file.exists():
            run = read(run_file)
            if run['run_id'] != run_id:
                raise ValueError('run identity mismatch')
            if context and run.get('resume_context') != context:
                raise ValueError('a pinned run cannot change recovery context')
            if run.get('status') == 'FINISHED':
                # A repeated trigger is not a new execution. Keep the original
                # terminal bytes, even after activation of a newer release.
                return dict(run, entry_action='RETURN_FINISHED_RUN')
            if run.get('status') != 'ACTIVE':
                raise ValueError('unknown run state; inspect the original run')
            action = 'RESUME_ORIGINAL_RUN'
        else:
            if context:
                bound = read(record_path(root, 'contexts', context))
                if bound['context'] != context:
                    raise ValueError('recovery context mismatch')
                release = current(root)
                if effective_commit(bound) != release.name:
                    raise ValueError('the old recovery context cannot reactivate retired trading rules')
            else:
                release = current(root)
            run = {'run_id': run_id, 'commit': release.name, 'resume_context': context,
                   'started_at': datetime.now(timezone.utc).isoformat()}
        release = version_dir(root, run['commit'])
        check_release(release)
        # A finished run returned above is read-only reuse. Every new/resumed
        # execution on an adopted node checks the shared native anomaly latch.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/btc-core-strategy/scripts'))
        from native_usage import require_admission
        admission = require_admission(config)
        native_context = admission.get('native_context')
        if native_context is not None:
            # Preserve original registration and append only genuinely new
            # native execution identities when an existing run is resumed.
            contexts = run.setdefault('native_contexts', [])
            if native_context not in contexts:
                contexts.append(native_context)
        run.update(status='ACTIVE', release=str(release), node_config=config['_path'],
                   node_path_binding={'release_root': str(Path(config['release_root'])),
                                      'resolved_release_root': str(Path(config['release_root']).resolve())},
                   skill=str(release / 'skill/btc-core-strategy/SKILL.md'),
                   task=str(release / 'tasks/hourly.md'),
                   methods=str(release / 'project-methods'), project_dir=config['project_dir'],
                   python=config['python'], environment={
                       'BTC_RELEASE': str(release), 'BTC_PROJECT': config['project_dir'],
                       'BTC_NODE_CONFIG': config['_path'], 'BTC_PYTHON': config['python'],
                   })
        write(run_file, run)
        return dict(run, entry_action=action)


def native_entry(config):
    """Expose only this caller's registered identity. Admission still runs at enter."""
    if not config.get('codex_automations_db') or not os.environ.get('CODEX_THREAD_ID'):
        return None
    import sqlite3
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/btc-core-strategy/scripts'))
    from run_usage import current_native_scope
    try:
        scope = current_native_scope(config, os.environ['CODEX_THREAD_ID'])
    except (OSError, ValueError, sqlite3.Error):
        return None
    if scope['thread_id'] != scope['root_thread_id']:
        return None
    run_id = scope['root_thread_id']
    return {'run_id': run_id, 'automation_id': scope['automation_id'],
            'next': 'enter --run-id ' + run_id + ' --briefing --paged',
            'read': '已核本轮原生登记。直接按 next 进入，项目路径和同版方法均由入口返回，勿按启动目录推断。'
                    '首行 // @exec: {"yield_time_ms":90000,"max_output_tokens":32000}。'
                    '内层 yield_time_ms 30000、max_output_tokens 38000。会话未完成只取原会话完整输出。'
                    '若外层返回 cell_id，functions.wait 传 yield_time_ms 90000 和 max_tokens 32000，勿作一秒轮询或重做 enter。'
                    '只解析一次 JSON，核 e.run_id。已结束读 receipt_links。开始或恢复时只存 '
                    'store("pin",e.pin);store("adapter",e.adapter)。'
                    '只输出 text(Object.values(e.guidance).join("\\n\\n"))。按首尾页码逐段读完六份原文。'
                    '一次工具日志完整不保证模型看到中间内容。方法正文不入 store。'
                    '后续沿用上述首行并用 const h=await eval(load("adapter"))({tools,load,store}).client(load("pin"))。'}


def hourly_documents(release):
    refs = release / 'skill/btc-core-strategy/references'
    project = release / 'project-methods'
    return {'主任务': release / 'tasks/hourly.md', '策略': refs.parent / 'SKILL.md',
            '项目': project / 'AGENTS.md', '闭环': refs / 'closed-loop.md',
            '决定': refs / 'effective-decisions.md', '因子': project / '价值因子.md'}


def method_pages(guidance):
    """Partition static pinned text on line boundaries, independently of live diagnostics."""
    pages, page, size = [], [], 0
    # Entry shares the outer tool response with registration and execution
    # diagnostics. Its first call can still be at the host's smaller default.
    # A complete tool log is not proof that a long page reached the next
    # model turn. Keep later pages within the size of observed short reads.
    first, later = 35000, 40000
    for path, body in guidance.items():
        document = '【' + path + '】\n' + body + '\n'
        for line in document.splitlines(keepends=True):
            length = len(line.encode('utf-8'))
            if page and size + length > (first if not pages else later):
                # Prefer a nearby chapter boundary to slicing the instructions
                # in the middle of a decision. Leave short sections together.
                cut = len(page)
                tail = 0
                for i in range(len(page)-1, 0, -1):
                    tail += len(page[i].encode('utf-8'))
                    if tail > size // 5 or tail + length > later:
                        break
                    if page[i].startswith(('## ', '【')):
                        cut = i
                        break
                pages.append(''.join(page[:cut]))
                page = page[cut:]
                size = sum(len(s.encode('utf-8')) for s in page)
            page.append(line)
            size += length
    if page:
        pages.append(''.join(page))
    return pages


def method_page(pages, number):
    if not 1 <= number <= len(pages):
        raise ValueError('choose one of the pinned method pages')
    index = f'{number}/{len(pages)}'
    next_read = ('下一单元首行 // @exec: {"yield_time_ms":90000,"max_output_tokens":32000}。'
                 f"只输出 text(await h.guide('原文{number + 1}'))。"
                 if number < len(pages) else '六份原文至此结束。按需核缺页，已读全直接取数。')
    page = pages[number-1]
    titles = re.findall(r'(?m)^【([^】\n]+\.md)】$', page)
    contents = ('本页开始的原文有 ' + '、'.join(titles) + '。') if titles else ''
    return (f'## 入口原文 第{index}页\n{page}'
            f'【第{index}页结束】{contents}{next_read}')


def trading_guide(release, names):
    """Return only the requested original sections from this fixed release."""
    refs = release / 'skill/btc-core-strategy/references'
    documents = hourly_documents(release)
    files, selected = {}, {}
    # A targeted reread must resolve to the very same text used at entry.
    main = {'研判与个人决定', '报告、投递和下一轮', '历史复评和本轮反馈', '自主维护'}
    pages = None
    for name in dict.fromkeys(names):
        if page := re.fullmatch(r'原文([1-9][0-9]?)', name):
            if pages is None:
                pages = method_pages({str(p.relative_to(release)): p.read_text(encoding='utf-8')
                                      for p in documents.values()})
            selected[name] = method_page(pages, int(page[1]))
            continue
        document, qualified, heading = name.partition('/')
        if qualified and (document not in documents or not re.fullmatch(r'[\w、（） ，。-]{1,90}', heading)):
            raise ValueError('use a pinned document name and exact heading')
        path = documents.get(document, documents['主任务'] if name in main else
                             release / 'service/README.md' if name == '原生投递回执'
                             else refs / 'hourly-operations.md')
        if path not in files:
            files[path] = path.read_text(encoding='utf-8')
        text = files[path]
        if name in documents:
            selected[name] = text.strip()
            continue
        depth = 3 if name in ('市场字段', '产品估值', '周期核对', '原生投递回执',
                              '历史复评和本轮反馈', '自主维护', '个人决定的原件') else 2
        if name == '组合取舍与填报':
            depth = 4
        if qualified:
            depths = re.findall(r'(?m)^(#{2,3}) ' + re.escape(heading) + r'$', text)
            if len(depths) != 1:
                raise ValueError('missing or ambiguous pinned heading: ' + name)
            depth = len(depths[0])
        else:
            heading = name
        # Do not include a peer or the following parent when reading a subsection.
        sections = re.split(r'(?m)(?=^#{1,' + str(depth) + r'} )', text)
        matches = [s.strip() for s in sections if s.startswith('#' * depth + ' ' + heading + '\n')]
        if len(matches) != 1:
            raise ValueError('select one exact pinned heading from h.guide(): ' + name)
        selected[name] = matches[0]
    return selected


def native_adapter(result):
    """Pin the lazy reader to exactly the bytes inspected at entry."""
    scripts = Path(result['release']) / 'scripts'
    source = scripts / 'native_exec.js'
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    read = ('import hashlib,pathlib,sys; data=pathlib.Path(sys.argv[1]).read_bytes(); '
            'sys.exit("adapter changed") if hashlib.sha256(data).hexdigest()!=sys.argv[2] '
            'else sys.stdout.buffer.write(data)')
    meta = {k: result[k] for k in ('release', 'commit', 'run_id')}
    meta.update(sha256=digest, byte_length=len(data), length=len(data.decode('utf-8').encode('utf-16-le')) // 2,
                read=shlex.join([result['python'], '-I', '-B', '-c', read, str(source), digest]))
    loader = (scripts / 'native_entry.js').read_text(encoding='utf-8')
    return loader.rstrip() + '(' + json.dumps(meta) + ')'


def briefing(result, config=None, *, paged=False):
    """Hand over the actual pinned methods; never interpret their Markdown."""
    if result['entry_action'] == 'RETURN_FINISHED_RUN':
        return result
    release = Path(result['release'])
    paths = list(hourly_documents(release).values())
    guidance = {str(p.relative_to(release)): p.read_text(encoding='utf-8') for p in paths}
    # A resumed run may use an earlier client without the page selector.
    if paged and release.resolve() == Path(__file__).resolve().parents[1]:
        guidance = {'原文1': method_page(method_pages(guidance), 1)}
    if config and config.get('codex_automations_db') and result.get('native_contexts'):
        import sqlite3
        from run_usage import recent_execution
        try:
            diagnostic = recent_execution(config, result['run_id'])
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
            diagnostic = {'用量记录未取得': type(exc).__name__}
        if diagnostic:
            guidance['recent_execution'] = '原登记的近期执行统计，含关联工作。' + json.dumps(
                diagnostic, ensure_ascii=False, separators=(',', ':'))
    pin = {k: result[k] for k in ('release', 'run_id', 'commit', 'node_config',
                                   'project_dir', 'python', 'entry_action')}
    # Only the registration of the original hourly invocation can identify
    # its day. Neither a resumed client nor the eventual report sets it.
    automation = (config or {}).get('automation_id')
    times = {c.get('registered_ms') for c in result.get('native_contexts', ())
             if automation and c.get('automation_id') == automation and
             c.get('thread_id') == c.get('root_thread_id') == result['run_id']}
    if len(times) == 1 and result.get('started_at'):
        registered = times.pop()
        if type(registered) is int and 0 < registered <= datetime.fromisoformat(result['started_at']).timestamp() * 1000:
            pin['registered_ms'] = registered
    return {'run_id': result['run_id'], 'entry_action': result['entry_action'],
            'task': str(paths[0]), 'skill': str(paths[1]), 'methods': str(release / 'project-methods'),
            'pin': pin,
            'guidance': guidance,
            'adapter': native_adapter(result)}


def status(config):
    """Read execution pins without starting, repairing or inferring completion."""
    with locked(config) as root:
        active = []
        for path in sorted((root / 'runs').glob('*.json')):
            run = read(path)
            if run.get('status') != 'ACTIVE':
                continue
            if path != record_path(root, 'runs', run['run_id']):
                raise ValueError('stored run identity mismatch')
            release = version_dir(root, run['commit'])
            row = {key: run.get(key) for key in
                   ('run_id', 'commit', 'resume_context', 'started_at', 'status')}
            check_release(release)
            row.update(task=str(release / 'tasks/hourly.md'), run_material=None,
                       material_status='READ_ORIGINAL_NODE_CONTEXT', context_method='trading.public')
            active.append(row)
        selected = current(root)
        return {'current': str(selected), 'native_entry': native_entry(config),
                'task': str(selected / 'tasks/hourly.md'),
                'pending': read(root / 'pending.json') if (root / 'pending.json').exists() else None,
                'project_dir': config['project_dir'], 'node_config': config['_path'],
                'active_runs': sorted(active, key=lambda row: (row['started_at'] or '', row['run_id']))}


def bind(config, run_id, context):
    with locked(config) as root:
        run = read(record_path(root, 'runs', run_id))
        if run.get('status') != 'ACTIVE':
            raise ValueError('context binding requires an active pinned run')
        path = record_path(root, 'contexts', context)
        value = {'context': context, 'commit': run['commit'], 'origin_run': run_id}
        if path.exists() and effective_commit(read(path)) != run['commit']:
            raise ValueError('existing recovery context belongs to a different version')
        if not path.exists():
            write(path, value)
        return read(path)


def effective_commit(bound):
    return bound['commit']


def _completion_receipts(config, run):
    """Carry confirmed message references into the assistant's existing run receipt."""
    if not (config.get('docker_service') or {}).get('enabled'):
        return {}
    if config.get('codex_automations_db') and not any(
            item.get('thread_id') == os.environ.get('CODEX_THREAD_ID') and item.get('thread_id')
            for item in run.get('native_contexts', [])):
        return {'receipt_links_status': 'NO_NATIVE_CONTEXT'}
    request = {'method': 'trading.feedback', 'params': {'run_ref': run['run_id'], 'receipt_links': True}}
    try:
        process = subprocess.run(data_arguments(config, 'data'), input=json.dumps(request).encode(),
                                 capture_output=True, timeout=10, check=True)
        answer = json.loads(process.stdout)
        result = answer['result']
        if (answer['ok'] is True and isinstance(result, dict)
                and set(result) == {'receipt_links', 'unlinked_report_ids'}
                and all(isinstance(items, list) for items in result.values())):
            return {'receipt_links_status': 'READ', **result}
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        pass
    # Releasing a run does not require a working transport or imply delivery.
    return {'receipt_links_status': 'UNAVAILABLE'}


def _inspect_finished(config, run):
    # The observation is post-finish, idempotent and scoped to this native
    # run. A failed audit must never reopen trading or replay a delivery.
    if run.get('receipt_links_status') == 'NO_NATIVE_CONTEXT' or not config.get('automation_id'):
        return {'action': 'NO_REGISTERED_CONTEXT'}
    request = {'method': 'acceptance.inspect_run', 'params': {'run_ref': run['run_id']},
               'operation_id': 'acceptance:finished:' + run['run_id']}
    try:
        process = subprocess.run(data_arguments(config, 'data'), input=json.dumps(request).encode(),
                                 capture_output=True, timeout=20, check=True)
        result = json.loads(process.stdout)
        if result.get('ok') is True and (result.get('result') or {}).get('run_ref') == run['run_id']:
            return result['result']
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        pass
    return {'action': 'VERIFY_ORIGINAL_AUDIT', 'operation_id': request['operation_id']}


def finish(config, run_id):
    with locked(config) as root:
        path = record_path(root, 'runs', run_id)
        run = read(path)
        if run.get('run_id') != run_id or run.get('status') not in ('ACTIVE', 'FINISHED'):
            raise ValueError('invalid original run identity or state')
        from run_cache import decision_rework, release_completed, terminal
        completed_now = run['status'] == 'ACTIVE'
        if completed_now:
            run.update(_completion_receipts(config, run))
            try:
                rework = decision_rework(root, run)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                rework = {'incomplete': True}
            if rework:
                run['decision_rework'] = rework
            run.update(status='FINISHED', finished_at=datetime.now(timezone.utc).isoformat())
            write(path, terminal(run))
    try:
        cache = release_completed(config, run, locked, write)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
        # No repeated analysis or delivery on a host maintenance error.
        cache = {'state': 'CLEANUP_FAILED', 'error': type(exc).__name__}
    return {'run_id': run_id, 'status': 'FINISHED', 'commit': run['commit'],
            'host_cache': cache, 'finished_at': run.get('finished_at'),
            **({'inspection': _inspect_finished(config, run)} if completed_now else {}),
            **{k: run[k] for k in ('receipt_links_status', 'receipt_links', 'unlinked_report_ids') if k in run}}


def data_arguments(config, command):
    bridge = config.get('docker_service', {})
    if not bridge.get('enabled'):
        raise ValueError('Docker data service is not the active node writer')
    arguments = [bridge['binary'], 'compose', '-p', bridge['project'],
                 '--env-file', bridge['env_file'], '-f', bridge['compose_file']]
    for path in bridge.get('override_files', []):
        arguments += ['-f', path]
    arguments += ['exec', '-T', 'core', 'python', '-m', 'btc_node',
                  '--config', '/run/btc/settings.json', 'mcp' if command == 'mcp' else 'request']
    return arguments


def mcp_session(config):
    """Keep host stdio across idle core replacements. Each request crosses at most once."""
    def failure(identity, code, message):
        reply = {'jsonrpc': '2.0', 'id': identity, 'error': {'code': code, 'message': message}}
        return (json.dumps(reply, separators=(',', ':')) + '\n').encode()

    def validate(response, identity):
        if not response.endswith(b'\n'):
            raise EOFError
        reply = json.loads(response)
        if (not isinstance(reply, dict) or reply.get('jsonrpc') != '2.0'
                or type(reply.get('id')) is not type(identity) or reply.get('id') != identity
                or 'id' not in reply or ('result' in reply) == ('error' in reply)):
            raise ValueError('invalid MCP reply')

    worker = None
    with ExitStack() as session:
        for line in sys.stdin.buffer:
            try:
                request = json.loads(line)
            except ValueError:
                request = None
            if not isinstance(request, dict) or 'method' not in request:
                identity = request.get('id') if isinstance(request, dict) else None
                response = failure(identity, -32602, 'invalid method or arguments')
            elif 'id' not in request:
                # The node's stateless line adapter ignores notifications.
                del line, request
                continue
            else:
                sent = False
                try:
                    if worker is None or worker.poll() is not None:
                        session.close()
                        arguments = data_arguments(node(config['_path']), 'mcp')
                        worker = session.enter_context(subprocess.Popen(
                            arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE))
                    sent = True
                    worker.stdin.write(line if line.endswith(b'\n') else line + b'\n')
                    worker.stdin.flush()
                    response = worker.stdout.readline()
                    validate(response, request['id'])
                except (OSError, EOFError, ValueError, KeyError, TypeError):
                    # A failed write or lost reply may follow a committed action.
                    # Never reconnect and replay it, even for a read.
                    with suppress(BrokenPipeError):
                        session.close()
                    worker = None
                    message = ('BTC response lost. Effect unknown. Check the original operation before any new write.'
                               if sent else 'BTC service unavailable. Request not submitted.')
                    response = failure(request['id'], -32000, message)
            sys.stdout.buffer.write(response)
            sys.stdout.buffer.flush()
            del line, request, response


def data_service(config, command):
    if command == 'mcp':
        return mcp_session(config)
    arguments = data_arguments(config, command)
    os.execv(arguments[0], arguments)


def installed_service_status(config):
    response = subprocess.run(data_arguments(config, 'data'),
                              input=b'{"method":"status","params":{}}\n', capture_output=True, timeout=15)
    if response.returncode:
        raise ValueError('read the configured node service before switching the runtime')
    status = json.loads(response.stdout)
    if not status.get('ok'):
        raise ValueError('node service status unavailable')
    return status['result']


def read_frame():
    """One native input without shell arguments, command echo, or a mutable request file."""
    import io
    import select
    import termios
    import time
    import tty
    fd = sys.stdin.fileno()
    if not os.isatty(fd) or not sys.stdout.isatty():
        raise ValueError('use an isolated native terminal for one request')
    before = termios.tcgetattr(fd)
    data = bytearray()
    try:
        tty.setraw(fd)
        print('BTC_INPUT_READY', flush=True)
        until = time.monotonic() + 60
        while len(data) <= 8 * 1024 * 1024:
            left = until - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                raise ValueError('input not received before timeout')
            part = os.read(fd, 65536)
            if not part:
                raise ValueError('input ended before complete request')
            data.extend(part)
            if b'\n' in part:
                break
        if len(data) > 8 * 1024 * 1024 or not data.endswith(b'\n') or data.count(b'\n') != 1:
            raise ValueError('supply one complete JSON line within 8 MiB')
        return io.BytesIO(data)
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, before)


def terminal_receipt(result):
    """Page one reply in its original PTY. A continuation cannot submit a request."""
    import select
    import termios
    import tty
    encoded = json.dumps(result, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    # Stay within both the native byte ceiling and the per-read token limit.
    if len(encoded) <= 120000 or len(encoded.encode()) <= 480000:
        print(encoded, flush=True)
        return
    fd = sys.stdin.fileno()
    before = termios.tcgetattr(fd)
    width = 120000
    pages = (len(encoded) + width - 1) // width
    try:
        tty.setraw(fd)
        for n, start in enumerate(range(0, len(encoded), width), 1):
            if n > 1:
                expected = f'NEXT {n}\n'.encode()
                token = bytearray()
                while len(token) < len(expected):
                    if not select.select([fd], [], [], 120)[0]:
                        raise TimeoutError('receipt continuation timeout')
                    part = os.read(fd, len(expected) - len(token))
                    if not part:
                        raise ValueError('receipt channel closed')
                    token.extend(part)
                if token != expected:
                    raise ValueError('invalid receipt continuation')
            print(f'BTC_PAGE {n}/{pages}\n{encoded[start:start + width]}', flush=True)
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, before)


def day_request(config, run_id):
    """Read or attest one prior day. No general request proxy or caller-supplied evidence."""
    value = json.load(read_frame())
    args = value.get('params', {})
    day = args.get('day')
    deciding = value.get('method') == 'acceptance.record'
    if (not isinstance(day, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', day)
            or not ((deciding and set(args) == {'day','revision','checks'}
                     and set(value) == {'method','params','operation_id'}
                     and value['operation_id'] == f'acceptance:day:{run_id}:{day}')
                    or (value.get('method') == 'acceptance.window'
                        and set(args) == {'day'} and set(value) == {'method','params'}))):
        raise ValueError('request one outstanding whole day')
    release = Path(__file__).resolve().parents[1]
    with locked(config) as root:
        pin = read(record_path(root, 'runs', run_id))
    if (pin.get('run_id') != run_id or pin.get('status') != 'FINISHED' or not pin.get('finished_at')
            or pin.get('commit') != release.name):
        return {'ok':False, 'error':'NOT_SUBMITTED', 'message':'verify the later completed run'}
    sys.path.insert(0, str(release / 'service'))
    from node_pipeline import day_packet
    from btc_node.acceptance import _trigger_ms, JST
    from datetime import datetime
    trigger = _trigger_ms(pin, run_id, config.get('automation_id'))
    if not trigger or day >= datetime.fromtimestamp(trigger / 1000, JST).date().isoformat():
        return {'ok':False, 'error':'NOT_SUBMITTED', 'message':'wait for a later registration date'}
    packet, review = day_packet(config, day, pin)
    if not deciding:
        return {'ok':True, 'result':packet}
    if review['revision'] != args['revision']:
        # This check runs before the only service write below. Do not grant
        # this disposition to a service rejection or an ambiguous write.
        return {'ok': False, 'error': 'DAILY_EVIDENCE_CHANGED', 'effect': 'NOT_SUBMITTED',
                'operation_id': value['operation_id'], 'stale_revision': args['revision'],
                'message': '日审依据已变，未发起登记。用 h.day() 读新版本，重核九项后再签署。'}
    args.pop('revision')
    args['review'] = review
    process = subprocess.run(data_arguments(config, 'data'), input=json.dumps(value).encode(),
                             capture_output=True, timeout=30)
    from node_bridge import decode_node_response
    return decode_node_response(process, value['operation_id'])


def verify_scope_request(config, run_id):
    """One post-finish acceptance operation. No trading requests or report access."""
    value = json.load(read_frame())
    args = value.get('params', {})
    index = args.get('defect_index')
    if (set(value) != {'method', 'params', 'operation_id'} or value['method'] != 'acceptance.verify_scope'
            or set(args) != {'run_ref', 'defect_index', 'scope', 'reason'} or type(index) is not int or index < 0
            or args['run_ref'] != run_id or value['operation_id'] != f'acceptance:scope:{run_id}:{index}'):
        raise ValueError('one original completed observation and one outstanding review required')
    with locked(config) as root:
        record = read(record_path(root, 'runs', run_id))
        if (record.get('run_id') != run_id or record.get('status') != 'FINISHED'
                or record.get('commit') != Path(__file__).resolve().parents[1].name):
            return {'ok': False, 'error': 'NOT_SUBMITTED', 'message': 'verify the original completed run'}
    process = subprocess.run(data_arguments(config, 'data'), input=json.dumps(value).encode(),
                             capture_output=True, timeout=25)
    from node_bridge import decode_node_response
    return decode_node_response(process, value['operation_id'])


def trading_request(config, run_id, *, terminal=False):
    from trading_client import FinishedRun, request
    stream = read_frame() if terminal else sys.stdin.buffer
    try:
        return request(config, run_id, data_arguments(config, 'data'), stream)
    except FinishedRun as closed:
        return {'ok': False, 'error': 'FINISHED_RUN', 'effect': 'NOT_SUBMITTED', 'message': str(closed)}


def active_trading_caller(config, thread):
    """Keep a live hourly execution and its researchers out of the browser receiver."""
    if not thread:
        return False
    with locked(config) as root:
        active = {context['thread_id'] for path in (root / 'runs').glob('*.json')
                  if (run := read(path)).get('status') == 'ACTIVE'
                  for context in run.get('native_contexts', ())}
    if not active or thread in active:
        return thread in active
    from run_usage import native_threads, usage_database
    _, parents = native_threads(usage_database(configured=config.get('codex_state_db')))
    seen = set()
    while thread in parents and thread not in seen:
        seen.add(thread)
        thread = parents[thread]
        if thread in active:
            return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--node-config', required=True)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('install'); p.add_argument('--source', required=True); p.add_argument('--ref', default='HEAD'); p.add_argument('--stage-only', action='store_true')
    p = sub.add_parser('activate'); p.add_argument('commit')
    p = sub.add_parser('enter'); p.add_argument('--run-id', required=True); p.add_argument('--resume-context')
    p.add_argument('--briefing', action='store_true', help='include pinned hourly methods and native adapter')
    p.add_argument('--paged', action='store_true', help='show the first page of pinned methods and the next lookup')
    p = sub.add_parser('bind-context'); p.add_argument('--run-id', required=True); p.add_argument('--context', required=True)
    p = sub.add_parser('finish'); p.add_argument('--run-id', required=True)
    for name in ('cache-preview', 'cache-apply'):
        p = sub.add_parser(name)
        p.add_argument('--manifest', type=Path, required=True)
        if name == 'cache-apply':
            p.add_argument('--approved-sha256', required=True)
        else:
            p.add_argument('--exclude-manifest', type=Path, action='append', default=[],
                           help='omit identical entries already listed in a fixed host preview')
    sub.add_parser('status')
    sub.add_parser('trading-fields', help='read the pinned native client request shapes').add_argument('names', nargs='*')
    sub.add_parser('trading-guide', help='read named sections from the pinned release').add_argument('names', nargs='+')
    sub.add_parser('data', help='Read one service JSON request from stdin')
    sub.add_parser('mcp', help='Project data tools over stdio')
    portfolio = sub.add_parser('portfolio-sync', help='Configure local read-only Binance checks or receive a manual check')
    source = portfolio.add_mutually_exclusive_group(required=True)
    source.add_argument('--recipient', action='store_true', help='create or reuse the Mac receiver and print its public address')
    source.add_argument('--artifact', type=Path, help='original GitHub ZIP from the reviewed owner-run main workflow')
    source.add_argument('--resume', help='resume a previously authenticated local receipt by digest')
    source.add_argument('--prepare-keychain', action='store_true', help='build the local signed reader without credentials')
    source.add_argument('--keychain-status', action='store_true', help='check local availability without network or prompts')
    source.add_argument('--adopt-reader', action='store_true', help='verify and switch to an already authorized reader without prompts')
    source.add_argument('--authorize-reader', action='store_true', help='personally confirm macOS access to the existing read-only item after a collector upgrade')
    source.add_argument('--setup-keychain', action='store_true', help='verify in the Mac secure dialog before enrolling')
    source.add_argument('--refresh-keychain', action='store_true', help='read enrolled main-account scopes into Docker without a trading run')
    portfolio.add_argument('--sha256', help='independent digest from the GitHub Actions artifact record')
    portfolio.add_argument('--run-id', help='GitHub run ID of the successful manual check')
    portfolio.add_argument('--attempt', help='GitHub run attempt for the artifact')
    web = sub.add_parser('web-sync', help='Receive scoped major-risk evidence after the original hourly run has finished')
    web.add_argument('--trades', type=Path, help='original futures trade CSV or ZIP from the same browser account')
    web.add_argument('--positions', type=Path, help='matching Binance position history export')
    web.add_argument('--orders', type=Path, help='Binance order history export, alone or with matching trades')
    for option in ('spot-trades', 'bot-trades', 'account-activity', 'convert-orders', 'recurring-orders', 'earn-reward-export', 'rwusd-redemptions'):
        web.add_argument('--' + option, type=Path, help='matching original main-account Binance CSV or ZIP')
    web.add_argument('--status', action='store_true', help='inspect the last completed web coverage')
    web.add_argument('--resume', help='retry a previously captured receipt digest')
    sub.add_parser('review-day', help='review one complete JST day after finish').add_argument('--run-id', required=True)
    sub.add_parser('verify-scope', help='verify one observed post-finish scope').add_argument('--run-id', required=True)
    p = sub.add_parser('trading', help='Run one closed-loop operation from an entered native run')
    p.add_argument('--run-id', required=True)
    p.add_argument('--terminal', action='store_true', help='accept one request via native terminal without echo')
    args = parser.parse_args(); config = node(args.node_config)
    if args.command == 'trading-guide':
        print(json.dumps(trading_guide(Path(__file__).resolve().parents[1], args.names), ensure_ascii=False))
        return 0
    if args.command == 'trading-fields':
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'service'))
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/btc-core-strategy/scripts'))
        from trading_client import native_fields
        native_specs = native_fields()
        if not args.names:
            print(json.dumps(sorted(native_specs)))
            return 0
        specs = {}
        for name in dict.fromkeys(args.names):
            if name not in native_specs:
                continue
            fields, required = native_specs[name]
            specs[name] = {'required': required, 'fields': fields}
        unknown = set(args.names) - native_specs.keys()
        if unknown:
            # Report the miss as before. Return the other requested methods in
            # this same pinned lookup, never resolve an ambiguous field as a method.
            matches = {k: [n for n, (fields, _) in native_specs.items() if k in fields] for k in sorted(unknown)}
            result = {'unknown': matches, 'methods': sorted(native_specs)}
            if specs:
                result['definitions'] = specs
            print(json.dumps(result, ensure_ascii=False, separators=(',', ':')))
            return 2
        print(json.dumps(specs, ensure_ascii=False, separators=(',', ':')))
        return 0
    if args.command in {'data', 'mcp'}:
        data_service(config, args.command)
        return
    if args.command == 'portfolio-sync':
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'service'))
        from portfolio_sync import sync
        try:
            local = args.recipient or args.prepare_keychain or args.keychain_status
            print(sync(args, config, None if local else data_arguments(config, 'data')))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(str(error) if isinstance(error, ValueError) else 'Check the local receiver, Node and Docker service.',
                  file=sys.stderr)
            return 1
        return 0
    if args.command == 'web-sync':
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/btc-core-strategy/scripts'))
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'service'))
        from binance_web import receive, FINANCE_FILES
        if args.status:
            response = subprocess.run(data_arguments(config, 'data'), input=b'{"method":"trading.web_sync_status","params":{}}', capture_output=True)
            print(response.stdout.decode().strip())
            return response.returncode
        if not args.resume and active_trading_caller(config, os.environ.get('CODEX_THREAD_ID')):
            raise ValueError('本轮只用原生资料。先独立完成风险处置和报告，不在小时任务中启动网页接收。')
        result = receive(config, data_arguments(config, 'data'), trade_file=args.trades, position_file=args.positions,
                         order_file=args.orders, resume=args.resume,
                         finance_files={name:getattr(args, name) for name in FINANCE_FILES})
        print(json.dumps(result, ensure_ascii=False))
        return 1 if 'error' in result else 0
    if args.command in ('verify-scope','review-day'):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/btc-core-strategy/scripts'))
        handler = verify_scope_request if args.command == 'verify-scope' else day_request
        result = handler(config, args.run_id)
        terminal_receipt(result)
        return 0 if result.get('ok') else 1
    if args.command == 'trading':
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/btc-core-strategy/scripts'))
        result = trading_request(config, args.run_id, terminal=args.terminal)
        if args.terminal:
            terminal_receipt(result)
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get('ok') else 1
    if args.command == 'install':
        result = install(config, args.source, args.ref, activate_after=not args.stage_only)
    elif args.command == 'activate':
        result = activate(config, args.commit)
    elif args.command == 'enter':
        result = enter(config, args.run_id, args.resume_context)
        if args.briefing or args.paged:
            result = briefing(result, config, paged=args.paged)
    elif args.command == 'bind-context':
        result = bind(config, args.run_id, args.context)
    elif args.command == 'finish':
        result = finish(config, args.run_id)
    elif args.command in ('cache-preview', 'cache-apply'):
        from run_cache import manage
        result = manage(config, args.manifest, locked, write, approved=getattr(args, 'approved_sha256', None),
                        excluding=getattr(args, 'exclude_manifest', ()))
    else:
        result = status(config)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    raise SystemExit(main())
