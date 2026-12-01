# Roll 工作台重构交接 · 索引

给 agy 附上本文件和[背景与现状](background.md)。只传一份时选背景文档，其末尾已有可直接交给 Claude Opus 5.5（medium）的任务说明。本索引中的链接需在 Roll 仓库内打开。若 agy 使用纯 Git checkout，先核对前向准备相关的工作树差异，尤其是新增的 `forward-review.js`。

## 先确定文档的适用范围

| 要解决的疑问 | 优先读取 |
| --- | --- |
| 名词与工程约束 | [根词汇表](../../../GLOSSARY.md) 区分研究结果、研究档案、账户和影子；[v3 规格](../architecture/roll_v3_trading_pipeline_spec.md) 给出交易流程及里程碑。 |
| 谁可读账户、谁可写生产依据 | [ADR 0005](../../adr/0005-external-research-and-deterministic-admission.md) 的人工发布、独立准入和确定性裁决仍适用；[ADR 0006](../../adr/0006-roll-orchestrates-research-and-decisions.md) 将研究调用方向改为 Roll 发起。 |
| 当时能看到什么、是否须每天在线 | [ADR 0004](../../adr/0004-reconstructed-price-volume-research.md) 解释严格历史与重建；[ADR 0002](../../adr/0002-on-demand-analysis-and-coverage.md) 解释按需分析和真实前向缺日。 |
| 既有界面为何这样设计 | [工作台产品讨论稿](../roll-workbench-product.md) 给出观察、方案跟踪、持仓与退出的业务语义；[走查记录](../roll-workbench-walkthrough.md) 给出历史演练、跨页返回和验收示例。两份材料记录上一轮设计。 |
| 新流程从哪里叠加进来 | [按需研究设计](../roll-research-pipeline-design.md)、[研究任务与开发实验设计目录](../roll-v3-research-pipeline/README.md)、[阶段 B 公告与决策](../../../.scratch/roll-decision-orchestration-stageB/spec.md)、[阶段 C 个人财务、策略与提案](../../../.scratch/roll-decision-capabilities-stageC/spec.md)、[阶段 D 数据与前向](../../../.scratch/roll-sources-resilience-stageD/spec.md)。规格描述意图，实际入口见下表。 |
| 运行命令与现场核验进度 | [根 README](../../../README.md) 给出 v3 CLI；[前向生产准备清单](../../../.scratch/roll-forward-production-readiness/spec.md) 和[目标环境核验记录](../../../.scratch/roll-forward-production-readiness/issues/05-target-smoke.md) 区分隔离库演练与真实运行。 |
| 哪些旧资料易误读 | [早期工程路线](../../adr/0001-default-engineering-route.md) 中 React 等历史描述须结合 v3 适用说明；[旧数据能力清单](../data/roll-data-capabilities.md) 自述基线是 v2.1，含目标接口；[ADR 0003](../../adr/0003-automated-validation-review.md) 的模型技术审阅门禁已被取代。 |

## 按问题找代码和行为证据

下表的测试是可读的场景与断言。浏览器测试、可控时钟的临时账本和真实环境签收各自证明不同的事情。

