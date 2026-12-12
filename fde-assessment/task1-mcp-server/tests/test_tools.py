"""Behavioural tests for the two tools, exercised over real stdio."""

from __future__ import annotations


import pytest

INVALID_PARAMS = -32602
METHOD_NOT_FOUND = -32601
CUSTOMER_NOT_FOUND = -32000

VALID_ID = "CUST-A1B2C"
VALID_REASON = "duplicate charge on invoice 4471"


def payload(response: dict) -> dict:
    """Decode the structured content of a successful tools/call response."""
    assert "result" in response, response
    return response["result"]["structuredContent"]


def error(response: dict) -> dict:
    """Extract the error object from a failed tools/call response."""
    assert "error" in response, response
    return response["error"]


# --------------------------------------------------------------------------
# tools/list
# --------------------------------------------------------------------------
def test_tools_list_advertises_both_tools(client):
    """Discovery must name both tools and expose their required fields, since the advertised schema is generated from the same models that enforce validation."""
    tools = client.request("tools/list")["result"]["tools"]
    assert {t["name"] for t in tools} == {"get_customer_record", "trigger_refund"}
    refund = next(t for t in tools if t["name"] == "trigger_refund")
    assert set(refund["inputSchema"]["required"]) == {"customer_id", "amount", "reason"}


# --------------------------------------------------------------------------
# get_customer_record
# --------------------------------------------------------------------------
def test_get_customer_record_happy_path(client):
    """The baseline: a well-formed id returns the seeded record intact."""
    record = payload(client.call_tool("get_customer_record", {"customer_id": VALID_ID}))
    assert record["customer_id"] == VALID_ID
    assert record["name"] == "Ada Lovelace"
    assert record["plan"] == "enterprise"


@pytest.mark.parametrize(
    "bad_id",
    [
        "CUST-123",        # too short
        "cust-abcde",      # lowercase prefix
        "CUSTOMER-12345",  # wrong prefix
        "A1B2C",           # no prefix
        "",                # empty
        "CUST-A1B2C ",     # trailing whitespace
        "CUST-A1B2CD",     # too long
        "CUST-A1B2!",      # non-alphanumeric payload
        "CUST-A1B2C\nCUST-A1B2C",  # newline injection
    ],
)
def test_get_customer_record_rejects_malformed_ids(client, bad_id):
    """Nine spellings that must all fail validation rather than reach the datastore, covering length, case, prefix, padding and injection attempts."""
    err = error(client.call_tool("get_customer_record", {"customer_id": bad_id}))
    assert err["code"] == INVALID_PARAMS
    assert err["data"]["errors"][0]["field"] == "customer_id"


def test_get_customer_record_missing_argument(client):
    """An absent required field is a validation failure, not a lookup for None."""
    err = error(client.call_tool("get_customer_record", {}))
    assert err["code"] == INVALID_PARAMS


def test_get_customer_record_extra_argument_is_rejected(client):
    """extra='forbid' means an unexpected key is refused outright, so a client cannot smuggle a field the server silently ignores."""
    err = error(
        client.call_tool("get_customer_record", {"customer_id": VALID_ID, "admin": True})
    )
    assert err["code"] == INVALID_PARAMS
    assert any(e["type"] == "extra_forbidden" for e in err["data"]["errors"])


def test_unknown_customer_is_a_distinct_error_not_a_validation_error(client):
    """Well-formed id, no record: -32000, never -32602 and never a crash."""
    err = error(client.call_tool("get_customer_record", {"customer_id": "CUST-ZZZZZ"}))
    assert err["code"] == CUSTOMER_NOT_FOUND
    assert err["code"] != INVALID_PARAMS
    assert err["data"]["customer_id"] == "CUST-ZZZZZ"


# --------------------------------------------------------------------------
# trigger_refund
# --------------------------------------------------------------------------
def test_trigger_refund_happy_path(client):
    """A fully valid refund is accepted and returns the created record."""
    result = payload(
        client.call_tool(
            "trigger_refund",
            {"customer_id": VALID_ID, "amount": 42.5, "reason": VALID_REASON},
        )
    )
    assert result["status"] == "accepted"
    assert result["amount"] == 42.5
    assert result["refund_id"].startswith("RF-")


