"""Payment Request: request construction, shipping, authorization, capture.

One request walks five ordered stages: the total and the payment methods are
parsed, the request is created, merchant validation unlocks shipping, shipping
is selected and re-priced, and finally the request is authorized and
completed.  Every refusal leaves the state untouched.
"""

from __future__ import annotations

import hashlib

CURRENCIES = ("EUR", "GBP", "JPY", "USD")
REQUEST_TTL = 600
MAX_AMOUNT = 99999999
STATUSES = ("created", "validated", "shipping", "authorized", "completed", "expired")


def _valid_host(host):
    if not host or len(host) > 253:
        return False
    for label in host.split("."):
        if not label or len(label) > 63:
            return False
        if any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in label):
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
    return True


def _norm_origin(value):
    if not isinstance(value, str):
        raise ValueError("invalid origin")
    scheme, sep, rest = value.strip().partition("://")
    if not sep or scheme.lower() != "https" or not rest:
        raise ValueError("invalid origin")
    if "?" in rest or "#" in rest:
        raise ValueError("invalid origin")
    authority = rest.split("/", 1)[0]
    if "@" in authority:
        raise ValueError("invalid origin")
    host, colon, port = authority.partition(":")
    host = host.rstrip(".").lower()
    if not _valid_host(host):
        raise ValueError("invalid origin")
    if not colon:
        return "https://" + host
    if not (port.isascii() and port.isdigit()):
        raise ValueError("invalid origin")
    number = int(port)
    if not 0 < number < 65536:
        raise ValueError("invalid origin")
    if number == 443:
        return "https://" + host
    return "https://" + host + ":" + str(number)


def _total_row(currency, units):
    if not isinstance(currency, str) or currency not in CURRENCIES:
        raise ValueError("invalid total")
    if not isinstance(units, str) or not (units.isascii() and units.isdigit()):
        raise ValueError("invalid total")
    amount = int(units)
    if not 1 <= amount <= MAX_AMOUNT:
        raise ValueError("invalid total")
    return {"currency": currency, "amount": amount}


def parse_total(raw):
    """Parse ``<CCY> <minor units>`` into a total row."""
    if not isinstance(raw, str):
        raise ValueError("invalid total")
    parts = raw.split()
    if len(parts) != 2:
        raise ValueError("invalid total")
    return _total_row(*parts)


def _method_row(origin, name, label):
    origin = _norm_origin(origin)
    if not isinstance(name, str):
        raise ValueError("invalid method")
    name = name.strip()
    if not name.startswith("https://") or any(ch.isspace() for ch in name):
        raise ValueError("invalid method")
    if not isinstance(label, str):
        raise ValueError("invalid method")
    label = label.strip()
    if not 1 <= len(label) <= 32:
        raise ValueError("invalid method")
    return {"origin": origin, "name": name, "label": label}


def parse_method(raw):
    """Parse ``<origin>|<method url>|<label>`` into a method row."""
    if not isinstance(raw, str):
        raise ValueError("invalid method")
    parts = raw.split("|")
    if len(parts) != 3:
        raise ValueError("invalid method")
    return _method_row(*parts)


def _coerce_total(raw):
    if isinstance(raw, str):
        return parse_total(raw)
    if isinstance(raw, dict):
        amount = raw.get("amount")
        if isinstance(amount, int) and not isinstance(amount, bool):
            amount = str(amount)
        return _total_row(raw.get("currency"), amount)
    raise ValueError("invalid total")


def _coerce_method(raw):
    if isinstance(raw, str):
        return parse_method(raw)
    if isinstance(raw, dict):
        return _method_row(raw.get("origin"), raw.get("name"), raw.get("label"))
    raise ValueError("invalid method")


def _is_stale(deadline, now):
    return now > deadline


def _check_state(state):
    if not isinstance(state, dict) or not isinstance(state.get("requests"), dict):
        raise ValueError("invalid state")
    for request in state["requests"].values():
        if not isinstance(request, dict) or request.get("status") not in STATUSES:
            raise ValueError("invalid state")


def _copy(state):
    return {
        "requests": {
            key: {
                **value,
                "methods": tuple(value["methods"]),
                "shipping": dict(value["shipping"]),
            }
            for key, value in state["requests"].items()
        }
    }


