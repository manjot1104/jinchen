"""Regression and acceptance tests for Audited Stop Switches (Switch A & Switch B)."""

from datetime import datetime, timezone, timedelta
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from connector import exceptions as exception_view
from connector.inbox import read_all
from connector.poc import Connector, RAW, WIP
from connector.switches import SWITCH_RECIPIENTS, SwitchAuditStore
import server


def _issue_msg(ref, from_wh=RAW):
    return {
        "kind": "issue",
        "id": ref,
        "work_order": "WO-2401",
        "item": "ST-20",
        "qty": 10,
        "uom": "Kg",
        "batch": "H-441",
        "from_warehouse": from_wh,
        "to_warehouse": WIP,
    }


def _return_msg(ref):
    return {
        "kind": "return",
        "id": ref,
        "work_order": "WO-2401",
        "against": "J-100",
        "item": "ST-20",
        "qty": 2,
        "uom": "Kg",
        "batch": "H-441",
    }


def _receipt_msg(ref):
    return {
        "kind": "receipt",
        "id": ref,
        "work_order": "WO-2401",
        "item": "CR-100",
        "qty": 10,
        "uom": "Nos",
        "batch": "B-10",
        "heat": "H-441",
    }


def _disposition_msg(ref):
    return {
        "kind": "disposition",
        "id": ref,
        "work_order": "WO-2401",
        "item": "CR-100",
        "qty": 1,
        "decision": "rejection",
        "reason": "forge-crack",
    }


