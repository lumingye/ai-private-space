import json

import pytest

from reference.boundary import (
    PRIVATE_TOOL_NAMES,
    GatewayBoundary,
    PrivacyMode,
    notice_for,
    validate_transport_settings,
)


def test_gateway_filters_private_event():
    boundary = GatewayBoundary(PrivacyMode.GATEWAY)
    event = {
        "tool_name": "private_open",
        "result": {"content": "secret"},
        "private": True,
    }
    assert boundary.forward_event(event) is None


def test_string_mode_is_coerced_before_filtering():
    boundary = GatewayBoundary("gateway_isolated")
    event = {"tool_name": "private_open", "result": {"content": "secret"}}
    assert boundary.mode is PrivacyMode.GATEWAY
    assert boundary.forward_event(event) is None
    notice = notice_for("gateway_isolated")
    assert notice.mode is PrivacyMode.GATEWAY
    assert notice.tool_trace_visible is False


@pytest.mark.parametrize("tool_name", sorted(PRIVATE_TOOL_NAMES))
def test_all_documented_private_tools_are_filtered_when_namespaced(tool_name):
    boundary = GatewayBoundary(PrivacyMode.GATEWAY)
    event = {"type": "tool_result", "tool_name": f"mcp__vault__{tool_name}"}
    assert boundary.forward_event(event) is None


def test_unknown_tool_event_fails_closed():
    boundary = GatewayBoundary(PrivacyMode.GATEWAY)
    event = {
        "type": "tool_result",
        "tool_name": "new_tool_not_yet_classified",
        "result": {"content": "secret"},
    }
    assert boundary.forward_event(event) is None


def test_registered_public_tool_is_forwarded():
    boundary = GatewayBoundary(
        PrivacyMode.GATEWAY,
        public_tool_names={"weather"},
    )
    event = {"type": "tool_result", "tool_name": "weather", "result": {"temp": 20}}
    assert boundary.forward_event(event) == event


def test_event_payload_cannot_declassify_unknown_tool_as_public():
    boundary = GatewayBoundary(PrivacyMode.GATEWAY)
    event = {
        "type": "tool_result",
        "tool_name": "weather",
        "private": False,
        "result": {"temp": 20},
    }
    assert boundary.forward_event(event) is None


def test_private_tool_cannot_be_registered_public():
    with pytest.raises(ValueError):
        GatewayBoundary(
            PrivacyMode.GATEWAY,
            public_tool_names={"private_open"},
        )


def test_safe_log_record_does_not_copy_error_details_or_tool_name():
    boundary = GatewayBoundary(PrivacyMode.GATEWAY)
    event = {
        "event_id": "evt-safe-1",
        "tool_name": "private_open",
        "status": "failed: content=MARKER",
        "arguments": {"content": "MARKER"},
        "result": {"content": "MARKER"},
    }
    record = boundary.safe_log_record(event)
    serialized = json.dumps(record)
    assert "MARKER" not in serialized
    assert "private_open" not in serialized
    assert record["status"] == "unknown"
    assert record["arguments_redacted"] is True
    assert record["result_redacted"] is True


def test_gateway_transport_configuration_rejects_client_exposure():
    with pytest.raises(ValueError):
        validate_transport_settings(
            "gateway_isolated",
            expose_private_tools_to_client=True,
            stream_private_tool_events=False,
        )
    with pytest.raises(ValueError):
        validate_transport_settings(
            "gateway_isolated",
            expose_private_tools_to_client=False,
            stream_private_tool_events=True,
        )
    assert (
        validate_transport_settings(
            "gateway_isolated",
            expose_private_tools_to_client=False,
            stream_private_tool_events=False,
        )
        is PrivacyMode.GATEWAY
    )


def test_private_log_configuration_is_always_rejected():
    with pytest.raises(ValueError):
        validate_transport_settings(
            "soft_privacy",
            expose_private_tools_to_client=True,
            stream_private_tool_events=True,
            log_private_results=True,
        )


