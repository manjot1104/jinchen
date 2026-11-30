"""Regression tests for the Complete 16-Code Error Catalogue (US-028)."""

import http.client
import unittest

from connector import exceptions as exception_view
from connector.error_catalogue import (
    CATALOGUE_CODES,
    ERROR_CATALOGUE,
    get_error_entry,
    map_jinchen_error,
)
from connector.poc import Connector, RAW, WIP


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


def _receipt_msg(ref="C-1", batch="B-1", **extra):
    msg = {
        "kind": "receipt",
        "id": ref,
        "work_order": "WO-2401",
        "item": "CR-100",
        "qty": 10,
        "uom": "Nos",
        "batch": batch,
    }
    msg.update(extra)
    return msg


class ErrorCatalogueTests(unittest.TestCase):
    def test_exactly_16_codes_defined_with_plan_retry_flags_and_explanations(self):
        expected_codes = (
            "E-DUP", "E-ITEM", "E-UOM", "E-WH", "E-BATCH", "E-STOCK",
            "E-QTY", "E-OP", "E-REASON", "E-QC", "E-BOM", "E-CLOSED",
            "E-SERIAL", "E-AMEND", "E-AUTH", "E-TIMEOUT",
        )
        self.assertEqual(len(ERROR_CATALOGUE), 16)
        self.assertEqual(CATALOGUE_CODES, expected_codes)

        for code, entry in ERROR_CATALOGUE.items():
            self.assertEqual(entry["code"], code)
            self.assertTrue(entry["explanation"])
            self.assertTrue(entry["action"])
            self.assertIsInstance(entry["retry"], bool)
            self.assertEqual(entry["retry"], code == "E-TIMEOUT")

    def test_six_new_codes_actually_triggered_and_mapped(self):
        c = Connector()

        # 1. E-BOM
        bom_res = c.process(_issue_msg(ref="J-BOM", bom="WRONG-BOM"))
        self.assertEqual((bom_res.status, bom_res.code), ("Business Rejected", "E-BOM"))

        # 2. E-AMEND
        amend_res = c.process(_issue_msg(ref="J-AMEND", amendment=True))
        self.assertEqual((amend_res.status, amend_res.code), ("Business Rejected", "E-AMEND"))

        # 3. E-SERIAL (missing and duplicate serial)
        ser_missing = c.process(_receipt_msg(ref="C-SER-1", batch="B-10", serial="   "))
        self.assertEqual((ser_missing.status, ser_missing.code), ("Business Rejected", "E-SERIAL"))
        ser_ok = c.process(_receipt_msg(ref="C-SER-2", batch="B-11", serial="SN-001"))
        self.assertEqual(ser_ok.status, "Posted")
        ser_dup = c.process(_receipt_msg(ref="C-SER-3", batch="B-12", serial="SN-001"))
        self.assertEqual((ser_dup.status, ser_dup.code), ("Business Rejected", "E-SERIAL"))

        # 4. E-CLOSED
        c.process({"kind": "hold", "id": "H-1", "work_order": "WO-2401"})
        closed_res = c.process(_issue_msg(ref="J-CLOSED"))
        self.assertEqual((closed_res.status, closed_res.code), ("Business Rejected", "E-CLOSED"))

        # 5. E-AUTH via raw Jinchen reply
        c.process({"kind": "resume", "id": "RS-1", "work_order": "WO-2401"})
        auth_res = c.process(_issue_msg(
            ref="J-AUTH",
            jinchen_reply={"http_status": 401, "error": "Unauthorized token"},
        ))
        self.assertEqual((auth_res.status, auth_res.code), ("Technical Failed", "E-AUTH"))

        # 6. E-TIMEOUT via raw Jinchen reply and transient exception
        timeout_res = c.process(_issue_msg(
            ref="J-TO",
            jinchen_reply={"http_status": 504, "error": "Gateway timeout"},
        ))
        self.assertEqual((timeout_res.status, timeout_res.code), ("Technical Failed", "E-TIMEOUT"))
        self.assertEqual(map_jinchen_error(exc=http.client.RemoteDisconnected("drop"))["code"], "E-TIMEOUT")

    def test_malformed_or_random_external_errors_never_produce_non_catalogue_codes(self):
        for weird in (
            None,
            123,
            "something totally unknown xyzzy",
            {"code": "E-FAKE-999", "error": "gibberish"},
            {"error": "unexpected internal failure"},
        ):
            mapped = map_jinchen_error(raw_response=weird)
            self.assertIn(mapped["code"], ERROR_CATALOGUE)
            self.assertEqual(mapped["code"], "E-ITEM")
        self.assertEqual(get_error_entry("E-NONEXISTENT")["code"], "E-ITEM")

    def test_raw_jinchen_reply_preserved_in_payload_and_exception_list_shows_explanation(self):
        c = Connector()
        raw_reply = {"http_status": 504, "error": "Upstream Jinchen gateway timed out", "trace": "gw-42"}
        c.process(_issue_msg(ref="J-RAW", jinchen_reply=raw_reply))

        listed = exception_view.exception_list(c)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["code"], "E-TIMEOUT")
        self.assertEqual(listed[0]["explanation"], ERROR_CATALOGUE["E-TIMEOUT"]["explanation"])
        self.assertIn("action", listed[0])

        # Raw Jinchen reply remains accessible in payload for Support
        opened = exception_view.open_payload(c, listed[0]["row"], "Support")
        self.assertTrue(opened["ok"])
        self.assertEqual(opened["payload"]["jinchen_reply"], raw_reply)


if __name__ == "__main__":
    unittest.main()