| 想核实什么 | 首读入口与关键交接 | 代表性测试 |
| --- | --- | --- |
| 页面有哪些，选择状态放在哪里 | 从 parseHash、renderOverview、renderDecision、renderLab 查默认标的、账本、登记深链、组件复用与返回状态。 [index.html](../../../backend/src/roll/v3/workbench/index.html)、[workbench.js](../../../backend/src/roll/v3/workbench/workbench.js)、[web.py](../../../backend/src/roll/v3/web.py) | [test_v3_workbench_review_navigation](../../../backend/tests/test_v3_workbench_review_navigation.py) |
| CLI、API、存储如何装配 | 从 create_app 查各路由、后台执行器、启动恢复与静态资源；database 支持跨模块共用事务。 [cli.py](../../../backend/src/roll/v3/cli.py)、[web.py](../../../backend/src/roll/v3/web.py)、[storage.py](../../../backend/src/roll/v3/storage.py) | [test_v3_workbench](../../../backend/tests/test_v3_workbench.py) |
| 观测版本、用途与缺口 | 从冻结与 snapshot 读取查来源版本、截止时点和可用性，区分缺失与冲突。 [market.py](../../../backend/src/roll/v3/market.py)、[market_sources.py](../../../backend/src/roll/v3/market_sources.py)、[research_availability.py](../../../backend/src/roll/v3/research_availability.py)、[research_gaps.py](../../../backend/src/roll/v3/research_gaps.py) | [test_v3_market](../../../backend/tests/test_v3_market.py)、[test_pipeline_visibility](../../../backend/tests/test_pipeline_visibility.py) |
| 统一同步与部分失败 | 查公开 provider 的装配、采集范围、分层状态和回执重读；慢源适配在 public_macro.py、public_short.py。 [public_research.py](../../../backend/src/roll/v3/public_research.py)、[research_sync.py](../../../backend/src/roll/v3/research_sync.py)、[public_receipts.py](../../../backend/src/roll/v3/public_receipts.py)、[unified-sync.js](../../../backend/src/roll/v3/workbench/unified-sync.js) | [test_pipeline_sync_reports](../../../backend/tests/test_pipeline_sync_reports.py)、[test_workbench_sync_holdings](../../../backend/tests/test_workbench_sync_holdings.py) |
| 宽基、行业与观察池 | 沿报表冻结、行业成分和 build_market_watchlist 查日期、来源、拥有持仓及跟踪的交集。 [etf.py](../../../backend/src/roll/v3/etf.py)、[etf_replay.py](../../../backend/src/roll/v3/etf_replay.py)、[industry.py](../../../backend/src/roll/v3/industry.py)、[watchlist.py](../../../backend/src/roll/v3/watchlist.py)、[overview.py](../../../backend/src/roll/v3/overview.py) | [test_v3_etf_replay](../../../backend/tests/test_v3_etf_replay.py)、[test_v3_workbench_industry](../../../backend/tests/test_v3_workbench_industry.py) |
| 市场三层及个股结果 | 从 ResearchService.run、sync 和 /api/research/results 查固定主题、临时提问、复用、结果回放与显示确认。 [research_pipeline.py](../../../backend/src/roll/v3/research_pipeline.py)、[research_scenarios.py](../../../backend/src/roll/v3/research_scenarios.py)、[research_result_store.py](../../../backend/src/roll/v3/research_result_store.py)、[research_web.py](../../../backend/src/roll/v3/research_web.py) | [test_pipeline_horizons](../../../backend/tests/test_pipeline_horizons.py)、[test_pipeline_stock](../../../backend/tests/test_pipeline_stock.py) |
| 从同步或复盘进入阅读 | 跟踪 request_id、result_id 和 followup_id 如何在同一轮更新中定位结果。 [market-brief.js](../../../backend/src/roll/v3/workbench/market-brief.js)、[stock-card.js](../../../backend/src/roll/v3/workbench/stock-card.js)、[research-history.js](../../../backend/src/roll/v3/workbench/research-history.js)、[research-followups.js](../../../backend/src/roll/v3/workbench/research-followups.js) | [test_workbench_research_history](../../../backend/tests/test_workbench_research_history.py)、[test_workbench_followups](../../../backend/tests/test_workbench_followups.py) |
| 档案任务、执行器与人工发布 | 从固定材料、尝试、重试和补料读到草稿版本与发布；Codex 和 ACP 适配分别在 codex_research.py、acp_research.py。 [research_tasks.py](../../../backend/src/roll/v3/research_tasks.py)、[research_runner.py](../../../backend/src/roll/v3/research_runner.py)、[harness_settings.py](../../../backend/src/roll/v3/harness_settings.py)、[research.py](../../../backend/src/roll/v3/research.py) | [test_v3_research_lifecycle](../../../backend/tests/test_v3_research_lifecycle.py)、[test_v3_research_supplement](../../../backend/tests/test_v3_research_supplement.py) |
| 提案和个人预案怎样生效 | 按 result_id、symbol、book_id 查证据和当前基线；两个字段组可分别保存、预览、确认、丢弃。 [research_proposals.py](../../../backend/src/roll/v3/research_proposals.py)、[research_proposal_fields.py](../../../backend/src/roll/v3/research_proposal_fields.py)、[subjective_plans.py](../../../backend/src/roll/v3/subjective_plans.py)、[proposal-review.js](../../../backend/src/roll/v3/workbench/proposal-review.js) | [test_research_proposals](../../../backend/tests/test_research_proposals.py)、[test_v3_subjective_plans](../../../backend/tests/test_v3_subjective_plans.py) |
| 开发实验和正式回测 | 先查 development_preset 的对照规则，再查 run_experiment、verify_experiment 和开发窗口稳健性。 [development_experiment.py](../../../backend/src/roll/v3/development_experiment.py)、[development_replay.py](../../../backend/src/roll/v3/development_replay.py)、[development_attribution.py](../../../backend/src/roll/v3/development_attribution.py)、[development_archive.py](../../../backend/src/roll/v3/development_archive.py)、[experiment.py](../../../backend/src/roll/v3/experiment.py) | [test_v3_development_attribution](../../../backend/tests/test_v3_development_attribution.py)、[test_v3_experiment](../../../backend/tests/test_v3_experiment.py) |
| 冻结策略与准入 | 直接阅读 windows、evaluation、基准和成本；注册表记录版本及揭示和资格变化。 [default_trend_protocol.json](../../../backend/src/roll/v3/default_trend_protocol.json)、[strategy.py](../../../backend/src/roll/v3/strategy.py)、[strategy_cli.py](../../../backend/src/roll/v3/strategy_cli.py) | [test_v3_strategy](../../../backend/tests/test_v3_strategy.py) |
| 个人财务和资金约束 | 追踪流水→批次和权益→预算→净占用；回到 decision.py 的 uncommitted_cash 与 DrawdownCapacity 的股数约束。 [account.py](../../../backend/src/roll/v3/account.py)、[commitments.py](../../../backend/src/roll/v3/commitments.py)、[drawdown.py](../../../backend/src/roll/v3/drawdown.py)、[portfolio_valuation.py](../../../backend/src/roll/v3/portfolio_valuation.py)、[entitlements.py](../../../backend/src/roll/v3/entitlements.py)、[account-budget.js](../../../backend/src/roll/v3/workbench/account-budget.js) | [test_v3_account](../../../backend/tests/test_v3_account.py)、[test_v3_commitments](../../../backend/tests/test_v3_commitments.py)、[test_v3_workbench_cash_reserve](../../../backend/tests/test_v3_workbench_cash_reserve.py) |
| 独立比较、确认及修订 | 从 generate_plans 到 decide，再看 compare、confirm、recheck 与 replay；比较同一预算下的多个候选。 [plan.py](../../../backend/src/roll/v3/plan.py)、[decision.py](../../../backend/src/roll/v3/decision.py)、[decision_controls.py](../../../backend/src/roll/v3/decision_controls.py)、[plan_revision.py](../../../backend/src/roll/v3/plan_revision.py)、[plan_replay.py](../../../backend/src/roll/v3/plan_replay.py)、[decision-flow.js](../../../backend/src/roll/v3/workbench/decision-flow.js) | [test_v3_plan_revision](../../../backend/tests/test_v3_plan_revision.py)、[test_stage_c_decision_journey](../../../backend/tests/test_stage_c_decision_journey.py) |
| 新公告及迟到结果 | 核对原事项、后续结果、发布版本和当时成交依据分别怎样关联。 [announcement_web.py](../../../backend/src/roll/v3/announcement_web.py)、[review.py](../../../backend/src/roll/v3/review.py)、[announcement-receipts.js](../../../backend/src/roll/v3/workbench/announcement-receipts.js) | [test_stage_b_before_execution](../../../backend/tests/test_stage_b_before_execution.py)、[test_stage_b_late_delivery](../../../backend/tests/test_stage_b_late_delivery.py) |
| 次日执行与前向签收 | 按 registration_id 核对真实回报、开盘材料、影子结算及窗口审计，按 strategy_version 核对证据归属。 [execution.py](../../../backend/src/roll/v3/execution.py)、[review.py](../../../backend/src/roll/v3/review.py)、[forward_window.py](../../../backend/src/roll/v3/forward_window.py)、[forward-review.js](../../../backend/src/roll/v3/workbench/forward-review.js) | [test_v3_execution](../../../backend/tests/test_v3_execution.py)、[test_v3_forward_window](../../../backend/tests/test_v3_forward_window.py)、[test_stage_d_forward_journey](../../../backend/tests/test_stage_d_forward_journey.py) |

