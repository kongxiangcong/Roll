# Roll 外部数据缺口的发布方核验

核验日为 2026-12-05。下表的“样本”表示在发布页面读到了带日期的实际值，“文档”表示发布方说明了字段或下载入口。这两类证据均须再经过 Roll 实际采集、落库和快照读取，才能计入同步覆盖。本次未使用付费调用额度。

| 需求 | 外部证据 | 缺口和接入判断 |
|---|---|---|
| 美国十年期收益率、人民币兑美元 | 样本：DGS10 于 12 月 3 日为 5.08%，DEXCHUS 于 11 月 23 日为每美元 6.6643 元人民币。 | 现有 `public_long.collect_fred` 已请求 `graph/fredgraph.csv`。分别保留 H.15 和 H.10 的公布时刻，后者为纽约午间口径；交易日空值不应前填为新观测。[DGS10](https://fred.stlouisfed.org/series/DGS10) · [DEXCHUS](https://fred.stlouisfed.org/series/DEXCHUS) |
| 中国内地报纸 EPU、TPU | 样本：FRED 所列 2026 年 10 月读数分别为 299.01299 和 233.85095，页面列出的更新时间在 11 月。 | 现有 `FRED_SERIES` 已指定两个代码。FRED 和作者同一指数的两个分发渠道只能算一个原始来源。其他作者以美国报刊建立的 TPU 需要单独登记。[EPU](https://fred.stlouisfed.org/series/CHNMAINLANDEPU) · [TPU](https://fred.stlouisfed.org/series/CHNMAINLANDTPU) · [另一 TPU 的定义](https://www.matteoiacoviello.com/tpu.htm) |
| GPR | 作者页列出月频、日频数据及历史发布版本。现代和长历史版本的报纸样本不同。 | 可下载后提取指定列。先与既有连接器值逐日核对版本、地域和频率，严格回放依赖当时已发布的数据版本。[作者数据说明和下载入口](https://www.matteoiacoviello.com/gpr.htm) |
| 现货铜价 | 样本：国家统计局 2026 年 11 月中旬与下旬表格中的 1# 电解铜分别为 107,780.7 和 96,643.3 元/吨。 | 旬度报告内嵌表格，产品、规格、单位、期间、本期价格须一起定位。`public_macro.collect_copper` 已有入口。期末和网页披露时间分别存储，日线研究引用最近已披露一期。[中旬](https://www.stats.gov.cn/sj/zxfbhjd/202611/t20261123_1965935.html) · [下旬](https://www.stats.gov.cn/sj/zxfbhjd/202612/t20261203_1966001.html) |
| 融资参与 | 上交所支持证券、日期检索和下载，列明融资买入额的元单位及明细证券范围。 | `public_short` 已接 `queryMargin.do`。分子按池内证券和交易日取融资买入，分母取同池同日成交额。缺证券、未发布、请求被拒分别记录；扩展到深市/北交所需各市场明细。[上交所两融明细](https://www.sse.com.cn/market/othersdata/margin/detail/index.shtml) |
| 全市场上涨、下跌、平盘家数 | Tushare 文档给出按交易日请求的 `daily_basic.limit_status`，可分组得到涨跌平，单次最多 6,000 行，有积分要求。该字段于 2026 年 8 月列入更新记录。 | 有条件可**聚合**。需先约定沪深或沪深京，逐日与当时上市名单对齐停牌、退市、新股及漏行。字段引入日期不证明历史已回补；早期可用逐证券日线涨幅/除权参考价重算，并验证特殊交易日。此次未取得跨三市全历史同口径的直接发布接口。[每日指标](https://tushare.pro/document/2?doc_id=32) · [变更记录](https://tushare.pro/document/1?doc_id=9) · [深市日度概况](https://www.szse.cn/market/stock/situation/daily/index.html) |
| 股指期货基差 | Tushare 文档列有 `fut_basic`、`fut_daily`、中金所合约后缀及权限。中金所日统计样例 CSV 本次网页工具未读到。在中证资料中确认 H30401 为沪深 300 样本现金股息的点数指标。 | 已确定合约、到期日、同日同刻现货和期货报价后可算原始基差。当前消费者还要求到期前**预计分红点数**；H30401 可对照已发生股息，将后来实现的分红回填会泄漏未来。独立保留原始与扣息指标，预计分红无法取得时只产出前者。[期货数据接口](https://tushare.pro/document/2?doc_id=134) · [中证股息点定义](https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/H30401factsheet.pdf) |
| 沪深 300 整体 PE、PB、ROE，等权或剔金融 PE，价格与盈利分量 | 中证单期事实表含整体滚动 PE、PB；代码现取中证 `index-perf` 的 `data[].peg`。Tushare 提供指数成分权重和个股日度估值。 | 指数日线已有收盘，可先映射相应价格指数点位。同一调整股本/权重、利润期与估值口径确认后，再判断能否以点位/PE导出**隐含**盈利；这不提供独立报表盈利证据。单期 PB 无法证明历史完整，PB/PE 仅在权益、利润分母可比时才可解释为 ROE。自算等权/剔金融须冻结当期成分、行业、纳入亏损股规则和权重，按换样生效日处理；月度权重仍可能缺月内调整。[中证单期事实表](https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/000300factsheet.pdf) · [成分权重](https://tushare.pro/document/2?doc_id=96) · [个股估值](https://tushare.pro/document/2?doc_id=32) |
| 政策措施、对象、发布日期和生效时间 | 国务院库按国发/部门、日期等分类索引公开文件。 | 检索结果定位原文或附件，抽取条款、适用对象、生效日、发文机关及原文段落。文书成文、发布、生效应分列；没有明确生效日期的条款保留待核验。网页检索可访问尚不足以确认旧报告写的内部搜索 JSON 路由可稳定批取。[政策文件库](https://sousuo.www.gov.cn/zcwjk/) · [检索](https://sousuo.www.gov.cn/zcwjk/policyRetrieval) |
| 报表、披露与主营分部 | 扶摇文档列出单股及批量利润表、资产负债表、现金流量表；可按报告期间查询合并报表，空值表示当期未披露。 | 已有扶摇凭据路线可优先试采。展开记录后保留证券、报告期、报表类型、金额或每股单位及公告证据。单季/累计期间、重述版本需要明确。三表覆盖不到的主营分部须读发行人附注，保留页码、表头和分部定义。独立披露时点和原始公告版本仍须核对。[扶摇财报字段契约](https://github.com/Hithink-Tech-Org/Financial-API/blob/main/docs/api/a-share/financials.md) |

## 对清理层的要求

1. 收据分别登记访问结果、业务码、明确的空期、停牌、样本范围、字段覆盖以及计算输入覆盖。来源存在但本机接口不可读时，展示最近成功期间和失败原因。
2. 对多层 JSON、工作簿、HTML 表格和政策附件保留原始定位、单位、期间、发布时点、取得时点与修订标识；派生量另存输入键、输入版本和算法口径。计算结果可以重建时，仅需版本化输入及计算契约即可检验复现。
3. 对固定银行池、全 A、基金篮子等保留成分有效期、应有分母和实到分母。跨源冲突同时报告两边的原值、单位与差额，优先级选择不能代替口径检验。
