// Execute this installed reader in the desktop CUA session. Keep observations in its
// bindings until submitting them to the short-lived local receiver. It has no API keys.
async function binanceWebAccess(tab) {
  const url = await tab.url();
  const address = new URL(url);
  if (address.protocol !== 'https:' || !['www.binance.com','accounts.binance.com'].includes(address.hostname))
    throw Error('需要币安主账户总览');
  if (/\/login(?:[/?]|$)/.test(address.pathname)) return {status:'LOGIN_REQUIRED'};
  if (url !== 'https://www.binance.com/zh-CN/my/dashboard') throw Error('需要币安主账户总览');
  const page = await tab.playwright.domSnapshot();
  if (/登录会话已超时|执行安全验证|通过通行密钥验证|请使用通行密钥完成验证/.test(page))
    return {status:'VERIFICATION_REQUIRED'};
  const match = page.match(/generic: UID\s*\n\s*- generic: "?(\d+)"?\s*(?:\n|$)/);
  if (!match) return {status: /(?:link|button) "登录"/.test(page)?'LOGIN_REQUIRED':'IDENTITY_UNAVAILABLE'};
  return {status:'READY', identity:{identity_url:url,uid:match[1]}};
}

async function binanceIdentity(tab) {
  const access=await binanceWebAccess(tab);
  if (access.status!=='READY') throw Error(access.status);
  return access.identity;
}

