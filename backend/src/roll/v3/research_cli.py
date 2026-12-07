"""CLI entry points for frozen scenario research."""
from roll.v3.public_research import research_service


def _run(args, path):
    service = research_service(path, executor_name=args.executor, **args.research_options)
    return service.run(target_type=args.target_type, target_id=args.target_id, scenario_id=args.scenario,
                       as_of=args.as_of, purpose=args.purpose, question=args.question, refresh_range=args.refresh_range)


def _replay(args, path):
    return research_service(path, **args.research_options).replay(args.result_id)


def register_scenarios(commands):
    from roll.v3.verify_sources import register_verification

    register_verification(commands)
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
