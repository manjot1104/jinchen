"""Complete 16-code error catalogue and raw Jinchen failure mapper (US-028)."""

import http.client
import socket

ERROR_CATALOGUE = {
    "E-DUP": {
        "code": "E-DUP",
        "explanation": "Message was already applied; original document is kept with no second stock entry.",
        "retry": False,
        "status": "Posted",
        "action": "No action needed; verify the existing ERPNext document if reconciling.",
    },
    "E-ITEM": {
        "code": "E-ITEM",
        "explanation": "Item is missing or unknown, message kind is invalid, or return references an unposted issue.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Check the item code, message kind, or referenced issue and resend corrected data.",
    },
    "E-UOM": {
        "code": "E-UOM",
        "explanation": "Unit of measure does not match the expected unit (Kg or Nos).",
        "retry": False,
        "status": "Business Rejected",
        "action": "Correct the unit of measure to match the item and resend.",
    },
    "E-WH": {
        "code": "E-WH",
        "explanation": "Source or target warehouse does not match the permitted stock route.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Fix the warehouse mapping and replay the failed row.",
    },
    "E-BATCH": {
        "code": "E-BATCH",
        "explanation": "Heat or batch is missing or does not match the work order batch.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Verify the heat/batch number against the work order and resend.",
    },
    "E-STOCK": {
        "code": "E-STOCK",
        "explanation": "Not enough free stock is available in the source store.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Check physical/ERPNext stock balance before replaying.",
    },
    "E-QTY": {
        "code": "E-QTY",
        "explanation": "Quantity is missing, non-numeric, non-positive, or exceeds order/steel limits.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Correct the quantity or order allocation and resend.",
    },
    "E-OP": {
        "code": "E-OP",
        "explanation": "Operation is not on the work-order route, or resume was sent for an open order.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Check the routing operation number or order hold state.",
    },
    "E-REASON": {
        "code": "E-REASON",
        "explanation": "Disposition reason is missing or does not match the decision, or scrap was sent as a return.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Select a valid reason code matching the quality decision.",
    },
    "E-QC": {
        "code": "E-QC",
        "explanation": "Finished goods receipt is blocked; good pieces must stay in Final QC Hold.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Receive into Final QC Hold and release quality inside ERPNext.",
    },
    "E-BOM": {
        "code": "E-BOM",
        "explanation": "Material or BOM reference does not match the work order's active BOM.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Check the work order BOM and component item before replaying.",
    },
    "E-CLOSED": {
        "code": "E-CLOSED",
        "explanation": "Work order is on hold or cancelled.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Resume the work order if on hold, or reset/re-issue if cancelled.",
    },
    "E-SERIAL": {
        "code": "E-SERIAL",
        "explanation": "Serial number is missing, duplicate, or invalid for a serialized item.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Provide a unique valid serial number and replay.",
    },
    "E-AMEND": {
        "code": "E-AMEND",
        "explanation": "Post-issue quantity or BOM amendment requires Planner review.",
        "retry": False,
        "status": "Business Rejected",
        "action": "Escalate to the Planner to review and amend the work order.",
    },
    "E-AUTH": {
        "code": "E-AUTH",
        "explanation": "Authentication with Jinchen failed; invalid credentials or token.",
        "retry": False,
        "status": "Technical Failed",
        "action": "Escalate to Tech Lead/Support to update credentials (never retried automatically).",
    },
    "E-TIMEOUT": {
        "code": "E-TIMEOUT",
        "explanation": "Request to Jinchen timed out or the connection dropped.",
        "retry": True,
        "status": "Technical Failed",
        "action": "Wait for automatic retries; if Dead, Support can replay once connectivity recovers.",
    },
}

CATALOGUE_CODES = tuple(ERROR_CATALOGUE.keys())
TRANSIENT_EXCEPTIONS = (
    ConnectionError,
    TimeoutError,
    socket.timeout,
    http.client.RemoteDisconnected,
)


def get_error_entry(code):
    """Return the catalogue entry for `code`, falling back to E-ITEM for unknown codes."""
    if isinstance(code, str) and code in ERROR_CATALOGUE:
        return ERROR_CATALOGUE[code]
    return ERROR_CATALOGUE["E-ITEM"]


def catalogue_explanation(code):
    if not code:
        return ""
    return get_error_entry(code)["explanation"]


def catalogue_action(code):
    if not code:
        return ""
    return get_error_entry(code)["action"]


def map_jinchen_error(raw_response=None, exc=None):
    """Map a raw Jinchen reply or exception to one of the 16 catalogue codes."""
    if exc is not None and isinstance(exc, TRANSIENT_EXCEPTIONS):
        entry = ERROR_CATALOGUE["E-TIMEOUT"]
        return dict(entry, message=entry["explanation"])

    if isinstance(raw_response, dict):
        raw_code = str(raw_response.get("code") or "").strip().upper()
        if raw_code in ERROR_CATALOGUE:
            entry = ERROR_CATALOGUE[raw_code]
            return dict(entry, message=entry["explanation"])

        http_status = raw_response.get("http_status") or raw_response.get("status_code")
        if http_status in (401, 403):
            entry = ERROR_CATALOGUE["E-AUTH"]
            return dict(entry, message=entry["explanation"])
        if http_status in (408, 504):
            entry = ERROR_CATALOGUE["E-TIMEOUT"]
            return dict(entry, message=entry["explanation"])

        blob = " ".join(
            str(raw_response.get(k) or "")
            for k in ("error", "reason", "message", "detail", "status")
        ).lower()
    elif isinstance(raw_response, str):
        blob = raw_response.lower()
    else:
        blob = ""

    keyword_map = (
        (("auth", "unauthorized", "forbidden", "credential", "token"), "E-AUTH"),
        (("timeout", "timed out", "connection reset", "temporarily unavailable"), "E-TIMEOUT"),
        (("bom", "bill of material"), "E-BOM"),
        (("serial",), "E-SERIAL"),
        (("amend",), "E-AMEND"),
        (("closed", "on hold", "cancelled", "canceled"), "E-CLOSED"),
        (("warehouse",), "E-WH"),
        (("uom", "unit"), "E-UOM"),
        (("batch", "heat"), "E-BATCH"),
        (("stock", "shortage", "insufficient"), "E-STOCK"),
        (("qty", "quantity"), "E-QTY"),
        (("reason", "scrap"), "E-REASON"),
        (("finished goods", "qc"), "E-QC"),
        (("operation", "route"), "E-OP"),
        (("duplicate", "already posted"), "E-DUP"),
    )
    for words, mapped_code in keyword_map:
        if any(word in blob for word in words):
            entry = ERROR_CATALOGUE[mapped_code]
            return dict(entry, message=entry["explanation"])

    entry = ERROR_CATALOGUE["E-ITEM"]
    return dict(entry, message=entry["explanation"])
