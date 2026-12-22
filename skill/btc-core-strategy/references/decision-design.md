# 交易决策主线

本文件说明周期论证、风险收益比较和个人取舍方法，职责与正式入口按[交易系统闭环](closed-loop.md)。下列历史字段名用于定位已存证据，提交使用本轮正式入口返回的要求。

## 先完成公开决策

基金连续申赎按同一具名范围、同一方向和美东经济日核算。最近几日均净赎回只说明这个观察窗。先核前一个可比交易日，再判断本轮从何时开始。同一日补报只更新一次已报小计。对账时按当时已知的表头、缺项、更新时点和版本比较，不把不同版面拼成新证据。若前日缺报、跨休市日期无法核实或范围改变，写明看过的日期或最少已证天数。标题、变更摘要和复盘不得把观察窗改写成完整持续天数。

需要写明具名基金连续第几日时，在 `trading.market` 的 `result.fund_flow_window` 提供 `{funds:[基金代码],source:原证据引用}`。来源为本次 evidence 中带表头、含前一不同日及其后逐日原行的 Farside 原表。可用竖线分隔的原表头和行，或 `field_order` 与 `original_rows`。服务逐日核实指定各列，按最后一个已报日期回看，缺报或断档不能确定起点。合计流向和多只同向各自说明。若 `trading.public.review.fund_period_to_reassess` 提醒原口径有误，重核原日和更新数字，说明修正是否影响行动。

采纳前，逐句把主情景、结论中已经发生的事实，与专项评估、交叉核验和原件对回同一对象、经济日、覆盖范围、方向和实际获知时间。引用周期论点只能证明引用的前提。新增加的支持和反证各自需要依据。同一份披露或同源转述不能算两条独立证据。主动买卖和基金净申赎分开核，单只基金与全体、早期预收与其后退款、已签替代合同与现金再到账分别处理。要用持续性支持判断，就交代连续可比的观察。遇到缺列、改名或新一期未报，保留已报小计和未报范围，不能把空表的零当作已知事实。旧窗口与最新证据不一致时，说明两者分别支持什么、哪个影响本次选择、原理由还剩多少。更正事实后即使动作未变也要重核并撤回失效理由。

先复评上一公开版本的原条件，再形成本轮冻结判断。需要改判时优先在 trading.market 采用新 result 的同一次请求附 condition_reviews，用 trading.review 的公开字段登记每项，已登记的复评直接承接。服务把原条件复评和新判断写入同一事务，返回实际接受的引用。个人复评、通知及事后现金比较单独处理。发生冻结后新反证时保留原复评与预警，冻结失效的判断不能进入个人决策。下一轮从 trading.public 的 review 和 predecessor 查明改变的原条件，按新事实先重估市场，再重算补仓与保护，不沿用过期动作。

先核事件首次发生、披露和本轮获知的时点。分清同一项目的直接验证、同业反例和已经计价的旧事。原风险缓解后按改变的现金流、贴现率、违约或采用路径重估合理价值与受损区间，说明原折价有多少仍在。旧预期与本轮证据逐项对照，缺资料时找能改变估值结论的临界值，主动核对原件或用有证据的上下界约束。股票核经营现金流、权益稀释及单位权益，币种核持币需求、价值取得、供应与流动性。链上成本、历史倍数或价格下跌本身都不能证明折价。暂时压力、核心价值受损和重大永久损失分别判断。

各市场独立判断当前处于什么阶段、什么力量在主导、价格已反映多少，再展望未来 1–3 个月。阶段可能持续、逐渐失去动力或被另一种力量取代；转折发生在证据显示行为和定价已经改变的时候。判断用当时可获得的公开资料，已确认的配置政策在组合阶段使用。

每小时回到上一次有据的周期判断：如果主导力量仍在，本次冲击应让价格怎样反应，实际又怎样反应？结合上次判断以来可比的独立观察，检查新驱动及原条件以外的反证。同源转述和重叠行情只计一次。把原解释与最强竞争解释放到同一段市场过程里检验。例如，若多次可比抛压引起的跌幅持续缩小，且独立现货成交支持有买盘承接，即使价格仍在原区间，也应重估卖方的影响；若上涨主要可由合约回补解释，越过旧上沿对持续需求的证明力依然有限。按证据分别裁决主情景、把握和现价参与价值，允许原方向延续而下行风险已显著缓和，也允许主线仍不明。

把各市场放回同一主情景和最强竞争情景，比较哪些收益依赖共同驱动，哪些另有盈利、供需或货币重估的依据。以当前买价说明参与哪类机会有补偿、风险是否叠加、等待保留什么选择又会错过什么。只有单个市场出现新事实时，明确传导范围，其他资产按仍有效的原依据判断。方向正确不等于现价补偿足够。没有可靠数值时作有依据的定性取舍，不把结构位距离当成收益风险比。

现货研究先问在这个价格取得什么。股票指数按可覆盖指数权重的盈利、现金流、增长预期与可比估值，判断现价要求的兑现程度。BTC 从新增需求相对可售供给、完整周期内的吸收力和同类机会估计价格吸引力；BNB 单独核验使用需求、供给与集中风险。黄金先判断金价本身，再检查载体相对底层的折溢价。没有可折现现金流的产品采用有边界的情景比较。期限相配且有解释力时用美债收益校准贴现或风险补偿。回到组合，资金为自有时衡量买入与等待对该笔资金的得失。费用和滑点归入执行，只有足以改变可实施方案的异常摩擦才会改变安排。用同一项公开估值支持月度计划和独立机会时，两者仍按各自用途和预算决定投入。原空单独立判断本周期的下跌是否已走到值得减持的位置。

完整评估沿同一组周期路径考察交易任务涉及的市场、配置机会、独立机会与等待安排。对每项会改变选择的机会，说明当前价格已反映哪些预期、主路径与竞争路径各怎样影响净回报与风险、等待的代价及什么证据会改变排序。个别新事件可能只改变一种资产的定价或下一项检验，市场作者明确其影响范围，并在需要时复核原论点。

公开决策由独立的周期论证及相对机会判断承载。新结果按本轮正常入口记录，历史结果按已证范围接续。论证应保留以下实质内容，技术字段名供读取[历史接口](v4-contract.md)时定位。

- `as_of`（真实形成）、`knowledge_cutoff`（证据截止）与 `horizon {start,end,basis}`：真实公开形成时点及 1–3 月前瞻问题，非保证持续或固定复核周期。
- `thesis {status,conclusion,confidence,drivers,priced_in,strongest_alternative,strongest_falsifier}`。status 为 ESTABLISHED / UNCLEAR；driver 的 mechanism、transmission、observed_response、refs、counter_refs 构成可核证据链。最强竞争解释和反证均有 argument、implication、refs。
- `opportunities`：每项 id、asset、stance（PARTICIPATE / WAIT / AVOID / UNRESOLVED）、return_basis、downside、net_cost、limitation、rationale、refs。至少比较两个适用备选且包括等待；`preferred_ids` 与 `comparison` 给出实际相对取舍。
- 周期主路径可以已建立，而现价下资产净回报仍不能排序。此时仍完成相关比较，保留已成立的局部或条件偏好。说明采用的选择准则及其适用范围，包括净回报或风险补偿、降低集中度、控制尾部风险或保留选择权。稳健偏好须说明适用理由与所放弃的上涨机会。费用差异不单独证明净补偿。比较基金现金回报时须核验样本指标的口径、基金权重与覆盖，才能判断个别公司 OCF、OCF 减现金 PPE 与 FCF 对比较的影响。等待同时保留现金、放弃资产上涨的参与，按实际资金用途和同一期间比较。
- `prior_review`：旧论点的 prior_id、claim、outcome、reason、refs，旧预测只作待核假设。
- `crosschecks`：source、origin_group、as_of、finding、disagreement、influence、refs。按实际来源依赖解释证据，不将同源转述计为多个独立支持。
- `events`：event、occurred_at、effect、decision_changed、reason、refs。只记录已发生事件对决策的复核，未来事件是条件，不伪装成已观察事实。
- `path_comparison {paths,ranking,preferred_ids,basis,unresolved}` 保留真实竞争路径及其机制、传导、延续、早期转折、已定价、失效与机会影响。把趋势延续证据与早期转折迹象分开。未决时完成机制比较并说明缺少哪个鉴别条件。

原市场、factor、forward 和区域接口继续承载底层事实及历史消费者兼容信息；其含义必须与主对象一致，不得反过来强迫新研究继承旧周期或围绕旧模块组织。程序核引用、时间及身份；模型核实论证、定价与选择是否成立。字段齐全不证明业务通过。

## 上涨、回撤与修复

从上次可核判断出发，分别回答三个问题。现价还要求兑现多少增长或买盘？同一持有期的可持续价值和受损范围变了多少？谁被迫去杠杆，损失是否传到了其他借款人？三者可同时变化。先给主因和最强反例，说明各自能解释的范围。资料不足时保留竞争解释，标出会使两个安排互换的价格、盈利或融资条件。

1. **上涨就评估透支。** 以当时可得数据反推隐含增长、利润率、终值倍数或净吸收量，对照兑现能力和替代资产成本。辨认盈利追上价格、估值扩张和融资产生的脆弱性。预期回报降低先影响边际加码，另核有无足以改变长期定投、持有或保护的风险。写下何时、看到什么会证明高估判断错了。
2. **回撤重估。** 把上次价值范围按原假设滚到同一比较日和单位，另列时间推移、已付分配、汇兑和载体变化。再依次替换经营或需求、无风险利率与风险补偿，检验替换次序对归因的影响。用同币同份额的旧、新含费成本 C 和对应价值 V 核对溢价变化 `Δ(C−V)=ΔC−ΔV`。V 若是未来终值，先按相同估值日折现，或在同一终点直接比净回报，避免再扣同一贴现。区间交叠、期限不可比或旧值缺失时不报虚假占比。区分原先乐观预期回落、资金变贵导致合理倍数下移、经营或需求损伤、市场失灵折价。价格跌得慢于价值时可能更贵。
3. **核传播范围。** 区分功能正常、个别主体受压、广泛收紧、关键市场失灵和证据未足。沿抵押品缩水、追保或续作失败、被迫卖出或削减投资、债权人损失与缩贷、其他借款人和市场受阻逐环举证，标明第一处缺证和最强反证。用成交深度、发行及展期、替代资金、资本和现金流检验。流动性周转、最终偿付和政策工具已宣布、实际使用、功能恢复分别核。利差走阔、共跌或一家公司违约不足以外推全市场。支付、清算、赎回或关键融资实际中断，先按已证范围重评可成交性、相关暴露和保护，随后追踪外溢，不等月报。
4. **修复逐项撤防。** 对照原期限和因果环节验证成交、融资、新增信贷、现金回收、真实需求及报价。融资接续只撤销有证据消失的断贷风险。若现金转换或偿付仍差，重估其独立损失。反弹可能已吃掉折价，价格不动也可能因风险下降而恢复原计划。逐条处理条件和旧反证，撤销过时等待、减额或保护后重新比较，保留尚有效的防御。任何新增等待要有新证据、期限和后果。

