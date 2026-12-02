"""Execute one frozen scenario using Roll's research attempt supervisor."""
from copy import deepcopy
from pathlib import Path
import time

from roll.v3.research_harness import HarnessFailure, ResearchHarness, record_input
from roll.v3.research_tasks import supervise_attempt


def initialize_scenario_receipt(data_dir, execution, receipt, executor):
    attempt_id = receipt["attempt_id"]
    if isinstance(executor, ResearchHarness):
        receipt.update(executor.initial_receipt(data_dir, attempt_id))
    else:
        directory = Path("research-attempts", attempt_id)
        (Path(data_dir) / directory).mkdir(parents=True, exist_ok=True)
        receipt["log_ref"] = str(directory / "diagnostic.jsonl")
    record_input(execution, receipt, data_dir)
    receipt["execution_sha256"] = receipt["input_sha256"]


def execute_scenario(data_dir, execution, receipt, executor):
    if isinstance(executor, ResearchHarness):
        supervise = supervise_attempt(data_dir, receipt, time.monotonic() + executor.timeout)
        return executor.run(execution, receipt, data_dir, supervise)
    request = deepcopy(execution)
    try:
        return executor(request)
    except RuntimeError as error:
        raise HarnessFailure("executor_error", str(error)) from error
