# Roll 投研台

Roll 使用本地 SQLite 保存行情版本、研究档案、实验、账户和计划。CLI 和网页使用同一应用。源码工作区默认使用 `.roll-data/roll-v3.sqlite3`。独立安装时，缺省数据库文件为 Linux/macOS 的 `~/.local/share/roll/roll-v3.sqlite3` 或 Windows 的 `%LOCALAPPDATA%\Roll\roll-v3.sqlite3`。用 `ROLL_DATA_DIR` 或位置靠前的 `roll --data-dir DIR` 选择独立目录。

交付历史已迁入同一工作库，可用 `roll history list` 查看标识，使用 `roll history market <ID>`、`roll history research <ID>`、`roll history account <ID>` 或 `roll history log real` 回放。数据范围及接口核验见[数据审计](docs/design/data/data-gap-audit.md)。

## 运行

需要 Python 3.12 或以上及 uv。从仓库根目录执行。

```sh
uv sync --project backend --locked
uv run --project backend --locked roll --help
uv run --project backend --locked roll serve
```

浏览器打开本机回环地址。Windows 也可运行 `scripts/start.ps1`。 [本地工作台](http://127.0.0.1:8765)

下文的 `roll` 指项目环境中的命令。也可以用 `uv run --project backend --locked roll` 执行。

## 同步与研究

选择 Codex 研究助手后，使用的模型为 `gpt-6.2-astra`。Windows 原生执行使用 PATH 中的 `codex.exe`，当前适配版本为 `codex-cli 0.173.0-alpha.4.1`。可在 PowerShell 运行 `codex.exe --version` 核对。执行器支持本机 Codex 的 ChatGPT 登录，也可读取 `CODEX_API_KEY` 或 `OPENAI_API_KEY`。

```sh
roll market sync 600362.SH 000300.SH 512400.SH --start 2020-01-02
roll research sync-industry --start 2020-01-02
roll research sync-industry --level-one --start 2025-12-01 --end 2025-12-31
roll market import config/research/600362.SH/dividends.json
roll market import config/research/600362.SH/2026q3-cashflow-observation.json
```

扶摇同步读取环境变量 `FUYAO_API_KEY`。可用 `ROLL_ENV_FILE` 指向本机配置文件。沪深 300 的扶摇缺口走公共指数补源，512400.SH 同步公共原价。已有行情日期默认复用本地版本，`--refresh` 用来采集来源修订。申万行业归属优先采用 `TUSHARE_TOKEN` 可取得的历史区间。统一同步按申万一级行业名录采集全部行业，自 2021-12-13 起逐交易日补库。来源回执列出缺少收盘和仅有部分行情字段的日期。配置 `INVESTODAY_API_KEY` 后，统一同步还会按供应商申万行业名录的指数代码映射补采完整日线。当前成分的归属依据为来源计入日期至采集日。直连申万官网时使用系统 HTTPS 信任库并补充该站所需的 GeoTrust 中间证书。如果缺少签发链，可从可信渠道取得含所需中间 CA 的 PEM 文件，将其路径设为 `ROLL_SHENWAN_CA_FILE` 后重试。统一同步、个股研究及来源核验共用这项配置；申万采集命令也可用 `--ca-file` 指定 CA 文件。

使用 `--level-one` 可按区间补齐申万一级行业和沪深 300 行情，自动纳入计算首日涨跌所需的上一交易日。历史区间按实际取得时间入库。采集回执反映本次检查和取得的资料；指定历史截止时点的报告仍按当时可见版本读取。回执列出基准尚缺的交易日，以及各行业缺收盘或仅有部分字段的日期。工作台「市场 → 行业」可查看所选日期的有价数、可比数，展开行业详情的窗口缺项可见具体日期和补库命令。

行业表的量额使用亿股、亿元。Investoday 的股、元除以一亿；申万 `trend` 日行情沿用原数值。两源对账样本为基础化工 801030.SI 在 2025-12-01、2026-11-26 的历史行情，两天的成交量与成交额比例均为一亿。未经核实的接口单位在单元格内保留来源口径及原值。

用 `roll market freeze` 指定证券、区间、序列和用途，输出快照标识。以 `roll research export 600362.SH --snapshot ID` 获取冻结的多周期指标与覆盖。三种用途分别支持严格历史时点、显式假设下的历史重建，以及包含实际取得时间约束的日常运行。已冻结输出可离线读取。

实时场景研究可在工作台的研究助手设置中选择 DeepSeek，或运行 `roll research run market CN --scenario market_short --executor deepseek`。DeepSeek 读取 `DEEPSEEK_API_KEY`，只接收该次冻结的公开输入。离线演练使用 `--executor offline --purpose RECONSTRUCTED_RESEARCH`。趋势验收使用 `roll market freeze 标的 --start 开发起日 --end 验收末日 --experiment` 准备四类序列范围。

从单只股票开始可用 `roll research task run 600362.SH`。默认以当前时点冻结本地公开行情，从最近的个股收盘记录开始初研。研究助手配置决定实际执行方式，离线演练可指定 `--executor offline`。行情不足时任务返回证据缺口。草稿经人工发布后才进入盘后裁决。

用 `roll research draft` 导入 Markdown 草稿，核对后用 `roll research publish` 显式发布。样例、字段和发布命令见[研究档案](config/research/README.md)。公开行情及证据导出与账户录入相互独立。

## 市场观察

工作台首页汇总盘后待办、持仓风险、账户可投入资金和观察池，可在账本卡片调整生活费预留。「研究」按标的进入个股研究、策略对照实验和历史回测。「交易与复盘」比较计划、确认占资并回到原登记核对实际执行与影子结果。

从「市场」进入宽基 ETF、行业和观察池。宽基 ETF 支持按日期查看总额、指数组和逐基金贡献，金额按相邻交易日总份额之差乘当日单位净值计算。披露的汇金持仓及增持事件各自标注时间和范围；每日金额是篮子内全体持有人的估算净申赎额。

CLI 可以先同步两只 ETF，再凭返回的快照标识离线复算。

```sh
roll market etf sync 510300.SH 159915.SZ --start 2026-11-26 --end 2026-11-26
roll market etf read SNAPSHOT_ID 510300.SH --date 2026-11-26
```

份额读取沪深交易所日终统计，单位净值优先使用扶摇。份额和净值较日线异步发布，报表显示所属日、到齐数和缺项。历史同步按最长 32 个自然日一段进行。快照中的实际取得时间用于还原 Roll 当时可见的数据；补采历史资料可通过明确标识的重建方式阅读。

需要重开同一份报表时，用「保存当前报表」保存，再从「已保存报表」按日期选择，或执行以下命令。

```sh
roll market etf freeze-report --date 2026-11-26 --as-of 2026-11-26T20:00:00+08:00
roll market etf replay-report REPORT_ID
```

验收库可以导入已核实的一个一级行业样本和汇金公开披露。使用真实工作数据时，同样通过导入入口保存实际取得时点与原始定位。[样本验收与来源](.scratch/roll-market-workbench/acceptance.md)

```sh
roll market import backend/tests/fixtures/market_industry_2026_11_26.json
roll market etf disclosures import backend/tests/fixtures/etf_disclosures_510300.json
```

## 账户与策略

用 `roll account init --help` 查看基线字段。基线现金、券商可用现金、批次和预算由用户填入本地 JSON。建立独立模拟账本时在基线中设置 `"simulated": true`。资金预算用 `roll account budget` 登记，仓位比例使用 0 至 1。用 `roll account fill` 和 `roll account correct` 记录已核对的券商成交及更正，重复提交保留原流水标识。每个账本由 `--book-id` 独立标识。

`roll strategy freeze` 登记江西铜业 20/60 日频趋势协议及冻结策略版本。协议规定开发与样本外区间、全现金和已有持仓的双基准口径、模拟费用及独立验收标准。运行 `roll experiment run VERSION SNAPSHOT` 保存实验。用 `roll experiment show RUN_ID --trace` 查看完整逐日账本，用 `roll experiment verify RUN_ID` 离线重建并核对结果标识。

用 `roll experiment robustness RUN_ID --parameters 15 60 --parameters 20 80` 在冻结实验的开发窗口比较参数、双倍可控成本和市场状态。结果引用原实验，保留其既有样本外验收和准入记录。

## 盘后计划与预留

`roll plan` 根据当前已取得的行情、已发布的研究、策略注册状态及账户预算，冻结下一交易日的唯一方案。用 `--preview` 先看候选及 P0–P4 理由，用 `--plan-id ID` 重读任意已发布版本。

同日多个买入候选可用 `roll plan --compare --symbol 600362.SH --symbol 600150.SH` 独立试算。保留候选参数并将 `--compare` 换为 `--confirm 600150.SH`，即可按确认时的账户和规则发布选定计划并返回其余候选的新试算。重复 `--confirm` 可确认组合。仅比较时不会产生资金预留。结束本地计划使用 `roll commitments release --book-id <账本>`，标准输入提供 `plan_id`、`event_id` 和 `effective_at`；已报券商的余单继续按委托回报结算。

`roll commitments show` 核对剩余预留和当前可分配现金。单日预留到目标交易日收盘自动释放。用 `roll commitments condition` 登记跨日条件，用 `roll commitments order` 登记券商未决、撤单或失效。成交金额以 `roll account fill` 录入的实际含费值为准。已从券商可用余额扣除的本笔冻结款填入 `broker_frozen`，并录入券商确认的可用余额。后续成交可用 `broker_order_id` 关联委托。

## 前向复盘

在「交易与复盘」展开「前向准备与待办」，核对所选账本的基线、预算、观察标的和策略版本。点击「盘后登记」后，预览整本账并确认当日登记。需要开盘撮合时，在原登记中导入次日及时取得的开盘证据，再结算影子账户。到期事项链接回各自的原登记，便于补齐实际回报和收盘估值。

上线前先在隔离数据目录恢复一份 SQLite 备份，并用 `roll plan --plan-id ID` 重读冻结计划。真实账本首日同步、登记后，在下一交易日核对开收盘证据、实际回报以及影子现金和持仓的承接。该次运行可作为真实连续窗口的起点。

内置交易日历覆盖至 2026 年底。交易所公布新年度安排后，可用 `roll market import` 导入官方核对后的全部开市日。每条记录使用 `series: calendar`、`symbol: CN`、开市日 `trade_date` 和官方公告的 `source_ref`，并保留来源、`received_at`、`available_at` 及 `available_evidence`。请从内置覆盖结束后的第一个开市日连续导入到需要核查的最后一个开市日。未核实的下一交易日会阻断登记。


交互选择完成后，使用 `roll review register --confirmed-only --symbol 600362.SH --symbol 600150.SH` 登记本次候选。真实前向登记会沿用当时有效的已确认买入版本；两股都没选时，其买入机会保持待确认，资金预留为零。影子账户按其自身规则运行。确认后又出现修订版本时，用 `roll review outcome <登记编号> <股票> filled --plan-id <下单依据的计划编号>` 随成交回报明确关联版本。

盘后用 `roll review register` 在同一次登记中冻结正式方案和独立影子方案。可用 `--strategy-version VERSION --price-only` 指定已冻结的量价候选供影子账户运行。用 `roll review settle REGISTRATION_ID` 结算已到期的影子方案，随后用 `roll review show REGISTRATION_ID` 对照原计划、模拟结果及实际执行。

实际确认、拒绝和未执行原因通过 `roll review outcome` 追加。已成交时输入券商核对的流水，可用 `--plan-id` 指定同一交易时段的计划版本。带证据的偏差可用 `roll review finding` 提交复核，并将已触发的证伪条件关联到当时档案。

为真实前向的开盘撮合准备 `daily_open` 行情观察。以 `market import` 录入原始开盘、参考昨收、交易状态、来源、实际取得时间及可得证据。使用开盘后才取得的历史日线投影时，应选择重建用途。缺少及时的开盘证据会留下具体的未成交原因。用 `review list --start DATE --end DATE` 检查按交易所日历漏登的日期，`--mode rehearsal` 和 `--mode reconstructed` 的记录单独留存。

[工程验收与实测记录](.scratch/roll-v3-trading-pipeline/acceptance.md)

`roll forward-window audit` 按交易所日历核对连续 20 个真实盘后登记日，列出待执行、已结算及异常。首日登记前即可检查下一步。传入 `--start DATE --end DATE` 可核对指定区间，传入 `--strategy-version VERSION` 可查看该版本的独立历史实验和前向复核还缺哪些证据。窗口齐备后用 `roll forward-window signoff` 冻结验收回执，并用 `roll forward-window show SIGNOFF_ID` 重读。

策略的独立前向评估用 `roll strategy forward-result VERSION SIGNOFF_ID VERDICT` 登记，要求该版本的真实影子结果已结算。历史验收及前向评估均通过后，用 `roll strategy admit VERSION` 显式发布准入。