def begin(state, total, methods, shipping, now):
    """Create one payment request from a total, methods and shipping options."""
    _check_state(state)
    if not isinstance(now, int) or isinstance(now, bool):
        raise ValueError("invalid time")
    parsed_total = _coerce_total(total)
    if not isinstance(methods, (list, tuple)) or not methods:
        raise ValueError("invalid methods")
    rows = [_coerce_method(item) for item in methods]
    seen = set()
    names = []
    for row in rows:
        if row["name"] in seen:
            continue
        seen.add(row["name"])
        names.append(row["name"])
    names.sort()
    if not isinstance(shipping, (list, tuple)):
        raise ValueError("invalid shipping")
    options = {}
    for item in shipping:
        if not isinstance(item, str):
            raise ValueError("invalid shipping")
        option, sep, amount = item.partition(":")
        option = option.strip()
        amount = amount.strip()
        if not sep or not option or option in options:
            raise ValueError("invalid shipping")
        if not (amount.isascii() and amount.isdigit()) or int(amount) > 99999:
            raise ValueError("invalid shipping")
        options[option] = int(amount)
    digest = hashlib.sha256(
        (
            parsed_total["currency"]
            + "|"
            + str(parsed_total["amount"])
            + "|"
            + ",".join(names)
            + "|"
            + str(now)
        ).encode("utf-8")
    ).hexdigest()
    request_id = digest[:16]
    new = _copy(state)
    new["requests"][request_id] = {
        "status": "created",
        "currency": parsed_total["currency"],
        "base": parsed_total["amount"],
        "total": parsed_total["amount"],
        "methods": tuple(names),
        "shipping": options,
        "selected": "",
        "method": "",
        "expires_at": now + REQUEST_TTL,
    }
    return {"state": new, "codes": [], "request": request_id}


def validate(state, request_id, now):
    """Merchant validation: created becomes validated once."""
    _check_state(state)
    request = state["requests"].get(request_id)
    if request is None:
        return {"state": _copy(state), "codes": ["unknown-request"]}
    if request["status"] == "expired" or _is_stale(request["expires_at"], now):
        new = _copy(state)
        new["requests"][request_id]["status"] = "expired"
        return {"state": new, "codes": ["request-expired"]}
    if request["status"] == "validated":
        return {"state": _copy(state), "codes": ["already-validated"]}
    if request["status"] != "created":
        return {"state": _copy(state), "codes": ["invalid-state"]}
    new = _copy(state)
    new["requests"][request_id]["status"] = "validated"
    return {"state": new, "codes": []}


def select_shipping(state, request_id, option_id, now):
    """Select one shipping option and re-price the request total."""
    _check_state(state)
    request = state["requests"].get(request_id)
    if request is None:
        return {"state": _copy(state), "codes": ["unknown-request"]}
    if request["status"] == "expired" or _is_stale(request["expires_at"], now):
        new = _copy(state)
        new["requests"][request_id]["status"] = "expired"
        return {"state": new, "codes": ["request-expired"]}
    if request["status"] == "created":
        return {"state": _copy(state), "codes": ["validate-required"]}
    if request["status"] != "validated":
        return {"state": _copy(state), "codes": ["invalid-state"]}
    if option_id not in request["shipping"]:
        return {"state": _copy(state), "codes": ["unknown-option"]}
    new = _copy(state)
    new["requests"][request_id]["status"] = "shipping"
    new["requests"][request_id]["selected"] = option_id
    new["requests"][request_id]["total"] = request["base"] + request["shipping"][option_id]
    return {"state": new, "codes": []}


def authorize(state, request_id, method, now):
    """Authorize the request against one of its declared methods."""
    _check_state(state)
    request = state["requests"].get(request_id)
    if request is None:
        return {"state": _copy(state), "codes": ["unknown-request"]}
    if request["status"] == "expired" or _is_stale(request["expires_at"], now):
        new = _copy(state)
        new["requests"][request_id]["status"] = "expired"
        return {"state": new, "codes": ["request-expired"]}
    if request["status"] == "validated" and not request["shipping"]:
        pass
    elif request["status"] != "shipping":
        return {"state": _copy(state), "codes": ["shipping-required"]}
    if method not in request["methods"]:
        return {"state": _copy(state), "codes": ["unknown-method"]}
    new = _copy(state)
    new["requests"][request_id]["status"] = "authorized"
    new["requests"][request_id]["method"] = method
    return {"state": new, "codes": []}


def complete(state, request_id, now):
    """Complete an authorized request exactly once."""
    _check_state(state)
    request = state["requests"].get(request_id)
    if request is None:
        return {"state": _copy(state), "codes": ["unknown-request"]}
    if request["status"] == "completed":
        return {"state": _copy(state), "codes": ["already-completed"]}
    if request["status"] == "expired" or _is_stale(request["expires_at"], now):
        new = _copy(state)
        new["requests"][request_id]["status"] = "expired"
        return {"state": new, "codes": ["request-expired"]}
    if request["status"] != "authorized":
        return {"state": _copy(state), "codes": ["authorize-required"]}
    new = _copy(state)
    new["requests"][request_id]["status"] = "completed"
    return {"state": new, "codes": []}


def summary(state):
    """Count requests by status and sum the completed totals per currency."""
    _check_state(state)
    by_status = {name: 0 for name in STATUSES}
    captured = {}
    for request in state["requests"].values():
        by_status[request["status"]] += 1
        if request["status"] == "completed":
            currency = request["currency"]
            captured[currency] = captured.get(currency, 0) + request["total"]
    return {
        "requests": len(state["requests"]),
        "by_status": by_status,
        "captured": {key: captured[key] for key in sorted(captured)},
    }