## 沿一次操作查 SQLite 记录

下列是排查跨页定位时最有用的表。箭头表示业务上的引用或读取顺序，具体键以对应模块的 DDL 为准。

| 页面上的问题 | 记录与读取语义 |
| --- | --- |
| “刚同步过，为什么仍显示昨天的研判？” | 从 `research_sync_receipt` 的 request_id 找各层 `research_sync_log`；检查 `observation` 和 `data_snapshot` 的时点，再查 `research_result` 与 `research_current`。同步回执、最新一次检查、最新可展示结果可以各有日期。 |
| “这次重试交付的内容发布了吗？” | `research_task` → `research_attempt` → `research_draft` → `research_version`。来自只读结果的提案还可查 `research_proposal_review`；个人预案另有 `subjective_draft` 和 `subjective_version`。 |
| “切换账本会改变什么？” | `watch_tracking` 以 symbol 为主键；持仓、预算和资金占用要按账本查 `trade_log`、`risk_budget`、`account_snapshot`、`plan_reservation` 与 `commitment_event`。同一只股票可同时是观察对象和非本账本持仓。 |
| “为什么今天打开的计划和昨天下单看的不同？” | `comparison_session`、`plan_decision_input`、`plan_revision` 与 `active_plan` 支持比较、修订及活动版本定位。历史页面从 `forward_registration` 引用的 plan_id 起查，实际回报和影子分别见 `forward_event`、`shadow_settlement`。 |
| “这个策略的收益能支持生产使用吗？” | 从 `experiment_run` 的配置、窗口及结果核对 `strategy_version`，查 `strategy_exposure` 的样本揭示、`strategy_event` 的资格事件，再核对前向登记和 `m0b_signoff`。网页的策略列表、报告列表各有独立读取入口。 |

