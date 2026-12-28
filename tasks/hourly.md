# 交易系统主任务

每轮对本人给出一个可以执行或明确待核的选择，说明为什么、多少、何时、承担什么风险、何时改判。保留未受影响的事实与结论。先独立冻结公开市场，再绑定本人账户。只做分析、建议和原已授权报告，禁止交易、划转、代签或推定用户执行。

## 使用统一入口

先在项目内用 `btc-core status` 核原在途状态。`native_entry` 给本轮实际登记的身份和 `enter --run-id … --briefing`。只用这个身份和原节点入口，恢复原运行时按原身份续查。以 `max_output_tokens:60000` 读取完整回执，在同一个原生工具单元内解析 JSON。确认已结束时复用原结果，不能重开。使用已校验物理发布中的任务、Skill、项目方法、闭环和决定方法，`guidance` 已一次返回各份原文。

```javascript
// r 是上面 enter --briefing 的完整原生执行回执
if (r.exit_code !== 0) throw Error('先核原 enter')
const entry = JSON.parse(r.output)
if (entry.entry_action === 'RETURN_FINISHED_RUN') {
  text(entry.receipt_links)
} else {
  store('pin', entry.pin)
  store('adapter', entry.adapter)
  text(Object.values(entry.guidance).join('\n\n'))
}
```

正常工具单元首行设 `// @exec: {"yield_time_ms": 90000, "max_output_tokens": 48000}`。按实际负载提高等待与输出预算，避免主动一秒让出、截断或重复取数。每个后续单元取 `const h=eval(load('adapter'))({tools,load,store}).client(load('pin'))`。只加载同版入口返回的执行器。工作区、解释器、节点、原生身份、操作号和请求由它绑定。调用返回核过退出状态的业务结果，直接取字段，无需再解 `.result`。读用 `await h.get(短方法名,参数)`。写用 `await h.put(短方法名,本轮稳定英文标签,参数)`。同一意图只交一次，查 `h.state(短方法名,标签)`。明确业务拒绝先修输入，改动对应新标签。未知、已接收或运行中都先查原操作，不能用换名重交来消除未知。

## 同轮取证和等待

1. 独立公开阶段不查个人资料、账户、个人通知、个人历史稿和旧运行目录。小时任务和补充研究走本机正式接口和结构化原件，不用网页、搜索、截图或 HTML 抓取。真实拒绝按其范围停止，未影响的工作继续。
2. 只用一次 `const v=await h.open(); const w=v.writing`，入口先登记本轮，再一次返回公开取证、公共底稿与风险变化。依赖登记的调用不可先发或并行。`text(h.concise(v))` 核本轮变化、行情、实际证据、适用旧判断和反证。核 `w.copy_ready,w.previous_public,w.shared_public_sentences` 及待处置风险。`open` 已含 `public` 首读。只在需要时读 `v.work.holding_inputs,fund_histories,previous,cycle,review` 的具体项。读取时用足够的输出预算，按实际影响挑选原值。
3. 同阶段补查用 `await h.fields('public',key,[['windows','4h'],'review'])`。`key` 是本阶段 `changes.key`。结果每项给 path、present 和存在时的 value。至多 64 条路径，数组下标用整数。`await h.get('source',{digests})` 一批核 1 到 16 个原件，按每个摘要的 status 区分缺失与需单读。不要展开全部来源。缺失、截断及 detail_required 回原件。采入新证据或依赖变化后按当前阶段重取 `{view:'work'}`，不可复用旧键。
4. 执行器每次只传一个标准输入请求。不另写本轮脚本、请求文件和回包副本，业务正文不进 argv、store 或日志。仅在本机获准的当前原生单元处理受限回包，按本次判断输出必要项。保留真实操作顺序，可在同一个单元完成数个有依赖的调用。执行中持续跟随原生会话，外层单元让出时用原 cell 等待足够时间。不要一秒轮询。独立只读命令才用 `io.reads`，最多 16 个且并发不超过 4 个。
5. 方法变化、失效或缺决定时重判对应项。按 changed、removed、affected、source_refresh、expired_inputs 和 review_targets 分工。价格影响现价补偿、档位和保护，经营与政策影响单位价值、兑付和退出，余额影响预留，持仓与委托影响敞口、未结和保护。仅来源刷新仍核有效性和新反证。晚到材料按实际获知时间进入下一次适用判断，重大风险立即复核，不倒填。无变化仍核到期、必发、在途、合约保护和实收。已过观察窗口的原轮只核对原操作和未结反馈。