class AuditedStopSwitchesTests(unittest.TestCase):
    def test_switch_a_blocks_all_four_stock_operations_and_never_auto_flushes(self):
        with tempfile.TemporaryDirectory() as temp:
            desk = server.Desk(log_path=str(Path(temp) / "log.jsonl"))
            desk.set_switch("A", True, actor="Ananya", reason="Audit check")

            for idx, msg in enumerate((
                _issue_msg("J-1"),
                _return_msg("R-1"),
                _receipt_msg("C-1"),
                _disposition_msg("D-1"),
            ), 1):
                res = desk.apply(f"op-{idx}", msg)
                self.assertEqual(res["status"], "Queued")

            self.assertEqual(len(desk.connector.ledger.entries), 0)
            self.assertEqual(len(desk.connector.log), 4)
            self.assertTrue(all(row.status == "Queued" for row in desk.connector.log))

            # Turning Switch A off must NOT auto-flush queued rows
            desk.set_switch("A", False, actor="Ananya", reason="Resume")
            self.assertEqual(len(desk.connector.ledger.entries), 0)

    def test_switch_b_blocks_and_allows_release_independently_of_switch_a(self):
        with tempfile.TemporaryDirectory() as temp:
            desk = server.Desk(log_path=str(Path(temp) / "log.jsonl"))
            desk.set_switch("A", True, actor="Ananya")
            self.assertFalse(desk.switch_b)

            desk.set_switch("B", True, actor="Manjot")
            self.assertTrue(desk.switch_a)
            self.assertTrue(desk.switch_b)

            blocked = desk.release()
            self.assertEqual(blocked["status"], "Stopped")
            self.assertFalse(desk.released)

            desk.set_switch("B", False, actor="Manjot")
            self.assertTrue(desk.switch_a)
            allowed = desk.release()
            self.assertEqual(allowed["status"], "Sent")
            self.assertTrue(desk.released)

    def test_anonymous_toggles_rejected_and_every_toggle_audited_with_timezone_and_recipients(self):
        with tempfile.TemporaryDirectory() as temp:
            desk = server.Desk(log_path=str(Path(temp) / "log.jsonl"), require_actor=True)
            for bad_actor in (None, "", "   "):
                with self.assertRaises(ValueError):
                    desk.set_switch("A", True, actor=bad_actor)
            self.assertFalse(desk.switch_a)
            self.assertEqual(desk.switch_audit.events, [])

            desk.set_switch("A", True, actor="Ananya", reason="token=secret123 bad mapping")
            desk.set_switch("A", False, actor="Manjot", reason="verified")

            events = desk.switch_audit.events
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["switch"], "A")
            self.assertEqual(events[0]["previous_state"], False)
            self.assertEqual(events[0]["new_state"], True)
            self.assertEqual(events[0]["actor"], "Ananya")
            self.assertIn("token=***", events[0]["reason"])
            self.assertNotIn("secret123", events[0]["reason"])
            # Timezone-aware ISO-8601 timestamp
            parsed_ts = datetime.fromisoformat(events[0]["timestamp"])
            self.assertIsNotNone(parsed_ts.tzinfo)

            # Both ON and OFF toggles notify all 3 recipients (2 toggles * 3 = 6 notices)
            notices = desk.switch_audit.notifications
            self.assertEqual(len(notices), 6)
            self.assertEqual({n["recipient"] for n in notices[:3]}, set(SWITCH_RECIPIENTS))
            self.assertEqual({n["recipient"] for n in notices[3:]}, set(SWITCH_RECIPIENTS))

    def test_persistence_across_restart_and_audit_or_notification_failure_safety(self):
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "log.jsonl"
            desk1 = server.Desk(log_path=str(log_path))
            desk1.set_switch("A", True, actor="Ananya", reason="hold")

            # Restart restores switch state, audit history, and notifications
            desk2 = server.Desk(log_path=str(log_path))
            self.assertTrue(desk2.switch_a)
            self.assertEqual(len(desk2.switch_audit.events), 1)
            self.assertEqual(len(desk2.switch_audit.notifications), 3)
            self.assertEqual(desk2.payload()["switch_last_changed"]["A"]["actor"], "Ananya")

            # Failed audit write must NOT flip the switch
            with mock.patch.object(desk2.switch_audit, "_append_jsonl", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    desk2.set_switch("A", False, actor="Ananya")
            self.assertTrue(desk2.switch_a)
            self.assertEqual(len(desk2.switch_audit.events), 1)

            # Failed notification write surfaces warning and recovers on flush
            real_append = desk2.switch_audit._append_jsonl
            def fail_mailbox(path, record):
                if Path(path).name == "switch_notifications.jsonl":
                    raise OSError("mailbox locked")
                return real_append(path, record)

            with mock.patch.object(desk2.switch_audit, "_append_jsonl", side_effect=fail_mailbox):
                desk2.set_switch("B", True, actor="Manjot", reason="test")
            self.assertTrue(desk2.switch_b)
            self.assertIn("mailbox locked", desk2.payload()["switch_notifications_warning"])

            delivered = desk2.switch_audit.flush_pending_notifications()
            self.assertEqual(delivered, 3)
            self.assertEqual(desk2.payload()["switch_notifications_warning"], "")

    def test_http_api_switch_requires_actor_and_updates_backend_state(self):
        import io
        with tempfile.TemporaryDirectory() as temp:
            old_desk = server.DESK
            server.DESK = server.Desk(log_path=str(Path(temp) / "log.jsonl"), require_actor=True)
            try:
                def call_switch(payload_dict, headers=None):
                    raw = json.dumps(payload_dict).encode("utf-8")
                    out = io.BytesIO()
                    handler = server.Handler.__new__(server.Handler)
                    handler.path = "/api/switch"
                    handler.rfile = io.BytesIO(raw)
                    handler.wfile = out
                    hdrs = {"Content-Length": str(len(raw))}
                    if headers:
                        hdrs.update(headers)
                    handler.headers = hdrs
                    statuses = []
                    handler.send_response = lambda code: statuses.append(code)
                    handler.send_header = lambda k, v: None
                    handler.end_headers = lambda: None
                    handler.do_POST()
                    return statuses[0], json.loads(out.getvalue().decode("utf-8"))

                status1, body1 = call_switch({"name": "A", "on": True})
                self.assertEqual(status1, 403)
                self.assertIn("error", body1)
                self.assertFalse(server.DESK.switch_a)

                status2, body2 = call_switch({"name": "A", "on": True, "actor": "Ananya", "reason": "E-WH check"})
                self.assertEqual(status2, 200)
                self.assertTrue(body2["switch_a"])
                self.assertEqual(body2["switch_last_changed"]["A"]["actor"], "Ananya")
            finally:
                server.DESK = old_desk

    def test_ewh_failure_and_selective_replay_acceptance_scenario(self):
        with tempfile.TemporaryDirectory() as temp:
            desk = server.Desk(log_path=str(Path(temp) / "log.jsonl"))

            # 1. Submit 10 issue rows that fail with E-WH due to invalid warehouse mapping
            for i in range(1, 11):
                res = desk.apply(f"bad-wh-{i}", _issue_msg(f"J-WH-{i}", from_wh="Wrong Store"))
                self.assertEqual(res["status"], "Business Rejected")
                self.assertEqual(res["code"], "E-WH")
            self.assertEqual(len(desk.connector.ledger.entries), 0)

            # 2. Engage Switch A (stop stock posting) and submit 11th issue
            desk.set_switch("A", True, actor="Ananya", reason="Stop stock posting on E-WH")
            res11 = desk.apply("issue-11", _issue_msg("J-WH-11", from_wh="Wrong Store"))
            self.assertEqual(res11["status"], "Queued")
            self.assertEqual(len(desk.connector.ledger.entries), 0)
            self.assertEqual(len(desk.connector.log), 11)

            # 3. Fix warehouse mapping on the 5 explicitly selected rows and disengage Switch A for manual replay
            selected_indices = [0, 2, 4, 6, 8]
            for idx in selected_indices:
                desk.connector.log[idx].payload["from_warehouse"] = RAW

            # Disengage Switch A first: must create 0 automatic stock entries
            desk.set_switch("A", False, actor="Ananya", reason="Warehouse mapping fixed")
            self.assertEqual(len(desk.connector.ledger.entries), 0)

            # 4. Selectively replay only those 5 selected rows
            for idx in selected_indices:
                replayed = desk.replay(idx, "Support")
                self.assertEqual(replayed["status"], "Posted")
                self.assertTrue(replayed["document"].startswith("STE-"))

            # 5. Exactly 5 stock entries created, 6 rows remain unposted
            self.assertEqual(len(desk.connector.ledger.entries), 5)
            posted_refs = {e.ref for e in desk.connector.ledger.entries}
            self.assertEqual(posted_refs, {"J-WH-1", "J-WH-3", "J-WH-5", "J-WH-7", "J-WH-9"})
            self.assertEqual(len(exception_view.exception_list(desk.connector)), 5)  # 5 unselected E-WH rows
            self.assertEqual(desk.connector.log[10].status, "Queued")  # 11th queued row still unposted

            # Repeated replay of an already-posted row creates 0 duplicate entries
            dup = desk.replay(0, "Support")
            self.assertEqual(dup["code"], "E-DUP")
            self.assertEqual(len(desk.connector.ledger.entries), 5)


if __name__ == "__main__":
    unittest.main()
