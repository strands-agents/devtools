"""Check-job infrastructure: the check runner (Monty, a logs-only role), the invoker's new wiring,
the schedules dead-letter queue, the kept legacy watches table, and the alarms. No poller runs."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

if sys.version_info < (3, 11):
    pytest.skip("the CDK app reads uv.lock with tomllib", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra"))
from stacks import monty_layer, scheduler_stack  # noqa: E402
from stacks.agent_runtime_stack import AgentRuntimeStack  # noqa: E402
from stacks.common import Naming  # noqa: E402
from stacks.runtime_iam_stack import RuntimeIamStack  # noqa: E402

_ENV = cdk.Environment(account="111111111111", region="us-west-2")
_NAMING = Naming(name="example-agent", env="preview")
_RUNTIME = "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/agent-1"
_SECRET = "arn:aws:secretsmanager:us-west-2:111111111111:secret:example/config-AbCdEf"


@pytest.fixture(scope="module")
def scheduler(tmp_path_factory: pytest.TempPathFactory) -> Template:
    asset = tmp_path_factory.mktemp("poller")
    layer = tmp_path_factory.mktemp("monty-layer")
    (layer / "bin").mkdir()
    (layer / "bin" / "monty").write_text("")
    with pytest.MonkeyPatch.context() as mp:  # no wheel download at test time
        mp.setattr(scheduler_stack, "monty_layer_dir", lambda: (layer, "0" * 64))
        stack = scheduler_stack.SchedulerStack(
            cdk.App(), "Scheduler", naming=_NAMING, runtime_arn=_RUNTIME, secret_arn=_SECRET,
            poller_asset=str(asset), env=_ENV,
        )
        return Template.from_stack(stack)


def _function(t: Template, name: str) -> tuple[str, dict[str, Any]]:
    ((lid, fn),) = t.find_resources("AWS::Lambda::Function", {"Properties": {"FunctionName": name}}).items()
    return lid, fn["Properties"]


def _statements(t: Template, role_ref: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        st for p in t.find_resources("AWS::IAM::Policy").values()
        if role_ref in p["Properties"]["Roles"]
        for st in p["Properties"]["PolicyDocument"]["Statement"]
    ]


def test_nothing_polls_only_the_hourly_reconcile_is_scheduled(scheduler: Template):
    schedules = [s["Properties"] for s in scheduler.find_resources("AWS::Scheduler::Schedule").values()]
    assert [s["Name"] for s in schedules] == ["_reconcile"]
    assert not scheduler.find_resources("AWS::Lambda::Function", {"Properties": {"FunctionName": "example-agent-preview-watcher"}})


def test_the_legacy_watches_table_is_kept(scheduler: Template):
    (table,) = scheduler.find_resources(
        "AWS::DynamoDB::Table", {"Properties": {"TableName": "example-agent-preview-watches"}}
    ).values()
    assert table["Properties"]["KeySchema"] == [{"AttributeName": "id", "KeyType": "HASH"}]
    assert table["DeletionPolicy"] == "Retain"


def test_the_check_runner_runs_monty_with_a_logs_only_role(scheduler: Template):
    _, fn = _function(scheduler, "example-agent-preview-check-runner")
    assert fn["Handler"] == "strandly.ops.lambdas.check_runner.handler.lambda_handler"
    assert fn["Runtime"] == "python3.12" and fn["Architectures"] == ["arm64"]
    assert (fn["Timeout"], fn["MemorySize"]) == (90, 1024)
    assert fn["Environment"]["Variables"] == {"MONTY_BIN": "/opt/bin/monty"}
    (layer_id,) = scheduler.find_resources("AWS::Lambda::LayerVersion")
    assert fn["Layers"] == [{"Ref": layer_id}]
    role_id = fn["Role"]["Fn::GetAtt"][0]
    role = scheduler.find_resources("AWS::IAM::Role")[role_id]["Properties"]
    assert "ManagedPolicyArns" not in role  # not AWSLambdaBasicExecutionRole's logs:* on *
    ((log_id, _),) = scheduler.find_resources(
        "AWS::Logs::LogGroup", {"Properties": {"LogGroupName": "/aws/lambda/example-agent-preview-check-runner"}}
    ).items()
    assert _statements(scheduler, {"Ref": role_id}) == [{
        "Action": ["logs:CreateLogStream", "logs:PutLogEvents"], "Effect": "Allow",
        "Resource": {"Fn::GetAtt": [log_id, "Arn"]},
    }]


def test_the_retired_watchers_logs_are_kept(scheduler: Template):
    (group,) = scheduler.find_resources(
        "AWS::Logs::LogGroup", {"Properties": {"LogGroupName": "/aws/lambda/example-agent-preview-watcher"}}
    ).values()
    assert group["DeletionPolicy"] == "Retain"


def test_the_invoker_calls_the_runner_and_converts_legacy_watches(scheduler: Template):
    runner_id, _ = _function(scheduler, "example-agent-preview-check-runner")
    _, fn = _function(scheduler, "example-agent-preview-scheduled-invoker")
    env = fn["Environment"]["Variables"]
    assert env["STRANDLY_CHECK_RUNNER_ARN"] == {"Fn::GetAtt": [runner_id, "Arn"]}
    assert env["STRANDLY_WATCHES_TABLE"] == "example-agent-preview-watches"
    assert env["STRANDLY_METRICS_NAMESPACE"] == _NAMING.metrics_namespace
    (dlq_id,) = scheduler.find_resources("AWS::SQS::Queue")
    assert env["STRANDLY_SCHEDULES_DLQ_ARN"] == {"Fn::GetAtt": [dlq_id, "Arn"]}
    assert fn["Timeout"] == 360 + 90  # one check, then one worst-case launch
    statements = _statements(scheduler, {"Ref": fn["Role"]["Fn::GetAtt"][0]})
    invoke = [st for st in statements if st["Action"] == "lambda:InvokeFunction"]
    assert any({"Fn::GetAtt": [runner_id, "Arn"]} in (st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]])
               for st in invoke)
    (table_id,) = scheduler.find_resources(
        "AWS::DynamoDB::Table", {"Properties": {"TableName": "example-agent-preview-watches"}}
    )
    (legacy,) = [st for st in statements if st.get("Sid") == "ConvertLegacyWatches"]
    assert legacy["Action"] == ["dynamodb:Scan", "dynamodb:UpdateItem"]
    assert legacy["Resource"] == {"Fn::GetAtt": [table_id, "Arn"]}


def test_undeliverable_fires_land_in_the_dead_letter_queue(scheduler: Template):
    ((dlq_id, dlq),) = scheduler.find_resources("AWS::SQS::Queue").items()
    assert dlq["Properties"]["QueueName"] == "example-agent-preview-schedules-dlq"
    jobs_role = scheduler.find_resources(
        "AWS::IAM::Role", {"Properties": {"RoleName": "example-agent-preview-jobs-scheduler"}}
    )
    (role_id,) = jobs_role
    send = [st for st in _statements(scheduler, {"Ref": role_id}) if "sqs:SendMessage" in st["Action"]]
    assert send and send[0]["Resource"] == {"Fn::GetAtt": [dlq_id, "Arn"]}


def test_the_agent_runtime_no_longer_touches_the_watches_table(tmp_path: Path):
    stack = RuntimeIamStack(cdk.App(), "RuntimeIam", naming=_NAMING, exec_role_names=["agent-role"], env=_ENV)
    (policy,) = Template.from_stack(stack).find_resources("AWS::IAM::Policy").values()
    assert "watches" not in str(policy)
    (tmp_path / "main.py").write_text("app = None\n")
    agent = AgentRuntimeStack(
        cdk.App(), "Agent", naming=_NAMING, code_asset_dir=str(tmp_path), secret_arn=_SECRET,
        memory_id="mem-1", sandbox_runtime_arn=_RUNTIME, sandbox_capacity_provider_id="cp-1",
        sandbox_ttl_schedule_group="ttl", sandbox_ttl_role_arn="arn:aws:iam::111111111111:role/ttl",
        env=_ENV,
    )
    (runtime,) = Template.from_stack(agent).find_resources("AWS::BedrockAgentCore::Runtime").values()
    env = runtime["Properties"]["EnvironmentVariables"]
    assert "STRANDLY_WATCHES_TABLE" not in env
    assert env["STRANDLY_SCHEDULES_DLQ_ARN"] == "arn:aws:sqs:us-west-2:111111111111:example-agent-preview-schedules-dlq"


def test_the_layer_pins_one_monty_with_only_lambda_wheels():
    import tomllib

    pins = {
        line.split("==")[0]: line for line in monty_layer.lock_requirements().splitlines()
    }
    assert set(pins) == {"pydantic-monty", "pydantic-monty-client", "pydantic-monty-runtime", "typing-extensions"}
    # uv.lock forks pydantic-monty at 1.6.0 for python < 3.11; the Lambda's 3.12 takes 1.7.0.
    assert {pins[n].split()[0] for n in pins if n.startswith("pydantic-monty")} == {
        "pydantic-monty==1.7.0", "pydantic-monty-client==1.7.0", "pydantic-monty-runtime==1.7.0"
    }
    lock = tomllib.loads(monty_layer.UV_LOCK.read_text(encoding="utf-8"))
    wheels = {w["hash"]: w["url"].rsplit("/", 1)[-1] for p in lock["package"] for w in p.get("wheels", [])}
    pinned = sorted(wheels[h.removeprefix("--hash=")] for line in pins.values() for h in line.split()[1:])
    assert pinned == [
        "pydantic_monty-1.7.0-py3-none-any.whl",
        "pydantic_monty_client-1.7.0-cp312-cp312-manylinux_2_28_aarch64.whl",
        "pydantic_monty_runtime-1.7.0-py3-none-manylinux_2_28_aarch64.whl",
        "typing_extensions-4.16.0-py3-none-any.whl",
    ]
    assert monty_layer._wheel_fits("x/pydantic_monty_client-1.7.0-cp312-cp312-manylinux_2_28_aarch64.whl")
    assert monty_layer._wheel_fits("x/pydantic_monty_runtime-1.7.0-py3-none-manylinux_2_28_aarch64.whl")
    for other in ("cp313-cp313-manylinux_2_28_aarch64", "cp312-cp312-manylinux_2_28_x86_64",
                  "cp312-cp312-musllinux_1_1_aarch64", "py3-none-macosx_11_0_arm64"):
        assert not monty_layer._wheel_fits(f"x/pydantic_monty_client-1.7.0-{other}.whl")


def _monitoring(tmp_path: Path, checks_enabled: bool) -> Template:
    from aws_cdk import aws_dynamodb as dynamodb
    from stacks.monitoring_stack import MonitoringStack

    app = cdk.App()
    holder = cdk.Stack(app, "Data", env=_ENV)
    ledger = dynamodb.Table(holder, "Ledger", partition_key=dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING))
    stack = MonitoringStack(
        app, "Monitoring", naming=_NAMING, run_ledger_table=ledger, poller_asset=str(tmp_path),
        checks_enabled=checks_enabled, env=_ENV,
    )
    return Template.from_stack(stack)


def test_check_jobs_alarm_on_failures_not_on_silence(tmp_path: Path):
    alarms = _monitoring(tmp_path, True).find_resources("AWS::CloudWatch::Alarm")
    by_name = {a["Properties"]["AlarmName"]: a["Properties"] for a in alarms.values()}
    runner = by_name["example-agent-preview-check-runner-errors"]
    assert (runner["Namespace"], runner["MetricName"]) == ("AWS/Lambda", "Errors")
    assert runner["Dimensions"] == [{"Name": "FunctionName", "Value": "example-agent-preview-check-runner"}]
    assert by_name["example-agent-preview-check-errors"]["MetricName"] == "CheckErrors"
    dlq = by_name["example-agent-preview-schedules-dead-letters"]
    assert (dlq["Namespace"], dlq["MetricName"]) == ("AWS/SQS", "ApproximateNumberOfMessagesVisible")
    for alarm in (runner, dlq, by_name["example-agent-preview-check-errors"]):
        assert alarm["TreatMissingData"] == "notBreaching"
    assert not any("watcher" in name for name in by_name)


def test_no_check_alarms_without_the_scheduler_stack(tmp_path: Path):
    alarms = _monitoring(tmp_path, False).find_resources("AWS::CloudWatch::Alarm")
    assert not any("check" in a["Properties"]["AlarmName"] or "dead-letter" in a["Properties"]["AlarmName"]
                   for a in alarms.values())
