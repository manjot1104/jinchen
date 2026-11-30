"""Retry policy, classification, and config validation for transient technical failures."""

import http.client
import socket
import ssl
import urllib.error
import math

from connector.errors import ConfigError

try:
    from connector.error_catalogue import ERROR_CATALOGUE as _SHARED_CATALOGUE
except ImportError:
    _SHARED_CATALOGUE = {
        "E-DUP": {"code": "E-DUP", "retry": False, "status": "Posted"},
        "E-ITEM": {"code": "E-ITEM", "retry": False, "status": "Business Rejected"},
        "E-UOM": {"code": "E-UOM", "retry": False, "status": "Business Rejected"},
        "E-WH": {"code": "E-WH", "retry": False, "status": "Business Rejected"},
        "E-BATCH": {"code": "E-BATCH", "retry": False, "status": "Business Rejected"},
        "E-STOCK": {"code": "E-STOCK", "retry": False, "status": "Business Rejected"},
        "E-QTY": {"code": "E-QTY", "retry": False, "status": "Business Rejected"},
        "E-OP": {"code": "E-OP", "retry": False, "status": "Business Rejected"},
        "E-REASON": {"code": "E-REASON", "retry": False, "status": "Business Rejected"},
        "E-QC": {"code": "E-QC", "retry": False, "status": "Business Rejected"},
        "E-BOM": {"code": "E-BOM", "retry": False, "status": "Business Rejected"},
        "E-CLOSED": {"code": "E-CLOSED", "retry": False, "status": "Business Rejected"},
        "E-SERIAL": {"code": "E-SERIAL", "retry": False, "status": "Business Rejected"},
        "E-AMEND": {"code": "E-AMEND", "retry": False, "status": "Business Rejected"},
        "E-AUTH": {"code": "E-AUTH", "retry": False, "status": "Technical Failed"},
        "E-TIMEOUT": {"code": "E-TIMEOUT", "retry": True, "status": "Technical Failed"},
    }

DEFAULT_RETRY = {
    "max_retries": 5,
    "initial_delay_seconds": 1.0,
    "backoff_multiplier": 2.0,
}

MAX_RETRIES_LIMIT = 10
MAX_INITIAL_DELAY_SECONDS = 300.0
MAX_BACKOFF_MULTIPLIER = 10.0
TIMEOUT_CODE = "E-TIMEOUT"
AUTH_CODE = "E-AUTH"

# Only genuine network/connection errors are transient (never plain OSError such
# as FileNotFoundError or PermissionError).
TRANSIENT_EXCEPTIONS = (
    ConnectionError,
    TimeoutError,
    socket.timeout,
    socket.gaierror,
    http.client.RemoteDisconnected,
    ssl.SSLError,
)


def get_catalogue():
    """Return the active error catalogue (shared connector.error_catalogue when present)."""
    try:
        from connector.error_catalogue import ERROR_CATALOGUE
        return ERROR_CATALOGUE
    except ImportError:
        return _SHARED_CATALOGUE


def is_transient_exception(exc):
    """Return True only for genuine network/timeout errors, unwrapping URLError.reason."""
    if exc is None:
        return False
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, BaseException):
            return is_transient_exception(reason)
        return False
    return isinstance(exc, TRANSIENT_EXCEPTIONS)


def validate_retry_config(block):
    """Validate optional retry config block and return normalized settings."""
    if block is None:
        return dict(DEFAULT_RETRY)
    if not isinstance(block, dict):
        raise ConfigError("config.json retry must be a JSON object.")

    unknown = sorted(set(block) - set(DEFAULT_RETRY))
    if unknown:
        raise ConfigError(f"config.json retry has unknown setting: {unknown[0]}.")

    cfg = dict(DEFAULT_RETRY)
    cfg.update(block)

    max_retries = cfg["max_retries"]
    if (
        isinstance(max_retries, bool)
        or not isinstance(max_retries, int)
        or not (1 <= max_retries <= MAX_RETRIES_LIMIT)
    ):
        raise ConfigError(
            f"config.json retry max_retries must be a whole number from 1 to {MAX_RETRIES_LIMIT}."
        )

    initial_delay = cfg["initial_delay_seconds"]
    if (
        isinstance(initial_delay, bool)
        or not isinstance(initial_delay, (int, float))
        or not math.isfinite(initial_delay)
        or initial_delay <= 0
        or initial_delay > MAX_INITIAL_DELAY_SECONDS
    ):
        raise ConfigError(
            f"config.json retry initial_delay_seconds must be a finite number above 0 and at most {int(MAX_INITIAL_DELAY_SECONDS)}."
        )

    multiplier = cfg["backoff_multiplier"]
    if (
        isinstance(multiplier, bool)
        or not isinstance(multiplier, (int, float))
        or not math.isfinite(multiplier)
        or multiplier <= 1
        or multiplier > MAX_BACKOFF_MULTIPLIER
    ):
        raise ConfigError(
            f"config.json retry backoff_multiplier must be a finite number above 1 and at most {int(MAX_BACKOFF_MULTIPLIER)}."
        )

    return {
        "max_retries": max_retries,
        "initial_delay_seconds": float(initial_delay),
        "backoff_multiplier": float(multiplier),
    }


def classify_failure(status="", code="", exc=None):
    """Classify a failure using the shared error catalogue, with explicit Business Rejected precedence."""
    if status == "Business Rejected":
        return "business"
    if exc is not None and is_transient_exception(exc):
        return "retryable"
    entry = get_catalogue().get(code)
    if entry is not None:
        if entry.get("retry"):
            return "retryable"
        if entry.get("status") == "Posted":
            return "posted"
        if entry.get("status") == "Business Rejected":
            return "business"
        if code == AUTH_CODE:
            return "auth"
        return "technical"
    return "technical"


def next_retry_delay(retry_config, retry_index):
    """Compute delay in seconds before retry attempt `retry_index` (0-based) without overflowing."""
    delay = float(retry_config["initial_delay_seconds"])
    multiplier = float(retry_config["backoff_multiplier"])
    for _ in range(max(0, int(retry_index))):
        if delay >= MAX_INITIAL_DELAY_SECONDS:
            return MAX_INITIAL_DELAY_SECONDS
        delay = min(delay * multiplier, MAX_INITIAL_DELAY_SECONDS)
    return min(delay, MAX_INITIAL_DELAY_SECONDS)
