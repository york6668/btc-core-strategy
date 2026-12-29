# 交易系统主任务

每轮对本人给出一个可以执行或明确待核的选择，说明为什么、多少、何时、承担什么风险、何时改判。保留未受影响的事实与结论。先独立冻结公开市场，再绑定本人账户。只做分析、建议和原已授权报告，禁止交易、划转、代签或推定用户执行。

## 使用统一入口

项目内先用 `btc-core status` 核在途与 native_entry。仅按实际登记身份 `enter --run-id … --briefing`，已结束复用原结果。解析完整 JSON，本轮保存 `store('pin',e.pin)` 和 `store('adapter',e.adapter)`。只展示 `Object.values(e.guidance).join("\n\n")`，取数前一次读全同版任务、Skill、项目方法、闭环、有效决定和价值因子。按该版本执行，已读不重读。

启动后每次使用 functions.exec 都从以下两行开始，首行放在整个单元开头。短操作完成即返回。把上限改成一秒，会让正常操作反复多花一次往返。

```javascript
// @exec: {"yield_time_ms":90000,"max_output_tokens":32000}
const h=eval(load('adapter'))({tools,load,store}).client(load('pin'))
```

用 `h.copy(对象)` 复制当前 JSON 数据。本机单元无 structuredClone、Buffer 或 Node 模块。`await h.guide()` 返回章节名数组，直接选名。`await h.guide(章节名)` 返回正文字符串，`await h.spec()` 查接口目录。`text(await h.spec('personal','portfolio_decision','hedge_advice'))` 给同版原生入口的实际字段、必填项和嵌套说明，主机代取的原件与目标由入口绑定。返回按短方法名索引的对象，查 `(await h.spec('hedge_advice')).hedge_advice.fields.result.description` 读该字段说明，不对对象作字符串切片。组合各成员的说明取 `portfolio_decision.fields.decisions.items.properties.result.description`，没有 personal_decision 接口。组合与保护分开核，只在同一问题第一次需要时取说明。保护为 `h.guide("保护")`，复评与交付为 `h.guide("有效复评","成稿与实收")`。performance 等是 personal 的字段。查询接口时用方法名，取字段用 h.fields 或相应方法的参数。下文方法会自动补齐已说明的绑定字段。上述六份方法在入口已读，补充章节与对应阶段一起读。下文章节名直接传给 h.guide。只查适用段，不逐次查源码、运行目录、历史验证和整份手册。

## 同轮取证和等待

1. 公开阶段只用本机正式公开接口与结构化原件。`const v=await h.open()` 先登记，再一次取证并读公开底稿，不提前或并发读后续项。用 `text(h.concise(v))` 读变化、到期、行情、周期反证。windows 按 periods 和 sources 分组，按每个来源的 fields 逐列对应 measurements，保留独立时间、缺值与实际覆盖。
2. 同单元核 `h.concise(v,'prices')` 的逐项估值、经营缺口和反证，`h.concise(v,'base')` 同时给已核公开底稿、风险、情景、原件、挂牌品种报价、底层股、基金历史与资金流依据。首读主视图按有效性给 `prior_fund_flow`、`prior_fund_flow_window`、`fund_flow_basis` 和 `source_index` 的原件引用。按实际经济日、版本及可用范围比较，宏观的前次读数不当成本轮新证。需补证时在补完的同一单元读 base。完整原值在 v、v.work 和 v.writing。精确用 `await h.fields('public',v.changes.key,['source_index',['windows','4h']])`，至多 64 条路径。字段路径从原公开或个人对象根开始，也可按 `work` 和公开 `writing` 原路径取。h.fields 返回数组，各项为 {path,present,value}，按 present 核存在性。已有 v 时直接读 v.work，不要为猜字段反复取公开全文。`v.current_market` 只有引用，直接可读的判断在 `v.work.previous`。原估值只用于查证，用 h.fields 查 `['current_market','payload','result','valuations',名称]`。只取一项时不要将所有原件目录和全文同时打印。每批 1 至 16 份原件用 `h.get('source',{digests})`。缺失、截断和 detail_required 仅回相应原件。
3. `h.get(短方法名,参数)` 读，public、personal 无参数默认 work，完整字段按路径取。`h.put(短方法名,本轮稳定英文标签,参数)` 写，已解业务回包。固定版本、身份、版本号和终端由入口绑定。业务正文不入 store、argv、脚本、临时文件和日志。同意图只交一次，查 `h.state(短方法名,标签)`。明确业务校验失败才改正输入用新标签。未知、已受理或在途先核原效果。拒绝按原范围停止。
4. 只重算变化实际影响的决定。按 changed、removed、affected、source_refresh、expired_inputs 与 review 分辨价格、经营、政策、余额、持仓和委托。`changes.due` 统计全体到期未核的条件。个人 `review_targets` 和 `monthly_rechecks` 列组合观察，独立保护另在 `work.hedge.review`。settled 只说明原结果。即使 due 为 0，方法改变、重判、风险、保护、应发和未结义务仍须独立核对。晚到按实际获知时间使用。

