# 交易系统主任务

每轮对本人给出一个可以执行或明确待核的选择，说明为什么、多少、何时、承担什么风险、何时改判。保留未受影响的事实与结论。先独立冻结公开市场，再绑定本人账户。只做分析、建议和原已授权报告，禁止交易、划转、代签或推定用户执行。

## 使用统一入口

用 `btc-core status` 核当前入口，以真实原生触发身份执行 `btc-core enter --run-id <本轮身份>`。只用回执中的物理发布目录、解释器、节点配置与 Skill。已完成的身份读原结果，在途身份续原操作。读取同一发布的 [闭环](../skill/btc-core-strategy/references/closed-loop.md)。在项目工作目录向下面的命令逐次传入一个 JSON 标准输入，核退出码、完整结构化回执及业务结果。

```text
<python> <release>/scripts/release.py --node-config <node_config> trading --run-id <本轮身份>
{"method":"trading.open","params":{"view":"brief"}}
```

`open` 已返回本次 `trading.public` 的首读，重入不重新取同一份材料。下文省略 `trading.`。方法参数放 `params`，写入在外层传稳定的 `operation_id`，同一意图和输入保持原身份。客户端负责 open、账户导入及政策绑定的内部身份。需要核字段时查发布内 `service/btc_node/contracts.py` 的对应方法和本文链接中的相关段。业务日期号由服务签发。原绑定的 kind、object_id、version、digest 不增删、不猜前后号，展示用 business_version。查询个人对象只取冻结市场的 object_id、version、digest 作 market_binding。

## 同轮取证和等待

1. 公开阶段只读公开数据。禁止提前查看个人文件、账户、个人通知、个人历史稿或相应临时目录。独立完成本轮。小时任务及补充研究沿本机正式接口和结构化原件取证，全程不使用网页、搜索、截图或 HTML 抓取。真实拒绝按其范围停止，未知效果先核原操作。
2. 从本发布读取一次 `scripts/native_exec.js`，在原生工具单元用 `const io=eval(source)({tools,load,store})`。本机命令用 `await io.run({key,argv,workdir,max_output_tokens})`，同一次调用保留原 key。需要标准输入时用节点本轮私有目录的唯一只读 JSON 路径作为 stdinFile，内容不进入 argv。受限回执使用 keepOutput:false，只在同一单元处理返回的 output，核对结果后仅输出获准的必要字段。独立只读用 `await io.reads([{key,argv,workdir,readOnly:true},…])`，每批至多 16 项，同时最多 4 项。取价入库、刷新、采纳和投递按依赖顺序。受保护内容在原节点处理，不放入命令行、会话存储或日志。
3. 首次等待 30 秒，执行器在原会话内最多续等三次、每次 60 秒。外层工具让出时续原单元。仍运行才用 `io.poll(key,{yield_time_ms:60000})`。允许存储的回执按 `io.read(key).history` 拼接原结果，核截断和退出码，禁止一秒轮询、重放未知写入或重发。
4. 先读 `changes`、`sections`。按同一阶段的 `public` 或 `personal` 传 `{"view":"brief","key":"<changes.key>","paths":[["windows","4h"],["review"]] }` 精取必要原值，每次最多 64 条路径，数组下标用整数。缺失、截断及 detail_required 要回原件核实。切阶段、来源或依赖变化后重读首层，不沿用旧键。已过观察窗口的原轮只用完整无缓存读取核对原操作和未结反馈，不能把过时材料当作新判断。`source {digests:[…]}` 一批取 1 至 16 个同范围原件。结果过大按产品拆分。
5. 方法或政策变化、rebuild、失效、缺决定时重判相关全项。其余先按 changed、removed、affected、source_refresh、expired_inputs、review_targets 分工。价格影响现价补偿、档位和保护，经营与政策改变影响单位价值、兑付和退出，余额影响预留，持仓与委托影响敞口、未结和保护。仅来源刷新仍核有效性和新反证。晚到材料按实际获知时间进入下一次适用判断，重大风险立即复核，不倒填。无变化仍核到期、必发、在途、合约保护和实收。

## 原件核对

