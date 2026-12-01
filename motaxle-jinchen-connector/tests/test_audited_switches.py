"""Regression and acceptance tests for Audited Stop Switches (Switch A & Switch B)."""

from datetime import datetime
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from connector import exceptions as exception_view
from connector.poc import RAW, WIP, mask_text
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


def _post_json(path, payload_dict=None, headers=None):
    raw = b"" if payload_dict is None else json.dumps(payload_dict).encode("utf-8")
    out = io.BytesIO()
    handler = server.Handler.__new__(server.Handler)
    handler.path = path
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

    # Finding 1: Reset must refuse when Switch A or B is ON and preserve audit history.
    def test_reset_refused_while_switch_a_or_b_is_on_and_preserves_audit_history(self):
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "log.jsonl"
            audit_path = Path(temp) / "switch_audit.jsonl"
            mailbox_path = Path(temp) / "notifications.jsonl"

            old_desk = server.DESK
            server.DESK = server.Desk(log_path=str(log_path))
            try:
                server.DESK.set_switch("A", True, actor="Ananya", reason="Hold stock")
                status_a, body_a = _post_json("/api/reset")
                self.assertEqual(status_a, 409)
                self.assertIn("Switch A or Switch B is on", body_a["error"])
                self.assertTrue(server.DESK.switch_a)
                self.assertEqual(len(server.DESK.switch_audit.events), 1)
                self.assertTrue(audit_path.exists())
                self.assertTrue(mailbox_path.exists())

                server.DESK.set_switch("A", False, actor="Ananya", reason="Clear A")
                server.DESK.set_switch("B", True, actor="Manjot", reason="Hold release")
                status_b, body_b = _post_json("/api/reset")
                self.assertEqual(status_b, 409)
                self.assertTrue(server.DESK.switch_b)
                self.assertEqual(len(server.DESK.switch_audit.events), 3)

                # Turn B off with an explicit actor, then reset succeeds while preserving audit/notifications.
                server.DESK.set_switch("B", False, actor="Manjot", reason="Clear B")
                status_ok, _ = _post_json("/api/reset")
                self.assertEqual(status_ok, 200)
                self.assertFalse(server.DESK.switch_a)
                self.assertFalse(server.DESK.switch_b)
                self.assertEqual(len(server.DESK.switch_audit.events), 4)
                self.assertEqual(len(server.DESK.switch_audit.notifications), 12)
                self.assertEqual(len(audit_path.read_text(encoding="utf-8").splitlines()), 4)
            finally:
                server.DESK = old_desk

    # Finding 2 & 3: No default anonymous actor; UI preserves operator input and surfaces failures.
    def test_anonymous_toggles_rejected_and_ui_has_no_default_operator_and_shows_errors(self):
        with tempfile.TemporaryDirectory() as temp:
            old_desk = server.DESK
            server.DESK = server.Desk(log_path=str(Path(temp) / "log.jsonl"))
            try:
                for bad_actor in (None, "", "   ", "\t\n"):
                    with self.assertRaises(ValueError):
                        server.DESK.set_switch("A", True, actor=bad_actor)
                self.assertFalse(server.DESK.switch_a)
                self.assertEqual(server.DESK.switch_audit.events, [])

                status_empty, body_empty = _post_json("/api/switch", {"name": "A", "on": True, "actor": ""})
                self.assertEqual(status_empty, 403)
                self.assertIn("error", body_empty)

                status_ws, body_ws = _post_json("/api/switch", {"name": "A", "on": True, "actor": "   "})
                self.assertEqual(status_ws, 403)
                self.assertIn("error", body_ws)

                # Audit persistence failure returns HTTP 500
                with mock.patch.object(server.DESK.switch_audit, "_append_jsonl", side_effect=OSError("disk full")):
                    status_err, body_err = _post_json(
                        "/api/switch",
                        {"name": "A", "on": True, "actor": "Ananya"},
                    )
                self.assertEqual(status_err, 500)
                self.assertIn("disk full", body_err["error"])
                self.assertFalse(server.DESK.switch_a)

                # Real actor succeeds and is recorded accurately
                status_ok, body_ok = _post_json(
                    "/api/switch",
                    {"name": "A", "on": True, "actor": "Ananya", "reason": "E-WH check"},
                )
                self.assertEqual(status_ok, 200)
                self.assertTrue(body_ok["switch_a"])
                self.assertEqual(body_ok["switch_last_changed"]["A"]["actor"], "Ananya")

                # UI checks: no desk-operator default, placeholder present, draft preserved, errors surfaced
                self.assertNotIn("desk-operator", server.PAGE)
                self.assertIn('placeholder="Enter your name"', server.PAGE)
                self.assertIn("switchActorDraft", server.PAGE)
                self.assertIn("Network error while toggling switch", server.PAGE)
                self.assertIn("Switch toggle failed (HTTP", server.PAGE)
            finally:
                server.DESK = old_desk

    # Finding 4 & 9: Pending notification persistence, partial-recipient recovery, /api/state flush, no duplicates.
    def test_pending_notifications_persist_and_recover_across_restart_without_duplicates(self):
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "log.jsonl"
            mailbox_path = Path(temp) / "notifications.jsonl"

            desk1 = server.Desk(log_path=str(log_path))
            real_append = desk1.switch_audit._append_jsonl

            def fail_mailbox(path, record):
                if Path(path).name == "notifications.jsonl":
                    raise OSError("mailbox locked")
                return real_append(path, record)

            with mock.patch.object(desk1.switch_audit, "_append_jsonl", side_effect=fail_mailbox):
                desk1.set_switch("A", True, actor="Ananya", reason="hold")
                self.assertTrue(desk1.switch_a)
                self.assertIn("mailbox locked", desk1.payload()["switch_notifications_warning"])

            # Restart recovers and delivers all 3 missing notifications automatically
            desk2 = server.Desk(log_path=str(log_path))
            self.assertEqual(len(desk2.switch_audit.notifications), 3)
            self.assertEqual(desk2.switch_audit.pending_notifications, [])
            self.assertEqual(desk2.payload()["switch_notifications_warning"], "")

            # Simulate partial delivery (only 1 of 3 recipients delivered for a 2nd event) + existing PR #23 notice
            count = {"n": 0}
            real_append2 = desk2.switch_audit._append_jsonl
            def fail_after_one(path, record):
                if Path(path).name == "notifications.jsonl":
                    count["n"] += 1
                    if count["n"] >= 2:
                        raise OSError("partial failure")
                return real_append2(path, record)

            with mock.patch.object(desk2.switch_audit, "_append_jsonl", side_effect=fail_after_one):
                desk2.set_switch("A", False, actor="Manjot", reason="resume")
            lines = mailbox_path.read_text(encoding="utf-8").splitlines()
            pr23_notice = json.dumps({"notification_id": "e_amend|x|Planner", "type": "e_amend", "recipient": "Planner"})
            mailbox_path.write_text("\n".join(lines + [pr23_notice]) + "\n", encoding="utf-8")

            desk3 = server.Desk(log_path=str(log_path))
            self.assertEqual(len(desk3.switch_audit.notifications), 6)
            ids = [n["notification_id"] for n in desk3.switch_audit.notifications]
            self.assertEqual(len(ids), len(set(ids)))

            # Repeated restart creates 0 duplicates
            desk4 = server.Desk(log_path=str(log_path))
            self.assertEqual(len(desk4.switch_audit.notifications), 6)

    # Finding 5: Malformed JSON lines in audit/notification files must not crash startup or rewrite files.
    def test_malformed_audit_and_notification_lines_do_not_crash_startup(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            audit_path = base / "switch_audit.jsonl"
            mailbox_path = base / "notifications.jsonl"

            valid_ev1 = {
                "event_id": "sw-A-1",
                "switch": "A",
                "previous_state": False,
                "new_state": True,
                "actor": "Ananya",
                "timestamp": "2026-11-30T10:00:00+05:30",
                "reason": "first",
            }
            valid_ev2 = {
                "event_id": "sw-B-2",
                "switch": "B",
                "previous_state": False,
                "new_state": True,
                "actor": "Manjot",
                "timestamp": "2026-11-30T10:05:00+05:30",
                "reason": "second",
            }
            raw_audit = "\n".join([
                json.dumps(valid_ev1),
                '{"event_id": "sw-A-99", "switch": "A"',  # truncated JSON
                "not-json-at-all",
                json.dumps(["array", "not", "dict"]),
                json.dumps("plain-string"),
                json.dumps({"switch": "A", "new_state": False}),  # missing event_id
                json.dumps(valid_ev2),
            ]) + "\n"
            audit_path.write_text(raw_audit, encoding="utf-8")
            mailbox_path.write_text('{"broken": \n["not-a-dict"]\n', encoding="utf-8")

            desk = server.Desk(log_path=str(base / "log.jsonl"))
            self.assertTrue(desk.switch_a)
            self.assertTrue(desk.switch_b)
            self.assertEqual(len(desk.switch_audit.events), 2)
            self.assertTrue(desk.payload()["switch_notifications_warning"])
            # Original append-only audit file is untouched
            self.assertEqual(audit_path.read_text(encoding="utf-8"), raw_audit)

    # Finding 6: Same-state toggles must not create audit events or notifications.
    def test_same_state_toggle_creates_no_audit_event_and_returns_409(self):
        with tempfile.TemporaryDirectory() as temp:
            old_desk = server.DESK
            server.DESK = server.Desk(log_path=str(Path(temp) / "log.jsonl"))
            try:
                # OFF -> OFF
                s_off, b_off = _post_json("/api/switch", {"name": "A", "on": False, "actor": "Ananya"})
                self.assertEqual(s_off, 409)
                self.assertIn("already off", b_off["error"])
                self.assertEqual(len(server.DESK.switch_audit.events), 0)

                # Concurrent ON -> ON double-click / two-tab requests produce exactly 1 event
                results = []
                def toggle_worker():
                    results.append(server.DESK.set_switch("A", True, actor="Ananya", reason="double-click"))

                threads = [threading.Thread(target=toggle_worker) for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                self.assertEqual(results.count(True), 1)
                self.assertEqual(results.count(False), 3)
                self.assertEqual(len(server.DESK.switch_audit.events), 1)
                self.assertEqual(len(server.DESK.switch_audit.notifications), 3)

                s_on, b_on = _post_json("/api/switch", {"name": "A", "on": True, "actor": "Ananya"})
                self.assertEqual(s_on, 409)
                self.assertIn("already on", b_on["error"])
                self.assertEqual(len(server.DESK.switch_audit.events), 1)
            finally:
                server.DESK = old_desk

    # Finding 7: Secret masking covers underscore keys, JSON keys, quoted spaces, Bearer tokens.
    def test_secret_masking_covers_all_common_forms(self):
        samples = [
            ("erp_token=abc123", "abc123"),
            ("auth_token: abc", "abc"),
            ('{"password": "hunter2"}', "hunter2"),
            ('password="a b"', "a b"),
            ("Authorization: Bearer xyz987", "xyz987"),
        ]
        for raw, secret in samples:
            masked = mask_text(raw)
            self.assertNotIn(secret, masked, raw)
            self.assertIn("***", masked, raw)

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            desk = server.Desk(log_path=str(base / "log.jsonl"))
            desk.set_switch(
                "A",
                True,
                actor='Ananya erp_token=abc123',
                reason='auth_token: abc {"password": "hunter2"} password="a b"',
            )
            audit_text = (base / "switch_audit.jsonl").read_text(encoding="utf-8")
            mailbox_text = (base / "notifications.jsonl").read_text(encoding="utf-8")
            for secret in ("abc123", "hunter2", "a b"):
                self.assertNotIn(secret, audit_text)
                self.assertNotIn(secret, mailbox_text)
                self.assertNotIn(secret, json.dumps(desk.payload()))

    # Finding 8: Switch A must block Support replay for all stock-posting kinds.
    def test_switch_a_blocks_replay_for_all_stock_kinds_until_turned_off(self):
        with tempfile.TemporaryDirectory() as temp:
            old_desk = server.DESK
            server.DESK = server.Desk(log_path=str(Path(temp) / "log.jsonl"))
            try:
                # Create failed rows for issue, receipt, return, disposition
                server.DESK.apply("bad-issue", _issue_msg("J-1", from_wh="Wrong Store"))
                server.DESK.apply("bad-receipt", {**_receipt_msg("C-1"), "batch": ""})
                server.DESK.apply("bad-return", {**_return_msg("R-1"), "uom": "Nos"})
                server.DESK.apply("bad-disp", {**_disposition_msg("D-1"), "reason": ""})
                self.assertEqual(len(server.DESK.connector.ledger.entries), 0)

                server.DESK.set_switch("A", True, actor="Ananya", reason="Block replays")
                for row_idx in range(4):
                    status_code, body = _post_json("/api/replay", {"row": row_idx, "role": "Support"})
                    self.assertEqual(status_code, 403)
                    self.assertIn("Switch A is on", body["result"]["message"])
                self.assertEqual(len(server.DESK.connector.ledger.entries), 0)
                self.assertEqual(len(exception_view.exception_list(server.DESK.connector)), 4)

                # Turn Switch A off; permitted replay on a valid row succeeds
                server.DESK.apply("hold", {"kind": "hold", "id": "H-1", "work_order": "WO-2401"})
                server.DESK.apply("valid-while-held", _issue_msg("J-OK"))
                server.DESK.apply("resume", {"kind": "resume", "id": "RS-1", "work_order": "WO-2401"})
                server.DESK.set_switch("A", False, actor="Ananya", reason="Allow replay")
                replayed = server.DESK.replay(5, "Support")
                self.assertEqual(replayed["status"], "Posted")
                self.assertEqual(len(server.DESK.connector.ledger.entries), 1)
            finally:
                server.DESK = old_desk

    # Finding 10: Acceptance scenario without mutating historical log payloads.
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

            # 3. Replay while Switch A is still ON must remain blocked with 0 stock entries
            blocked_replay = desk.replay(0, "Support")
            self.assertEqual(blocked_replay["status"], "Refused")
            self.assertEqual(len(desk.connector.ledger.entries), 0)

            # 4. Disengage Switch A first: must create 0 automatic stock entries
            desk.set_switch("A", False, actor="Ananya", reason="Warehouse mapping fixed")
            self.assertEqual(len(desk.connector.ledger.entries), 0)

            # 5. Resend corrected messages for only the 5 explicitly selected orders
            selected_refs = ("J-WH-1", "J-WH-3", "J-WH-5", "J-WH-7", "J-WH-9")
            for ref in selected_refs:
                posted = desk.apply(f"fix-{ref}", _issue_msg(ref, from_wh=RAW))
                self.assertEqual(posted["status"], "Posted")
                self.assertTrue(posted["document"].startswith("STE-"))

            # Original failed E-WH payloads remain immutable
            for idx in (0, 2, 4, 6, 8):
                self.assertEqual(desk.connector.log[idx].payload["from_warehouse"], "Wrong Store")

            # 6. Exactly 5 stock entries created, 5 unselected E-WH + 1 Queued remain unposted
            self.assertEqual(len(desk.connector.ledger.entries), 5)
            posted_refs = {e.ref for e in desk.connector.ledger.entries}
            self.assertEqual(posted_refs, set(selected_refs))
            self.assertEqual(len(exception_view.exception_list(desk.connector)), 5)
            self.assertEqual(desk.connector.log[10].status, "Queued")

            # Repeated resend of an already-posted row creates 0 duplicate entries
            dup = desk.apply("dup-1", _issue_msg("J-WH-1", from_wh=RAW))
            self.assertEqual(dup["code"], "E-DUP")
            self.assertEqual(len(desk.connector.ledger.entries), 5)

    def test_stale_tab_409_syncs_state_on_toggle_and_reset(self):
        with tempfile.TemporaryDirectory() as temp:
            old_desk = server.DESK
            server.DESK = server.Desk(log_path=str(Path(temp) / "log.jsonl"))
            try:
                # Tab 1 turns Switch A on; stale Tab 2 sends on=True and gets 409 with fresh switch_a=True
                s1, b1 = _post_json("/api/switch", {"name": "A", "on": True, "actor": "Tab1"})
                self.assertEqual((s1, b1["switch_a"]), (200, True))
                s2, b2 = _post_json("/api/switch", {"name": "A", "on": True, "actor": "Tab2"})
                self.assertEqual(s2, 409)
                self.assertTrue(b2["switch_a"])
                self.assertIn("already on", b2["error"])

                # Reset while Switch A is on returns 409 with fresh switch_a=True
                s_rst, b_rst = _post_json("/api/reset")
                self.assertEqual(s_rst, 409)
                self.assertTrue(b_rst["switch_a"])

                # Tab 2 can then turn Switch A off cleanly
                s3, b3 = _post_json("/api/switch", {"name": "A", "on": False, "actor": "Tab2"})
                self.assertEqual((s3, b3["switch_a"]), (200, False))

                # Client JS syncs state from 409 payload in both toggleSwitch() and reset.onclick
                self.assertIn("state = Object.assign({}, data", server.PAGE)
                self.assertIn("typeof data.switch_a === \"boolean\"", server.PAGE)
            finally:
                server.DESK = old_desk

    def test_clearing_notifications_jsonl_does_not_resend_old_switch_notices(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            log_path = base / "log.jsonl"
            mailbox_path = base / "notifications.jsonl"

            desk1 = server.Desk(log_path=str(log_path))
            desk1.set_switch("A", True, actor="Ananya", reason="on")
            desk1.set_switch("A", False, actor="Ananya", reason="off")
            desk1.set_switch("B", True, actor="Manjot", reason="on")
            desk1.set_switch("B", False, actor="Manjot", reason="off")
            self.assertEqual(len(mailbox_path.read_text(encoding="utf-8").splitlines()), 12)

            # Simulate PR #23 Reset clearing notifications.jsonl, then restart Desk
            desk1.reset()
            self.assertFalse(mailbox_path.exists())
            desk2 = server.Desk(log_path=str(log_path))
            self.assertFalse(mailbox_path.exists())
            self.assertEqual(desk2.switch_audit.notifications, [])

            # New switch event after reset delivers its 3 new notifications
            desk2.set_switch("A", True, actor="Ananya", reason="new")
            self.assertEqual(len(mailbox_path.read_text(encoding="utf-8").splitlines()), 3)

    def test_non_utf8_bytes_in_audit_and_notifications_do_not_crash_startup(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            audit_path = base / "switch_audit.jsonl"
            mailbox_path = base / "notifications.jsonl"
            valid_ev = {
                "event_id": "sw-A-1",
                "switch": "A",
                "previous_state": False,
                "new_state": True,
                "actor": "Ananya",
                "timestamp": "2026-11-30T10:00:00+05:30",
                "reason": "valid",
            }
            audit_path.write_bytes(b"\xff\xfe garbage\n" + (json.dumps(valid_ev) + "\n").encode("utf-8"))
            mailbox_path.write_bytes(b"\xff\xfe garbage\n")

            desk = server.Desk(log_path=str(base / "log.jsonl"))
            self.assertTrue(desk.switch_a)
            self.assertEqual(len(desk.switch_audit.events), 1)
            self.assertTrue(any("non-UTF-8" in w for w in desk.switch_audit.warnings))


if __name__ == "__main__":
    unittest.main()