公开未冻结跨整点，用同轮 `const {view:v}=await h.observe()`，核 refreshed_from、market_cutoff 和新反证。补证或键过期重取对应阶段的 work。冻结后不换市场，核个人决定和报价时效。以上情形不能直接结束本轮。旧轮仅核原操作与未结反馈。

普通轮按下列依赖组织调用，核模型往返中位不超过 14 次。每行可在一次 functions.exec 内按顺序 await。仅执行适用项，实际有变更时补足取证和研判。

1. 主入口顺序核 status 和 enter，读全同版方法。一次取 e.pin、e.adapter 和 Object.values(e.guidance)，核原生身份与既有终态。
2. `const v=await h.open();text(h.concise(v));text(h.concise(v,'prices'));text(await h.guide('市场字段'))`。需要宏观、来源筛选或市场字段时，同单元取 `const forms=await h.spec("public","market");text(forms.public.fields.macro);text(forms.public.fields.source_history)` 等相应字段。已跨整点先刷新未冻结输入。
3. 仅补实际影响决定的缺口。需要报价时用 `const {observations,books,gaps,view:v}=await h.offers(标签,报价请求,窗口数组);text({observations,gaps,base:h.concise(v,'base')})`。股票代币可按本次 `bstocks.spot_pairs` 传登记代码或完整交易对，两者只选一个。原股另传 symbol 和 currency=USD。无报价只用 `h.observe(窗口数组)` 取 observations 和 view。核新证据、反证和变化后的键，原件的来源、成交时点和盘口直接取 v.work 对应值。
4. 形成独立市场判断。`const m=h.adopted(await h.market(标签,公开键,已核判断));text(m)`。核实本轮 market_binding 后同单元 `const p=await h.get('personal');text(h.concise(p))`。同单元取本轮确实需要的组合和保护字段。
5. `const {p,q,monthly}=await h.pricing(标签,个人键,{baskets,amounts,protect});text({q,monthly})`。核每币支付、敞口、未结与条件委托、费用、各档增量和等待代价。需要完整计算时从 `q.detail(组键)` 选字段。已取得 p 时直接核 p.work 和对应条款，完整计算、全部成员和整章方法分开按需显示。对确已到期且需要核实的保护样本，同一单元从 p.protection_due.items 选原项交 h.sample。
6. 按依赖提交组合和独立保护，用 h.adopted 各核一次。可以在同一单元依次提交，前一项改变依赖时用新的个人键。跨单元重新取当前有效资料，不缓存业务正文。
7. 采用后同单元 `const check=await h.checks();text(check.summary)`。核到期待办、实收和变动。只在有需要时取保护样本，逐项判断，交复评并核回执。
8. 已核无未结工作，明确要静默结束时用 `const c=await h.checks();text(await h.closeIfSilent(标签,c,{outcome:'SILENT',reason,evidence}))`，前述 c 仍有效则直接用。其他情况用 h.assess。核返回的实际结果，要求报告就继续同轮交付，已经评估的同一意图不重复提交。

合并取数沿用首行的输出预算，按字段输出。先看变动和适用条款，已读的接口说明、原件、同版方法不重复展开。每个单元取回的完整结果留在该单元。实际截断时补核被截掉且影响判断的部分。同单元按真实依赖顺序 await。未拿到关键材料或出现异常时保留独立核对，不为控制次数跳过判断、风险或送达。工具让出后沿原 cell 充分等待。未到期且下轮仍能核验的事项不阻塞当前判断。若缺某次观察确实会改变本轮决定，并能在风险与送达期限前取得，按目标时刻减当前时间，一次等待相应毫秒。不得按秒或分钟轮询、倒填或错过原窗口。

展示使用 business_version。引用只用服务返回的原 kind、object_id、version、digest。选取 market_binding 时保留源字段，不能推算编号或加展示字段。

## 原件核对

