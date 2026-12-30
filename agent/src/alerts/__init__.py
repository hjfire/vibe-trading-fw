"""Durable alert rules, the firing state machine, and IM delivery.

The package is the alerting counterpart to :mod:`src.scheduled_research`:
where that one runs a research prompt on a clock and pushes its briefing,
this one evaluates a *condition* against market/portfolio data (or accepts an
inbound alert event, e.g. a TradingView webhook) and pushes the transition.

Module map
----------
``models``
    Rule / incident dataclasses, enums, validation, duration parsing.
``conditions``
    Pure condition evaluation over named series (``close``, ``rsi:14``,
    ``pnl_pct`` ...). Same operator grammar as ``frontend/src/lib/screener.ts``.
``engine``
    The ``inactive -> pending -> firing -> resolved`` state machine with
    ``for_bars`` debouncing, ``realert`` cooldown, severity inhibition and
    resolution notifications. Pure functions over an injected ``now_ms``.
``store``
    Crash-safe JSON persistence (atomic replace), same pattern as
    :mod:`src.scheduled_research.store`.
``delivery``
    Message rendering plus idempotent send through the existing channel
    runtime (:mod:`src.channels`) — the alert layer never talks to a channel
    SDK directly.
``inbox``
    Inbound alert events (TradingView / Pine alert webhooks): payload
    normalization, symbol canonicalization, constant-time secret check.
``service``
    The domain service the HTTP routes and the background poller share.
"""

from __future__ import annotations

import importlib

_EXPORTS = {
    "ConditionResult": "src.alerts.conditions",
    "EvalContext": "src.alerts.conditions",
    "SeriesBundle": "src.alerts.conditions",
    "evaluate_condition": "src.alerts.conditions",
    "resolve_series": "src.alerts.conditions",
    "DeliveryError": "src.alerts.delivery",
    "render_alert_message": "src.alerts.delivery",
    "resolve_addresses": "src.alerts.delivery",
    "send_alert_text": "src.alerts.delivery",
    "ACTION_COOLING": "src.alerts.engine",
    "ACTION_ERROR": "src.alerts.engine",
    "ACTION_NOTIFY_FIRING": "src.alerts.engine",
    "ACTION_NOTIFY_RESOLVED": "src.alerts.engine",
    "ACTION_PENDING": "src.alerts.engine",
    "ACTION_SUPPRESSED": "src.alerts.engine",
    "AlertDecision": "src.alerts.engine",
    "RuleState": "src.alerts.engine",
    "advance_rule": "src.alerts.engine",
    "decide_incident_actions": "src.alerts.engine",
    "find_inhibitor": "src.alerts.engine",
    "make_incident": "src.alerts.engine",
    "InboundAlert": "src.alerts.inbox",
    "InboundAlertError": "src.alerts.inbox",
    "canonical_symbol": "src.alerts.inbox",
    "normalize_alert_event": "src.alerts.inbox",
    "secret_matches": "src.alerts.inbox",
    "secret_sha256": "src.alerts.inbox",
    "AlertIncident": "src.alerts.models",
    "AlertRule": "src.alerts.models",
    "AlertState": "src.alerts.models",
    "Severity": "src.alerts.models",
    "parse_duration_ms": "src.alerts.models",
    "validate_condition": "src.alerts.models",
    "validate_rule": "src.alerts.models",
    "validate_rule_id": "src.alerts.models",
    "AlertPoller": "src.alerts.poller",
    "market_open": "src.alerts.sessions",
    "subject_market": "src.alerts.sessions",
    "symbol_market_is_open": "src.alerts.sessions",
    "AlertService": "src.alerts.service",
    "TickReport": "src.alerts.service",
    "AlertStore": "src.alerts.store",
    "CorruptAlertStoreError": "src.alerts.store",
}


def __getattr__(name: str):
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))

__all__ = [
    "ACTION_COOLING",
    "ACTION_ERROR",
    "ACTION_NOTIFY_FIRING",
    "ACTION_NOTIFY_RESOLVED",
    "ACTION_PENDING",
    "ACTION_SUPPRESSED",
    "AlertDecision",
    "AlertIncident",
    "AlertPoller",
    "AlertRule",
    "AlertService",
    "AlertState",
    "AlertStore",
    "ConditionResult",
    "CorruptAlertStoreError",
    "DeliveryError",
    "EvalContext",
    "InboundAlert",
    "InboundAlertError",
    "RuleState",
    "SeriesBundle",
    "Severity",
    "TickReport",
    "advance_rule",
    "canonical_symbol",
    "decide_incident_actions",
    "evaluate_condition",
    "find_inhibitor",
    "make_incident",
    "market_open",
    "normalize_alert_event",
    "parse_duration_ms",
    "render_alert_message",
    "resolve_addresses",
    "resolve_series",
    "secret_matches",
    "secret_sha256",
    "send_alert_text",
    "subject_market",
    "symbol_market_is_open",
    "validate_condition",
    "validate_rule",
    "validate_rule_id",
]