async function binanceOverview(tab) {
  const url = await tab.url();
  if (url !== 'https://www.binance.com/zh-CN/my/wallet/account/overview') throw Error('需要钱包总览');
  const page = tab.playwright;
  const body = await page.domSnapshot();
  if (!body.includes('我的资产') || !body.includes('资产视图')) throw Error('钱包总览未就绪');
  const rows = page.locator('.pc-coin-view div.group.cursor-pointer.flex-wrap');
  const menu = page.locator('header svg.language-icon');
  let restore;
  const small=page.getByRole('checkbox',{name:/隐藏资产|Hide.*assets/i});
  const filtered=await small.count()===1 && await small.getAttribute('aria-checked')==='true';
  try {
    if(filtered) await small.click();
    await menu.click();
    const usd = page.getByText('USD-$', {exact:true});
    const old = await usd.evaluate(e => [...e.parentElement.parentElement.querySelectorAll('.footer-select-options.active')]
      .map(n => n.innerText).find(t => /^[A-Z]{3}-/.test(t)));
    if (!old) throw Error('无法确认原显示货币');
    restore = old;
    await usd.click();
    // The wallet app appends rows when the last visible asset enters its scroll viewport.
    const list = page.locator('.pc-coin-view');
    const tail = list.locator(':scope > div.overflow-hidden:last-child');
    let reachedEnd = false;
    while (await rows.count()) {
      const count = await rows.count();
      const bottom = () => list.evaluate(e => e.scrollHeight - e.clientHeight - e.scrollTop <= 2);
      if (!await bottom()) {
        if (await tail.count()===1) await tail.click();
        else await rows.last().click();
      }
      if (await rows.count() > count) continue;
      try {
        await rows.nth(count).waitFor({state:'attached',timeoutMs:1500});
      } catch {
        if (await rows.count() !== count) continue;
        reachedEnd = await bottom() && !(await list.locator('[aria-busy="true"],[role="progressbar"]').count());
        break;
      }
    }
    const headers = await page.locator('#asset-table-list-asset').evaluate(e =>
      [...e.parentElement.children].map(c => ({id:c.id, label:c.innerText.trim()})));
    const priceCol = headers.findIndex(h => h.id === 'asset-table-list-close' && /成本价|Cost Price/i.test(h.label));
    const pnlCol = headers.findIndex(h => h.id === 'asset-table-list-floatingPnl' && /浮动盈亏|未实现盈亏|Unrealized|Floating/i.test(h.label));
    const usdValue = value => {
      const m = value?.trim().replace(/−/g, '-').match(/^([+-]?)\$([+-]?)([\d,]+(?:\.\d+)?)$/);
      return m && !(m[1] && m[2]) ? (m[1] || m[2]) + m[3].replace(/,/g, '') : null;
    };
    const cells = await rows.evaluateAll(es => es.map(e => [...e.children].map(c => c.innerText.split('\n'))));
    const seen = new Set();
    const result = {url, as_of:new Date().toISOString(), currency:'USD', complete:cells.length > 0 && reachedEnd,
      unfiltered:await small.count()===1 && await small.getAttribute('aria-checked')==='false', row_count:cells.length, rows:[]};
    const listing = await page.domSnapshot();
    if (!cells.length && /暂无资产|暂无数据|没有资产/.test(await page.locator('.pc-coin-view').innerText({timeoutMs:3000}))) result.complete=true;
    if (await page.getByRole('textbox',{name:'搜索'}).first().evaluate(e=>e.value) ||
        /(?:下一页|加载更多|显示更多资产)/.test(listing)) result.complete = false;
    for (const cell of cells) {
      const [symbol,name] = cell[0], [quantity,value] = cell[1];
      if (seen.has(symbol) || !/^\$[\d,.]+$/.test(value)) { result.complete=false; continue; }
      seen.add(symbol);
      const item = {symbol,name,quantity,value_usd:value.slice(1),wallets:[],wallets_complete:false};
      const metrics = {price_usd: usdValue(cell[priceCol]?.[0]), cost_price_usd: usdValue(cell[priceCol]?.[1]),
        floating_pnl_usd: usdValue(cell[pnlCol]?.[0])};
      for (const [key, amount] of Object.entries(metrics)) {
        if (amount !== null) Object.assign(item, {[key]:amount, metrics_currency:'USD', metrics_as_of:result.as_of});
      }
      result.rows.push(item);
      const row = rows.filter({has:page.getByText(symbol,{exact:true})});
      if (await row.count() !== 1) { result.complete=false; continue; }
      const parts = () => row.evaluate(e => {
        const sibling=e.nextElementSibling;
        if (!sibling || sibling.classList.contains('group') || sibling.getBoundingClientRect().height < 1) return [];
        return [...(sibling.firstElementChild?.children || [])].map(el => el.innerText.split('\n'));
      });
      let detail=await parts();
      if (!detail.length) { await row.click(); detail=await parts(); }
      if (!detail.length || detail.some(a=>a.length<2 || !/^[\d,.]+$/.test(a[1]))) {result.complete=false;continue;}
      const total=await row.evaluate(e=>e.children[1].innerText.split('\n'));
      if(!/^[\d,.]+$/.test(total[0]) || !/^\$[\d,.]+$/.test(total[1])) {result.complete=false;continue;}
      item.quantity=total[0]; item.value_usd=total[1].slice(1); item.as_of=new Date().toISOString();
      item.wallets=detail.map(([wallet,quantity,...fields])=>{
        const part={wallet,quantity};
        const nativeAmount = '([\\d,.]+)(?:\\s+' + item.symbol.replace(/[.*+?^${}()|[\]\\]/g,'\\$&') + ')?$';
        const labels = {transferable:'可划转(?:余额|金额)?|可转出(?:余额|金额)?|Transferable(?: balance)?',
                        available:'可用(?:余额|金额)|Available balance'};
        for (const [key,label] of Object.entries(labels)) {
          const value = fields.join(' ').trim().match(new RegExp('(?:^|\\s)(?:'+label+')\\s*[:：]?\\s*'+nativeAmount,'i'));
          if (value) part[key]=value[1];
        }
        return part;
      });
      item.wallets_complete=true;
    }
    if (await rows.count()!==cells.length) result.complete=false;
    result.as_of=new Date().toISOString();
    return result;
  } finally {
    if(filtered && await small.getAttribute('aria-checked')==='false') await small.click();
    if (restore && restore!=='USD-$') {
      await menu.click();
      await page.getByText(restore,{exact:true}).click();
    }
  }
}