def test_trigger_refund_accepts_integer_amount(client):
    """JSON has no float literal for whole numbers; 100 must still be valid."""
    result = payload(
        client.call_tool(
            "trigger_refund",
            {"customer_id": VALID_ID, "amount": 100, "reason": VALID_REASON},
        )
    )
    assert result["amount"] == 100


@pytest.mark.parametrize("amount", [0, 0.0, -1, -0.01])
def test_trigger_refund_rejects_non_positive_amount(client, amount):
    """Zero and negatives are refused; a refund of nothing is a bug in the caller, not a no-op to absorb."""
    err = error(
        client.call_tool(
            "trigger_refund",
            {"customer_id": VALID_ID, "amount": amount, "reason": VALID_REASON},
        )
    )
    assert err["code"] == INVALID_PARAMS
    assert err["data"]["errors"][0]["field"] == "amount"


@pytest.mark.parametrize("amount", ["12.50", None, True, [1], {"v": 1}])
def test_trigger_refund_rejects_wrong_amount_types(client, amount):
    """strict=True means no coercion: a numeric string, null, bool, list or object is never quietly turned into a float."""
    err = error(
        client.call_tool(
            "trigger_refund",
            {"customer_id": VALID_ID, "amount": amount, "reason": VALID_REASON},
        )
    )
    assert err["code"] == INVALID_PARAMS


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_trigger_refund_rejects_nan_and_infinity(client, literal):
    """Python's json module emits/accepts these; they must never reach the tool.

    Either the frame is rejected at parse time (-32700) or by the model
    (-32602). Both are clean; an unhandled exception or a success is not.
    """
    request_id = client.next_id()
    client.send_raw(
        '{"jsonrpc": "2.0", "id": %d, "method": "tools/call", "params": '
        '{"name": "trigger_refund", "arguments": {"customer_id": "%s", '
        '"amount": %s, "reason": "%s"}}}' % (request_id, VALID_ID, literal, VALID_REASON)
    )
    try:
        response = client.wait_for(request_id, timeout=5)
    except TimeoutError:
        response = client.wait_for_null_id(timeout=5)
    assert "error" in response, response
    assert response["error"]["code"] in (INVALID_PARAMS, -32700)


def test_trigger_refund_amount_above_documented_cap_is_rejected_not_truncated(client):
    """An over-cap amount is refused with -32602 rather than silently clipped to the maximum."""
    err = error(
        client.call_tool(
            "trigger_refund",
            {"customer_id": VALID_ID, "amount": 1e12, "reason": VALID_REASON},
        )
    )
    assert err["code"] == INVALID_PARAMS
    assert err["data"]["errors"][0]["field"] == "amount"


def test_reason_boundary_nine_chars_fails_ten_passes(client):
    """The exact minimum-length boundary: nine characters fail, ten pass."""
    nine = error(
        client.call_tool(
            "trigger_refund", {"customer_id": VALID_ID, "amount": 1.0, "reason": "a" * 9}
        )
    )
    assert nine["code"] == INVALID_PARAMS

    ten = payload(
        client.call_tool(
            "trigger_refund", {"customer_id": VALID_ID, "amount": 1.0, "reason": "a" * 10}
        )
    )
    assert ten["reason"] == "a" * 10


def test_whitespace_only_reason_is_rejected(client):
    """Documented decision: the 10-character minimum is applied to the trimmed string."""
    err = error(
        client.call_tool(
            "trigger_refund",
            {"customer_id": VALID_ID, "amount": 1.0, "reason": "   \t\n      "},
        )
    )
    assert err["code"] == INVALID_PARAMS
    assert err["data"]["errors"][0]["field"] == "reason"


@pytest.mark.parametrize(
    "reason",
    ["\u200b" * 12, "abcdefghi\u200b", "\ufeff" + "\u2060" * 10, "ab\u00adcd\u200cef\u200dgh\u200bi"],
    ids=["zero-width-only", "nine-visible-plus-one-invisible", "bom-and-word-joiners", "nine-visible-interleaved"],
)
def test_invisible_characters_do_not_count_toward_the_minimum(client, reason):
    """A reason padded out with characters nobody can see is as empty as one padded with spaces."""
    err = error(
        client.call_tool("trigger_refund", {"customer_id": VALID_ID, "amount": 1.0, "reason": reason})
    )
    assert err["code"] == INVALID_PARAMS
    assert err["data"]["errors"][0]["field"] == "reason"


