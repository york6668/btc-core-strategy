# 交易决策主线

本文件说明周期论证、风险收益比较和个人取舍方法，职责与正式入口按[交易系统闭环](closed-loop.md)。下列历史字段名用于定位已存证据，提交使用本轮正式入口返回的要求。

## 先完成公开决策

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

五项原云端报告显式通过 GitHub 读固定分支和文件，记录当次策略版本及文件哈希。小时复盘沿用上游实收稿的版本，主线日报保留市场和个人决定各自依据。到事前期限比较原选择与可投资备选，再将真实结果带入原任务复评。

按生效政策的用途和适用期间确定每项决定及其后继。政策日复核当期预计投入，独立机会复核在原定投之外追加的净值与集中风险，原空单复核实际币安现货需要多少保护。月度计划日前，日内波动只在足以改变持有期风险时影响该期金额。风险已经受损而仍足额时，说明按组内原权重为何仍可承受，以及哪些新证据会改变金额。到下一轮时核这项经济问题是否仍有适用依据，已明确的延期保留原截止。

用观察截止前已经发布的依据，在 valuation.price_implication 说明按当前买价还需兑现什么，价格能容纳多大的不利变化。对宽基指数，可从当期指数价格与未来十二个月市盈率还原预期盈利，再用评估价格重算倍数。可查 [FactSet Earnings Insight](https://insight.factset.com/topic/earnings) 的有日期原报。成长基金用自己的指数盈利，或用发行人远期倍数与对应日期股价作等盈利、等构成的敏感性测算。历史均值只是情景参照，盈利收益率不能当作投资回报。股息产品用可持续分配及价格风险，黄金用同时点净价、持有成本及下行情景的分散作用。加密现货用自身需求与成本解释买价余量。

对会改变估值的事件，区分市场已经计入的路径和增量冲击。以政策为例，对时事件赔率和利率期货结算，用实际有效利率及生效前后天数换算会后隐含变动。该变动只进入一次贴现基准。利率持续更久和盈利低于共识分别估值。赔率反映政策预期，资产吸收程度用自身买价反推。下一次行情、迟报和结算只从各自可知时点起参与复评。

当已识别的持有期重大风险足以改变政策日金额，而组内成分信号相反时，把每项的情景涨跌乘本组权重，比较同一时点投入的增量资金与保留这笔钱的净得失。以成长倍数收缩为例，先算分批中成长份额的损失，再反推宽基、黄金或股息份额需上涨多少才能抵消。历史均值所示估值折价不能直接当作下一窗口的涨幅。黄金两次定价时点不同造成的差值不能作为可成交溢价。按这笔资本的原用途写出 comparison_at_price.holding_period，把有依据的主情景和最强竞争情景放在同一持有期限，说明哪边更可能或买价给了多少余量。临界值可算时用一个区间；确实无法量化时才用可观察且足以改变整组排序的条件。

公开估值先裁决持有期的主导力量。把已经观察到的变化、传导、最强反例和现价补偿放在同一个投资问题下，登记哪个解释占优。假设目标价测得的盈亏用于比较方案对既定假设的敏感性，路径可信度来自实际发生的经济事实。按当前价格改变选择时，先指出哪种可兑现价值或风险承担发生变化。组合先分清已确认持仓、按政策日新增的各组资金、额外现货和两币合计留存，再比较它们在两条路径上的合计影响。写清主导的共同风险、承受或降低它的理由、独立收益来源，以及会使整套安排改判的证据。对同一风险敞口只计一次，资金按用途和原币核算。存量覆盖不全时，把结论限定在已核敞口和已知资金安排。复评时分别判断观察条件的事实结果与投资含义。新结果仍支持既有解释时登记佐证；新事实使原期限的价格判断、风险或配置取舍改变时，绑定原结论和需要替代它的新判断。

定投基准由政策的日期、预算、组内比例和用途确定。政策日前说明预期，当日明确建议，到期以后承接下一期或已声明期限的暂缓。既有同组正式月内暂缓可继续到原期限，复评金额仍从本组政策预算和当前市场证据推导。各组按自己的计划日和到期时间归期。周末和假期对各标的报价时效分别处理。跨月积累承担正常波动。偏离时判断基本面、流动性或风险分布的变化能否持续到投资期限，现价是否已充分反映。发生这类风险时，在政策日比较足额、减额与保留预算对同一笔资金和同一期限的净影响。量化只采用有来源的情景，实例中的价格、权重和市场现象不能充当普适阈值。

定投基准确定后，用同一组经济路径比较额外现货与等待的增量收益和共同风险。现货折价可以改善，同时下行保护的剩余价值可以下降。零追加是有效的经济选择。组合与对冲统一按每种底层资产的总敞口比较。币安主账户现货账本上以 BTC 计量的理财（LDBTC）与原生 BTC 按面额合并，同笔资产只计一次。普通活期以申购币种记账，有独立兑换率的份额按实际兑换率折算；产品形态仅在影响换算、赎回可用性或成本时说明。产品行缺 USDT 报价时仍有底层数量，可用同轮对应现货报价说明估值。BTCUSDT 对冲建议使用同轮读到的主账户合计敞口及独立市场证据。先判断这轮下行风险走到现价还剩多少、会持续到哪项驱动消退或哪个有依据的期限，再用同一现货敞口比较三种方向的剩余保护、反弹回吐和可核成本。把这段经济期限与下次取得新证据重算的时点分别交付。较远期限的证据不足时，保留已成立的短期方向，明确缺哪项观察会影响之后的选择。即使价格仍在下降，保护已不足以抵偿成本与回吐时可现价先减；卖压与敞口仍足以支持保护时可维持或加强。建议减弱时给现价、同合约回补价带或观察信号。实际期货数量未知时以每 BTC 表达。

专业实践分别提供了三个具体参照。挪威主权基金 2020 年在股票基准权重跌至 65.8% 后逐步恢复 70% 的配置，反弹减少了需要买入的量。[挪威央行复盘](https://www.nbim.no/en/news-and-insights/submissions-to-ministry/2021/management-of-the-government-pension-fund-global-in-the-light-of-the-coronavirus-pandemic/)

橡树资本 2008 年从独立储备资金分批买入困境债务，结合买价对坏情景的保护和继续等待的机会成本决定投入。Pershing Square 2020 年 3 月随利差扩大和股票估值下降，逐步退出剩余吸引力降低的信用对冲。分别用于判断独立机会与保护的边际价值，产品损益和规模按本系统的实际标的与政策计算。[Howard Marks 复盘](https://www.oaktreecapital.com/insights/memo/taking-the-temperature) · [Pershing Square 年报](https://assets.pershingsquareholdings.com/2020/04/06175615/Pershing-Square-Holdings-Ltd.-2019-Annual-Report.pdf)

## 最后表达与验收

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

Oakmark 先估持有价值，把研究充分、报价尚欠吸引力的标的留在观察名单，折价出现时直接行动。其国际及国际小盘基金 2019 年新建仓的标的，过去五年平均已有四次管理层会面研究记录。AQR 先判断相对价格和基本面各自的变化。2019 年，在价值股相对价格走弱且基本面并未相应变差后，AQR 才支持适度增加价值倾斜。[Oakmark 的研究与建仓](https://oakmark.com/news-insights/process-checklists-and-bargain-hunting/) · [AQR 对价值配置的实际修订](https://www.aqr.com/Insights/Perspectives/Its-Time-for-a-Venial-Value-Timing-Sin)

先比较各组和继续持有现金在同一持有期下的增量回报、已有敞口和反证。宽基或成长看盈利与估值，股息看现金流，黄金看持有成本与分散作用，加密和股票代币按各自实际产品估值。Bill Nygren 公开说明，Oakmark 会在估值变化后按新的风险回报调整仓位。挪威主权基金在 2020 年市场反弹及出现提款后，重新计算了剩余买量。[Oakmark 的仓位实践](https://oakmark.com/news-insights/bill-nygren-market-commentary-4q22/) · [挪威央行对 2020 年再平衡的复盘](https://www.nbim.no/en/news-and-insights/submissions-to-ministry/2021/management-of-the-government-pension-fund-global-in-the-light-of-the-coronavirus-pandemic/)

新增资金可优先改善已核实的配置偏离，只有明确的全账户目标才量化低配。以候选组中决定排序的真实产品价格或经济条件登记入场依据，金额决定可投入多少。预算和固定份额压力损益用于比较情景。暂时得不到可信买入条件就持有现金。条件兑现后按最新可用资金、增量净补偿和组合敞口重定该组金额。价值受损则撤销或重估。系统承担核验，面向用户交付一个当前动作。

USDC 和 USDT 按面额 1:1 合计，定投、补仓和组合汇总共用同一余额。可用金额按用款日期核算，实际订单仍使用原产品、原币和适用费用。在组合中穿透同一指数的持仓，订单保留政策原配比。摩根资管按支出时间和资金用途划分现金。2020 年挪威本土政府养老基金增持股票后，反弹也改变了需要买入的量。[摩根资管现金分层](https://am.jpmorgan.com/us/en/asset-management/liq/insights/liquidity-insights/leveraging-the-power-of-cash-segmentation/) · [挪威财政部的再平衡记录](https://www.regjeringen.no/en/documents/meld.-st.-32-20192020/id2741487/?ch=5) · [Invesco 对两种 Nasdaq-100 ETF 的说明](https://www.invesco.com/us/en/solutions/innovation-suite.html)

### 按可补稳定币比例出资

有效政策为 AVAILABLE_CASH_PERCENT 时，先用 `trading.personal {"topup_comparison":{}}` 读取全组和共同分母。分母取已核可支付余额和各定投日扣除承诺后余额的最低值，以零为下限。已建议未结算金额占用一次，已反映在账本的实际扣款逐笔对销。各组本轮建议＝分母 × 当选百分比，向下取到分。金额含费用，余下可购买部分按原组权重分配。余额部分可核时注明下限，缺失时保留待核。按日期各核后续两期用款和已知到期补给。

- 配置作者按 `policy.baskets` 全部组别分别提出保留、备选和改判条件。用 `topup_comparison:{basket,sizes:[{pct,cost_pct,cost_basis,horizon_days?},…]}` 先算各比例在本组期限相对持币的净补偿、边际收益、逆境敞口与费用。百分数字段使用十进制百分数，1 代表 1%。报价已就绪时随预览请求给 pct 和 basket_comparison。同一盘口比较所有候选比例，每档单算费用、可成交深度和理财利息。收益上限与已核可用的收益档同时存在时，分别检验跑赢上限、落后于已核替代，以及排序尚未确定的情况。相对吸引力、集中度、证据覆盖和可承受损失决定各组比例，现金也参与比较。增大比例时，比较其相对较小投入的新增扣费收益下界与额外逆境损失。差额未得到支持时保留较小的可行规模。两档都缺依据时保留现金。
- 提交 `topup={groups:{篮子标识:{decision,reason,reconsider_when,gap?,watch?,pct?,sizes?,comparison_pct?,observation?,basket_comparison?,exclusion_basis?}},retention_reason,settlements?}`。按组用 WAIT、BUY 或 UNRESOLVED。尚未登记入场条件也可用 comparison_pct 和 basket_comparison 检验当前卖一对本组的吸引力。单列即时深度和换汇费用。底层股价按发行人权益换算和带日期的汇率折算为单位持有价值。已有正向条件可先给 watch={id,entry,cancel_when,valid_through} 与计划 pct，等待期间的已建议金额为零。缺少独立价值且可能改变决定时给 gap；若其他已冻结事实已足以排除当期买入，WAIT 附 exclusion_basis={source,quote}。首次登记留下经济条件，可沿用本组已有的有效登记。触及原条件时用新的同窗 observation、各成分 basket_comparison 和本轮选定比例核算。已确认入场而仍放弃有优势的比例时，引用决定性的冻结依据并写清所承受的风险。同组可行时比较所选与另一可解释的比例，持有现金作为零投入选项。
- 顶层 decision 依各组汇总。任一 BUY 即 BUY，全组待核填 UNRESOLVED 和 gap，其余填 WAIT。retention_reason 说明本次增量回报、共同下行和余款用途。多组同时成立时，组合作者在 interactions 中分别连接各买入组，比较叠加敞口、共用理财档位与再投后的各期结余。growth_scenario_principal_by_asset 单列成长情景涉及的直接新增本金。QQQ 和科技股代币承受共同情景的程度用实际成分和经济传导解释。报告采用三组各自的动作、原币和金额或待核原因，说明留存。每次 issued 按组和机会唯一登记，重读建议及真实扣款沿用原身份。

- 候选 entry 包含 measure、asset、source（valuation/<产品>）、quote（冻结 assessment 或 price_implication 全文）、criterion（该估值或条件的一句可核原文）。PRODUCT_PRICE 另给 ceiling 与每单位产品的 currency。ECONOMIC_VALUE 的连续季度条件另给 test={metric,unit,direction:RISING 或 FALLING,quarters}。单期指标条件可用 direction=AT_LEAST 或 AT_MOST 及 threshold，原文注明方向、单位、阈值。以税后、现金流或业务指标预先定义比较，原条件需要新定义时保留旧历史并重新登记。
- 固定金额旧政策的 topup.entry_state 选 UNOBSERVED、OPEN、INVALIDATED 或 READY。BUY 对应 READY 并承接原 watch，给 trigger={source,quote:本轮 price_implication}、trigger_reason 和 observation。产品报价给 {asset,currency,price,source,quote}。引文取该产品实际可买卖盘的一条原始记录，包含产品、币种和 ask/卖一，使用含原行情时间的完整 JSON 或卖盘原文，只有明确的实时盘才可采用采集时点。经济条件给 {asset,periods:[{period:"YYYY-Qn",value,source,quote},…]}，含基期、相邻各季及最后新发布的观测，每句注明所属产品、期间、指标原值与单位。最后一条网页观测用 published_at 对应原文披露时点。所有来源绑定到当轮对应产品。
- 现货和股票代币的 trading.book_quote 接受 symbol，可用 levels 调整深度。引用原始 quote、source、asset、currency 和首档 price。直接证券用证券代码和 currency=USD 取得当期常规盘 BBO，可见数量只覆盖一档。下单规则由原交易所 exchangeInfo 或官方股票交易参数页的同一证券取证，股票 offer.rules={source,quote,header?}。BBO 与正式交易规则分别有据。盘口可在市场冻结后按同一轮更新。向比较或组结论提交 books={资产:offer}，允许先核部分成分；BUY 时 basket_comparison.legs 覆盖全组。每档 fills 给出可负担的数量、成交均价、最末卖价、动用的档数和零头。均价已含吃深度的成本。
- 比例政策的费用可在 basket_comparison.fees 或独立比较的 fees 中录入 {funding_unit,legs}。每腿以实际报价 currency 和 basis=MAIN 取该交易对主账户的同期吃单费率；公开费表用 {currency,source,quote,rate_pct,minimum}，source 为已登记的币安现货或股票正式费表，quote 为适用费率原行。现货保守上界引用完整普通用户行，股票沿正式费表的最高标准费及每笔最低费用。说明实际费率或公开上界的日期和适用范围。费表不足时仍可按已说明的估计比较各档。资金原币直接结算时按实扣费，股票以 USDC 换美元时核对正式费表的兑换条款。如需在两种稳定币间兑换，给 conversion.offer，绑定原生交易对的当轮盘口及主账户费率。主、子账户费率分别取证。
- 两个汇率用途独立。公开 holding_estimate 可给 share_terms={underlying,currency,base,adverse,rights:{source,quote,value},fx:[{from,to,value,source,quote,inverse?}]}。base 和 adverse 是底层上市股的同期限单位总值；以每枚对应股数和有时间的汇率链换算目标币种，必要时用 inverse 原样引用反向报价。权益换算应包含适用的分拆、股息或调整系数。用 linear_driver={metric,unit,base,adverse,source,quote,assumption} 可明确给出两个终值之间的线性经营假设；用款规模对应的持平终值、隐含经营量和外推状态在 cash_routes[].standalone_break_even。无法线性换算时保留持平单位终值及有经济意义的条件。整组卖盘均可覆盖时，break_even_invested_return_pct 按整组扣除费用及取整后实际买到的份额，计算该部分资产需要实现的含分配回报。待核原因交代可用的交易或经营证据，并指出仍会改变本组金额的经济假设。
- 各档 cash_routes 列出资金原币、利率日、余额日、同期限收益和各情景相对留存金额。BASE 采用所有基础估值，HOLDING_RISK 采用已识别风险腿的不利估值，ADVERSE 对所有腿施压。配置作者按现实证据和组合敞口选择 decision_case，排序分歧时以 scenario_basis={source,quote} 绑定决定取舍的公开依据，另写原因和改判事实。跨档比较用完整精度算差后再显示。预览可以给出参考价和部分成分的结果。
- 已登记公开条件采用 watch.entry={measure:MARKET_CONDITION,asset,source,quote,criterion,condition_id,origin}，origin 取该产品 valuation.conditions 对应的原始判断。完整日买盘和公司披露按各自原经济条件核验，observation={review_ref} 引用该条件的最新公开事实复评。同轮重算保留等待、购买和待核三种结论。购买还需通过当轮整组净价、情景和资金约束。取消及到期沿原 watch，重复观察沿原记录去重。
- 固定金额旧政策的比较读取同一账户版本的 cost_account、pool.eligible、pool.scheduled_dates 和 pool.cash_alternative。QQQ 与 QQQM 逐只用独立成交和报价估值，共同风险合并。先查询 trading.personal {topup_comparison:{cost_pct,cost_basis,reduced_amount?}}，沿用登记的组和原额。新候选可指定 basket 和 amount，可成交时另给同一篮子的 basket_comparison 与 comparison_amount。比较输出 cash_order 和各档金额、风险、资金路径。提交 topup.size_review={cash_order,reason,reconsider_when,cost_pct,cost_basis} 并沿用相同假设，已确认入场却等待时给出为何连可行的缩额也不合适的原估值反证 risk_tradeoff={source,quote,reason}。比较等待、缩额和原预案的新增敞口、不利情景、相对共用现金的增益及下期定投余额。等待期间按可标时估值和 cost_pct、cost_basis 计算相对持币的金额差。整组各成分冻结为同一持有期时直接引用这一期限。公开估值给出日数 horizon_days 时，现金和资产采用同一日数。旧估值的期限只有文字时由个人比较确认日数。费用、同期价值或报价缺失时说明缺项。现有亏损直接改变金额时，以 loss_effect 记录作用。基础与下行情景估算写清当前数据和估值假设，未来实际终值留待核验。已持敞口以各自的净持有数量、原始成本和该标的同期限逆境价值计算，再加各档新增敞口的损益。相关标的各用自身价格。缺项时说明影响范围。reason 与 reconsider_when 明确本轮金额及会使金额改变的事实。现金流、收益、已实现损益与存量浮亏分别核算。金额采用各钱包最近可核的可用或可赎回余额。新确认的活期份额单独就超过旧余额时，使用已确认下限，并在资金缺口的表述中注明其时点和覆盖。
- BUY 的 basket_comparison 引用各成分冻结的共同持有期，包含 cash_return_pct、cash_basis、cost_pct、cost_basis、common_risk 和 legs。现金收益用资金池有据可核的保守收益或适用档的 cash_reference={valuation,source,quote} 原始 APR 换到同期限。页面“最高”仅供保守上界比较，已核真实适用档可直接引用。成本含交易、划转赎回及必要换汇。legs[原成分]={valuation,offer,holding_value,value_basis}。offer 用上述实盘报价字段；比例补仓的 holding_value 与 risk_case.value 按冻结估值的原币和同一期限填写，系统用审核时已登记的 valuation_fx 换算到实际卖一币种，并保留汇率、时点和原值。固定预案仍按报价币种填写估值或保守区间端点，value_basis 引冻结估值中明确含该价值的全文。也可用公开估值的结构化 holding_estimate={asset,currency,horizon,horizon_days,base,adverse,premise}，据原始事实估计同期限含分配的单位持有价值，个人比较引用其假设原文和估计值。涉及 OPEN_RISK／IMPAIRED 再给 risk_case={evidence:holding_case.observation,countercase:holding_case.countercase,value,value_basis,reason}，按风险后的价值核算整组。报价触及条件后，按原权重扣除现金回报和成本比较，四个产品可涨跌各异。
- 固定金额旧政策下 topup.amount 可在已登记上限内直接缩小，并给 amount_reason。对照 cash_forecast 的已核补给和全部组的两期用款日期。每期留足定投后仍能负担，才正式建议该金额。总预留和余额均以 USDC+USDT 记录，原币留在收付和报价明细。成交通知和扣款由账户流水另核，issued 占用仅登记一次。
