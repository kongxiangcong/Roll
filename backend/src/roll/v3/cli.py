"""Local Roll workbench. Command handlers are shared with the application."""
import argparse
import json
import sys
from pathlib import Path

from roll.config import data_directory


def parser():
    from roll.v3.account_cli import register_account_commands
    from roll.v3.commitment_cli import register_commitment_commands
    from roll.v3.delivery_history import register as register_history
    from roll.v3.entitlements import register_entitlement_commands
    from roll.v3.execution_cli import register_execution_commands
    from roll.v3.experiment_cli import register_experiment_commands
    from roll.v3.forward_window_cli import register_forward_window_commands
    from roll.v3.market_cli import register as register_market
    from roll.v3.market_research import register_market_research
    from roll.v3.plan_cli import register_plan_commands
    from roll.v3.research import register_research_commands
    from roll.v3.research_tasks import register_task_commands
    from roll.v3.review_cli import register_review_commands
    from roll.v3.strategy_cli import register as register_strategy

    root = argparse.ArgumentParser(prog="roll", description="Roll v3 个股研究与盘后工作台")
    root.add_argument("--data-dir", type=Path, help="本地 v3 数据目录")
    commands = root.add_subparsers(dest="command", required=True)
    register_history(commands)
    register_market(commands)
    register_account_commands(commands)
    register_entitlement_commands(commands)
    register_execution_commands(commands)
    research = register_research_commands(commands)
    from roll.v3.research_cli import register_scenarios
    register_scenarios(research)
    register_market_research(research)
    register_task_commands(research)
    register_strategy(commands)
    register_experiment_commands(commands)
    register_plan_commands(commands)
    register_commitment_commands(commands)
    register_review_commands(commands)
    register_forward_window_commands(commands)
    serve = commands.add_parser("serve", help="打开本地工作台")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.set_defaults(handler=_serve)
    return root


def run(argv=None, *, data_dir=None, research_provider=None, scenario_executor=None, clock=None, transport=None):
    args = parser().parse_args(argv)
    args.research_options = dict(research_provider=research_provider, executor=scenario_executor, transport=transport)
    if clock is not None:
        args.research_options["clock"] = clock
    return args.handler(args, args.data_dir or data_dir or data_directory())


def main(argv=None):
    try:
        result = run(argv)
    except (FileNotFoundError, KeyError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 2
    if result is not None:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        if isinstance(result, dict) and result.get("operation") == "verify-sources" and result["status"] == "not_passed":
            return 1
    return 0


def _serve(args, data_dir):
    import uvicorn

    from roll.v3.web import create_app

    uvicorn.run(create_app(data_dir), host=args.host, port=args.port)


if __name__ == "__main__":
    raise SystemExit(main())
