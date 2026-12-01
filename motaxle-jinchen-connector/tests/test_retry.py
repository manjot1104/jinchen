"""Integration and regression tests for technical failure retries and Dead status (US-027)."""

from datetime import datetime, timedelta
import http.client
import json
import re
import tempfile
import unittest
from pathlib import Path

from connector import exceptions as exception_view
from connector.inbox import load_config
from connector.poc import ConfigError, Connector, LOG_STATUSES, Result
from connector.retry import DEFAULT_RETRY, classify_failure


class FakeClock:
    def __init__(self, start=None):
        self.now = start or datetime(2026, 11, 20, 9, 0, 0)

    def __call__(self):
        current = self.now
        self.now = self.now + timedelta(seconds=1)
        return current


def _issue_msg(ref="J-100", work_order="WO-2401"):
    return {
        "kind": "issue",
        "id": ref,
        "work_order": work_order,
        "item": "ST-20",
        "qty": 120,
        "uom": "Kg",
        "batch": "H-441",
        "from_warehouse": "Raw Material Store",
        "to_warehouse": "Forging WIP",
    }


class RetryIntegrationTests(unittest.TestCase):
    def _make_connector(self, retry_config=None, log_path=None):
        sleeps = []
        clock = FakeClock()
        connector = Connector(
            retry_config=retry_config,
            sleeper=sleeps.append,
            log_path=log_path,
        )
        connector.clock = clock
        return connector, sleeps, clock

    def test_01_e_timeout_succeeds_after_retry_with_connector_process(self):
        connector, sleeps, _ = self._make_connector()
        calls = {"n": 0}

        def transport(_msg):
            calls["n"] += 1
            if calls["n"] == 1:
                return Result("Technical Failed", "E-TIMEOUT", "", "Timed out.")
            return Result("Posted", "", "STE-0001", "Posted.")

        result = connector.process(_issue_msg(), transport=transport)
        self.assertEqual(result.status, "Posted")
        self.assertEqual(result.document, "STE-0001")
        self.assertEqual(sleeps, [1.0])
        self.assertEqual([r.status for r in connector.log], ["Technical Failed", "Posted"])
        self.assertEqual(exception_view.exception_list(connector), [])

    def test_02_e_timeout_exhausts_default_5_retries_and_logs_dead_to_exceptions_and_health(self):
        connector, sleeps, _ = self._make_connector()
        result = connector.process(
            _issue_msg(),
            transport=lambda _m: Result("Technical Failed", "E-TIMEOUT", "", "Timed out."),
        )
        # 1 initial attempt + 5 retries = 6 attempts; 5 sleeps: [1, 2, 4, 8, 16]
        self.assertEqual(result.status, "Dead")
        self.assertEqual(sleeps, [1.0, 2.0, 4.0, 8.0, 16.0])
        self.assertEqual(len(connector.log), 6)
        self.assertEqual([r.status for r in connector.log[:5]], ["Technical Failed"] * 5)
        self.assertEqual(connector.log[-1].status, "Dead")
        self.assertEqual(connector.log[-1].attempts, 6)
        self.assertTrue(all(r.status in LOG_STATUSES for r in connector.log))

        health = exception_view.health(connector)
        ex_list = exception_view.exception_list(connector)
        self.assertEqual(health["dead"], 1)
        self.assertEqual(len(ex_list), 1)
        self.assertEqual(ex_list[0]["status"], "Dead")
        self.assertEqual(ex_list[0]["code"], "E-TIMEOUT")

    def test_03_custom_retry_count_and_backoff_control_behavior(self):
        connector, sleeps, _ = self._make_connector(
            retry_config={"max_retries": 3, "initial_delay_seconds": 0.5, "backoff_multiplier": 3.0}
        )
        result = connector.process(
            _issue_msg(),
            transport=lambda _m: {"status": "Technical Failed", "code": "E-TIMEOUT"},
        )
        self.assertEqual(result.status, "Dead")
        self.assertEqual(sleeps, [0.5, 1.5, 4.5])
        self.assertEqual(len(connector.log), 4)

    def test_04_e_auth_never_retried_and_logged_as_technical_failed(self):
        connector, sleeps, _ = self._make_connector()
        calls = {"n": 0}

        def transport(_msg):
            calls["n"] += 1
            return Result("Technical Failed", "E-AUTH", "", "Bad credentials.")

        result = connector.process(_issue_msg(), transport=transport)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(result.status, "Technical Failed")
        self.assertEqual(result.code, "E-AUTH")
        self.assertEqual([r.status for r in connector.log], ["Technical Failed"])
        self.assertEqual(exception_view.health(connector)["dead"], 0)
        self.assertEqual(len(exception_view.exception_list(connector)), 1)

    def test_05_business_rejection_codes_never_retried(self):
        from connector.retry import get_catalogue

        business_codes = tuple(
            code for code, entry in get_catalogue().items()
            if entry.get("status") == "Business Rejected"
        )
        for code in business_codes:
            connector, sleeps, _ = self._make_connector()
            result = connector.process(
                _issue_msg(ref=f"J-{code}"),
                transport=lambda _m, c=code: {"status": "Business Rejected", "code": c},
            )
            self.assertEqual(sleeps, [], code)
            self.assertEqual(result.status, "Business Rejected", code)
            self.assertEqual([r.status for r in connector.log], ["Business Rejected"], code)

    def test_06_empty_and_unknown_codes_on_technical_failed_stay_technical_failed(self):
        for payload in (
            {"status": "Technical Failed", "code": ""},
            {"status": "Technical Failed", "code": "E-503"},
            {"status": "", "code": "E-UNKNOWN"},
        ):
            with self.subTest(payload=payload):
                connector, sleeps, _ = self._make_connector()
                result = connector.process(_issue_msg(), transport=lambda _m, p=payload: p)
                self.assertEqual(sleeps, [])
                self.assertEqual(result.status, "Technical Failed")
                self.assertEqual(connector.log[-1].status, "Technical Failed")

        self.assertEqual(classify_failure(status="Business Rejected", code="E-ITEM"), "business")
        self.assertEqual(classify_failure(status="Technical Failed", code=""), "technical")
        self.assertEqual(classify_failure(status="Technical Failed", code="E-503"), "technical")

    def test_07_dropped_connections_retried_and_non_transient_errors_not_retried(self):
        for exc_cls in (ConnectionResetError, TimeoutError, http.client.RemoteDisconnected):
            connector, sleeps, _ = self._make_connector()
            calls = {"n": 0}

            def transport(_m, cls=exc_cls, state=calls):
                state["n"] += 1
                if state["n"] == 1:
                    raise cls("dropped")
                return Result("Posted", "", "STE-0002", "Posted.")

            result = connector.process(_issue_msg(), transport=transport)
            self.assertEqual(result.status, "Posted")
            self.assertEqual(sleeps, [1.0])
            self.assertEqual([r.status for r in connector.log], ["Technical Failed", "Posted"])

        connector2, sleeps2, _ = self._make_connector()

        def bad(_m):
            raise ValueError("unexpected parse error")

        with self.assertRaises(ValueError):
            connector2.process(_issue_msg(ref="J-VAL"), transport=bad)
        self.assertEqual(sleeps2, [])
        self.assertEqual(connector2.log, [])

    def test_08_lost_response_after_remote_post_is_caught_by_repeat_rule(self):
        connector, sleeps, _ = self._make_connector()
        remote_posts = {"n": 0}

        def transport_posted_then_timeout(msg):
            # Simulate remote ERPNext posting on attempt 1, while responses time out.
            if remote_posts["n"] == 0:
                connector.ledger.submit(
                    "issue", msg["id"], msg["work_order"], "ST-20", 120, "Kg", "H-441",
                    "Raw Material Store", "Forging WIP",
                )
            remote_posts["n"] += 1
            return Result("Technical Failed", "E-TIMEOUT", "", "Response timed out.")

        first = connector.process(_issue_msg(), transport=transport_posted_then_timeout)
        self.assertEqual((first.status, first.code), ("Posted", "E-DUP"))
        self.assertEqual(remote_posts["n"], 1)
        self.assertEqual(len(connector.ledger.entries), 1)
        # Re-sending the same message hits the repeat rule (E-DUP) before calling transport again.
        second = connector.process(_issue_msg(), transport=transport_posted_then_timeout)
        self.assertEqual((second.status, second.code), ("Posted", "E-DUP"))
        self.assertEqual(remote_posts["n"], 1)
        self.assertEqual(len(connector.ledger.entries), 1)

    def test_09_e_auth_and_business_resends_allowed_while_dead_requires_support_replay(self):
        connector, sleeps, _ = self._make_connector()
        calls = {"n": 0}

        def auth_then_ok(_m):
            calls["n"] += 1
            if calls["n"] == 1:
                return Result("Technical Failed", "E-AUTH", "", "Bad credentials.")
            return Result("Posted", "", "STE-FIXED", "Posted after credential fix.")

        first = connector.process(_issue_msg(ref="J-AUTH"), transport=auth_then_ok)
        self.assertEqual((first.status, first.code), ("Technical Failed", "E-AUTH"))
        second = connector.process(_issue_msg(ref="J-AUTH"), transport=auth_then_ok)
        self.assertEqual((second.status, second.code), ("Posted", ""))
        self.assertEqual(calls["n"], 2)
        self.assertEqual(sleeps, [])

        # Dead row requires Support replay; non-replay resend stays Dead without calling transport.
        dead_calls = {"n": 0}
        def always_timeout(_m):
            dead_calls["n"] += 1
            raise TimeoutError("timed out")
        connector.process(_issue_msg(ref="J-DEAD-GUARD"), transport=always_timeout)
        before = dead_calls["n"]
        resend = connector.process(_issue_msg(ref="J-DEAD-GUARD"), transport=always_timeout)
        self.assertEqual(resend.status, "Dead")
        self.assertEqual(dead_calls["n"], before)
        replayed = exception_view.replay(connector, len(connector.log) - 1, "Support")
        self.assertEqual(replayed["status"], "Posted")
        self.assertTrue(replayed["document"].startswith("STE-"))

    def test_10_timestamps_match_connector_clock_seconds_format_and_append_only_log(self):
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "log.jsonl"
            c1, _, _ = self._make_connector(log_path=str(log_path))
            c1.process(
                _issue_msg(ref="J-TS"),
                transport=lambda _m: Result("Technical Failed", "E-TIMEOUT", "", "Timeout."),
            )
            c1.process(
                _issue_msg(ref="J-BIZ"),
                transport=lambda _m: Result("Business Rejected", "E-ITEM", "", "Bad item."),
            )
            for row in c1.log:
                self.assertRegex(row.timestamp, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")

            # Restart from append-only log.jsonl preserves all 7 rows without loss
            c2, _, _ = self._make_connector(log_path=str(log_path))
            self.assertEqual(len(c2.log), 7)
            self.assertEqual(exception_view.health(c2)["dead"], 1)

    def test_11_reloaded_retryable_row_not_marked_dead_without_new_attempt(self):
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "log.jsonl"
            c1, _, _ = self._make_connector(retry_config={"max_retries": 1}, log_path=str(log_path))
            # Manually record 1 Technical Failed E-TIMEOUT row (non-final)
            c1._log("J-REL", "WO-2401", "issue", "Technical Failed", "E-TIMEOUT", "")
            c2, _, _ = self._make_connector(retry_config={"max_retries": 1}, log_path=str(log_path))
            # Reloading alone must never mark it Dead
            self.assertEqual(c2.log[-1].status, "Technical Failed")
            self.assertEqual(exception_view.health(c2)["dead"], 0)
            # Only after a real failing attempt does it transition to Dead
            res = c2.process(
                _issue_msg(ref="J-REL"),
                transport=lambda _m: Result("Posted", "", "STE-0001", "Recovered."),
            )
            self.assertEqual(res.status, "Posted")
            self.assertEqual(c2.log[-1].status, "Posted")

    def test_12_strict_retry_config_validation(self):
        cfg = load_config()
        self.assertEqual(cfg["retry"], DEFAULT_RETRY)

        invalid_cases = [
            ("bad", "retry"),
            ({"max_attemps": 1}, "unknown"),
            ({"max_retries": 0}, "max_retries"),
            ({"max_retries": -1}, "max_retries"),
            ({"max_retries": 11}, "max_retries"),
            ({"max_retries": True}, "max_retries"),
            ({"max_retries": "5"}, "max_retries"),
            ({"initial_delay_seconds": 0}, "initial_delay_seconds"),
            ({"initial_delay_seconds": -1}, "initial_delay_seconds"),
            ({"initial_delay_seconds": 301}, "initial_delay_seconds"),
            ({"initial_delay_seconds": float("nan")}, "initial_delay_seconds"),
            ({"initial_delay_seconds": float("inf")}, "initial_delay_seconds"),
            ({"initial_delay_seconds": float("-inf")}, "initial_delay_seconds"),
            ({"initial_delay_seconds": True}, "initial_delay_seconds"),
            ({"initial_delay_seconds": "1"}, "initial_delay_seconds"),
            ({"backoff_multiplier": 1.0}, "backoff_multiplier"),
            ({"backoff_multiplier": 11.0}, "backoff_multiplier"),
            ({"backoff_multiplier": 1e200}, "backoff_multiplier"),
            ({"backoff_multiplier": float("nan")}, "backoff_multiplier"),
            ({"backoff_multiplier": float("inf")}, "backoff_multiplier"),
            ({"backoff_multiplier": True}, "backoff_multiplier"),
        ]
        for block, expected_field in invalid_cases:
            with self.subTest(block=block):
                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / "config.json"
                    path.write_text(json.dumps({"mode": "test", "live_password": "", "retry": block}))
                    with self.assertRaises(ConfigError) as caught:
                        load_config(path)
                    self.assertIn(expected_field, str(caught.exception))

    def test_13_real_handler_fault_modes_timeout_before_and_after_post(self):
        # Timeout before post retries without transport and ends Dead with 0 stock entries
        c1, sleeps1, _ = self._make_connector(retry_config={"max_retries": 2})
        c1.fault_mode = "timeout_before_post"
        res1 = c1.process(_issue_msg(ref="J-FAULT-BEFORE"))
        self.assertEqual((res1.status, res1.code), ("Dead", "E-TIMEOUT"))
        self.assertEqual(len(sleeps1), 2)
        self.assertEqual(len(c1.ledger.entries), 0)
        self.assertEqual(exception_view.health(c1)["dead"], 1)

        # Timeout after post (lost reply) posts once, detects ledger entry on retry, finishes Posted E-DUP
        c2, sleeps2, _ = self._make_connector(retry_config={"max_retries": 2})
        c2.fault_mode = "timeout_after_post"
        res2 = c2.process(_issue_msg(ref="J-FAULT-AFTER"))
        self.assertEqual((res2.status, res2.code), ("Posted", "E-DUP"))
        self.assertEqual(len(c2.ledger.entries), 1)
        self.assertEqual(exception_view.health(c2)["dead"], 0)

    def test_14_next_retry_delay_never_overflows_on_large_multiplier(self):
        from connector.retry import next_retry_delay

        delay = next_retry_delay({"initial_delay_seconds": 1.0, "backoff_multiplier": 1e200}, 10)
        self.assertEqual(delay, 300.0)

    def test_15_network_errors_retry_while_local_oserror_and_keyerror_propagate(self):
        import socket
        import urllib.error

        # Genuine network errors retry with E-TIMEOUT
        for exc in (
            socket.timeout("timed out"),
            ConnectionError("reset"),
            socket.gaierror("dns failed"),
            urllib.error.URLError(socket.timeout("timed out")),
        ):
            c, sleeps, _ = self._make_connector(retry_config={"max_retries": 1})
            res = c.process(_issue_msg(ref=f"J-{type(exc).__name__}"), transport=lambda _m, e=exc: (_ for _ in ()).throw(e))
            self.assertEqual((res.status, res.code), ("Dead", "E-TIMEOUT"))
            self.assertEqual(len(sleeps), 1)

        # Local OSError and programming errors are NOT retried and propagate without E-TIMEOUT/Dead rows
        for non_net in (
            FileNotFoundError("missing file"),
            PermissionError("denied"),
            KeyError("qty"),
            urllib.error.URLError(FileNotFoundError("local")),
        ):
            c2, sleeps2, _ = self._make_connector(retry_config={"max_retries": 2})
            with self.assertRaises(type(non_net)):
                c2.process(_issue_msg(ref="J-NONNET"), transport=lambda _m, e=non_net: (_ for _ in ()).throw(e))
            self.assertEqual(sleeps2, [])
            self.assertEqual(c2.log, [])

        self.assertNotEqual(classify_failure(exc=KeyError("qty")), "retryable")
        self.assertNotEqual(classify_failure(exc=FileNotFoundError("x")), "retryable")

    def test_16_business_rejected_status_takes_precedence_over_timeout_code(self):
        self.assertEqual(classify_failure(status="Business Rejected", code="E-TIMEOUT"), "business")
        c, sleeps, _ = self._make_connector(retry_config={"max_retries": 2})
        res = c.process(
            _issue_msg(ref="J-BIZ-TO"),
            transport=lambda _m: Result("Business Rejected", "E-TIMEOUT", "", "Business rule rejected."),
        )
        self.assertEqual(res.status, "Business Rejected")
        self.assertEqual(sleeps, [])

    def test_17_dead_resend_does_not_add_dead_rows_or_increment_attempts(self):
        c, _, _ = self._make_connector(retry_config={"max_retries": 2})
        c.fault_mode = "timeout_before_post"
        res = c.process(_issue_msg(ref="J-D"))
        self.assertEqual(res.status, "Dead")
        self.assertEqual(exception_view.health(c)["dead"], 1)
        initial_attempts = exception_view.exception_list(c)[0]["attempts"]
        self.assertEqual(initial_attempts, 3)

        for _ in range(3):
            refused = c.process(_issue_msg(ref="J-D"))
            self.assertEqual(refused.status, "Dead")
            self.assertIn("Support replay", refused.message)

        self.assertEqual(exception_view.health(c)["dead"], 1)
        self.assertEqual(exception_view.exception_list(c)[0]["attempts"], 3)
        self.assertEqual(len(c.ledger.entries), 0)

    def test_18_transport_posted_response_always_writes_log_row(self):
        c, _, _ = self._make_connector()

        def transport_posts(msg):
            entry = c.ledger.submit(
                "issue", msg["id"], msg["work_order"], "ST-20", 120, "Kg", "H-441",
                "Raw Material Store", "Forging WIP",
            )
            return Result("Posted", "", entry.name, "Posted.")

        res = c.process(_issue_msg(ref="J-POSTED-LOG"), transport=transport_posts)
        self.assertEqual(res.status, "Posted")
        self.assertEqual(len(c.ledger.entries), 1)
        self.assertEqual(len(c.log), 1)
        self.assertEqual(c.log[0].status, "Posted")

        # Reprocessing the same message does not create another ledger entry or Posted row
        dup = c.process(_issue_msg(ref="J-POSTED-LOG"), transport=transport_posts)
        self.assertEqual((dup.status, dup.code), ("Posted", "E-DUP"))
        self.assertEqual(len(c.ledger.entries), 1)

    def test_19_catalogue_classification_matches_shared_catalogue(self):
        import urllib.error
        from connector import error_catalogue, retry

        self.assertIs(retry.classify_failure, error_catalogue.classify_failure)
        self.assertIs(retry.is_transient_exception, error_catalogue.is_transient_exception)
        self.assertIs(retry.get_catalogue(), error_catalogue.ERROR_CATALOGUE)

        # HTTP 503, 408, 429 are retryable; 401/403 auth; E-AUTH + ConnectionError stays auth
        self.assertTrue(retry.is_transient_exception(urllib.error.HTTPError("http://x", 503, "Unavailable", {}, None)))
        self.assertTrue(retry.is_transient_exception(urllib.error.HTTPError("http://x", 408, "Timeout", {}, None)))
        self.assertTrue(retry.is_transient_exception(urllib.error.HTTPError("http://x", 429, "Rate Limit", {}, None)))
        self.assertFalse(retry.is_transient_exception(urllib.error.HTTPError("http://x", 401, "Unauthorized", {}, None)))
        self.assertFalse(retry.is_transient_exception(urllib.error.HTTPError("http://x", 403, "Forbidden", {}, None)))
        self.assertEqual(retry.classify_failure(code="E-AUTH", exc=ConnectionError("drop")), "auth")

        # All 16 catalogue codes match shared ERROR_CATALOGUE rules
        for code, entry in error_catalogue.ERROR_CATALOGUE.items():
            cls = retry.classify_failure(code=code)
            if entry["retry"]:
                self.assertEqual(cls, "retryable", code)
            elif entry["status"] == "Posted":
                self.assertEqual(cls, "posted", code)
            elif entry["status"] == "Business Rejected":
                self.assertEqual(cls, "business", code)
            elif code == "E-AUTH":
                self.assertEqual(cls, "auth", code)
            else:
                self.assertEqual(cls, "technical", code)

        self.assertEqual(retry.classify_failure(status="Business Rejected", code="E-TIMEOUT"), "business")
        self.assertFalse(retry.is_transient_exception(FileNotFoundError("missing")))
        self.assertFalse(retry.is_transient_exception(PermissionError("denied")))


if __name__ == "__main__":
    unittest.main()
