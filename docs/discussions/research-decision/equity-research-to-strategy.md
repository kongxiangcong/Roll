# 个股深度研究如何进入策略验收

## 一手资料

CFA Institute 的个股研究指南要求分析者说明公司靠什么赚钱、哪些因素改变收入与成本，以及财报附注如何影响对盈利质量的判断。投资逻辑还要联系价格来写：当前估值隐含了哪些预期，什么变化可能促使市场重新定价，哪些行业或公司风险会动摇判断。对周期企业，指南特别提醒要检查自己是否从周期高点或低点外推盈利。[《Equity Research Report Essentials》](https://www.cfainstitute.org/sites/default/files/-/media/documents/support/research-challenge/challenge/rc-equity-research-report-essentials.pdf)

CFA Institute 的回测教材把待检验对象落实为一组能在历史上逐期执行的规则。研究者说明假设和目标，确定如何建仓和调仓，按规则跟踪收益与风险。回测要防止使用当时还看不到的资料，也要评估规则在不同市场环境下的表现。[《Backtesting & Simulation》](https://www.cfainstitute.org/insights/professional-learning/refresher-readings/2026/backtesting-and-simulation)

## 对 Roll 的产品推论

以铜企为例，初看可能留下一个问题：“铜价上涨能否改善这家公司的利润？”深研可以拆开自有矿和外购原料冶炼业务，对照分部披露、销量和成本，再判断利润对铜价的敏感性，以及当前估值已反映多少改善。若现有披露不足以区分两块业务的贡献，研究档案可以记录证据缺口，并标出下一次应检查的披露。若证据够用，记录投资假设、反证条件和有效期，由研究者发布。[研究档案与投资假设的定义](../../../GLOSSARY.md) · [ADR 0006](../../adr/0006-roll-orchestrates-research-and-decisions.md)

当研究者进一步提出“满足哪些可观测条件时入场、持有多少、何时退出”，才形成候选策略规格。验收前固定规则和实验协议，在保留样本上按约定费用与基准比较收益和风险。已有准入策略若覆盖该标的及适用条件，可以引用已发布研究档案；盘后计划还要结合当日数据、账户和风险预算裁决。[实验与策略准入的定义](../../../GLOSSARY.md) · [ADR 0006](../../adr/0006-roll-orchestrates-research-and-decisions.md)
