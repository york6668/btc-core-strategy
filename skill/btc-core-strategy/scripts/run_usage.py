#!/usr/bin/env python3
"""Read runtime usage and optionally update its existing defect; never estimate quota charges."""
import argparse
import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import json
import re
from pathlib import Path
import sqlite3
import subprocess
import time
from collections import Counter
from statistics import median

FIELDS = ('input_tokens', 'cached_input_tokens', 'output_tokens')
CALL_COUNTS = ('model_roundtrips', 'tool_calls', 'wait_calls', 'short_wait_calls',
               'short_exec_calls', 'short_exec_yields', 'cut_calls',
               'failed_calls', 'not_submitted_calls', 'rejected_calls', 'unknown_calls')
ORDINARY_MEDIAN_TARGET = 14


_STAGE = re.compile(
    r'^(?:Error: )?(?:trading\.)?(public|market|portfolio_decision|decision|hedge_advice|'
    r'assess_feedback|review|preview_report|report|personal|pricing|book_quote|feedback|'
    r'begin_delivery|record_delivery|notification)\s+(NOT_SUBMITTED|REJECTED|UNKNOWN)\b')


_DRAFT_PROMPT = re.compile(
    r"草稿已保留。取 const d=await h\.unsubmitted\('[A-Za-z0-9_-]{1,64}'(?:,'(market|hedge|portfolio)')?\)，"
    r"先读 d\.validation 和 d\.missing_fields。如 d\.action 为 REASSESS 按新证据重评，否则"
    r"(?:核 d\.focus 成员下标、持仓名和观测键，|核缺失字段的原件，|核 d\.options、原始盘口和有效期，按实测)?"
    r"修订 d\.body，再用新标签交 h\.(marketAndPersonal|hedge|portfolio(?:AndChecks)?)。(.+)")
_DRAFT_METHODS = {'market': ('market', 'marketAndPersonal'), 'hedge_advice': ('hedge', 'hedgeAndReviews'),
                  'portfolio_decision': ('portfolio', 'portfolioAndChecks')}


def _draft_validation(method, detail):
    """Only remove a recognized retry instruction for the same decision stage."""
    if method not in _DRAFT_METHODS or not (match := _DRAFT_PROMPT.fullmatch(detail)):
        return
    stage, target, validation = match.groups()
    name, combined = _DRAFT_METHODS[method]
    if (stage or 'portfolio') == name and target in (name, combined):
        return validation


def _diagnostic(signature):
    """Classify actual failures before clipping. Keep labels and account keys out of the summary."""
    if signature.startswith('Error: choose an exact heading:'):
        return 'Error: choose an exact heading'
    stage = _STAGE.match(signature)
    if stage and signature.startswith('Error: '):
        method, state = stage.groups()
        detail = signature[stage.end():].strip()
        # A retained draft can be retried under a new label. Its exact
        # validation, not the recovery instructions, identifies the cause.
        if state == 'NOT_SUBMITTED':
            detail = _draft_validation(method, detail) or detail
        hints = [name for name in ('same_spot_reason', 'account_effect', 'tested', 'gap',
                                   'returns_pct', 'release_case', 'price_basis', 'case_basis', 'risk_cash',
                                   'fund_flow', 'change_summary', '未说明待核的具体事件') if name in detail]
        if re.search(r'NoneType.*(subscriptable|attribute|iterable)', detail):
            hints.append('NULL_FIELD')
        if method == 'feedback' and state == 'NOT_SUBMITTED' and 'h.checks(' in detail:
            hints.append('CHECK_OPTIONS')
        if method == 'portfolio_decision' and '共用' in detail:
            hints.append('共用')
        return ' '.join([f'trading.{method}', state, *hints, hashlib.sha256(detail.encode()).hexdigest()[:16]])
    # Keep different subjects distinct even in a nested parser exception.
    return re.sub(r'\bbasket-[A-Za-z0-9_-]+',
                  lambda m: 'scope_' + hashlib.sha256(m[0].encode()).hexdigest()[:16], signature)[:220]


def _client_rejection(item, methods, thread_id):
    """Recognize the native client envelopes that can be returned after a caught error."""
    if not methods or not thread_id:
        return
    if 'btc' in methods:
        # A future fixed interval is a client refusal, never a public read.
        # Some cells return the caught error in one field beside other work.
        if isinstance(item, dict) and ('exit_code' in item or 'isError' in item):
            return
        parts = item.values() if isinstance(item, dict) else (item,)
        for part in parts:
            if isinstance(part, str) and re.fullmatch(
                    r'Error: public NOT_SUBMITTED 指定时段未闭合，原终点 [0-9T:Z.+-]+，当前 [0-9T:Z.+-]+。'
                    r'尚未取证。原终点前不要重试，先处理独立事项。非固定对照用 h\.btc\(\{step_seconds,count,venues\}\)。', part):
                return 'trading.public NOT_SUBMITTED INVALID_BTC_WINDOW'
    if isinstance(item, str) and (error := _STAGE.match(item)):
        method, state = error.groups()
        if (state == 'NOT_SUBMITTED' and method in _DRAFT_METHODS and item.startswith('Error: ')
                and any(name in methods for name in _DRAFT_METHODS[method])
                and _draft_validation(method, item[error.end():].strip())):
            return _diagnostic(item)
    if not isinstance(item, dict) or 'deliver' not in methods:
        return
    receipt, notice = item.get('receipt_link'), item.get('notification')
    if (item.get('status') != 'DELIVERED' or item.get('confirmed') is not True
            or item.get('text_match') != 'EXACT' or item.get('ready_to_send') is not False
            or not isinstance(receipt, dict) or receipt.get('channel') != 'PRIVATE_PAGE'
            or receipt.get('run_ref') != thread_id or not item.get('report_id') or not item.get('attempt_id')
            or receipt.get('report_id') != item['report_id'] or receipt.get('request_ref') != item['attempt_id']
            or not isinstance(notice, dict) or notice.get('state') != 'CHECK_ORIGINAL_NOTICE'):
        return
    # A rejected operation while confirming the short notice is rework.
    # Neither an outstanding receipt nor this diagnostic undoes publication.
    error = re.fullmatch(r'(feedback|notification) (REJECTED|UNKNOWN|NOT_SUBMITTED) (.+)',
                         str(notice.get('reason', '')))
    if error:
        return f'trading.{error[1]} {error[2]} NOTICE_RECEIPT ' + hashlib.sha256(error[3].encode()).hexdigest()[:16]


def execution_errors(output, *, thread_id=None, native_methods=()):
    """Inspect execution envelopes, not arbitrary successful stdout or examples."""
    found = {}

    def remember(signature, location, exit_code=None):
        signature = _diagnostic(str(signature))
        found.setdefault(signature, {'signature': signature, 'output_path': location, 'exit_code': exit_code})
        return True

    def walk(value, location='$', failed=False):
        observed = False
        if isinstance(value, list):
            for i, child in enumerate(value):
                observed |= bool(walk(child, location + '/' + str(i), failed))
        elif isinstance(value, dict):
            code = value.get('exit_code')
            # A successful cat/read/test can print error examples. It did not fail.
            if code == 0 and not value.get('isError'):
                return False
            bad_exit = isinstance(code, int) and code != 0
            failed = failed or bad_exit or value.get('isError') is True
            if value.get('error'):
                detail = str(value['error'])
                state = value.get('state')
                if (thread_id and state in ('REJECTED', 'UNKNOWN', 'NOT_SUBMITTED')
                        and detail.startswith(f'hourly:{thread_id}:')
                        and re.fullmatch(r'hourly:[0-9a-f-]{36}:[a-z_]+:[A-Za-z0-9_-]{1,64} ' + state + r' .+', detail)):
                    observed |= walk('Error: ' + detail, location, True)
                else:
                    observed |= remember(detail + ': ' + str(value.get('message', ''))[:180], location, code)
            for key in ('output', 'content', 'text', 'result', 'results', 'value', 'structuredContent'):
                if key in value:
                    observed |= bool(walk(value[key], location + '/' + key, failed))
            if failed and not observed:
                observed |= remember('ProcessExit: ' + str(code) if bad_exit else 'ToolExecutionError', location, code)
            if bad_exit:
                for error in found.values():
                    if error['exit_code'] is None and error['output_path'].startswith(location):
                        error['exit_code'] = code
        elif isinstance(value, str):
            try:
                decoded = json.loads(value)
            except ValueError:
                decoded = None
            if native_methods and re.fullmatch(r'\$/\d+/text', location):
                rejection = _client_rejection(decoded if isinstance(decoded, dict) else value,
                                              native_methods, thread_id)
                if rejection:
                    observed |= remember(rejection, location)
                    if not isinstance(decoded, dict):
                        return observed
            if isinstance(decoded, (dict, list)):
                return walk(decoded, location, failed) or observed
            terminal = re.search(r'(?:Process exited with code|Exit code:)\s*(-?\d+)', value)
            if terminal and int(terminal.group(1)) == 0:
                return False
            failed = failed or bool(terminal) or value.startswith(('Script error:', 'Traceback (most recent call last):'))
            fenced = False
            for i, line in enumerate(value.splitlines()):
                if line.strip().startswith('```'):
                    fenced = not fenced
                    continue
                if fenced:
                    continue
                # A caught trading refusal is printed as its own native
                # text item. Match only this run's operation envelope, never
                # documentation, a different thread, or a successful cat.
                refusal = re.fullmatch(
                    r'Error: hourly:([0-9a-f-]{36}):([a-z_]+):[a-zA-Z0-9_-]{1,64} '
                    r'(REJECTED|UNKNOWN|NOT_SUBMITTED) (.+)', line)
                if (refusal and thread_id and refusal[1] == thread_id
                        and (failed or (line == value.strip() and location.endswith('/text')))):
                    # Retry labels and run ids do not identify the cause.
                    # Keep private messages out of persistent usage reports.
                    detail = hashlib.sha256(refusal[4].encode()).hexdigest()[:16]
                    signature = f'trading.{refusal[2]} {refusal[3]} {detail}'
                    stopped = (refusal[2] == 'begin_delivery' and refusal[3] == 'REJECTED'
                               and refusal[4].startswith('dispatch stopped before sending: ')
                               and 'BTCUSDT-PERP ' in refusal[4])
                    observed |= remember(signature, location + '/line/' + str(i + 1))
                    if stopped:
                        found[signature]['control'] = 'REPRICE_BEFORE_SEND'
                    continue
                if failed and re.match(r'^[\w.]*(?:Error|Exception):', line):
                    observed |= remember(line, location + '/line/' + str(i + 1), int(terminal.group(1)) if terminal else None)
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, (dict, list)):
                    observed |= bool(walk(item, location + '/line/' + str(i + 1), failed))
            if terminal and not observed:
                observed |= remember('ProcessExit: ' + terminal.group(1), location, int(terminal.group(1)))
            elif value.startswith('Script error:') and not observed:
                observed |= remember(value.splitlines()[0], location)
        return observed
    walk(output)
    return list(found.values())