async function binanceFlexible(tab) {
  const url = await tab.url(), page = tab.playwright;
  if (!['https://www.binance.com/zh-CN/my/wallet/account/earn',
        'https://www.binance.com/zh-CN/my/wallet/account/earn/simple-earn/flexible'].includes(url) ||
      !(await page.domSnapshot()).includes('tab "活期" [selected]')) throw Error('需要已登录的理财活期页');
  const table = page.getByRole('table').filter({has:page.getByRole('columnheader',{name:'总金额',exact:true})});
  const header = await table.getByRole('columnheader').allTextContents({timeoutMs:3000});
  const coin = header.indexOf('币种'), amount = header.indexOf('总金额'), rate = header.indexOf('年利率');
  if (coin < 0 || amount < 0) throw Error('缺少活期产品的币种或总金额表头');
  const rows = [];
  for (const tr of await table.getByRole('row').all()) {
    const cells = tr.getByRole('cell');
    if (!await cells.count()) continue;
    const symbol = (await cells.nth(coin).innerText({timeoutMs:3000})).trim();
    if (!['USDC','USDT'].includes(symbol)) continue;
    const value = (await cells.nth(amount).innerText({timeoutMs:3000})).split('\n')[0].trim().split(/\s+/);
    const redeem = tr.getByRole('button',{name:'赎回',exact:true});
    if (value.length === 2 && value[1] === symbol && /^[\d,.]+$/.test(value[0]) &&
        await redeem.count() === 1 && await redeem.isEnabled()) {
      const apr = rate < 0 ? '' : (await cells.nth(rate).innerText({timeoutMs:3000})).trim();
      const row = {symbol,quantity:value[0],product:'FLEXIBLE',apr_text:apr};
      const details = tr.getByRole('button',{name:'详情',exact:true});
      if (await details.count() === 1) {
        await details.click();
        const drawer = page.getByRole('dialog',{name:'drawer'});
        try {
          const original = await drawer.innerText({timeoutMs:3000});
          const base = /实时年利率\s*\n\s*(\d+(?:\.\d+)?%)/.exec(original);
          if (original.trim().split('\n')[0] === symbol && base) {
            const tier = drawer.getByText('阶梯年利率',{exact:true});
            if (await tier.count()) {
              await tier.click();
              const tooltip = page.getByRole('tooltip').filter({hasText:'享有实时年利率之外的阶梯收益'});
              row.rate_detail = {base:base[1],tiers:await tooltip.innerText({timeoutMs:3000})};
            } else if (!apr.includes('最高')) row.rate_detail = {base:base[1],tiers:''};
          }
        } catch {
          // The redeemable balance and displayed ceiling remain usable on their own.
        } finally {
          await drawer.locator('svg[class*="close"]').click();
        }
      }
      rows.push(row);
    }
  }
  if (!rows.length) throw Error('缺少可核的活期稳定币行');
  return {url,as_of:new Date().toISOString(),rows};
}

// Only inspect an already visible amount preview. Never enter an amount or act on the form.
async function binanceFlexibleAvailable(tab) {
  const url = await tab.url(), page = tab.playwright;
  const dialog = page.getByRole('dialog',{name:'modal',exact:true});
  const confirm = dialog.getByRole('button',{name:'确认',exact:true});
  if (!['https://www.binance.com/zh-CN/my/wallet/account/earn',
        'https://www.binance.com/zh-CN/my/wallet/account/earn/simple-earn/flexible'].includes(url) ||
      await dialog.count() !== 1 || !await dialog.isVisible() ||
      await dialog.getByRole('textbox',{name:'赎回数量',exact:true}).count() !== 1 ||
      await confirm.count() !== 1 || await confirm.isEnabled()) throw Error('只读未填写的活期额度预览');
  const original = await dialog.innerText({timeoutMs:3000});
  if (!/^赎回 USD[CT]\n/.test(original) || !original.includes('赎回至 现货账户') ||
      !original.includes('每日最高赎回额度')) throw Error('缺少稳定币可用量或额度');
  return {url,as_of:new Date().toISOString(),original};
}

// Use a specific transaction detail on the authenticated page, with its displayed cash leg and full reference.
async function binanceCashDetail(tab, detail, fields) {
  const url = await tab.url();
  if (new URL(url).origin !== 'https://www.binance.com' || await detail.count() !== 1 || !await detail.isVisible())
    throw Error('需要币安已展示的单笔资金明细');
  const original = await detail.innerText({timeoutMs:3000});
  return {url, as_of:new Date().toISOString(), rows:[{...fields,original}]};
}

async function binanceSpotFee(tab, detail) {
  const url = await tab.url();
  const location = new URL(url);
  if (location.origin !== 'https://www.binance.com' || !/\/trade\/[A-Z0-9]+_(USDT|USDC)$/.test(location.pathname)
      || await detail.count() !== 1 || !await detail.isVisible()) throw Error('需要当前交易对显示的个人吃单费率');
  return {url, as_of: new Date().toISOString(), original: await detail.innerText({timeoutMs:3000})};
}