跨时只重取受影响的证据。尚未冻结时，整点后在本轮用 `const {view:v}=await h.observe()`。系统按最近闭合小时刷新公共原件，保留已核事项，核对 `v.refreshed_from,v.market_cutoff,v.review_targets,v.work.review,v.changes` 后再判。正式冻结后不换市场，个人阶段用 `h.get('personal',{view:'work'})` 重核变化和到期报价。旧 key 到期、材料刷新和原任务提前触发本身均不能作为整轮 EVIDENCE_LIMITED 的理由。后续仍有可靠的核验机会且不影响本次决定时，先完成本次判断。确需等待才等到下个可观察时刻一次，不按分钟轮询。不能提前声称已观察或错过本轮临近关窗的事项。

普通轮将步骤合并为发现、进入、读公开、必要补证、独立判断、个人核对与比较、保护、组合、反馈、结束。以普通轮中位不超过 14 次模型往返检查效率。真实缺证、拒绝、应报和核销职责照常处理。不要为控制次数漏项、并发相依写入、跳过对照或提前结束。

展示使用 business_version。引用只用服务返回的原 kind、object_id、version、digest。选取 market_binding 时保留源字段，不能推算编号或加展示字段。

## 原件核对

常规轮直接用当前返回的业务字段做判断。固定版已包含本轮入口、请求方法和需要重新核实的事项，正常分析不用搜索程序、旧运行目录、框架同步记录或验收材料。遇到具体缺字段、原操作异常才针对缺项核实。系统已记录运行和采纳证据，日验收按完整日集中核对，原风险和当轮回执职责继续执行。

多市场取证用 `const {observations,view:v}=await h.observe([{start,end,step_seconds,venues}])`，有多段就按观察事项合并在同一数组。按顺序核各项 `venues` 和新 `v.changes`，只把本轮实际采用的 `evidence` 交给 `h.market`，用 `v.changes.key`。单取 `h.btc(start,end,step_seconds,venues)` 后须重读 work。start、end 为含时区的开盘起点和不含在内的终点，按 3600 秒或 300 秒对齐；venues 明列适用的 USDT、USDC、PERP、OI、COINBASE、KRAKEN、BITSTAMP。先核已闭合小时和实际需要的后继窗口，不为凑反馈重读整包或自行写抓取代码。缺失看每项 missing_times、failures。after_market_cutoff 需单列，不计为原快照时已知，不能把研究价当派发可执行价。

时间还没到的核验，若下一实际运行仍可在关闭点前完成，且现在缺该观察不影响当前选择，列为未到期，按本轮已有事实继续完成决定。确实影响本轮且等待可在风险、取证和报告期限内取得时，一次等到实际可取证时刻，不按分钟轮询。期间不能拖延紧急预警和到期保护。

