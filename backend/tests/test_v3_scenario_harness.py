import json
import sys
from pathlib import Path

import pytest

from cli_fixture import install_python_command

from roll.v3.research_scenarios import SCENARIOS, ScenarioReply
from test_v3_codex_research import install_cli
from roll.v3.research_pipeline import ResearchService
from test_v3_research_pipeline import index_observation, run_short


def test_missing_selected_codex_keeps_input_and_configuration_diagnostic(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "missing"))
    service = ResearchService(tmp_path, executor_name="codex",
                              provider=lambda _: {"observations": [index_observation()]})
    failed = run_short(service)
    assert failed["status"] == "failed" and failed["failure_kind"] == "configuration"
    assert failed["executor_model_id"] == "gpt-6.3-astra"
    assert (tmp_path / failed["input_ref"]).is_file() and (tmp_path / failed["log_ref"]).is_file()
    assert service.attempt(failed["attempt_id"]) == failed


def scenario_response(public, outcome):
    refs = public["evidence_ids"][:1]
    finding = dict(dimension="行情", statement="当日读数", kind="fact", evidence_refs=refs)
    hypothesis = dict(id="h1", status="pending_evidence", proposition="广度能否维持？",
                      expected_signal="广度上升", counter_evidence_condition="广度下降",
                      depends_on=["market:breadth", "unknown:tag"], next_check_event="下一交易日")
    reply = dict(scenario_id=public["scenario_id"], prompt_version=public["prompt_version"], headline="依据",
                 findings=[finding], hypotheses=[hypothesis], gaps=[],
                 diff_from_previous=dict(previous_result_id=public["parent_result_id"], change_type="baseline",
                                         changed_points=[], unchanged_points=[]))
    if outcome == "extra":
        reply["weight"] = 20
    if outcome == "coercion":
        reply["gaps"] = [dict(reason="说明", required_evidence="文件", blocking="false")]
    if outcome == "kind":
        finding["kind"] = "guess"
    if outcome in ("fabricated", "directory-only", "empty"):
        finding["evidence_refs"] = [] if outcome == "empty" else [outcome]
    return reply


def reply_program(tmp_path):
    from inspect import getsource
    path = tmp_path / "outcome"
    return (getsource(scenario_response) + f"outcome_path = Path({str(path)!r})\n"
            "reply = scenario_response(public, outcome_path.read_text() if outcome_path.exists() else 'valid')")


def install_scenario_codex(tmp_path, monkeypatch):

    capture = tmp_path / "transport.json"
    install_cli(tmp_path, monkeypatch, f"""
import os
public = json.load(sys.stdin)
schema = json.loads(Path(sys.argv[sys.argv.index("--output-schema")+1]).read_text())
instructions = Path("instructions.txt").read_text()
args = sys.argv[1:]
assert args[args.index("-a")+1] == "never" and args[args.index("--sandbox")+1] == "read-only"
assert 'web_search="disabled"' in args and "skip_host_skill_discovery" in args and "shell_tool" in args
assert "mcp_servers={{}}" in args and Path(os.environ["HOME"]).parent == Path.cwd()
Path({str(capture)!r}).write_text(json.dumps([str(Path.cwd()), public, instructions, schema, args[args.index("-m")+1]]))
{reply_program(tmp_path)}
Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(json.dumps(reply))
""")
    return capture


def test_codex_runs_one_frozen_scenario_in_isolated_work_directory(tmp_path, monkeypatch):
    capture = install_scenario_codex(tmp_path, monkeypatch)
    service = ResearchService(tmp_path, executor_name="codex",
                              provider=lambda _: {"observations": [index_observation()]})
    result = run_short(service)
    assert result["status"] == "delivered", result
    work, public, prompt, schema, model = json.loads(capture.read_text())
    assert not Path(work).is_relative_to(tmp_path) and not Path(work).exists()
    assert public == result["public_input"] and prompt == SCENARIOS["market_short"].prompt
    from roll.v3.codex_research import strict_output_schema

    expected = strict_output_schema(ScenarioReply.model_json_schema())
    expected["$defs"]["Finding"]["properties"]["evidence_refs"]["items"]["enum"] = public["evidence_ids"]
    assert schema == expected
    assert model == result["executor_model_id"] == "gpt-6.3-astra"
    assert "hypothesis_ids" in schema["$defs"]["Finding"]["required"]
    receipt = service.attempt(result["attempt_id"])
    assert receipt["cli_version"] == "codex-cli 0.174.0-alpha.17"
    assert json.loads((tmp_path / receipt["input_ref"]).read_bytes())["public_input"] == public
    assert service.replay(result["result_id"])["raw_reply"]["hypotheses"][0]["depends_on"][-1] == "unknown:tag"