// Use one new, dedicated tab for the missing pairs from trading.personal_ready.
async function binanceSpotFeeBatch(tab, pairs) {
  if (!Array.isArray(pairs) || !pairs.every(p=>typeof p==='string' && /^[A-Z0-9]+_(USDC|USDT)$/.test(p)))
    throw Error('需要原交易任务列出的现货交易对');
  const rows=[], gaps={}, page=tab.playwright;
  const needsLogin=async()=>/登录会话已超时|执行安全验证|通过通行密钥验证|请使用通行密钥完成验证|(?:link|button) "登录"/.test(await page.domSnapshot());
  for (const pair of new Set(pairs)) {
    const url='https://www.binance.com/zh-CN/trade/'+pair+'?type=spot';
    await tab.goto(url);
    if (await tab.url()!==url) { gaps[pair]='PAGE_CHANGED'; break; }
    const entry=page.getByRole('button',{name:'手续费等级',exact:true});
    const detail=page.getByRole('tooltip').filter({hasText:'您的费率等级'});
    try {
      await entry.waitFor({state:'visible',timeoutMs:9000});
      if (await needsLogin()) { gaps[pair]='LOGIN_REQUIRED'; break; }
      if (!await detail.isVisible()) await entry.click({timeoutMs:3000});
      await detail.waitFor({state:'visible',timeoutMs:5000});
    } catch (error) {
      if (!/timeout|timed out/i.test(String(error))) throw error;
      if (await tab.url()!==url || await needsLogin()) { gaps[pair]='SESSION_UNAVAILABLE'; break; }
      gaps[pair]='DETAIL_UNAVAILABLE'; continue;
    }
    const row=await binanceSpotFee(tab,detail);
    const lines=row.original.split('\n').map(s=>s.trim()).filter(Boolean);
    if (row.url!==url || lines[2]!==pair.replace('_','/') || lines[4]!=='没有BNB可用' || lines[6]!=='Taker(吃单)') {
      gaps[pair]='CHECK_FEE_BASIS'; continue;
    }
    rows.push(row);
  }
  return {spot_fees:rows.length?{rows,as_of:rows[rows.length-1].as_of}:null,gaps};
}

async function binancePositions(tab) {
  const url=await tab.url(), page=tab.playwright;
  const address=new URL(url);
  const inverse=/^\/zh-CN\/(?:delivery|cmfutures)\/[A-Z0-9]+USD(?:_(?:PERP(?:ETUAL)?|(?:NEXT_)?QUARTER|\d+))?$/i.test(address.pathname);
  if (address.origin!=='https://www.binance.com' || (!inverse && !/^\/zh-CN\/futures\/[A-Z0-9_]+(?:USDT|USDC)(?:_\d+)?$/i.test(address.pathname)))
    throw Error('需要对应产品的币安合约仓位页');
  const snapshot=await page.domSnapshot();
  if (/登录会话已超时|执行安全验证|(?:link|button) "登录"/.test(snapshot))
    throw Error('需要登录主账户后再核对仓位');
  const count=snapshot.match(/tab "仓位\s*\((\d+)\)" \[selected\]/);
  if (!count || !snapshot.includes('checkbox "隐藏其他合约":')) throw Error('当前页没有展示全部合约仓位');
  const result={url,as_of:new Date().toISOString(),product:inverse?'COIN-M':'USD-M',all_symbols:true,count:Number(count[1]),rows:[],complete:false};
  const orders=snapshot.match(/tab "当前委托\s*\((\d+)\)"/);
  if (orders) result.open_order_tab_count=Number(orders[1]);
  if (!result.count) {
    if (!snapshot.includes('暂无仓位')) throw Error('空仓页面尚未加载');
    result.complete=true;
    return result;
  }
  const tables=await page.evaluate(()=>[...document.querySelectorAll('table,[role=table]')].filter(t=>t.getBoundingClientRect().height)
    .map(t=>({columns:[...t.querySelectorAll('th,[role=columnheader]')].map(n=>n.innerText),
      rows:[...t.querySelectorAll('tr,[role=row]')].map(tr=>[...tr.querySelectorAll('td,[role=cell]')].map(c=>c.innerText)).filter(r=>r.length)})));
  const labels=tables.filter(t=>t.columns.some(s=>/开仓均价|开仓价格/.test(s)) && t.columns.some(s=>/数量|仓位大小/.test(s)));
  if (labels.length!==1) throw Error('需要可核原币数量的仓位明细，保留上次记录');
  const table=labels[0], index=pattern=>table.columns.findIndex(s=>pattern.test(s));
  for(const row of table.rows){
    const contract=row[index(/合约|交易对/)]||'';
    let symbol=contract.match(/\b([A-Z0-9_]+(?:USDT|USDC)(?:_\d+)?)\b/)?.[1];
    if(inverse){
      symbol=contract.match(/\b([A-Z0-9]+USD_(?:PERP|\d{6}))\b/)?.[1];
      const perpetual=contract.match(/\b([A-Z0-9]+USD)\s*CM/);
      if(!symbol && perpetual && /永续|Perp/i.test(contract)) symbol=perpetual[1]+'_PERP';
    }
    const size=row[index(/数量|仓位大小/)]?.match(/^([+-]?[\d,.]+)\s*([A-Z0-9]+|张|Cont)$/i);
    const entry=row[index(/开仓均价|开仓价格/)]?.match(/^([\d,.]+)(?:\s*(?:USDT|USDC|USD))?$/);
    if(!symbol||!size||!entry||(inverse?!/^(?:张|Cont)$/i.test(size[2]):size[2]!==symbol.replace(/(?:USDT|USDC)(?:_\d+)?$/,''))) continue;
    const side=(row[index(/方向/)]||'')+' '+contract;
    const short=/做空|空头|Short/i.test(side)||size[1][0]==='-';
    const long=/做多|多头|Long/i.test(side)||size[1][0]==='+';
    const leg=short===long?null:short?'SHORT':'LONG';
    if(leg) result.rows.push({symbol,leg,quantity:size[1].replace(/^[+-]/,''),entry_price:entry[1]});
  }
  result.complete=result.rows.length===result.count;
  if (!result.rows.length) throw Error('缺少可核实的合约仓位行');
  return result;
}

