# 主账户登录窗口对账

主账户网页和获准连接器负责同步原始观察。日常配置在公开研判冻结后统一读取已绑定的 Docker 账本版本。网页同步独立于定时研判。用户周期性登录、有可用桌面会话或提出对账时，沿该主账户做一次回补。访问失效直接保留上次已核时点。聊天可提示核对，余额、可用资金、开仓成本、成交和实际仓位均取账户原件。

1. 从当前节点执行 `btc-core web-sync --status` 查看已覆盖的半开时间区间、缺口和上次成功时间。首次取下载中心允许的历史窗，老于该窗口的历史保留未覆盖。后续按 U 本位、币本位各自的首个缺口或上次覆盖终点所在日期开始，按网页允许的跨度分窗，包含交界日。已有原件和同一范围的已生成文件可以复用。单独采资产或仓位时可直接运行 `btc-core web-sync`。
2. 在用户已登录的桌面浏览器打开主账户总览、钱包总览和两个合约产品各自的仓位页。用当前发布 [网页读取程序](../scripts/binance_web_capture.js) 的函数在原生 CUA 工具中读取网页。代码来自本机固定发布文件。用 `binanceIdentity(dashboard)` 取得当前身份，`binanceOverview(wallet)` 取得以美元计值的资产及钱包分项，`binancePositions(futures)` 分别在 U 本位交易页和币本位交易页读取各产品所有当前仓位。“隐藏其他合约”须为未勾选。需要时在普通网页界面切换数量到原币。只展开资产、仓位和历史明细。美元显示读取结束后恢复原币种。单个页面失效仍提交其他已完成范围。无有效登录就结束本次网页读取，日常决策继续。
3. 打开币安数据下载中心，选择 U 本位的交易历史、订单历史及持仓历史。先选产品类型，再选择需要的日期、页面时区、CSV，核对生成行的日期。按币本位重复上述读取。首次渲染的钱包行数可能少于实际资产数，读取程序会沿滚动区域加载到末行。用币安的下载按钮取回各产品对应的原始 CSV 或 ZIP。原件仅留在本机。持仓历史提供仓位周期及结算口径，委托只用于关联成交。写入前在下载中心核对所选文件对应的类型、日期范围和账户。
4. 运行 `btc-core web-sync --trades "<原始成交文件>" --orders "<对应委托文件>" --positions "<对应持仓文件>"`。后两项按当前可读的原件提供。用同一桌面浏览器打开命令给出的一次性本机地址。保持网页读取结果在 CUA 变量内，直接提交本机接收页。不得把聊天正文、报告、手抄数值或自行重建的导出文件作为输入。
5. 例如 `const tr = await binanceExport(downloadTab, "合约 - 交易历史", period, requested, product)`。period 和 requested 分别取所选生成行的日期区间与申请时间，product 取生成时选中的 USD-M 或 COIN-M。两个产品的行标签可以完全相同，使用申请时间定位原件。对已下载的订单历史和持仓历史分别调用同一函数，保存为 orders 和 cycles。以 `download = {...tr, as_of:new Date().toISOString(), exports:{orders,cycles}}` 加入同批事实。按成功读取的页面运行 `await binanceSave(receiver, dashboard, identity, {overview, positions, download})`。该函数重新核对 UID。没有对应原件就省略该数据项。有额外已核对的持仓历史卡片可保留网页显示值，同币安导出的结算盈亏分别登记。
6. 主机逐项显示 Docker 导入结果。服务暂时不可达时以 `btc-core web-sync --resume <原回执摘要>` 接续。返回状态为已导入后用 `--status` 核对覆盖区间。已入库成交按币安交易 ID 去重。当前仓位、逐笔成交、闭合周期和账户策略各自有来源与时点。

U 本位线性合约的闭合周期使用币安原始成交 ID、汇总平仓量、平均平仓价和结算盈亏对账。混合多空时只有唯一且经逐笔盈亏复算的结果进入该周期。其余成交保留原件和未归属状态。网页显示盈亏和导出的结算盈亏按各自字段保存。[币安持仓历史](https://www.binance.com/en/support/faq/detail/7a2887232b144523b3ba9bde5f8c641d) [币安 U 本位盈亏计算](https://www.binance.com/en-IN/support/faq/detail/360036498511)

币本位仓位数量以张计，盈亏按对应保证金币种记录。非空币本位导出用币安公开合约规格中的合约面值核算，缺少规格时保留真实成交和待核范围。币安导出明确写明没有符合条件的数据时，按已登录主账户、文件名称中的生成时间和所选产品登记该窗口零笔成交。当前仓位另从该产品仓位页核对。[币安合约盈亏口径](https://www.binance.com/en-ZA/support/faq/detail/3a55a23768cb416fb404f06ffedde4b2)

钱包总览按资产表头对应列读取资产价格、成本价和浮动盈亏，保留显示货币和时点。登录的理财账户选中“活期”后用 binanceFlexible(tab) 读取有赎回入口的 USDC、USDT 本金。在同一主账户身份下用 binanceSave 提交 {overview,flexible}，分别回读入库结果。

已有补仓建议需要对账时，读取实际原币扣款或原币理财确认到账日期的币安单笔资金明细。用 binanceCashDetail(tab,detail,fields) 读取可见的原始详情，按 cash_activity 一起导入。fields 为 reference（完整交易号）、kind（SPEND 或 MATURITY）、currency、quantity、asset、settles_at、time_text，页面另列时区时给 display_offset。客户自定义单号可用 recommendation。其他交易号的用途只有在操作记录明确列出该号和建议 ID 时才能由现有 facts.project 的 OPERATIONS 对象 topup/<交易号> 关联。股票美元成交额与稳定币实际扣款各按其凭据入库。未取得扣款与用途关联时保留原占用。定期资金须有本息之外可确认的同币本金、到账日和已确认赎回状态，撤销时同步同一笔原记录。
