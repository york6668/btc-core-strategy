// Execute this installed reader in the desktop CUA session. Keep observations in its
// bindings until submitting them to the short-lived local receiver. It has no API keys.
async function binanceIdentity(tab) {
  const url = await tab.url();
  if (url !== 'https://www.binance.com/zh-CN/my/dashboard') throw Error('需要币安主账户总览');
  const match = (await tab.playwright.domSnapshot()).match(/generic: UID\s*\n\s*- generic: "?(\d+)"?/);
  if (!match) throw Error('本次无有效网页会话');
  return {identity_url: url, uid: match[1]};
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
  try {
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
    const cells = await rows.evaluateAll(es => es.map(e => [...e.children].map(c => c.innerText.split('\n'))));
    const seen = new Set();
    const result = {url, as_of:new Date().toISOString(), currency:'USD', complete:cells.length > 0 && reachedEnd,
      row_count:cells.length, rows:[]};
    const listing = await page.domSnapshot();
    if (!cells.length && /暂无资产|暂无数据|没有资产/.test(await page.locator('.pc-coin-view').innerText({timeoutMs:3000}))) result.complete=true;
    if (await page.getByRole('textbox',{name:'搜索'}).first().evaluate(e=>e.value) ||
        /(?:下一页|加载更多|显示更多资产)/.test(listing)) result.complete = false;
    for (const cell of cells) {
      const [symbol,name] = cell[0], [quantity,value] = cell[1];
      if (seen.has(symbol) || !/^\$[\d,.]+$/.test(value)) { result.complete=false; continue; }
      seen.add(symbol);
      const item = {symbol,name,quantity,value_usd:value.slice(1),wallets:[],wallets_complete:false};
      for (const parts of cell.slice(2)) {
        const label = parts.findIndex(text => /^(浮动盈亏|未实现盈亏|Floating P&L|Unrealized P&L)$/i.test(text.trim()));
        if (label < 0) continue;
        const usd = parts[label + 1]?.trim().match(/^([+−-]?)\$([\d,]+(?:\.\d+)?)$/);
        if (usd) item.floating_pnl_usd = (usd[1] === '−' ? '-' : usd[1]) + usd[2].replace(/,/g, '');
      }
      result.rows.push(item);
      if (Number(value.slice(1).replace(/,/g,'')) <= 10) continue;
      const row = rows.filter({has:page.getByText(symbol,{exact:true})});
      if (await row.count() !== 1) { result.complete=false; continue; }
      const parts = () => row.evaluate(e => {
        const sibling=e.nextElementSibling;
        if (!sibling || sibling.classList.contains('group') || sibling.getBoundingClientRect().height < 1) return [];
        return [...(sibling.firstElementChild?.children || [])].map(el => el.innerText.split('\n').slice(0,2));
      });
      let detail=await parts();
      if (!detail.length) { await row.click(); detail=await parts(); }
      if (!detail.length || detail.some(a=>a.length!==2 || !/^[\d,.]+$/.test(a[1]))) {result.complete=false;continue;}
      const total=await row.evaluate(e=>e.children[1].innerText.split('\n'));
      if(!/^[\d,.]+$/.test(total[0]) || !/^\$[\d,.]+$/.test(total[1])) {result.complete=false;continue;}
      item.quantity=total[0]; item.value_usd=total[1].slice(1); item.as_of=new Date().toISOString();
      item.wallets=detail.map(([wallet,quantity])=>({wallet,quantity}));
      item.wallets_complete=true;
    }
    if (await rows.count()!==cells.length) result.complete=false;
    result.as_of=new Date().toISOString();
    return result;
  } finally {
    if (restore && restore!=='USD-$') {
      await menu.click();
      await page.getByText(restore,{exact:true}).click();
    }
  }
}

async function binancePositions(tab) {
  const url=await tab.url(), page=tab.playwright;
  const address=new URL(url);
  const inverse=/^\/zh-CN\/delivery\/[A-Z0-9]+USD(?:_\w+)?$/.test(address.pathname);
  if (address.origin!=='https://www.binance.com' || (!inverse && !/^\/zh-CN\/futures\/[A-Z0-9_]+(?:USDT|USDC)(?:_\d+)?$/.test(address.pathname)))
    throw Error('需要对应产品的币安合约仓位页');
  const snapshot=await page.domSnapshot();
  const count=snapshot.match(/tab "仓位\s*\((\d+)\)" \[selected\]/);
  if (!count || !snapshot.includes('checkbox "隐藏其他合约":')) throw Error('当前页没有展示全部合约仓位');
  const result={url,as_of:new Date().toISOString(),product:inverse?'COIN-M':'USD-M',all_symbols:true,count:Number(count[1]),rows:[],complete:false};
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
    const leg=/做空|空头|Short/i.test(side)||size[1][0]==='-'?'SHORT':
      /做多|多头|Long/i.test(side)||size[1][0]==='+'?'LONG':null;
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