async function binanceExport(tab, kind, period, requested, product) {
  const page=tab.playwright, url=await tab.url();
  if(new URL(url).origin!=='https://www.binance.com'||new URL(url).pathname!=='/zh-CN/my/download-center') throw Error('需要官方数据下载中心');
  const label={'USD-M':'U本位合约','COIN-M':'币本位合约'}[product];
  if(!label||!requested||!(await page.domSnapshot()).split('\n').some(l=>l.trim()==='- generic: '+label))
    throw Error('先核对产品和生成时点，再绑定下载行');
  const rows=await page.getByRole('row').all();
  for(const row of rows){
    const cells=await row.getByRole('cell').allTextContents({timeoutMs:3000});
    if(cells[0]===requested&&cells[1]===kind&&cells[2]===period&&cells[3]==='已生成')
      return {url,kind,requested:cells[0],period:cells[2],product,selected_product:product};
  }
  throw Error('这个日期区间的原始导出尚未完成');
}

// A specific matched movement is not a statement window. Retain only the two
// displayed stock-conversion legs and reject an ambiguous or clipped second.
async function binanceStockConversion(tab, displayedTime) {
  const url=await tab.url(), page=tab.playwright;
  if(new URL(url).origin!=='https://www.binance.com' || new URL(url).pathname!=='/zh-CN/my/wallet/history/overview'
     || !(await page.domSnapshot()).includes('tab "总览" [selected]')) throw Error('需要主账户资金流水总览');
  const filters=await page.getByRole('combobox').allTextContents({timeoutMs:3000});
  if(filters[0]!=='类型总览'||filters[2]!=='资产全部') throw Error('需要同时查看兑换两侧的流水');
  const table=page.getByRole('table').filter({has:page.getByRole('columnheader',{name:'类别',exact:true})});
  const columns=await table.getByRole('columnheader').allTextContents({timeoutMs:3000});
  const rows=await table.evaluate((node,at)=>{
    const all=Array.from(node.querySelectorAll('tbody tr'),r=>Array.from(r.children,c=>c.innerText.trim()))
      .filter(row=>row.length===5 && /^\d{4}\/\d\d\/\d\d /.test(row[0]));
    if(!all.length || all[0][0]<=at || all[all.length-1][0]>=at) return [];
    return all.filter(row=>row[0]===at && ['股票 - 代币兑换','bStock - 代币兑换'].includes(row[1]))
      .map(row=>row.slice(0,4));
  },displayedTime);
  if(rows.length!==2) throw Error('未看到同一秒完整且唯一的股票和代币兑换两侧');
  return {url,as_of:new Date().toISOString(),columns,rows,display_offset_minutes:-new Date().getTimezoneOffset()};
}

