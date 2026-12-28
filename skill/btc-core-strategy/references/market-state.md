# 独立市场判断与当前分歧

共同定义、当时可知证据、判断生命周期与分层验收统一按[判断生命周期与术语契约](decision-lifecycle.md)；本文件承接其对应阶段，不另设相冲突术语或固定指标阈值。

持续识别当前周期的主因果链，并检验它在本轮是否仍主导：原论点与机制、决定性事实及价格结构效果、重要反证的裁决、现价参与价值、个人取舍依次衔接。证据权重由因果和定价影响决定，不由新鲜度、风险字段或短涨跌决定；主线、噪音归属和识别条件均须随真实数据重新判断，不固定宏观、净需求、ETF或指标表。突破后的动能变化、费率等只是可选线索，不能单信号机械判反转。原论点受到独立持续反证时解释为何削弱、失效或让位；条件新增、修改及退休保留本轮依据和原因，不事后换标准。

当前周期按框架识别为中性、向上或向下；观察窗口和有效期限不代替周期答案。当前状态、有界未来竞争路径、公开现价价值及策略适用性分别按[价值背离与时间优势](core-strategy.md#价值背离与时间优势)形成；同尺度更有支持的路径及真实竞争路径、相对把握、机制及反证由既有structure/basis/forward和市场正文承载，不另设自评字段。有限反馈核验仍有效结果并说明具体未完成范围，核心遗漏沿原研究补评，不机械每小时全量重研。按[动量枯竭与反向趋势](core-strategy.md#动量枯竭与反向趋势)分别核验原方向推动力的衰减和相反趋势的延续，双向适用。既有horizons、reversal、conflicts与next_check承载实际依据、相较上次变化、确认程度及下一鉴别条件，不增加状态机或指标门槛；未知具体到缺失判断，不填成中性。

先按[当前市场采用](hourly-operations.md#市场采用)独立形成市场、产品及估值判断，再核组合传导。

## 输入与判断边界

市场输入的adopted_research保留原实际采纳的论证、截止时间和身份，previous_market_observation保留最新后继判断；它们的证据角色不同，均需重新核验，不将小时覆盖当作正式主论点已更新。changes_since_deep与applicability_review解释本次决定性证据如何支持、削弱或替代原主线及识别条件，实质变化沿原研究审阅采纳。

市场只接受公开原件、独立经济机制和适用范围内的事实。沿[有效判断](effective-decisions.md)明确最强反例及后续时窗。

模型按问题选择识别渠道、分析周期和证据。跨市场、同向交易是渠道示例，不是必查项目。支持与冲突信号须在研判阶段完成取舍，明确主导方向、理由及反证的实际影响，遵守[研判与报告的职责边界](mobile-report.md#研判与报告的职责边界)；不能将信号并列作为综合结果。关联证据、同源镜像或重叠窗口不重复计为独立支持。短周期转向、波段变化和较大周期反转分别判断。局部共振可以成立而较大周期仍未知；短期风险无需等待较大周期反转才报告。

每轮先从当前公开证据独立判断，再检验此前判断得到支持、削弱、否定还是仍未知，再主动发现新增重要信息。不能只读取上一条摘要；读取正式基线及其后有效观察保留的状态、反证和下一鉴别条件。市场材料同时承接已采纳研究中真正独立冻结的完整 market_report，核验未在手机显示的重要市场条件；程序先核对它与当前正式市场字段及正文前缀一致，不从混合正文猜测拆分。时间更新、评级或仓位未变不决定报告必要性。

## 正式市场结果

按当前可验证的主要路径、最强反例、现价要求和投资期限说明可确认与仍有分歧的部分。
## 分歧区

优先从近期成交、买卖力量和价格反应的累积形成上下沿，未触价也可提出有依据的候选。4 小时只是观察窗口示例，模型按证据选择窗口；数据窗口与未来适用周期分别说明。不能将窗口最高/最低价机械当作边界，也不能先选历史极值再补理由。然后检查历史区域是否仍有解释力；旧记录可被否定，不能默认有效。主要分歧区、内部短线关口、历史结构锚和建议价位分别表达，建议价位仍归 recommendations。内部关口穿越不自动成为整体越界或中期反转。没有真实公开订单簿证据，不把已成交买卖力量说成未成交挂单。

新建或修正的区域使用 `role=MAIN_DISPUTE/INTERNAL_LEVEL/HISTORICAL_ANCHOR` 和 `boundary_review={revision:2,lower,upper,prior_zone_assessment}`。每侧为 `{formation,validation,evidence_window:{start,end},identified_at,tested_at,horizon,basis,refs,next_check}`。formation 分为 RECENT_INFERENCE（近期推断待验证）、RECENT_TESTED（近期触价反应）、HISTORICAL_REFERENCE（历史参考）和 UNKNOWN；validation 为 UNTESTED、SUPPORTED、INVALIDATED 或 UNKNOWN。未验证推断的 tested_at=null，不能声称已获触价支持；已测试侧保存真实反应时间。identified_at 保存实际首次分析识别时间，后续累积更新不重置历史。分析可以在冻结证据截止后完成，识别时间不得为适配证据时钟而倒填；回放形成的新判断明确不是当时已有预测。数据窗口及触价反应时间必须不晚于 as_of，as_of 不晚于证据截止。原始窗口、未来适用周期和实际识别/登记时间各有归属。

每侧独立维护，证据不足保持该侧 area 值 null、formation/validation=UNKNOWN，不借历史价格补齐。失效、迁移或重新激活要解释新证据和下一鉴别条件；历史来源不能只因价格接近而改称近期推断。`prior_zone_assessment` 说明旧区域为何保留、否定或调整。历史冻结记录（包括旧 `{observed_at,basis,refs}`）按原格式读取，不补造当时未知的证据。85.5k、85.6k 以及其他纠偏数字均只作为案例，不成为固定边界。

`dispute_zones` 是独立项目列表，可为空；不强迫模型制造区域。每项字段：

`id, market, quote_unit, area, horizon, as_of, status, state, breakout, long_risk, short_risk, response, conflicts, change_reason, next_check, retirement_reason, supersedes, refs, counter_refs`。

- area 为 `{lower,upper,label}`，每侧独立已知或 null；quote_unit 使用该市场实际单位。稳定 id 跨轮次沿用，不能每次换名。
- status 为 ACTIVE 或 RETIRED；state 只写形成后的当前争夺状态。形成依据保留内部 refs，不进入报告叙事。
- breakout 为 `{direction,stage,assessment}`。direction 为 UP、DOWN、NONE、UNKNOWN；stage 为 CONTESTED、SIGNS、INITIAL_BREAK、CONFIRMED、FAILED、UNKNOWN。这些是模型评估状态，不是程序规定必须逐级经过的路径。
- long_risk、short_risk 分别写双方不利路径；response 给公开市场的交易风险应对，不含个人金额。价格穿越、放量、突破确认、趋势反转和可交易性不能相互自动推出；实际成交与承接可以支持，也可以削弱突破解释。
- next_check 给下一鉴别条件；change_reason 说明本轮支持、削弱、否定、延伸、失败、重回争夺或未知如何改变此前判断。重要突破迹象即可报告，不等完全确认。
- 活跃区域必须接续。修改范围说明原因；退出填 retirement_reason；被替代时新区 supersedes 引用旧 id，旧项显式 RETIRED。后续轮次可省略已明确退出项，有效基线仍按 id 承接此前退休记录；省略不擦除可供后续纠正引用的历史身份，也不使正式旧版 ACTIVE 复活。

## 小时与研究入口
公开入口用 `trading.open`、`trading.public`、`trading.market`。问题有具体决策影响和关闭时间才登记 `trading.research`，条件关闭后不回放或续期。
