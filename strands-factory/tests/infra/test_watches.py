"""Watches infrastructure: the table, the one-minute watcher with its Monty layer, and the agent's grant."""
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

from strandly.ops.watches.service import ENV_TABLE  # noqa: E402

_ENV = cdk.Environment(account="111111111111", region="us-west-2")
_NAMING = Naming(name="example-agent", env="preview")
_RUNTIME = "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/agent-1"
_SECRET = "arn:aws:secretsmanager:us-west-2:111111111111:secret:example/config-AbCdEf"
_WATCH_ACTIONS = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Scan"]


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


def _watcher(t: Template) -> tuple[str, dict[str, Any]]:
    ((lid, fn),) = t.find_resources(
        "AWS::Lambda::Function", {"Properties": {"FunctionName": "example-agent-preview-watcher"}}
    ).items()
    return lid, fn["Properties"]


def test_the_watches_table_is_keyed_by_id_and_expires_finished_watches(scheduler: Template):
    (table,) = scheduler.find_resources(
        "AWS::DynamoDB::Table", {"Properties": {"TableName": "example-agent-preview-watches"}}
    ).values()
    props = table["Properties"]
    assert props["KeySchema"] == [{"AttributeName": "id", "KeyType": "HASH"}]
    assert props["TimeToLiveSpecification"] == {"AttributeName": "ttl", "Enabled": True}
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert props["PointInTimeRecoverySpecification"]["PointInTimeRecoveryEnabled"] is True
    assert table["DeletionPolicy"] == "Retain"


def test_the_watcher_runs_one_tick_at_a_time_with_monty(scheduler: Template):
    _, fn = _watcher(scheduler)
    assert fn["Handler"] == "strandly.ops.lambdas.watches.handler.lambda_handler"
    assert fn["Runtime"] == "python3.12" and fn["Architectures"] == ["arm64"]
    assert fn["ReservedConcurrentExecutions"] == 1
    assert (fn["Timeout"], fn["MemorySize"]) == (900, 1024)
    assert fn["Environment"]["Variables"] == {
        "STRANDLY_RUNTIME_ARN": _RUNTIME,
        ENV_TABLE: "example-agent-preview-watches",
        "STRANDLY_SECRETS_ARN": _SECRET,
        "MONTY_BIN": "/opt/bin/monty",
        "STRANDLY_METRICS_NAMESPACE": _NAMING.metrics_namespace,
    }
    (layer_id,) = scheduler.find_resources("AWS::Lambda::LayerVersion")
    assert fn["Layers"] == [{"Ref": layer_id}]
    (config,) = scheduler.find_resources("AWS::Lambda::EventInvokeConfig").values()
    assert config["Properties"]["MaximumRetryAttempts"] == 0