async function binanceBotHistory(tab) {
  const url=await tab.url(), page=tab.playwright;
  if(url!=='https://www.binance.com/zh-CN/my/orders/trading-bots/tradehistory')
    throw Error('需要主账户现货机器人历史成交');
  if(!(await page.domSnapshot()).includes('tab "现货交易" [selected]')) throw Error('需要现货范围');
  const filters=await page.getByRole('combobox').allTextContents({timeoutMs:3000});
  if(JSON.stringify(filters)!==JSON.stringify(['基础币','报价币','方向'])) throw Error('请选择全部币种和方向');
  const dates=await page.getByRole('textbox',{name:'YYYY-MM-DD'}).evaluateAll(es=>es.map(e=>e.value));
  if(dates.length!==2) throw Error('需要原查询日期');
  const columns=await page.getByRole('columnheader').allTextContents({timeoutMs:3000});
  if(columns.join('|')!=='时间|交易对|方向|价格|完全成交|手续费|角色|成交额') throw Error('成交列变化');
  const pages=page.locator('a.bn-pagination-item');
  if(await pages.count()) await pages.filter({hasText:/^1$/}).click();
  const rows=[],seen=new Set();
  for(let i=1;;i++) {
    const batch=await page.getByRole('table').evaluate(e=>[...e.querySelectorAll('tbody tr')]
      .map(r=>[...r.querySelectorAll('td')].map(c=>c.innerText.trim())).filter(r=>/^\d{4}-/.test(r[0])));
    if(!batch.length&&!/暂无记录|无记录/.test(await page.domSnapshot())) throw Error('成交历史未加载');
    const signature=JSON.stringify(batch);
    if(seen.has(signature)) throw Error('分页未更新');
    seen.add(signature); rows.push(...batch);
    const next=pages.filter({hasText:new RegExp('^'+(i+1)+'$')});
    if(!await next.count()) break;
    await next.click();
  }
  return {url,as_of:new Date().toISOString(),first_date:dates[0],last_date:dates[1],
    display_offset_minutes:-new Date().getTimezoneOffset(),product:'SPOT',
    all_assets:true,all_sides:true,all_pages:true,columns,rows};
}

async function binanceRecurringOrders(tab) {
  const page = tab.playwright, url = await tab.url();
  if (url !== 'https://www.binance.com/zh-CN/my/orders/convert/recurringorder')
    throw Error('需要主账户闪兑的定投历史');
  const snapshot = await page.domSnapshot();
  const period = snapshot.match(/generic: (最近7天|近30天|近90天)/)?.[1];
  const filters = await page.getByRole('combobox').allTextContents({timeoutMs:3000});
  if (!period || !filters.some(t=>/钱包\s*所有/.test(t)) ||
      (await page.getByRole('combobox',{name:'币种'}).innerText({timeoutMs:3000})).trim() !== '币种')
    throw Error('请选择完整时间窗口、所有钱包与所有币种');
  const header = await page.getByRole('columnheader').allTextContents({timeoutMs:3000});
  const columns = ['创建时间','卖出','买入','结算日期','计划 ID','状态'].map(name=>header.indexOf(name));
  if (columns.some(i=>i<0)) throw Error('需要定投成交日期、状态、实际两腿和计划标识');
  const pageOne = page.locator('.bn-pagination-item').filter({hasText:/^1$/});
  if (await pageOne.count()) await pageOne.click();
  const rows = [], seen = new Set();
  for (let i=1;;i++) {
    const active = page.locator('.bn-pagination-item.active');
    if (await active.count()) await active.filter({hasText:new RegExp('^'+i+'$')}).waitFor({state:'visible'});
    const batch = await page.evaluate(index=>Array.from(document.querySelectorAll('table tbody tr'))
      .map(tr=>Array.from(tr.querySelectorAll('td'),c=>c.innerText.trim()))
      .map(row=>index.map(j=>row[j])).filter(row=>/^\d{4}-\d\d-\d\d /.test(row[0])),columns);
    if (!batch.length && !/暂无(数据|记录)|无记录/.test(await page.domSnapshot()))
      throw Error('无法确认定投历史是否加载完成');
    const signature=JSON.stringify(batch);
    if (seen.has(signature)) throw Error('定投分页未返回新记录');
    seen.add(signature);
    for (const [created,spent,received,settled,plan,status] of batch)
      rows.push({created,spent,received,settled,plan,status});
    const next=page.locator('.bn-pagination-next:not(.disabled)');
    if (!await next.count()) break;
    await next.click();
  }
  return {url,period,all_pages:true,all_wallets:true,all_assets:true,
          display_offset_minutes:-new Date().getTimezoneOffset(),as_of:new Date().toISOString(),rows};
}

