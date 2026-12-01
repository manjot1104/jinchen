"""Complete 16-code error catalogue and raw Jinchen failure mapper (US-028)."""

import http.client
import re
import socket
import ssl
import urllib.error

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
    socket.gaierror,
    http.client.RemoteDisconnected,
    ssl.SSLError,
)

_UNKNOWN_ERROR_ENTRY = {
    "code": "",
    "explanation": "Unknown error code. Support should inspect the original payload.",
    "retry": False,
    "status": "Technical Failed",
    "action": "Support should review the payload and verify the error with the integration team.",
}

_KEYWORD_RULES = (
    # Specific multi-word / higher-priority phrases first
    (re.compile(r"\b(?:not enough (?:free )?stock|insufficient stock|shortage)\b"), "E-STOCK"),
    (re.compile(r"\b(?:not on the bom|unknown item|invalid item|unknown message)\b"), "E-ITEM"),
    (re.compile(r"\b(?:unauthorized|unauthorised|not authori[sz]ed|forbidden|authentication|invalid credentials|invalid token)\b"), "E-AUTH"),
    (re.compile(r"\b(?:timeout|timed out|connection reset|temporarily unavailable|service unavailable)\b"), "E-TIMEOUT"),
    (re.compile(r"\b(?:duplicate serial|serial\b.*\balready posted|serial)\b"), "E-SERIAL"),
    (re.compile(r"\b(?:duplicate (?:batch|heat)|(?:batch|heat)\b.*\balready posted|batch|heat)\b"), "E-BATCH"),
    (re.compile(r"\b(?:bom missing|bom draft|bom cancelled|bom canceled|bill of material|bom)\b"), "E-BOM"),
    (re.compile(r"\bamend(?:ment)?\b"), "E-AMEND"),
    (re.compile(r"\b(?:on hold|cancelled|canceled|closed)\b"), "E-CLOSED"),
    (re.compile(r"\bwarehouse\b"), "E-WH"),
    (re.compile(r"\b(?:uom|unit of measure)\b"), "E-UOM"),
    (re.compile(r"\b(?:qty|quantity)\b"), "E-QTY"),
    (re.compile(r"\b(?:reason|scrap)\b"), "E-REASON"),
    (re.compile(r"\b(?:finished goods|qc hold)\b"), "E-QC"),
    (re.compile(r"\b(?:operation|route)\b"), "E-OP"),
)


def is_transient_exception(exc):
    """Return True only for genuine network/timeout errors or retryable HTTP 408/429/5xx."""
    if exc is None:
        return False
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (408, 429) or (500 <= exc.code <= 599)
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, BaseException):
            return is_transient_exception(reason)
        return False
    return isinstance(exc, TRANSIENT_EXCEPTIONS)


def get_error_entry(code):
    """Return the catalogue entry for `code`, or a neutral entry for unknown codes."""
    if isinstance(code, str) and code in ERROR_CATALOGUE:
        return ERROR_CATALOGUE[code]
    return dict(_UNKNOWN_ERROR_ENTRY, code=code if isinstance(code, str) else "")


def catalogue_explanation(code):
    if not code:
        return ""
    return get_error_entry(code)["explanation"]


def catalogue_action(code):
    if not code:
        return ""
    return get_error_entry(code)["action"]


def classify_failure(status="", code="", exc=None):
    """Classify a failure using ERROR_CATALOGUE as the single source of truth."""
    if status == "Business Rejected":
        return "business"
    if code == "E-AUTH":
        return "auth"
    entry = ERROR_CATALOGUE.get(code)
    if entry is not None:
        if entry["retry"]:
            return "retryable"
        if entry["status"] == "Posted":
            return "posted"
        if entry["status"] == "Business Rejected":
            return "business"
        return "technical"
    if exc is not None:
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code in (401, 403):
                return "auth"
            if exc.code in (408, 429) or (500 <= exc.code <= 599):
                return "retryable"
            return "technical"
        if is_transient_exception(exc):
            return "retryable"
    return "technical"


def _as_int_status(raw_status):
    if isinstance(raw_status, bool) or raw_status is None:
        return None
    if isinstance(raw_status, int):
        return raw_status
    if isinstance(raw_status, str):
        text = raw_status.strip()
        if text.isdigit():
            return int(text)
    return None


def map_jinchen_error(raw_response=None, exc=None):
    """Map a raw Jinchen reply or exception to one of the 16 catalogue codes."""
    if exc is not None:
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code in (401, 403):
                entry = ERROR_CATALOGUE["E-AUTH"]
                return dict(entry, message=entry["explanation"])
            entry = ERROR_CATALOGUE["E-TIMEOUT"]
            return dict(entry, message=entry["explanation"])
        if isinstance(exc, urllib.error.URLError):
            reason = exc.reason
            if isinstance(reason, BaseException):
                return map_jinchen_error(raw_response=raw_response, exc=reason)
            if isinstance(reason, str):
                return map_jinchen_error(raw_response=reason)
        if is_transient_exception(exc):
            entry = ERROR_CATALOGUE["E-TIMEOUT"]
            return dict(entry, message=entry["explanation"])
        entry = ERROR_CATALOGUE["E-TIMEOUT"]
        return dict(entry, message=entry["explanation"])

    if isinstance(raw_response, dict):
        raw_code = str(raw_response.get("code") or "").strip().upper()
        if raw_code in ERROR_CATALOGUE:
            entry = ERROR_CATALOGUE[raw_code]
            return dict(entry, message=entry["explanation"])

        http_status = _as_int_status(
            raw_response.get("http_status")
            if raw_response.get("http_status") is not None
            else raw_response.get("status_code")
        )
        if http_status in (401, 403):
            entry = ERROR_CATALOGUE["E-AUTH"]
            return dict(entry, message=entry["explanation"])
        if http_status in (408, 429) or (http_status is not None and 500 <= http_status <= 599):
            entry = ERROR_CATALOGUE["E-TIMEOUT"]
            return dict(entry, message=entry["explanation"])

        blob = " ".join(
            str(raw_response.get(k) or "")
            for k in ("error", "reason", "message", "detail")
        ).lower()
    elif isinstance(raw_response, str):
        blob = raw_response.lower()
    else:
        blob = ""

    for pattern, mapped_code in _KEYWORD_RULES:
        if pattern.search(blob):
            entry = ERROR_CATALOGUE[mapped_code]
            return dict(entry, message=entry["explanation"])

    entry = ERROR_CATALOGUE["E-TIMEOUT"]
    return dict(entry, message=entry["explanation"])
