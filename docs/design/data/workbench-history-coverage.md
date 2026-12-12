# 工作台历史覆盖核查

2026-12-07，观察交易日为 2026-12-04。核查使用本机 SQLite 一致性副本，初始观察水位 89352。下文的 ETF 历史均指固定 35 只对照篮子，按成员在观察日的有效归属计算。披露规则池另有独立的历史归属。[篮子清单](../../../backend/src/roll/v3/fixed_etf_basket_v1.json) · [读取实现](../../../backend/src/roll/v3/etf_history.py)

## 行业的第 21 个收盘点

按 `industry_index` 一级身份关联 `daily_bar`，按标的和交易日去重，2026-11-06 至 12-04 的 31 个行业各有 21 个含正收盘价的交易日。原先行业报告只向前端给出 20 个点。本地数据足以把 20 日收益的起点移到 11-06，无需购买数据。计算超额时基准须在同一对端点有收盘。量比还要检验成交额字段及其单位。[行业报告](../../../backend/src/roll/v3/industry.py)

| 来源 | 可用字段与口径 | 历史范围、频率 | 访问条件与核查结果 |
|---|---|---|---|
| [申万指数发布日线](https://www.swsresearch.com/institute-sw/api/index_publish/trend/?swindexcode=801055&period=DAY) | 指数点位、成交量、成交额。原始 `bargainsum` 按亿元处理，供同一行业自身量能对比。 | 日频。本库覆盖 2020-01-02 至 2026-12-04 的若干行业日线；各行业和字段覆盖有差异。发布方未核实全量起始日及更新时间。 | 原适配器无需 token。此次对 801010 的在线 TLS 校验报证书过期；在线返回未测试成功。已有原表与本机库可复核。 |
| [申万指数分析日报](https://www.swsresearch.com/institute-sw/api/index_analysis/index_analysis_report/) | 本仓库降级路径只接收收盘价。对 801055.SI 按每日最大 seq 统计，1666 天中有 118 天缺成交额，即使有收盘也要留出量能缺口。 | 日频，样本缺成交额主要落在 2026-06-08 至 12-03。更早的统一覆盖未测试。 | 原适配器无需 token。仅依赖日线收益时可使用；依赖成交额的结论应阻断。[字段映射](../../../backend/src/roll/v3/industry_sources.py) |
| [Investoday 行业历史日行情](https://std.investoday.net/apidocs/api-reference/行业历史日行情/行业历史日行情) | 申万分类匹配后按代码、日期和 OHLC 核对，成交额以元入库，除以一亿可与同一行业的申万亿元序列对齐。 | 日频；本库见 31 个行业，样本日期落于 2022-03-03 至 2026-12-04，合计 17 个不同日期。端点允许的起始日期不保证每一行业均有数据。 | 需 API key、受供应商授权和预算限制，此次没有消费。具体单价和本账户可访问的全量期限未测试。[既有核查](investoday-integration.md) |

## ETF 分组历史与最新交易日

用日报的 `groups[].index_code` 查询 `GET /api/market/etf/history?trade_date=2026-12-04&index_code=000300`。响应 `days[]` 逐日包含 `flow_status`、`valid_count`、`expected_count`、`flow_cny`。13 个代码均保留前导零；`000300.SH` 是行情证券代码，实测作分组参数返回 HTTP 400「所选指数或基金不在篮子内」。[HTTP 路由](../../../backend/src/roll/v3/web.py) · [分组选择及汇总](../../../backend/src/roll/v3/etf_basket.py)

1. 补采前，13 个分组各有 23 个完整日，覆盖 11-03 至 12-03。全篮子相同。
2. 从两个交易所取得 12-04 的 21 只沪市、14 只深市基金份额，核对返回所属日、原始单位、代码和非负值。在隔离副本追加后当日可算 32/35。159922.SZ、510050.SH、510230.SH 另缺单位净值。
3. 从已有扶摇适配器取得三只基金的 12-04 单位净值，隔离副本中对 13 组逐一请求历史 API，均为 HTTP 200，各返回 242 天，24 天完整。用同一批 38 条原生观察项追加到主库，水位 89390；复算当日 35/35，净申赎估算额 **203.1535243 亿元**。估算使用当日单位净值乘以相邻交易日经折算处理的份额变动。[观察项校验](../../../backend/src/roll/v3/etf_observations.py) · [净申赎计算](../../../backend/src/roll/v3/etf.py)
4. **剩余 218 个缺日**覆盖 2025-12-05 至 2026-11-02。对这段区间的首日取两只基金作可得性抽查（下表），未逐日补采。已有 24 日可支撑原型当日、5 日和 18 日的分组趋势；跨入缺日的总额留空。后续可用现有 `roll market etf sync` 按至多 32 自然日分段，先取窗口起点前一交易日的份额，逐基金验证后复算。来源修订和取得时间按现有追加式契约保留。[同步入口](../../../backend/src/roll/v3/etf_cli.py) · [采集与失败处理](../../../backend/src/roll/v3/etf_sources.py)

| 来源 | 能取得什么 | 实测历史与频率 | Token、费用与限制 |
|---|---|---|---|
| [上交所 ETF 规模](https://www.sse.com.cn/market/funddata/volumn/etfvolumn/) | 日终清算后 ETF 总份额，`TOT_VOL` 万份乘一万。 | 逐交易日。实取 510300 在 2025-12-05 为 90,042,787,700 份、2026-12-04 为 57,934,387,700 份。两日之间的全篮子历史在线覆盖未测试。 | 公开查询，无 token，此次无付费调用；按统计日匹配证券。 |
| [深交所 ETF 基金规模](https://www.szse.cn/market/fund/volume/etf/index.html) | 交易所 XLSX 的基金代码、日期、基金规模（份）。 | 逐交易日。实取 159915 在 2025-12-05 为 31,877,454,936 份、2026-12-04 为 58,493,454,936 份。全库最早可查日期未核实。 | 公开下载，无 token，此次无付费调用；处理原表代码尾空格。 |
| [扶摇历史净值](https://github.com/Hithink-Tech-Org/Financial-API/blob/main/docs/api/fund/fund-performance.md) | `nav_type=unit` 的 `unit_nav`，元/份，按净值所属日匹配。 | 日频。2025-12-05 实取 510300 为 4.6974、159915 为 3.0902。本次另补全 12-04 的三个缺值。适配器最长选 5 年区间，各基金实际最早日期未测试。 | 需已有扶摇 key；没有使用按次预算的 Investoday。账户套餐价格及 SLA 未核实。 |
| [Tushare ETF 份额规模](https://tushare.pro/document/2?doc_id=408) | 总份额（万份）与单位净值（需指定 `nav` 字段）。 | 文档示例含 2025 年日频记录，发布方说明分批更新。35 只基金的共同起点和缺日未测试。 | 需 token 与 8000 积分；未调用。 |
| [基金管理人定期报告示例](https://fund.chinaamc.com/front/front/file/preview/3c1b51a3b01f438ba4015f100b980779/%E4%B8%8A%E8%AF%8150%E4%BA%A4%E6%98%93%E5%9E%8B%E5%BC%80%E6%94%BE%E5%BC%8F%E6%8C%87%E6%95%B0%E8%AF%81%E5%88%B8%E6%8A%95%E8%B5%84%E5%9F%BA%E9%87%912026%E5%B9%B4%E7%AC%AC3%E5%AD%A3%E5%BA%A6%E6%8A%A5%E5%91%8A.pdf) | 季末份额和净值可作特定日期对照。 | 示例为 2026 年三季报；单份季报不能补日频序列。 | 公告公开；未核实覆盖 35 只 ETF 的统一免费日历史接口。 |

中证 `indicator.xls` 和乐咕 PE/PB 提供估值指标，无法补这两个缺口；此次没有重新下载中证工作簿。Wind EDB 可用余额依任务说明已耗尽，字段、历史、更新频率及新订价均未测试。[乐咕指数指标](https://www.legulegu.com/stockdata/indices) · [已有 ETF 来源交叉核查](broad-etf-flow-review.md)