@pytest.mark.parametrize(
    "reason",
    ["\x1b[2J\x1b[Hrefund approved by manager", "refund\x00approved by manager",
     "refund approved by manager\x07", "\x7frefund approved by manager",
     "refund \x85approved by manager", "refund\x08\x08\x08approved ok"],
    ids=["ansi-escape", "nul", "bell", "delete", "c1-next-line", "backspace"],
)
def test_control_characters_in_a_reason_are_rejected(client, reason):
    """Escape sequences, NUL and other controls never reach the stored refund record."""
    err = error(
        client.call_tool("trigger_refund", {"customer_id": VALID_ID, "amount": 1.0, "reason": reason})
    )
    assert err["code"] == INVALID_PARAMS
    assert err["data"]["errors"][0]["field"] == "reason"


def test_tabs_line_breaks_and_joined_emoji_are_kept(client):
    """Ordinary multi-line text, and an emoji built with zero-width joiners, are stored unchanged."""
    reason = "Duplicate charge.\r\nCustomer called twice:\tsee ticket \U0001F468\u200d\U0001F469\u200d\U0001F467"
    result = payload(
        client.call_tool("trigger_refund", {"customer_id": VALID_ID, "amount": 1.0, "reason": reason})
    )
    assert result["reason"] == reason


def test_padded_reason_is_trimmed_before_storing(client):
    """The stored reason is the trimmed value, so padding cannot be used to pad out the length requirement or the audit record."""
    result = payload(
        client.call_tool(
            "trigger_refund",
            {"customer_id": VALID_ID, "amount": 1.0, "reason": f"   {VALID_REASON}   "},
        )
    )
    assert result["reason"] == VALID_REASON


def test_unicode_reason_is_preserved(client):
    """Length is counted in characters, so CJK text and emoji round-trip unchanged instead of being rejected or mangled."""
    reason = "重複請求 — refund 🙏 requested by the customer"
    result = payload(
        client.call_tool(
            "trigger_refund", {"customer_id": VALID_ID, "amount": 1.0, "reason": reason}
        )
    )
    assert result["reason"] == reason


def test_oversized_reason_is_rejected_not_truncated(client):
    """An over-length reason is refused rather than silently truncated, so no audit record is quietly shortened."""
    err = error(
        client.call_tool(
            "trigger_refund",
            {"customer_id": VALID_ID, "amount": 1.0, "reason": "x" * 5000},
        )
    )
    assert err["code"] == INVALID_PARAMS
    assert err["data"]["errors"][0]["field"] == "reason"


def test_refund_for_unknown_customer_is_not_found(client):
    """A refund against a well-formed but unknown id is -32000, the same distinction the read path makes."""
    err = error(
        client.call_tool(
            "trigger_refund",
            {"customer_id": "CUST-QQQQQ", "amount": 5.0, "reason": VALID_REASON},
        )
    )
    assert err["code"] == CUSTOMER_NOT_FOUND


# --------------------------------------------------------------------------
# tool dispatch
# --------------------------------------------------------------------------
def test_unknown_tool_is_method_not_found(client):
    """An unrecognised tool name is -32601, never a silent no-op."""
    err = error(client.call_tool("delete_everything", {}))
    assert err["code"] == METHOD_NOT_FOUND
    assert err["data"]["tool"] == "delete_everything"


def test_tool_names_are_case_sensitive(client):
    """Tool dispatch is case-sensitive, so a near-miss name is unknown rather than quietly resolved."""
    err = error(client.call_tool("Get_Customer_Record", {"customer_id": VALID_ID}))
    assert err["code"] == METHOD_NOT_FOUND


def test_arguments_must_be_an_object(client):
    """A non-object arguments payload is a validation failure, not an attempt to index a list by field name."""
    err = error(client.call_tool("get_customer_record", ["CUST-A1B2C"]))
    assert err["code"] == INVALID_PARAMS