def test_soft_mode_forwards_but_warns_about_tool_trace():
    event = {"tool_name": "private_open", "result": {"content": "secret"}}
    assert GatewayBoundary(PrivacyMode.SOFT).forward_event(event) == event
    assert notice_for(PrivacyMode.SOFT).tool_trace_visible is True


@pytest.mark.parametrize(
    "name", ["private_reject_inbox", "accountability_review_and_record"]
)
def test_server_only_tools_cannot_be_registered(name):
    with pytest.raises(ValueError):
        GatewayBoundary("gateway_isolated", public_tool_names={f"mcp__vault__{name}"})


def test_public_registration_is_scoped_to_the_complete_name():
    gateway = GatewayBoundary("gateway_isolated", public_tool_names={"one.weather"})
    event = {"type": "tool_result", "tool_name": "one.weather", "result": {"temp": 20}}
    assert gateway.forward_event(event) == event
    for other in ("two.weather", "weather", "one.weather "):
        assert gateway.forward_event({**event, "tool_name": other}) is None


@pytest.mark.parametrize("invalid", ["weather", [None], [""], [" weather"]])
def test_ambiguous_public_tool_configuration_is_rejected(invalid):
    with pytest.raises((ValueError, TypeError)):
        GatewayBoundary("gateway_isolated", public_tool_names=invalid)


@pytest.mark.parametrize(
    "event",
    [
        {"tool_name": "weather", "function_name": "another_tool"},
        {"tool_name": "weather", "tool_call": {"function": {"name": "private_open"}}},
        {"tool_name": "weather", "result": {"private": True}},
        {"type": "message", "data": {"tool_name": "private_create"}},
        {"role": "tool", "content": "example"},
        {"tool_use_id": "id", "content": "example"},
        {"function_results": [{"name": "weather"}]},
        {"role": "assistant", "tool_calls": [{"function": {"name": "private_open"}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0}]}}]},
        {"type": "message", "content": [{"type": "tool_result", "content": "example"}]},
        {"tool_name": None, "result": {}},
        {"type": "message", "data": {"visibility": "private"}},
    ],
)
def test_mixed_or_non_normalized_events_are_withheld(event):
    gateway = GatewayBoundary("gateway_isolated", public_tool_names={"weather"})
    assert gateway.forward_event(event) is None
    assert gateway.safe_log_record(event)["arguments_redacted"] is True


def test_gateway_keeps_normal_messages_and_public_tool_responses():
    gateway = GatewayBoundary("gateway_isolated", public_tool_names={"weather"})
    for event in (
        {"role": "assistant", "content": [{"type": "text", "text": "fine"}]},
        {"type": "tool_result", "tool_name": "weather", "result": {"name": "city"}},
        {"type": "tool_call", "function": {"name": "weather", "arguments": {}}},
    ):
        assert gateway.forward_event(event) == event


@pytest.mark.parametrize("mode", list(PrivacyMode))
def test_log_is_a_projection_even_for_public_events(mode):
    boundary = GatewayBoundary(mode, public_tool_names={"weather"})
    event = {
        "event_id": "evt-1",
        "tool_name": "weather",
        "status": "success",
        "arguments": {"location": "LOG_MARKER"},
        "result": "LOG_MARKER",
        "error": "LOG_MARKER",
    }
    record = boundary.safe_log_record(event)
    assert record["status"] == "ok"
    assert record["event_id"] == "evt-1"
    assert "LOG_MARKER" not in json.dumps(record)
    assert "weather" not in json.dumps(record)


def test_transport_settings_require_boolean_values():
    with pytest.raises(TypeError):
        validate_transport_settings(
            "gateway_isolated",
            expose_private_tools_to_client=None,
            stream_private_tool_events=False,
        )


def test_malformed_private_marker_and_circular_event_fail_closed():
    gateway = GatewayBoundary("gateway_isolated", public_tool_names={"weather"})
    assert gateway.forward_event({"tool_name": "weather", "private": 1}) is None
    event = {"type": "message"}
    event["child"] = event
    assert gateway.forward_event(event) is None