先核 `review`、`windows`、`driver_requests`、`holding_inputs`、`holding_input_gaps`、已到期条件和辅助来源。按[公开取证](../skill/btc-core-strategy/references/hourly-operations.md#公开取证)只查能改变判断的原件。区分观察期、披露、取得、登记、冻结与送达。新原件用 `evidence {source,url,observed_at,retrieved_at,content}`。辅助来源仅作线索。同源不计双重支持，缺值不填零。

每个条件独立给 `id,criterion,review_at,observation_end,close_at`，建议给 `valid_until`。写出什么事实会改变哪个选择。核验起点早于关闭点，观察终点不晚于关闭点。按最后一个实际观察、正常披露时差及下次可用检查机会定界。只评价窗口内事实。结果不完整且仍有验证机会才给原关闭点以内的 next_review_at。关闭即退出，不延长、不换名重挂。不再使用缺少原窗口的积压问题。

## 研判与个人决定

先比较公开主情景、最强反例、现价已反映的要求和失效条件。`market` 新判提交 `expected_version,result,evidence,reason,thesis_reviews,condition_reviews`，适用时一起交 `public_copy,forecast_comparisons`。复用须有当前有效市场及新的证据比较，以确切 `market` 绑定替代 result。按[市场采用](../skill/btc-core-strategy/references/hourly-operations.md#市场采用)处理本轮有实际影响的周期论点、资金流和反证。冻结前取 `feedback {public_writing_inputs:true}` 核公开底稿。重大风险沿原独立预警入口先处理。

BNB、MINIMAXB、ZHIPUB 各自单列 valuation。按[经营证据与价格](../skill/btc-core-strategy/references/effective-decisions.md#经营证据与价格)给 `value_drivers`。复制本轮 `driver_requests.<资产>.entry` 并在本项及市场 evidence 引用来源。用已核 facts 和明确 gaps 覆盖全部字段，交 test、return_pct、return_basis。情景有依据时给基准、受压、恢复延迟的上下端经营假设，服务计算单位价值。资料不够时写持有价值缺口及改判门槛，仍判断哪些选择已可排除。

`research` 仅登记有具体决定用途和有效验证机会的问题，随 `scope,subject,question,evidence,expected_version` 提交 `window={review_at,observation_end,close_at,valid_until,impact}`。事件预测 `forecast` 先冻结原假设、cutoff、review_at、close_at、impact 和当时是否看过赔率。相同问题合并，缺资料不妨碍独立项。周期新观察用同一论点及有界事件。不得为补旧账开启研究。

## 公开冻结后核对主账户

核回 `market_binding` 后调用 `personal {"view":"brief"}`。客户端沿原入口核账户接收、签名主账户、政策并取得个人首读。疑点按 `personal_ready.evidence_checks` 查原操作及[账户与成本](../skill/btc-core-strategy/references/hourly-operations.md#账户与成本)。同一账本、同币种按钱包去重，区分实际余额、可用、条件可用、未结、订单锁定及确认到账时间。底层资产与理财合并敞口。USDC 与 USDT 的实际可调配资金按 1 比 1 汇总，仍核各币种、汇兑、费用与可执行路线。未知持仓不作空仓，未知费率不作零。

### 个人决定的原件

读取本轮 `policies,policy_status,account_snapshot,market_inputs,review,current,portfolio` 对应原值。依[正式决定](../skill/btc-core-strategy/references/effective-decisions.md)重新核有效政策、真实持仓、现货动作、三组定投、整组低点补仓及独立保护。方法更新时逐项重建，旧结果只核原事实及仍未结占用。真实签名和已送达正文不能改写。

- 定投逐组按生效日期与预算比较零、小额、足额和等待。低点补仓另算。用同一账本比较现在、第一期后、第二期后的金额。只有到期前确定到账才可用。按[定投与存量](../skill/btc-core-strategy/references/hourly-operations.md#定投与存量)及[补仓与资金](../skill/btc-core-strategy/references/hourly-operations.md#补仓与资金)重算候选。
- 每组给 `economics={thesis,value,direction,tradeoff}`，`access={RIGHTS,CREDIT,EXIT}` 各给 status、reason、recheck，已核结论另给 source、quote、valid_until。一次登记所有限制。允许首批承受浮亏。比较整组小档、大档、分批、等价格和等证据。BUY 只用可执行预算，WAIT 须有充分排除依据，UNRESOLVED 金额未知。条件档不占用资金。
- 独立用 `hedge_advice` 比较不开、部分保护、加强保护和已有空单的增减。按[保护](../skill/btc-core-strategy/references/hourly-operations.md#保护)核真实现货敞口、合约仓位、普通和条件委托、反弹回吐、资金费、双边成本。决策报价查 15 分钟，保护派发前再核 60 秒及原建议有效期。超时或越界重新判断。
- 用 `portfolio_decision` 一次提交 `expected_version,market,conclusion,choice,primary,alternatives,interactions,compensation,spot_discipline,decisions,reuse` 和适用的 member_reviews。choice 给 `reason,alternative,opportunity_cost,risk,switch_when`。新成员交 `subject,expected_version,policy_basis,market_refs,result,evidence`。个人条件另标 review_of，适用时关联 market_condition。定投和保护的 criterion 按原业务条件生成。原政策失效或新方法未重算的成员不得 reuse。核回唯一组合首选和各成员，分开显示已确认金额、未决组、条件测算、未结及余额。

## 报告、投递和下一轮

先取 `feedback` 核应发义务、原尝试、实收底稿和日报。`assess_feedback` 只按真实证据给 REPORT_REQUIRED、EVIDENCE_LIMITED 或 SILENT。动作、金额、时机、重大风险或限制改变要报告。紧急风险和错误建议优先。仅刷新价格或微小收益且不影响选择时可静默。

首屏直接承接已采纳首选、金额、理由、最强备选、风险和改判条件。保留六个模块及仍准确的实收原句，公共限制只写一次，差异落到相关组。按[成稿与实收](../skill/btc-core-strategy/references/hourly-operations.md#成稿与实收)核 `feedback {writing_inputs:true}`、`preview_report`、`report`。先预览再冻结。原目标、正式决定、正文实际可见及回执全部吻合才核销，不分盘中和日报。仅 `begin_delivery` 首次明确 ready_to_send 才按原目的地发送一次。`record_delivery` 回读目标实际全文，未知只查原尝试。

### 历史复评和本轮反馈

事前确定同预算、同期限、最强备选、成本口径、应观察事实及关闭时间。只核有效窗口内仍能影响决定的事项。`history_scope` 有有效分组时才提交对应比较，关窗且缺证直接退出。缺真实费率或滑点不能宣称完整收益，不以用户是否成交评价建议。按[有效复评](../skill/btc-core-strategy/references/hourly-operations.md#有效复评)归因并修正实际受影响的方法和建议。静默只引用本轮已核的 silent_hedge。

以 `btc-core finish --run-id <本轮身份>` 结束，按返回的 `receipt_links[].markdown` 区分本轮实收、早前补核、静默和未知。运行成功、正式采纳及送达分别核验。不要以本轮关闭认定未解决的真实投递已成功。