def test_a_rate_1_minute_schedule_fires_the_watcher(scheduler: Template):
    lid, _ = _watcher(scheduler)
    (schedule,) = [
        s["Properties"] for s in scheduler.find_resources("AWS::Scheduler::Schedule").values()
        if s["Properties"]["ScheduleExpression"] == "rate(1 minute)"
    ]
    assert schedule["State"] == "ENABLED"
    assert schedule["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert "GroupName" not in schedule  # the jobs group's reconcile would delete it
    assert schedule["Target"]["Arn"] == {"Fn::GetAtt": [lid, "Arn"]}


def test_the_watcher_may_use_only_the_watches_table(scheduler: Template):
    lid, fn = _watcher(scheduler)
    role = fn["Role"]["Fn::GetAtt"][0]
    statements = [
        st for p in scheduler.find_resources("AWS::IAM::Policy").values()
        if {"Ref": role} in p["Properties"]["Roles"]
        for st in p["Properties"]["PolicyDocument"]["Statement"]
    ]
    dynamo = [st for st in statements if any(a.startswith("dynamodb:") for a in st["Action"])]
    (table_id,) = scheduler.find_resources(
        "AWS::DynamoDB::Table", {"Properties": {"TableName": "example-agent-preview-watches"}}
    )
    assert dynamo == [{"Action": _WATCH_ACTIONS, "Effect": "Allow",
                       "Resource": {"Fn::GetAtt": [table_id, "Arn"]}}]
    assert {"Action": "bedrock-agentcore:InvokeAgentRuntime", "Effect": "Allow",
            "Resource": [_RUNTIME, f"{_RUNTIME}/*"]} in statements
    assert {"Action": "secretsmanager:GetSecretValue", "Effect": "Allow", "Resource": _SECRET} in statements


def test_the_agent_runtime_may_read_and_write_watches():
    stack = RuntimeIamStack(cdk.App(), "RuntimeIam", naming=_NAMING, exec_role_names=["agent-role"], env=_ENV)
    (policy,) = Template.from_stack(stack).find_resources("AWS::IAM::Policy").values()
    (grant,) = [st for st in policy["Properties"]["PolicyDocument"]["Statement"] if st.get("Sid") == "WatchesTable"]
    assert grant["Action"] == _WATCH_ACTIONS
    assert grant["Resource"] == "arn:aws:dynamodb:us-west-2:111111111111:table/example-agent-preview-watches"


def test_the_agent_runtime_names_the_watches_table(tmp_path: Path):
    (tmp_path / "main.py").write_text("app = None\n")
    stack = AgentRuntimeStack(
        cdk.App(), "Agent", naming=_NAMING, code_asset_dir=str(tmp_path), secret_arn=_SECRET,
        memory_id="mem-1", sandbox_runtime_arn=_RUNTIME, sandbox_capacity_provider_id="cp-1",
        sandbox_ttl_schedule_group="ttl", sandbox_ttl_role_arn="arn:aws:iam::111111111111:role/ttl",
        env=_ENV,
    )
    (runtime,) = Template.from_stack(stack).find_resources("AWS::BedrockAgentCore::Runtime").values()
    assert runtime["Properties"]["EnvironmentVariables"][ENV_TABLE] == "example-agent-preview-watches"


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


def _monitoring(tmp_path: Path, watcher_enabled: bool) -> Template:
    from aws_cdk import aws_dynamodb as dynamodb
    from stacks.monitoring_stack import MonitoringStack

    app = cdk.App()
    holder = cdk.Stack(app, "Data", env=_ENV)
    ledger = dynamodb.Table(holder, "Ledger", partition_key=dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING))
    stack = MonitoringStack(
        app, "Monitoring", naming=_NAMING, run_ledger_table=ledger, poller_asset=str(tmp_path),
        watcher_enabled=watcher_enabled, env=_ENV,
    )
    return Template.from_stack(stack)


def test_the_watcher_has_a_heartbeat_and_an_error_alarm(tmp_path: Path):
    alarms = _monitoring(tmp_path, True).find_resources("AWS::CloudWatch::Alarm")
    by_name = {a["Properties"]["AlarmName"]: a["Properties"] for a in alarms.values()}
    silent = by_name["example-agent-preview-watcher-silent"]
    assert silent["MetricName"] == "WatchTicks" and silent["TreatMissingData"] == "breaching"
    assert silent["ComparisonOperator"] == "LessThanThreshold"
    errors = by_name["example-agent-preview-watcher-errors"]
    names = {m.get("MetricStat", {}).get("Metric", {}).get("MetricName") for m in errors["Metrics"]}
    assert {"WatchErrors", "WatchTickFailed"} <= names
    (expr,) = [m["Expression"] for m in errors["Metrics"] if "Expression" in m]
    assert expr == "FILL(e, 0) + FILL(f, 0)"  # WatchTickFailed is absent on healthy ticks
    assert errors["TreatMissingData"] == "notBreaching"


def test_no_watcher_alarms_without_a_watcher(tmp_path: Path):
    alarms = _monitoring(tmp_path, False).find_resources("AWS::CloudWatch::Alarm")
    assert not any("watcher" in a["Properties"]["AlarmName"] for a in alarms.values())