async function binanceEarnRewards(tab) {
  const page = tab.playwright, url = await tab.url();
  if (url !== 'https://www.binance.com/zh-CN/my/earn/history/simple-earn/flexible')
    throw Error('需要主账户活期理财奖励历史');
  const filters = await page.evaluate(()=>[...document.querySelectorAll('[class*=select-trigger]')]
    .filter(e=>e.getBoundingClientRect().width).map(e=>e.innerText.trim()));
  if (!filters.some(s=>/^币种\s+所有$/.test(s)) || !filters.some(s=>/^类型\s+奖励$/.test(s)))
    throw Error('选择所有币种、类型奖励，然后点搜索');
  const period = filters.find(s=>/^时间\s/.test(s)) || '';
  const days = period.match(/近\s*(7|30|90|180)\s*天/);
  const localDate = t => [t.getFullYear(), String(t.getMonth()+1).padStart(2,'0'), String(t.getDate()).padStart(2,'0')].join('-');
  const now = new Date(), first = new Date(now);
  if (days) first.setDate(first.getDate() - Number(days[1]) + 1);
  const dates = days ? [localDate(first),localDate(now)] : (period.match(/\d{4}[-/]\d{2}[-/]\d{2}/g)||[]).map(s=>s.replaceAll('/','-'));
  const headers = await page.getByRole('columnheader').allTextContents({timeoutMs:3000});
  if (dates.length !== 2 || headers.join(',') !== '日期,币种,金额,类型')
    throw Error('需核对奖励范围和日期、币种、金额、类型四列表头');
  const active=page.locator('.bn-pagination-item.active'), one=page.locator('.bn-pagination-item').filter({hasText:/^1$/});
  if (await one.count() && (await active.innerText()).trim() !== '1') await one.click();
  const results=[], signatures=new Set();
  for (let n=1;;n++) {
    if (await active.count()) await active.filter({hasText:new RegExp('^'+n+'$')}).waitFor({state:'visible'});
    const rows=await page.evaluate(()=>[...document.querySelectorAll('tbody tr')].map(r=>
      [...r.querySelectorAll('td')].map(c=>c.innerText.trim())).filter(c=>c.length===4 && c.some(Boolean)));
    if ((!rows.length && !/暂无(数据|记录)|无记录/.test(await page.domSnapshot())) ||
        rows.some(r=>r.some(s=>!s) || !/^\d{4}\/\d{2}\/\d{2}/.test(r[0])))
      throw Error('活期奖励页未读全');
    const signature=JSON.stringify(rows);
    if (signatures.has(signature)) throw Error('等待奖励分页刷新后重读该区间');
    signatures.add(signature);
    results.push(...rows);
    const next=page.locator('.bn-pagination-next:not(.disabled)');
    if (!await next.count()) break;
    const previous=page.getByRole('row')
      .filter({has:page.getByRole('cell',{name:rows[0][0],exact:true})})
      .filter({has:page.getByRole('cell',{name:rows[0][1],exact:true})})
      .filter({has:page.getByRole('cell',{name:rows[0][2],exact:true})});
    await next.click();
    await previous.first().waitFor({state:'hidden',timeoutMs:10000});
  }
  return {url,first_date:dates[0],last_date:dates[1],all_pages:true,all_assets:true,type:'奖励',
          display_offset_minutes:-now.getTimezoneOffset(),as_of:new Date().toISOString(),rows:results};
}

async function binanceFinanceExport(tab, scope, period, requested) {
  const kinds = {spot_trades: '现货 - 交易历史', bot_trades: '交易机器人 - 交易历史', account_activity: '资金流水',
                 convert_orders: '闪兑 - 订单历史', recurring_orders: '闪兑 - 定投历史', earn_reward_export: '理财 - 赚币',
                 rwusd_redemptions: '理财 - 赚币'};
  const url = await tab.url();
  if (url !== 'https://www.binance.com/zh-CN/my/download-center' || !kinds[scope])
    throw Error('请核对主账户下载中心和导出类型');
  let detail={};
  if (scope==='earn_reward_export' || scope==='rwusd_redemptions') {
    const subtype=scope==='earn_reward_export'?'活期 - 奖励':'RWUSD - 赎回';
    const screen=await tab.playwright.domSnapshot();
    if (!screen.includes('generic: '+subtype) || !/generic: 信息显示\s+[-] generic: 全部/.test(screen))
      throw Error('需核对原下载中心的理财子类型与全部信息选择');
    detail={subtype,all_assets:true};
  }
  const rows = await tab.playwright.getByRole('row').all();
  for (const row of rows) {
    const cells = await row.getByRole('cell').allTextContents({timeoutMs:3000});
    if (cells[0] === requested && cells[1] === kinds[scope] && cells[2] === period && cells[3] === '已生成')
      return {url, kind: cells[1], requested: cells[0], period: cells[2], as_of: new Date().toISOString(), ...detail};
  }
  throw Error('未找到该时间和产品的已生成原件');
}

