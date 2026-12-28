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
  return {submit, poll, run, reads, changes, cloudReviews, read:key => copy(load(prefix + key) ?? null)};
})
