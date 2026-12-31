# 持续分析数据节点

## 正常交易闭环

`trading.market` 的可选 `result.fund_flow` 从同一份有单位的美国比特币基金原表选择 `source,dates,funds?`。服务计算精确小计及表内合计，缺报保持未决。报告用已采纳行，拒绝手写 `assessments.BTC_ETF`。精确连续天数另核同一来源的前一不同日。

补仓各组的 `access` 对未知项要求本项的 `gaps`，可选 `assets`。服务用 `work.product_evidence` 对应的产品问题形成各自的复核条件。付款币种的可赎和到账单独进入资金计算。信用只按对手方义务、偿付能力和履约情况判断。个人方法 V14 会重判旧决定，保留尚未结案的真实占用和接收凭据。

组合采用与反馈复核均按同一目标的上次实收判断补仓变更。未挂稿的自动提醒在各组与支付条件全部恢复后撤销，重复出现则生成独立事项。原有在途、未明、更正、明确到期及仍有变化的提醒分别处理，撤销不计回执。

分析节点单独限制核心服务 1536 MiB、日维护 1024 MiB，MySQL 维持 1536 MiB。保留分批读、写、回收和恢复。部署时核对 compose 解析值、实际容器 memory.max 与运行峰值，出现 OOM 仍须从原输入和所在节点定位原因，不能用自动重启判通过。

未冻结时，跨整点的 `trading.public` 无键请求返回新闭合小时的取证要求。固定宿主用同一运行、同一发布和旧市场摘要做条件更新，原操作号绑定旧摘要。仅替换已过时的公开输入，保留完成的观察。旧摘要、旧读取键、未闭合输入或已有市场采纳均不允许改写。冻结后的个人阶段重读当前事实，在受影响项目上重新检查有效期。正常入口 `h.observe` 可以按序登记一个或多个已闭合 BTC 窗口的原件，最后一次读返回当前工作键，附加观察不追溯到原快照。

业务版本按对象在写入事务中分配。首次创建用 0，精确引用用服务返回的整数身份或 vYYYYMMDD-NN 日期号。按首次写入的日本日期和当日持久序号展示。替代关系按 revision_index 显式前后版本与 replaced_ms 读取。只在初次迁移时从完整序列建立索引，清理后不重排。

按[有效判断](../skill/btc-core-strategy/references/effective-decisions.md)核查条件窗口、投资比较、组合首选和当前依赖。`trading.open`、`trading.public`、`trading.personal` 使用 view=work 读取当期判断输入，按 changes.key 用 view=brief 和同一阶段的 paths 复查。`trading.source` 可按 digests 批量取当前原件。

现有节点由宿主受控入口提交 `trading.*` 请求。市场判断、组合及成员决定、原条件复核和发件箱由同一 MySQL 写入端登记。个人阶段的 `trading.personal` 给出政策日、预算、市场依据和待复评的公开变化。`trading.portfolio_decision` 在一次事务内保存全部有效月度组、独立现货机会及其依赖，USDC 和 USDT 按 1:1 合并计算可调配余额、待扣金额和按日预留的定投。每笔成交保留原结算币。`trading.personal {"hedge_only":true}` 返回主账户各钱包的底层持仓、已核取得成本、合约仓位观察与冻结市场；`trading.hedge_advice` 独立保存加强、维持或减弱保护的建议。各入口结清自己已评估的公开变化。常态按计划足额建议，偏离时登记重大风险、等待代价与恢复条件。交易事实可按原身份单独查询。新个人报告引用相应的组合决定；已登记投递沿原件和原身份恢复。公共查询可从既有 MCP 使用，个人资料、状态写入和原生投递经宿主准入后的正常任务入口。

宿主的 `btc-core portfolio-sync` 复用独立的 Mac 钥匙串只读程序，另行验收用户手动回传的加密结果。原交易任务在公开研判冻结后、绑定个人快照前按需核主账户现货、理财、合约、机器人钱包和到期的个人现货费率。`binance_spot.py` 分开解析订单、成交、理财及各钱包。查缺时先核本批订单和可用资金，再补历史。原程序基线与扩展清单分别校验，单项缺页不清空其他已核分项。`btc-core web-sync` 的本地状态查询不打开网页。凭据仅在 Mac 专用程序中使用。Docker 按回执摘要、主账户、来源程序、查询清单及原运行核实，分开保存各范围与时间。个人阶段绑定同一账本版本。详见[主账户核对](../skill/btc-core-strategy/references/binance-web.md)。