def timestamp(value):
    if isinstance(value, (int, float)):
        return value / 1000 if abs(value) > 100000000000 else value
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None: raise ValueError('timestamps must include timezone')
    return dt.timestamp()


def rollout_source(value):
    """Follow Codex's plain-first representation of the same logical JSONL."""
    plain = Path(value)
    if plain.name.endswith('.jsonl.zst'):
        plain = plain.with_suffix('')
    try:
        return plain.resolve(strict=True), False
    except FileNotFoundError:
        if not plain.name.endswith('.jsonl'):
            raise
        return Path(str(plain) + '.zst').resolve(strict=True), True


@contextmanager
def rollout_stream(value):
    # Match the shared native meter's supported zstd stream. A representation
    # switch can race resolution/open; only retry that same logical source.
    for attempt in range(4):
        try:
            path, compressed = rollout_source(value)
            source = path.open('rb')
            break
        except FileNotFoundError:
            if attempt == 3:
                raise
            time.sleep(.05)
    with source:
        if not compressed:
            yield source, False
            return
        # Keep the original file descriptor across archival/materialization.
        # Never unpack, repair or modify native session files on disk.
        process = subprocess.Popen(['zstd', '-q', '-d', '-c'], stdin=source,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            yield process.stdout, True
            # A successful prefix read still has to validate the archive.
            # Waiting with a full pipe would strand both the decoder and
            # its caller. Discard the tail in bounded chunks, never in RAM
            # as one value. Rejected input takes the cancellation path below.
            while process.stdout.read(64 * 1024):
                pass
            if process.wait() != 0:
                raise ValueError('native compressed rollout decoding failed')
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()


def short_exec_budget(tool, source):
    """A short outer yield can add a round trip even when wait uses a long budget."""
    if tool != 'exec' or not isinstance(source, str):
        return False
    match = re.fullmatch(r'[ \t]*//[ \t]*@exec:[ \t]*(\{.*\})[ \t\r]*', source.split('\n', 1)[0])
    if not match:
        return False
    try:
        budget = json.loads(match[1]).get('yield_time_ms')
    except (ValueError, AttributeError):
        return False
    return type(budget) in (int, float) and 0 <= budget <= 1000


def exec_yielded(output):
    """Count actual native continuation markers, never a nested command's timing fields."""
    if isinstance(output, list):
        return any(exec_yielded(row) for row in output)
    if isinstance(output, dict):
        return output.get('type') in ('text', 'output_text', 'input_text') and exec_yielded(output.get('text'))
    return isinstance(output, str) and bool(re.match(r'^Script running with cell ID \S+', output))


def output_cut(value):
    """Recognize the native output-limit notice. Do not retain any output text."""
    if isinstance(value, list):
        return any(output_cut(item) for item in value)
    if isinstance(value, dict):
        return value.get('type') in ('text', 'output_text', 'input_text') and output_cut(value.get('text'))
    return isinstance(value, str) and bool(re.match(
        r'^Warning: truncated output \(original token count: [0-9]+\)(?:\s|$)', value))


def _tool_texts(value):
    if isinstance(value, list):
        for item in value:
            yield from _tool_texts(item)
    elif isinstance(value, dict) and value.get('type') in ('text', 'output_text', 'input_text'):
        yield from _tool_texts(value.get('text'))
    elif isinstance(value, str):
        yield value


def command_cut(value):
    """Count a returned shell receipt, not a quoted diagnostic in file contents."""
    def limited(item):
        if not isinstance(item, dict):
            return False
        if item.get('status') == 'fulfilled' and isinstance(item.get('value'), dict):
            item = item['value']
        return ('wall_time_seconds' in item and ('exit_code' in item or 'session_id' in item)
                and isinstance(item.get('output'), str) and output_cut(item['output']))

    for body in _tool_texts(value):
        if 'Warning: truncated output (original token count:' not in body:
            continue
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            continue
        if any(limited(item) for item in (data if isinstance(data, list) else [data])):
            return True
    return False


# A string check on a helper may only return a boolean. Count a source
# display once per cell, and only if an actual helper header was returned.
_HELPERS = (r'pricing(?:Menu)?|contribution|tactical|books|compare|monthly|choices|entryCosts|'
            r'hedge(?:AndReviews)?|portfolio(?:AndChecks)?|preview')
_HELPER_REF = rf"""(?:h|helper)(?:\.(?:{_HELPERS})|\[(?:[\w$]+|['"](?:{_HELPERS})['"])\])"""
_HELPER_LOOKUP = re.compile(rf'\b(?:{_HELPER_REF}\??\.toString\(\s*\)|String\(\s*{_HELPER_REF}\s*\))')
_HELPER_HEADER = re.compile(rf'\bfunction (?:{_HELPERS})\(' r'[^()\r\n]*\)\s*\{')
_ADAPTER_SOURCE = re.compile(r"""\bload\(\s*['"]btc-native-code:""")


def _helper_lookup(args):
    # Reading the bootstrap or calling a method is not a source lookup.
    # Also cover excerpts selected from the pinned native adapter. The
    # matching tool output must still contain an actual helper definition.
    return bool(_HELPER_LOOKUP.search(args) or (
        'function ' in args and '.indexOf(' in args and '.slice(' in args and _ADAPTER_SOURCE.search(args)))


def _entry_page(output):
    """Observe a bounded, labeled result. A full log alone does not prove model visibility."""
    body = '\n'.join(_tool_texts(output))
    # Allow earlier 66 kB first pages and bounded 112 kB follow-ups.
    size = len(body.encode('utf-8'))
    if size > 117000 or 'Script error:' in body or output_cut(output):
        return
    headers = re.findall(r'(?m)^## 入口原文 第([1-9][0-9]?)/([1-9][0-9]?)页\r?$', body)
    if len(headers) == 1:
        i, count = headers[0]
        if i == '1' and size > 71000:
            return
        if int(i) <= int(count) and re.search(rf'(?m)^【第{i}/{count}页结束】', body):
            return int(i), int(count)


def _activity(name, args):
    """Tool activity describes work performed, never proof of actual receipt."""
    return {
        'research_tool_observed': ('spawn_agent' in name or 'research-independent' in args
                                   or 'research-orchestrated-independent' in args),
        'delivery_tool_observed': ('send_message_to_thread' in name or 'send_message_to_thread(' in args
                                   or bool(re.search(r'\bawait\s+[A-Za-z_$][\w$]*\.deliver\s*\(', args))),
        'reconciliation_tool_observed': (
            name.split('.')[-1] == 'exec'
            and bool(re.search(r'\bawait\s+[A-Za-z_$][\w$]*\.(?:readback|closeIfBlocked)\s*\(', args))),
    }


def _stratum(main, family):
    if len(family) > 1 or any(v['research_tool_observed'] for v in family):
        return 'research'
    if main['delivery_tool_observed']:
        return 'delivery'
    return 'recovery' if main['reconciliation_tool_observed'] else 'ordinary'


def _wait_seconds(spans, expected):
    """Wall time in explicit wait calls. Overlap counts once per family."""
    if len(spans) != expected or any(a is None or b is None or b < a for a, b in spans):
        return None
    elapsed, end = 0.0, None
    for a, b in sorted(spans):
        elapsed += b-a if end is None else max(0, b-max(a,end))
        end = b if end is None else max(end,b)
    return round(elapsed, 6)


def _family_metrics(row, family):
    for field in CALL_COUNTS + FIELDS:
        row[field] = sum(v[field] for v in family) if all(v[field] is not None for v in family) else None
    row['wait_seconds'] = _wait_seconds([s for v in family for s in v['_wait_spans']], row['wait_calls'])
    row.pop('_wait_spans', None)


def rollout(path, since=None, until=None, seen_responses=None, thread_id=None, *, include_spans=False):
    usage = {}; calls = {}; started = set(); completed = set(); completed_at = None
    turn_errors = {}
    errors = Counter(); aborted = set(); waits = 0; short_waits = 0; compactions = 0
    error_occurrences = []; seen_errors = set()
    failed_calls, wait_starts, wait_spans = {}, {}, {}
    control_occurrences = []; seen_controls = set()
    empty_searches = Counter()
    short_exec_calls = {}; short_exec_yields = set(); pricing_cells = set()
    client_calls = {}
    # Only count full-document requests after every pinned page was
    # emitted in this turn. Keep no arguments, file text or output.
    briefing_calls, repeats = set(), set()
    helper_lookups, source_displays = set(), set()
    entry_pages = {}
    cut_calls, command_cuts = set(), set()
    active_call_id = None
    turns = {}; active_turn = None; inherited_turns = set()
    unattributed = dict(model_roundtrips=0, **{key: 0 for key in FIELDS})
    def turn(identity):
        return turns.setdefault(identity, {'turn_id': identity, 'root_turn_id': identity,
            'started_at': None, 'completed_at': None, 'model': None, 'effort': None,
            'model_roundtrips': 0, 'tool_calls': 0, 'input_tokens': 0,
            'cached_input_tokens': 0, 'output_tokens': 0, 'failed_or_interrupted': False,
            **_activity('', ''), 'wait_calls': 0, 'short_wait_calls': 0,
            'short_exec_calls': 0, 'short_exec_yields': 0, 'cut_calls': 0})
    def control(kind, call_id, line_number):
        if (kind, call_id) not in seen_controls:
            seen_controls.add((kind, call_id))
            control_occurrences.append(dict(control=kind, call_id=call_id, line=line_number))

    def record_errors(output, call_id, line_number, execution_id=None):
        methods = () if execution_id else client_calls.get(call_id, ())
        for error in execution_errors(output, thread_id=thread_id, native_methods=methods):
            if (not execution_id and empty_searches[call_id] and error['signature'] == 'ProcessExit: 1'
                    and error['exit_code'] == 1):
                # Match only a forwarded empty execution envelope. An actual
                # non-search failure in this cell still has its own native item.
                match = re.fullmatch(r'\$/(\d+)/text', error['output_path'])
                if match and isinstance(output, list):
                    try:
                        envelope = json.loads(output[int(match[1])]['text'])
                    except (ValueError, IndexError, KeyError, TypeError):
                        envelope = None
                    if (isinstance(envelope, dict) and envelope.get('exit_code') == 1
                            and envelope.get('output') == '' and envelope.get('original_token_count') == 0
                            and envelope.get('chunk_id')):
                        empty_searches[call_id] -= 1
                        continue
            key = (call_id, error['signature'])
            native_key = (execution_id, error['signature']) if execution_id else None
            if key in seen_errors or (native_key and native_key in seen_errors):
                continue
            seen_errors.add(key)
            if native_key:seen_errors.add(native_key)
            if error.get('control'):
                control(error['control'], call_id, line_number)
                continue
            errors[error['signature']] += 1
            owner = calls.get(call_id) or active_turn
            if owner:
                turn_errors.setdefault(owner, Counter())[error['signature']] += 1
            # One invocation can report several rejected fields. Count the
            # call once in each observed state, not once per diagnostic.
            states = failed_calls.setdefault((owner,call_id), set())
            if stage := _STAGE.match(error['signature']):
                states.add(stage.group(2))
            error_occurrences.append(dict(error, call_id=call_id, execution_id=execution_id, line=line_number))
    seen_responses = seen_responses if seen_responses is not None else set()
    flags = _activity('', '')
    with rollout_stream(path) as (stream, compressed):
        for line_number, raw in enumerate(iter(lambda: stream.readline(16 * 1024 * 1024 + 1), b''), 1):
            if len(raw) > 16 * 1024 * 1024:
                raise ValueError('native record exceeds bounded reader')
            if not raw.endswith(b'\n'):
                if compressed:
                    raise ValueError('incomplete compressed native record')
                break  # Do not consume an in-flight final native write.
            line = raw.decode('utf-8')
            try: event = json.loads(line)
            except ValueError:
                raise ValueError('complete native record is invalid JSON')
            p = event.get('payload', {}); kind = event.get('type')
            stamp = timestamp(event['timestamp']) if event.get('timestamp') else None
            if (kind == 'token_usage_record' and thread_id and p.get('thread_id')
                    and p['thread_id'] != thread_id and p.get('turn_id')):
                inherited_turns.add(p['turn_id'])
            if kind == 'turn_context' and p.get('turn_id'):
                active_turn = p['turn_id']
                turn(active_turn).update(root_turn_id=p.get('root_turn_id') or active_turn,
                                        model=p.get('model'), effort=p.get('effort'))
            if kind == 'event_msg' and p.get('type') == 'task_started' and p.get('turn_id'):
                active_turn = p['turn_id']
                turn(active_turn)['started_at'] = event.get('timestamp')
            if kind == 'event_msg' and p.get('turn_id'):
                if p.get('type') == 'task_complete':
                    turn(p['turn_id'])['completed_at'] = p.get('completed_at') or event.get('timestamp')
                if p.get('type') in ('turn_aborted', 'task_failed'):
                    turn(p['turn_id'])['failed_or_interrupted'] = True
            if stamp is not None and ((since is not None and stamp < since) or (until is not None and stamp >= until)):
                continue
            if kind == 'token_usage_record':
                identity = p.get('response_id')
                if thread_id and p.get('thread_id') and p['thread_id'] != thread_id: continue
                if identity and identity not in seen_responses:
                    measured = p.get('usage', {})
                    if any(key in measured and (type(measured[key]) is not int or measured[key] < 0) for key in FIELDS):
                        raise ValueError('invalid native token category')
                    if all(k in measured for k in FIELDS[:2]) and measured['cached_input_tokens'] > measured['input_tokens']:
                        raise ValueError('cached tokens exceed input')
                    usage[identity] = measured; seen_responses.add(identity)
                    if p.get('turn_id'):
                        native = turn(p['turn_id'])
                        native['root_turn_id'] = p.get('root_turn_id') or native['root_turn_id']
                        native['model_roundtrips'] += 1
                        for field in FIELDS:
                            value = p.get('usage', {}).get(field)
                            native[field] = native[field] + value if native[field] is not None and isinstance(value, int) else None
                    else:
                        unattributed['model_roundtrips'] += 1
                        for field in FIELDS:
                            value = measured.get(field)
                            unattributed[field] = unattributed[field] + value if unattributed[field] is not None and isinstance(value, int) else None
            elif kind == 'event_msg':
                if p.get('type') == 'task_started': started.add(p.get('turn_id'))
                if p.get('type') == 'task_complete':
                    completed.add(p.get('turn_id')); completed_at = p.get('completed_at') or event.get('timestamp')
                    if p.get('turn_id'): turn(p['turn_id'])['completed_at'] = completed_at
                if p.get('type') in ('turn_aborted','task_failed'): aborted.add(p.get('turn_id'))
                if p.get('type') in ('turn_aborted','task_failed') and p.get('turn_id'):
                    turn(p['turn_id'])['failed_or_interrupted'] = True
                item = p.get('item') or {}
                if p.get('type') == 'item_completed' and item.get('type') == 'CommandExecution':
                    # Native completion carries the actual exit code even when an
                    # orchestration tool forwards only bare stdout/stderr text.
                    call_id = active_call_id or item.get('id') or 'line:' + str(line_number)
                    output = item.get('aggregated_output') or item.get('stderr') or item.get('stdout', '')
                    parsed = item.get('parsed_cmd') or []
                    command = (item.get('command') or [''])[-1]
                    # A bare search for an absent string has status 1.
                    # Keep pipelines, stderr and every other exit as evidence.
                    if (item.get('exit_code') == 1 and not output and not item.get('stderr')
                            and len(parsed) == 1 and parsed[0].get('type') == 'search'
                            and parsed[0].get('cmd') == command and command.startswith('rg ')
                            and not re.search(r'[;&|<>$\x60\n]', command)):
                        empty_searches[call_id] += 1
                        continue
                    # One dispatch check can appear both as a failed child
                    # process and a forwarded trading.begin_delivery refusal.
                    if (thread_id and item.get('exit_code') == 1 and isinstance(output, str)
                            and command.endswith(f"'trading' '--run-id' '{thread_id}' '--terminal'")
                            and output.startswith('BTC_INPUT_READY\n') and len(output.splitlines()) == 2):
                        try:
                            packet = json.loads(output.splitlines()[1])
                        except ValueError:
                            packet = None
                        if (isinstance(packet, dict) and packet.get('ok') is False
                                and packet.get('error') == 'Conflict'
                                and str(packet.get('message')).startswith('dispatch stopped before sending: ')
                                and ', BTCUSDT-PERP ' in packet['message']):
                            control('REPRICE_BEFORE_SEND', call_id, line_number)
                            continue
                    record_errors({'exit_code': item.get('exit_code'),
                                   'isError': item.get('status') == 'failed', 'output': output},
                                  call_id, line_number, item.get('id'))
            elif kind == 'compacted':
                compactions += 1
                entry_pages.clear()
                briefing_calls.clear()
            elif kind == 'response_item' and p.get('type') in ('function_call', 'custom_tool_call'):
                active_call_id = p.get('call_id') or p.get('id') or 'line:' + str(line_number)
                calls[active_call_id] = active_turn
                name = p.get('name', ''); args = str(p.get('input', p.get('arguments', '')))
                activity = _activity(name, args)
                if name.split('.')[-1] == 'exec':
                    methods = set(re.findall(
                        r'\bawait\s+[A-Za-z_$][\w$]*\.(portfolio(?:AndChecks)?|hedge(?:AndReviews)?|'
                        r'market(?:AndPersonal)?|deliver|pricing|btc)\s*\(', args))
                    if 'pricing' in methods:
                        pricing_cells.add(active_call_id)
                    if _helper_lookup(args):
                        helper_lookups.add(active_call_id)
                    requests = re.findall(r'(?:\bawait\s+|[\[,(=]\s*)[\w$]+\.guide\(([^()\n]*)\)', args)
                    if ('--briefing' in args or
                            any(re.search(r'''["']原文[1-9][0-9]?["']''', q) for q in requests)):
                        briefing_calls.add(active_call_id)
                    seen = entry_pages.get(active_turn)
                    if seen and len(seen[1]) == seen[0] and any(
                            re.search(r'''(?:^|,)\s*["'](?:主任务|策略|项目|闭环|决定|因子)["']\s*(?:,|$)''', q)
                            or any(int(page) in seen[1] for page in re.findall(
                                r'''(?:^|,)\s*["']原文([1-9][0-9]?)["']\s*(?=,|$)''', q))
                            for q in requests):
                        repeats.add(active_call_id)
                    if methods:
                        client_calls[active_call_id] = methods
                for key, observed in activity.items():
                    flags[key] |= observed
                tool = name.split('.')[-1]
                waiting = tool in ('wait_agent', 'wait_threads', 'list_agents', 'wait', 'sleep')
                if short_exec_budget(tool, args) and active_call_id not in short_exec_calls:
                    short_exec_calls[active_call_id] = active_turn
                    if active_turn:
                        turn(active_turn)['short_exec_calls'] += 1
                short_wait = False
                if waiting:
                    waits += 1
                    wait_starts[active_call_id] = stamp
                    try:
                        bounds = json.loads(args)
                    except (TypeError, ValueError):
                        bounds = None
                    if isinstance(bounds, dict):
                        budget = next((bounds[k] for k in ('yield_time_ms', 'duration_ms', 'timeout_ms') if k in bounds), None)
                        short_wait = type(budget) in (float, int) and 0 <= budget <= 1000
                    short_waits += short_wait
                if active_turn:
                    native = turn(active_turn); native['tool_calls'] += 1
                    native['wait_calls'] += waiting
                    native['short_wait_calls'] += short_wait
                    for key, observed in activity.items():
                        native[key] |= observed
            elif kind == 'response_item' and p.get('type') in ('function_call_output','custom_tool_call_output'):
                call_id = p.get('call_id') or p.get('id') or 'line:' + str(line_number)
                if call_id in wait_starts:
                    wait_spans[call_id] = (wait_starts.pop(call_id), stamp)
                if call_id in calls and call_id not in cut_calls and output_cut(p.get('output')):
                    cut_calls.add(call_id)
                    if calls[call_id]:
                        turn(calls[call_id])['cut_calls'] += 1
                if call_id in calls and command_cut(p.get('output')):
                    command_cuts.add(call_id)
                if (call_id in short_exec_calls and call_id not in short_exec_yields
                        and exec_yielded(p.get('output'))):
                    short_exec_yields.add(call_id)
                    if short_exec_calls[call_id]:
                        turn(short_exec_calls[call_id])['short_exec_yields'] += 1
                if call_id in helper_lookups and any(
                        _HELPER_HEADER.search(t) for t in _tool_texts(p.get('output'))):
                    source_displays.add(call_id)
                if call_id in briefing_calls:
                    briefing_calls.discard(call_id)
                    turn_id = calls[call_id]
                    if (turn_id and turn_id == active_turn and call_id not in cut_calls
                            and not exec_yielded(p.get('output')) and (page := _entry_page(p.get('output')))):
                        number, total = page
                        if entry_pages.get(turn_id, (None,))[0] != total:
                            entry_pages[turn_id] = (total, set())
                        entry_pages[turn_id][1].add(number)
                record_errors(p.get('output', ''), call_id, line_number)
    def diagnostics(count, identity=None):
        spans = [span for key,span in wait_spans.items() if identity is None or calls.get(key)==identity]
        failures = [s for (owner,_),s in failed_calls.items() if identity is None or owner==identity]
        return {'wait_seconds': _wait_seconds(spans,count), 'failed_calls':len(failures),
                **{name.lower()+'_calls':sum(name in s for s in failures)
                   for name in ('NOT_SUBMITTED','REJECTED','UNKNOWN')},
                **({'_wait_spans':spans} if include_spans else {})}

    for identity, native in turns.items():
        native.update(diagnostics(native['wait_calls'], identity))
        native['repeated_errors'] = sum(max(0, count-1) for count in turn_errors.get(identity, {}).values())
    complete = bool(completed) and not (started - completed) and not (aborted - completed)
    totals = {key: sum(v[key] for v in usage.values()) if usage and all(key in v for v in usage.values()) else None for key in FIELDS}
    return dict(totals, model_roundtrips=len(usage) if usage else None, tool_calls=len(calls),
                completed=complete, completed_at=completed_at, failed_or_interrupted=bool(aborted - completed),
                error_counts=dict(errors), error_occurrences=error_occurrences, control_occurrences=control_occurrences,
                pricing_cells=len(pricing_cells), entry_guide_cells=len(repeats),
                helper_source_cells=len(source_displays), command_cut_cells=len(command_cuts),
                repeated_errors=sum(max(0,n-1) for n in errors.values()),
                wait_calls=waits, short_wait_calls=short_waits, compactions=compactions, **diagnostics(waits),
                short_exec_calls=len(short_exec_calls), short_exec_yields=len(short_exec_yields), cut_calls=len(cut_calls),
                unattributed_usage=unattributed if unattributed['model_roundtrips'] else None,
                native_turns=[v for v in turns.values() if v['turn_id'] not in inherited_turns and (v['model_roundtrips'] or
                    (v['started_at'] and (until is None or timestamp(v['started_at']) < until)
                     and (not v['completed_at'] or since is None or timestamp(v['completed_at']) >= since)))], **flags)


def _uncached(rows, *, output):
    # Subtract only within one usage record. Never subtract separate medians
    # or assume a missing cache counter means a cache miss.
    for row in rows:
        total, cached = row.get('input_tokens'), row.get('cached_input_tokens')
        written = row.get('output_tokens') if output else 0
        if (all(type(x) is int for x in (total, cached, written))
                and 0 <= cached <= total and written >= 0):
            yield total - cached + written


def summarize(rows):
    result = {'completed_runs': len(rows)}
    for key in CALL_COUNTS + ('elapsed_seconds','wait_seconds','repeated_errors','total_tokens',
                              'uncached_input_tokens','uncached_input_and_output_tokens') + FIELDS:
        if key in ('uncached_input_tokens', 'uncached_input_and_output_tokens'):
            known = sorted(_uncached(rows, output=key == 'uncached_input_and_output_tokens'))
        elif key == 'total_tokens':
            # Each response already counts cached input in input_tokens.
            # Sum per run first. Two independent medians cannot be added.
            known = sorted(r['input_tokens'] + r['output_tokens'] for r in rows
                           if r.get('input_tokens') is not None and r.get('output_tokens') is not None)
        else:
            known = sorted(r[key] for r in rows if r.get(key) is not None)
        from math import ceil
        result[key] = {'known_runs': len(known), 'median': median(known) if known else None,
                       'p95': known[ceil(len(known) * .95) - 1] if known else None,
                       'sum': sum(known) if known else None}
    return result


class UsageSourceUnavailable(ValueError):
    """This adapter cannot measure usage; market analysis remains independent."""


def source_connection(path):
    path = Path(path).resolve(strict=True)
    uri = path.as_uri() + '?mode=ro'
    if not Path(str(path) + '-wal').exists():
        uri += '&immutable=1'
    return sqlite3.connect(uri, uri=True)


def usage_database(explicit=None, configured=None):
    """Respect an explicit source; discover only one schema-compatible candidate.

    Codex's internal filename is not an API. Never choose by suffix or mtime.
    All inspection is read-only, including a missing or incompatible source.
    """
    required = {'id', 'rollout_path', 'created_at', 'updated_at', 'model',
                'reasoning_effort', 'thread_source', 'name', 'source'}
    def inspect(path):
        if not path.is_file():
            raise UsageSourceUnavailable('usage database is unavailable: ' + str(path))
        try:
            with source_connection(path) as conn:
                columns = {row[1] for row in conn.execute('PRAGMA table_info(threads)')}
                missing = required - columns
                if missing:
                    raise UsageSourceUnavailable('usage database schema lacks: ' + ', '.join(sorted(missing)))
                edges = {row[1] for row in conn.execute('PRAGMA table_info(thread_spawn_edges)')}
                if edges and not {'parent_thread_id', 'child_thread_id'} <= edges:
                    raise UsageSourceUnavailable('usage database has incompatible thread_spawn_edges')
        except sqlite3.Error as exc:
            raise UsageSourceUnavailable('usage database cannot be read: ' + type(exc).__name__) from exc
        return path.resolve()
    if explicit:
        return inspect(Path(explicit).expanduser())
    if configured:
        path = Path(configured).expanduser()
        if path.exists():
            return inspect(path)
        root = path.parent
    else:
        import os
        root = Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex')))
    candidates = []
    for path in root.glob('state_*.sqlite'):
        try:
            candidates.append(inspect(path))
        except UsageSourceUnavailable:
            continue
    if len(candidates) != 1:
        raise UsageSourceUnavailable('usage source needs an explicit compatible database; found ' + str(len(candidates)))
    return candidates[0]


def native_threads(db):
    """Read identity/usage metadata only, never native message or report text."""
    with source_connection(db) as conn:
        conn.row_factory = sqlite3.Row
        threads = {v['id']:dict(v) for v in conn.execute(
            'SELECT id,rollout_path,created_at,updated_at,model,reasoning_effort,thread_source,name,source FROM threads')}
        tables = {v[0] for v in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        parents = dict((v[1],v[0]) for v in conn.execute('SELECT parent_thread_id,child_thread_id FROM thread_spawn_edges')) if 'thread_spawn_edges' in tables else {}
        for identity, v in threads.items():
            try: parents[identity] = json.loads(v.get('source',''))['subagent']['thread_spawn']['parent_thread_id']
            except (TypeError,ValueError,KeyError): pass
    return threads, parents


def automation_roots(db, automation_id, before=None, *, registrations=None):
    """Use the original native registration, including failed and active runs.

    This is a read-only usage adapter, not a scheduler. Names, project IDs and
    thread creation time alone never establish membership in an automation.
    """
    if not db or not isinstance(automation_id, str) or not automation_id.strip():
        raise UsageSourceUnavailable('explicit automation database and automation_id are required')
    try:
        with source_connection(Path(db).expanduser()) as conn:
            if conn.execute('SELECT id FROM automations WHERE id=?', (automation_id,)).fetchone() is None:
                raise UsageSourceUnavailable('configured native automation registration is missing')
            rows = conn.execute('SELECT thread_id,created_at FROM automation_runs WHERE automation_id=?',
                                (automation_id,)).fetchall()
        roots = set()
        for identity, created in rows:
            if before is not None and timestamp(created) >= before:
                continue
            if not isinstance(identity, str) or not identity.strip():
                raise UsageSourceUnavailable('registered automation run has no native root identity')
            roots.add(identity)
            if registrations is not None:
                # A repeated chat with distinct trigger times cannot be
                # attributed by thread alone. Preserve the ambiguity.
                if identity in registrations and registrations[identity] != created:
                    registrations[identity] = None
                else:
                    registrations[identity] = created
        return roots
    except (OSError, sqlite3.Error, TypeError, ValueError, AttributeError) as exc:
        if isinstance(exc, UsageSourceUnavailable):
            raise
        raise UsageSourceUnavailable('native automation usage registration unavailable: ' + type(exc).__name__) from exc


def selected_roots(threads, parents, root_threads, automation_db=None, automation_id=None, before=None,
                   *, registrations=None):
    if root_threads is not None and not isinstance(root_threads, (list, tuple, set)):
        raise UsageSourceUnavailable('native roots must be a collection of explicit identities')
    roots = set(root_threads or [])
    if any(not isinstance(identity, str) or not identity.strip() for identity in roots):
        raise UsageSourceUnavailable('configured native root identity is empty')
    registered = (automation_roots(automation_db, automation_id, before, registrations=registrations)
                  if automation_db is not None else set())
    if any(identity in parents for identity in registered):
        raise UsageSourceUnavailable('registered automation root has a native parent; scope requires review')
    roots |= registered
    if not roots or not roots <= threads.keys():
        raise UsageSourceUnavailable('explicit current native roots are missing; no zero-usage assumption')
    return roots, registered


def current_native_scope(config, current_thread):
    """Prove this execution belongs to the configured metered native scope."""
    if not isinstance(current_thread, str) or not current_thread.strip():
        raise UsageSourceUnavailable('current native thread identity is empty; usage coverage unknown')
    db = usage_database(configured=config.get('codex_state_db'))
    threads, parents = native_threads(db)
    registrations = {}
    roots, registered = selected_roots(threads, parents, config.get('usage_root_threads'),
        config.get('codex_automations_db'), config.get('automation_id'), registrations=registrations)
    identity, seen = current_thread, set()
    if identity not in threads:
        raise UsageSourceUnavailable('current native thread metadata missing; usage coverage unknown')
    while identity not in roots and identity in parents and identity not in seen:
        seen.add(identity)
        identity = parents[identity]
        if identity not in threads:
            raise UsageSourceUnavailable('current native ancestor metadata missing; usage coverage unknown')
    if identity not in roots:
        raise UsageSourceUnavailable('current native thread is outside the registered usage scope')
    if config.get('codex_automations_db') is not None and identity not in registered:
        raise UsageSourceUnavailable('current native root is not registered to this automation; historical roots are audit-only')
    trigger = registrations.get(identity)
    return {'thread_id': current_thread, 'root_thread_id': identity,
            'registered_ms': round(timestamp(trigger) * 1000) if trigger is not None else None,
            'root_thread_ids': sorted(roots), 'automation_root_thread_ids': sorted(registered),
            'source_db': str(db), 'automation_id': config.get('automation_id')}


def audit(db, since, until, root_threads=None, *, automation_db=None, automation_id=None,
          historical_automation_ids=None):
    start, end = timestamp(since), timestamp(until)
    if end <= start: raise ValueError('until must follow since')
    db = usage_database(explicit=db)
    threads, parents = native_threads(db)
    history_ids = historical_automation_ids if historical_automation_ids is not None else []
    if (not isinstance(history_ids, list) or any(not isinstance(identity, str) or not identity.strip() for identity in history_ids)
            or len(set(history_ids)) != len(history_ids) or automation_id in history_ids):
        raise UsageSourceUnavailable('historical automation IDs must be distinct non-empty IDs, separate from current admission')
    history_scopes = []
    historical_roots = set()
    if root_threads is not None and not isinstance(root_threads, (list, tuple, set)):
        raise UsageSourceUnavailable('native roots must be a collection of explicit identities')
    for identity in history_ids:
        observed = automation_roots(automation_db, identity, end)
        historical_roots |= observed
        history_scopes.append({'automation_id':identity, 'root_thread_ids':sorted(observed),
                               'registration':'REGISTERED_NATIVE_RUNS' if observed else 'AWAITING_NATIVE_RUN'})
    if historical_roots:
        # Historical automation membership affects metering only. Admission
        # continues to resolve solely config.automation_id in current_native_scope.
        if any(identity in parents for identity in historical_roots):
            raise UsageSourceUnavailable('historical automation root has a native parent; scope requires review')
        root_threads = list(set(root_threads or []) | historical_roots)
    explicit_scope = root_threads is not None or automation_db is not None
    if explicit_scope:
        roots, registered = selected_roots(threads, parents, root_threads, automation_db, automation_id, end)
    else:
        registered = set()
        roots = {k for k,v in threads.items() if v.get('thread_source')=='automation' and v.get('name')=='BTC核心策略自动重评'
             and v['created_at'] < end and v.get('updated_at',v['created_at']) >= start}
    if not roots or not roots <= threads.keys():
        raise UsageSourceUnavailable('explicit current native roots are missing; no zero-usage assumption')
    def owner(identity):
        seen = set()
        while identity not in roots and identity in parents and identity not in seen:
            seen.add(identity); identity = parents[identity]
        return identity
    # An edge is evidence of scoped work even if its child's metadata has gone
    # missing. Walk the graph independently of existing rows, including through
    # a missing intermediate parent; absence cannot certify a zero-cost child.
    missing_metadata = sorted(k for k in parents if k not in threads and owner(k) in roots)
    selected = sorted((v for k,v in threads.items() if owner(k) in roots and v['created_at'] < end),key=lambda v:v['created_at'])
    rows = []; costs = []; seen_responses = set(); unread = list(missing_metadata)
    excluded = [{'thread_id':k, 'reason':'scoped descendant metadata missing; usage unknown'} for k in missing_metadata]
    for item in selected:
        thread_id,path,created,model,effort = (item.get(k) for k in ('id','rollout_path','created_at','model','reasoning_effort'))
        try: value = rollout(path,start,end,seen_responses,thread_id,include_spans=True)
        except (OSError, ValueError) as exc:
            unread.append(thread_id)
            excluded.append({'thread_id':thread_id,'reason':type(exc).__name__}); continue
        value.update(thread_id=thread_id,rollout_path=path,started_at=datetime.fromtimestamp(created,timezone.utc).isoformat(),model=model,effort=effort)
        value.update(root_thread_id=owner(thread_id),role='main' if thread_id in roots else 'subagent')
        value['fully_completed_in_window'] = bool(value['completed'] and value['completed_at'] and start <= created < end and timestamp(value['completed_at']) < end)
        value['elapsed_seconds'] = max(0, timestamp(value['completed_at']) - created) if value['completed'] and value['completed_at'] else None
        costs.append(value)
    for value in costs:
        if value['role']=='subagent': continue
        family = [v for v in costs if v['root_thread_id']==value['thread_id']]
        if not all(v['fully_completed_in_window'] for v in family):
            thread_id = value['thread_id']
            excluded.append({'thread_id':thread_id,'reason':'not fully completed within window; usage retained in thread_costs'}); continue
        run = dict(value, counted_thread_ids=[v['thread_id'] for v in family])
        # Wall time is the family span, never the sum of overlapping agents.
        run['elapsed_seconds'] = max(timestamp(v['completed_at']) for v in family) - min(timestamp(v['started_at']) for v in family)
        run['repeated_errors'] = sum(v['repeated_errors'] for v in family)
        _family_metrics(run,family)
        run['stratum'] = _stratum(value, family)
        rows.append(run)
    completed_turns = set(); observed_triggers = set(); attribution_gaps = []
    if explicit_scope:
        # Neither a long-lived heartbeat thread nor a fresh cron root is a
        # trigger count. Native root_turn_id supplies the exact family binding.
        families = {}
        for cost in costs:
            if cost['unattributed_usage']:
                attribution_gaps.append(cost['thread_id'])
            for value in cost['native_turns']:
                value = dict(value, thread_id=cost['thread_id'])
                families.setdefault((cost['root_thread_id'], value['root_turn_id']), []).append(value)
                if cost['role'] == 'main' and value['turn_id'] == value['root_turn_id']:
                    observed_triggers.add((cost['thread_id'], value['root_turn_id']))
        rows = []
        for (root_thread, root_turn), family in families.items():
            main = next((v for v in family if v['thread_id'] == root_thread and v['turn_id'] == root_turn), None)
            full = main and all(v['started_at'] and v['completed_at'] and not v['failed_or_interrupted']
                                and v['model_roundtrips'] and all(v[key] is not None for key in FIELDS)
                                and start <= timestamp(v['started_at']) < timestamp(v['completed_at']) < end for v in family)
            if not full:
                excluded.append({'root_turn_id': root_turn, 'reason': 'native turn family incomplete or partially outside window; costs retained'})
                continue
            row = dict(main, root_thread_id=root_thread, root_turn_id=root_turn, counted_thread_ids=sorted({v['thread_id'] for v in family}),
                       elapsed_seconds=max(timestamp(v['completed_at']) for v in family)-min(timestamp(v['started_at']) for v in family),
                       repeated_errors=sum(v['repeated_errors'] for v in family))
            _family_metrics(row,family)
            row['stratum'] = _stratum(main, family)
            rows.append(row)
            completed_turns.update((v['thread_id'], v['turn_id']) for v in family)
    for cost in costs:
        cost.pop('_wait_spans',None)
        for native in cost['native_turns']:
            native.pop('_wait_spans',None)
    if unread or attribution_gaps:
        excluded.append({'reason': 'unread or unattributed scoped usage prevents certifying complete run families'})
        rows = []
        completed_turns.clear()
    incomplete_costs = ([v for cost in costs for v in cost['native_turns']
                         if (cost['thread_id'], v['turn_id']) not in completed_turns]
                        if explicit_scope else [r for r in costs if unread or not r['fully_completed_in_window']])
    if explicit_scope:
        incomplete_costs.extend(cost['unattributed_usage'] for cost in costs if cost['unattributed_usage'])
    groups = {}
    for row in rows: groups.setdefault('/'.join((row['model'] or 'UNKNOWN',row['effort'] or 'UNKNOWN',row['stratum'])),[]).append(row)
    errors = Counter()
    for row in costs: errors.update(row['error_counts'])
    return {'schema':'BTC_RUN_USAGE_AUDIT_V1','since':since,'until':until,
        'source':{'status':'AVAILABLE','adapter':'codex_internal_sqlite','path':str(db)},
        'scope':{'root_thread_ids':sorted(roots), 'automation_root_thread_ids':sorted(registered),
                 'automation_id':automation_id if automation_db is not None else None,
                 'historical_automation_scopes':history_scopes,
                 'automation_database':str(automation_db) if automation_db is not None else None,
                 'automation_registration':('REGISTERED_NATIVE_RUNS' if registered else 'AWAITING_NATIVE_RUN')
                                            if automation_db is not None else 'NOT_CONFIGURED'},
        'coverage':{'status':'INCOMPLETE' if unread or attribution_gaps else 'COMPLETE_LOCAL_SCOPE','unread_thread_ids':unread,
                    'missing_metadata_thread_ids':missing_metadata,
                    'unattributed_usage_thread_ids':attribution_gaps},
        'trigger_counts':({'observed_native_root_turns':len(observed_triggers), 'completed':len(rows),
                           'incomplete_or_failed':len(observed_triggers)-len(rows),
                           'identity_coverage':'INCOMPLETE' if unread or attribution_gaps else 'OBSERVED_NATIVE_TURNS'}
                          if explicit_scope else None),
        'measurement':'Distinct model responses and outer calls. Cached input included once. Explicit wait seconds are '
                      'the union of matched wait intervals per run, excluding time inside exec. Thread totals may overlap. '
                      'Failure states count distinct observed calls per state. No quota conversion.',
        'stratification':'Native root-turn families for explicit or registered roots; legacy thread families otherwise. Descendants included. Separate research, send calls, original receipt checks without a send, and ordinary work. Tool activity only. Verify business results separately.',
        'summary':summarize(rows),'groups':{key:summarize(value) for key,value in groups.items()},'runs':rows,'excluded':excluded,
        'cost_scope':'Window-filtered main and descendant usage; failed/incomplete work retained, never called successful.',
        'thread_costs':costs,'cost_totals':{scope:{k:v for k,v in summarize(items).items() if k!='completed_runs'}
            for scope,items in {'all':costs,'main':[r for r in costs if r['role']=='main'],
                'subagent':[r for r in costs if r['role']=='subagent'],
                'incomplete_or_failed':incomplete_costs}.items()},
        'recurrence_signals':{'errors':dict(errors), 'rework':_rework(costs),'repeated_errors':sum(max(0,n-1) for n in errors.values()),
                              'wait_calls':sum(r['wait_calls'] for r in costs),
                              'short_wait_calls':sum(r['short_wait_calls'] for r in costs),
                              'short_exec_calls':sum(r['short_exec_calls'] for r in costs),
                              'short_exec_yields':sum(r['short_exec_yields'] for r in costs),
                              'cut_calls':sum(r['cut_calls'] for r in costs),
                              'compactions':sum(r['compactions'] for r in costs)}}


def _all_known(values):
    if any(v is False for v in values):
        return False
    return True if values and all(v is True for v in values) else None


def _rework(costs):
    """Separate distinct failing calls from repeated text and controls."""
    failed, stages = set(), {}
    for cost in costs:
        for e in cost.get('error_occurrences', []):
            key = (cost.get('thread_id'), e['call_id'])
            failed.add(key)
            stage = _STAGE.match(e['signature'])
            if e['signature'].startswith('INVALID_BTC_WINDOW: '):
                stages.setdefault('public/NOT_SUBMITTED', set()).add(key)
            if stage:
                stages.setdefault(stage.group(1) + '/' + stage.group(2), set()).add(key)
    return {'failed_calls': len(failed), 'stage_calls': {k: len(v) for k, v in sorted(stages.items())},
            'pricing_cells': sum(cost.get('pricing_cells', 0) for cost in costs),
            'command_cut_cells': sum(cost.get('command_cut_cells', 0) for cost in costs),
            'entry_guide_cells': sum(cost.get('entry_guide_cells', 0) for cost in costs),
            'helper_source_cells': sum(cost.get('helper_source_cells', 0) for cost in costs)}


def recent_execution(config, current):
    """Short execution diagnostics only. The full audit retains family costs
    and exact signatures. No personal evidence crosses the public research gate.
    """
    registered = {}
    automation_roots(config.get('codex_automations_db'), config.get('automation_id'), registrations=registered)
    if current not in registered:
        return
    before = timestamp(registered[current])
    prior = sorted((timestamp(ts), k) for k, ts in registered.items() if timestamp(ts) < before)[-2:]
    if not prior:
        return
    sample = audit(config['codex_state_db'], 0, before, root_threads=[k for _, k in prior])
    signals = sample['recurrence_signals']
    # Only emit known categories. Exception text can contain trade details.
    aspects = (
        (r'read window closed|dependencies changed|stale.*(work|view)', '工作表过期。先用当前视图复评，旧原件仅作对照'),
        (r'INVALID_BTC_WINDOW', '按已闭合数据取证。指定终点未到先处理别项，到点前不再请求'),
        (r'CHECK_OPTIONS', '复评用 h.checks()。按需加 recent 或 quote。原样本从同一次返回的 p.protection_due 核对'),
        (r'NOTICE_RECEIPT|\bnotification (?:REJECTED|NOT_SUBMITTED|UNKNOWN)', '已发布时只核原通知及其回执。不可重发或重写已实收正文'),
        (r'\bfeedback (?:REJECTED|NOT_SUBMITTED|UNKNOWN)', '核原反馈或回执。未知先查原操作，不能推断已发、未发或重发'),
        (r'choose an exact heading', 'h.guide 按同版标题取资料。复评提交和保护可同次读'),
        (r'Error: h\.get reads |Error: .*subject_history', '先核工作表的原条件和目标，h.spec() 列可用方法。没有按标的回放个人历史的读接口'),
        (r'^SyntaxError:', '脚本未解析时先核原单元和操作记录，仅修正未执行的调用'),
        (r'preview_report (?:REJECTED|NOT_SUBMITTED)', '先核 h.writing 的原稿和 h.preview 的允许字段，预览退回不代表已投递'),
        (r'\bdecision NOT_SUBMITTED .*account_effect', '每项采用前核当轮账户，给 result.account_effect.assessment'),
        (r'\breview (?:REJECTED|NOT_SUBMITTED)', '逐项对照复评目标、原样本和核验窗口，已提交先核原回执'),
        (r'Unassessed holding evidence', '提交前看 valuation_review.unassessed，核新观察和传导或落实具体研究'),
        (r'NULL_FIELD|NoneType.*(subscriptable|attribute|iterable)', '核可空的研究和原始回包，缺结果不应阻断工作表'),
        (r'fund_flow|dated fund', '资金流金额须核确切日期与原行。仅有缺口时给定性影响'),
        (r'per-asset total|returns_pct|costs for each compared', '情景收益逐资产、费用逐档。看各组 scenario_keys，净收益勿重复扣费'),
        (r'frozen spot assessment|quote 应为', '持仓依据按原估值全键绑定。quote 留给程序从原件取得'),
        (r'release_case', '受限持仓按同量核解除占用后的持有和减少净额，逐项比较不同情景'),
        (r'共用(?:增持依据|减量依据|无法缩小|反证|复核结果|\s)|portfolio_decision NOT_SUBMITTED .*tested', '逐用途实测两边能胜出的条件。优先核能成立的本期金额、首批或保留用途'),
        (r'未说明待核的具体事件', '给当下取舍及实际影响，临时状态在相应句中写清具体事件或核验时点'),
        (r'risk_cash', '核本组单项打平、历史费表和采用后的判断，不能把假设认作实收'),
        (r'same_spot_reason', '重新评估先读 h.checks 当前风险差异。变更已处理时勿沿用旧说明'),
        (r'portfolio overlay|compensation|by_account_mark|robustness', '按组核增量情景和逐项持仓依据'),
        (r'price_basis|case_basis', '估值用全键，price_basis 不填说明。先核同组引用'),
        (r'FINISHED_RUN|use the active run|本轮已结束', '结束后用 h.finished() 核回执，后续通知核验留给原调度'),
        (r'\b(?:market|hedge_advice|portfolio_decision) NOT_SUBMITTED',
         '预检已保留原稿时按回执取 h.unsubmitted(原标签,阶段)，核 market、hedge 或 portfolio 的 d.validation 和变动项'),
        (r'\bassess_feedback (?:REJECTED|NOT_SUBMITTED)', '核 h.checks 的当前证据、应发条件和评估参数，先确认已提交的反馈'),
        (r'NOT_SUBMITTED|REJECTED', '先核原方法与字段。已登记且明确退回才取 h.draft，未知先查原操作'),
        (r'undefined|is not a function|TypeError|ReferenceError', '按同版入口用已提供的方法和字段'))
    counts = Counter()
    for signature, count in signals['errors'].items():
        for pattern, category in aspects:
            if re.search(pattern, signature, re.I):
                counts[category] += count
                break
    summary = []
    for row in sample['runs']:
        total = (row['input_tokens'] + row['output_tokens']
                 if all(row.get(name) is not None for name in ('input_tokens', 'output_tokens')) else None)
        summary.append({'类型': row['stratum'], '往返': row['model_roundtrips'], '总量': total,
                        '秒': round(row['elapsed_seconds'], 1),
                        '显式等待秒':round(row['wait_seconds'],1) if row.get('wait_seconds') is not None else None,
                        '提交前拦截':row.get('not_submitted_calls'), '退回':row.get('rejected_calls'),
                        '截断':row.get('cut_calls')})
    rework = signals['rework']
    if signals.get('short_exec_yields'):
        counts['首次等待太短，后续单元保留首行 90000。提前完成会立即返回'] += signals['short_exec_yields']
    if signals.get('cut_calls'):
        counts['存在原生输出截断。保留首行 32000，先读当前阶段合并视图，只补被截掉的必要字段'] += signals['cut_calls']
    if rework.get('command_cut_cells'):
        counts['内层命令输出有截断，核原命令预算和所缺段落。入口只输出本次状态和同版 guidance，勿重做 enter'] += rework['command_cut_cells']
    if rework.get('entry_guide_cells'):
        counts['原文各页已输出后又请求整页或整份文件。核实际可见的缺段，按需补读'] += rework['entry_guide_cells']
    if rework.get('helper_source_cells'):
        counts['曾输出辅助函数源码。成员组装查 h.assembly(p) 或同批 x.assembly，提交字段见组合 submission'] += rework['helper_source_cells']
    if rework['pricing_cells'] > len(sample['runs']):
        counts['多个单元调用取价，核真实依据变化。原稿只补失败处，勿重写整段或重复比价'] += 1
    return {'近期会话用量（含业务未完成轮）': summary, '覆盖': sample['coverage']['status'],
            '有错误的调用数': rework['failed_calls'], '分环节调用数': rework['stage_calls'],
            '含比价请求的单元数': rework['pricing_cells'], '内层命令截断单元数': rework.get('command_cut_cells'),
            '未完成': sample['trigger_counts']['incomplete_or_failed'],
            '重复错误': signals['repeated_errors'], '短等待': signals['short_wait_calls'],
            '首次限一秒内': signals.get('short_exec_calls'), '其中提前返回': signals.get('short_exec_yields'),
            '继续等待调用': signals.get('wait_calls'), '原生输出截断': signals.get('cut_calls'),
            '需复核': dict(counts)}


def absolute_target(current):
    groups = {}
    for key, value in current.get('groups', {}).items():
        if not key.endswith('/ordinary'):
            continue
        metric = value['model_roundtrips']
        median_value = metric['median']
        complete = metric.get('known_runs', value.get('completed_runs')) == value.get('completed_runs')
        groups[key] = {'median': median_value, 'target_median_at_most': ORDINARY_MEDIAN_TARGET,
                       'met': median_value <= ORDINARY_MEDIAN_TARGET if median_value is not None and complete else None}
    return {'groups': groups, 'met': _all_known([g['met'] for g in groups.values()])}


def _sample(group, rows, key, name):
    count = group.get('completed_runs')
    if not count or 'UNKNOWN' in key.split('/'):
        return None
    metric = group.get(name)
    if metric is None and name in ('total_tokens', 'uncached_input_tokens', 'uncached_input_and_output_tokens'):
        # A frozen sample may predate the aggregate. Its actual paired
        # per-run counts are sufficient, even when a median alone is not.
        paired = [r for r in rows if (r.get('model'), r.get('effort'), r.get('stratum')) == tuple(key.rsplit('/', 2))]
        if len(paired) != count:
            return None
        metric = summarize(paired)[name]
    return metric.get('median') if metric and metric.get('known_runs') == count else None


def compare(current, baseline):
    """Separate ordinary round trips from actual comparable token volume."""
    result = {}
    absolute = absolute_target(current)['groups']
    for key, value in current['groups'].items():
        old = baseline.get('groups', {}).get(key, {})
        deltas = {}
        for name in ('total_tokens', 'model_roundtrips', 'uncached_input_tokens', 'uncached_input_and_output_tokens', *FIELDS):
            before = _sample(old, baseline.get('runs', []), key, name)
            after = _sample(value, current.get('runs', []), key, name)
            deltas[name] = {'before_median': before, 'after_median': after,
                            'reduction_fraction': 1 - after / before if before and after is not None else None}
        tokens = deltas['total_tokens']
        reduction = tokens['reduction_fraction']
        relative = reduction >= .5 if reduction is not None else None
        ordinary = absolute.get(key)
        result[key] = {'medians': deltas,
                       'comparison_status': 'COMPARABLE' if relative is not None else 'NO_COMPARABLE_BASELINE_OR_MEASUREMENT',
                       'target_at_least': .5, 'metric': 'total_tokens', 'relative_target_met': relative,
                       'ordinary_roundtrips': ordinary,
                       'usage_target_met': _all_known([relative, ordinary['met']]) if ordinary else relative,
                       'natural_quality_and_daily_delivery_acceptance': 'SEPARATE_REQUIRED'}
    return result


def record_defect_check(path, value, output):
    """Record measured evidence only; no usage number can close a quality defect."""
    path = Path(path); defect = json.loads(path.read_text())
    checks = defect.setdefault('natural_acceptance', {}).setdefault('usage_checks', {})
    comparison = value.get('comparison') or {}
    results = [v['usage_target_met'] for v in comparison.values()]
    target = value.get('target_check') or absolute_target(value)
    signals = value['recurrence_signals']
    checks[value['until']] = {'since':value['since'],'until':value['until'],'usage_file':str(Path(output).resolve()),
        'comparison':comparison,'target_check':target,
        'usage_target_met':_all_known([target['met'], _all_known(results)]),
        'repeated_errors':signals['repeated_errors'],'wait_calls':signals['wait_calls'],
        'short_exec_calls':signals['short_exec_calls'], 'short_exec_yields':signals['short_exec_yields'],
        'cut_calls':signals.get('cut_calls'),
        'incomplete_or_failed':value['cost_totals']['incomplete_or_failed'],
        'quality_and_delivery':'SEPARATE_EVIDENCE_REQUIRED'}
    current = checks[value['until']]
    if current['usage_target_met'] is False or signals['repeated_errors']:
        defect['status'] = 'OPEN_RECURRENCE_OR_USAGE_TARGET_FAILED'
    elif current['usage_target_met'] is True and defect.get('status','').startswith('OPEN') and defect['status'] != 'OPEN_RECURRENCE_OR_USAGE_TARGET_FAILED':
        defect['status'] = 'OPEN_PENDING_NATURAL_QUALITY_AND_DELIVERY'
    # Retain all historical failures and require actual separate acceptance.
    defect['natural_acceptance']['last_usage_checked_until'] = value['until']
    path.write_text(json.dumps(defect,ensure_ascii=False,indent=2)+'\n')
    return {'defect_status':defect['status'],'usage_target_met':current['usage_target_met'],
            'repeated_errors':signals['repeated_errors']}


def daily_status(path, at=None):
    """Read the preceding JST day's obligations without loading history into the model."""
    defect = json.loads(Path(path).read_text())
    acceptance = defect.get('natural_acceptance', {})
    jst = timezone(timedelta(hours=9))
    current = datetime.fromtimestamp(timestamp(at), jst) if at else datetime.now(jst)
    until = current.replace(hour=0, minute=0, second=0, microsecond=0)
    since = until - timedelta(days=1)
    day = since.date().isoformat()
    reviewed = any((v.get('day_jst') if isinstance(v, dict) else v) == day
                   for v in acceptance.get('reviewed_days', []))
    measured = any(timestamp(k) == until.timestamp() for k in acceptance.get('usage_checks', {}))
    return {'day_jst': day, 'since': since.isoformat(), 'until': until.isoformat(),
            'usage_due': not measured, 'quality_and_delivery_review_due': not reviewed,
            'defect_status': defect.get('status'), 'target_median_at_most': ORDINARY_MEDIAN_TARGET,
            'current_change_acceptance': acceptance.get('requirements_first_change'),
            'usage_output': str(Path(path).parent / ('usage-' + day + '.json'))}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',help='Explicit read-only Codex usage database; no filename/version assumption');p.add_argument('--since');p.add_argument('--until')
    p.add_argument('--output');p.add_argument('--baseline')
    p.add_argument('--root-thread', action='append', help='Explicit audit scope override; otherwise use configured historical and registered automation roots')
    p.add_argument('--status',action='store_true',help='Read only: preceding JST day and pending acceptance, uses explicit or configured defect')
    p.add_argument('--defect',help='Update the existing local defect with usage evidence; never closes it.')
    a=p.parse_args()
    if a.status:
        if not a.defect:
            configured = __import__('node_config').load()
            a.defect = configured.get('usage_defect')
        if not a.defect or not Path(a.defect).is_file():
            print(json.dumps({'status':'DEFECT_REFERENCE_UNAVAILABLE','usage_audit_available':True,
                  'next':'Use --since/--until/--output and configured usage_root_threads; legacy defect absence does not block metering.'}));return
        print(json.dumps(daily_status(a.defect),ensure_ascii=False));return
    if not all((a.since,a.until,a.output)):p.error('audit requires --since, --until and --output')
    try:
        configured = __import__('node_config').load()
        database = usage_database(a.db, configured.get('codex_state_db'))
        value=audit(database,a.since,a.until,a.root_thread if a.root_thread is not None else configured.get('usage_root_threads'),
                    automation_db=None if a.root_thread is not None else configured.get('codex_automations_db'),
                    automation_id=configured.get('automation_id'),
                    historical_automation_ids=[] if a.root_thread is not None else configured.get('usage_history_automation_ids'))
    except (UsageSourceUnavailable, sqlite3.Error, OSError) as exc:
        value={'schema':'BTC_RUN_USAGE_AUDIT_V1','since':a.since,'until':a.until,
               'source':{'status':'UNAVAILABLE','adapter':'codex_internal_sqlite','reason':str(exc)},
               'summary':None,'target_check':{'met':None},'market_analysis_blocked':False}
        dest=Path(a.output);dest.parent.mkdir(parents=True,exist_ok=True)
        dest.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps(value,ensure_ascii=False))
        return 2
    value['target_check']=absolute_target(value)
    if a.baseline:value['comparison']=compare(value,json.loads(Path(a.baseline).read_text()))
    dest=Path(a.output);dest.parent.mkdir(parents=True,exist_ok=True)
    dest.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
    defect = record_defect_check(a.defect,value,dest) if a.defect else None
    print(json.dumps({'output':str(dest.resolve()),'summary':value['summary'],'groups':value['groups'],'target_check':value['target_check'],'comparison':value.get('comparison'),'excluded':len(value['excluded']),'defect':defect},ensure_ascii=False))

if __name__=='__main__':raise SystemExit(main())