先核 `review`、`windows`、`driver_requests`、`holding_inputs`、`holding_input_gaps`、已到期条件和辅助来源。按[公开取证](../skill/btc-core-strategy/references/hourly-operations.md#公开取证)只查能改变判断的原件。区分观察期、披露、取得、登记、冻结与送达。新原件用 `evidence {source,url,observed_at,retrieved_at,content}`。辅助来源仅作线索。同源不计双重支持，缺值不填零。

每个条件独立给 `id,criterion,review_at,observation_end,close_at`，建议给 `valid_until`。写出什么事实会改变哪个选择。核验起点早于关闭点，观察终点不晚于关闭点。按最后一个实际观察、正常披露时差及下次可用检查机会定界。只评价窗口内事实。结果不完整且仍有验证机会才给原关闭点以内的 next_review_at。关闭即退出，不延长、不换名重挂。不再使用缺少原窗口的积压问题。

## 研判与个人决定

先比较公开主情景、最强反例、现价已反映的要求和失效条件。用 `await h.market('public1',key,{result,thesis_reviews,condition_reviews,evidence})` 交本轮判断。服务在同一事务内核最新来源、绑定版本、补入当前市场证据和原周期论点 target。新增证据按实际来源提交。`result` 交以下内容。

- `conclusion,primary,alternatives,cross_market,findings,valid_until,conditions,assessments,valuations`。当前有周期论点时主情景和备选各给 `{source,quote,implication}`。按本轮核准的 `work.previous.scenario_sources` 选原论点和原句，明确当前价格含义。`cross_market` 为数组，逐组给 markets、primary、与备选等长的 alternatives、participation。`findings` 含 markets 的 BTC、SPX、NDX 各自 conclusion、reason，opportunities 的 conclusion、tradeoff，crosscheck 的 conclusion、reason，risks 数组各 source、condition、consequence、report。相同后继窗口的数字只在定价处展开，情景和交叉验证分别写含义和反证。
- `assessments` 只交本轮有效且有用途的独立判断，键与 valuations 分开。需评估保护时在公开阶段从本轮原件形成 `assessments['BTCUSDT-PERP']`，含带币种的本次合约研究价和市场含义。执行报价只在市场冻结并绑定主账户后读取。周期复评按 `work.cycle` 的键交 outcome、observed_response、reason，outcome 为 SUPPORTED、WEAKENED、REFUTED 或 UNRESOLVED。推翻时同步修改原论点。
- `valuations` 逐资产核价、持有逻辑和独立证据。全新判断交 `assets,assessment,basis,reference,price_implication,holding_case,evidence`，以及 holding_estimate 或 holding_value_gap。原有经济前提仍有依据时，在该项用 `reviewed` 写复核理由，并交有变化的字段。服务仅从本轮原件指向的相同资产补齐确认的前提，重新检查引用。重新核对并交现价含义、所适用的 condition_ids、估值假设和必要的额外 evidence。过期前提重新建立。没有任何实质变化且判断仍有效才用 `h.market(标签,key,{reason,thesis_reviews,evidence})` 复用。不要提交派生的 scenario_sources、value、crosscheck、invalidation。
- 本轮还需采用完整市场对象或关联独立预警时，仍走同一交易入口。`market` 新判提交 `expected_version,result,evidence,reason,thesis_reviews,condition_reviews`，适用时一起交 `public_copy,forecast_comparisons`。复用须有当前有效市场及新的证据比较，以确切 `market` 绑定替代 result。按[市场采用](../skill/btc-core-strategy/references/hourly-operations.md#市场采用)处理本轮有实际影响的周期论点、资金流和反证。冻结前取 `feedback {public_writing_inputs:true}` 核公开底稿。重大风险沿原独立预警入口先处理。

BNB、MINIMAXB、ZHIPUB 各自单列 valuation。按[经营证据与价格](../skill/btc-core-strategy/references/effective-decisions.md#经营证据与价格)给 `value_drivers`。核对 driver_requests 的 entry、observed 和 missing。h.market 自动绑定 entry，服务复核原件并补入 observed，不重复抄写。用 facts、gaps 覆盖 missing，交 test、return_pct、return_basis。情景有依据时给基准、受压、恢复延迟的上下端经营假设，服务计算单位价值。资料不够时写持有价值缺口及改判门槛，仍判断哪些选择已可排除。

`research` 仅登记有具体决定用途和有效验证机会的问题，随 `scope,subject,question,evidence,expected_version` 提交 `window={review_at,observation_end,close_at,valid_until,impact}`。事件预测 `forecast` 先冻结原假设、cutoff、review_at、close_at、impact 和当时是否看过赔率。相同问题合并，缺资料不妨碍独立项。周期新观察用同一论点及有界事件。不得为补旧账开启研究。

## 公开冻结后核对主账户

核回 `market_binding` 后用 `const p=await h.get("personal",{view:"work"})` 和 `text(h.concise(p))`。`p.work` 中的 members、review、account、planning_funds、spot、hedge、market_inputs 已按当前账户和政策展开一次。用 `await h.compare("prices1",Object.keys(p.work.spot_comparisons),true)` 逐组取得有直接报价的深度、费用、候选、缺项和独立保护盘口。无保护职责时最后一项为 false。用返回的 `groups[组].request.books` 作该组正式输入，核不到时明确写实际缺项。要逐腿核对用 `h.get("personal",{topup_comparison:本组request})`。客户端沿原入口核账户接收、签名主账户、政策并取得个人首读。疑点按 `personal_ready.evidence_checks` 查原操作及[账户与成本](../skill/btc-core-strategy/references/hourly-operations.md#账户与成本)。同一账本、同币种按钱包去重，区分实际余额、可用、条件可用、未结、订单锁定及确认到账时间。底层资产与理财合并敞口。USDC 与 USDT 的实际可调配资金按 1 比 1 汇总，仍核各币种、汇兑、费用与可执行路线。未知持仓不作空仓，未知费率不作零。

### 个人决定的原件

用 `h.hedge(标签,个人key,{market_refs,result,evidence})` 交保护。主账户已核无仓时比较 KEEP、INCREASE；有仓另比较 REDUCE、EXIT。`result` 给 decision、direction_comparison、hedged_assets、reason、risk、opportunity_cost、account_effect、unit_assessment、conditions、valid_until。`unit_assessment` 的 basis、cycle_basis 各用本人选定的 `{source,quote}`，原句从 `p.work.market_inputs` 取，两个来源键都列入 market_refs。current_price 来自合约研究原句，decision_quote 来自本轮 `contract.source`，不能混用。另交 horizon、costs、reassess_when、scenarios 和适用的保护、翻转条件。遇到账户尚未核清按保护方法区分有仓和无仓。

用 `h.portfolio(标签,当前个人key,{conclusion,choice,primary,alternatives,interactions,compensation,spot_discipline,decisions,reuse,member_reviews})` 交全部成员。保护或其他前置结果变化后用 `h.get("personal",{view:"work"})` 更新 key 和受影响内容。decisions 数组每项给 `subject,market_refs,result,evidence`。reuse 为已逐项复核的原成员 subject 数组。服务按本次实际选定的版本引用和 member_reviews 绑定政策、复评与版本，不能把未读的原文当作已核。`member_reviews[subject]` 给 relation 和 reason。先核 public_changes.causes 和仍有效的风险，必要时重新采纳，别把整份旧记录当引用。`interactions` 每条给 subject、depends_on、reason。每项额外安排的 compensation 与组合各给 primary 和与市场备选等长的 alternatives。`spot_discipline.assessments` 逐项给 assets、decision、source、reason、countercase、alternative、tradeoff、reconsider_when、limitations。用实际 valuation/名称作持有和减持的来源，程序绑定已核的完整原句。


读取本轮 `policies,policy_status,account_snapshot,market_inputs,review,current,portfolio` 对应原值。依[正式决定](../skill/btc-core-strategy/references/effective-decisions.md)重新核有效政策、真实持仓、现货动作、三组定投、整组低点补仓及独立保护。方法更新时逐项重建，旧结果只核原事实及仍未结占用。真实签名和已送达正文不能改写。

- 定投逐组按生效日期与预算比较零、小额、足额和等待。低点补仓另算。用同一账本比较现在、第一期后、第二期后的金额。只有到期前确定到账才可用。按[定投与存量](../skill/btc-core-strategy/references/hourly-operations.md#定投与存量)及[补仓与资金](../skill/btc-core-strategy/references/hourly-operations.md#补仓与资金)重算候选。
- 每组给 `economics={thesis,value,direction,tradeoff}`，`access={RIGHTS,CREDIT,EXIT}` 各给 status、reason、recheck，已核结论另给 source、quote、valid_until。一次登记所有限制。允许首批承受浮亏。比较整组小档、大档、分批、等价格和等证据。BUY 只用可执行预算，WAIT 须有充分排除依据，UNRESOLVED 金额未知。条件档不占用资金。
- 独立用 `hedge_advice` 比较不开、部分保护、加强保护和已有空单的增减。按[保护](../skill/btc-core-strategy/references/hourly-operations.md#保护)核真实现货敞口、合约仓位、普通和条件委托、反弹回吐、资金费、双边成本。决策报价查 15 分钟，保护派发前再核 60 秒及原建议有效期。超时或越界重新判断。
- 执行器通过 `portfolio_decision` 一次提交 `expected_version,market,conclusion,choice,primary,alternatives,interactions,compensation,spot_discipline,decisions,reuse` 和适用的 member_reviews。choice 给 `reason,alternative,opportunity_cost,risk,switch_when`。执行器从当前重读的 work 绑定 expected_version、policy_basis。个人条件另标 review_of，适用时关联 market_condition。定投和保护的 criterion 按原业务条件生成。原政策失效或新方法未重算的成员不得 reuse。核回唯一组合首选和各成员，分开显示已确认金额、未决组、条件测算、未结及余额。

## 报告、投递和下一轮

先用 `h.get("feedback")` 核应发义务、原尝试、实收底稿和日报。`assess_feedback` 只按真实证据给 REPORT_REQUIRED、EVIDENCE_LIMITED 或 SILENT。动作、金额、时机、重大风险或限制改变要报告。紧急风险和错误建议优先。仅刷新价格或微小收益且不影响选择时可静默。

首屏直接承接已采纳首选、金额、理由、最强备选、风险和改判条件。保留六个模块及仍准确的实收原句，公共限制只写一次，差异落到相关组。按[成稿与实收](../skill/btc-core-strategy/references/hourly-operations.md#成稿与实收)核 `feedback {writing_inputs:true}`、`preview_report`、`report`。先用 `h.get("preview_report",参数)` 预览，同一输入用 `h.put("report",标签,参数)` 冻结。完整比较和条件档保留在组合决定，仅采纳的行动、明显风险和改变选择的门槛进正文。不可为缩短正文重提组合、清空有效试算或更换资金口径。原目标、正式决定、正文实际可见及回执全部吻合才核销，不分盘中和日报。仅 `begin_delivery` 首次明确 ready_to_send 才按原目的地发送一次。`record_delivery` 回读目标实际全文，未知只查原尝试。

### 历史复评和本轮反馈

事前确定同预算、同期限、最强备选、成本口径、应观察事实及关闭时间。只核有效窗口内仍能影响决定的事项。`history_scope` 有有效分组时才提交对应比较，关窗且缺证直接退出。缺真实费率或滑点不能宣称完整收益，不以用户是否成交评价建议。按[有效复评](../skill/btc-core-strategy/references/hourly-operations.md#有效复评)归因并修正实际受影响的方法和建议。静默只引用本轮已核的 silent_hedge。

用 `const done=await h.finish()` 结束。核验 `done.state` 并从 `JSON.parse(done.output)` 读取原运行的结束回执，按返回的 `receipt_links[].markdown` 区分本轮实收、早前补核、静默和未知。运行成功、正式采纳及送达分别核验。不要以本轮关闭认定未解决的真实投递已成功。
