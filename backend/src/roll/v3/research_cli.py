"""CLI entry points for frozen scenario research."""
import json
from pathlib import Path

from roll.v3.public_research import research_service


def _run(args, path):
    service = research_service(path, executor_name=args.executor, **args.research_options)
    return service.run(target_type=args.target_type, target_id=args.target_id, scenario_id=args.scenario,
                       as_of=args.as_of, purpose=args.purpose, question=args.question, refresh_range=args.refresh_range)


def _replay(args, path):
    return research_service(path, **args.research_options).replay(args.result_id)


def _ask(args, path):
    service = research_service(path, executor_name=args.executor, **args.research_options)
    return service.ask(args.symbol, args.question, track=not args.only_once, purpose=args.purpose)


def _review(args, path):
    from roll.v3.holding_review import review
    from roll.v3.holding_schedule import run_due, watch

    service = research_service(path, **args.research_options)
    rules = None
    if args.rules is not None:
        from roll.v3.conditional_rules import ObservationRules
        rules = json.loads(args.rules.read_text(encoding="utf-8-sig"))
        ObservationRules.model_validate(rules)
    if args.research_operation == "schedule":
        handler = run_due if args.once else watch
        return handler(service, args.symbol, book_id=args.book_id, rules=rules,
                       daily_at=args.daily_at, weekly_at=args.weekly_at)
    return review(service, args.symbol, book_id=args.book_id, period=args.period, refresh=not args.no_refresh,
                  rules=rules)


def register_scenarios(commands):
    from roll.v3.verify_sources import register_verification

    register_verification(commands)
    ask = commands.add_parser("ask", help="围绕持有问题研究并核对公开证据")
    ask.add_argument("symbol")
    ask.add_argument("--question", default="")
    ask.add_argument("--only-once", action="store_true", help="仅问一次，不更新长期跟踪结论")
    ask.add_argument("--executor", help="deepseek、codex、已配置的 ACP 或 offline")
    ask.add_argument("--purpose", choices=("LIVE_RUN", "RECONSTRUCTED_RESEARCH"), default="LIVE_RUN")
    ask.set_defaults(handler=_ask)
    review = commands.add_parser("review", help="运行一次持仓日评或周评")
    schedule = commands.add_parser("schedule", help="在本机前台按上海时间运行日周复盘，Ctrl+C 停止")
    for cmd in (review, schedule):
        cmd.add_argument("symbol")
        cmd.add_argument("--book-id", default="real")
        cmd.add_argument("--rules", type=Path, help="仅供观察的条件 JSON 文件，不登记计划")
        cmd.set_defaults(handler=_review)
    review.add_argument("--period", choices=("daily", "weekly"), default="daily")
    review.add_argument("--no-refresh", action="store_true", help="仅使用本地记录")
    schedule.add_argument("--once", action="store_true", help="仅检查一次当前到期项，然后结束")
    schedule.add_argument("--daily-at", default="15:30", metavar="HH:MM")
    schedule.add_argument("--weekly-at", default="16:00", metavar="HH:MM")
    run = commands.add_parser("run", help="按需生成只读研究结果")
    run.add_argument("target_type", choices=["market", "stock", "industry"])
    run.add_argument("target_id")
    run.add_argument("--scenario")
    run.add_argument("--executor", help="本次使用 deepseek、codex、已配置的 ACP 名称或显式 offline 验证")
    run.add_argument("--as-of")
    run.add_argument("--purpose", default="LIVE_RUN")
    run.add_argument("--question")
    run.add_argument("--refresh-range", nargs=2, metavar=("START", "END"))
    run.set_defaults(handler=_run)
    replay = commands.add_parser("replay", help="按结果 ID 回放冻结证据")
    replay.add_argument("result_id")
    replay.set_defaults(handler=_replay)
