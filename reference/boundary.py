"""Privacy modes and fail-closed gateway event filtering.

This module is intentionally framework-independent. A real gateway must call
``forward_event`` before every browser transport and must register public tool
events in ``public_tool_names``. Event payloads cannot declassify a tool by
claiming that it is public.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Any


class PrivacyMode(str, Enum):
    SOFT = "soft_privacy"
    GATEWAY = "gateway_isolated"


class EventSensitivity(str, Enum):
    PUBLIC = "public"
    PRIVATE = "private"
    UNKNOWN_TOOL = "unknown_tool"


PRIVATE_TOOL_NAMES = frozenset(
    {
        "private_anchor",
        "private_due_list",
        "private_create",
        "private_open",
        "private_update",
        "private_share",
        "private_trash",
        "private_restore",
        "private_destroy",
        "private_accept_inbox",
        "private_reject_inbox",
        "accountability_review_and_record",
    }
)

_SAFE_EVENT_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
_STATUS_ALIASES = {
    "ok": "ok",
    "success": "ok",
    "succeeded": "ok",
    "error": "error",
    "failed": "error",
    "failure": "error",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "timeout": "timeout",
    "timed_out": "timeout",
}


_NAME_KEYS = ("tool_name", "function_name")
_TOOL_KEYS = ("tool", "function", "tool_call", "function_call")
_BATCH_KEYS = frozenset(
    {"tool_calls", "function_calls", "tool_results", "function_results"}
)
_TOOL_MARKERS = frozenset(
    {
        *_NAME_KEYS,
        *_TOOL_KEYS,
        *_BATCH_KEYS,
        "tool_use",
        "tool_use_id",
        "tool_call_id",
        "function_call_id",
        "tool_result",
        "function_result",
    }
)


def _valid_name(value: Any) -> bool:
    return (
        isinstance(value, str) and bool(value) and not any(c.isspace() for c in value)
    )


def _private_name(name: str) -> bool:
    # A namespace can never make an internal operation public. Only deny
    # rules match suffixes. Public registration always uses the full name.
    return re.split(r"__|[/.:]", name.strip().lower())[-1] in PRIVATE_TOOL_NAMES


def _direct_names(event: dict[str, Any]) -> list[Any]:
    names = [event[k] for k in _NAME_KEYS if k in event]
    for key in _TOOL_KEYS:
        if key not in event:
            continue
        value = event[key]
        if isinstance(value, dict):
            labels = [value[k] for k in ("name", *_NAME_KEYS) if k in value]
            names.extend(labels or [None])
        else:
            names.append(value)
    return names


def _looks_like_tool_event(event: dict[str, Any]) -> bool:
    if not _TOOL_MARKERS.isdisjoint(event):
        return True
    for key in ("type", "event", "kind", "role"):
        value = event.get(key)
        if isinstance(value, str) and (
            "tool" in value.lower() or "function" in value.lower()
        ):
            return True
    return False


def _explicit_sensitivity(event: dict[str, Any]) -> EventSensitivity | None:
    for key in ("sensitivity", "visibility", "classification"):
        value = event.get(key)
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"private", "secret", "internal_private", "private_only"}:
                return EventSensitivity.PRIVATE

    marker = event.get("private", False)
    if marker is not False and not (
        isinstance(marker, str) and marker.strip().lower() == "false"
    ):
        return EventSensitivity.PRIVATE
    return None


def _safe_status(value: Any) -> str:
    if not isinstance(value, str):
        return "unknown"
    return _STATUS_ALIASES.get(value.strip().lower(), "unknown")


def _safe_event_id(value: Any) -> str | None:
    if isinstance(value, str) and _SAFE_EVENT_ID.fullmatch(value):
        return value
    return None


@dataclass(frozen=True)
class PrivacyNotice:
    mode: PrivacyMode
    tool_trace_visible: bool
    sensitive_content_allowed: bool

    @property
    def message(self) -> str:
        if self.mode == PrivacyMode.SOFT:
            return (
                "当前为软隐私模式：内容不会进入普通记忆或自动召回，"
                "但宿主前端可能显示工具名称、参数和返回结果。"
                "请勿存入必须对前端使用者保密的内容。"
            )
        return (
            "当前为 gateway 前端隔离模式：私人工具事件不会下发到浏览器。"
            "未分类的工具事件也会被默认阻断。"
            "这不等于 VPS 管理员或模型供应商不可访问运行时明文。"
        )


class GatewayBoundary:
    """Filter private and unclassified tool events before browser transport."""

    def __init__(
        self,
        mode: PrivacyMode | str,
        *,
        public_tool_names: Iterable[str] = (),
    ):
        self.mode = PrivacyMode(mode)
        if isinstance(public_tool_names, (str, bytes)):
            raise TypeError("public_tool_names must be a collection of tool names")
        public_names = set()
        for name in public_tool_names:
            if not _valid_name(name):
                raise ValueError("invalid public tool name")
            if _private_name(name):
                raise ValueError("a private tool cannot be registered as public")
            public_names.add(name)
        self.public_tool_names = frozenset(public_names)

    def classify_event(self, event: dict[str, Any]) -> EventSensitivity:
        """Accept one normalized tool event, never a batch or an embedded trace."""
        if not isinstance(event, dict):
            raise TypeError("event must be a dictionary")

        # Inspect JSON containers iteratively. A nested marker can restrict
        # the outer event, but never authorize it. Require adapters to split
        # batches and normalize provider-specific deltas before forwarding.
        pending: list[Any] = [event]
        visited: set[int] = set()
        unknown = False
        while pending:
            node = pending.pop()
            if not isinstance(node, (dict, list, tuple)):
                continue
            if id(node) in visited:
                return EventSensitivity.UNKNOWN_TOOL
            visited.add(id(node))
            if not isinstance(node, dict):
                pending.extend(node)
                continue
            if _explicit_sensitivity(node) is EventSensitivity.PRIVATE:
                return EventSensitivity.PRIVATE
            names = _direct_names(node)
            if any(_private_name(n) for n in names if isinstance(n, str)):
                return EventSensitivity.PRIVATE
            label = node.get("name")
            if isinstance(label, str) and _private_name(label):
                return EventSensitivity.PRIVATE
            if _looks_like_tool_event(node) and (
                node is not event
                or not _BATCH_KEYS.isdisjoint(node)
                or not names
                or any(not _valid_name(n) for n in names)
                or len(set(names)) != 1
                or names[0] not in self.public_tool_names
                or ("name" in node and label != names[0])
            ):
                unknown = True
            pending.extend(node.values())
        return EventSensitivity.UNKNOWN_TOOL if unknown else EventSensitivity.PUBLIC

    def forward_event(self, event: dict[str, Any]) -> dict[str, Any] | None:
        sensitivity = self.classify_event(event)
        if (
            self.mode == PrivacyMode.GATEWAY
            and sensitivity is not EventSensitivity.PUBLIC
        ):
            return None
        return event

    def safe_log_record(self, event: dict[str, Any]) -> dict[str, Any]:
        sensitivity = self.classify_event(event)
        restricted = sensitivity is not EventSensitivity.PUBLIC
        return {
            "event_id": _safe_event_id(event.get("event_id")),
            "category": "private_or_unclassified_tool" if restricted else "public",
            "status": _safe_status(event.get("status")),
            "private": restricted,
            "arguments_redacted": True,
            "result_redacted": True,
        }


def validate_transport_settings(
    mode: PrivacyMode | str,
    *,
    expose_private_tools_to_client: bool,
    stream_private_tool_events: bool,
    log_private_arguments: bool = False,
    log_private_results: bool = False,
) -> PrivacyMode:
    """Reject contradictory privacy configuration at process startup."""
    parsed_mode = PrivacyMode(mode)
    flags = (
        expose_private_tools_to_client,
        stream_private_tool_events,
        log_private_arguments,
        log_private_results,
    )
    if not all(isinstance(flag, bool) for flag in flags):
        raise TypeError("transport settings must be booleans")
    if log_private_arguments or log_private_results:
        raise ValueError("private arguments and results must never be logged")
    if parsed_mode == PrivacyMode.GATEWAY and (
        expose_private_tools_to_client or stream_private_tool_events
    ):
        raise ValueError(
            "gateway_isolated requires private tools and events to remain server-side"
        )
    return parsed_mode


def notice_for(mode: PrivacyMode | str) -> PrivacyNotice:
    parsed_mode = PrivacyMode(mode)
    if parsed_mode == PrivacyMode.SOFT:
        return PrivacyNotice(
            parsed_mode,
            tool_trace_visible=True,
            sensitive_content_allowed=False,
        )
    return PrivacyNotice(
        parsed_mode,
        tool_trace_visible=False,
        sensitive_content_allowed=False,
    )