async function binanceSave(receiver, dashboard, identity, scopes) {
  const destination=new URL(await receiver.url());
  if(destination.protocol!=='http:'||destination.hostname!=='127.0.0.1')throw Error('只允许本机接收页');
  await dashboard.reload();
  await dashboard.playwright.getByText('UID',{exact:true}).waitFor({state:'visible'});
  const finalIdentity=await binanceIdentity(dashboard);
  if(finalIdentity.uid!==identity.uid)throw Error('主账户已切换');
  const view={...identity,uid_after:finalIdentity.uid,...scopes};
  await receiver.playwright.getByRole('textbox',{name:'网页读取结果'}).fill(JSON.stringify(view));
  await receiver.playwright.getByRole('button',{name:'保存至本机 Docker'}).click();
  return receiver.playwright.domSnapshot();
}

// Read the filled constituents of each native stock order. The venue exposes its full
// order number and order-level fee in this view, including for fractional executions.
async function binanceStockOrders(tab) {
  const page=tab.playwright, url=new URL(await tab.url());
  if(url.origin!=='https://www.binance.com'||url.pathname!=='/zh-CN/my/orders/stocks/orderhistory')
    throw Error('请在已登录的股票委托记录查询区间内读取');
  const dates=await page.getByRole('textbox').evaluateAll(es=>es.map(e=>e.value).filter(v=>/^\d{4}-\d\d-\d\d$/.test(v)));
  const start=Number(url.searchParams.get('startTime'));
  if(dates.length!==2||!dates.every(d=>/^\d{4}-\d\d-\d\d$/.test(d))||!start) throw Error('需要网页已采用的日期区间');
  const pages=page.locator('a.bn-pagination-item').filter({visible:true});
  if(await pages.count()) await pages.and(page.getByText('1',{exact:true})).click();
  const rows=[],seen=new Set();
  let current=1;
  for(;;){
    const list=page.getByRole('table').filter({has:page.getByRole('columnheader',{name:'创建时间',exact:true})})
      .locator(':scope > tbody > tr.bn-web-table-row-level-0');
    const count=await list.count();
    if(!count && !/暂无(?:数据|记录)|没有(?:数据|记录)/.test(await page.domSnapshot())) throw Error('委托记录尚未加载');
    for(let j=0;j<count;j++){
      const row=list.nth(j);
      const cells=await row.evaluate(e=>Array.from(e.children,n=>n.innerText));
      if(cells.length!==12) throw Error('股票委托字段变化');
      if(!Number(cells[9].replace(/[^0-9.]/g,''))&&!cells[11].includes('成交')) continue;
      if(!await row.evaluate(e=>!!e.nextElementSibling?.querySelector('table')))
        await row.getByRole('cell').first().locator('svg').click();
      const detail=await row.evaluate(e=>{
        const child=e.nextElementSibling;
        return {id:child?.innerText.match(/订单号\s*([\w-]+)/)?.[1],
          columns:Array.from(child?.querySelectorAll('th')||[],x=>x.innerText),
          fills:Array.from(child?.querySelectorAll('tr')||[],tr=>Array.from(tr.children,c=>c.innerText))
            .filter(r=>/^\d{4}-/.test(r[0]))};
      });
      if(!detail.id||seen.has(detail.id)||!detail.fills.length||!detail.columns.includes('股数')||!detail.columns.includes('价格'))
        throw Error('缺少独立成交记录或换页尚未完成');
      seen.add(detail.id);
      rows.push({order_id:detail.id,asset:cells[2].split('\n')[0],side:cells[4].split('\n')[0],
        fee:cells[8],total:cells[9],status:cells[11],fills:detail.fills});
    }
    const next=pages.and(page.getByText(String(current+1),{exact:true}));
    if(!await next.count()) break;
    const first=await list.first().innerText({timeoutMs:3000});
    await next.click();
    await list.first().filter({hasText:first}).waitFor({state:'hidden',timeoutMs:5000});
    current++;
  }
  return {url:url.href,as_of:new Date().toISOString(),all_pages:true,first_date:dates[0],last_date:dates[1],
    display_offset_minutes:(Date.parse(dates[0]+'T00:00:00Z')-start)/60000,rows};
}