原任务另用同一签名程序读取 [BTCUSDT 个人合约费率](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/account#user-commission-rate-user_data)。原决定中 `commission_quote` 保留请求时间、响应时间和基点数，`observed_fees` 只列历史实际成交样本。费率缺项与持仓、委托和机器人余额各自核验。已核空仓的成本敏感性取原决定费率，不向历史决定补入后来费率。

同次读取[币安 U 本位合约余额](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/account#futures-account-balance-v3-user_data)。只在个人保护判断中使用 USDT 行的 `usdt_balance`。独立记录账户钱包余额、可用额和观测时间，返回的最后变动时间为零时留空。可用额与钱包余额可不同，不能与其他抵押币或现货资金相加。未核实的保证金模式、杠杆、开仓和维持条件不能从余额或抵押资格推断。

服务运行方法、读取器和实际生效的发布须一致。旧目录不能重新投影、复活已关问题或作为回退入口。

`compose.yaml` 的 analysis、reader、collector profile 共用部署定义。分析节点使用独立 MySQL 8.4 数据卷与单独挂载的内容寻址证据目录；核心服务、reader、维护任务在容器内，模型与原生发送/回读、Keychain、三份确认文件在宿主。数据目录、凭据与机器配置只属于节点，不进入源码、镜像构建上下文或云端任务。镜像构建白名单仅包含 service 源码及依赖声明。

可选 `node-scheduler` profile 只启动同一 `btc_node scheduler-loop` 的节点时钟，正式配置默认 `scheduler_mode=OFF`。该循环调用节点自身的 `schedule.tick` 登记真实增量和原到期待办；宿主 CLI worker 只在节点窗口新鲜且无调度故障时领取，不拥有业务时钟。先在一次性本地节点手动复测正常入口、单次领取、重复触发、UNKNOWN 锁止、节点重启和失败恢复，并核对宿主 CLI 的实际登录身份、可用模型及原报告目的地发送与回读；本地通过后才进入正式自然运行验证。`node-scheduler` profile、`ACTIVE` 与 worker 均须在旧正式入口已核验停用、原目的地投递回读已验证后启用。宿主可用适合其实际 Docker/CLI 身份的进程管理器，示例 launchd 只是备选。

`btc_node.api` 是 CLI 与 MCP 的同一业务层。entities 和 business_versions 管理不可变版本，account_storage 分块保存账户，series 保存实际行情和知识时间，retention 解析有效使用，collection 分批回收，backup 生成及核查有效恢复集。

core 计算解释器固定为 Python 3.12.14，与节点保留的冻结行情生产环境一致；镜像来源固定官方多架构摘要。V1 窗口记录的浮点求和末位受生产解释器语义影响，不能用 Python 3.11 的默认求和重新计算 Python 3.12 生产的原件并据此判定原件损坏。升级时以实际解释器和同一冻结原件的正常严格校验核收，数据库路径、源字节、证据身份及精确校验不变，不通过增加容差或重写窗口消除错误。旧顺序求和 V1 的既有精确兼容分支仍保留。

模型与研究由原生入口承接。独立研判完成前不绑定个人账户。研究问题的真实请求、效果、有效影响和时间窗各自核验。

`model.deep.status/claim/finish/reconcile` 复用 MySQL 写入锁和 `node_metadata`，按原 issue/scope/phase/input 和稳定 claim_id 原子防重复调用，项目不设东京自然日次数上限。旧 `model.deep.BTC.days` 及全部旧票据保留原样；新调用写同一状态的 `claims[claim_id]`，status.claims 合并两者，V1 可直接读取，旧 timezone/日期仅为历史兼容；首个新调用把顶层 schema 标为 V2，使旧服务写入器明确拒绝而非忽略新在途记录。只有 CLAIMED_NEW 可启动，精确完成结果跨日 REUSE；原 claim_id 不能换身份，在途和 UNKNOWN 先核清，丢失同 operation 响应只返回核查提示。新阶段可在同日合法预留，但不得冒用旧阶段证明或绕过真实故障、平台容量/用量/安全限制；本规则不宣称任何官方额度。客户端、tasks 和登记消费者须组合采用新 claims 视图；V2 状态不降级或丢弃；旧服务回退将明确拒绝，需保留支持 V2 的 gate/证明消费者或恢复已验证的新版本，不能让旧写入器忽略新记录，旧版固定研究仍可验证旧 days 票据。`model.defect.open/resolve` 保留受影响范围的故障及修复证据。平台代理启动不经过本服务，调用者仍须预留，服务不能技术拦截外部未经它发起的调用。

研究登记的完成凭据使用不可变实际模型轨迹的 SHA256，不以完成说明文件路径代替。已完成票据若误存了非摘要引用，可在同一 `model.deep.reconcile` 中明确提供原 `claim_id`、`outcome=COMPLETE`、`expected_result_ref`、经核实的摘要 `result_ref` 和实际纠错 `evidence_ref`。它只纠正该非摘要引用并追加原值及证据；结果、原完成时间、issue/phase/input 与历史日记录均不变，已有摘要绑定不能替换。登记仍须核验原模型、阶段及真实轨迹，引用纠正不授予后继阶段批准。

### 原生投递回执

新报告采用单一私有页面。冻结稿绑定本人、页面、既有修订、政策及原始决定。h.deliver 核验权限和修订，申请一次更新并读回。使用 BTC_PRIVATE_PAGE_V1 登记修订、实际读回时刻、核验者及全部正文。与原文逐字一致、仅本人可访问且投影完整时，才推进正式底稿。DELIVERED 在此指已经核实发布到该私有页，不推定本人阅读。

页面回读完成后才创建必要的短通知。BEGIN_NOTICE 绑定已发布修订及原会话游标，ACK_NOTICE 只证明受理，VERIFY_NOTICE 核对游标之后的确切消息。BLOCK_NOTICE 保留明确拒绝。未知不得重发。会话不接收整篇正文。页面更新失败时保留该次尝试，仅读原页恢复。正文、短通知及受限旧尝试分别记录。

下列旧会话字段仅用于历史回读、核验和恢复，不能为新报告申请逐字回复。

已经发起投递时，单独请求 `trading.feedback {"attempt":{"report_id":"…","attempt_id":"…"}}`。只读当前运行、同一目的地和原尝试。SENDING、UNKNOWN 和待更正的在用尝试返回 `body,body_hash,destination,attempt` 及已登记的运输或待核信息。已绑定的请求按 `attempt.request.request_ref` 查同一回合。`body` 是冻结原文，核对用的 `request_body` 只能来自实际原生请求。已送达只给身份、状态和时点。这个查询始终返回 `ready_to_send=false`，不开始投递或续期。`h.attempt` 仅用于核对，不能从反馈或操作状态还原发送许可。跨轮待核在当前组合采用后查看 `trading.feedback {}` 的 `reconcile`，归档另走原绑定。

通过已进入的宿主 `btc-core trading` 调用 `trading.record_delivery {report_id,action,receipt}`。下表的字段均在 `receipt` 内。使用原报告、原目的地对象和 `trading.begin_delivery` 返回的尝试身份。地址中的项目字段沿用原对象。 `record_refs` 填实际取得的非空记录引用。当前稿取得完整原生请求及完成正文时，依次登记请求绑定和确认。归档确认直接沿已保存的原绑定处理。

| 动作 | 回执字段 |
| --- | --- |
| `ACKNOWLEDGE` | `schema=BTC_TRANSPORT_RECEIPT_V1`，`attempt_id,recorded_at,status,record_refs,detail`。运输状态按实际响应取 `ACCEPTED`、`PROCESSING` 或 `FAILED`。detail 用实得非空文字，受理时也可原样交 `{threadId}`，须与本次目标一致。仍须核原请求和完成回复。 |
| `BIND_REQUEST` | `schema=BTC_SENT_REQUEST_V1`，`attempt_id,destination,request_ref,record_refs,request_body,anchor_ref,request_started_at`。 |
| `CONFIRM`、`CONFIRM_ARCHIVED` | `schema=BTC_CLOUD_READBACK_V5`，`destination,checked_at,attempt_id,request_ref,assistant,record_refs,absence_confirmed,review`。`absence_confirmed=false`。归档核收使用原请求和原尝试。 |
| `UNKNOWN` | `schema=BTC_UNCONFIRMED_READBACK_V1`，`attempt_id,checked_at,record_refs,detail`。登记实际回读及仍无法确认的效果。 |
| `NOT_SENT`、`BLOCKED` | `schema=BTC_CLOUD_READBACK_V5`，`destination,checked_at,attempt_id,request_ref,assistant,record_refs,absence_confirmed,review,dispatch_evidence`。`request_ref`、`assistant`、`review` 为 null，`absence_confirmed=true`。`dispatch_evidence` 包含 `outcome=NOT_DISPATCHED,record_ref,detail`，其中 `record_ref` 必须列入 `record_refs`。适用于原生记录明确表明本次未派发。 |

- **接收会话已满。** 原生工具返回 `isError=true` 且 `detail.code=conversation_too_large` 时，核目标会话、同一尝试、原游标之后的真实请求与派发结果。确切未派发才登记 `BLOCKED`，在 `dispatch_evidence` 增加 `code="conversation_too_large"` 并列出原生记录引用。其他报错不得填此码。空白回读本身不足以证明未派发。原受理、请求已绑定、超时或相互矛盾的证据要沿原尝试查明。`dispatch_blocked` 保留应报义务并停止向已满地址继续发送。
- `trading.receiver` 用同一 report_id、attempt_id 预留一次普通私人会话创建。PREPARE 可恢复，核实原账户及空白普通聊天后提交 creation_marker。仅 CREATE 授权一次标记发送。重入 RECONCILE 只查证。绑定时附同账户原生列表和新会话实际首轮 proof，服务核原满载证据及代数。BOUND 后 feedback.receiver 是实际物理地址，原节点配置识别逻辑收件人。首份完整回读后解除 first_report_due。
- **运输受理。** 使用发送工具实际返回的记录引用。仅返回目标聊天 ID 时，该回执只支持受理。已经读到原请求时可直接登记 `BIND_REQUEST`。
- **实际请求。** 在目标聊天回读中找到游标之后实际提交的 `userMessage`，使用其 `id` 和完整正文作为 `request_ref`、`request_body`，用所属回合的 `startedAt` 作 `request_started_at`。把实收请求身份列入 `record_refs`。
- **实际正文。** 从同一完成回合取得 `agentMessage`。`assistant` 包含 `record_ref,parent_request_ref,role,body,completed,tool_calls,completed_at`。使用 `agentMessage.id`、原 `userMessage.id`、`role=assistant`、实收原文、实际完成状态、回合实际工具调用和该回合的 `completedAt`。请求与助手身份都列入 `record_refs`。传入 `tool_calls` 的实际列表，已核无调用时给 `[]`。数字、布尔值和空值均不能证明无调用。列表缺失或类型错误时回读原回合，沿原尝试、请求与助手记录重新提交核收，不能据此更正正文或重发。无法确认仍按原尝试处理。
- **核对证据。** 原生回合时间若为 Unix 秒，保留小数并转换为 UTC ISO 8601。`checked_at` 是本次实际核对时刻，`recorded_at` 是运输回执登记时刻。`review` 包含 `reviewer_role=MAIN,agent_id,source_hash,display_hash,bindings=[],checks={},unresolved_issues`。摘要分别来自冻结正文和实收原文的 UTF-8 字节，`agent_id` 为实际核对者。确认送达要求实际完成、无工具调用、无未解问题和全文匹配。正文缺失、标为截断或缺少原生完成时间时，按现有证据保留原尝试。

市场冻结后，当前轮可按原 report_id 和 attempt_id 在相同逻辑收件人下核对早前仍活跃的 SENDING 或 UNKNOWN。只沿原派发的实际会话回读，不得重开已结束运行。其他轮已完成的尝试不从此入口打开。反馈、应报评估回执和成稿资料的 readback_required 标明待核原尝试。它仅反映本次读取时的投递状态，不能用作满载证据、送达回执或免报依据。未确认的尝试和原反馈始终保留。未定位或仍在发送的请求只能核原状态。

保护方向与具体风险分别复核。主账户两次确认空仓且维持 KEEP 时，仅在两端各自的签名费率、报价和三条路径可逐项复算，费率相同，合计栏恰为双边手续费原值或分位舍入值，另一端单列同口径参考且各情景方向一致时，标作 TAKER_BASIS_ONLY。保留原测算，不确认滑点、资金费或实际成交。该差异单独不触发方向通知。已形成但从未入稿的默认通知，还要核实同一接收方的最近实收、原观察逐项按期维持、到期后的新一轮正式判断与两方一致，才能标 SUPERSEDED。保留关联复评，不算送达。文字风险、改判和已分配通知不适用。

旧答复只显示前段时，独立的方向更新须核本轮市场、保护决定、原期限和最近实收。仅当前方向确有变化、原尝试仍可定位、另一次正式评估已冻结，且新稿完整展示新判断，才可按原规则申请本次派发。具体风险改变走绑定最近实收原句的 RISK 比较。两者均不重发旧稿，不代替旧回执。

只有零派发、未改写、仅含一项持仓保护风险的旧稿，才适用到期替代。核同一原底稿、账户和政策。原观察期须逐项按时关窗，复评维持原判断且没有待改项。后续正式决定须在关窗后产生，方向、保护对象与步骤一致，有效期内实际展示新风险和完整保护段落。原稿与通知只记 SUPERSEDED，保留原评估的核实程度，不补计送达。恢复集在原稿未结期间保留这些决定和关窗复评。缺证、逾期、有尝试或义务混合均保持未结。

已受理且能唯一确定原请求、可见前段及先后顺序时，评估和成稿可另列 separate_report。它只列原请求发出日之后新到期的完整日报，以及原前段核实后由新市场和新决定独立触发的变化。相同栏目风险还要求进入新的有效期。不得替换待核原稿、挪用其义务或把过期条件当作当前建议。先从最近实收重评，再按同轮方法冻结独立稿。`h.deliver` 对独立新稿在原会话复核原请求、展示摘要和当前末条，以实际顺序申请 `trading.begin_delivery`。服务同时核新旧稿、当前决定、独立义务和原目的地。任何一步缺证均不派发。后续稿的实收只核销其自身义务。迟到的原回复沿原尝试核收，不能覆盖顺序在后的已收底稿。

原生回合可能先标记完成，正文还在增长。仅取得冻结正文的前段时，按原尝试登记 `UNKNOWN`。`h.readback` 用原请求和实际回复登记只显示前段的事实。服务核对后保留 `UNKNOWN`，原回读可在该版的 `partial_readback` 核对。相同前段不重复登记。全文出现后用同一请求与新回读的真实时间核收。若原生界面已明确显示生成中断、最终只展示前段，在实际回读的 `review.unresolved_issues` 中附 `{kind:"FINAL_TRUNCATION",record_ref:原助手消息身份,evidence:原生终止证据}`，沿原 `CONFIRM` 登记待更正。仅有 completed 标记、等待时长或多次相同的开头都不能证明中断。

效果核验通常沿用原生完成时间。同一发送尝试中，若未核实回读已指向本次请求或回复，或在平台完成时间及之后仍未核到正文，以随后完整核收的 `checked_at` 为保守起点。平台可能刷新完成时间，不能据此抹掉同一请求的回读缺口。完成前仅有未关联到该请求或回复的运输待核记录，仍用原生时间。保留原生时间，按原建议有效期核可参与窗口。历史观测和原始回执不改写。旧版仅有保护描述、缺少原单位价格或期限依据时列为 `NO_FIXED_WINDOW`，不从叙述中推断价格或补造观察期。

## 安装与切换
用节点既有 Docker 配置、挂载、唯一写入者和原生任务。正式服务的 init 或 serve 负责初始化及版本 1 到 2 的一次转换。首次建立全空节点才可在初始化后使用 select-docker-writer，不把宿主旧归档回写为现行交易状态。恢复只用下述恢复集。
同一提交使用 `scripts/release.py --node-config <节点> install --source <仓库> --ref <提交> --stage-only`。确认候选主机方法、读取器和核心镜像一致，现行执行已完成，服务切换期间保留原 MySQL。核对实际状态与组件摘要，再用同一脚本 activate 切换。
原生 Reader 由原调用入口在 core 内执行 reader-poll。沿同一消费游标取最新正文和对应的当前附件，BTC、QQQ、VOO 独立核验。禁止旧附件代替新缺口。reader-poll 回执将身份、游标和文档读取重试分列。document_read_retries 只返回阶段和传输错误分类，空数组表示未执行文档重试，未提供记录能力时返回 null。是否取得有效内容另核 reader.status 和原件。

只读 `reader.status` 将同步成功时间、最后错误、全局消费位置与本频道最后入库更新分开返回。全局游标可包含其他频道的更新，大于本频道记录不证明缺失消息。落后时先核原批次事务。`latest_reports` 沿本机分析读取器复核每个资产的最新正文、直接回复、当前修订和原附件，返回正文时间、收件和可读时间、状态及降级项数。公共简报只按原正文识别。报告缺失、附件缺失、待下载、被拒、不可用和部分数据降级分别记录。可读附件只提供辅助证据，时效、交易时段、代理关系与原始数据验证由分析入口继续核实。

## 故障恢复与数据退出

主账户每份回执直接引用本次完整内容。费用和成交等原始流水按内容分组。持仓的成本、数量、估值、余额核对、核验状态和覆盖范围分别引用。反复核验的状态按规范化字段顺序和原列表位置配回本次精确时间，空串、时区和小数精度原样保留。读取、过期筛选和恢复都核对完整载荷摘要，不依赖上一版回执。已入库的旧原件保留至自身用途结束。
升级时先完成在途运行，核心和维护服务一起换到支持两种格式的版本，再接受新回执。写入新格式后，故障恢复或回退应保留支持两种格式的读取能力，禁止直接使用仅识别旧格式的镜像读取新数据。

`model.defect.check` 的 `allowed` 仅判断已登记 OPEN 故障的范围交叠，不证明模型、执行环境或具体工具的能力。返回保留失败证据、影响/原因引用及能关联的原票据和阶段；旧记录的多项匹配全部列出，不猜唯一来源，也不重写历史。新失败结算保留原 `failure_ref` 与票据身份。`model.deep.claim` 的对应拒绝明确标为 `LOCAL_MODEL_GATE` 并附同一上下文，不能把它转述为平台安全拒绝、模型整体失效或用户授权缺失。诊断上下文不会清除故障、放宽前缀匹配或豁免 DIAGNOSTIC/消息审阅；后继仍须核真实依赖和适用准入。
写入使用稳定 operation_id 与请求摘要。结果未知沿原请求及回执核查。结束用途后只保留防重身份，重放不得再次产生效果。当前用户结论、真实账户事实、程序运行及实际投递分别核验。
`backup --directory <新目录>` 在空闲边界取得 MySQL 一致性读视图，保护复制期间仍被使用的原件。`restore-database --directory <恢复集>` 只写空数据库及空对象根。校验清单、完整内容、表、字段与外键，并按恢复时刻再次排除已失效的状态。

已实收的保护、定投、补仓与存量比较按同一份实收、原决定、条件和期限登记。到 `close_ms` 停止取样和催核。已关窗的终值及核验依据留供随后四周复盘，`review_until_ms` 起退出该用途，其他用途独立到期。原报告、建议有效期、观察终点和最迟核验时间均不重置。缺少可核终值的 `CLOSED_UNVERIFIED`、价格代理、成本不全、重复修订和重叠窗口均不计为完整净结果。已有实收只使用当前仍可恢复的登记，不能根据当期持仓或同一标的的其他报告补造旧结果。

`expiry-preview --manifest <新清单>` 只读取源库和文件，列出精确身份、逻辑字节与 SHA-256。获对应确认后 `expiry-apply --manifest <原清单> --approved-sha256 <确切摘要> --recovery <较新的同节点恢复集>` 按当前引用取交集。这是手动固定批次入口。启用日维护后每日 00:35 JST 起按 USE_WINDOWS_V1 自动选择、核验更新的恢复集、重查引用与物理删除。批间让出写锁，中断后沿原摘要和页号续作。常规清理不继承历史人工清单。
`maintenance-loop` 同一工作进程记录识别、失效、恢复集、删除及核验结果。按[运行维护](../skill/btc-core-strategy/references/runtime-maintenance.md)分别核表行、文件、备份、实际分配与可用空间。勿为分析重启共享数据库。
现有主机流程审计以 `node_pipeline.py` 只读核原生小时登记和对应的实际运行身份。`pipeline.status` 核最近已结束一轮的固定发布、正式市场、账户、组合、反馈和原渠道回执，以及正在运行的身份。权限失败、服务中断、逾期反馈和身份不一致独立报警。旧策略文件不再证明调度或当前决定。

### 决策依据和恢复

独立市场冻结后的个人工作表保留同一份 value_drivers、估值时点及各组 holding_evidence。用 h.choices(p,q) 比较本轮公开经营实测、各档实际覆盖、当期计划与额外投入的不同代价。按同一持有期核新增部分的费前变化。全部有估值才算两种情景下的打平权重，缺腿只反推该部分的打平回报。COVERED_ONLY 与 BEFORE_COSTS 分别说明部分覆盖或完整费前对照，net_verdict 另存净价结论。只有真实有利的净价和执行依据才允许提出可执行的购买。

偿付和退出受限不删除经济首选。非现货减持倾向绑定实际钱包、数量、经济净额门槛和逐项复核。它不进入可卖指令、可用资金或成交结果。仅经济上确实无法排序才保留局部未决，核实支付退出均可行时相反选择各自获胜的依据。相同公开来源可共用，定投、补仓和存量要分别判断。

分派金额按基金原始除息日进入持有比较，不与已含分派的总回报重复计证。by_unit 区分签名钱包未列与数量已核、缺直接退出路径。后者仅限本品种独立估值和已核常规收盘的每份条件比较，保留原数量，净额门槛不构成指令。长期逻辑成立时仍核当期新增风险。matched_risk_sources 仅对具备本期压力的标的给出可查入口。若按此偏离预算，须有不同起日、同期限、原配比、含费用的两侧净差及独立取舍依据。

未绑定草稿的保护风险只在原接收方、同一主账户已证无仓、连续相同决定的适用范围内核对替换。同轮核相邻决定、同一市场、账户、观察窗和现行触发条件。跨轮核过期、实际复评及无待改判。正式稿可绑定复评后的当前条件。遗漏在上一份通知的历史项，只有紧接原底稿的完整实收逐句显示现行判断与触发条件才可按替代处理，保留撤回凭证，不计旧稿送达。缺复评、错目的地或未核收仍留原责任。

组合预检失败时，原生客户端沿本轮 run-work 暂存可修订的私有输入。h.unsubmitted 只读取未提交的输入，h.draft 只读取明确业务退回。按运行、线程、发布及工作表复核，键变化转入重新评估。原生状态只保留摘要，终态沿原有回收机制释放。页面更新时，未核实的在途通知仍保有其原报告和核收依据。

## 持续验证

验证依据当前变化及真实消费者选择 CLI/MCP、并发、版本冲突、数据生命周期、备份恢复及故障恢复等必要行为。案例、合成输入与临时 Compose 由本次任务在仓库外或忽略位置管理；原运行器和锁定案例不进入正式源码，也不成为后续启动条件。

隔离验证前核实际 Docker/MySQL、reader 来源、在途工作和资源预算；限制本次资源并保留原失败，退出后只清理本次创建且可重建的对象。原事故记录及未知效果按原范围核实，不能因旧容器名称、历史测试数量或过期阈值扩大阻断。缺少真实组合、故障恢复或目标规模的执行证据时分别保留缺口，不以离线或安装通过代替。

自然验收使用已有分析任务的真实输入、状态变化、消费结果及送达证据，不增设写入方，不因日期届满或测试标签自动通过。工程回放、实际采用与业务效果分别记录。

关键缺陷以 `acceptance.defect` 保留失败和受影响窗口，实际修复复验后调用 `acceptance.repair` 绑定缺陷序号、发布及证据。整体验收从正式切换次日起覆盖连续三个完整日本自然日。按原生任务登记时间划分日本自然日。跨午夜完成的步骤和回执归原触发，保留步骤实际时间。按已结束运行、正式市场、账户、组合及反馈确认真实采用。只存需要核实的阶段凭据，不展开整日原始操作。过期检查退出，未解决缺陷按原编号承接并阻止验收通过。

启用自动过期后的首次 `acceptance.start` 沿现有窗口重新确定三个完整日本自然日。保留切换日的实际运行和未结缺陷。重复启动不重置。验收期内的清理按原计划日保存 `maintenance`，含实际完成时刻、清单与恢复集摘要、保留与删除计数及容量测量。`complete_receipts` 在服务端按当天制作并实收的完整报告汇总回执摘要，节点日检查只返回数量。普通运行、静默、提交受理和局部稿不能单独证明当日完整交付。

日本时间 23:50 的原主机容量任务按正式服务的实际挂载核对活跃文件、恢复集独占文件、辅助资料、本机运行资料、日志及 MySQL 数据卷。相同文件系统内的硬链接按设备和文件号只计一次，先计活跃文件。Docker 保留的日志流为逻辑字节，单列。文件分配和数据库分配加总仅表示所核范围的占用，不能推断整台主机可释放的空间。新范围第一次测量、范围改变或日期不连续时只记录实测值。相邻两个同范围日本日期按实际间隔计算各项和总量差，原记录保留三个验收日和前一基准日。当日检查在 host_capacity 读这份记录，维护时段的容量核验随 maintenance 单列。

日检查返回 `native_roster`（登记日、总数和全部登记身份与时刻的摘要）及 `usage`。在 `acceptance.record` 中，运行或送达判通过需要把原摘要交给 `checks.cli_mcp_runtime.native_roster`。未进入业务的触发、跨日长间隔及在途任务不能被一条成功覆盖。用量保留不完整轮消耗，区分可核实的完整决定、普通轮模型往返和可比输入输出总量。只有原冻结用量文件可以作为 `--baseline`，缺少时相对项未知。

日检查在原节点执行 `btc-python -B <固定发布>/service/node_pipeline.py --day YYYY-MM-DD`。使用原生登记和 `acceptance.window` 逐轮比较，核到跨午夜任务终态再判定。原生小时触发有偏移，不按每日固定次数推定成功。缺登记、未进入、只完成部分步骤、未核实的应发报告或超过原巡检时限的间隔均需查原结果，缺口只记在受影响的验收项。日检查只读，实际检查结论仍用 `acceptance.record` 的输入、状态变化、消费结果和证据。

原小时任务结束后，inspection.review_day 仅指向当次原生登记日之前、原验收或后续连续复验最早缺核的一日。冻结入口 review-day 复用上述日检查，分别核原生登记、实际阶段、复评触线及后续测算、当日错误与事后修复、正式报告回读与通知。完整日有原轮在途不交。实际评审仍由原任务按九项填写。提交前重读并匹配当日资料，校验归属和采纳，证据采用原窗口和原生用量快照。日检查不改业务事实、不重发、不开新调度。未自然触发的低频事项 NO_OPPORTUNITY 给出 natural_gap，与另有实际回放的 REPLAY_ONLY 区分，均不算自然通过。

首次采用及原三日验收的日期、结果和缺陷保持不变。原日检查实际记录 FAIL 或仅有回放时，沿用同一份日证据，从次日起核连续三个完整日本自然日。再次失败从该失败次日重新计连续日。跨日首轮早于上一日结论时，只保存当轮和维护原证据，未发生失败不增加复验日。后续进度看 acceptance.status.recheck 的实际核验日期、未核日期及未触发事项。原失败日仍显示在原结果，复验不自动关闭原缺陷。

原节点的 maintenance/usage-baseline.json 只接受原冻结样本，保留文件摘要，缺文件仍取当前实测，不算已比较。原操作到期时保留必要的阶段凭据、计数和处置结果。指标在各自启用后计数，历史没有采集的字段不能解释为零次发生。修复、触发和投递记录由原路径承接。

局部行为纠偏沿现有任务追踪。按问题所需审阅锁定真实输入、完整结果和正文消费；采纳、送达、自然执行及后继效果仍需各自实际证据。`acceptance.repair(preserve_window=true, verified_scope=[...], remaining_scope=[...])` 可在原缺陷编号下记录已修范围，`acceptance.status.partial_repairs` 回读仍待场景；未清空 `remaining_scope` 时该编号仍在 `open_defects`。后续仅能从已记录待办中逐项核实并追加证据，全部完成后才关闭该缺陷。整体修正重开三日窗口，局部核实不重置窗口。安装和合成测试不构成内容验收；具体接续见核心 Skill 的 runtime-maintenance.md。

`acceptance.status.scope=LOCAL_NATURAL_ACCEPTANCE` 只表示本机自然验收；源码发布、采集节点迁移、云端环境发布和全新任务验证分别核实，不由本机状态推导，也不作为其他操作的一概前置条件。卖竭投影保留附件前30天原料但不将预热行写成派生观测，避免滚动导出边界撤销旧有效值。

`prices.query` 的投影 `provenance.retrieval.raw_ref` 对应 `original_digest` 保存的实际原件：reader 附件使用 `/measurements/seller_exhaustion_daily`，冻结快照使用 `/assets/BTC/datasets/seller_exhaustion_daily`。引用哈希绑定该位置的原值，不能用规范化后的结构替代原件。已存错误引用通过显式写操作 `prices.repair_seller_references`（`limit`、`after` 分页）追加修正；原观测、原获知时间和原引用不变，不增加数值修订。查询仅在 `as_of` 不早于修正获知时间时提供附加 `reference_correction`，其中 `corrected_ref` 可按 `original_digest` 解析。缺原件或原料不一致明确返回 `gaps`，不猜测修正，也不阻断正常市场分析。

研究 claim 的可选 model 字段记录当次请求选择，不是执行资格或实际型号证明。真实作者、输入、阶段、完成和结果摘要分别核验。按 issue/scope/phase/input 防重复，型号表示或选择变化不会重开已完成研究；保留原 claim 字节和历史用量。原生证据已暴露的运行配置如实记录，未暴露的保持未知。宿主发布包和 Docker service 都消费这份源码，必须分别安装并核对实际字节。

### 币安账户的个人配置输入

在 `trading.personal_ready` 按[小时任务绑定](../skill/btc-core-strategy/references/binance-web.md#小时任务绑定)读取分项 `evidence_checks`。预览和正式导入复用同轮原件。服务按同一政策、原币、日期、协议期数内的各期预留和未结占用在导入时重算。绑定后同一入口回读 `account_snapshot`、`spot_totals_refresh.bound_checks`，原快照不可重绑。新轮不接收浏览器处置字段。网页资料只按[重大风险后置复查](../skill/btc-core-strategy/references/binance-web.md#重大风险后置复查)后续核收。

在节点配置的 `binance_account.codex_cli` 指定已连接 Binance Account 的原生 Codex 可执行文件。原小时任务冻结独立市场判断后，个人入口经子账户授权调用 `sub_account.getMainAccountAsset`，取得主账户现货的只读回执。存量多钱包快照按原引用保留，当前配置判断只投影可归属主账户的部分。宿主在已有私有事实目录保存按原运行编号标识的回执，服务将其登记为这一轮的个人事实版本。复用同轮版本或追溯旧报告时按原引用读取。未配置此输入的节点继续使用既有个人事实来源。
