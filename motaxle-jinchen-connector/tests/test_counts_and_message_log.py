"""Regression and acceptance tests for Daily Counts, Last Successful Call, and Message Log."""

from datetime import datetime, timedelta, timezone
import io
import json
import tempfile
import unittest
from pathlib import Path

from connector.counts import daily_counts, last_successful_jinchen_call, message_log_rows
from connector.poc import Connector, LogRow
import server


def _issue_msg(ref, work_order="WO-2401"):
    return {
        "kind": "issue",
        "id": ref,
        "work_order": work_order,
        "item": "ST-20",
        "qty": 10,
        "uom": "Kg",
        "batch": "H-441",
        "from_warehouse": "Raw Material Store",
        "to_warehouse": "Forging WIP",
    }


class CountsAndMessageLogTests(unittest.TestCase):
    def test_wo_2401_filter_acceptance_and_clear_restores_all_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "log.jsonl"
            desk = server.Desk(log_path=str(log_path))
            desk.connector.process(_issue_msg("J-1", "WO-2401"))
            desk.connector.process(_issue_msg("J-2", "WO-9999"))
            desk.connector.process(_issue_msg("J-3", "WO-2401-EXTRA"))
            desk.connector.process({
                "kind": "issue", "id": "J-4", "work_order": "WO-2401",
                "item": "ST20", "qty": 1, "uom": "Kg", "batch": "H-441",
            })

            unfiltered = desk.message_log()
            self.assertEqual(len(unfiltered), 4)

            filtered = desk.message_log(work_order="WO-2401")
            self.assertEqual(len(filtered), 2)
            self.assertTrue(all(r["work_order"] == "WO-2401" for r in filtered))
            self.assertEqual([r["message_id"] for r in filtered], ["J-1", "J-4"])

            # Clearing filter restores all 4 rows without modifying underlying log
            restored = desk.message_log(work_order="")
            self.assertEqual(len(restored), 4)
            self.assertEqual(len(desk.connector.log), 4)

            # Empty filter match returns []
            self.assertEqual(desk.message_log(work_order="WO-NONE"), [])

    def test_http_get_api_log_and_state_work_order_filter(self):
        with tempfile.TemporaryDirectory() as temp:
            old_desk = server.DESK
            server.DESK = server.Desk(log_path=str(Path(temp) / "log.jsonl"))
            server.DESK.connector.process(_issue_msg("J-1", "WO-2401"))
            server.DESK.connector.process(_issue_msg("J-2", "WO-8888"))
            try:
                def get_json(path):
                    out = io.BytesIO()
                    handler = server.Handler.__new__(server.Handler)
                    handler.path = path
                    handler.wfile = out
                    handler.send_response = lambda code: None
                    handler.send_header = lambda k, v: None
                    handler.end_headers = lambda: None
                    handler.do_GET()
                    return json.loads(out.getvalue().decode("utf-8"))

                filtered = get_json("/api/log?work_order=WO-2401")
                self.assertEqual(len(filtered["rows"]), 1)
                self.assertEqual(filtered["rows"][0]["work_order"], "WO-2401")
                cleared = get_json("/api/log")
                self.assertEqual(len(cleared["rows"]), 2)
            finally:
                server.DESK = old_desk

    def test_daily_counts_accuracy_dedup_day_boundary_and_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "log.jsonl"
            desk1 = server.Desk(log_path=str(log_path))
            today = datetime(2026, 11, 30, 10, 0, 0)
            yesterday = datetime(2026, 11, 29, 10, 0, 0)

            # Empty log -> all zero
            empty_counts = desk1.counts(day=today.date())
            self.assertEqual(empty_counts["Posted"], 0)
            self.assertEqual(empty_counts["Business Rejected"], 0)
            self.assertEqual(empty_counts["Dead"], 0)

            # Yesterday's row must be excluded from today's counts
            desk1.connector.clock = lambda: yesterday
            desk1.connector.process(_issue_msg("J-YEST", "WO-2401"))

            desk1.connector.clock = lambda: today
            # 1 Posted + duplicate E-DUP of same message -> counts as 1 Posted
            desk1.connector.process(_issue_msg("J-POST", "WO-2401"))
            desk1.connector.process(_issue_msg("J-POST", "WO-2401"))
            # 1 Business Rejected that later becomes Posted -> counts as 1 Posted (status change updates count)
            desk1.connector.process({
                "kind": "issue", "id": "J-FIX", "work_order": "WO-2401",
                "item": "ST-20", "qty": 10, "uom": "Kg", "batch": "H-441",
                "from_warehouse": "Wrong", "to_warehouse": "Forging WIP",
            })
            desk1.connector.process(_issue_msg("J-FIX", "WO-2401"))
            # 1 Business Rejected remaining rejected
            desk1.connector.process({
                "kind": "issue", "id": "J-REJ", "work_order": "WO-2401",
                "item": "ST20", "qty": 1, "uom": "Kg", "batch": "H-441",
            })
            # 1 Dead row
            desk1.connector._log("J-DEAD", "WO-2401", "issue", "Dead", "E-TIMEOUT", "")

            counts = desk1.counts(day=today.date())
            # Authoritative log calculation for today:
            expected_posted = 2       # J-POST, J-FIX
            expected_rejected = 1     # J-REJ
            expected_dead = 1         # J-DEAD
            self.assertEqual(counts["Posted"] - expected_posted, 0)
            self.assertEqual(counts["Business Rejected"] - expected_rejected, 0)
            self.assertEqual(counts["Dead"] - expected_dead, 0)

            # Restart preserves counts identically
            desk2 = server.Desk(log_path=str(log_path))
            counts2 = desk2.counts(day=today.date())
            self.assertEqual(counts2["Posted"] - expected_posted, 0)
            self.assertEqual(counts2["Business Rejected"] - expected_rejected, 0)
            self.assertEqual(counts2["Dead"] - expected_dead, 0)

    def test_last_successful_jinchen_call_updates_ignores_failures_and_persists(self):
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "log.jsonl"
            desk1 = server.Desk(log_path=str(log_path))
            # Initially empty
            self.assertEqual(desk1.payload()["last_jinchen_call"], "")

            # Local stock processing (Jinchen -> ERPNext) does NOT count as outbound call to Jinchen
            desk1.connector.process(_issue_msg("J-LOCAL", "WO-2401"))
            self.assertEqual(last_successful_jinchen_call(desk1.connector), "")

            # First successful Jinchen call records timezone-aware timestamp
            t1 = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
            desk1.connector.record_jinchen_call(True, timestamp=t1)
            self.assertEqual(last_successful_jinchen_call(desk1.connector), t1.isoformat(timespec="seconds"))

            # Failed calls, timeouts, unsuccessful responses do NOT overwrite timestamp
            t_fail = datetime(2026, 11, 30, 10, 5, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
            desk1.connector.record_jinchen_call(False, timestamp=t_fail)
            desk1.connector._log("WO-2401", "WO-2401", "release", "Technical Failed", "E-TIMEOUT", "")
            desk1.connector._log("WO-2401", "WO-2401", "release", "Business Rejected", "E-CLOSED", "")
            self.assertEqual(last_successful_jinchen_call(desk1.connector), t1.isoformat(timespec="seconds"))

            # Later successful call updates timestamp
            t2 = datetime(2026, 11, 30, 11, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
            desk1.connector.record_jinchen_call(True, timestamp=t2)
            self.assertEqual(last_successful_jinchen_call(desk1.connector), t2.isoformat(timespec="seconds"))

            # Survives restart
            desk2 = server.Desk(log_path=str(log_path))
            self.assertEqual(desk2.payload()["last_jinchen_call"], t2.isoformat(timespec="seconds"))


if __name__ == "__main__":
    unittest.main()
