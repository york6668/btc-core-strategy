# Docker 持续分析

沿[有效判断](effective-decisions.md)和[主任务](../../../tasks/hourly.md)工作。当前状态、必要的后续验证、实际送达和真实账户分开。

本契约覆盖当前全部研究资产与个人组合；领域用于区分业务语义，不是固定研究清单。方法由本仓库维护，服务只保存方法版本，不解析 Markdown 生成交易规则。部署与恢复见仓库 `service/README.md`。

## 每轮接续
`trading.open` 使用 `view=work` 读取当前判断所需的原件，按 changes.key 用 view=brief 精取剩余字段。按变动字段和期限读取必要原值。先独立冻结公开市场，再调用 `trading.personal` 核账户与政策。`trading.source` 以准确摘要批量读取仍有效的原件。
`btc-core data` 和项目 MCP 与正式交易入口使用同一服务。分析查询仅开放有效范围。旧版本若仍有在途操作或确切义务，仅能在相应核验路径处理。
卖竭沿[卖竭分析方法](seller-exhaustion.md)进入当前研究和持续对象：从冻结 raw_ref 核对日值、三路原料、获知时间与修订，结合现货需求、价格结构、原论点和反证记录采用、未采用或证据不足的理由及下一验证条件。三路原料来自同一来源族，不算三个独立核验；维持 UNTRUSTED_LEAD 与 analysis_eligible=false。以 prices.products 发现 method/来源身份后用 prices.query 的 as_of 查询当时已知版本，不以今天的历史修订替换过去判断。指标变化本身不触发深评或报告，实质影响判断时才在正常报告解释。
## 生命周期与验收
正式判断、明细、行情、报告、运行草稿和临时材料按[版本、缓存和退出](effective-decisions.md#版本缓存和退出)处理。无界复评、固定历史留存和全量旧材料重读退出。按[运行维护](runtime-maintenance.md)看实际删除、恢复、维护和业务消费。