按需读 `await h.guide('公开取证')`。市场来源只查 `work.source_index.market.version` 当前可用原件。没有索引时按本轮实际缺项补证，不试旧版编号。核 holding_inputs、holding_input_gaps、辅助来源与原有研究。每个事实分清观察、披露、实际取得和登记时间。同源线索不重复计。新原件用 `evidence {source,url,observed_at,retrieved_at,content}`。

美国比特币现货基金申赎只用获准的有表头原表。`READ_NATIVE` 只查登记原件和正式数据接口，不用 web.run 的 open、find 或网页摘抄。按需交 `result.fund_flow={source,dates:['YYYY-MM-DD'],funds:['IBIT','FBTC']}`，source 为本轮 evidence 中的 BLOB，dates 为实际美东日期，funds 可省略。服务计算数额并生成 `assessments.BTC_ETF`，禁止手填或整包继承。缺原表则省略，明确哪些申赎待核、如何影响判断，不引用旧数，不等待。正文要列数额时直接引用本轮生成的完整原句。

本轮按已闭合数据决策。上一版曾取的整点后五分钟、十分钟行情只说明当时发生了什么，不产生本轮等待。无明确到期条件时不预定未来整点或后继柱，不用 setTimeout 或反复 wait 延后本轮。先核 `v.closed_hour` 的起止、各场所 rows、missing_times 和需另取的 separate。K 线不含终点，OI 核首尾。确需补最近完整区间时用 `const {observations,view}=await h.observe([{step_seconds:300,count:2,venues}])`，多段一并传入，按服务时间计算，不自行推算未来终点。

已有明确观察起止的多市场取证用 `const {observations,view:v}=await h.observe([{start,end,step_seconds,venues}])`，有多段就按观察事项合并在同一数组。同一未冻结市场明确需要的小时或五分钟固定区间已开始、距其闭合仅剩 30 秒以内时，h.observe 在未冻结的公开阶段把这批请求合并等到原终点一次，随后才取闭合数据。其余未来终点在登记前整批退回。已闭合项可独立处理。指定区间不得截短、倒填或提前重试，普通对照按根数取。`observations[i].venues[name].rows` 是按时间排序的对象，最后一条用 `Object.values(rows).at(-1)`，先核实际时点与缺口。按顺序核各项 `venues` 和新 `v.changes`，只把本轮实际采用的 `evidence` 交给 `h.market`，用 `v.changes.key`。单取 `h.btc(start,end,step_seconds,venues)` 后须重读 work。start、end 为含时区的开盘起点和不含在内的终点，按 3600 秒或 300 秒对齐；venues 明列适用的 USDT、USDC、PERP、OI、COINBASE、KRAKEN、BITSTAMP。先核已闭合小时和实际需要的后继窗口，不为凑反馈重读整包或自行写抓取代码。缺失看每项 missing_times、failures。after_market_cutoff 需单列，不计为原快照时已知，不能把研究价当派发可执行价。

每项新问题给 `id,criterion,review_at,observation_end,close_at` 及会改变的决定。按最后一个实际观察、披露时差和取证机会定界。只评窗口内事实，确有机会才在关闭前给 next_review_at，关闭即退出。市场无额外定时验证时明确 `conditions:[]`，继续写可推翻结论的 risks 和有效期。不得专为每小时复查或为通过校验新造窗口。

## 研判与个人决定

`await h.market('public1',v.changes.key,{result,thesis_reviews,condition_reviews,evidence})` 交独立判断。无原条件要评价时省略 condition_reviews 或交空数组，均不会核销任何条件。服务核新来源、版本、市场证据和原周期 target。市场、组合和独立保护三类成功回执都用 `text(h.adopted(回执))` 核精确身份、正式动作、期限和主要限制，完整原始回包留在同一单元按需读取。不要打印整份证据树。先读 `await h.guide('市场字段')`，按需读产品估值、周期核对或市场采用。

