"""Webhook and delivery objects for `rvs code webhook` tests."""

from typing import Any


SECRET = "whsec_generated_secret_value"


def hook(number: int = 1, **overrides: Any) -> dict[str, Any]:
    item = {
        "number": number,
        "url": f"https://ci.example.test/hooks/{number}",
        "url_host": "ci.example.test",
        "events": ["push", "pull_request"],
        "active": True,
        "disabled_reason": None,
        "consecutive_failures": 0,
        "last_delivery_at": "2026-12-17T10:00:00Z",
        "last_outcome": "succeeded",
        "payload_version": 1,
        "secret_set": True,
        "created_at": "2026-12-01T10:00:00Z",
        "updated_at": "2026-12-01T10:00:00Z",
    }
    item.update(overrides)
    return item


def delivery(identifier: str = "wd_1", **overrides: Any) -> dict[str, Any]:
    item = {
        "id": identifier,
        "event": "pull_request",
        "action": "opened",
        "kind": "event",
        "redelivery_of": None,
        "state": "succeeded",
        "attempts": 1,
        "next_attempt_at": None,
        "created_at": "2026-12-17T10:00:00Z",
        "finished_at": "2026-12-17T10:00:01Z",
        "response_status": 200,
        "error_class": None,
        "duration_ms": 120,
    }
    item.update(overrides)
    return item
