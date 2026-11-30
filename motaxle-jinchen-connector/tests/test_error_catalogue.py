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

    def test_http_statuses_and_transport_exceptions_map_to_technical_failed(self):
        for status in (408, 429, 500, 502, 503, 504):
            mapped = map_jinchen_error(raw_response={"http_status": status})
            self.assertEqual((mapped["code"], mapped["status"]), ("E-TIMEOUT", "Technical Failed"), status)

        for auth_status in (401, 403, "401", "403"):
            mapped = map_jinchen_error(raw_response={"http_status": auth_status})
            self.assertEqual((mapped["code"], mapped["status"]), ("E-AUTH", "Technical Failed"), auth_status)

        for exc in (
            http.client.RemoteDisconnected("drop"),
            urllib.error.URLError(socket.timeout("timed out")),
            OSError("Network is unreachable"),
            ssl.SSLError("SSL handshake failed"),
        ):
            mapped = map_jinchen_error(exc=exc)
            self.assertEqual((mapped["code"], mapped["status"]), ("E-TIMEOUT", "Technical Failed"), type(exc))

    def test_malformed_or_unknown_external_errors_fall_back_to_technical_failed_timeout(self):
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
        self.assertEqual(get_error_entry("E-NONEXISTENT")["code"], "E-TIMEOUT")

    def test_keyword_matching_uses_whole_words_and_specific_precedence(self):
        # Counterexamples from review:
        self.assertEqual(map_jinchen_error(raw_response={"error": "Client not authorised"})["code"], "E-AUTH")
        self.assertEqual(map_jinchen_error(raw_response={"error": "author signature missing"})["code"], "E-TIMEOUT")
        self.assertEqual(map_jinchen_error(raw_response={"error": "warehouse has not enough free stock"})["code"], "E-STOCK")
        self.assertEqual(map_jinchen_error(raw_response={"error": "duplicate batch already posted"})["code"], "E-DUP")
        self.assertEqual(map_jinchen_error(raw_response={"error": "Error at UNIT-5"})["code"], "E-TIMEOUT")
        self.assertEqual(map_jinchen_error(raw_response={"error": "Item not on the BOM"})["code"], "E-ITEM")
        self.assertEqual(map_jinchen_error(raw_response={"error": "BOM mismatch"})["code"], "E-BOM")

        # Additional positive keyword coverage across the catalogue:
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
        self.assertEqual(classify_failure(exc=TimeoutError("timed out")), "retryable")
        self.assertEqual(classify_failure(status="Business Rejected", code=""), "business")
        self.assertEqual(classify_failure(status="Technical Failed", code=""), "technical")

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
