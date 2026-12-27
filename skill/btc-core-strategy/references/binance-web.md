# 主账户合约、机器人钱包只读核对与网页对账

先读 `trading.personal_ready.evidence_checks`。以本轮固定版本、对象和原件为准，每个事实范围只执行服务返回的下一步。`USE` 复用已核结果。`READ_NATIVE` 仅由原入口按需读取，先用独立只读程序，再按覆盖范围取主账户现货原件。`RECONCILE` 核原回执和冲突，不换路径。`USE_LOWER_BOUND` 只用已证下限，保留未核增量。`LIMITED` 限制受影响的判断。仅 `REVIEW_WEB` 表示原生失败或不覆盖且仍需网页复查，按 `missing` 中的币种、产品或区间合并同一次读取，成功后同步 Docker 并重读本入口。旧 `next`、`web_fallback`、页面链接和上轮网页来源只提供上下文。不得据此查登录、并发开页、替代原操作或自动扩至其他产品。 各节是在获准复查后使用的操作。实际收益完整记账。仅在候选排序确会改变时，按相应本金、期限及分档估算边际收益，页面最高利率仅作敏感性上限。

预览和绑定都核对原运行、市场以及钱包覆盖。若服务明确拒绝绑定并要求重核付款钱包，客户端保留同轮现货原件，重读 `trading.personal_ready` 后只处理新缺项。若导入超时、断连或结果未明，沿原操作核收，禁止重采或改写原件。已绑定时保持原快照。

## 用户临时查仓

在原分析节点运行 `btc-core portfolio-sync --refresh-keychain`。它通过与原任务相同的 Mac 专用程序读取钥匙串，核实主账户与权限，直接向币安只读查询。无需网页会话、GitHub 运行、首次设置或新交易轮次。已固定的个人快照保持原样。

查全部资产时核对 `main_api.inventory` 的钱包清单、资产分项、时间和缺口，再核对 `main_api.scopes` 的现货、活期、定期和赎回范围。该合计只来自同次密钥回执。资金账户的股票用结算代码 `EQ_<股票代码>` 对应原股，保留 `wallet_asset` 以便反查。机器人股票代币单列。理财凭证可以少于活期，核对后只计理财钱包一次。资产代码冲突、余额无法对平或缺钱包时只报告能核实的范围，不把未核项写成零。股票规则缺少最小数量只限制相应交易测算，不据此否定持仓。数量、可用额、估值和成交成本分开说明时间及来源。

回读本机 Docker 的版本和 `short`。只在同次 U 本位仓位完整且无后续冲突时，按 `as_of` 报 BTCUSDT 空单状态及实际数量。两类合约的 `positions`、`open`、`conditional` 分别核对，`count` 为各范围全部合约，`target_count` 只含所列 BTC 合约。两段七天 `history` 只覆盖对应 BTC 合约。单项失败保留具体缺口。入库响应不明时按提示用 `btc-core portfolio-sync --resume <原回执摘要>` 接续。接续只确认原时点，不能当成再次查询。需要补核时使用下文网页入口，保留密钥路径的具体问题。

## 底层持仓合计

公开冻结后，先看 `main_account_refresh` 和 `spot_totals_refresh.cash_sources`。核对签名程序、同一主账户、适用查询清单、时间、覆盖交易对和回执版本。同轮 `spot_ref` 直接复用。已绑定沿原账本，晚到事实留给下轮。每项按自己的 as_of 核，漏页与超时只影响对应项。先恢复原未决操作，禁止因为未取得回执改用另一程序重读。

逐币、逐日核 `included` 可支付下限。USDC 和 USDT 按 1:1 联合规划，实际支付按结算币、到账日和换汇成本核实。只计可及时到账的可赎本金及可转资金，排除冻结、在途、抵押和不可用保证金。LD 与活期权益去重，`planning_extra` 已含 `unpaired_earn`，均不能再次增加已核额。扣两期预留与未结占用，成交、冻结与释放按原批次各核一次。`verified_floor` 说明保留下限的理由，不证明账户全部核齐。

