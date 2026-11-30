"""Public smoke tests for the Payment Request pipeline."""

from __future__ import annotations

import pytest

from prq import (
    authorize,
    begin,
    complete,
    parse_method,
    parse_total,
    select_shipping,
    summary,
    validate,
)

TOTAL = "EUR 1999"
METHOD = "https://pay.example/token"
METHODS = ["HTTPS://Pay.Example:443|https://pay.example/token|Card"]
SHIPPING = ["std:499", "exp:1200"]


def _state():
    return {"requests": {}}


def _started(now=1000):
    started = begin(_state(), TOTAL, METHODS, SHIPPING, now)
    return started["state"], started["request"]


def test_total_and_method_parsing() -> None:
    assert parse_total("EUR 1999") == {"currency": "EUR", "amount": 1999}
    assert parse_total("JPY 1") == {"currency": "JPY", "amount": 1}
    with pytest.raises(ValueError):
        parse_total("eur 1999")
    with pytest.raises(ValueError):
        parse_total("EUR 0")
    method = parse_method("HTTPS://Pay.Example:443|https://pay.example/token|Card")
    assert method == {
        "origin": "https://pay.example",
        "name": "https://pay.example/token",
        "label": "Card",
    }
    with pytest.raises(ValueError):
        parse_method("https://pay.example|https://pay.example/token|")


def test_begin_builds_one_request() -> None:
    started = begin(
        _state(),
        TOTAL,
        [
            "HTTPS://Pay.Example:443|https://pay.example/token|Card",
            "https://pay.example|https://pay.example/token|Card again",
            "https://pay.example|https://pay.example/basic|Basic",
        ],
        SHIPPING,
        1000,
    )
    assert started["codes"] == []
    stored = started["state"]["requests"][started["request"]]
    assert stored["methods"] == ("https://pay.example/basic", "https://pay.example/token")
    assert stored["base"] == 1999
    assert stored["total"] == 1999
    assert stored["shipping"] == {"std": 499, "exp": 1200}
    assert stored["status"] == "created"
    assert stored["expires_at"] == 1600
    other = begin(_state(), TOTAL, METHODS, SHIPPING, 1001)
    assert other["request"] != started["request"]


def test_validation_unlocks_shipping() -> None:
    state, request = _started()
    early = select_shipping(state, request, "std", 1000)
    assert early["codes"] == ["validate-required"]
    assert early["state"] == state
    validated = validate(state, request, 1010)
    assert validated["codes"] == []
    assert validated["state"]["requests"][request]["status"] == "validated"
    assert validate(validated["state"], request, 1020)["codes"] == ["already-validated"]
    shipped = select_shipping(validated["state"], request, "std", 1030)
    assert shipped["codes"] == []
    assert shipped["state"]["requests"][request]["status"] == "shipping"
    assert shipped["state"]["requests"][request]["selected"] == "std"
    assert shipped["state"]["requests"][request]["total"] == 2498
    assert select_shipping(validated["state"], request, "nope", 1030)["codes"] == ["unknown-option"]
    assert validate(shipped["state"], request, 1040)["codes"] == ["invalid-state"]


def test_authorize_then_complete() -> None:
    state, request = _started()
    validated = validate(state, request, 1010)["state"]
    shipped = select_shipping(validated, request, "std", 1020)["state"]
    denied = authorize(shipped, request, "https://other.example/x", 1030)
    assert denied["codes"] == ["unknown-method"]
    assert denied["state"] == shipped
    allowed = authorize(shipped, request, METHOD, 1030)
    assert allowed["codes"] == []
    assert allowed["state"]["requests"][request]["status"] == "authorized"
    assert allowed["state"]["requests"][request]["method"] == METHOD
    done = complete(allowed["state"], request, 1040)
    assert done["codes"] == []
    assert done["state"]["requests"][request]["status"] == "completed"
    assert complete(done["state"], request, 1050)["codes"] == ["already-completed"]
    assert complete(shipped, request, 1050)["codes"] == ["authorize-required"]


def test_summary_and_expiry() -> None:
    state, request = _started()
    validated = validate(state, request, 1010)["state"]
    shipped = select_shipping(validated, request, "std", 1020)["state"]
    allowed = authorize(shipped, request, METHOD, 1030)["state"]
    done = complete(allowed, request, 1040)["state"]
    report = summary(done)
    assert report["requests"] == 1
    assert report["by_status"]["completed"] == 1
    assert report["captured"] == {"EUR": 2498}
    late = validate(state, request, 1601)
    assert late["codes"] == ["request-expired"]
    assert late["state"]["requests"][request]["status"] == "expired"