"""Regression tests for the Complete 16-Code Error Catalogue (US-028)."""

import http.client
import socket
import ssl
import unittest
import urllib.error

import server
from connector import exceptions as exception_view
from connector.error_catalogue import (
    CATALOGUE_CODES,
    ERROR_CATALOGUE,
    classify_failure,
    get_error_entry,
    is_transient_exception,
    map_jinchen_error,
)
from connector.poc import Connector, LogRow, RAW, WIP


def _issue_msg(ref="J-100", **extra):
    msg = {
        "kind": "issue",
        "id": ref,
        "work_order": "WO-2401",
        "item": "ST-20",
        "qty": 10,
        "uom": "Kg",
        "batch": "H-441",
        "from_warehouse": RAW,
        "to_warehouse": WIP,
    }
    msg.update(extra)
    return msg


class ErrorCatalogueTests(unittest.TestCase):
    def test_exactly_16_codes_defined_with_plan_retry_flags_and_explanations(self):
        self.assertEqual(len(ERROR_CATALOGUE), 16)
        self.assertEqual(CATALOGUE_CODES, tuple(ERROR_CATALOGUE))

        for code, entry in ERROR_CATALOGUE.items():
            self.assertEqual(entry["code"], code)
            self.assertTrue(entry["explanation"])
            self.assertTrue(entry["action"])
            self.assertIn(entry["status"], ("Posted", "Business Rejected", "Technical Failed"))
            self.assertIsInstance(entry["retry"], bool)
            self.assertEqual(entry["retry"], code == "E-TIMEOUT")

    def test_jinchen_reply_field_does_not_simulate_transport_failure_and_edup_stays_first(self):
        c = Connector()
        first = c.process(_issue_msg(ref="J-1", jinchen_reply={"http_status": 504, "error": "Gateway timeout"}))
        self.assertEqual(first.status, "Posted")
        self.assertEqual(first.code, "")

        # Resending an already-posted message returns E-DUP before any other mapping.
        dup = c.process(_issue_msg(ref="J-1"))
        self.assertEqual((dup.status, dup.code), ("Posted", "E-DUP"))
        self.assertEqual(dup.document, first.document)

    def test_replay_of_technical_failed_row_succeeds_once_recovered(self):
        c = Connector()
        c.log.append(
            LogRow(
                ref="J-TO-1",
                work_order="WO-2401",
                kind="issue",
                status="Technical Failed",
                code="E-TIMEOUT",
                document="",
                repeat_key="J-TO-1|WO-2401|issue",
                payload=_issue_msg(ref="J-TO-1"),
                received={"item": "ST-20", "qty": 10, "uom": "Kg"},
            )
        )
        replayed = exception_view.replay(c, 0, "Support")
        self.assertEqual((replayed["status"], replayed["code"]), ("Posted", ""))
        self.assertEqual(exception_view.exception_list(c), [])

    def test_http_statuses_and_network_exceptions_map_and_classify_correctly(self):
        for status in (408, 429, 500, 502, 503, 504):
            mapped = map_jinchen_error(raw_response={"http_status": status})
            self.assertEqual((mapped["code"], mapped["status"]), ("E-TIMEOUT", "Technical Failed"), status)

        for auth_status in (401, 403, "401", "403"):
            mapped = map_jinchen_error(raw_response={"http_status": auth_status})
            self.assertEqual((mapped["code"], mapped["status"]), ("E-AUTH", "Technical Failed"), auth_status)

        for exc in (
            http.client.RemoteDisconnected("drop"),
            urllib.error.URLError(socket.timeout("timed out")),
            socket.gaierror("dns failed"),
            ssl.SSLError("SSL handshake failed"),
            ConnectionError("reset"),
            TimeoutError("timed out"),
        ):
            self.assertTrue(is_transient_exception(exc), type(exc))
            mapped = map_jinchen_error(exc=exc)
            self.assertEqual((mapped["code"], mapped["status"]), ("E-TIMEOUT", "Technical Failed"), type(exc))

        # Finding 1 regression: code precedence, HTTPError statuses, and local exceptions never retry
        self.assertEqual(
            classify_failure(code="E-AUTH", exc=urllib.error.HTTPError("http://x", 401, "Unauthorized", {}, None)),
            "auth",
        )
        self.assertEqual(
            classify_failure(exc=urllib.error.HTTPError("http://x", 403, "Forbidden", {}, None)),
            "auth",
        )
        self.assertEqual(
            classify_failure(exc=urllib.error.HTTPError("http://x", 400, "Bad Request", {}, None)),
            "technical",
        )
        self.assertEqual(
            classify_failure(exc=urllib.error.HTTPError("http://x", 408, "Timeout", {}, None)),
            "retryable",
        )
        self.assertEqual(
            classify_failure(exc=urllib.error.HTTPError("http://x", 429, "Rate Limit", {}, None)),
            "retryable",
        )
        self.assertEqual(
            classify_failure(exc=urllib.error.HTTPError("http://x", 500, "Server Error", {}, None)),
            "retryable",
        )
        self.assertEqual(classify_failure(exc=FileNotFoundError("x")), "technical")
        self.assertEqual(classify_failure(exc=PermissionError("x")), "technical")
        self.assertEqual(classify_failure(exc=KeyError("x")), "technical")
        self.assertEqual(classify_failure(exc=TimeoutError("timed out")), "retryable")

    def test_malformed_or_unknown_external_errors_and_unknown_code_fallback(self):
        for weird in (
            None,
            123,
            "something totally unknown xyzzy",
            {"code": "E-FAKE-999", "error": "gibberish"},
            {"error": "unexpected internal failure"},
        ):
            mapped = map_jinchen_error(raw_response=weird)
            self.assertIn(mapped["code"], ERROR_CATALOGUE)
            self.assertEqual((mapped["code"], mapped["status"]), ("E-TIMEOUT", "Technical Failed"))

        # Finding 3: Unknown codes get neutral entry, never E-TIMEOUT
        unknown = get_error_entry("JX-77")
        self.assertEqual(unknown["code"], "JX-77")
        self.assertFalse(unknown["retry"])
        self.assertNotIn("timed out", unknown["explanation"].lower())
        self.assertNotIn("automatic retries", unknown["action"].lower())

        c = Connector()
        c.log.append(
            LogRow(
                ref="J-UNK",
                work_order="WO-2401",
                kind="issue",
                status="Business Rejected",
                code="JX-77",
                document="",
                repeat_key="J-UNK|WO-2401|issue",
                payload=_issue_msg(ref="J-UNK"),
                received={"item": "ST-20", "qty": 10, "uom": "Kg"},
            )
        )
        listed = exception_view.exception_list(c)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["code"], "JX-77")
        self.assertEqual(listed[0]["status"], "Business Rejected")
        self.assertIn("Unknown error code", listed[0]["explanation"])
        self.assertNotIn("timed out", listed[0]["explanation"].lower())
        self.assertNotIn("automatic retries", listed[0]["action"].lower())

    def test_keyword_matching_uses_whole_words_and_never_maps_free_text_to_edup(self):
        # Finding 2: Duplicate serial/batch wording maps to Business Rejected (E-SERIAL/E-BATCH), never E-DUP
        for text, expected_code in (
            ("Duplicate serial number SN-9", "E-SERIAL"),
            ("Serial SN-9 already posted", "E-SERIAL"),
            ("Duplicate batch B-1 for work order", "E-BATCH"),
            ("duplicate batch already posted", "E-BATCH"),
        ):
            mapped = map_jinchen_error(raw_response={"error": text})
            self.assertEqual((mapped["code"], mapped["status"]), (expected_code, "Business Rejected"), text)

        # Explicit Jinchen E-DUP code remains supported
        explicit_dup = map_jinchen_error(raw_response={"code": "E-DUP", "error": "Already posted"})
        self.assertEqual((explicit_dup["code"], explicit_dup["status"]), ("E-DUP", "Posted"))

        # Other keyword counterexamples:
        self.assertEqual(map_jinchen_error(raw_response={"error": "Client not authorised"})["code"], "E-AUTH")
        self.assertEqual(map_jinchen_error(raw_response={"error": "author signature missing"})["code"], "E-TIMEOUT")
        self.assertEqual(map_jinchen_error(raw_response={"error": "warehouse has not enough free stock"})["code"], "E-STOCK")
        self.assertEqual(map_jinchen_error(raw_response={"error": "Error at UNIT-5"})["code"], "E-TIMEOUT")
        self.assertEqual(map_jinchen_error(raw_response={"error": "Item not on the BOM"})["code"], "E-ITEM")
        self.assertEqual(map_jinchen_error(raw_response={"error": "BOM mismatch"})["code"], "E-BOM")

        cases = [
            ("wrong unit of measure", "E-UOM"),
            ("invalid warehouse", "E-WH"),
            ("missing heat number", "E-BATCH"),
            ("quantity exceeds limit", "E-QTY"),
            ("invalid operation route", "E-OP"),
            ("missing scrap reason", "E-REASON"),
            ("Final QC Hold required", "E-QC"),
            ("work order closed", "E-CLOSED"),
            ("invalid serial number", "E-SERIAL"),
            ("post-issue amendment", "E-AMEND"),
            ("unknown item code", "E-ITEM"),
        ]
        for msg, expected_code in cases:
            self.assertEqual(map_jinchen_error(raw_response={"error": msg})["code"], expected_code, msg)

    def test_classify_failure_derives_from_catalogue(self):
        self.assertEqual(classify_failure(code="E-TIMEOUT"), "retryable")
        self.assertEqual(classify_failure(code="E-AUTH"), "auth")
        self.assertEqual(classify_failure(code="E-ITEM"), "business")
        self.assertEqual(classify_failure(code="E-BOM"), "business")
        self.assertEqual(classify_failure(code="E-SERIAL"), "business")
        self.assertEqual(classify_failure(code="E-AMEND"), "business")
        self.assertEqual(classify_failure(code="E-DUP"), "posted")
        self.assertEqual(classify_failure(status="Business Rejected", code="E-TIMEOUT"), "business")

    def test_exception_list_and_desk_page_show_explanation_and_action(self):
        c = Connector()
        raw_reply = {"http_status": 504, "error": "Upstream Jinchen gateway timed out", "trace": "gw-42"}
        c.log.append(
            LogRow(
                ref="J-RAW",
                work_order="WO-2401",
                kind="issue",
                status="Technical Failed",
                code="E-TIMEOUT",
                document="",
                repeat_key="J-RAW|WO-2401|issue",
                payload=_issue_msg(ref="J-RAW", jinchen_reply=raw_reply),
                received={"item": "ST-20", "qty": 10, "uom": "Kg"},
            )
        )

        listed = exception_view.exception_list(c)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["code"], "E-TIMEOUT")
        self.assertEqual(listed[0]["explanation"], ERROR_CATALOGUE["E-TIMEOUT"]["explanation"])
        self.assertEqual(listed[0]["action"], ERROR_CATALOGUE["E-TIMEOUT"]["action"])

        self.assertIn("<th>Explanation</th><th>Action</th>", server.PAGE)
        self.assertIn("row.action", server.PAGE)

        opened = exception_view.open_payload(c, listed[0]["row"], "Support")
        self.assertTrue(opened["ok"])
        self.assertEqual(opened["payload"]["jinchen_reply"], raw_reply)


if __name__ == "__main__":
    unittest.main()