按[活期赎回历史](https://developers.binance.com/en/docs/catalog/investment-and-services-simple-earn/api/rest-api/flexible-locked)的 `redeemId` 识别赎回，逐笔核币种、金额、时间、状态与目标钱包。签名回执可能没有 `projectId`。此时保留可核对的赎回和额度扣减，具体产品未知，不按币种猜测产品。跨轮读到同一笔不能再计入资金，`PAID` 也不能替代到账钱包的可用额。定期持仓另核。

`earn_backing` 保留签名现货、活期、赎回与钱包分项的来源、上限和时间。仅 `earn.<币种>` 或 `redemption.<币种>` 为 `REVIEW_WEB` 时，分别核对应钱包或额度和到账条件。总量不能证明可赎。核实后按有效分项和可支付上限取小，重读 `included`。不为利息归因或展示尾数补查。

合并核对 `total.<币种>` 和理财时，若签名钱包后读取到略高的可赎分项，先按完整分项、前后锁定、转入转出、逐币付款日和未结占用核下限。`USE_LOWER_BOUND` 保留未确认的增量、两次时间和总量缺口，不因旧总览有过变化而再查或把增量加到可用额。出现实际减少、付款或规模可能改变时，按本次 `REVIEW_WEB` 涉及的字段核对。客户端和绑定端都核同一项的结果。只给实际失败的范围记相应的 `overview_check` 或 `futures_check`。

同轮现货先读、理财后读时，先核两笔金额能否同时成立。`spot_recheck` 保留较早的现货可用额和复核时间，已按较低可用额计算，核清变动再释放未用预留。`unpaired_earn` 是可能与现货重叠的部分，已包含在 `planning_extra`，只作条件测算。其余已核现货、可按期到账的理财与可转资金照计。仅当差额影响取舍才说明两档余力及核实条件，不为尾差重复查网页。

资金账户按同币种完整分项中明确可转的金额计入。`funding_recheck` 表示划转前后的读数不能同时相加，已从可用和条件额度中剔除重叠部分。同轮较晚的完整分项中，若理财已转入保证金等不可用钱包，不能沿用较早的 LD 份额。若完整分项不再列出理财，先剔除原读数并复核，不能把总量与分项之间的尾差当作可用余额。分项不全时不据此认定理财已转出。先核同轮资金去向，再释放相关未用预留。赎回到资金账户时，核 `PAID` 后的理财净额、可赎额度和钱包分项。已扣的本金不能再从剩余可赎额里扣一次，当日已用额度仍照计。

公开判断冻结后，`trading.personal_ready` 先核对主账户现货和 LD 理财分项。部分产品没有包含在 LD 余额中。按 `spot_totals_refresh` 判断哪些旧总量已被新的分项变化推翻。账本保留总量观察时间和变动时间。每次绑定沿用同轮原件，不因补核重复请求现货。

1. 仅 `overview`、`total.<资产>`、`bot.<资产>` 或需总览的 `earn.<币种>` 为 `REVIEW_WEB` 时补总览。按下文 `binanceWebAccess(dashboard)` 核已登录主账户。用 `binanceOverview(wallet)` 读取[钱包总览](https://www.binance.com/zh-CN/my/wallet/account/overview)全部资产及钱包明细，确认小额资产未隐藏。若本轮也需机器人钱包核对，复用同一份总览。经原 `btc-core web-sync` 与 `binanceSave(receiver, dashboard, access.identity, {overview})` 送入 Docker。重读上述入口，以各资产实际观察时间核对 `gaps`。
2. 实际复查仍未补齐时，首次 `trading.personal` 按真实原因带 `overview_check`。可用 `VERIFICATION_REQUIRED`、`LOGIN_REQUIRED`、`IDENTITY_UNAVAILABLE`、`ACCOUNT_MISMATCH`、`BROWSER_UNAVAILABLE`、`OVERVIEW_INCOMPLETE` 或 `IMPORT_FAILED`。需要本人验证时停止网页操作，保留已核分项及上次总量各自的时间，继续本轮。总览恢复不能替代现货可用额、实际赎回限制或成交成本核验。`PINNED` 后不改绑。只关闭自己打开的标签。

## 机器人钱包核对

公开判断冻结后，`trading.personal_ready` 分开核对合约、机器人钱包与到期的个人现货费率。独立程序用同一主账户只读密钥查[钱包明细](https://developers.binance.com/en/docs/catalog/core-trading-wallet/api/rest-api/asset#query-user-wallet-balance-user_data)，请求 `needBalanceDetail=true`，旧版只保留 Trading Bots。新版也核其他钱包明细，按钱包与 LD、现货、理财分项去重。逐项核科技组的自由量、锁定量、受限项、账户身份及时间。和当前现货分项按底层资产合并一次，机器人资金不进入可用现金池。钱包 BTC 折算总额无法换算出单项数量。主账户现货、合约回执和机器人历史成交各有自己的覆盖范围。

1. 按 `trading_bots_refresh.observations` 逐项核对来源、数量和时间。`READY` 允许同一轮混合来源，只有 `MACOS_KEYCHAIN` 计入本机直查。`web_fallback` 说明各项沿用了哪些网页核对及原因。密钥数量与稍后网页一致时保留密钥来源。发生冲突、缺项或有更新成交时，按该资产重新核对。`PINNED` 沿原版本接续。合约缺项按下节处理。
2. 仅 `bot.<资产>` 为 `REVIEW_WEB` 时复查。沿下文原桌面浏览器和 `btc-core web-sync` 接收入口，用 `binanceWebAccess(dashboard)` 核对已登录主账户，在[钱包总览](https://www.binance.com/zh-CN/my/wallet/account/overview)用 `binanceOverview(wallet)` 读取完整资产和钱包分项，核[交易机器人](https://www.binance.com/zh-CN/my/wallet/account/trading-bots)对应项。以 `binanceSave(receiver, dashboard, access.identity, {overview})` 原样同步。无需为读取明细新增授权或手动工作流。登录或验证失效只说明该范围，保留已核合约和其他资产。
3. 余额与成交分开核对。即使余额 `READY`，也查 `trading_bots_refresh.trade_checks`。仅对 `bot_history` 中 `REVIEW_WEB` 的未覆盖项合并 `from` 至 `through`，已核区间不重复查。先核本机签名资料、同账户原生来源及已有区间。主账户普通现货记录不能填补机器人明细。确实无法覆盖且会影响判断时，才在[现货机器人成交](https://www.binance.com/zh-CN/my/orders/trading-bots/tradehistory)按页面时区覆盖起止日期，核全部标的、双向和全部页，用 `binanceBotHistory(tab)` 读取，另用一次本机接收入口送 `{bot_history: history}`。重读后 `MATCHED` 只说明对应代币净成交扣费后与钱包变动相符。`CHECK_MOVEMENTS` 按下文核同秒边界或未解释差额。若成交晚于持仓核验，须有更晚的余额才能确认当前数量。不要把净卖出当新增可调配资金。
4. 入库后在个人快照绑定前重读 `trading.personal_ready`。原件冲突、未能核验、只收到折算总额或缺少分项时，保留可确认数量、时间、明确缺项及其影响，按条件评估补仓和共同下跌。不能沿用上轮整组总值当本轮实核。只关闭本次打开的标签。

若代币变化无法由交易解释，查[主账户资金流水总览](https://www.binance.com/zh-CN/my/wallet/history/overview)。在全部资产、同一秒完整两侧均可见的页面用 `binanceStockConversion(tab, 页面所示时间)` 读[股票和代币兑换](https://www.binance.com/en/support/faq/detail/f0d41139fadc4790bf9a4c0c7bce2e88)，以 `{stock_conversion: movement}` 同步到本机。采用两侧实际数量，不补造交易、现金或成本，不延长完整流水区间。按已核原股和代币各自的货币、时间、报价与情景分别算损益，合并同一标的风险，正式篮子的权重不变。

## 现货费率核对

原配比补仓按交易对使用主账户吃单费率。每期从 UTC 08:00 开始。仅对策略所用且缺少当期证据的交易对，先查[个人费率](https://developers.binance.com/docs/binance-spot-api-docs/rest-api/account-endpoints#query-commission-rates-user_data)，逐项核标准费、税费、特别费、买卖方向和折扣。费率不对称、折扣扣费条件不明或接口失败时，仅为缺项补查网页。合约和机器人余额各自独立生效。

1. 公开冻结后先查 `trading.personal_ready`。仅补 `fee.<交易对>` 中 `REVIEW_WEB` 指出的当期交易对。有合约或钱包实数先保存。使用同一个已核主账户，按下文 `binanceWebAccess(dashboard)` 确认 READY。不要开启其他会话或尝试代做验证。
2. 用本次新开的空白标签调用 `const fees=await binanceSpotFeeBatch(tab,spot_fees_refresh.pairs)`。它按交易对只读“手续费等级”，核对当前币对、吃单行和 BNB 可用条件。查看 gaps，只提交已核行。遇到登录或验证要求停在该步。勿修改抵扣开关、下单或改变任何交易设置。
3. 若 `fees.spot_fees` 有值，单独运行一次 `btc-core web-sync`，用 `binanceSave(receiver,dashboard,access.identity,{spot_fees:fees.spot_fees})` 交给本机。回读 `trading.personal_ready`，只关闭本次打开的标签。READY 表示当期费率已观察，实际收费币种和能否按普通费率计算仍看补仓预览。剩余缺项按证据列明条件和代价。已 PINNED 的快照不重绑。

## 每轮保护建议之前

原生 `trading.personal_ready` 在本轮缺少主账户仓位且未绑定个人账本时，先用 Mac 钥匙串核对。直接进入个人配置时走同一入口。程序核对主账户和权限，分别取 U 本位与币本位全部仓位、普通及条件委托，并分两段查近 14 天 BTCUSDT 与 BTCUSD_PERP 的订单、成交。按每项各自时间和缺口使用，核对期间若出现新成交，重新确认实际仓位。已有本轮直接证据就复用。相同运行的入库回执丢失时用原摘要接续。主账户资料只在本机原事实通道与 Docker 中处理。交易任务不启动首次配置。

`readonly_api.channel` 区分 `MACOS_KEYCHAIN` 和 `GITHUB_MANUAL`。`local_check` 记录本轮本机读取结果，`NOT_CONFIGURED` 仅指本机钥匙串没有这项配置。接口受限、账户不符、需交互或无法确认入库时保留准确缺口，身份不符、导入未明或明确拒绝时停止对应复查，禁止例行查登录。不能因导入成功推断某项必然完整，不能把缺失、限流或历史截断当成零。

公开冻结后读 `trading.personal_ready`，采用有效的 `position_observation`。`PINNED` 沿原账本，历史实核保留原时点。仅当 `evidence_checks.futures.next` 为 `REVIEW_WEB` 时在首次绑定前执行下列仓位复查。

1. 用当前节点已有的原生 Chrome 或桌面浏览器工具，优先复用常用登录会话。没有现成标签就用同一浏览器打开[主账户总览](https://www.binance.com/zh-CN/my/dashboard)。不要据昨天登录过或曾经超时推断今天状态。加载完成后，用当前发布的[网页读取程序](../scripts/binance_web_capture.js)在原生浏览器会话内调用 `const access=await binanceWebAccess(dashboard)`，只显示 `access.status`。用户标识、表格和回执只保留在本机。遇到验证提示停在该步，不代做验证，不重试登录，不传凭据。
2. `READY` 时先核[U 本位仓位](https://www.binance.com/zh-CN/futures/BTCUSDT)全合约、原币、方向、数量和开仓均价。运行 `const positions=await binancePositions(futures)`。核当前委托卡和订单、成交历史，勿把委托数当成仓位。先把成功的仓位单独送本机。运行 `btc-core web-sync`，在同一浏览器打开返回的临时本机接收页，执行 `await binanceSave(receiver,dashboard,access.identity,{positions})`。核回执和 `trading.personal_ready` 的覆盖类型、时点与状态，按主账户实际空单给一项适用建议。仅对原生不能覆盖且影响判断的获准区间沿下节补该产品历史。等待导出不耽误已核仓位入库。币本位和 U 本位分别存证。每次只关闭自己临时开的标签，保留用户会话。
3. 如果没有本轮实核，首次 `trading.personal` 的 params 带 `futures_check`。按页面真实返回使用 `VERIFICATION_REQUIRED`、`LOGIN_REQUIRED`、`IDENTITY_UNAVAILABLE`。仅在节点没有获准的桌面工具或无法连接时用 `BROWSER_UNAVAILABLE`。账户不符、表格不完整、入库未确认分别用 `ACCOUNT_MISMATCH`、`POSITIONS_INCOMPLETE`、`IMPORT_FAILED`。只记录核对问题，任何参数都不能确认仓位、代填成交或解除验证。已有当轮仓位从已核版本读取，不传成功标志。及时继续现货和合约分析，下轮再按本轮机会查。

## 用户在 Mac 上首次配置或更换只读密钥

在原节点运行 `btc-core portfolio-sync --prepare-keychain`，准备本机程序及同目录的「币安主账户只读设置.command」。双击该文件或本人运行 `btc-core portfolio-sync --setup-keychain`，只在 Mac 原生安全输入框中录入主账户只读 HMAC 的 API Key 和 Secret Key。程序只向币安发出固定的 HTTPS GET 请求。先核查权限和主账户身份，再读合约，结束时再次核查权限和身份。Docker 确认收到同一主账户的本次 U 本位仓位后才保存或更新钥匙串。保存成功仍需核实本次各范围及原任务后续采用情况。密钥不交给聊天、命令参数、配置文件、Docker 或报告，不从 GitHub 回取。钥匙串中此项名为「币安主账户合约只读查询」。

已有密钥从旧程序迁移时，先执行 `btc-core portfolio-sync --prepare-keychain`。先用 `btc-core portfolio-sync --adopt-reader` 无弹窗核验已获准的程序。若系统要求本人操作，由本人打开同目录「启用币安主账户只读查询.command」或运行 `btc-core portfolio-sync --authorize-reader`。确认系统提示的程序为 `binance-readonly` 和上述钥匙串项后，可选“始终允许”。不用重新输入币安密钥。若已授权后因网络或 Docker 中断，用 `--adopt-reader` 接续，无需重复授权。后台可读、只读权限、主账户、两类合约、保证金与费率、现货、理财、机器人及 Docker 读回均通过后，才切换默认程序。切换前继续沿用原程序。定时任务不触发交互，不改钥匙串授权。

`btc-core portfolio-sync --keychain-status` 只反映后台读取和程序选择。`standalone=true` 表示选中了独立程序，`FUTURES` 只查合约，`FUTURES_AND_BOTS` 还会查机器人钱包，`FUTURES_BOTS_AND_SPOT_ORDERS` 复用已授权的独立程序，通过只读清单再查[现货当前委托](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/account)。`MAIN_ACCOUNT` 增加现货余额、历史订单及成交、理财和合约配置。实际直查覆盖看 `--refresh-keychain` 的 Docker 回执、`spot_open` 或 `main_api`、`trading_bots_refresh.confirmed` 和逐项 `gaps`。程序可读、导入成功、余额齐全和交易任务实际采用分别确认。

原独立程序沿已观察到的现货挂单和仍需核对的订单，每轮在有效范围内轮查一个交易对的近期订单和成交。用 `recent_orders` 或快照 `spot_open.recent` 核实两次查询及相符笔数。只把订单、方向、成交数量和计价额逐项相符的明细用于成本和付款核对，按原币种计费。若挂单消失且缺终态或成交不符，保留待核。近期列表不提供完整的时间覆盖，达到条数上限仍须留出未查区间。不得据此推断未成交、已撤、已解冻，或补齐机器人流水。正式核销仍按批次关联和余额时点处理，释放另核完整区间和在途资金。

原独立程序与扩展程序均分开查 U 本位、[币本位保证金](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-coin-m-futures/api/rest-api/account)。按产品查看 `margin_assets` 的币种、余额、可用额和时间。联合保证金可用额不得相加，合约余额不得直接作现货现金。核对[条件单](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade)触发后的实际普通委托。能按编号、合约、仓位方向和买卖方向关联时，只计普通委托未结量。已触发但关联不清时保留缺口。

主账户现货可用与锁定按币种分开。现货委托和余额须在同一轮公开冻结后核对。已核挂单说明锁定款用途，只有实际成交才能改变已持有数量。现货订单单项成功不能证明历史成交、解冻或在途状态。缺项优先用原主账户只读接口补核，网页只补影响决定的缺口。即使现货可用为零，也要计入已确认可按期到账的理财和其他可转资金，保留来源、时间与币种。

扩展程序在完成账户核对后，按 `account.json` 的 `equity_symbols` 逐项向币安查询[美股交易规则](https://developers.binance.com/en/docs/catalog/advanced-trading-stocks-trading/api/rest-api/market-data)。只读请求只带原密钥请求头，无交易签名。查看 `main_api.equity_rules` 的各自时点、状态及缺项。个别规则缺失不影响已核资金、合约和机器人钱包。修改支持范围内的股票代码沿用程序授权，旧版回执不补造规则。盘口只附同轮对应证券的公开参数，不附账户信息。

## 用户手动核对合约

用户主动要求核对且确认在免费额度内时，使用[私库手动入口](https://github.com/york6668/binance-portfolio/actions/workflows/read-futures.yml)。仅仓库所有者手动启动。原定时任务可读已验收的主账户版本，不触发或重跑 Actions，不读 GitHub 密钥。私库两项只读密钥留在原凭据渠道。本机用 `btc-core portfolio-sync --recipient` 创建或读回本机公开接收地址，填入 `recipient`。接收私钥留在本机用户目录，禁止进仓库、Docker、云端或对话。

1. 从 GitHub 核对原工作流路径 `.github/workflows/read-futures.yml`、私库、仓库所有者发起、事件 `workflow_dispatch`、`main`、已审查的提交、成功状态和运行次数。核对同一运行的唯一 `futures-运行编号-次数` 产物。只下载未过期的原 ZIP。期望摘要取自该产物在 GitHub 的独立记录。加密只能证明接收方和内容完整性，来源仍需核对。
2. 在接收的 Mac 上运行 `btc-core portfolio-sync --artifact <原ZIP> --sha256 <GitHub产物摘要> --run-id <运行编号> --attempt <次数>`。本机检查原件、解密并核对途径，Docker 用原网页已绑定的主账户身份核对回执。没有对应主账户或身份不符就停在该步。服务中断时按原回执执行 `btc-core portfolio-sync --resume <回执摘要>`。不为重试入库重复查询币安。
3. 用 `btc-core web-sync --status` 看两个产品各自的 `readonly_api` 和网页记录。接口主仓位、普通委托和条件委托分开，`target_count` 只计各自的 BTC 合约。近两周只查 BTCUSDT 和 BTCUSD_PERP 的普通委托及逐笔。达到返回上限时保留已读记录和缺口，不延长网页的全产品区间。未成交委托有保留期限，未返回不能证明从未挂过。币本位张数不与 U 本位数量相加。
4. 本轮直接核到主账户持仓才可用 `MAIN_API_AS_OF`。接口与网页择有依据的最新时点。同一时点冲突、读取期间或之后出现新成交，先复核仓位。失败不能清零历史仓位。限流、权限或地区受限只记录实情，不改白名单、授权或访问地点。

## 独立对账及历史回补

按 `btc-core web-sync --status` 中两产品各自的成交、`orders` 和 `position_history` 窗口补缺。每项的 `gaps` 仅列中间断档，`uncovered_tail` 是最后覆盖截止到查询时点的未覆盖段，起点为空表示缺原始窗口。先取待补各项最早断档的交界日，不能仅凭成交覆盖推断已核委托。当前仓位有单独的实核时间，委托页显示的数量是该页全合约计数。委托历史可单独执行 `btc-core web-sync --orders "<币安原始订单历史>"`，用 `binanceExport` 核该批订单行，以 `download={...orders,as_of:new Date().toISOString()}` 单独送本机。只有原始成交能延长逐笔覆盖。聊天可提示核对，余额、可用资金、开仓成本、成交和实际仓位均取账户原件。

在每个产品的 `orders.execution_check` 中，先核关联委托数与成交笔数，再核执行量。按合约和订单号汇总委托导出申请秒之前的原始成交。申请当秒及之后的成交只计入关联和后续笔数。正数相等才能计入 `positive_quantity_matched`。成交多于订单表执行量时，`fills_exceed_reported` 记录差异。订单表执行量更大时，`reported_awaiting_fills` 提示核对成交覆盖。两表均未见执行量也不能证明今天仍在挂单。出现差异时，保留两份原件并按对应时段复核。仅在影响仓位或成本判断时写入个人建议。

1. 从当前节点执行 `btc-core web-sync --status` 查看已覆盖的半开时间区间、缺口和上次成功时间。首次取下载中心允许的历史窗，老于该窗口的历史保留未覆盖。后续按 U 本位、币本位各自的首个缺口或上次覆盖终点所在日期开始，按网页允许的跨度分窗，包含交界日。已有原件和同一范围的已生成文件可以复用。单独采资产或仓位时可直接运行 `btc-core web-sync`。
2. 在用户已登录的桌面浏览器按本次复查范围打开必要的主账户身份页及对应钱包或产品页。用当前发布 [网页读取程序](../scripts/binance_web_capture.js) 的函数在原生 CUA 工具中读取网页。代码来自本机固定发布文件。用 `binanceIdentity(dashboard)` 取得当前身份，`binanceOverview(wallet)` 取得以美元计值的资产及钱包分项，`binancePositions(futures)` 仅读所涉产品全部当前仓位。“隐藏其他合约”须为未勾选。需要时在普通网页界面切换数量到原币。只展开资产、仓位和历史明细。美元显示读取结束后恢复原币种。单个页面失效仍提交其他已完成范围。无有效登录就结束本次网页读取，日常决策继续。
3. 打开币安数据下载中心，选择 U 本位的交易历史、订单历史及持仓历史。先选产品类型，再选择需要的日期、页面时区、CSV，核对生成行的日期。按币本位重复上述读取。首次渲染的钱包行数可能少于实际资产数，读取程序会沿滚动区域加载到末行。用币安的下载按钮取回各产品对应的原始 CSV 或 ZIP。原件仅留在本机。持仓历史提供仓位周期及结算口径，委托只用于关联成交。写入前在下载中心核对所选文件对应的类型、日期范围和账户。
4. 运行 `btc-core web-sync --trades "<原始成交文件>" --orders "<对应委托文件>" --positions "<对应持仓文件>"`。后两项按当前可读的原件提供。用同一桌面浏览器打开命令给出的一次性本机地址。保持网页读取结果在 CUA 变量内，直接提交本机接收页。不得把聊天正文、报告、手抄数值或自行重建的导出文件作为输入。
5. 例如 `const tr = await binanceExport(downloadTab, "合约 - 交易历史", period, requested, product)`。period 和 requested 分别取所选生成行的日期区间与申请时间，product 取生成时选中的 USD-M 或 COIN-M。两个产品的行标签可以完全相同，使用申请时间定位原件。对已下载的订单历史和持仓历史分别调用同一函数，保存为 orders 和 cycles。以 `download = {...tr, as_of:new Date().toISOString(), exports:{orders,cycles}}` 加入同批事实。按成功读取的页面运行 `await binanceSave(receiver, dashboard, identity, {overview, positions, download})`。该函数重新核对 UID。没有对应原件就省略该数据项。有额外已核对的持仓历史卡片可保留网页显示值，同币安导出的结算盈亏分别登记。
6. 主机逐项显示 Docker 导入结果。服务暂时不可达时以 `btc-core web-sync --resume <原回执摘要>` 接续。返回状态为已导入后用 `--status` 核对覆盖区间。已入库成交按币安交易 ID 去重。当前仓位、逐笔成交、闭合周期和账户策略各自有来源与时点。

U 本位线性合约的闭合周期使用币安原始成交 ID、汇总平仓量、平均平仓价和结算盈亏对账。混合多空时只有唯一且经逐笔盈亏复算的结果进入该周期。其余成交保留原件和未归属状态。网页显示盈亏和导出的结算盈亏按各自字段保存。[币安持仓历史](https://www.binance.com/en/support/faq/detail/7a2887232b144523b3ba9bde5f8c641d) [币安 U 本位盈亏计算](https://www.binance.com/en-IN/support/faq/detail/360036498511)

币本位仓位数量以张计，盈亏按对应保证金币种记录。非空币本位导出用币安公开合约规格中的合约面值核算，缺少规格时保留真实成交和待核范围。币安导出明确写明没有符合条件的数据时，按已登录主账户、文件名称中的生成时间和所选产品登记该窗口零笔成交。当前仓位另从该产品仓位页核对。[币安合约盈亏口径](https://www.binance.com/en-ZA/support/faq/detail/3a55a23768cb416fb404f06ffedde4b2)

钱包总览按资产表头对应列读取资产价格、成本价和浮动盈亏，保留显示货币和时点。登录的理财账户选中“活期”后用 binanceFlexible(tab) 读取 USDC、USDT 持仓总额和分档利率。在同一主账户身份下用 binanceSave 提交 {overview,flexible}，分别回读入库结果。赎回入口可点不能证明全额可赎。

需要核实可调配金额时，按[币安活期详情](https://www.binance.com/en/support/faq/detail/3bd1a6eba20a445da1e94bf6cfa52e80)只查看单币种未填写的额度预览。仅当页面明确要另填数量且确认键禁用时，用 binanceFlexibleAvailable(tab) 读取“可用”、每日上限与目的地。退出预览，禁止填数量、选最高、确认或切换产品设置。无法确定是否仅预览时停在该项。

用原 binanceSave 提交同轮同页的一至两条预览原件。可直接传 `{flexible_available: rows}` 或单条原件，也兼容 `{flexible_available: {url, rows, as_of}}`，其中 url 为该页地址，as_of 为最后一次观察时间。按币种回读各自金额与时点。补查一个币种不更新另一个币种的时间，旧额度须仍满足当期核验条件才能计入。日上限有别于剩余额度，接近限额时另核当日剩余额度和到账条件。

同一产品的 LD 份额、活期总量及可用量相互对照，不能相加。cash_sources 的 last_flexible_check.used 说明旧额度是否纳入本次下限。若本轮只有更新的现货及 LD 组件，按本轮能核部分做预算，先前额度只作有时点的比较。若差额会改变决定，列出两种金额和对下一批余力的影响，未重新确认部分只给条件金额。

需要核实现货个人费率时，在已登录主账户的交易对页面打开“手续费等级”，定位显示个人费率和本交易对的详情，用 binanceSpotFee(tab,detail) 读取原文。通过 binanceSave 提交 spot_fees。单个交易对可直接传该原件，同一主账户的一批交易对可传 {rows,as_of}，rows 为各交易对原件，as_of 取最后一次观察时间。逐对回读费率和各自时点。详情将折后价与普通价连排时，核对交易对、吃单行、折扣比例及 BNB 可用情况。明确显示没有 BNB 可用时按普通吃单费率测算。不要操作抵扣开关。口径有歧义时保留缺口或有依据的公开费率范围。子账户费率、公开费率及实际成交费用分别记录。

已有补仓建议需要对账时，读取实际原币扣款或原币理财确认到账日期的币安单笔资金明细。用 binanceCashDetail(tab,detail,fields) 读取可见的原始详情，按 cash_activity 一起导入。fields 为 reference（完整交易号）、kind（SPEND 或 MATURITY）、currency、quantity、asset、settles_at、time_text，页面另列时区时给 display_offset。客户自定义单号可用 recommendation。其他交易号的用途只有在操作记录明确列出该号和建议 ID 时才能由现有 facts.project 的 OPERATIONS 对象 topup/<交易号> 关联。股票美元成交额与稳定币实际扣款各按其凭据入库。未取得扣款与用途关联时保留原占用。定期资金须有本息之外可确认的同币本金、到账日和已确认赎回状态，撤销时同步同一笔原记录。


## 主账户成交与资金历史

先取得资产观察时点，再取得覆盖该时点的成交、资金和相关产品历史。导出窗口截止早几十秒也不假定无交易；用后续原始流水补齐。覆盖按资产及真实业务范围判定：机器人只限制实际涉及或无法排除依赖的资产。完整资金流水可证明某个已覆盖成交窗之后没有相关交易，但不能凭页面刷新或没有看到成交延长历史窗口。

可调配资金只合计同一观察批次内已确认且不重叠的现货可用额及可赎组件；较新部分余额不能与较旧完整余额取最大值。余额减少同样采用，兑换的支出和收入必须同时承接。跨时点只有中间流水完整对账才可滚动；否则历史完整数仅作对照。冻结、机器人、待到账及待结算各自保留。数量、成本、可用额和估值各有状态与时点；钱包显示尾差按来源精度解释，真实差额不抹平。网页成本价只是对照，逐项保留本地均价、对应数量、时间及手续费、汇率、外部取得成本或网页调整的差异依据。

在下载中心按原页面可查询的时间范围导出 CSV 或其原始 ZIP。分别选择主账户全部币种的资金流水、现货交易历史、交易机器人中的现货机器人交易历史。包括已清仓产品。先保留产品选择与申请时间，下载完成后用 `binanceFinanceExport(tab,scope,period,requested)` 逐行绑定原件。scope 分别为 account_activity、spot_trades、bot_trades。用 `btc-core web-sync --account-activity <原件> --spot-trades <原件> --bot-trades <原件>` 启动本机接收页，按实际取得的类别提交。证券从股票历史委托选择完整区间，用 `binanceStockOrders(tab)` 展开成交明细并翻页，随 stock_orders 同步。在资产总览读取含小额资产的数量与各钱包时点。 需要补齐资金流水与现货机器人的当日尾段时，选择包含上次导出交界日的一周，核对每份原件的最早、最晚成交是否在申请区间内。按各自覆盖窗向前补录、向后重叠更新。web-sync --status 给出已存各类流水笔数、首末事件时点与导出区间，服务异常可用同一原始回执 --resume。对连续空窗也须使用原产品的原始导出。

普通闪兑和定投分别选下载中心的「闪兑 - 订单历史」与「闪兑 - 定投历史」，用同一方法取得 convert_orders、recurring_orders 原件，分别传入 `--convert-orders`、`--recurring-orders`。下载中心当日文件可能晚于实际执行。对当期打开闪兑的「定投历史」，选择全部钱包、币种和完整近 30 或 90 天，使用 `binanceRecurringOrders(tab)`，以 recurring_history 同步当日已结算的两腿。定投原件与当前页面的同一执行合并。总流水的对应单腿甚至可跨秒入账，复算时按原币种与金额抵消重复。成交时间、实际支出和净到账共同决定成本，平台所列价差已经反映在换得的数量里。

在下载中心选择「理财 → 赚币」「活期 → 奖励」、信息显示「全部」和 CSV，日期覆盖首次活期申购。导出完成后用 `binanceFinanceExport(tab,'earn_reward_export',period,requested)` 绑定该行，并用 `web-sync --earn-reward-export <原件>` 同步。在主账户理财历史的「活期」页选择所有币种、奖励及与导出重叠的日期，点搜索后使用 `binanceEarnRewards(tab)` 随 earn_rewards 补当期数据。实时年利率奖励记在理财持仓内，按原 UTC 日期存逐日数量，并用当日收盘折价。阶梯年利率发至现货，按到账 UTC 日、原币金额与出现次数对平资金流水。报告保留可核区间。

持仓成本从净成交份额、原币实付、手续费和取得时汇率重算，部分卖出按当时移动均价结转。内部划转和同币理财申赎承接原成本。外部转入或期初缺少原始成交资料的数量单列；在混合持仓部分卖出时按已知和待追溯份额的比例结转。按原币保留成本和结算结果，美元换算用成交前已经结束的最近一小时收盘汇率。未取得换算汇率时保留原币金额及缺口。资金流水中的现货扣款、收入、申赎、合约已实现及资金费各自对账。只有全部持仓、成本、估值及合约仓位均能覆盖时才列全账户浮动盈亏。

RWUSD 派息按每份可赎 1 USDC 的产品条款和派息时 USDC 汇率估值。下载中心选择「理财 → 赚币」「RWUSD → 赎回」和全部信息，用 `binanceFinanceExport(tab,'rwusd_redemptions',period,requested)` 与 `web-sync --rwusd-redemptions <原件>` 绑定净额、手续费及到账信息。主账户资金流水证实赎回扣份和实际收款后按各自时点入账。到账的 USDC 才纳入两币合计。[币安 RWUSD 赎回条款](https://www.binance.com/en/support/faq/detail/62626eed1296460eaa5c0f8e70085389)

定投以组合内的组别和政策日期关联已采用的建议，使用“组标识-YYYY-MM-DD”。可用交易原件的客户订单号关联，也可由操作记录中 monthly/<交易号> 的 recommendation 明确关联。实际扣款已进入余额时按该用途冲减当期预留。到期正式建议仍待扣的部分跨月保留。提前规划的未来日期只预留一次。

当日下载文件可能尚未包含已在实时历史页出现的成交；申请时间只记录文件申请，不能代替余额勾稽。新旧总量须用区间内净买卖、费用、收益和外部流入流出核对，无法解释的差额保持待核并保留原成本。普通现货与 LD 理财组件变化均传递到数量状态；组件不是全账户总量，不能把新组件加到旧总量。部分范围的变化使旧总量失效时，保留原数量与各观察时点，刷新完整总览后再恢复总量结论。

机器人当日尾段从主账户“交易机器人订单 → 历史成交 → 现货交易”读取全部基础币、报价币和方向，查询覆盖缺口的日期并用 `binanceBotHistory(tab)` 翻完全部页，以 `bot_history` 随原 `web-sync` 同步。与下载原件同一成交按规范化字段和同秒出现次数核重，不能用代理子账户代替。定投当日尾段同样读取 `binanceRecurringOrders`；两腿缺一不能重建现金。
