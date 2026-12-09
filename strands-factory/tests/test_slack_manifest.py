"""The Slack app manifests in ``slack/`` grant exactly the scopes and events the code uses.

The expected scopes and events are derived from the code: every Slack Web API call found by
parsing the source, and the channel types the Slack ingress accepts. A new call without a scope,
or a scope or event no code needs, fails here.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

from strandly.ops.lambdas.slack_ingress.handler import CHANNEL_TYPES
from strandly.tools.slack import _HOME_METHODS, ALLOWED_METHODS

_ROOT = Path(__file__).resolve().parents[1]
_SOURCE_ROOTS = (_ROOT / "harness" / "src", _ROOT / "dashboard" / "api", _ROOT / "infra" / "lambdas")
_SLACK_STACK = _ROOT / "infra" / "stacks" / "slack_stack.py"
_DM = _ROOT / "slack" / "manifest.yaml"
_HOME = _ROOT / "slack" / "manifest-home-channel.yaml"

# Every Slack Web API request goes through one of these helpers; the first argument is the method.
_CALL_HELPERS = frozenset({"_slack_api", "_slack_post", "_slack_get"})
# The one call with a variable method: ``use_slack``, which accepts only ALLOWED_METHODS.
_VARIABLE_METHOD_CALLS = frozenset({("harness/src/strandly/tools/slack.py", "method")})

# The bot scope each called method needs. ``conversations.replies`` reads only home-channel
# threads (``handler.fetch_thread_root``), so it needs the private channel's history scope; a
# public home channel would need ``channels:history`` instead.
_METHOD_SCOPES = {
    "chat.postMessage": "chat:write",
    "reactions.add": "reactions:write",
    "reactions.remove": "reactions:write",
    "conversations.replies": "groups:history",
    "users.info": "users:read",
}
# Scopes only the home channel needs.
_HOME_ONLY_SCOPES = frozenset({"groups:history"})

# The event that delivers each ``channel_type`` the ingress accepts, and the scope it needs.
_CHANNEL_EVENTS = {"im": "message.im", "group": "message.groups", "channel": "message.channels"}
_EVENT_SCOPES = {"message.im": "im:history", "message.groups": "groups:history"}
# The checked-in home channel is private (``group``); the public variant is in the manifest comments.
_HOME_CHANNEL_TYPE = "group"

# In the documented app, but no current call needs them. Drop them only after a live DM test.
_DOCUMENTED_EXTRA_SCOPES = frozenset({"im:read", "im:write"})


def _load(path: Path) -> dict[str, Any]:
    manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(manifest, dict)
    return manifest


def _bot_scopes(manifest: dict[str, Any]) -> set[str]:
    return set(manifest["oauth_config"]["scopes"]["bot"])


def _bot_events(manifest: dict[str, Any]) -> set[str]:
    return set(manifest["settings"]["event_subscriptions"]["bot_events"])


def _source_files() -> list[Path]:
    return [path for root in _SOURCE_ROOTS for path in sorted(root.rglob("*.py"))]


def _called_methods() -> set[str]:
    """Every Slack Web API method the code calls.

    Raises:
        AssertionError: A helper call names its method with anything but a string literal,
            outside the allow-listed ``use_slack`` site.
    """
    methods: set[str] = set()
    for path in _source_files():
        relative = path.relative_to(_ROOT).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name not in _CALL_HELPERS:
                continue
            keyword = next((k.value for k in node.keywords if k.arg == "method"), None)
            first = node.args[0] if node.args else keyword
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                methods.add(first.value)
                continue
            variable = first.id if isinstance(first, ast.Name) else ""
            assert (relative, variable) in _VARIABLE_METHOD_CALLS, (
                f"{relative}:{node.lineno}: {name} needs a literal method name"
            )
    return methods | ALLOWED_METHODS | _HOME_METHODS


def _required_scopes(home: bool) -> set[str]:
    scopes = {_METHOD_SCOPES[method] for method in _called_methods()}
    if not home:
        scopes -= _HOME_ONLY_SCOPES
    return scopes | {_EVENT_SCOPES[event] for event in _required_events(home)}


def _required_events(home: bool) -> set[str]:
    return {_CHANNEL_EVENTS["im"]} | ({_CHANNEL_EVENTS[_HOME_CHANNEL_TYPE]} if home else set())


def _events_path() -> str:
    """``EVENTS_PATH`` from the Slack stack, via ast: importing it needs ``aws_cdk``."""
    for node in ast.parse(_SLACK_STACK.read_text(encoding="utf-8")).body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "EVENTS_PATH" for t in node.targets)
            and isinstance(node.value, ast.Constant)
        ):
            return str(node.value.value)
    raise AssertionError("EVENTS_PATH not found in slack_stack.py")


def test_every_slack_request_goes_through_a_known_helper() -> None:
    for path in _source_files():
        source = path.read_text(encoding="utf-8")
        if "slack.com/api" not in source:
            continue
        defined = {
            node.name for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.FunctionDef) and node.name.startswith("_slack")
        }
        assert defined and defined <= _CALL_HELPERS, f"{path.relative_to(_ROOT)}: {sorted(defined)}"


def test_every_called_method_has_a_scope_mapping() -> None:
    assert _called_methods() == set(_METHOD_SCOPES)


def test_every_accepted_channel_type_has_an_event() -> None:
    assert set(CHANNEL_TYPES) | {"im"} == set(_CHANNEL_EVENTS)
    assert _HOME_CHANNEL_TYPE in CHANNEL_TYPES


@pytest.mark.parametrize(("path", "home"), [(_DM, False), (_HOME, True)])
def test_manifest_scopes_and_events_are_exactly_what_the_code_needs(path: Path, home: bool) -> None:
    manifest = _load(path)
    assert _bot_scopes(manifest) == _required_scopes(home) | _DOCUMENTED_EXTRA_SCOPES
    assert _bot_events(manifest) == _required_events(home)


def test_scope_sets_match_the_documented_app() -> None:
    dm = {"chat:write", "im:history", "im:read", "im:write", "reactions:write", "users:read"}
    assert _bot_scopes(_load(_DM)) == dm
    assert _bot_scopes(_load(_HOME)) == dm | {"groups:history"}
    assert _bot_events(_load(_DM)) == {"message.im"}
    assert _bot_events(_load(_HOME)) == {"message.im", "message.groups"}


def test_manifests_differ_only_in_channel_scope_events_and_description() -> None:
    dm, home = _load(_DM), _load(_HOME)
    for manifest in (dm, home):
        del manifest["oauth_config"]["scopes"]["bot"]
        del manifest["settings"]["event_subscriptions"]["bot_events"]
        del manifest["display_information"]["description"]
    assert dm == home


@pytest.mark.parametrize("path", [_DM, _HOME])
def test_manifest_grants_no_extra_surface(path: Path) -> None:
    manifest = _load(path)
    assert manifest["_metadata"]["major_version"] == 1
    assert set(manifest["oauth_config"]) == {"scopes"}, "no redirect URLs"
    assert set(manifest["oauth_config"]["scopes"]) == {"bot"}, "no user scopes"
    for scope in _bot_scopes(manifest):
        assert not scope.startswith(("admin", "files:", "channels:write", "groups:write")), scope
    features = manifest["features"]
    assert set(features) == {"app_home", "bot_user"}, "no slash commands, shortcuts or unfurls"
    assert features["app_home"] == {
        "home_tab_enabled": False,
        # Direct messages arrive through the Messages tab.
        "messages_tab_enabled": True,
        "messages_tab_read_only_enabled": False,
    }
    # The Lambdas read a static bot token, so token rotation stays off.
    assert manifest["settings"] == {
        "event_subscriptions": manifest["settings"]["event_subscriptions"],
        "interactivity": {"is_enabled": False},
        "org_deploy_enabled": False,
        "socket_mode_enabled": False,
        "token_rotation_enabled": False,
    }
    assert set(manifest["settings"]["event_subscriptions"]) == {"request_url", "bot_events"}


@pytest.mark.parametrize("path", [_DM, _HOME])
def test_request_url_is_a_placeholder_on_the_events_path(path: Path) -> None:
    url = urlsplit(_load(path)["settings"]["event_subscriptions"]["request_url"])
    assert url.scheme == "https"
    assert url.hostname is not None and url.hostname.startswith("example.")
    assert url.path == _events_path()