## 从网页路由定位读写边界

以下是交接时工作树里可用的典型路径，便于评估一个页面拆分是否会误改行为。

| 浏览器入口 | 读取和提交的关键接口 |
| --- | --- |
| `#overview`，顶部同步 | `GET /api/overview` 取指定账本摘要；`POST /api/research/sync` 提交同步；`GET /api/research/results` 按 request_id 读回执，按 result_id 重读交付物。 |
| `#market/etf`、`#market/industry`、`#market/watchlist/{symbol}` | `/api/market/dates` 与各主题接口共同提供所选日期的内容；观察池增删排序走 `/api/watchlist` 系列接口。冻结 ETF 报表得到独立的 report_id。 |
| `#lab/{symbol}/stock` 与 `#lab/{symbol}` | 前者由研究卡调用场景研究；后者读取 dossiers、档案任务与指定尝试的草稿。来源提案使用 `/api/research/{symbol}/proposals/{result_id}` 及其 preview、save、confirm 等动作。 |
| `#lab/{symbol}/experiment` | `POST /api/development/tasks` 开发对照、按任务归档；`GET /api/experiments/{reference}` 读正式报告；`GET /api/strategies/{symbol}` 另读注册资格。 |
| `#decision/{symbol}/budget` | `GET /api/account` 按 book_id 获取账本；更新 `/api/account/{book_id}/cash-reserve` 或提交现金事件。股票出现在页面路径中，预算写入以账本为键。 |
| `#decision/{symbol}` | `/api/plans/preview`、compare、confirm、recheck 都是 POST，各自对发布和预留有不同语义。公告跟进在 `/api/announcements/{symbol}`，个人预案在 `/api/account/{book_id}/subjective-plans/{symbol}`。 |
| `#decision/{symbol}/review/{registration_id}` | 按编号读取登记和有关计划。opening-evidence、settle、outcomes、findings 挂在该登记下。整账准备与窗口审计从 `GET /api/forward-window` 读取。 |
