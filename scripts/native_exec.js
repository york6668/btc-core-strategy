/* Native tool adapter, evaluated in functions.exec (no filesystem or daemon).
 * The caller supplies the existing tools/load/store. State lives in that
 * conversation's store; after a context/host reset reconcile native receipts
 * and the original run before submitting anything. This is not a job queue.
 */
(function nativeExec({tools, load, store}) {
  const prefix = 'btc-native-exec-v1:';
  const copy = value => JSON.parse(JSON.stringify(value));
  const quote = value => "'" + value.replace(/'/g, "'\\''") + "'";
  function identity(request) {
    if (!request || typeof request.key !== 'string' || !request.key.trim()
        || !Array.isArray(request.argv) || !request.argv.length
        || request.argv.some(x => typeof x !== 'string' || x.includes('\0'))
        || !request.argv[0] || typeof request.workdir !== 'string'
        || !request.workdir.startsWith('/')) throw Error('key, argv and absolute workdir required');
    // Polling budgets do not change the identity of the actual invocation.
    const parts = [request.argv, request.workdir, request.sandbox_permissions || 'use_default'];
    if (request.stdinFile !== undefined) {
      if (typeof request.stdinFile !== 'string' || !request.stdinFile.startsWith('/')
          || /[\0\r\n]/.test(request.stdinFile)) throw Error('use an absolute path to an immutable input');
      parts.push(request.stdinFile);
    }
    return JSON.stringify(parts);
  }
  function receipt(value, reused) {
    return {key:value.key, state:value.state, session_id:value.session_id,
      exit_code:value.exit_code, reused, native:copy(value.native ?? null),
      error:value.error || null};
  }
  function save(value) {
    const saved = copy(value);
    if (value.keepOutput === false) {
      // Retain execution identity and observed status, never the body.
      for (const r of [saved.native, ...saved.history]) if (r) delete r.output;
    }
    store(prefix + value.key, saved);
  }
  function accept(value, raw) {
    value.error = null;
    value.native = copy(raw);
    value.history.push(copy(raw));
    if (raw && Number.isInteger(raw.exit_code)) {
      value.exit_code = raw.exit_code;
      value.state = raw.exit_code === 0 ? 'COMPLETED' : 'FAILED';
      value.session_id = null;
    } else if (raw && Number.isInteger(raw.session_id) && raw.session_id > 0) {
      value.session_id = raw.session_id;
      value.state = 'RUNNING';
    } else {
      value.state = 'UNKNOWN';
      value.error = 'native result has neither an exit code nor a usable session_id';
    }
    save(value);
    return receipt(value, false);
  }
  function unknown(value, error) {
    value.state = 'UNKNOWN';
    value.error = String(error && error.message || error);
    value.failures.push(value.error);
    save(value);
    return receipt(value, false);
  }
  async function submit(request) {
    const signature = identity(request);
    const prior = load(prefix + request.key);
    if (prior) {
      if (prior.signature !== signature) throw Error('same invocation key has different input');
      return receipt(prior, true);
    }
    const value = {key:request.key, signature, state:'STARTING', session_id:null,
      exit_code:null, native:null, history:[], failures:[], error:null, keepOutput:request.keepOutput !== false};
    // Reserve synchronously before the first await, including concurrent callers.
    save(value);
    try {
      return accept(value, await tools.exec_command({
        cmd:'exec ' + request.argv.map(quote).join(' ') +
          (request.stdinFile === undefined ? '' : ' < ' + quote(request.stdinFile)), workdir:request.workdir,
        login:false, yield_time_ms:request.yield_time_ms ?? 1000,
        max_output_tokens:request.max_output_tokens ?? 2000,
        // Omission uses the host's policy; some hosts reject even an explicit
        // default override. Forward only a deliberately requested override.
        ...(request.sandbox_permissions && request.sandbox_permissions !== 'use_default'
          ? {sandbox_permissions:request.sandbox_permissions} : {}),
        ...(request.justification ? {justification:request.justification} : {})
      }));
    } catch (error) { return unknown(value, error); }
  }
  async function poll(key, options = {}) {
    const value = load(prefix + key);
    if (!value) throw Error('no original invocation; reconcile native records before starting');
    if (!['RUNNING', 'UNKNOWN'].includes(value.state) || !value.session_id)
      return receipt(value, true);
    value.state = 'POLLING';
    save(value);
    try {
      return accept(value, await tools.write_stdin({session_id:value.session_id,
        chars:'', yield_time_ms:options.yield_time_ms ?? 30000,
        max_output_tokens:options.max_output_tokens ?? 2000}));
    } catch (error) { return unknown(value, error); }
  }
  // One native invocation. Never replay a write, even after a lost reply.
  async function run(request) {
    let result = await submit({...request, yield_time_ms:request.yield_time_ms ?? 30000});
    const outputs = [];
    if (request.keepOutput === false && result.native?.output) outputs.push(result.native.output);
    // Stay with the original native session. The outer functions.exec cell
    // can yield to the caller without restarting or shortening this wait.
    for (let i = 0; result.state === 'RUNNING' && i < 3; i++) {
      result = await poll(request.key, {yield_time_ms:60000, max_output_tokens:request.max_output_tokens});
      if (request.keepOutput === false && result.native?.output) outputs.push(result.native.output);
    }
    if (outputs.length) result.output = outputs.join('');
    return result;
  }
  // Only independent reads can share this admission. A write is still a
  // separate, explicitly named invocation with its own recovery receipt.
  async function reads(requests) {
    if (!Array.isArray(requests) || !requests.length || requests.length > 16 ||
        requests.some(r => r.readOnly !== true) ||
        new Set(requests.map(r => r.key)).size !== requests.length)
      throw Error('supply distinct independent readOnly invocations');
    const result = [];
    for (let i = 0; i < requests.length; i += 4) {
      const page = requests.slice(i, i + 4);
      const settled = await Promise.allSettled(page.map(run));
      for (let j = 0; j < page.length; j++) {
        const r = settled[j];
        result.push(r.status === 'fulfilled' ? r.value :
          {key:page[j].key, state:'UNKNOWN', error:String(r.reason)});
      }
    }
    return result;
  }
  // Compare already decoded JSON from the same run and operation scope.
  // Arrays and changed sections stay intact. Absence is distinct from null.
  function changes(before, after) {
    for (const item of [before, after]) {
      if (!item || typeof item !== 'object' || Array.isArray(item))
        throw Error('two JSON objects required');
    }
    const has = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
    const removed = Object.keys(before).filter(key => !has(after, key));
    const changed = Object.fromEntries(Object.entries(after).filter(([key, value]) =>
      !has(before, key) || JSON.stringify(before[key]) !== JSON.stringify(value)));
    return {changed, removed};
  }
  // A later run with no published text can hide an earlier alert in peek.
  // A ChatGPT turn may group many scheduled messages. Its time identifies
  // only the final reply, never the other items or a run's completion time.
  async function reviewFromThread(task, channel) {
    const runs = task.run_details, history = runs?.run_history?.runs;
    const id = task.conversation_id, last = runs?.last_run;
    if (task.thread_mode !== 'existing_chat' || !Array.isArray(history) || !last?.id
        || !history.some(r => r.id === last.id) || !history.some(r => r.recorded_status === 'completed')
        || !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(id)
        || (last.chat_ref && (last.chat_ref.type !== 'chatgpt' || last.chat_ref.id !== id))) return;
    const limit = 20000, seen = new Set();
    const time = v => /(?:Z|[+-]\d\d:\d\d)$/.test(v) ? Date.parse(v) : NaN;
    const original = runs.latest_result;
    const excerpt = original?.content_text?.trim();
    // peek stores Markdown soft breaks and alignment, read_thread may render
    // the same table without them. Never normalize words, amounts or links.
    const comparable = value => value.trim().split(/\r?\n/).map(line => {
      const s = line.trimEnd().replace(/\\([+._*\-])/g, '$1')
        .replace(/\[([^\]\n]+)\]\((https?:\/\/[^()\s]+)\)/g, '\uE200url\uE202$1\uE202$2\uE201')
        .replace(/<Link ref="([A-Za-z0-9_-]+)" title="([^"]*)"\s*\/>/g, '\uE200url\uE202$2\uE202$1\uE201')
        .replace(/<[Cc]ite ref="([A-Za-z0-9_-]+)"\s*\/>/g, '\uE200cite\uE202$1\uE201')
        .replace(/<[Cc]ite refs=\{(\["[A-Za-z0-9_-]+"(?:,\s*"[A-Za-z0-9_-]+")*\])\}\s*\/>/g,
          (_, refs) => '\uE200cite\uE202' + JSON.parse(refs).join('\uE202') + '\uE201');
      return /^\s*\|(?:\s*:?-+:?\s*\|)+$/.test(s) ? s.replace(/:?-+:?/g, '---') : s;
    }).join('\n');
    // The thread renderer can escape an ampersand in prose where peek has
    // the literal character. Compare only, preserving the original message.
    const extendsExcerpt = (text, fragment) => {
      const body = comparable(text), prefix = comparable(fragment);
      const longer = s => s.length > prefix.length && s.startsWith(prefix);
      if (longer(body)) return true;
      // Restrict to joined initials outside links, code and URL parameters.
      // Never decode both sides or treat a display-only change as extra text.
      if (!body.includes('&amp;') || /^ {0,3}(?:```|~~~)/m.test(body)) return false;
      const plain = body.split('\n').map(line =>
        /^(?: {4}|\t)|[`<>\[\]\/=?#@]|\uE200url/.test(line)
          ? line : line.replace(/\b([A-Z]+)&amp;(?=[A-Z]+\b)/g, '$1&')).join('\n');
      return longer(plain);
    };
    // A fragment can be completed only from the same run. A later empty
    // publication can reveal an older item, which keeps its own identity.
    const eligible = history.filter(r => r.recorded_status === 'completed'
      && (!excerpt || r.id === original.run_id));
    if (!eligible.length || history.some(r => !Number.isFinite(time(r.started_at))
        || (r.completed_at && !(time(r.completed_at) >= time(r.started_at))))) return;
    if (original && !history.some(r => r.id === original.run_id && r.completed_at === original.completed_at
        && r.recorded_status === 'completed')) return;
    const earliest = Math.min(...eligible.map(r => time(r.started_at)));
    const read = async params => {
      const reply = await tools.mcp__codex_app__read_thread({
        threadId:id, itemLimit:100, maxOutputCharsPerItem:limit, ...params
      });
      if (reply.isError || reply.content?.length !== 1 || reply.content[0].type !== 'text')
        throw Error('incomplete original conversation');
      return JSON.parse(reply.content[0].text);
    };
    // Bound traversal by the actual run window. A single message truncated at
    // the host limit cannot be completed by fetching a neighbouring message.
    let cursor, newer = Infinity;
    for (let n = 0; n < history.length; n++) {
      if (seen.has(cursor)) return;
      seen.add(cursor);
      const data = await read({turnLimit:1, ...(cursor ? {cursor} : {})});
      const turn = data.turns?.[0];
      if (data.thread?.kind !== 'chatgpt' || data.thread.id !== id || data.page?.order !== 'newest_first'
          || data.turns?.length !== 1 || turn?.status !== 'completed' || turn.error
          || !Number.isFinite(turn.completedAt) || !Array.isArray(turn.items)) return;
      const at = turn.completedAt * 1000;
      if (at < earliest || at > newer) return;
      newer = at;
      const matches = history.filter(r => time(r.started_at) <= at && !(time(r.completed_at) < at));
      if (matches.length > 1) return;
      const row = matches[0];
      if (row && eligible.includes(row)) {
        if (!row.id?.trim() || !(at <= time(row.completed_at) && time(row.completed_at) <= Date.now())
            || history.filter(r => r.id === row.id).length !== 1
            || (row.chat_ref && (row.chat_ref.type !== 'chatgpt' || row.chat_ref.id !== id))) return;
        let item = turn.items.at(-1), itemCursor = turn.nextItemCursor;
        while (itemCursor) {
          if (!turn.id || seen.has(itemCursor) || seen.size > 2 * history.length + 1) return;
          seen.add(itemCursor);
          const page = await read({itemCursor});
          if (page.threadId !== id || page.turnId !== turn.id || !Array.isArray(page.items)
              || !page.items.length) return;
          item = page.items.at(-1);
          itemCursor = page.nextItemCursor;
        }
        if (item?.type === 'agentMessage' && item.id?.trim() && item.text?.trim()) {
          const partial = Boolean(item.truncated) || item.text.length >= limit;
          if (excerpt && !extendsExcerpt(item.text, excerpt)) return;
          return {source:{channel, run_id:row.id, completed_at:row.completed_at, partial},
                  text:item.text, message_id:item.id};
        }
      }
      cursor = data.page.nextCursor;
      if (!cursor) return;
    }
  }
  // Read only after the caller has obtained this run's private context. Neither
  // account references nor policy contents go to the connector or the receipt store.
  async function cloudReviews(personal, publication, channels) {
    const bound = (ref, kind, id) => ref?.kind === kind && ref.object_id === id
      && Number.isInteger(ref.version) && ref.version > 0 && /^[a-f0-9]{64}$/.test(ref.digest);
    if (!bound(personal?.market, 'DECISION', 'trading/market/allocation')
        || !bound(personal?.account_snapshot?.reference, 'FACT_PROJECTION', 'trading/accounts/binance'))
      throw Error('use the frozen market and bound account from trading.personal');
    const roles = {RISK:/跨资产.*风险预警/, WEEKLY:/风险资产.*周度研究/, ASIA:/亚洲股市.*收盘/,
                   HOURLY:/交易报告.*小时复盘/, DAILY:/整体项目.*主线日报/};
    const requested = [...new Set(channels ?? Object.keys(roles))];
    if (!requested.every(k => Object.hasOwn(roles, k))) throw Error('unknown review source');
    const policy = ['repository', 'branch', 'path'].map(k => publication?.[k]);
    const items = [], gaps = {};
    const peek = async args => {
      const result = await tools.mcp__codex_apps__automations_peek(args);
      let data = result?.structuredContent;
      while (data?.structuredContent) data = data.structuredContent;
      if (result?.isError || data?.status === 'ERROR' || data?.cursor || !Array.isArray(data?.automations))
        throw Error('incomplete task lookup');
      return data.automations;
    };
    let list;
    if (policy.every(x => typeof x === 'string' && x.trim())) {
      try { list = await peek({}); } catch { /* keep other personal inputs available */ }
    }
    for (const channel of requested) {
      if (!list) { gaps[channel] = 'LOOKUP_UNAVAILABLE'; continue; }
      const relevant = t => t?.is_enabled && t.schedule_status === 'active' && roles[channel].test(t.title)
        && policy.every(x => t.prompt?.includes(x));
      const matches = list.filter(relevant);
      if (matches.length !== 1 || !matches[0].id || !matches[0].conversation_id) {
        gaps[channel] = matches.length > 1 ? 'AMBIGUOUS' : 'SOURCE_UNAVAILABLE';
        continue;
      }
      const task = matches[0];
      try {
        const detail = await peek({jawbone_id:task.id, include_recent_runs:true});
        const current = detail[0];
        if (detail.length !== 1 || !relevant(current) || current.id !== task.id
            || current.conversation_id !== task.conversation_id) throw Error('source changed');
        const runs = current.run_details, r = runs?.latest_result;
        const empty = r && (r.content_text == null || (typeof r.content_text === 'string' && !r.content_text.trim()));
        if (r === null || ((empty || r?.content_truncated === true) && r?.is_failure_message === false
            && r.chat_ref?.type === 'chatgpt' && r.chat_ref.id === task.conversation_id
            && r.run_id?.trim() && /(?:Z|[+-]\d\d:\d\d)$/.test(r.completed_at))) {
          // A verified completion can be reused within this conversation only while the native
          // task, version, excerpt, clock, history and policy source are unchanged. Empty or older
          // results still need their original lookup; never cache a partial reply or a failure.
          const slot = prefix + 'cloud-source:' + channel;
          const reusable = r && !empty && runs.last_run?.id === r.run_id
            && typeof load === 'function' && typeof store === 'function';
          const version = reusable && JSON.stringify([current.id, current.conversation_id, policy,
            current.thread_mode, runs.last_run, runs.run_history?.runs, r]);
          const saved = reusable && load(slot);
          let recovered = saved && saved.version === version ? copy(saved.item) : null;
          if (!recovered) {
            try { recovered = await reviewFromThread(current, channel); }
            catch { /* preserve any verified excerpt and the original coverage gap */ }
            if (reusable && recovered?.source.partial === false && recovered.source.run_id === r.run_id
                && recovered.source.completed_at === r.completed_at) store(slot, copy({version, item:recovered}));
          }
          if (recovered) {
            if (runs.last_run?.id !== recovered.source.run_id) gaps[channel] = 'OLDER_RESULT';
            items.push(recovered);
            continue;
          }
        }
        const record = runs?.last_run?.id === r?.run_id ? runs?.last_run
          : runs?.run_history?.runs?.find(row => row.id === r?.run_id);
        if (!r?.run_id?.trim() || r.is_failure_message !== false || !r.content_text?.trim()
            || typeof r.content_truncated !== 'boolean' || r.chat_ref?.type !== 'chatgpt' || r.chat_ref.id !== task.conversation_id
            || (runs.run_history?.runs || []).filter(row => row.id === r.run_id).length > 1
            || !/(?:Z|[+-]\d\d:\d\d)$/.test(record?.started_at)
            || !/(?:Z|[+-]\d\d:\d\d)$/.test(r.completed_at)
            || record?.recorded_status !== 'completed' || record.completed_at !== r.completed_at
            || !(Date.parse(record.started_at) <= Date.parse(r.completed_at)
                 && Date.parse(r.completed_at) <= Date.now())) {
          gaps[channel] = 'RESULT_UNVERIFIED';
          continue;
        }
        const source = {channel, run_id:r.run_id, completed_at:r.completed_at, partial:r.content_truncated};
        if (runs.last_run?.id !== r.run_id) gaps[channel] = 'OLDER_RESULT';
        items.push({source, text:r.content_text});
      } catch { gaps[channel] = 'DETAIL_UNAVAILABLE'; }
    }
    return {items, gaps};
  }
  // One native process per operation. The terminal is raw before the first
  // request byte. Only state and the native session ever enter the store.
  function client(pin) {
    if (!pin || !['START_NEW_RUN','RESUME_ORIGINAL_RUN'].includes(pin.entry_action)
        || !/^[a-f0-9]{40}$/.test(pin.commit) || !pin.release.endsWith('/' + pin.commit)
        || ![pin.python,pin.release,pin.node_config,pin.project_dir].every(
          s => typeof s === 'string' && s.startsWith('/') && !/[\r\n\0]/.test(s))
        || !/^[a-f0-9-]{36}$/i.test(pin.run_id)) throw Error('require the original hourly pin');
    const argv = [pin.python, '-B', pin.release + '/scripts/release.py', '--node-config', pin.node_config];
    const command = [...argv, 'trading', '--run-id', pin.run_id, '--terminal'].map(quote).join(' ');
    const id = method => prefix + 'hourly:' + pin.run_id + ':' + method;
    const readable = ['public','personal','personal_ready','feedback','source','preview_report','research_result'];
    function error(state, key, detail) {
      const problem = Error(key + ' ' + state + (detail ? ' ' + detail : ''));
      problem.state = state;
      problem.key = key;
      return problem;
    }
    async function request(method, params, label) {
      if (!/^[a-z_]+$/.test(method) || !params || Array.isArray(params) || typeof params !== 'object')
        throw Error('supply the short method name and a parameter object');
      const read = readable.includes(method);
      if (read ? label !== undefined : !/^[a-zA-Z0-9_-]{1,64}$/.test(label ?? ''))
        throw Error(read ? 'no write identity on reads' : 'stable operation label required');
      const operation = read ? null : 'hourly:' + pin.run_id + ':' + method + ':' + label;
      const value = {method:'trading.' + method, params};
      if (!read && method !== 'open') value.operation_id = operation;
      const frame = JSON.stringify(value, (k,v) => {
        if (v === undefined || (typeof v === 'number' && !Number.isFinite(v)))
          throw Error('missing or non-finite field ' + k);
        return v;
      }) + '\n';
      const key = operation || method;
      const saveState = (state,session_id=null) => {
        if (!read) store(id(key), {state,session_id});
      };
      const prior = !read && load(id(key));
      if (prior) throw error(prior.state, key, 'reconcile the original receipt, never resubmit');
      saveState('STARTING');
      let raw;
      try {
        raw = await tools.exec_command({cmd:'exec ' + command, workdir:pin.project_dir,
          login:false, tty:true, yield_time_ms:500, max_output_tokens:100});
        if (!raw?.output && raw?.session_id) {
          raw = await tools.write_stdin({session_id:raw.session_id, chars:'',
            yield_time_ms:5000, max_output_tokens:100});
        }
      } catch (_) {
        saveState('NOT_SUBMITTED');
        throw error('NOT_SUBMITTED', key, 'check the original native process before continuing');
      }
      if (!Number.isInteger(raw?.session_id) || raw.session_id <= 0 || raw?.output?.trim() !== 'BTC_INPUT_READY') {
        saveState('NOT_SUBMITTED', raw?.session_id || null);
        throw error('NOT_SUBMITTED', key, 'no verified input channel');
      }
      const session_id = raw.session_id;
      saveState('IN_PROGRESS',session_id);
      let packet, output = '';
      try {
        for (let i = 0; i < 4; i++) {
          raw = await tools.write_stdin({session_id, chars:i ? '' : frame,
            yield_time_ms:i ? 60000 : 30000, max_output_tokens:160000});
          output += raw.output || '';
          if (Number.isInteger(raw.exit_code)) break;
          if (raw.session_id !== session_id) throw Error('lost native session');
        }
        if (!Number.isInteger(raw.exit_code)) throw Error('no final receipt');
        packet = JSON.parse(output);
        if (!(packet?.ok === false || (packet?.ok === true && raw.exit_code === 0 &&
              Object.hasOwn(packet,'result')))) throw Error('invalid receipt');
      } catch (_) {
        saveState('UNKNOWN',session_id);
        throw error('UNKNOWN', key, 'check native session ' + session_id + ' and original operation');
      }
      if (!packet.ok) {
        const state = packet.effect === 'UNKNOWN' ? 'UNKNOWN' : 'REJECTED';
        saveState(state);
        throw error(state, key, String(packet.message || packet.error || 'check receipt').slice(0,600));
      }
      saveState('COMPLETED');
      return packet.result;
    }
    // Enforce the public-material dependency even when callers start
    // several operations together. Never re-submit a missing receipt.
    let opening;
    function open() {
      return opening ??= request('open',{view:'work'},'open');
    }
    async function get(name, params={}) {
      if (!readable.includes(name)) throw Error('use put for a write');
      if (opening) await opening;
      return request(name, params);
    }
    async function put(name, label, params) {
      if (readable.includes(name) || name === 'open') throw Error('use get or open');
      if (opening) await opening;
      return request(name, params, label);
    }
    async function fields(name, key, paths) {
      if (!['public','personal'].includes(name) || !key || !Array.isArray(paths))
        throw Error('specify a phase, current key and paths');
      const result = await get(name, {view:'brief', key, paths:paths.map(p => typeof p === 'string' ? [p] : p)});
      return result.fields;
    }
    function concise(view) {
      // Keep identifiers and quotations exact. Never truncate an economic
      // reason, execution limit or unresolved obligation to make it fit.
      const pick = (row, keys) => Object.fromEntries(keys.filter(k => Object.hasOwn(row,k)).map(k => [k,row[k]]));
      const w = view.work;
      if (!w) throw Error('read the current work view');
      const common = pick(view,['changes','as_of','market_cutoff','refreshed_from','gaps','limitations','market_evidence',
        'review_targets','monthly_rechecks','protection_due','assistant_review_receipt']);
      if (w.previous) {
        const {previous, cycle, review} = w;
        const values = Object.fromEntries(Object.entries(previous.valuations).map(([name,row]) =>
          [name,pick(row,['assessment','reference','price_implication','holding_value_gap','condition_ids','thesis_keys'])]));
        return {...common, windows:view.windows, drivers:view.driver_requests, pending:view.pending_forecasts,
          prior:view.current_market, market_binding:w.market_binding, cycle, review, assessments:previous.assessments,
          other_assessments:w.other_assessments, market_valid_until:previous.valid_until, run_originals:w.run_originals,
          scenarios:previous.scenario_sources, cross_market:previous.cross_market,
          conditions:previous.conditions, valuations:values, holding_fields:view.holding_inputs,
          writing:pick(view.writing || {}, ['copy_ready','previous_public','shared_public_sentences',
            'public_risk_updates','legacy_review_required','market_review','condition_reviews']),
          active_research:view.research, auxiliary:view.auxiliary, followup_fields:Object.keys(w)};
      }
      return {...common,policy_status:view.policy_status,
        ...pick(w,['market','market_inputs','evidence','expected_version','members','policies','review','planning_funds',
                   'hedge','prior_topup','spot_comparisons','scenario_review','previous_choice','cloud_reviews']),
        account:pick(w.account,['reference','account_window_start','position_owner','evidence_checks','trading_bots_refresh']),
        spot:pick(w.spot,['basis','assets','native_spot','holdings']), followup_fields:Object.keys(w)};
    }
    async function observe(windows=[]) {
      if (!Array.isArray(windows)) throw Error('use an array of dated BTC windows');
      const observations = [];
      // Each call can register evidence, so issue them in order and read
      // the key only after all dependencies for this check are known.
      for (const btc_window of windows) {
        observations.push(await get('public',{btc_window}));
      }
      const view = await get('public',{view:'work'});
      return {observations, view};
    }
    function market(label, key, body) {
      if (!key || (!body?.result && !body?.reason)) throw Error('supply the assessed result or exact reuse reason');
      return put('market',label,{evidence:[],...body,work:key});
    }
    function decision(work, member, item) {
      if (!member?.policy_basis || !Array.isArray(item?.market_refs) || !item?.result)
        throw Error('choose the member, actual market_refs and assessed result');
      for (const k of ['subject','expected_version','policy_basis']) {
        if (k in item && item[k] !== member[k]) throw Error('changed member ' + k);
      }
      const evidence = [...work.evidence];
      for (const ref of item.evidence || [])
        if (!evidence.some(r => JSON.stringify(r) === JSON.stringify(ref))) evidence.push(ref);
      return {...item, subject:member.subject, expected_version:member.expected_version,
              policy_basis:member.policy_basis, evidence};
    }
    async function hedge(label, key, item) {
      if (!key) throw Error('bind the personal work key');
      const {work:w} = await get('personal',{view:'work',key});
      const d = decision(w,w.hedge,item);
      const ref = w.hedge.policy.entry_reference?.revision;
      if ('entry_reference' in d && (d.entry_reference ?? null) !== (ref ?? null))
        throw Error('contract reference changed');
      if (ref) d.entry_reference = ref;
      const change = w.hedge.review?.public_changes;
      if (change) {
        if ('public_review_basis' in d && d.public_review_basis !== change.basis) throw Error('public review changed');
        d.public_review_basis = change.basis;
      }
      return put('hedge_advice',label,d);
    }
    async function portfolio(label,key,body) {
      if (!key || !Array.isArray(body?.decisions) || !Array.isArray(body?.reuse))
        throw Error('supply the personal key, decisions array and list of confirmed reuse subjects');
      const {work:w,current} = await get('personal',{view:'work',key});
      if (('expected_version' in body && body.expected_version !== w.expected_version) ||
          ('market' in body && ['kind','object_id','version','digest'].some(k => body.market[k] !== w.market[k])))
        throw Error('portfolio or market changed');
      const reuse = {}, reviews = copy(body.member_reviews || {});
      const entries = body.decisions.map(item => decision(w,w.members[item.subject],item));
      for (const subject of body.reuse) {
        const v = current[subject];
        if (!w.members[subject] || !v?.digest || !reviews[subject] || Object.hasOwn(reuse,subject))
          throw Error('supply an independent review for each reused member');
        reuse[subject] = {kind:v.kind,object_id:v.object_id,version:v.version,digest:v.digest};
      }
      for (const [subject,review] of Object.entries(reviews)) {
        const actual = w.review[subject];
        if (!actual || !review.reason) throw Error('give the reason for each reviewed subject');
        for (const [key,basis] of [['public_review_basis',actual.public_changes?.basis],
                                    ['review_basis',reuse[subject] && actual.review_basis]]) {
          if (key in review && review[key] !== basis) throw Error('review changed for ' + subject);
          if (basis) review[key] = basis;
        }
      }
      const spot = copy(body.spot_discipline ?? {});
      for (const issue of Object.values(spot.assessments || {})) {
        if (!issue.source || !['REDUCE','HOLD'].includes(issue.decision)) continue;
        const value = w.market_inputs[issue.source]?.assessment;
        if (!value || ('quote' in issue && value !== issue.quote)) throw Error('frozen spot assessment changed');
        issue.quote = value;
      }
      return put('portfolio_decision',label,{...body,spot_discipline:spot,decisions:entries, reuse,
                 member_reviews:reviews, market:w.market, expected_version:w.expected_version});
    }
    async function books(label,baskets=[],protect=false) {
      // Each receipt is an independent write. Never prefetch a protection
      // quote in the market phase or let one failed basket silence others.
      if (!Array.isArray(baskets) || new Set(baskets).size !== baskets.length ||
          !baskets.every(k => typeof k === 'string' && /^[a-zA-Z0-9_-]+$/.test(k)))
        throw Error('use distinct current spot_comparisons keys');
      const ready = await get('personal_ready');
      if (!ready.account_snapshot) throw Error('read bound personal work before pricing execution');
      const rows = {}, gaps = {};
      for (const basket of [...baskets,...(protect ? [null] : [])]) {
        const key = basket ?? 'BTCUSDT-PERP';
        try {
          rows[key] = await put('book_quote',label+'-'+key,basket ? {basket} : {symbol:key});
        } catch (err) {
          if (err.state !== 'REJECTED') throw err;
          gaps[key] = err.message;
        }
      }
      return {rows,gaps};
    }
    async function compare(label,baskets,protect=false) {
      const {rows,gaps} = await books(label,baskets,protect);
      const result = {gaps,groups:{}};
      if (rows['BTCUSDT-PERP']) {
        const {contract,source} = rows['BTCUSDT-PERP'];
        result.contract = {contract,source};
      }
      for (const basket of baskets) {
        if (!rows[basket]) continue;
        const {topup_comparison:q,gaps:missing} = rows[basket];
        if (!q) {
          gaps[basket] = missing;
          continue;
        }
        try {
          const v = await get('personal',{topup_comparison:q});
          if (!Array.isArray(v.cases)) {
            gaps[basket] = v.gaps || v.reason || 'no comparison cases';
            result.groups[basket] = {request:q,comparison:v};
            continue;
          }
          const cases = v.cases.map(c => Object.fromEntries(['pct','amount','horizon_days','price_basis','depth_covers_size','price_gaps',
            'execution_gaps','cash_order','net_after_exit','valuation_gaps','range_assessment','risk_value_gaps',
            'adverse_change_usd','supported_edge_pct','capacity','value_comparison','charges'].filter(
              k => Object.hasOwn(c,k)).map(k => [k,c[k]])));
          result.groups[basket] = {request:q,sizing_basis:v.sizing_basis ?? null,comparison_base:v.comparison_base ?? null,
            trade_band:v.trade_band ?? null,loss_comparison:v.loss_comparison ?? null,cases};
        } catch (err) {
          if (err.state !== 'REJECTED') throw err;
          gaps[basket] = err.message;
          result.groups[basket] = {request:q};
        }
      }
      return result;
    }
    return {
      open, get, put, fields, concise, observe, market, hedge, portfolio, books, compare,
      btc:(start, end, step_seconds, venues) => get('public',{btc_window:{start,end,step_seconds,venues}}),
      state:(name,label) => load(id('hourly:' + pin.run_id + ':' + name + ':' + label)),
      finish:() => run({key:'finish:' + pin.run_id, workdir:pin.project_dir,
        argv:[...argv,'finish','--run-id',pin.run_id],keepOutput:false})
    };
  }
  return {client, submit, poll, run, reads, changes, cloudReviews, read:key => copy(load(prefix + key) ?? null)};
})