def install_scenario_acp(tmp_path, monkeypatch):
    (tmp_path / "research-harnesses.toml").write_text("""
default = "local"
[acp.local]
image = "pinned/agent:1"
command = ["research-agent", "acp"]
model_id = "fixture-model-1"
credential_env = "MODEL_KEY"
""")
    capture = tmp_path / "acp-transport.json"
    docker = tmp_path / "docker"
    install_python_command(docker, f"""#!/usr/bin/python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args[0] == "image":
    assert args[-1] == "pinned/agent:1"
    print("sha256:"+"a"*64)
    sys.exit(0)
if args[0] == "rm":
    sys.exit(0)
assert "--read-only" in args and "--cap-drop=ALL" in args and "no-new-privileges" in args
assert "--pull=never" in args and "--mount" not in args and "-v" not in args
assert os.environ["MODEL_KEY"] == "synthetic" and "OTHER_KEY" not in os.environ
def read():
    return json.loads(input())
def emit(**msg):
    print(json.dumps(dict(jsonrpc="2.0", **msg)), flush=True)
msg = read()
assert msg["params"]["clientCapabilities"] == {{}}
emit(id=msg["id"], result=dict(protocolVersion=1, agentInfo=dict(version="1.2")))
msg = read()
assert msg["params"]["mcpServers"] == []
emit(id=msg["id"], result=dict(sessionId="s", models=dict(currentModelId="other")))
msg = read()
assert msg["method"] == "session/set_model" and msg["params"]["modelId"] == "fixture-model-1"
emit(id=msg["id"], result={{}})
msg = read()
assert msg["method"] == "session/prompt"
text = msg["params"]["prompt"][0]["text"]
instructions, schema, public = text.rsplit("\\n", 2)
public = json.loads(public)
Path({str(capture)!r}).write_text(json.dumps([str(Path.cwd()), instructions, json.loads(schema), public]))
{reply_program(tmp_path)}
emit(method="session/update", params=dict(sessionId="s",update=dict(sessionUpdate="agent_message_chunk",content=dict(type="text", text=json.dumps(reply)))))
emit(id=msg["id"],result=dict(stopReason="end_turn"))
""")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("MODEL_KEY", "synthetic")
    monkeypatch.setenv("OTHER_KEY", "excluded")
    return capture


@pytest.mark.skipif(sys.platform != "linux", reason="ACP container cleanup requires the Linux supervisor")
def test_acp_executes_one_prompt_with_configured_model_and_private_environment(tmp_path, monkeypatch):
    capture = install_scenario_acp(tmp_path, monkeypatch)
    service = ResearchService(tmp_path, provider=lambda _: {"observations": [index_observation()]})
    result = run_short(service)
    assert result["status"] == "delivered", result
    work, instructions, schema, public = json.loads(capture.read_bytes())
    assert not Path(work).is_relative_to(tmp_path) and not Path(work).exists()
    assert instructions.startswith(SCENARIOS["market_short"].prompt)
    assert schema == ScenarioReply.model_json_schema() and public == result["public_input"]
    assert result["executor_model_id"] == "fixture-model-1" and service.replay(result["result_id"]) == result


@pytest.mark.skipif(sys.platform != "linux", reason="Linux fork and /proc process-tree verification")
@pytest.mark.parametrize("stop", ["timeout", "cancel", "restart"])
def test_stopped_process_tree_retries_its_frozen_attempt(tmp_path, monkeypatch, stop):
    import multiprocessing
    import time
    from roll.v3.account import AccountLedger
    from test_v3_account import BASELINE

    original = run_short(ResearchService(tmp_path, provider=lambda _: {"observations": [index_observation()]}))
    marker = tmp_path / "waiting.json"
    install_cli(tmp_path, monkeypatch, f"""
import subprocess, time
public = json.load(sys.stdin)
marker = Path({str(marker)!r})
if not marker.exists():
    child = subprocess.Popen(["/bin/sleep","120"], start_new_session=True)
    marker.write_text(json.dumps([str(Path.cwd()), child.pid]))
    time.sleep(120)
reply = dict(scenario_id=public["scenario_id"],prompt_version=public["prompt_version"],headline="重试",findings=[],hypotheses=[],
             diff_from_previous=dict(previous_result_id=public["parent_result_id"],change_type="revision",changed_points=["变更"],unchanged_points=[]),gaps=[])
Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(json.dumps(reply))
""")
    service = ResearchService(tmp_path, executor_name="codex", timeout=1.8 if stop == "timeout" else 20,
                              provider=lambda _: {"observations": [index_observation(99)]})
    worker = multiprocessing.get_context("fork").Process(target=run_short, args=(service,))
    worker.start()
    try:
        deadline = time.monotonic() + 7
        while not marker.exists():
            assert worker.is_alive() and time.monotonic() < deadline
            time.sleep(.02)
        attempt_id = service.sync_log()[-1]["attempt_id"]
        work, child = json.loads(marker.read_bytes())
        assert service.attempt(attempt_id)["status"] == "running"
        AccountLedger(tmp_path).initialize("real", cash="3000", effective_at=BASELINE["effective_at"])
        if stop == "cancel":
            service.cancel(attempt_id)
        elif stop == "restart":
            worker.kill()
        worker.join(8)
        assert not worker.is_alive()
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join()
    if stop == "restart":
        assert [r["attempt_id"] for r in service.recover_orphans()] == [attempt_id]
    receipt = service.attempt(attempt_id)
    status = {"timeout":"timed_out", "cancel":"cancelled", "restart":"interrupted"}[stop]
    assert receipt["status"] == status and receipt["termination_reason"] == status
    assert not Path(work).exists() and not Path(f"/proc/{child}").exists()
    assert service.current("CN", "market_short") == original
    def no_fetch(_):
        pytest.fail("a frozen retry contacted the provider")
    retry = ResearchService(tmp_path, executor_name="codex", provider=no_fetch).retry(attempt_id)
    assert retry["status"] == "delivered" and retry["attempt_id"] != attempt_id
    assert retry["snapshot_id"] == receipt["snapshot_id"] and retry["task_id"] == receipt["task_id"]
    assert retry["public_input"] == json.loads((tmp_path / receipt["input_ref"]).read_bytes())["public_input"]
    assert service.current("CN", "market_short")["result_id"] == service.attempt(retry["attempt_id"])["result_id"]
    assert service.sync_log()[-1]["decision_reason"] == "retry_frozen"


