"""Local market commands for ingestion, freezing and replay."""

from datetime import datetime, timezone
import json
from pathlib import Path

from roll.v3.etf_cli import register_etf
from roll.v3.market import (
    DEFAULT_SOURCE_PRIORITY, RECONSTRUCTED_RESEARCH, USE_MODES,
    append_observations, freeze_snapshot, get_snapshot, read_snapshot, utc_timestamp,
)


def _sync(args, data_dir):
    from roll.v3.market_sources import DEFAULT_SYMBOLS, sync_daily_market

    return sync_daily_market(data_dir, symbols=args.symbols or DEFAULT_SYMBOLS,
                             start=args.start, end=args.end, indices=args.index,
                             refresh=args.refresh, warmup=args.warmup)


def _research_record(observation, scalar_ledger):
    from roll.v3.research_series import _observation_records, storage_key

    if scalar_ledger:
        payload = observation.get("payload", {})
        value_key = "scenario_value" if "scenario_value" in payload else "value"
        if value_key not in payload or not payload.get("basis_version"):
            raise ValueError("缺少研究读数 value 或 basis_version")
        unit = payload.get("scenario_unit") or observation.get("unit")
        if not unit:
            raise ValueError("缺少研究读数 unit")
        metadata = {key: payload[key] for key in ("basis_version", "disclosed_at", "release_period",
                    "approved_window", "queried_history_start") if key in payload}
        observation = {**observation, **metadata, "value": payload[value_key],
                       "period_date": observation["trade_date"], "locator": observation["source_ref"],
                       "unit": unit}
    target = observation.get("symbol", "CN")
    series, symbol = storage_key(observation["series"], target)
    names = {(series, symbol.upper()): observation["series"]}
    record, = _observation_records([observation], target, names)
    if "item_id" in observation:
        record["item_id"] = observation["item_id"]
    return record


def _import(args, data_dir):
    from roll.v3.research_series import public_value
    from roll.v3.research_horizons import missing_statement_fields

    with Path(args.file).open(encoding='utf-8') as incoming:
        rows = json.load(incoming, parse_float=str)
        if not isinstance(rows, list):
            raise ValueError("导入文件须包含观察行数组")
        research_rows = None
        cutoff = utc_timestamp(datetime.now(timezone.utc))
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError(f"第 {index + 1} 行须为 JSON 对象")
            if not isinstance(row.get("series"), str) or not row["series"]:
                raise ValueError(f"第 {index + 1} 行缺少有效 series")
            if not row.get("received_at"):
                raise ValueError(f"第 {index + 1} 行缺少 received_at")
            if utc_timestamp(row["received_at"]) > cutoff:
                raise ValueError(f"第 {index + 1} 行 received_at 晚于导入时间 {cutoff}")
            scalar_ledger = ("period_date" not in row and
                             row["series"].startswith(("risk:", "macro:", "valuation:", "commodity:")))
            if "period_date" in row or scalar_ledger:
                if research_rows is None:
                    # Provider hashes preserve numeric types. Native ledger rows retain
                    # the original decimal-string import contract for monetary amounts.
                    incoming.seek(0)
                    research_rows = json.load(incoming)
                try:
                    rows[index] = _research_record(research_rows[index], scalar_ledger)
                except KeyError as exc:
                    raise ValueError(f"第 {index + 1} 行缺少 {exc.args[0]}") from exc
                except ValueError as exc:
                    raise ValueError(f"第 {index + 1} 行：{exc}") from exc
            record = rows[index]
            if record["series"] in ("policy:plan", "policy:notice") and not record.get("withdrawn"):
                payload = record.get("payload")
                if not isinstance(payload, dict):
                    raise ValueError(f"第 {index + 1} 行政策 payload 须为对象")
                missing = missing_statement_fields(public_value(payload), payload.get("disclosed_at"))
                if missing:
                    raise ValueError(f"第 {index + 1} 行 {record['series']} 缺少有效字段 {', '.join(missing)}")
    return append_observations(data_dir, rows)


def _freeze(args, data_dir):
    from roll.v3.experiment import SERIES

    selected = SERIES if args.experiment else args.series or ('daily_bar', 'daily_open')
    scope = [dict(series=series, symbol=symbol, start=args.start, end=args.end)
             for series in selected for symbol in args.symbols]
    return freeze_snapshot(data_dir, as_of=args.as_of or datetime.now(timezone.utc),
                           use_mode=args.use_mode, scope=scope,
                           source_priority=args.source_priority or DEFAULT_SOURCE_PRIORITY)


def _show(args, data_dir):
    return get_snapshot(data_dir, args.snapshot_id)


def _read(args, data_dir):
    return read_snapshot(data_dir, args.snapshot_id, series=args.series, symbol=args.symbol,
                         start=args.start, end=args.end, cutoff=args.cutoff, warmup=args.warmup)


def register(subparsers):
    market = subparsers.add_parser('market', help='行情同步与数据快照')
    action = market.add_subparsers(required=True)
    register_etf(action)

    sync = action.add_parser('sync', help='同步原始日线与除权因子并冻结快照')
    sync.add_argument('symbols', nargs='*')
    sync.add_argument('--start', default='2020-01-02')
    sync.add_argument('--end')
    sync.add_argument('--index', action='append', default=[], help='将指定证券代码按指数同步')
    sync.add_argument('--refresh', action='store_true', help='重新查询已有行情以获取新修订')
    sync.add_argument('--warmup', type=int, default=0)
    sync.set_defaults(handler=_sync)

    ingest = action.add_parser('import', help='追加 JSON 格式的来源观察版本')
    ingest.add_argument('file')
    ingest.set_defaults(handler=_import)

    freeze = action.add_parser('freeze', help='冻结观察水位、输入范围及选源规则')
    freeze.add_argument('symbols', nargs='+')
    freeze.add_argument('--start', required=True)
    freeze.add_argument('--end', required=True)
    freeze.add_argument('--as-of')
    freeze.add_argument('--use-mode', choices=USE_MODES, default=RECONSTRUCTED_RESEARCH)
    inputs = freeze.add_mutually_exclusive_group()
    inputs.add_argument('--experiment', action='store_true', help='冻结趋势实验所需日线、开盘、公司行动与复权因子')
    inputs.add_argument('--series', action='append', default=None)
    freeze.add_argument('--source-priority', action='append')
    freeze.set_defaults(handler=_freeze)

    show = action.add_parser('show', help='查看冻结的快照引用')
    show.add_argument('snapshot_id')
    show.set_defaults(handler=_show)

    read = action.add_parser('read', help='离线读取快照并报告行情覆盖')
    read.add_argument('snapshot_id')
    read.add_argument('--series', default='daily_bar')
    read.add_argument('--symbol')
    read.add_argument('--start')
    read.add_argument('--end')
    read.add_argument('--cutoff')
    read.add_argument('--warmup', type=int, default=0)
    read.set_defaults(handler=_read)