- `conclusion,primary,alternatives,cross_market,findings,valid_until,conditions,assessments,valuations`。当前有周期论点时主情景和备选各给 `{source,quote,implication}`。按本轮核准的 `work.previous.scenario_sources` 选原论点和原句，明确当前价格含义。`cross_market` 为数组，逐组给 markets、primary、与备选等长的 alternatives、participation。`findings` 含 markets 的 BTC、SPX、NDX 各自 conclusion、reason，opportunities 的 conclusion、tradeoff，crosscheck 的 conclusion、reason，risks 数组各 source、condition、consequence、report。相同后继窗口的数字只在定价处展开，情景和交叉验证分别写含义和反证。findings 不嵌入 assessment 或 price_implication 的整段原句。
- `assessments` 只交本轮有效且有用途的独立判断，键与 valuations 分开。需评估保护时在公开阶段用 `assessments['BTCUSDT-PERP']` 判断跨周期证据的经济含义，列入本轮采用的真实原件。服务从整点行情和已引用的闭合永续原件取最新收盘，自动生成 `quote/BTCUSDT-PERP`。原句中的高低点、情景价不作取价输入。执行报价只在市场冻结并绑定主账户后读取。周期复评按 `work.cycle` 的键交 outcome、observed_response、reason，outcome 为 SUPPORTED、WEAKENED、REFUTED 或 UNRESOLVED。推翻时同步修改原论点。
- valuations 逐项给 assets、assessment、basis、reference、price_implication、holding_case、evidence 及 holding_estimate 或 holding_value_gap。引用时 basis 必须含 reference.quote 精确原文。`work.valuation_review.mode` 为 REBUILD 时按 `work.valuation_facts` 中仍有来源的事实逐项重做。仅对 reviewable 列出的项目、原前提仍有效时写 `reviewed`。该字段是解释该产品原经济前提为何仍成立的非空字符串。改动写同级字段。`h.concise(v,"prices")` 已列本轮可复核的持有前提、测算、风险估值及情景来源。先判断持有风险。仅 OPEN_RISK 可以有 risk_value，风险解除或恶化时重建估计或说明缺口，不为沿用原数调整风险状态。逐项核当前价、condition_ids、证据和假设。先看 `replace_inputs`，已失效的字段不再传给 reviewed。报价失效时重写 reference、basis、assessment 和 price_implication。独立估值时用 `const {books,gaps,view,observations}=await h.offers(标签,[{symbol:'QQQ',currency:'USD'},{symbol:'BTCUSDC'}],窗口数组)`，只列实际所需品种。按 symbol 核首档、时钟和 source，只补本轮 live_books 缺项。全深度另按 digest 查原件，按最新 view 的 changes.key 提交。方法替代或过期则重建。整份不变且有效才用 h.market 交 reason 替代 result。
- 核 v.writing 的 copy_ready、previous_public、shared_public_sentences、public_risk_updates。适用时同步交 public_copy 和 forecast_comparisons。风险变化优先。findings 和情景说明影响，不复制观察段落。