@pytest.mark.parametrize("adapter", ["offline", "codex", pytest.param("acp", marks=pytest.mark.skipif(
    sys.platform != "linux", reason="ACP container cleanup requires the Linux supervisor"))])
def test_adapters_accept_and_reject_same_scenario_reply(tmp_path, monkeypatch, adapter):
    from roll.v3.research_scenarios import OfflineExecutor

    outcome = tmp_path / "outcome"
    outcome.write_text("valid")
    class CaseExecutor(OfflineExecutor):
        def __call__(self, execution):
            return scenario_response(execution["public_input"], outcome.read_text())

    source = {"observations": [index_observation()]}
    if adapter == "codex":
        install_scenario_codex(tmp_path, monkeypatch)
    elif adapter == "acp":
        install_scenario_acp(tmp_path, monkeypatch)
    service = ResearchService(tmp_path, provider=lambda _: source,
                              executor=CaseExecutor() if adapter == "offline" else None,
                              executor_name={"codex":"codex", "acp":"local", "offline":"offline"}[adapter])
    valid = run_short(service)
    assert valid["status"] == "delivered"
    assert valid["raw_reply"] == scenario_response(valid["public_input"], "valid")
    assert valid["payload"]["hypotheses"][0]["depends_on"] == ["market:breadth"]
    receipt = service.attempt(valid["attempt_id"])
    assert receipt["removed_dependency_tags"] == ["unknown:tag"]
    assert service.sync_log()[-1]["removed_dependency_tags"] == ["unknown:tag"]
    for index, invalid in enumerate(("extra", "kind", "empty", "fabricated", "directory-only", "coercion")):
        outcome.write_text(invalid)
        source["observations"] = [index_observation(105 + index)]
        failed = run_short(service)
        assert failed["status"] == "failed" and failed["failure_kind"] == "invalid_response"
        assert service.current("CN", "market_short") == valid
        assert service.attempt(failed["attempt_id"])["error"]


def test_retry_validates_against_frozen_prompt_version_and_dependency_tags(tmp_path, monkeypatch):
    from dataclasses import replace

    def failure(request):
        return scenario_response(request["public_input"], "empty")

    failed = run_short(ResearchService(tmp_path, executor=failure,
                                       provider=lambda _: {"observations": [index_observation()]}))
    before = SCENARIOS["market_short"]
    monkeypatch.setitem(SCENARIOS, "market_short", replace(before, prompt_version="new",
                                                         depends_on=("unknown:tag",)))
    service = ResearchService(tmp_path, executor=lambda req: scenario_response(req["public_input"], "valid"))
    result = service.retry(failed["attempt_id"])
    assert result["status"] == "delivered"
    assert result["prompt_version"] == before.prompt_version
    assert result["input_fingerprint"] == failed["input_fingerprint"]
    assert result["payload"]["hypotheses"][0]["depends_on"] == ["market:breadth"]


def test_acp_scenario_rejects_combined_model_credentials(tmp_path, monkeypatch):
    install_scenario_acp(tmp_path, monkeypatch)
    config = tmp_path / "research-harnesses.toml"
    with config.open("a") as stream:
        stream.write('login_volume = "secondary-login"\n')
    result = run_short(ResearchService(tmp_path, provider=lambda _: {"observations": [index_observation()]}))
    assert result["status"] == "failed" and result["failure_kind"] == "configuration"
    assert "凭证" in result["error"]


def test_live_scenario_requires_real_executor_before_acquisition(tmp_path, monkeypatch):
    from roll.v3.public_research import research_service

    monkeypatch.setenv("ROLL_ENV", "production")
    service = research_service(tmp_path, research_provider=lambda _: pytest.fail("unexpected acquisition"))
    with pytest.raises(ValueError, match="实时研究需要真实执行器"):
        run_short(service)
    service.provider = lambda _: {}
    assert all(layer["status"] == "executor_required" for layer in service.sync()["layers"].values())