按[价值因子研究指引](../../../project-methods/价值因子.md#货币与资产价格)核货币、信用、资金价格、实际可得性和去向。慢数据在新发布、修订、机制转变或基期敏感时重算，盘中承接原可核版本，先查足以改变结论的增量。研究中分别给未来 1–3 个月与政策持有期的判断。同一冲击经过多个产品传导时在组合层只计一次，比较共同压力、局部受损及修复推迟。若证据只能支持范围，说明在范围哪一侧会改判。

### 从论点到个人动作

同时有周期论点和产品估值时，逐个论点核其影响范围。产品没有实质依赖时无需添加引用。确实与全部产品估值无关的论点，在 `result.unlinked_theses` 以论点键对应具体经济理由。后续传导改变时重新分配关联，撤掉不再成立的例外。旧版缺失关联的记录按原样读取，下次独立判断在新版本补齐，已经冻结的运行沿用其原依据。

公开阶段在 `theses` 沿用问题键，把主因、资金与经营传导、竞争解释、已反映部分、预期响应和反证写入原字段。共同驱动按真实影响范围引用，各产品独有风险单列。把起算时点、固定检验期和反证后果落到原 `conditions`。在 `valuations` 的 `basis`、`price_implication` 写明同口径变化与剩余空间，`holding_case` 核观察、传导、反例和持有期影响，`holding_estimate` 或 `holding_value_gap` 保留基准、不利和适用的延期情景或缺口。决定估值或风险的论点键列入该产品 `thesis_keys`。证据强弱、哪种解释占优和是否足够便宜由研究作者裁决。程序验证确切来源、时点和引用关系，不按信号个数打分。

冻结后先处理 `changed_valuation_theses` 和 `scenario_review.changed_findings` 中相应产品，逐个比较原安排与最近备选。只有论点更换、加入或移出确实依赖的估值才按该关系重作决定。保持原动作也需要当前理由。单纯价格变化按原估值比较流程复核，避免为每次报价重建长期论点。

| 资金用途 | 本轮必须解决的取舍 |
|---|---|
| 当期定投 | 按正式政策日、预算与权重比较足额、减额、月内等候。普通估值回落仍以计划为基准。只有未充分计价、足以影响持有期的重大风险或真实资金约束才支持偏离，说明恢复、到期及放弃反弹的代价。 |
| 额外补仓 | 先保留已占用与跨期定投资金，按原币核交割。逐组用同一笔资金比较现在小额、分批、等更低价格、等新证据，分别求价格改善与同价价值修复能否改判。价值受损先重估，折价覆盖合理误差且组合扛得住联合压力时主动评估左侧参与。缺价、缺值和主动等待分开。 |
| 已有现货 | 按底层合并持仓，保留各载体约束。对比保持与减至可承受量，必要时评估全部退出。核已有与新增共同下行、保留现金及错失修复，不从停止买入推出卖出。 |
| BTC 合约保护 | 只据核实的现货风险比较减现货与保护。用同一风险窗口比较余下下探、反弹回吐、资金费、基差和交易成本。风险解除或保护失去补偿就重算减保、撤保。仓位未知保留条件方向，不推定成交。 |

按原时点复盘方向、机制、时机和动作得失。把当时的首选、备选和等待条件固定下来，比同期限可成交成本、回撤、兑现与错失。方向正确而选择更差也记录，未知成交不写成实盘盈亏。对错误只修正被证伪的环节，不改旧版或顺延预测。

## 标的估值来源

股票基金以发行方组合特征、指数盈利或覆盖主要权重的企业财报为起点。核对报告日期、盈利口径、估值水平与可比对象的差别，再判断现价要求的兑现程度。跟踪同一指数的两只基金只能验证口径。经济资料可以沿用到下一次披露，期间的价格变动要按原盈利和份额口径解释。Nasdaq 最新一期 Global Markets Dashboard 也提供指数预期盈利倍数与同口径十年均值。当前产品的入口见 [Vanguard VOO 基金资料及组合特征](https://workplace.vanguard.com/assets/corp/fund_communications/pdf_publish/us-products/fact-sheet/F0968.pdf)、[Invesco QQQ 发行人资料](https://www.invesco.com/us/en/financial-products/etfs/invesco-qqq-trust-series-1.html)、[Nasdaq-100 盈利与估值历史](https://indexes.nasdaq.com/docs/NDX%20Extended%20Presentation.pdf)、[Schwab SCHD 基金特征与收益](https://www.schwabassetmanagement.com/products/schd)。

BTC 的链上已实现市值与供应量可估计持有人上次转移的成本基准；结合相近市场阶段、持续需求与潜在卖压解释现价的溢价或折价。BNB 比较已产生的实际使用、费用需求、流通或销毁与价格。仅有开发计划时，按未来情景评价。方法与原始资料可从 [Coin Metrics BTC 日度价格、MVRV 与供应量](https://community-api.coinmetrics.io/v4/timeseries/asset-metrics?assets=btc&metrics=PriceUSD%2CCapMVRVCur%2CSplyCur&frequency=1d&page_size=1&paging_from=end)、[BNB 网络统计](https://bscscan.com/charts) 核验。

黄金的实际利率、持有需求及可比时期金价解释底层的吸引力；载体价格与每份黄金权益及同时点金价比较。场所间报价一致只验证报价。GLD 的每份含金量、金价和净值由[信托历史资料](https://www.spdrgoldshares.com/usa/gld/)提供。

## 事前预测与市场定价

先把会分别对错的判断拆开，如事件发生、影响持续期、盈利或需求传导、当前价格的补偿。保留形成时可知的事实、可比历史、最强竞争解释、各自观察窗口和足以交换排序的证据。对照事件前后市场赔率、对应期限期货或期权以及资产自身价格。已进入贴现率、现金流或风险补偿的影响只计算一次；识别额外损失，也承认价格有时已经反应过度。按相关性选择政策、监管、经济、地缘或价格问题。用独立定价来源核股票或现货。

- 经宿主 `btc-core trading` 使用 `trading.public {event_search:"…"}` 找相关事件，`trading.public {event_slug:"…"}` 只取原题与规则。BTC 日度价格事件通常可按美东日期查 `bitcoin-price-on-<英文月份>-<日>-<年>`。先从自己的现价判断选择值得比较的区间。不同日期、价格源、触价与终值各按自身命题核验。
- 公开阶段按需取 `trading.public {options_expiry:"YYYY-MM-DD"}`。返回 Deribit BTC 反向期权每个到期日的持仓集中、25 Delta 看跌和看涨的双边隐含波动率、看跌减看涨的报价范围及原件引用。引用用每项 evidence 的 source。Delta 用实际 ticker，缺乏同侧包围报价时按已取得的范围判断。持仓观察对应源快照之前八小时。要量化变化，把上次同到期返回的整组 evidence 作为 previous_options 原样交回同一调用。程序按真实原件重算两次双边波动率差的变化范围及相同行权价的持仓变化，时间重叠的报价保留为单次观察。需要判断新增流向才读逐笔的主动方、大宗、组合标识和披露时点，限制对开平与身份的归因。[Deribit 口径](https://docs.deribit.com/api-reference/market-data/public-get_book_summary_by_currency)
- `trading.forecast {market_slug,outcome,prediction,basis,invalidation,evidence,seen_odds}` 登记初判。outcome 是所评估的标签，可选 `probability:[下限,上限]`，点估计的两端相同。规则中的公告或结果可知时刻早于挂牌结束时传 `cutoff`。已看到同题赔率时如实给 seen_odds=true。原题原预测直接使用 pending_forecasts 中的 forecast 引用。宿主从 Gamma 提取题面；当轮来源、原预测及服务器登记时点保留在公开历史。
- 只读市场共识时使用 `trading.public {expectation_quote:{market_slug,outcome}}`，现金盘已收盘时加 as_of 取该结果在截止前一小时内最后一笔历史价格和实际观察时刻。历史价格只表示当时的市场定价，双边深度按当时证据另核。当前盘口不带 as_of，返回原题、买卖报价或实际状态、来源时间和证据，可直接引入 `trading.market`。比较变动时保留两个观察时点与当时信息集。检验自己时，登记后以 `trading.forecast_quote {forecast}` 取原报价；后来已见赔率的修订保留知价背景。单边、宽价差或条款改变只限制对应比较。
- 在同一次 `trading.market` 顶层给仍在窗口内的预测提交 `forecast_comparisons:{市场slug:{conclusion,reason,same_information,probability?,evidence?,forecast?}}`。reason 说明哪些证据增强、削弱或推翻哪条解释，影响的是概率、时间、传导还是价格补偿。指定本题证据时用公开引用，省略则采用本轮市场证据。只根据新事实修订时给原 forecast 引用和 same_information=false，可直接更新。新决定与沿用市场的实质复核都按同题续存。`trading.public {forecast}` 的 comparison 是最近一次，previous 指向上一版，用同一入口加 comparison_version 读原版本。金融赔率已变时，自身观点或组合金额都可以有理由维持。
- 到期用 `trading.forecast_settle {forecast}`。币安正午区间按约定终局分钟和边界结算，其他题目从规则指定来源登记事后观察并提交 evidence、observed_value、official_outcome、reason。指定来源先披露时登记原始观察，结束该事件的预测并等待平台结算。平台先结算时保留其结果，等指定来源发布后再评分。两种等待均可跨轮读取，其他尚未兑现的影响按各自期限复核。规则变化、取消和争议保留实际状态。first_decision 与 last_decision 分别保留首次对照和结果可知前的末次判断。brier 比较同信息窗口的点概率，last_brier 用末次判断自己的同时点盘口。区间和文字判断按原话复盘；通过 `trading.public {forecast_history:{limit,after?}}` 分页读取，同一题的修订只算一题，相关区间用 event_ids 识别。

同一投资判断不同部分可分别到期。窗口已过就撤下过时的入场理由，有窗口内实证时核对兑现或时点落空，披露延迟时保留待核。哪条前提失效就重估依赖它的价值。事件已经兑现或价格提前到位时，以今天仍能取得的净收益决定是否继续投入或保留保护。随后追踪的新期限独立登记。预测竞赛中准确者常作渐进修订，决定性反证也可一次改判。伯克希尔对 Tesco 的减持和退出说明，数个可单独核实的经营变化可以共同推翻原判断。[预测修订研究](https://faculty.wharton.upenn.edu/wp-content/uploads/2022/03/1-s2.0-S0749597819300949-main.pdf) · [伯克希尔股东信](https://www.berkshirehathaway.com/letters/2014ltr.pdf)

## 再完成个人决定

交易系统是已确认策略的维护处。原政策变更同步正式服务后，运行节点配置的 `reader --node <原节点配置> --markdown`，将生成的获准政策发布到配置的 GitHub 仓库、固定分支和路径。按已有文件 SHA 更新，回读完整字节和提交，再以原修订号同步私人策略页并回读。重新读取源版本，遇到并发更新接续同一次确认。只发布政策预算、配比、生效及终止日期、用途和约束。余额、成交、持仓数量、个人观点由原有私人来源负责。

公开研判冻结后，个人报告使用当时已知、对目标计划日生效的政策和带时点的账户账本。已有现货、定投、整组补仓和合约保护分别给出首选、决定性理由、同额同期限备选的代价和改判条件。把扣费回报差换为该笔资金的金额，说明与下行风险合并衡量后为什么选择它，能估算时给出备选打平的可成交买价、风险补偿和核价时点。数量未明可给每 BTC 的保护、费用与反弹损失。核实空仓时判断新开和空仓。实际成交单独按账本核算。

云端周研、预警和收盘简报各自核对公开政策与引用，保留独立结论和后续修订。助手小时复盘以实收为起点，按同一标的、用途、计划日、期限、边际资金和证据可知时间解决分歧。主线日报沿最新复盘核后续变化，先给一条有依据的首选、金额或条件、最重要代价和改判条件。新证据推翻关键理由时可以不同于本地实收，标明正式系统是否已重评。相同来源的重复引用只算一次，不按票数或日期排序选结论。助手不代改正式策略、仓位或占用。

按生效政策的用途和适用期间确定每项决定及其后继。政策日复核当期预计投入，独立机会复核在原定投之外追加的净值与集中风险，原空单复核实际币安现货需要多少保护。月度计划日前，日内波动只在足以改变持有期风险时影响该期金额。风险已经受损而仍足额时，说明按组内原权重为何仍可承受，以及哪些新证据会改变金额。到下一轮时核这项经济问题是否仍有适用依据，已明确的延期保留原截止。

用观察截止前已经发布的依据，在 valuation.price_implication 说明按当前买价还需兑现什么，价格能容纳多大的不利变化。对宽基指数，可从当期指数价格与未来十二个月市盈率还原预期盈利，再用评估价格重算倍数。可查 [FactSet Earnings Insight](https://insight.factset.com/topic/earnings) 的有日期原报。成长基金用自己的指数盈利，或用发行人远期倍数与对应日期股价作等盈利、等构成的敏感性测算。历史均值只是情景参照，盈利收益率不能当作投资回报。股息产品用可持续分配及价格风险，黄金用同时点净价、持有成本及下行情景的分散作用。加密现货用自身需求与成本解释买价余量。

对会改变估值的事件，区分市场已经计入的路径和增量冲击。以政策为例，对时事件赔率和利率期货结算，用实际有效利率及生效前后天数换算会后隐含变动。该变动只进入一次贴现基准。利率持续更久和盈利低于共识分别估值。赔率反映政策预期，资产吸收程度用自身买价反推。下一次行情、迟报和结算只从各自可知时点起参与复评。

### 定投金额怎么比

复核定投风险时，先读原估值条件、观察截止和该期判断。公开来源把同一问题的下次检查移到以后时，原个人条件的成立时间和待核状态不变。实际核验后用 trading.review 的 next_review_at 约定下次复查。独立兑现窗口用 observation_end，不能拿复查时刻代替兑现截止。

公开观察逐条判断各自原价位、场所、区间和失效条件。收复较近关口不代表较早的高位也已收复。观察原窗口的结果与当前仍可见的风险分别记录。相同经济问题沿用原条件，有明确兑现期的短窗到期后核结果。需继续跟踪的持有期问题按其自身证据和复核时间承接。

个人月度判断核这组风险是否足以改变该期金额。monthly_rechecks 逐条关联本轮各自独立的公开复核。只有本期重新定价、相同风险仍可承受且原额不变时，才由实际采纳的成员决定逐项登记对应影响。公开结果和定投理由各自可回查。核对 member_reviews 中的 applied_public_reviews，遗漏项、独立期限和改判单独处理。未获新观察、仅复用旧决定、采用不同持有理由或不同金额时，不能据此推延旧条件。

历史定投的多次提醒可能来自同一期、同一公开原判断。个人 review_targets 中的 also_due 只列有资格一起核实的其他确切版本。先逐个核对原条件、最近结果及新增证据。只有同一后置事实确实能给出相同经济结论时，才把匹配的 also_due 引用随主项的 trading.review 一起提交。每个原判断各存一份结果，未提交的仍待核。PARTIAL 给共同的 next_review_at，后续只保留该次已核的同一复查安排。早前错过的检查无法补作准时检查。不同截止、证据不足、改判、提醒和按原期限的经济表现单独处理。评估定投金额与评价当时建议的实际效果分别进行。

当已识别的持有期重大风险足以改变政策日金额，而组内成分信号相反时，把每项的情景涨跌乘本组权重，比较同一时点投入的增量资金与保留这笔钱的净得失。以成长倍数收缩为例，先算分批中成长份额的损失，再反推宽基、黄金或股息份额需上涨多少才能抵消。历史均值所示估值折价不能直接当作下一窗口的涨幅。黄金两次定价时点不同造成的差值不能作为可成交溢价。按这笔资本的原用途写出 comparison_at_price.holding_period，把有依据的主情景和最强竞争情景放在同一持有期限，说明哪边更可能或买价给了多少余量。临界值可算时用一个区间；确实无法量化时才用可观察且足以改变整组排序的条件。

公开估值先裁决持有期的主导力量。把已经观察到的变化、传导、最强反例和现价补偿放在同一个投资问题下，登记哪个解释占优。假设目标价测得的盈亏用于比较方案对既定假设的敏感性，路径可信度来自实际发生的经济事实。按当前价格改变选择时，先指出哪种可兑现价值或风险承担发生变化。组合先分清已确认持仓、按政策日新增的各组资金、额外现货和两币合计留存，再比较它们在两条路径上的合计影响。写清主导的共同风险、承受或降低它的理由、独立收益来源，以及会使整套安排改判的证据。对同一风险敞口只计一次，资金按用途和原币核算。存量覆盖不全时，把结论限定在已核敞口和已知资金安排。复评时分别判断观察条件的事实结果与投资含义。新结果仍支持既有解释时登记佐证；新事实使原期限的价格判断、风险或配置取舍改变时，绑定原结论和需要替代它的新判断。

定投基准由政策的日期、预算、组内比例和用途确定。政策日前说明预期，当日明确建议，到期以后承接下一期或已声明期限的暂缓。既有同组正式月内暂缓可继续到原期限，复评金额仍从本组政策预算和当前市场证据推导。各组按自己的计划日和到期时间归期。周末和假期对各标的报价时效分别处理。跨月积累承担正常波动。偏离时判断基本面、流动性或风险分布的变化能否持续到投资期限，现价是否已充分反映。发生这类风险时，在政策日比较足额、减额与保留预算对同一笔资金和同一期限的净影响。量化只采用有来源的情景，实例中的价格、权重和市场现象不能充当普适阈值。

同组仍有 OPEN_RISK 或 IMPAIRED，即使选足额也给 case_basis、risk_acceptance、comparisons、runner_up_amount、price_basis 和 comparison_at_price。按真实权重选至少一档有理由的部分金额，比较零、部分、足额。comparison_at_price 含 holding_period、horizon、checkpoint（计划日之后的确定时刻）、switch_when、cases。少于两种有据情景、无法定额或无法确定期限时给具体 gap。第一次复核政策日与投资回报终点分设。偏离计划仍须正式的受损或资金、集中依据。重大风险的后续修订应沿原判断复评，即使同额也纠正已失效的理由。

comparisons 中选中档只填 amount，理由复用本轮 risk_acceptance.reason，未设风险接受时复用 result.reason。其余各档给 amount 和独立的 reason。需要展示净差额时，把有依据的基础和压力两条 case 分别标 report_as=BASE、STRESS。服务按本轮选中档减 runner_up_amount，扣除留存收益和费用差，从 selected_minus 生成报告金额。次选可以是零或任意有效档。理由写清价值、风险、未估成分和假设范围，避免手填或沿用上一轮金额。缺一条可比路径就不标这一对，说明缺口。

每个 case 给 assumption、按全组成分列的 returns_pct、cash_pct、cost_basis。已是全成本净回报给 net_returns=true，否则用 costs 按各档规范金额字符串和适用的 research 给结算币金额，各路径扣费一次。非同比例提议在 comparison_at_price.research_amounts 按全组列明实际金额（未投写 0），另给同额原比例档，research_reason 写明针对哪几项、风险代价和是否值得改规则。selected_minus 只比较有变化的成分相对留存的净差额。定投金额只从原比例选择，改配只作比较。每次复盘按新证据重算，避免把另一个配比的计算移植到正式安排。

定投资金与额外补仓分开试算。对直接以本组结算币买入的币安现货，可用 `trading.personal {monthly_comparison:{subject,amounts,evidence,research_amounts?}}`。amounts 给待比金额字符串数组，零和足额自动纳入，evidence 给本轮冻结后对应交易对的 trading.book_quote.source。正式成员引用相同原件，服务按采纳时仍有效的盘口和主账户费率重算，记入 comparison_at_price.current_spot。非同比例方案需要同额原配比对照，不能占用预算。

current_spot.paths 逐腿按可见卖盘、限价规则和数量步长核支出、净得份额和留存。主账户未用 BNB 抵费时从到手份额扣佣金。full_minus 固定用足额减各备选，同量部分抵消。covered_net 只算同期限有单位终值的差异，假设退出沿用同档费率，未动用的现金按面额保留。unvalued_proceeds_to_match 是其他有差额但缺估值的份额合计还须贡献多少净变现额才能打平，含正负号。只缺共同成分的盘口时可以比较差异部分，整组支出仍待核。当前卖盘试算不可替代计划日重核、原定投检查点收益或跨币种执行依据。

预览和正式采纳均由服务按同批数据生成 current_spot.summary。足额减备选的基础与压力净差、未估部分需要补足的净回款差都从 full_minus 取。comparison_at_price.gap 限定为证据缺失的具体原因、影响和改判依据，不另填一组成对金额。沿用旧判断时只保留仍成立的证据说明，按本轮盘口复算。对用户只在影响决策时交代相关差额，和按全组假设计算的 report_as 分开。

定投基准确定后，用同一组经济路径比较额外现货与等待的增量收益和共同风险。现货折价可以改善，同时下行保护的剩余价值可以下降。零追加是有效的经济选择。组合与对冲统一按每种底层资产的总敞口比较。币安主账户现货账本上以 BTC 计量的理财（LDBTC）与原生 BTC 按面额合并，同笔资产只计一次。普通活期以申购币种记账，有独立兑换率的份额按实际兑换率折算；产品形态仅在影响换算、赎回可用性或成本时说明。产品行缺 USDT 报价时仍有底层数量，可用同轮对应现货报价说明估值。BTCUSDT 对冲建议使用同轮读到的主账户合计敞口及独立市场证据。先判断这轮下行风险走到现价还剩多少、会持续到哪项驱动消退或哪个有依据的期限，再用同一现货敞口比较三种方向的剩余保护、反弹回吐和可核成本。把这段经济期限与下次取得新证据重算的时点分别交付。较远期限的证据不足时，保留已成立的短期方向，明确缺哪项观察会影响之后的选择。即使价格仍在下降，保护已不足以抵偿成本与回吐时可现价先减；卖压与敞口仍足以支持保护时可维持或加强。建议减弱时给现价、同合约回补价带或观察信号。实际期货数量未知时以每 BTC 表达。

专业实践分别提供了三个具体参照。挪威主权基金 2020 年在股票基准权重跌至 65.8% 后逐步恢复 70% 的配置，反弹减少了需要买入的量。[挪威央行复盘](https://www.nbim.no/en/news-and-insights/submissions-to-ministry/2021/management-of-the-government-pension-fund-global-in-the-light-of-the-coronavirus-pandemic/)

橡树资本 2008 年从独立储备资金分批买入困境债务，结合买价对坏情景的保护和继续等待的机会成本决定投入。Pershing Square 2020 年 3 月随利差扩大和股票估值下降，逐步退出剩余吸引力降低的信用对冲。分别用于判断独立机会与保护的边际价值，产品损益和规模按本系统的实际标的与政策计算。[Howard Marks 复盘](https://www.oaktreecapital.com/insights/memo/taking-the-temperature) · [Pershing Square 年报](https://assets.pershingsquareholdings.com/2020/04/06175615/Pershing-Square-Holdings-Ltd.-2019-Annual-Report.pdf)

## 最后表达与验收

同轮多次保护测算可以共用最终方向的一次实收。只补记同一市场、账户、持仓、保护动作和条件下，尚未分配且原文确已覆盖的普通自动提醒。保留各次测算和实际展示版本。跨轮、专门风险、另有期限、在途稿、未复核段落及继承的有限风险稿不自动核销。实收证明曾经展示，当下是否可用仍按报价、时限与最新证据另判。

日报首屏给出正式组合的当前选择和决定性理由。盘中先说明改变的风险、净补偿、适用条件或行动。公开作者把跨市场传导和分歧综合成该情景在现价的投资判断，逐组依据在 cross_market 回查。各组引用采纳的决定和原币金额。对冲单列实际现货敞口、加强或减弱保护的得失以及改判依据，主账户数量未知时使用有依据的条件判断。完整比较留在个人决定；语义复核逐项核对正文与其引用的确切处理及依据。

现行 `trading.personal` 返回已采纳的组合及其成员，`trading.report` 引用确切市场、组合和所用成员版本。旧版 `decision_results`、`priorities` 和 `allocation_choice.exposure_decisions` 用于原结果查证。正文先交付独立市场判断，再表达组合选择、适用条件和改判依据。事实变化先重评依赖它的个人决定。

月度方案适用时，正文直接交付各组本轮投入、暂缓或本月跳过，写清计划日与基准金额；发生偏离时说明所选金额为何值得、等待代价及改判条件。保留原预算。完整月度方案说明留存，再接现行整组低点补仓与存量纪律。整组补仓使用已核可调配稳定币与定投日期，按有效政策确定新增资金、组别与比例。全账户持仓衡量风险。原保护性空单的常规正文采用独立对冲建议的本轮动作、决定性取舍和有据的改判条件。各组分别说明其动作在各条路径的影响，实际仓位按可确认的范围表述。若理由来自本轮匹配的个人适用性复核，引用该复核的确切结果。审阅以实际正文和对应的上游选择为准。

报告以本轮真实评估时间起首，用简短加粗的完整结论领起自然段。每份都保留完整模块及其阅读顺序，依次覆盖核心结论与定价、未来 1–3 个月前瞻、机会与风险收益、配置持仓纪律、交叉验证与分歧、风险与失效应对。只替换本轮实质变更的内容，依据、期限及分歧须说明对相应判断的影响。模块内的段数按内容需要决定。

报告读取真实排序的范围、准则与限制，不从“不新增”推导存量减仓，不从未决推导续持，不把条件方案变成无条件建议。正常消费者保留六点内容基线与实际完成结果，缺少判断退回其研究或个人决策责任；不能在正文补做决定。

正文只讲综合判断、实际取舍和改变条件，保留这些结论所需的决定性理由。报告审阅核对正文原句与完成摘要及其依据。事件和单项仓位更新沿用仍有效的判断，具体未决仅说明对当前安排的影响。

既有云端推送及关键事件可触发对当前决策的复盘；不另建报告持续追踪、评分或监控调度。

验收从真实输入经过公开决策、冻结、个人决定、报告消费核实。必须区分：新证据推翻旧判断；主线成立但价格透支；资产相对机会；配置过期/冲突/部分更新；事件有或无决策影响；配置和纪律的一致性。语义审阅检查确切最终结果的依据和反例，不以字段、测试数、旧作者批准或漂亮排版代签。候选预览、正式采用、安装和投递分别记录，预览不要求先正式采用。

用真实失败案例及有界反例检查。固定政策和市场证据后，用户是否执行应得到相同经济结论。在固定政策下改变趋势、持有成本、买价或剩余保护，检验受影响成员的建议能否改变。短期反弹的含义按周期证据判定，已核风险预算超限可独立减险。未知只限制依赖它的判断，旧报告只供历史复核。程序核身份、引用、候选、路径、依赖及排序一致性，模型独立复核准则适用性和经济排序。

## 候选核验

正式采纳前核验实际候选中的事实、证据、比较依据与实质审阅。只读预览沿其真实输入和输出核对，采纳及送达以对应正式结果为据。历史预览按原固定发布及保存记录核对。

成稿由同一结果消费和正文校验执行；添加 `--spec <exact-body-spec> --prepared-context <original-preview-context>` 返回实际预览及正文哈希。调用前后重新核候选、基线、事实、证据与方法；有误先退回所属阶段。预览不能登记成正式报告，更不是策略采用或投递。原平台拒绝的持久 strategy commit 不在此入口执行。

普通后续观察保持原cycle_case字节、形成时点与窗口，只在适用性中核新增证据；若需要改变周期论证，返回正常研究。较新证据包承接原case须回查原PUBLIC不可变源索引及原件内容哈希，不能只把截止比较改成小于等于。索引由正常独立研究保存时生成，只指向原件，不持有观点、当前状态、评分或新的调度。新PUBLIC论证仍须绑定本次完整冻结证据截止。

冻结case引用用原PUBLIC原件中绑定的`cycle_case_evidence_id`对应证据包解析。该包由正常研究注册保存并核截止与原知识时点一致；后续小时的新包仅解析当前市场与适用性。即使新包不含旧源，也不能重绑旧引用、续写期限或跳过原引用核验。

## 整组低点补仓的投资判断

按 `cash.pending_buys` 说明已从现货可用剔除的锁定额、未成交部分和压力代价。只给实际持有的头寸配保护。挂单不归为已买入，不凭价格或金额相近认领旧建议。对已核的独立限价买单，在 `order_paths` 按同一资产的最低买入限价与压力终值中较低者测算存量、剩余挂单和新批次。压力情景保留估计买费，不抵预期盈利，不改基准折价与原配比。首批、下一批、局部对照和跨组汇总均只算一次已有敞口。同一笔已反映的冻结只扣一次。数量、币种、时间或费用对不上时说明影响，保留有依据的条件试算。

先核对 topup_comparison 返回的 spot_fees。使用当前主账户现货费率时，在 fees.legs 的各资产下给 {currency,basis}，currency 用交易对结算币，basis 用 MAIN。预览、采纳及 basket_comparison 中的实际资金路径和费用须一致。核对时点、币对、支付条件与其他税费。促销、账户折扣或交易路径有变化时，先重核相关项。现货不能替代证券、合约或已成交的实际扣费。

整组直接以原币支付的对照档，若各腿都有对应币安现货深度、交易步长及[最近一次等级更新](https://www.binance.com/en/support/faq/detail/473a8456403c438e902d7b3048e49eb6)后的个人费率，页面明确无 BNB 可抵扣，且未另选费用或下单路径，预览与采纳直接按各腿普通吃单费率测算。原估费另列为 cost_sensitivity。看结果中的 fee_basis 和 execution_gaps，已有依据的吃单费不再列为缺口。额外税费、换币或退出成本若会改变判断，单独比较，给出所需证据。拟买仍须明确实际费用与支付路径。费率跨过 UTC 08:00 等级更新时间时先重核，不把旧费档当作当前确认。

按[币安现货佣金口径](https://github.com/binance/binance-spot-api-docs/blob/master/faqs/commission_faq.md)测算从买入资产扣费的情形。fills.quantity 是下单总量，charges.received_fees 记录费率时点、预计扣除数量和净得数量。按成交名义金额计现金支出，按净得数量计增量敞口。fees_by_asset 及 cash_cost 在这里是费用的计价币折算值，不要再当现金扣一次。局部保留其他成分时核实际支出和余款。退出复用同额费仅为敏感性假设，真实到账和扣费以成交回执为准。

先用独立公开证据判断价格隐含什么，合理价值与受损价值在哪里，当前折价来自暂时抛压、信心、融资压力还是经营恶化。逐个成分按实际产品估值，再按政策权重决定整组。股票看盈利、现金流、资本需求与摊薄，股票代币另核权益和可成交成本，黄金与加密按各自供需、采用及货币机制分析。有依据的区间与敏感性可以支持决定，无法约束且会改变整组选择的缺项保留待核。AQR 在价格相对基本面进一步偏离后修订价值配置，Oakmark 根据估值误差、杠杆和企业质量调整目标价格与仓位。[AQR](https://www.aqr.com/Insights/Perspectives/Its-Time-for-a-Venial-Value-Timing-Sin) · [Oakmark](https://oakmark.com/news-insights/bill-nygren-market-commentary-4q22/)

以小仓位和时间积累为基线，常规定投负责长期配置。对额外资金，在同一检查点比较现在小额买、分批、等待更低价格和等待新证据。价值稳定且折价已覆盖合理误差时首选评估左侧小额参与，继续下跌时重估下一批。无需等待反转、需求、盈利与信用信号全部改善。压力损失大于基础收益这一对数值不能独立裁决等待。判断不利路径可信度、已有共同敞口、可承受损失及错失修复代价。普通波动优先改变规模。合理价值下修先重估，持有依据受损暂停并独立评估存量减持或退出。修复后补偿不足停止额外投入，复核存量。现价折价足以承担判断错误和进一步下跌时，可以先参与。证据改善后，即使价格上涨，也按新价格判断剩余补偿。等待比较包含直接修复而错过机会、一直没有合适买价、证据仍未兑现及价值继续下降。Oaktree 2008 年的实际买入持续发生在价格下行期间，并重视卖方压力消退后机会的消失。[Oaktree](https://www.oaktreecapital.com/docs/default-source/memos/calibrating.pdf)

经济兑现的期限、下一次能核事实的节点、资金可承受的等待期分别说明。原先应出现的改善没有出现时，核究竟影响修复速度、合理价值还是核心持有依据。数据未取得保留 UNKNOWN，已取得的反证按原条件复评。时间推迟后重新衡量延迟与融资风险，价值受损后用新估值重算。核心持有依据受损同时交已有存量纪律复评。原预测、原期限和后置证据沿原版本记录，下一轮跟进其实际问题。

当前 opportunity_basis=DISCOUNT_RECOVERY 的预览与采纳按以下接口承接。

- trading.personal 的 topup_comparison={} 返回共享资金、三组和 previous_groups。主账户已核可调配 USDC、USDT 按面额 1:1 合计，按日期优先覆盖后续两期定投及已建议待结算款。各组和并发投入共用同一分母，订单按原权重和真实结算币处理。
- 补仓预览、决定和写稿输入中，cash.eligible_as_of 标明可调配部分的核实时间，cash.balance_as_of 只标明全账户总览的时间。复核可补金额时按前者和同一快照的实际占用、预留计算，缺时点就保留缺项。仅核对时间更新、资金与判断未变时，不为此单独发报。
- 公开复核分两类。`review.holding_values_to_assess` 列缺失或过期的估值。`review.holding_risk_values_to_assess` 单列已有基准、压力情景但尚未估出风险持续影响的产品。按原估值键和资产标识回查 `current_market` 中的持有依据、反证与关联条件。以同一检查点复核，先按原股权益和汇率换算代币，再比较风险持续时对盈利、现金流或供需的影响。风险持续的估值与压力损失分别论证。证据不支持时指出真实缺项和下一次观察条件。不得把未定价当成零损失或永久受损。
- 公开 holding_estimate 可给 ranges={base:{low,high},adverse:{low,high},delayed?:{low,high}}。给有独立经济依据的 base 与 base_basis，允许在区间内，保守端亏损并不阻断整组首批。可给 risk_value 区间。只有区间不补中心值，按已核下界判能否支持，跨过成本且无法区分优劣则待核。延迟估值给 delay_basis。股票代币的 share_terms 可用同样的 ranges，按已有权益与汇率换算完整区间。checkpoint 可标明统一估值检查点，holding_case.horizon 继续解释各成分自身的经济兑现期限。检查点价值说明尚未兑现的价值和假设，区间上下界完整留在记录，避免把下界当作精确预测。沿用点估值时按原期限比较。 估值有适用期限时给 valid_until。剩余风险价值有独立依据时给 risk_value、risk_basis，取值在 adverse 与 base 间。缺值时保留 risk_value_gaps，不能把压力直接当最可能结果。研究理想价给 ideal_price、ideal_basis、valid_until，用户硬限价来自当前正式政策，历史 discount_ceiling 继续单独约束。按最不利成交价核硬限。无单独终值但能独立约束区间时，在 holding_value_gap 之外给 holding_bounds={asset,currency,horizon_days,low,high,premise,valid_until}，按统一检查点估值时以 checkpoint 代替 horizon_days，引真实经济观察。
- 每组在 topup.groups 给 decision、reason，并给 recovery={stance,basis,now,wait_price,wait_evidence,condition_ids,review_ref?}。basis={source,quote} 引本组冻结估值，condition_ids 引本次个人决定中按原公开问题登记的本组条件。估值条件须覆盖本组底层资产。服务直接用这些 criterion 生成 reconsider_when，无需另写。now、wait_price、wait_evidence 分别解释本组追加时当前参与、等更低价格和等新证据的实际取舍，写清等待能消除的疑点和可能错失的收益。定投改额的 switch_when 只管相应计划日的定投。同一事实影响两者时，分别说明对当期定投和额外一批的影响。BUY 的 stance 为 VALUE 或 CONFIRMATION，WAIT 为 WAIT_PRICE、WAIT_EVIDENCE、PAUSED 或 REVALUE，待核为 UNRESOLVED。UNRESOLVED 给 gap，basis 可随已取得的依据提供。资金可用且估值不完整仍选 WAIT 时，给本组冻结依据 exclusion_basis 及 recovery.gap_effect。仅当各档同期限独立估值区间的上界也不能支持参与，才可以凭有缺口的估值主动等待。missing_break_even_pct 只用于敏感性分析。IMPAIRED 时暂停受影响组并在 spot_discipline 重评相应存量，不能以 REVALUE 隐去缺项。单一成分的风险须落实到组合贡献。做不到就给受影响组 UNRESOLVED，已知部分继续比较。
- 按本组结算币 USDC 或 USDT 直接买入币安现货时，预览和采纳均可在 `books[资产]` 传本轮冻结市场后对应交易对的 `trading.book_quote.source`。服务从原回执核对卖盘、时间和下单规则。换汇或使用其他报价时保留完整的原报价与费用依据。先看系统算出的最低可投额、相邻金额和限制，再决定是否补测其他档位。
- 美股与黄金组在绑定本轮账户后，于美股常规盘逐项取 `trading.book_quote {symbol:"QQQ",currency:"USD"}`，替换为原组各代码。`books[资产]` 传 `{asset,currency:"USD",source,quote,price,rules?}`，沿用完整回执的 source、quote 与原报文 data.ap。时段以 Nasdaq 为先，仅在超时时用同一标的当日盘表和最新盘内成交交叉核实。卖价与股数只取币安原始盘口。
- 先核 `receipt.equity_info`。本轮已核美元规则随盘口自动采用。明确未上市或限制交易时停止对应买入比较。接口缺项才用 `trading.evidence` 留存币安[股票交易参数](https://www.binance.com/en/trade-parameters?biz=stocks)原表，传 `rules:{source,header,quote}`，保留原表头和对应代码完整一行、分隔符及所有单位。USDC 限额按本轮汇率换算只作比较。`USD_ORDER_RULES` 仍待核，不得当作美元下单依据。
- 逐单费用取币安[股票费率表](https://www.binance.com/en/fee/stocks)和[普通用户公告](https://www.binance.com/en/support/announcement/detail/6c580eb861774e5aaf99d1736c8f582e)的英文原件，分别用 `trading.evidence` 留存。保留生效日期、所有档位、逐单取高、进位和换汇条款。预览与采纳用同一 `fees`，`stock_notice` 传公告的 BLOB 引用，`legs[资产]` 传 `{currency:"USD",source,quote,rate_pct,minimum}`，引用费率表及原文，按已核普通用户档测算，不假定个人折扣。休市或缺报价、规则、换汇、费用依据时，对应项只作估值或条件比较。
- 数量预览用 sizes、books 和费用来源。按本组风险选择有意义的候选比例，查看 outcomes、return_ranges_pct、追加本金及共同下行。报告只选改变决定的数字。波动、相关性和压力情景供判断风险承受能力，金额由配置作者解释。有可用资金的 WAIT_PRICE、WAIT_EVIDENCE 至少测一档小额。给 sizes 的 BUY、WAIT 同时给 recovery.alternative_pct、tradeoff、staged。前者选已测不同档位或相对买入的留存 0，后两项写明为何优于该金额及分批节奏与错失代价。report_tradeoff=true 仅用于取舍影响正文时，tradeoff 接在“与…相比，”之后。无资金或独立受损暂停时，允许说明实际约束。 BUY 比较可成交档位和现金，只有一档时标明相邻档限制。对拟买和有依据的条件金额，核对 capacity 中原敞口、追加、共同下行损失、当期支付币种与未来两期预留后的余力。选择能在进一步下跌后仍保留合理下一批的金额。默认试算再来同一档，采用另一可负担档位用 recovery.next_pct 和 next_size_reason 解释。试算不预先分配下一批。组合汇总后按结算币核实际占用并列下一批可能的换币需要。新价格跨过含费折价或经济证据改变就重算。首笔与后续金额都由风险和价格决定，不预设比例、天数或单次亏损限额。
- 先让系统按 books、fees、原权重、最小名义金额与步长求 trade_band、最低可投档、相邻档和深度或资金边界，结合已有敞口和共跌风险另测有意义的 sizes。沿用固定比例、是否已亏损和是否反转都不能替代估值。报价与费用齐备时先不填 sizes 看自动候选，再选 pct。verified base 只计已核资金。缺额可能改判时另试 funding_basis=CONDITIONAL，条件金额只用于复核，禁止用条件资金提交 BUY。只有一档可行就量化下一档受限原因。
- 每组预览顶层给 loss_capacity={lower_usd,upper_usd?,basis}，采纳时放 recovery 内。用现有仓位、已承诺风险、共同下跌、用款日期和能继续积累的余力解释可承受的合计压力损失及依据。按证据支持的下限采纳，区间上部仅作条件试算。风险金额不占现金。无法支持上限时保留条件金额或关键缺口，禁止为通过校验倒推阈值。BUY 的 recovery 还给 minimum_edge_pct、discount_basis，按整组净得数量、价差、汇率、买入费和退出费估算 net_after_exit，论证多少折价可补偿剩余风险。若有更大一档，给 scale_up_reason。若高于个别 ideal_price，给 basket_tradeoff，比较多付金额与暂留该腿后的风险，已计入的成本不重扣。硬限取正式政策和沿用的有效约束，VALUE、CONFIRMATION 都守。多组竞争用 topup_comparison.groups 按组给同一预览字段、pct、minimum_edge_pct、loss_capacity、可选 next_pct，再比较 joint_preview_only 的缩小、延后、仅一组和留存，按 retention_reason 采纳一套可行金额。
- BUY 给 opportunity_id、唯一 tranche_id、reserve_until、pct、size_reason、覆盖该比例的 sizes 和 basket_comparison。reserve_until 独立于报价、报告及观察期。只核销唯一归属的已确认净付款，余额已剔除冻结部分不再扣。到期核订单、成交、在途、冻结和余额后释放确实未用的部分。期限不明的旧批次保留。每腿绑定当轮可成交卖盘及冻结估值，fees 绑定主账户费率或适用公开费率。VALUE 支持本轮首次形成的独立判断。CONFIRMATION 给原 watch 和其登记后的 observation，已有 MARKET_CONDITION 沿原 origin、condition_id 和 review_ref 核后置事实。新批次须有前次之后的新报价。原逻辑不变时保留机会编号，含费折价扩大后可沿同一原文。价值变化给新 increment_basis={source,quote}，下修先给 revaluation。重复批次沿原占用核算，已确认扣款和部分结算沿真实回执核销。金额跟随当前现金、已有敞口、共同下行与成本。
- 预览 topup_comparison 和采纳时的同组字段一致。attribution 按本档已预留成本和成交步长拆分本金。outcomes 仅扣入场费用。局部对照 exit_assumption=REPEAT_ENTRY，after_same_exit_fee 假设退出再次承担各腿同额交易费，未另计未来换汇。整组 net_after_exit 按各情景实际估计的卖出额套用费率与最低费用。missing_break_even_pct 给缺估值部分合计需要的持有收益率，使整组在相应情景扣入场成本后与面额留存打平。它是检验边界，不作收益预测或理财门槛。MARK、MIXED 保留为参考。execution_gaps 按成分列出缺盘口、数量与步长限制、时段或费用证明。若估值明确支持参与，执行或存量敞口不足以核实，给 UNRESOLVED、gap 和有冻结 basis 的 recovery.conditional_pct，用 size_reason 解释已测档位、共同损失与下一笔余力。该档只表达待复核的参与倾向，正式金额仍待核，不占款。缺交易深度或缺成本的备选不能算作可成交。
- 费用和估值不全时分开核两件事。missing_break_even_after_same_exit_fee_pct 给整组相对全部留存的缺值部分临界回报，missing_vs_retention_pct 只比较缺值部分与保留这部分现金。两者均假设退出再付同额交易费。后者只在无需换币时给出。不能以整组打平证明每一项都值得买。
- 证据足够时给 paths 数组，每项 {pct,first_pct,scenario,wait_price,wait_evidence,basis}。前两项取已测的大、小两档，scenario 取共同终值情景。两种等待各给 {move_pct,cost,second_cost}，分别为相对同一篮子当前买价的变动百分数、延后整笔及只加第二笔的入场费金额。未等到用 null，第二笔留现金。需要限制总数量时写 cap_original_quantity=true，按整篮子同比例收缩后续买量，不超过原整笔各成分数量，单列余款。按 exit_basis 区分扣除同费率退出和退出费用未知，return_ranges_after_exit_pct 已扣假设退出费。move_pct 可给全组同一个变动或各成分映射。证据变化时给 revised_values（变动的各成分在同一检查点的新单位终值）和 revision_basis。新终值同时重算整笔、首批和后买，分别检验只改价、只改证据、价格与价值同降。entry_paths 在同一检查点比较整笔、首笔、等待和分批，假设后续能按该价格与比例足量买到，闲置按面额留存。用 basis 说明反弹、续跌、未触发和假设依据。对原本可比较但缺后续价格或触发条件的情形给 recovery.path_gap，写明缺口和会影响首批的阈值。
- 用同一套报价预览并采纳各组测算。research_only.retain_unvalued 测算暂留缺值部分、其余维持原数量，估值完整时 leave_out 逐一留存成分。已能估值并不说明有折价。REFERENCE 仅按参考价和费表测算，SCENARIO 沿用原数量和费用假设，UNPRICED 保留缺口。no_later_fill 在两档共同期限、价格口径和成分一致时比较整笔、只买首笔和始终未等到入场的损益，闲置按面额计，REPEAT_ENTRY 假设退出交易费与入场相同，ENTRY_ONLY 仅含入场费。结合每组独立的折价、修复路径和敞口说明何时加下一笔。
- research_only.break_even 在各可比情景解出与留存面额打平的变动幅度。price_move_pct 只动买价，value_move_pct 只动期末价值，各按同一比例变动。只覆盖 assets 中的腿，cost_basis 为对应净本金和同口径费用，闲置余款相消。no_later_fill.incremental_break_even 比较两档同时重定价、后续均未成交时多投入一档的边际变化。保持原净投入、费用金额、汇率和持有期不变，正值表示需要上涨，负值表示需要下跌。实际改判须另核整组估值、风险、报价、步长和费用。
- 若部分成分缺风险持续时的终值，用 research_only.break_even.risk_gap 核本档与留存，用 no_later_fill.incremental_risk_gap 核扩大一档比停在小档多承担什么。仅限各自列明的资产和费用口径。无基础估值的部分仍留现。有独立风险终值的按该值计算，其他列为缺口。required_proceeds 是缺口合计打平所需的结算币金额，margin_at_base 是暂按这些成分基础终值的差额。price_move_pct 和 value_move_pct 分别仅变动这些成分的价格或终值。one_at_a_time 只变动其中一只，其余缺口暂按基础终值，required_terminal 按该只估值币种计。若其余已足以覆盖，最低需求列零。打平只用于判断哪项证据会影响定额，不能填回独立估值或作为买入信号。增量只比较本次同一盘口下扩大投入的差额，下一批须重新取价。
- 复评按 trading.personal 的 performance.reliability 分方法、组别、首批／追加或实仓状态统计实际送达样本。用原预算及原期限核实扣费首选减备选，更大或更小的备选补 alternative_exit_cost。later 只对原条件提供 trigger_review，未到条件保留现金，事后挑选的报价仅为假设。检查到期、可比、不完整和排除原因。临近两版盘口的 previous_budgets、代理成交价和假设成本不能证明实际净收益。正式、条件和局部研究分列。
- 局部对照按实收版本查看 subset_review。comparison_budget 是原整组比较档，amount 是子集试算支出，cash_held 是余款。positive_subset 与同档 all_valued 算一次。separate_reviews 将 partial_comparison、明确讨论改配的 research_budget 和条件金额 condition_amount 分列，均不增加正式占款或独立样本。到期按原时段、标的和档位看 sensitivity，gross_before_costs 为扣费前变化，minus_cash_same_exit_fee 只说明按买入交易费同额卖出、相对保留同笔现金的假设差额。成本缺失不推净额，代理价格与实际成交分开。
- 直接买入的最小候选在 research_only.previous_budgets 重算前次原预算，列出不可比原因。同额保留 observed_wait。只比同政策、同组、同预算的主账户直购。whole 用原配比，previously_valued 只保留此前能估的部分，不重分现金。replacement.change 比按本次卖盘取得前次净量的支出差，另核步长带来的 extra_quantity 及限价所需 limit_cash。over_weight_budget 列出超过各成分原预算的部分，即使合计更低，也不代表原配比能买回原数量。earlier、first_only、staged、later 分别假设前次整笔、前次小档、前次小档加本次剩余预算、本次整笔。按本次买盘逐档试卖，退出假设本轮吃单费率。cash_change 相对原额留存，marked_change 另加未卖零头的买一标价。对照 previous_gaps 与 current_gaps，看等待估值的条件是否真的满足。等到报价与证据转好分别判断。缺盘口或费用时保留缺口。这里不判定买点、实际成交、个人收益或长期效果。
- 部分标的独立估值已到有依据的折价、其余缺值时，必须给 research={discounted_assets,pct,basis,tradeoff,rule_review}。pct 取已测额度，保留被选标的原数量，列出各腿本金、总支出、留存、费用或缺口、基础和压力代价，以及集中度或错失风险。rule_review 选 KEEP、RECONSIDER 或 UNRESOLVED，tradeoff 说明原因。缺单独费率列毛额及成本临界值，避免宣称净收益或明确建议改配。另比重分配可给 new_weights（同组成分，合计 100），重新核费用、盘口和下行。research_only 不进入正式金额、已建议批次、存量或资金占用。正式改变配比、拆组、保护工具和预算须另行确认。
- 若整组因缺值待核，部分成分有正的基础情景但折价依据仍不足，成稿可沿用最小实测档的 retain_unvalued 对照。若同一档已估成分扣费后有正有负，另看 positive_subset。它按原数量只保留基准净差为正的成分，其他部分留现，核支出、保留额、买入费、压力与新增集中度。只作买卖费同额假设的研究，不表示折价充足。按独立依据另判是否值得改配。partial_comparison_pct 只定位原数量和对应费用，供复盘核已估部分和未计部分的代价。费用未定时保留整组费用预留的假设，收益列毛额。该对照不表示折价成立，不替代有折价依据时的改配研究，不列为补仓建议或资金占用。已有明确局部研究或条件金额时沿用原判断。
- 局部候选有可分摊的直接交易费用时，核 retain_unvalued 或 discounted 的 stress_test。first 与 same_size_twice 均仅计一次现有持仓，新增按同价同量分别一笔或两笔，估算退出费。covered_change_usd 仅含可估范围，存量按市价变动不扣平仓费，existing_gaps 必须保留。after_reserves 为扣两期预留和已占用后共同余力，settlement_room 为已核结算币扣当前占用后的余量。两者不能相加。不同期限、未核汇率或需重新换币的缺口单列。
- research_only.unvalued_stress 仅对缺终值部分的实际敞口做敏感性测算，保留整组压力缺口。对照原比例直购，已估部分沿用压力情景，汇率固定，扣费后净量计入敞口。whole_if_marks_unchanged_usd 假设缺值成分维持各自标价，计入整组存量和一笔或同额两笔的变动。每同跌一个百分点再加 whole_per_pct_drop_usd。只买可估部分时，按 stress_test 的变动另加缺值存量的 existing_per_pct_drop_usd。每项核持仓和标价时点，不能把条件损失当作独立估值或可承受上限。
- topup_comparison={} 的 resolved_tests 列上次等待已得到支持、反证或改判的复评。按原问题、原期限在 recovery.reassessment 说明重新定价结果。仍选等待须给新的冻结 basis 及 remaining_risk，说明即使小额也不合算的独立依据。新问题登记在本次条件，承接原问题用 predecessor。不能只滚动核验日期或换一个理由。
- 重要改判用 trading.review 复评原条件，judgement_change.source 可指向原个人 basket/<组ID> 或公开 valuation/<名称>，after 写改变后的经济判断。本组 recovery.review_ref 引该次真实复评。即使金额为零，转为价值受损或暂停的原因也进入反馈。每个机会持续保留原问题，阶段性加仓有各自批次。
- 组合汇总各组后再核全部资金占用、结算币、成长等共同风险与各定投日余额。报告先给本轮补仓总额，再给各组金额、决定性理由和改判条件。跨轮沿最近实收更新，兑现事实、判断变化与实际操作各依原证据。

早前政策的决定继续依其原绑定读取。当前补仓的机会与定额依上述折价和修复判断，账户理财收益沿账本核算。市场实际利率通过资产估值及融资条件影响风险回报。

## 保护、减持与事后收益

按 pending_short 核委托尚未成交的余量、已触发子单、仅减仓和全平。互斥关系只按可核关联处理，成交归属不清就限制规模。已有空单加可能新增量后的缺口为 additional_ceiling_btc，已挂回补后的可平上限为 coverable_btc。普通与条件挂单都不算实仓。实核空仓只比较继续空仓和新开。持仓要分清保留、增加、首次减保和退出。REDUCE 有实仓、已核 BTC 敞口及当轮盘口时，在 protection 给 partial_cover_btc，说明首次规模依据及余仓改判条件。该比较受卖一深度与可平量限制。opening_limit 只作名义上界，保证金模式、杠杆、联合抵押状态、深度、费率或资金费未明时逐项限制，现货科技组及定投计划不换算为 BTC。

每轮先从原生 `trading.personal_ready` 查本轮主账户实核。宿主按需自动刷新合约，仍缺失时在绑定前[核对网页并更新 Docker](binance-web.md)。按 `account_view.futures_refresh` 区分实际仓位、已核时点、来源、委托和成交截止。网页和本机已验收的只读接口都能证明各自时点的主账户仓位。历史委托的 NEW、挂单数、已撤委托或其他产品的仓位均不能代替 BTCUSDT 空单。直接核到空单时按该时点的数量、开仓均价与实际受保护敞口比较。存在未结普通或条件委托时，按 `readonly_api` 里各自的 `pending` 方向、剩余量、触发价及是否仅减仓逐笔考虑成交后的保护，避免重复调整。全平指令按可平余量判断，不累计互斥委托。实仓未核时说明实际原因、恢复条件和两种仓位下的首选。

按同一风险窗口看承受回撤、减少现货和保护后的组合净效果。保护用于重大损失风险，依据持续性、剩余敞口及保护净值裁决，风险消退或成本超过剩余价值时减弱或退出。空仓比较维持零与新开，有仓比较加强、保留、减弱和退出，仓位未知给每 BTC 条件方向并说明核实范围。核实时间只证明当次状态。

主账户 BTCUSDT 合约以本轮完整或连续的直接证据为准。status=LAST_VERIFIED 时以 last_verified_position 标明上次实核时点、方向、数量与可用均价，先给仓位未变时的判断。只有此后变化待核。prior_readonly_api 单列上次只读核对的时点、挂单计数、合约历史窗口。orders_through、trades_through、history_through 只描述网页全产品范围。observed_fees 分买卖方向列出历史样本数和成交额加权基点，仅作成本敏感性参考，不外推当前费档或另一方向。

本轮 futures_refresh.readonly_api.commission_quote 按时点列 BTCUSDT 个人合约挂单及吃单费率，单位为基点。估算开仓和回补时按各腿名义额、执行方式分别算，保留滑点与折抵假设。已持有的保护不再扣过去的开仓费。费率缺项不影响独立核实的仓位。到期复评中，原判断已核空仓且缺完整交易成本时，taker_fee_sensitivity 按原吃单费率不变计算双边手续费。资金费可核时另给滑点前每 BTC 差额，非负时给双边相同滑点的单边盈亏平衡基点。不能用此估算填实付费用或改成净收益已核。

同轮的 futures_refresh.readonly_api.usdt_balance 是 U 本位 USDT 行，wallet_balance 为钱包余额，available_balance 为该行可用余额。两者可不同。以 as_of 标记读数，updated_at 仅在有最后变动时间时列出。multi_asset_eligible 只表示联合保证金下该币是否具备抵押资格。不要推定账户模式，不累加各币可用余额，也不把它加入现货资金。先按已核 BTC 敞口、已有保护和挂单判断余量，分别核新增或留保的反弹损失、成本与可用余额。未核保证金模式、杠杆、所需初始和维持保证金或规模滑点时，给出条件和每 BTC 效果，不能用余额倒推可开张数、可承受的最大亏损或强平价。余额缺失只限制相关定额。

LAST_VERIFIED 和 UNKNOWN 均在 result.conditional_actions.ABSENT 和 PRESENT 各填 {decision,reason}。前者限 KEEP 或 INCREASE，后者按四方向选一并与 result.decision 一致，direction_comparison 给四项。空仓有据才只给两项。按当时实际现货论证覆盖和代价，未核实数量不推断名义规模或用户成交。上涨透支且重大损失风险扩大时即比较保护，跌后重新计算剩余跌幅与回吐。现货低价增持和减弱保护可以同时成立。

服务按已核记录生成时点、持仓与委托状态、条件前提、动作和期限，按同一份测算显示情景差异。`conditional_actions` 中每条 `reason` 直接说明该分支的关键取舍，不再重复已生成的账户事实、动作或同组数字。

保护空单在 `result.conditions` 给 `id`、`review_of` 和 `review_at`。引用原公开条件时另给 `market_condition`。省略 `criterion`，服务从该公开条件或本次 `unit_assessment.reassess_when` 生成保护复评条件。额外补仓的条件仍按该组单独填写。

公开冻结后取 trading.book_quote 的 symbol=BTCUSDT-PERP。unit_assessment.basis、current_price 保留冻结合约研究价，decision_quote 传本轮返回的 source。按买一比较新开、卖一比较现有空单继续相对现在回补。scenarios 每项用 exit_price、fees_slippage、funding 和有符号的 hold_cost_difference（未来回补成本减现在回补成本），未知为 null。拿不到盘口时用 quote_gap 替代 decision_quote，给条件方向、不报 NOW。会反转理由的价格填 switch_prices。发出前服务重核最新盘口，跨过价带、判断界线、盈亏符号或已过期时，按本轮原市场重新报价、重评及替换尚未送出的版本。已发或 UNKNOWN 沿原投递核实。

核收全文后，原报告的 hedge_readback 只核当时仍适用的主账户保护决定。IN_RANGE 仅表示所取盘口未触发原条件，不能证明期间一直未越界。REASSESS 记录触及的情景、价位或成本敏感性变化，EXPIRED 表示原时限已过，UNVERIFIED 表示缺可靠的核收后盘口。后三者沿原决定重评，核最新盘口、账户时点、风险及期限，说明原来的取舍是否仍成立。若当前决定的旧回执为 IN_RANGE，但按同一账户费率和该份回执中的盘口补算发生翻转，复评返回 taker_reassessment_required，先重评保护。原回执、原测算与复评各自保留。到期结果的 observed.entry_reached_scenario 单独标明起算成交已到达的情景价，成交记录不能替代当时可交易深度。

资金费尚不能定额时保留 funding=null。在有交易成本情景的一侧，服务按每 BTC 单列新开或续持的未计资金费差额，完整净额留空。送前按同一成本假设检查复测、续跌和反弹的差额是否变号。续跌与反弹只在同一费用口径下比较合计符号。若资金费的不确定性足以改变首选，说明翻转所需的有符号金额及复核时点。结算后核原期限内的真实资金费，不能用此前估算代填。

每项同窗情景用 sale_parity 比较减一单位现货与保留同量现货做保护。按仓位选新开 new_short 或续持相对现在回补 keep_vs_cover。卖出回款按面额留存。缺项时只将 terms 中列出的现货有符号变动、非负卖出成本或空单有符号资金费相加，低于 break_even_sum 时减持更有利。多项缺失时不能把合计门槛当单项费用或预测。已全量定价才列 sell_minus_hedged，正值表示减持更有利。送前取价只更新合约买卖价，其余情景和费用保持原假设。择优前另核可卖量与持有依据。

可行方向给 unit_assessment.protection={alternative,bear,reduce_spot,hedge,scale,release,recent_low?,until,gap?}。until 取保护的经济终点，与定时复核分开。alternative 为另一可行方向，后三种取舍写同一期限的风险和净效果，scale 说明保护范围及规模依据，release 说明减保或退出条件。scenarios 的同期限比较增加 role、spot_change、spot_sale_cost。CONTINUATION 跌破同合约 recent_low 且低于现价，REBOUND 回到现价以上，RETEST 仅重试前低。更远期情景不填 role。各值均为每 BTC 的 USDT，spot_change 是保留现货的有符号变动，spot_sale_cost 是立即卖出单位成本。资金费有符号，未知成本或现货变动给 null。合约毛额与净额分开，有依据才计算一单位现货配一单位空单的情景净值。缺同期限破位或反弹估计时用 gap 解释影响并给能改判的观察。续跌幅度参照同窗波动、订单深度或历史相似破位，轻微跌破不能代替重大损失估算。给定一条净盈利的延续路径和一条净亏损的反弹路径时，two_case_break_even_pct 表示只在这两个结果中保护净值持平所需的延续概率。实际概率及更深风险另核。

同轮主账户两类合约、普通与条件委托齐备，BTC 总量有独立数量和时点依据时，用 futures_refresh.btc_exposure 扣除已核 BTCUSDT 空单。总量保留 spot_as_of，钱包明细未对平时披露 wallets_reconciled=false，不能据此认定可卖量。有其他合约、待成交委托、读数冲突或缺证时查 gap，按已核范围保留每 BTC 比较。服务为 BTC 返回 protection.btc_sensitivity，新开或加保取未覆盖量与买一量的较小值，续持相对回补取已有量与卖一量的较小值。发送前按新盘口、新深度与原成本和现货假设重新计算。各情景分别核保留现货的涨跌、新增保护的差额、续持相对回补的差额。未知成本的方向不报净差，未结资金费单列。反弹代价占正可用额比例只衡量压力。以上仅为条件测算，不能用作下单量或保证金结论。

主账户合约费率已由本轮本机只读回执核实，但滑点或实际费用缺证时，缺少的 fees_slippage 或 hold_cost_difference 继续填 null。服务在 btc_sensitivity.taker_reference_per_btc 单列每 BTC 参考差额。open 按买一开空并按情景价回补，扣两次吃单费。hold 比较按情景价回补与现在按卖一回补，只计两次回补选择的费差。资金费只计已知情景值。报告写清未计的成本，不把参考差额当作已知净收益、建议数量或成交结果。发前与核收后用新盘口重算该参考差额。续跌、反弹、两项合计或复测差额变号时复评，复测单项变化仍不单独触发跨轮方向通知。

现货变动缺依据时保留 spot_change=null。已核有 BTC 现货且有决策盘口时，btc_sensitivity.scenarios 各情景的 basis_sensitivity 另列条件测算。基差取永续减现货。if_unchanged 用情景退出价减当前永续买一模拟基差不变的现货变动，按敞口计算现货及可比较的组合损益。固定合约情景，基差每增加 1 USDT/BTC，现货损益减少与已核 BTC 数量等值的 USDT，变化量见 pnl_change_per_basis_unit_usdt。这项变化在组合中只计一次。资金费、成本和深度的缺口沿用原限制。该假设不补写现货预测、卖出比价、下单量或实收结果。

个人阶段用 `trading.personal {performance:{from_at,to_at?,kind?,limit?,grouped?}}`，按实收区间核原件、重复、明确期限和到期缺口。到期按原 target、condition_id、evidence、explanation 和 benchmark_comparison 提交 `trading.review`。仅核收益时用 outcome=MEASURED，原经济条件保持独立。比较给 kind、clock、start_at、end_at、basis。DELIVERED 另给 report_id，按确切实收后首个可比价衡量。DECISION 按形成后算，只用于分析延迟。原研究价作参照。终点不得延长，未满期、未触发、缺成本、未送达和仅有复核时点的代理样本分列。重叠窗口、同一市场观察和同一计划日的多次复评不能当独立胜率。实收后若原触发价从未出现，保留未触发，仅作机会成本对照。均不推断个人成交。

汇总看 opportunity_counts。定投按同组、日历、计划日、币种、预算和检查点归并，补仓按组内已登记的机会、批次或同一组原始条件归并，保护按同一标的、期限类型和终点归并。grouped=true 时 limit 限制展示组数，每组 revisions 保留区间内各版原件引用、实收时刻、动作与期限。不能识别的单列 unidentified，不能相加当作独立机会。比较效果按原时点逐版核验，不挑结果最好的一版。逐项取样和登记仍用默认明细。

按原决定、主账户费率及原发送和回读盘口重核保护。quote_review 保留核价结论，taker_reversal_at 标明 DISPATCH 或 READBACK。原时钟未核实的继续列 UNVERIFIED。reliability 中 quote_review_counts 只统计已到期且去重、不重叠的窗口。proxy_metrics 保留所有符合取样条件的代理对照，in_range_proxy_metrics 单列其中核价仍在范围内的子集。before_slippage_per_btc 按每 BTC 两边吃单费和已核资金费比较新开与不开。缺真实滑点仍为测算，不能计入已核净收益。

- MONTHLY、TOPUP、SPOT 用 price_paths，按原资产列 {unit,entry,exit,distribution?,distribution_basis?}。entry 与 exit 各用 {source,quote,price}，引用本次 evidence 的原行情及标时，核实同一资产、权利、复权、汇率和成交方向。若分配另计要注明依据，避免重复。服务据此复算收益。MONTHLY 起点不早于政策日，另给 cash_pct 与各比较档的 costs、cost_basis，或有依据的 net_returns=true。原 checkpoint 缺失不事后补造。
- 定投和补仓若无法在原截止时刻取得可比报价，按以下方法在原期限内核价格代理。benchmark_comparison 的 start_at、end_at 分别用 performance 返回的 eligible_ms、due_ms 转成带时区的时刻，不移动截止、不把采集时间写成收市时间。保留 cash_pct、原各档的 costs 或补仓的 entry_cost 和 exit_cost，另用 cost_basis 写明费用、单位、分配、折算、空档资金及适用限制。不可宣称 net_returns、提交端点推测的回撤或用假设费用报真实净收益。以 MEASURED 单独提交，performance 单列 PRICE_PROXY，后续有更完整的同窗观察优先采用。缺原期限、权利不明足以翻转结论或无有效样本时按缺口处理。
  - 美股基金设 sampling=FUND_SESSION，price_paths 每只只给 {fund_history}，取 trading.public 中对应 fund_histories 的 source，均列入 evidence。需同一窗口的已完成常规交易时段，等原日线历史覆盖至截止后的下一个交易日。取窗口内首个完整交易日开盘及最后一个可确认完整交易日的收盘，用当日复权收盘与原收盘之比换算开盘，分配只计一次。美东 16 时用作常规收市的保守上界。遇早收或盘中截止应说明覆盖差异。后一个交易日仅核覆盖，不取其价格。此项为美元收益敏感度，不能证明可成交深度、汇兑净额或实际回报。
  - 加密和股票代币设 sampling=SPOT_TRADES。按原交易对从币安现货 /api/v3/aggTrades 取得首尾两段原件，参数仅 symbol、startTime、endTime、limit=1000，时间为毫秒。首段从 eligible_ms 开始，末段至 due_ms 结束。每段都在原窗口内且小于一小时。由窄到宽找首笔和末笔，末段截断须缩短，仍无成交保留缺口。将直接响应、原 URL 和时刻按 trading.evidence 保存。各成分给 {trades:{entry,exit},distribution,distribution_basis}，两个引用均列入 evidence。核单位和分配，原股价格不能代替代币。服务按实盘公开成交时间计首尾时差，披露足以影响结论的流动性问题。若比较后批次，later.price_paths 使用相同方法，从 later.at 起，沿用同一终点样本和原首批计价。
- TOPUP 给 basket、原 pct、cash_pct、entry_cost、exit_cost。按共同检查点复核等待错失或避免的损益。两档比较给 alternative_exit_cost，统一原预算和终点，差额保留现金。分批复核给 later={at,price_paths,entry_cost,exit_cost,cash_before_pct,trigger_review,first_pct?,first_cost?,first_price_paths?}，引用当时已确定的原条件复评和当时可取价格与成本，首批价格不同时单独取样。原比较有数量上限时给 cap_original_quantity=true 和余款的 cash_after_pct，不能用后见低点。未触发时不填 later，给 first_pct、first_exit_cost 核首批和未动用现金。条件未核实的路径仅作假设。reliability 只在同一方法和期限内比较，proxy_metrics 分开记录公开价格及缺成本的敏感性，不当作实际成交或胜率。
- 同一原请求或回复曾回读不全，或平台完成后仍未核实，performance 同时给 native_completed_at、last_unconfirmed_at 和 full_readback_at。即使平台随后更新完成时间，也以核实全文时刻为保守起点。保护建议的首次参与须早于 entry_until_ms，未另列时按 due_ms。核实全文前原决定已有更新版本时，replaced_before_readback_at 标明接替时点。NO_ACTIONABLE_WINDOW 保留原判断并核对时效问题，不按可交易机会计数，不把 DECISION 的价差补到实收窗口。
- HEDGE 用 `trading.book_quote {symbol:"BTCUSDT-PERP",comparison:{target,condition_id,clock,report_id?}}` 取原窗口的交易所公开聚合成交和资金费。传回全部 evidence 和原 benchmark_comparison，补有依据的 fees_slippage、hold_cost_difference 和 basis，缺费用填 null。新取样由服务按 samples.spot 算 spot_change。BTCUSDT 现货与永续分别从原起点取首笔、截至原终点取末笔。没有成交时由一秒扩大到十秒、六十秒，限原窗口内，两边首笔都须早于两边末笔。看 distance_ms 与 spot_minus_perp_ms 区分距边界和跨市场的时差。现货缺证、末段截断或没有共同时间保留 gap，继续核实永续。成交代理不代表个人成交价或可成交深度。
- 复评用 observed.spot_comparison 核现货变动、两端时差与永续减现货的基差变化。每 BTC 减持后留存现金按面额计，sell_minus_hold_before_sale_cost 是减持比续持多出的金额，sell_minus_hedged_before_sale_cost 是减持比现货加保护多出的金额。两者均须再扣现货卖出成本。正数表示能负担多少成本，负数表示卖出免费时仍落后。已核空仓时用新开保护，NEW_SHORT_BEFORE_SLIPPAGE 只计原费率与已核资金费。已核有仓且成本差齐备时，按现在回补为共同基准核续持，不能再扣开仓费。未知仓位不指定保护路径。实际可卖量、赎回限制、滑点、期间收益和将来买回的代价另核。
- 到期入账后回查同一实收区间。observed.start_at 至 exit_sample_at 为实收后首尾成交采样，end_at 保留原期限。gross_per_btc 加有符号的 funding 得 before_fees_slippage_per_btc，正数才有可抵扣的双边费用与滑点空间。资金费留缺时只用毛差。price_comparison 以同一终点核研究价、决策与送前盘口，新开用买一，续持相对回补用卖一。opposite_to_delivered 表示该项毛差与实收后毛差异号。它只解释时差，不能套用实收窗口的资金费或成本，不能据此改写实收成绩或倒推当时已知结论。
- 存量单查 `trading.personal {performance:{from_at,kind:"SPOT",limit?,grouped?}}`。只取实收中与原组合一致且未待复核的存量段。逐项用原标的独立估值的 checkpoint 或组合原判断时间加 horizon_days，实收不顺延期限。不能借用定投日、下一次条件复核时间、关联产品的估值或后取得的期限。未决、只有同类标的和缺本品期限均单列。分组按同资产、原价格来源、币种及期限，保留每一版的时点和决定。分组不能消除重叠时段。
- 独立复评时沿 `trading.review` 传明细原 target（组合）、condition_id、outcome=MEASURED 和 benchmark_comparison。后者用 kind=SPOT、原 asset、currency、clock、report_id、start_at、end_at、basis 和 price_paths。给每单位卖出成本 sale_cost、同窗留存收益率 cash_pct 和依据。缺项给 null 及 cost_gap，保留可算部分，不填零。普通价格路径的 unit 必须是原估值币种，原单位权益和分配另核。也可用同币种的 FUND_SESSION 或 SPOT_TRADES 全期限采样，按实际首末可比价列 PRICE_PROXY，不能借未报价时点假设成交。 手工价格记录起点晚于实收时列 PARTIAL_WINDOW，保留 start_delay_ms，不算全期效果。
- 每单位按原标的持有到期市值与分配，对照起点卖出、扣费后留存。selected_minus_alternative_per_unit 为所选相对备选的净差。avoided_loss_per_unit 和 missed_gain_per_unit 分别是减持可以避免的亏损与放弃的上涨。held_quantity 只是原账户观察，不能据此断定当时能够全额出售。旧成员引用 portfolio 的复评保留原范围和原期限。结合原组合的共同敞口及可核同期净值路径复查回撤，缺现金流调整或连续净值时不从端点推算最大回撤。各类扩展复评可给 portfolio_indices={方案名:[{at,index},…]}，同一时点序列含起止与中间点，index 为剔除出入金后的净值指数。服务计算采样点最大回撤百分数，注明采样频率及期间费用。

## 存量、历史损益与账户更正

历史浮盈亏为当前市值减剩余取得成本；未来情景变化为已核数量乘情景价与当前价之差，另计适用费用、汇率及保护效果。`forward_scenarios` 和 `existing_forward_adverse` 不依赖取得成本；成本未知不应令可靠数量和估值的未来风险变空。缺少数量、估值或相关情景时只限制对应敞口。QQQ、QQQM 分别记成本，采用同一指数冲击作为代理时保留说明；跨资产或期限不同的变化不直接相加。

`spot_discipline.assessments` 按实际正持仓逐项或共同敞口登记，每项含 `assets,decision,reason,countercase,alternative,tradeoff,reconsider_when,limitations`。`HOLD` 与 `REDUCE` 均解释原投资理由、最强反证、可行减持及适用保护的比较，说明减少的风险、放弃的上涨、费用与资金用途。已裁决项以 `source,quote` 绑定冻结估值；无法解决且会改变选择的项给 `UNRESOLVED` 和 `report_impact`，其他项继续判断。重要核算或持仓限制也用 `report_impact` 写在对应动作旁。总体决定和具体减持数量与各项评估一致；减持另以 `cases` 绑定实际数量和取舍。不以浮亏触发减持或补仓，也不要求先发生基本面恶化才能比较减持。

复用存量比较时，逐项核对 `reason,countercase,alternative,tradeoff,report_impact` 中的数量、风险金额和减持效果，均以本轮绑定账户及 `holding_scenarios` 的同一估值为依据。只更新 tradeoff 不足以完成复评。提交后回读正式 `spot_discipline.forward_scenarios`，再核这些文字及待发正文；写为“本轮”“当前”的金额必须属于该版计算。引用原实收数值作历史比较时明确原报告和时点。行情小变动未改变选择或重要限制时，可正常静默，保留原报告的原判断时间，不将旧金额重新声明为本轮结果。

存量、政策定投、额外追加分别决定，再汇总共同下行、现金预留和保护效果。数量、资金、成本覆盖或持仓论据实质改变即复评受影响项，即使最后仍为 HOLD 或 WAIT。动作未变但风险或限制变更时，反馈引用本轮已采用且此前未实收的理由或 `report_impact`，不能把相同动作句当作新内容；解除限制也需说明实际变化。沿原报告更正入口撤回错误资金下限、遗漏持仓或重要核算结论；更正须进入实际正文，不能被盘中摘要裁去。历史复核固定原市场、原报告事件截止，以后来补获的当时账户事实单列取得时间，不能引用后来行情证明当时应当买卖。已确认定投用途、组内比例和两稳定币 1:1 口径保持。

已确认仍有敞口但当前总数量待核的资产仍须纳入存量比较，不能因 quantity 为空而从 `spot_discipline` 消失。旧总量与更新现货/LD 组件矛盾时，撤回基于旧数的总风险金额；保留可核单位风险、其他可靠资产的未来风险以及有时点的历史成本。新完整余额与区间流水不能勾稽时，取得成本维持待核，不由新期末余额倒推出一个虚构期初来消除差额。