BNB、MINIMAXB、ZHIPUB 各自单列 valuation。按[经营证据与价格](../skill/btc-core-strategy/references/effective-decisions.md#经营证据与价格)逐项交 `valuations[名称].value_drivers`，有 reviewed 也要交。核对 driver_requests 的 entry、observed、missing 与 operating_test。按本期实测差距判断能否靠毛利、回款或持续使用改变选择，不能把收入当回款、美元费当持币金额、打平当足够回报。h.market 自动绑定 entry，服务复核原件并补入 observed，不重复抄写。用 facts、gaps 覆盖 missing，交 test、return_pct、return_basis。情景有依据时给基准、受压、恢复延迟的上下端经营假设，服务计算单位价值。资料不够时写持有价值缺口及改判门槛，仍判断哪些选择已可排除。

`research` 仅登记有具体决定用途和有效验证机会的问题，随 `scope,subject,question,evidence,expected_version` 提交 `window={review_at,observation_end,close_at,valid_until,impact}`。事件预测 `forecast` 先冻结原假设、cutoff、review_at、close_at、impact 和当时是否看过赔率。相同问题合并，缺资料不妨碍独立项。周期新观察用同一论点及有界事件。不得为补旧账开启研究。

## 公开冻结后核对主账户

核实 market_binding 后用 `const p=await h.get('personal',{view:'work'})`。客户端核主账户、签名范围及政策。`text(h.concise(p))` 读成员、政策、资金、持仓、未结和 linked_conditions，结合 positions、funds、prices、scenarios 分别核原仓位、结算覆盖、完整估值与周期原句。按需要选取 `h.concise(p,'funds')` 等或 p.work 对应项。保护、报价或复评改变后重取个人 work 和 key。组合与保护没有相互依赖时，先完成组合，再按临近送达的最新保护报价完成独立保护。保护优先或实际改变组合取舍时先处理保护，随后核对其余决定。`p.work.previous_available` 列出仍能查看正文的成员、保护与组合。只有引用时按新事实重新判断。可用原成员简表看 `p.work.members[组].previous`，原组合持有判断路径是 `portfolio.payload.spot_discipline`。

优先用 h.pricing 合并定投及补仓比较，一批最多 16 项，同阶段共享市场、账户和政策，单项缺口在 q.gaps 或 monthly 对应项核查。baskets 是选中的 p.work.spot_comparisons 键数组。amounts 是按实际定投组索引的金额字符串数组，可单独对缺盘口组试算。protect 只在已判断需要同时比较保护时给 true，主动复价另给 refresh:true。键取 p.changes.key，同一轮返回 p、q 与 monthly，月度提交附对应 monthly[组].evidence。分开取时 `const q=await h.compare('prices1',Object.keys(p.work.spot_comparisons))` 一次取得可比组、盘口、费用、缺项。先按本轮实仓和市场判断保护需要。只有同一单元准备比较保护时才传第三个参数 true。单独核实时用 `const q=await h.compare('protection1',[],true)`。查看月度、补仓或查字段不重取合约价。同轮同市场的完整现货组沿用原回执和原到期时间。行情实质变化或已触边，用新标签和第四个参数 true 复价。同一账户、政策和市场下，查字段和修正输入可沿用刚取得且尚未采纳的保护盘口，自动复用只在原观察后 60 秒内。h.compare 返回 `q.contract.reused_until` 时不延长原期限。主动复价用 `h.compare(新标签,[],true,true)`。采纳后重评、触边与派发复核必须新取。用 q.groups[组].request.books 提交，逐腿核算用 `h.get('personal',{topup_comparison:本组request})`。同单元可用 `await h.monthly(p.work,q,各组试算额)`，参数为按实际定投组名索引的金额字符串数组，服务增加零和足额。只复用相同产品和结算币种的证据。采纳时附回各组 evidence。组内无可用盘口仍比较政策金额，写清可用报价、费用和深度缺口。查账户与成本核原时点和签名覆盖。按钱包去重。实际可调配 USDC 与 USDT 按 1 比 1 合计，保留币种、兑换和费用。未知仓位不作空仓，未知费率不作零。

### 个人决定的原件

每项个人判断给 `result.decision,reason,risk,opportunity_cost,valid_until,conditions`。valid_until 选带时区的未来时间，不超过 p.work.market_valid_until。market_refs 从 `p.work.market_keys` 精确选择且不重复。账户影响写 `account_effect.assessment`，未决写 gap。仅能取得参考额时不填建议额。缺整组可比报价时说明为何不能测算，无法用合理假设做打平测试的组在 recovery.path_gap 给出具体原因。

用 `await h.guide('保护')` 核实际字段，`h.hedge(标签,个人key,{market_refs,result,evidence})` 单独提交。有仓比较增、持、减、退，实核无仓比较 KEEP、INCREASE。复价用已核实际状态。只有仓位未知才按 conditional_actions 分支，不推定本人曾经执行。研究价在 `p.work.market_inputs['quote/BTCUSDT-PERP']`，由服务绑定，不交 unit_assessment.basis 或 current_price。cycle_basis 取 `p.work.cycle_evidence["thesis/键"].claim` 等独立依据或 `p.work.cycle_evidence.primary`。h.hedge 将所选 source 计入 market_refs，并带入本轮公开 evidence。额外采用的材料从本次回包取完整引用，勿手抄 digest。decision_quote 取本轮 q.contract.source。unit_assessment.scenarios 未同时给 CONTINUATION 和 REBOUND 时，protection.gap 说明缺哪种估计及如何影响选择。protection.alternative 须为另一可行动作。独立保护条件用本次 reassess_when，省略 review_of 与 criterion，由服务绑定本次依据。单列合约研判不自动成为复评依据。引用 market_condition 只用 linked_conditions 对应 valuation 的待核 ID，review_of 为该 valuation 键并列进 market_refs。

用 `h.portfolio(标签,当前个人key,{conclusion,choice,primary,alternatives,interactions,compensation,spot_discipline,decisions,reuse,member_reviews})` 交全部成员。保护或其他前置结果变化后用 `h.get("personal",{view:"work"})` 更新 key 和受影响内容。decisions 数组每项给 `subject,market_refs,result,evidence`。全部成员重判时省略 reuse。仅在有成员确经逐项核对后沿用时，给 reuse 原成员 subject 数组。h.portfolio 按当前 work.members 核对无遗漏和重复，再转成服务所需的精确版本映射。服务按本次实际选定的版本引用和 member_reviews 绑定政策、复评与版本，不能把未读的原文当作已核。`member_reviews[subject]` 给 relation 和 reason。先核 public_changes.causes 和仍有效的风险，必要时重新采纳，别把整份旧记录当引用。`interactions` 每条给 subject、depends_on、reason。每项额外安排的 compensation 与组合各给 primary 和与市场备选等长的 alternatives。`spot_discipline.assessments` 逐项给 assets、decision、source、reason、countercase、alternative、tradeoff、reconsider_when、limitations。用实际 valuation/名称作持有和减持的来源，程序绑定已核的完整原句。

按 `await h.guide('定投与存量','补仓与资金','组合采用')` 核适用字段。仅查有差异的章节。方法更新逐项重评，原签名、未结占用和实收按原件核。

- 存量交 `spot_discipline={reason,assessments:{名称:{assets,decision,…}}}`。assessments 是按名称索引的对象，每项 assets 是实际资产数组。减持先核 `sale_capacity`，可行时用 `await h.sale(标签,当前个人key,{asset,quantity,currency})`。交 `reductions[asset]` 原币数量和 `cases[asset]={source,tradeoff,currency,book,minimum_net}`，book 用返回的原引用，最低净回款不得超 net_at_limit。每项写 decision，汇总动作由服务生成，省略顶层 decision。逐项覆盖 `p.work.spot.assessment_scope.required` 各一次。按 by_valuation 选择能覆盖本项全部资产的 source，h.portfolio 绑定原句。公开参考价缺失或美股常规时段已收盘时，按 by_account_mark[source][asset] 单项复评。公开 work.regular_closes 仅供估值，confirmed_source 表示用本轮同笔交易复核了早先的完整日线，复权回报只到 periods_through。无须再查闭市盘口。单项有 index_proxy 才按原值明填，说明同指数变动率套用本品种市值的局限。核对两档变化未扣卖出成本，说明为何缺可成交价仍不改选择。明确维持才给 `basis:'ACCOUNT_MARK',decision:'HOLD',source`。若缺价会改变取舍，仍给 UNRESOLVED 和 report_impact。禁止据此减持或买入。其他无对应估值的项单独判断。仅 observed_size 中的持仓可在确认金额不影响决定时用 `basis:'OBSERVED_SIZE',decision:'HOLD'`，省略 source、quote，仍写经济取舍和改判条件。不得用网页显示为零排除持仓。
- 定投按组核 policies[subject].funding_check 与 risk_sources。同日资金只用一次。如果支付能力是关键缺口，UNVERIFIED 时用 `decision:'UNRESOLVED',account_constraint:{kind:'FUNDING_GAP',reason}`，给 gap、reason、risk、opportunity_cost 和 account_effect.assessment，金额留空。h.portfolio 绑定账户依据。产品风险未决按组内实际 OPEN_RISK、IMPAIRED 或 UNESTABLISHED 给 material_risk、case_basis。改了行动、付款条件或分组用 REVISE，仍未决可用 UNRESOLVED。单纯改价且条款不变才用 REPRICE。
- 定投逐组按生效日期与预算比较零、小额、足额和等待。低点补仓另算。用同一账本比较现在、第一期后、第二期后的金额。只有到期前确定到账才可用。按[定投与存量](../skill/btc-core-strategy/references/hourly-operations.md#定投与存量)及[补仓与资金](../skill/btc-core-strategy/references/hourly-operations.md#补仓与资金)重算候选。
- 补仓按 `q.groups[组].value_support.allowed` 核新增价值。每档对照价格时点、各腿本金与缺项、费用、两期定投后余力、较小档到本档的增量及等待缺口。`q.detail(组).cases` 保有同次完整计算。研究项只解释敏感性。缺档或报价失败查 q.gaps，不靠重复询价补看明细。没有档位或只有费前参考时 `economics.value` 只能为 UNKNOWN，持有逻辑、个人方向和执行限制分别判断。`work.equity_references` 给同一冻结市场、同期限的美元卖一费前收益率，不能据此宣称已比较含费金额。
- 用 `work.displayed_topup` 核上次实收中的判断差异，只用于说明变化。原有效比较另见 `work.prior_topup`，未决占用以本轮核实为准。改变持有逻辑、增配方向或执行限制时，在受影响组的理由或缺口中交代新依据及实际影响。独立判断经营、估值与资金。每组给 `economics={thesis,value,direction,tradeoff}`。依据仍在且决定暂停新增用 PAUSE，方向本身无法判断才用 UNKNOWN。缺净价只影响相关比较。
- 每组另给 `access={RIGHTS,CREDIT,EXIT}`。未知项只交 `{status:'UNKNOWN',gaps:[本项代码]}`，可加 assets 指明受影响成员。`q.product_evidence` 和 `work.product_evidence` 给各自的可选缺口。RIGHTS 选 TITLE、SEGREGATION、RETURN，CREDIT 选 OBLIGOR、SOLVENCY、PERFORMANCE，EXIT 选 TRADING、REDEMPTION、CONVERSION。对手方信用只核谁负有义务、偿付能力及实际履约。支付币可赎和到账由资金单独核。VERIFIED、BLOCKED 逐项交 status、reason、recheck、source、quote、valid_until。`q.displayed_topup` 只对照上次实收，不能代证。一次登记所有限制。允许首批承受浮亏。比较整组小档、大档、分批、等价格和等证据。BUY 只用可执行预算，WAIT 须有充分排除依据，UNRESOLVED 金额未知。条件档不占用资金。DISCOUNT_RECOVERY 的 recovery.condition_ids 绑定本组在 result.conditions 的实际核验条件。仅对无已知核验日、无 watch 的 UNRESOLVED 组可以交 recovery.condition_ids=[] 和 recovery.reconsider_when，写明什么事实会改变本组决定。
- 独立用 `hedge_advice` 比较不开、部分保护、加强保护和已有空单的增减。按[保护](../skill/btc-core-strategy/references/hourly-operations.md#保护)核真实现货敞口、合约仓位、普通和条件委托、反弹回吐、资金费、双边成本。CONTINUATION 低于前低和买一，REBOUND 高于卖一。无盘口时都对照研究价。RETEST 仅回测原 recent_low，可省略 exit_price。决策报价查 15 分钟，保护派发前再核 60 秒及原建议有效期。超时或越界重新判断。
- conclusion 先写动作，choice.reason 写改变取舍的事实，两项勿重复。可调配 USDC、USDT 按 1:1 共用日期预留，实际结算另核原币。choice 给 reason、alternative、opportunity_cost、risk、response_needed、switch_when。独立判断当前组合风险是否需要应对，response_needed 只用 true、false 或 null。risk 说明关键风险、实际影响及理由，必要但手段未定写限制，判断未决写会翻转的缺口。不从 HOLD、KEEP 或缺数推断，不强配操作。服务从选定版本绑定政策、复评和成员。个人条件另标 review_of，定投和保护由服务生成 criterion。核回唯一组合首选，分开显示确认金额、条件试算、未决和余额。

## 报告、投递和下一轮

收到 `dispatch_blocked.code=conversation_too_large` 时，只有原生确切未派发回执才启动自动续接。出现新满载先核原尝试并登记 BLOCKED。按 `await h.guide("成稿与实收","原生投递回执")` 读取同版续接步骤。用 `let job=await h.receiver(check.f)` 按 PREPARE 准备空白私人页，只有 CREATE 授权提交一次标记，RECONCILE 只核原创建，成功后重新取 `await h.checks()`，依据最新决定完成新会话首报与真实回读。不得要求用户手动创建，禁止向已满会话重试、向未核实的新地址发送正文或补发失效稿。UNKNOWN 只沿原尝试查证，不触发换会话。

创建或绑定确有阻断时，继续独立研判并保留应报义务。用 `await h.closeIfBlocked(标签,check,{outcome:"REPORT_REQUIRED",reason,evidence})` 核本轮结束，finished 为 true 仅确认计算结束，false 继续核变化，null 核原结束操作。首次登记评估后不重复提交。

完成个人决定后用 `const {p,f,summary}=await h.checks();text(summary)`，依次返回个人 work、反馈和当前要核的摘要。反馈不接收 view 参数。独立核反馈或个人信息受限时只用 `const f=await h.get("feedback");text(h.concise(f))`。核应发义务、原尝试、实际展示全文和日报。反馈的 evidence 只选实际依据，如 `p.work.evidence` 内的完整引用。`p.work.market` 是市场绑定，不直接列为证据。完整底稿在 f.report_base。用 `await h.assess(标签,f,{outcome,reason,evidence})`，按需要另给 history_review 或 evidence_limit。f.allocation_updates 中若只有存量风险说明换了措辞或数字，核对实收及当前全部受影响持仓后才可在参数内加 `same_spot_reason`，写明经济含义未变的依据。原实收和组合引用从本次 allocation.spot 的 RISK 条目取，行动改变、重要限制改变和其他通知仍要报告。evidence 只用本轮真实公开依据，核实后可用 p.work.evidence。账户、组合和私人决定由服务单独绑定。只按真实证据给 REPORT_REQUIRED、EVIDENCE_LIMITED 或 SILENT。动作、金额、时机、重大风险或限制改变要报告。紧急风险和错误建议优先。仅刷新价格或微小收益且不影响选择时可静默。保护复价逐一核对续跌、反弹和复测。各自差额变号或触及决策边界先重判。互斥情景的差额不相加。重要风险或限制改变须明确登记通知。逐项核 portfolio_risk_update、allocation_updates 和已有义务。

成稿用 `const w=await h.get("feedback",{writing_inputs:true});text(h.concise(w))` 核正式成员原句、组别、金额、未决和期限。`h.concise(w,"base")` 给原实收各段和公开依据，`h.concise(w,"positions")` 给持仓与保护。按需取 w.writing_inputs 内的原试算及账本，金额只取已采用决定。按 `await h.guide("成稿与实收","原生投递回执")` 核投递。首屏给已采纳首选、金额、理由、最强备选、风险和改判条件。六项实质内容沿用准确实收原句，合并公共限制。常规稿用 `const {draft,params}=await h.preview(w,{purpose,complete,reason,assessed_at,obligation_ids,...本次实际变更})`。w 为完整成稿回包，义务从普通 f.obligations 选择，允许空数组。核 draft.body、时点、保护和覆盖后，原样用 `h.put('report',标签,params)` 冻结。更正实收用 `event_ref` 指向原错误报告，替换原稿或在途更正稿另给 `supersedes:{report_id,reason}`。不可为精简文本重提组合或清空试算。冻结成功时尚无新投递尝试。核当前锚点，按 `h.spec("begin_delivery")` 交 report_id、anchor_ref。目的地由本机绑定。仅 begin_delivery 首次明确 ready_to_send 才向原目的地发送一次。record_delivery 核目标实际全文、正式决定及原回执。同轮核收用 `const r=await h.attempt(report_id,attempt_id)`，保留 begin_delivery 两个身份。先核状态，发送中或待核查 r.body、r.attempt.request?.request_ref。已送达只核时间和正式回执。跨轮从 f.reconcile 按同样两项找原尝试。CONFIRM 的 review 提供冻结 source_hash，省略 display_hash 由客户端用实际展示全文计算。未知只查原尝试。

若反馈给 `allocation_correction_due`，用 `purpose:'CORRECTION'`、`event_ref:allocation_correction_due.report_id`，沿用最新 base_report_id。核对原句后明确更正原因、当前结论及是否影响安排。同轮已到期变更合并一份，核对各自义务与实际回读。

### 历史复评和本轮反馈

先读 `check.summary.review_scope`。condition_due 是当前经济条件到期未核总数，hedge.pending 是其中仍待观察的独立保护条件及原时点。protection.due 只计实收效果。只按当前明确列出的任务和它们承接的原条件复评。旧建议的时间已到不单独生成任务，不按旧编号或旧轮聊天另找待办。交付与纠错义务另核。

对 `p.protection_due.items` 中核验窗口仍有效的到期项，用 `const item=await h.sample(标签,原项);text(item.sample)`。有同轮原样本直接读，无样本才取。后续用 h.checks 查同一项的 sample，按原目标、条件、实收、起止核对。作者评估后用 `await h.measured(标签,item,解释)` 提交，再核原窗口。sample_gap 表示已取样但凭据待核，不能另取同一份。

事前确定同预算、同期限、最强备选、成本口径、应观察事实及关闭时间。只核有效窗口内仍能影响决定的事项。`history_scope` 有有效分组时才提交对应比较，关窗且缺证直接退出。缺真实费率或滑点不能宣称完整收益，不以用户是否成交评价建议。按[有效复评](../skill/btc-core-strategy/references/hourly-operations.md#有效复评)归因并修正实际受影响的方法和建议。静默只引用本轮已核的 silent_hedge。

h.closeIfSilent 只在已核实可以结束时选用，必要时同样交 same_spot_reason 和 history_review。它按原身份交评估，核读实际采纳、当前依赖、实收与到期项。finished 为 true 看 receipt，区分当轮实收后静默与全轮静默。false 时按 assessment 与 recheck 在同轮补齐，服务改判 REPORT_REQUIRED 就进入成稿。null 时只核原结束操作，禁止重做。其余流程用 `const done=await h.finish()` 结束。核验 `done.state` 并从 `JSON.parse(done.output)` 读取原运行的结束回执，按返回的 `receipt_links[].markdown` 区分本轮实收、早前补核、静默和未知。运行成功、正式采纳及送达分别核验。结束回执的 host_cache 仅用于本机维护。PREVIEW_FAILED 单列主机清理识别未完成，原业务已结束，不重发。不要以本轮关闭认定未解决的真实投递已成功。
