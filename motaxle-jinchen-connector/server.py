#!/usr/bin/env python3
"""Local shop-floor site for the Jinchen practical POC.

One work order, an in-memory ledger, and the stock rules from the POC.
Nothing is sent to Jinchen or to a live ERPNext site.
"""

import json
import os
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from connector.poc import ConfigError, Connector, LOG_FILE_ERROR_MESSAGE
import connector.inbox as inbox_folders
from connector import counts as counts_view
from connector import exceptions as exception_view
from connector.inbox import STOCK_KINDS, copy_samples, list_inbox, load_config, read_all
from connector.notifications import NotificationStore
from connector.switches import SwitchAuditStore

HOST = "127.0.0.1"
PORT = 8765
LOCK = threading.Lock()

def whole(value):
    if value == int(value):
        return int(value)
    return value


LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "inbox", "log.jsonl")


class Desk:
    def __init__(
        self,
        weight=None,
        log_path=None,
        reload_config=None,
        retry_config=None,
        notifications_config=None,
        sleeper=None,
    ):
        self._fixed_weight = weight
        self._reload_config = (weight is None) if reload_config is None else bool(reload_config)
        self._retry_config = retry_config
        self._notifications_config = notifications_config
        self._sleeper = sleeper
        self._switch_lock = threading.Lock()
        self.weight = weight
        self.log_path = log_path
        self.connector = Connector(
            weight=self.weight,
            log_path=self.log_path,
            retry_config=self._retry_config,
            sleeper=self._sleeper,
        )
        self.attempts = [
            {
                "id": row.attempt_id or row.ref,
                "status": row.status,
                "code": row.code,
                "document": row.document,
                "message": "Read back from the log file.",
            }
            for row in self.connector.log
        ]
        self.switch_audit = self._build_switch_audit_store()
        self.switch_a = self.switch_audit.switch_a
        self.switch_b = self.switch_audit.switch_b
        self.released = any(
            getattr(row, "kind", "") == "release" and getattr(row, "status", "") == "Sent"
            for row in self.connector.log
        )
        self._eval_lock = threading.Lock()
        self._last_notification_eval = 0.0
        self._eval_interval_seconds = 60.0
        self.notifications = self._build_notifications_store()
        self._evaluate_notifications()

    def _build_notifications_store(self):
        if self.log_path:
            base = Path(self.log_path).parent
            return NotificationStore(
                mailbox_path=base / "notifications.jsonl",
                state_path=base / "notifications_state.json",
                config=self._notifications_config,
            )
        return NotificationStore(config=self._notifications_config)

    def _evaluate_notifications(self, min_interval=0.0):
        with self._eval_lock:
            if min_interval > 0 and (time.monotonic() - self._last_notification_eval) < min_interval:
                return
            try:
                self.notifications.evaluate(self.connector.log)
            except (OSError, ValueError, TypeError) as exc:
                msg = f"Notification evaluation failed: {exc}"
                if msg not in self.notifications.warnings:
                    self.notifications.warnings.append(msg)
            else:
                self.notifications.warnings = [
                    w for w in self.notifications.warnings if not w.startswith("Notification evaluation failed: ")
                ]
            finally:
                self._last_notification_eval = time.monotonic()

    def _build_switch_audit_store(self):
        if self.log_path:
            base = Path(self.log_path).parent
            return SwitchAuditStore(
                audit_path=base / "switch_audit.jsonl",
                mailbox_path=base / "notifications.jsonl",
                clock=self.connector.clock,
            )
        return SwitchAuditStore(clock=self.connector.clock)

    def _take_log_error(self, text):
        if getattr(self.connector, "log_file_error", False):
            self.connector.log_file_error = False
            return (text + " " + LOG_FILE_ERROR_MESSAGE).strip() if text else LOG_FILE_ERROR_MESSAGE
        return text

    def reset(self):
        if self.switch_a or self.switch_b:
            return {
                "id": "reset",
                "status": "Refused",
                "code": "",
                "document": "",
                "message": "Reset refused while Switch A or Switch B is on. Turn both switches off with an operator name before resetting.",
            }
        config_error = None
        if self._reload_config:
            try:
                loaded_cfg = load_config()
                self.weight = loaded_cfg["weight"]
                self._retry_config = loaded_cfg.get("retry")
                self._notifications_config = loaded_cfg.get("notifications")
            except (ConfigError, OSError) as exc:
                config_error = str(exc)
        else:
            self.weight = self._fixed_weight

        cleared = True
        if self.log_path and os.path.exists(self.log_path):
            try:
                os.remove(self.log_path)
            except OSError:
                try:
                    with open(self.log_path, "w", encoding="utf-8") as f:
                        pass
                except OSError:
                    cleared = False
        if self.connector.ledger_path and os.path.exists(self.connector.ledger_path):
            try:
                os.remove(self.connector.ledger_path)
            except OSError:
                try:
                    with open(self.connector.ledger_path, "w", encoding="utf-8") as f:
                        pass
                except OSError:
                    pass

        # Move done and result files to a timestamped archive, only when this
        # desk keeps a log file and the log was cleared. A desk without a log
        # file (tests, demo) never touches the inbox folders. The folders are
        # read at call time, so a patched connector.inbox is respected.
        if cleared and self.log_path:
            time_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            archive_dir = inbox_folders.DONE_DIR.parent / "archive" / time_str
            for name, folder in (("done", inbox_folders.DONE_DIR), ("results", inbox_folders.RESULTS_DIR)):
                files = [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() == ".json"] if folder.is_dir() else []
                if not files:
                    continue
                # done/ and results/ hold files with the same names, so each keeps its own folder.
                (archive_dir / name).mkdir(parents=True, exist_ok=True)
                for f in files:
                    try:
                        shutil.move(str(f), str(archive_dir / name / f.name))
                    except OSError:
                        pass

            if self.connector.counter_path and self.connector.counter_path.exists():
                try:
                    self.connector.counter_path.unlink()
                except OSError:
                    pass
            if self.connector.jinchen_status_path and self.connector.jinchen_status_path.exists():
                try:
                    self.connector.jinchen_status_path.unlink()
                except OSError:
                    pass

        path_to_use = self.log_path if cleared else None
        self.connector = Connector(
            weight=self.weight,
            log_path=path_to_use,
            retry_config=self._retry_config,
            sleeper=self._sleeper,
        )
        # Item 12: Dropped self.connector.ledger._n = 0
        if cleared and self.connector.counter_path and self.connector.counter_path.exists():
            try:
                self.connector.counter_path.unlink()
            except OSError:
                pass
        self.attempts = []
        # Append-only switch audit and notification history are preserved across resets.
        self.switch_audit = self._build_switch_audit_store()
        self.switch_a = self.switch_audit.switch_a
        self.switch_b = self.switch_audit.switch_b
        self.released = False
        if cleared and self.log_path:
            base = Path(self.log_path).parent
            for fname in ("notifications.jsonl", "notifications_state.json"):
                target = base / fname
                if target.exists():
                    try:
                        target.unlink()
                    except OSError:
                        pass
        self.notifications = self._build_notifications_store()
        if config_error is not None:
            msg = f"Job reset. config.json was not loaded: {config_error}"
            if not cleared:
                msg += " The message log could not be cleared. A restart will bring the old state back."
        else:
            msg = (
                "Job reset. The message log was cleared."
                if cleared
                else "Job reset. The message log could not be cleared. A restart will bring the old state back."
            )
        self.attempts.append({
            "id": "reset",
            "status": "Posted",
            "code": "",
            "document": "",
            "message": msg,
        })

    def run(self, action_id):
        spec = ACTIONS.get(action_id)
        if spec is None:
            return None
        return self.apply(action_id, spec["message"], spec.get("drop_log", False))

    def read_inbox(self):
        """Read inbox files through the desk's current Switch A setting."""
        try:
            pairs = read_all(self.connector, switch_a=self.switch_a)
        except (ConfigError, OSError) as exc:
            payload = self.payload(None)
            payload["inbox_message"] = str(exc)
            return payload

        last_result = None
        for final_name, result in pairs:
            # Item 15: Only add to attempts if written to log
            if not result.get("logged", True):
                continue
            row = {
                "id": final_name,
                "status": result["status"],
                "code": result["code"],
                "document": result["document"],
                "message": result["message"],
            }
            self.attempts.append(row)
            last_result = row

        self._evaluate_notifications()
        payload = self.payload(last_result)
        inbox_msg = (
            f"Read {len(pairs)} inbox file(s)."
            if pairs
            else "Inbox is empty."
        )
        payload["inbox_message"] = self._take_log_error(inbox_msg)
        return payload

    def apply(self, label, message, drop_log=False):
        kind = (message or {}).get("kind") or ""
        attempt_id = label or (message or {}).get("id") or kind
        if self.switch_a and kind in ("issue", "return", "disposition", "receipt"):
            logged = self.connector.record_queued(attempt_id, message)
            if not logged:
                return {
                    "id": attempt_id,
                    "status": "Queued",
                    "code": "",
                    "document": "",
                    "message": "Switch A is on. Already queued.",
                }
            msg = self._take_log_error("Switch A is on. Logged only. Stock was not posted. Turning Switch A off does not post the queue.")
            row = {
                "id": attempt_id,
                "status": "Queued",
                "code": "",
                "document": "",
                "message": msg,
            }
            self.attempts.append(row)
            self._evaluate_notifications()
            return row
        # Work on a copy. For a catalog button, message is ACTIONS[...]["message"],
        # a module-level dictionary shared by every click and every browser tab.
        message = dict(message)
        if "qty" in message and message["qty"] != "":
            try:
                message["qty"] = float(message["qty"])
            except (TypeError, ValueError):
                message["qty"] = 0
        if "operation" in message and message["operation"] != "":
            try:
                message["operation"] = int(message["operation"])
            except (TypeError, ValueError):
                message["operation"] = 0
        if "completed" in message and message["completed"] != "":
            try:
                message["completed"] = float(message["completed"])
            except (TypeError, ValueError):
                message["completed"] = 0
        result = self.connector.process(message, drop_log=drop_log, attempt_id=attempt_id)
        text = result.message
        if drop_log and not result.code:
            text = text + " The stock entry was saved, then the log write failed."
        text = self._take_log_error(text)
        row = {
            "id": attempt_id,
            "status": result.status,
            "code": result.code,
            "document": result.document,
            "message": text,
        }
        self.attempts.append(row)
        self._evaluate_notifications()
        return row

    def set_switch(self, name, on, actor=None, reason=""):
        if name not in ("A", "B"):
            return False
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("Authenticated actor is required to toggle a switch.")
        with self._switch_lock:
            prev_state = self.switch_a if name == "A" else self.switch_b
            new_state = bool(on)
            if prev_state == new_state:
                return False
            self.switch_audit.record_toggle(
                name,
                prev_state,
                new_state,
                actor=actor,
                reason=reason,
            )
            if name == "A":
                self.switch_a = new_state
            else:
                self.switch_b = new_state
            return True

    def release(self):
        # US-082: a cancelled order stays cancelled, whoever presses Release.
        if self.connector.order_state.get("WO-2401") == "cancelled":
            row = {
                "id": "release",
                "status": "Business Rejected",
                "code": "E-CLOSED",
                "document": "",
                "message": "WO-2401 is cancelled. The release was not sent.",
            }
        elif self.switch_b:
            row = {
                "id": "release",
                "status": "Stopped",
                "code": "",
                "document": "",
                "message": "Switch B is on. WO-2401 was not released.",
            }
        else:
            self.released = True
            row = {
                "id": "release",
                "status": "Sent",
                "code": "",
                "document": "",
                "message": "WO-2401 release was recorded on this desk. Jinchen was not called.",
            }
        # The log keeps one of the seven statuses (US-025). Switch B refuses
        # the release, so its "Stopped" is logged as Business Rejected.
        log_status = "Business Rejected" if row["status"] == "Stopped" else row["status"]
        self.connector.record_attempt(
            "WO-2401",
            "WO-2401",
            "release",
            log_status,
            row["code"],
            row["document"],
            drop_log=False,
            quantities=None,
            attempt_id="release",
        )
        row["message"] = self._take_log_error(row["message"])
        self.attempts.append(row)
        self._evaluate_notifications()
        return row

    def replay(self, row, role):
        """Replay one log row for Support (US-029). A planner is refused."""
        if not exception_view._allowed(role):
            answer = exception_view.replay(self.connector, row, role)
            return {"id": "replay", "status": "Refused", "code": "", "document": "", "message": answer["message"]}
        target_row, _ = exception_view._row(self.connector, row)
        if self.switch_a and target_row is not None and target_row.kind in STOCK_KINDS:
            return {
                "id": "replay",
                "status": "Refused",
                "code": "",
                "document": "",
                "message": "Switch A is on. Stock replay is blocked until Switch A is turned off.",
            }
        answer = exception_view.replay(self.connector, row, role)
        if not answer["ok"]:
            return {"id": "replay", "status": "Refused", "code": "", "document": "", "message": answer["message"]}
        result = {
            "id": "replay of row %s" % answer["row"],
            "status": answer["status"],
            "code": answer["code"],
            "document": answer["document"],
            "message": self._take_log_error(answer["message"]),
        }
        self.attempts.append(result)
        self._evaluate_notifications()
        return result

    def counts(self, day=None):
        """Return daily counts and last successful Jinchen call for Support."""
        data = counts_view.daily_counts(self.connector, day=day)
        data["last_jinchen_call"] = counts_view.last_successful_jinchen_call(self.connector)
        return data

    def message_log(self, work_order=None):
        """Return persisted message log rows, optionally filtered by exact work_order."""
        return counts_view.message_log_rows(self.connector, work_order=work_order)

    def payload(self, result=None, work_order=None):
        self.switch_audit.flush_pending_notifications()
        self._evaluate_notifications(min_interval=self._eval_interval_seconds)
        connector = self.connector
        kg = connector.kg()
        pieces = connector.pieces()
        entries = []
        issued = 0
        returned = 0
        for entry in connector.ledger.entries:
            if entry.kind == "issue":
                issued += entry.qty
            if entry.kind == "return":
                returned += entry.qty
            entries.append({
                "name": entry.name,
                "kind": entry.kind,
                "ref": entry.ref,
                "item": entry.item,
                "qty": whole(entry.qty),
                "uom": entry.uom,
                "batch": entry.batch,
                "source": entry.source or "",
                "target": entry.target or "",
            })
        done_ops = set()
        for work_order, operation, _numbers in connector.confirmations:
            if work_order == "WO-2401":
                done_ops.add(operation)
        operations = [
            {"op": 10, "name": "Cutting", "where": "On this floor", "state": "Confirmed" if 10 in done_ops else "Waiting"},
            {"op": 20, "name": "Forging", "where": "On this floor", "state": "Confirmed" if 20 in done_ops else "Waiting"},
            {"op": 30, "name": "Heat treatment", "where": "Vendor", "state": "Not issued from this desk"},
        ]
        posted_refs = {entry["ref"] for entry in entries}
        waiting = [
            ("issue", "J-100" not in posted_refs),
            ("return", "R-1" not in posted_refs),
            ("confirm-10", 10 not in done_ops),
            ("confirm-20", 20 not in done_ops),
            ("reject", "D-REJ" not in posted_refs),
            ("rework", "D-RW" not in posted_refs),
            ("scrap", "D-SC" not in posted_refs),
            ("c1", "C-1" not in posted_refs),
            ("c2", "C-2" not in posted_refs),
        ]
        suggested = ""
        for action_id, still in waiting:
            if still:
                suggested = action_id
                break
        bins = {
            "raw": whole(kg["raw"]),
            "wip": whole(kg["wip"]),
            "hold": whole(pieces["hold"]),
            "finished": whole(pieces["finished"]),
            "rejection": whole(pieces["rejection"]),
            "rework": whole(pieces["rework"]),
            "scrap": whole(pieces["scrap"]),
        }
        accounted = bins["hold"] + bins["rejection"] + bins["rework"] + bins["scrap"]
        return {
            "bins": bins,
            "entries": entries,
            "capa": connector.ledger.capa,
            "attempts": self.attempts,
            "catalog": CATALOG,
            "suggested": suggested,
            "issued": whole(issued),
            "returned": whole(returned),
            "accounted": accounted,
            "operations": operations,
            "switch_a": self.switch_a,
            "switch_b": self.switch_b,
            "switch_last_changed": dict(self.switch_audit.last_changed),
            "switch_audit": list(self.switch_audit.events[-100:]),
            "switch_audit_count": len(self.switch_audit.events),
            "switch_notifications": list(self.switch_audit.notifications[-100:]),
            "switch_notifications_warning": "; ".join(self.switch_audit.warnings),
            "released": self.released,
            "order_state": self.connector.order_state.get("WO-2401", "open"),
            "result": result,
            "inbox_files": [item.name for item in list_inbox()],
            "exceptions": exception_view.exception_list(connector),
            "health": exception_view.safe_health(connector),
            "counts": self.counts(),
            "last_jinchen_call": counts_view.last_successful_jinchen_call(connector),
            "message_log": self.message_log(work_order=work_order),
            "message_log_filter": work_order.strip() if isinstance(work_order, str) else "",
            "notifications": list(self.notifications.notices[-100:]),
            "notifications_count": len(self.notifications.notices),
            "notifications_warning": "; ".join(self.notifications.warnings),
        }


DESK = Desk()


def msg_issue(ref, item, batch):
    return {
        "kind": "issue", "id": ref, "work_order": "WO-2401",
        "item": item, "qty": 120 if ref == "J-100" else 1, "uom": "Kg", "batch": batch,
        "from_warehouse": "Raw Material Store", "to_warehouse": "Forging WIP",
    }


ACTIONS = {
    "issue": {"drop_log": True, "message": msg_issue("J-100", "ST-20", "H-441")},
    "issue-again": {"message": msg_issue("J-100", "ST-20", "H-441")},
    "bad-item": {"message": msg_issue("J-BAD", "ST20", "H-441")},
    "bad-heat": {"message": msg_issue("J-HEAT", "ST-20", "H441")},
    "over-issue": {"message": {
        "kind": "issue", "id": "J-BIG", "work_order": "WO-2401",
        "item": "ST-20", "qty": 999, "uom": "Kg", "batch": "H-441",
        "from_warehouse": "Raw Material Store", "to_warehouse": "Forging WIP",
    }},
    "bad-uom": {"message": {
        "kind": "issue", "id": "J-UOM", "work_order": "WO-2401",
        "item": "ST-20", "qty": 1, "uom": "Nos", "batch": "H-441",
        "from_warehouse": "Raw Material Store", "to_warehouse": "Forging WIP",
    }},
    "bad-wh": {"message": {
        "kind": "issue", "id": "J-WH", "work_order": "WO-2401",
        "item": "ST-20", "qty": 1, "uom": "Kg", "batch": "H-441",
        "from_warehouse": "Finished Goods Store", "to_warehouse": "Forging WIP",
    }},
    "scrap-return": {"message": {
        "kind": "return", "id": "R-SCRAP", "work_order": "WO-2401", "against": "J-100",
        "item": "ST-20", "qty": 1, "uom": "Kg", "batch": "H-441", "as_scrap": True,
    }},
    "return": {"message": {
        "kind": "return", "id": "R-1", "work_order": "WO-2401", "against": "J-100",
        "item": "ST-20", "qty": 4, "uom": "Kg", "batch": "H-441",
    }},
    "return-again": {"message": {
        "kind": "return", "id": "R-1", "work_order": "WO-2401", "against": "J-100",
        "item": "ST-20", "qty": 4, "uom": "Kg", "batch": "H-441",
    }},
    "confirm-10": {"message": {
        "kind": "confirm", "id": "CF-10", "work_order": "WO-2401",
        "operation": 10, "completed": 100, "rejected": 0, "rework": 0, "scrap": 0,
    }},
    "confirm-20": {"message": {
        "kind": "confirm", "id": "CF-20", "work_order": "WO-2401",
        "operation": 20, "completed": 100, "rejected": 0, "rework": 0, "scrap": 0,
    }},
    "confirm-30": {"message": {
        "kind": "confirm", "id": "CF-30", "work_order": "WO-2401",
        "operation": 30, "completed": 100, "rejected": 0, "rework": 0, "scrap": 0,
    }},
    "confirm-40": {"message": {
        "kind": "confirm", "id": "CF-40", "work_order": "WO-2401",
        "operation": 40, "completed": 10, "rejected": 0, "rework": 0, "scrap": 0,
    }},
    "over-confirm": {"message": {
        "kind": "confirm", "id": "CF-BIG", "work_order": "WO-2401",
        "operation": 10, "completed": 150, "rejected": 0, "rework": 0, "scrap": 0,
    }},
    "reject": {"message": {
        "kind": "disposition", "id": "D-REJ", "work_order": "WO-2401",
        "item": "CR-100", "qty": 2, "decision": "rejection", "reason": "forge-crack",
    }},
    "rework": {"message": {
        "kind": "disposition", "id": "D-RW", "work_order": "WO-2401",
        "item": "CR-100", "qty": 1, "decision": "rework", "reason": "rework-bend",
    }},
    "scrap": {"message": {
        "kind": "disposition", "id": "D-SC", "work_order": "WO-2401",
        "item": "CR-100", "qty": 1, "decision": "scrap", "reason": "scale",
    }},
    "c1": {"message": {
        "kind": "receipt", "id": "C-1", "work_order": "WO-2401",
        "item": "CR-100", "qty": 40, "uom": "Nos", "batch": "B-1",
    }},
    "c2": {"message": {
        "kind": "receipt", "id": "C-2", "work_order": "WO-2401",
        "item": "CR-100", "qty": 56, "uom": "Nos", "batch": "B-2",
    }},
    "c1-again": {"message": {
        "kind": "receipt", "id": "C-1", "work_order": "WO-2401",
        "item": "CR-100", "qty": 40, "uom": "Nos", "batch": "B-1",
    }},
    "c-bad": {"message": {
        "kind": "receipt", "id": "C-BAD", "work_order": "WO-2401",
        "item": "CR-100", "qty": 2, "uom": "Nos", "batch": "B-X",
        "to_warehouse": "Finished Goods Store",
    }},
    "no-batch": {"message": {
        "kind": "receipt", "id": "C-NONE", "work_order": "WO-2401",
        "item": "CR-100", "qty": 1, "uom": "Nos", "batch": "",
    }},
    "hold": {"message": {"kind": "hold", "id": "H-1", "work_order": "WO-2401"}},
    "resume": {"message": {"kind": "resume", "id": "RS-1", "work_order": "WO-2401"}},
    "cancel": {"message": {"kind": "cancel", "id": "X-1", "work_order": "WO-2401"}},
}

CATALOG = [
    {"id": "issue", "screen": "material", "group": "Issue to the floor", "title": "Issue J-100", "lines": [["Item", "ST-20"], ["Qty", "120 kg"], ["Heat", "H-441"], ["From", "Raw Material Store"], ["To", "Forging WIP"]]},
    {"id": "issue-again", "screen": "material", "group": "Checks", "title": "Send J-100 again", "lines": [["Same id", "J-100"], ["Expect", "No second 120 kg"]]},
    {"id": "bad-item", "screen": "material", "group": "Checks", "title": "Wrong item code", "lines": [["Typed", "ST20"], ["Real code", "ST-20"]]},
    {"id": "bad-heat", "screen": "material", "group": "Checks", "title": "Wrong heat", "lines": [["Typed", "H441"], ["Real heat", "H-441"]]},
    {"id": "over-issue", "screen": "material", "group": "Checks", "title": "Issue 999 kg", "lines": [["Qty", "999 kg"], ["Expect", "Not enough free stock"]]},
    {"id": "bad-uom", "screen": "material", "group": "Checks", "title": "Issue in pieces", "lines": [["Unit", "Nos"], ["Expect", "Kilograms only"]]},
    {"id": "bad-wh", "screen": "material", "group": "Checks", "title": "Issue from finished goods", "lines": [["From", "Finished Goods Store"], ["Expect", "Wrong warehouse"]]},
    {"id": "scrap-return", "screen": "material", "group": "Checks", "title": "Return it as scrap", "lines": [["Flag", "Scrap"], ["Expect", "Not a return"]]},
    {"id": "return", "screen": "material", "group": "Unused steel", "title": "Return R-1", "lines": [["Against", "J-100"], ["Qty", "4 kg"], ["Heat", "H-441"]]},
    {"id": "return-again", "screen": "material", "group": "Checks", "title": "Send R-1 again", "lines": [["Same id", "R-1"], ["Expect", "Not 8 kg"]]},
    {"id": "confirm-10", "screen": "operations", "group": "This floor", "title": "Confirm cutting", "lines": [["Operation", "10"], ["Completed", "100"], ["Effect on finished goods", "None"]]},
    {"id": "confirm-20", "screen": "operations", "group": "This floor", "title": "Confirm forging", "lines": [["Operation", "20"], ["Completed", "100"], ["Effect on finished goods", "None"]]},
    {"id": "confirm-30", "screen": "operations", "group": "Outside this desk", "title": "Confirm heat treatment", "lines": [["Operation", "30"], ["Where", "Vendor"], ["Expect", "Ignored"]]},
    {"id": "confirm-40", "screen": "operations", "group": "Outside this desk", "title": "Confirm an unknown operation", "lines": [["Operation", "40"], ["Expect", "Not on the route"]]},
    {"id": "over-confirm", "screen": "operations", "group": "Outside this desk", "title": "Confirm 150 pieces", "lines": [["Completed", "150"], ["Order", "100"], ["Expect", "Too many"]]},
    {"id": "reject", "screen": "quality", "group": "Split the 100 pieces", "title": "Reject 2", "lines": [["Reason", "Forge crack"], ["Warehouse", "Rejection"], ["CAPA", "Not opened"]]},
    {"id": "rework", "screen": "quality", "group": "Split the 100 pieces", "title": "Rework 1", "lines": [["Reason", "Bend"], ["Warehouse", "Rework"]]},
    {"id": "scrap", "screen": "quality", "group": "Split the 100 pieces", "title": "Scrap 1", "lines": [["Reason", "Scale"], ["Unit", "1 piece, not kg"]]},
    {"id": "c1", "screen": "quality", "group": "Good pieces", "title": "Receive batch B-1", "lines": [["Message", "C-1"], ["Qty", "40"], ["To", "Final QC Hold"]]},
    {"id": "c2", "screen": "quality", "group": "Good pieces", "title": "Receive batch B-2", "lines": [["Message", "C-2"], ["Qty", "56"], ["Hold after this", "96"]]},
    {"id": "c1-again", "screen": "quality", "group": "Checks", "title": "Send C-1 again", "lines": [["Same id", "C-1"], ["Expect", "Hold stays 96"]]},
    {"id": "c-bad", "screen": "quality", "group": "Checks", "title": "Put rejects in finished goods", "lines": [["Qty", "2"], ["To", "Finished Goods Store"], ["Expect", "Blocked"]]},
    {"id": "no-batch", "screen": "quality", "group": "Checks", "title": "Receive with no batch", "lines": [["Batch", "Blank"], ["Expect", "Batch required"]]},
    {"id": "hold", "screen": "order", "group": "Hold and cancel", "title": "Hold WO-2401", "lines": [["Message", "H-1"], ["Expect", "Stock messages return E-CLOSED"]]},
    {"id": "resume", "screen": "order", "group": "Hold and cancel", "title": "Resume WO-2401", "lines": [["Message", "RS-1"], ["Expect", "Open again"]]},
    {"id": "cancel", "screen": "order", "group": "Hold and cancel", "title": "Cancel WO-2401", "lines": [["Message", "X-1"], ["Expect", "Refused while steel is out"]]},
]

SCREENS = {
    "today": "Today",
    "order": "Work order",
    "material": "Material",
    "operations": "Operations",
    "quality": "Quality",
    "trace": "Trace",
    "log": "Message log",
    "inbox": "Inbox",
}


PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Motaxle floor</title>
<style>
  :root { --navy:#132f3e; --ink:#1c2630; --muted:#5e6c78; --line:#d7e1e8; --paper:#eef3f6; --ok:#0c6a42; --wait:#8a5a10; --stop:#8d3b12; }
  * { box-sizing: border-box; }
  body { margin:0; font-family: Helvetica, Arial, sans-serif; color: var(--ink); background: var(--paper); }
  .app { display:grid; grid-template-columns: 210px 1fr; min-height: 100vh; }
  aside { background: var(--navy); color:#fff; padding: 20px 14px; }
  .brand { font-size: 18px; font-weight: 700; }
  .brand span { display:block; margin-top: 4px; color:#b7c8d2; font-size: 12px; font-weight: 400; line-height: 1.4; }
  nav { margin-top: 22px; }
  nav button { display:block; width:100%; text-align:left; background:transparent; color:#d5e3eb; border:0; border-radius:8px; padding:9px 10px; margin-bottom:2px; font-size:15px; cursor:pointer; }
  nav button.on { background:#21485c; color:#fff; }
  main { padding: 18px 22px 36px; }
  .top { display:flex; justify-content:space-between; gap:12px; align-items:flex-start; }
  h1 { margin:0; font-size:26px; }
  .job { margin:4px 0 0; color: var(--muted); font-size:14px; }
  button.go, button.send { background: var(--navy); color:#fff; border:0; border-radius:8px; padding:8px 12px; cursor:pointer; font-size:14px; }
  button.ghost { background:#fff; color: var(--navy); border:1px solid var(--navy); border-radius:8px; padding:8px 12px; cursor:pointer; }
  .strip { display:grid; grid-template-columns: repeat(7, 1fr); gap:8px; margin:14px 0; }
  .bin { background:#fff; border:1px solid var(--line); border-radius:10px; padding:8px 10px; }
  .bin span { display:block; color: var(--muted); font-size:11px; }
  .bin b { display:block; margin-top:2px; font-size:22px; font-variant-numeric: tabular-nums; }
  .bin em { font-style:normal; color: var(--muted); font-size:11px; }
  .flash { background:#fff; border:1px solid var(--line); border-left:5px solid var(--navy); border-radius:8px; padding:10px 12px; margin-bottom:12px; }
  .flash.stop { border-left-color: var(--stop); }
  .flash.ok { border-left-color: var(--ok); }
  .grid2 { display:grid; grid-template-columns: 1.2fr .8fr; gap:12px; }
  .card, .panel { background:#fff; border:1px solid var(--line); border-radius:12px; padding:14px 16px; }
  .card h2, .panel h2 { margin:0 0 8px; font-size:16px; }
  .route { display:grid; grid-template-columns: repeat(5, 1fr); gap:8px; margin-top:8px; }
  .step { border:1px solid var(--line); border-radius:10px; padding:10px; background:#f8fbfc; }
  .step b { display:block; }
  .step span { color: var(--muted); font-size:12px; }
  .pill { display:inline-block; margin-top:6px; font-size:12px; font-weight:700; padding:2px 7px; border-radius:999px; background:#eef2f5; }
  .pill.ok { background:#e5f6ee; color: var(--ok); }
  .pill.wait { background:#fff4e2; color: var(--wait); }
  table { width:100%; border-collapse:collapse; font-size:14px; }
  th, td { text-align:left; padding:7px 6px; border-bottom:1px solid var(--line); vertical-align:top; }
  th { color: var(--muted); font-size:12px; font-weight:600; }
  .msg { border:1px solid var(--line); border-radius:10px; padding:12px; margin-top:10px; background:#fff; }
  .msg.next { border-color:#1d6b62; box-shadow: 0 0 0 2px rgba(29,107,98,.15); }
  .msg h3 { margin:0 0 6px; font-size:16px; }
  .msg .row { display:flex; justify-content:space-between; gap:12px; font-size:14px; padding:3px 0; }
  .msg .row span { color: var(--muted); }
  .msg .foot { display:flex; justify-content:space-between; align-items:center; margin-top:8px; }
  .group { margin:16px 0 0; color: var(--muted); font-size:12px; letter-spacing:.04em; text-transform:uppercase; }
  .badge { font-size:12px; font-weight:700; }
  .badge.ok { color: var(--ok); }
  .badge.stop { color: var(--stop); }
  .lookup { display:flex; gap:8px; }
  .lookup input { flex:1; border:1px solid var(--line); border-radius:8px; padding:10px 12px; font-size:16px; }
  .answer { margin-top:12px; padding:12px; border-radius:10px; background:#f6fafb; }
  .muted { color: var(--muted); font-size:13px; }
  .hidden { display:none; }
  .bar { display:flex; height:12px; background:#e6eef2; border-radius:99px; overflow:hidden; margin-top:10px; }
  .bar i { display:block; height:12px; }
  .bar .hold { background:#1d6b62; }
  .bar .rej { background:#8d3b12; }
  .bar .rw { background:#c4841d; }
  .bar .sc { background:#7d8b96; }
  .fields { display:grid; grid-template-columns: repeat(3, 1fr); gap:10px; margin:10px 0; }
  .fields label { display:flex; flex-direction:column; gap:4px; font-size:12px; color: var(--muted); }
  .fields input, .fields select { border:1px solid var(--line); border-radius:8px; padding:8px; font-size:14px; color: var(--ink); }
  .badge.wait, .flash.wait { color: var(--wait); }
  .flash.wait { border-left-color: var(--wait); }
  #log-filter { width:100%; border:1px solid var(--line); border-radius:8px; padding:10px 12px; font-size:15px; }
  ul.plain { margin:8px 0 0; padding-left:18px; }
  ul.plain li { margin:4px 0; }
  @media (max-width: 980px) {
    .app { grid-template-columns: 1fr; }
    .strip, .route, .grid2 { grid-template-columns: 1fr 1fr; }
    nav { display:flex; flex-wrap:wrap; gap:4px; }
    nav button { width:auto; }
  }
</style>
</head>
<body>
<div class="app">
  <aside>
    <div class="brand">Motaxle floor<span>Local stand-in for one job. Not the Jinchen product.</span></div>
    <nav id="nav"></nav>
  </aside>
  <main>
    <div class="top">
      <div>
        <h1 id="heading">Today</h1>
        <p class="job">Motaxle Demo Company | WO-2401 | Cylinder rod CR-100 | Heat H-441</p>
      </div>
      <button class="ghost" id="reset" type="button">Reset job</button>
    </div>
    <div class="strip" id="strip"></div>
    <div id="flash"></div>
    <section id="composer" class="panel hidden">
      <h2>Send your own message</h2>
      <p class="muted">Type a different id, quantity, heat, or warehouse. The same checks run. An id still posts only once.</p>
      <form id="own">
        <div class="fields">
          <label>Kind
            <select id="m-kind">
              <option value="issue">Issue</option>
              <option value="return">Return</option>
              <option value="confirm">Confirm operation</option>
              <option value="disposition">Disposition</option>
              <option value="receipt">Receipt</option>
            </select>
          </label>
          <label>Id <input id="m-id" value="J-200"></label>
          <label data-for="issue return receipt disposition">Item <input id="m-item" value="ST-20"></label>
          <label data-for="issue return receipt disposition">Qty <input id="m-qty" value="10"></label>
          <label data-for="issue return receipt">Unit <input id="m-uom" value="Kg"></label>
          <label data-for="issue return receipt">Heat or batch <input id="m-batch" value="H-441"></label>
          <label data-for="issue">From <input id="m-from" value="Raw Material Store"></label>
          <label data-for="issue">To <input id="m-to" value="Forging WIP"></label>
          <label data-for="return">Against <input id="m-against" value="J-100"></label>
          <label data-for="return">Mark as scrap <input id="m-scrap" type="checkbox"></label>
          <label data-for="confirm">Operation <input id="m-op" value="10"></label>
          <label data-for="confirm">Completed pieces <input id="m-done" value="100"></label>
          <label data-for="disposition">Decision
            <select id="m-decision">
              <option value="rejection">rejection</option>
              <option value="rework">rework</option>
              <option value="scrap">scrap</option>
            </select>
          </label>
          <label data-for="disposition">Reason
            <select id="m-reason">
              <option value="forge-crack">forge-crack</option>
              <option value="rework-bend">rework-bend</option>
              <option value="scale">scale</option>
              <option value="wrong">wrong</option>
            </select>
          </label>
          <label data-for="receipt">Destination
            <select id="m-dest">
              <option value="">Final QC Hold</option>
              <option value="Finished Goods Store">Finished Goods Store</option>
            </select>
          </label>
        </div>
        <button class="go" type="submit">Send message</button>
      </form>
    </section>
    <section id="view-today"></section>
    <section id="view-order" class="hidden"></section>
    <section id="view-material" class="hidden"></section>
    <section id="view-operations" class="hidden"></section>
    <section id="view-quality" class="hidden"></section>
    <section id="view-trace" class="hidden"></section>
    <section id="logtools" class="panel hidden">
      <h2>Find in the log</h2>
      <p>
        <label>Work order <input id="log-wo-filter" placeholder="WO-2401" style="width:140px"></label>
        <button class="ghost" type="button" id="log-wo-clear">Clear</button>
        <label style="margin-left:8px">Text <input id="log-filter" placeholder="E-DUP, H-441, STE-0001"></label>
      </p>
    </section>
    <section id="view-counts" class="hidden"></section>
    <section id="view-log" class="hidden"></section>
    <section id="view-exceptions" class="hidden"></section>
    <section id="view-inbox" class="hidden"></section>
  </main>
</div>
<script>
const screens = ["today","order","material","operations","quality","trace","counts","log","exceptions","inbox"];
const titles = {today:"Today", order:"Work order", material:"Material", operations:"Operations", quality:"Quality", trace:"Trace", counts:"Counts", log:"Message log", exceptions:"Exceptions", inbox:"Inbox"};
const bins = [["raw","Raw store","kg"],["wip","Forging WIP","kg"],["hold","QC hold","pcs"],["finished","Finished","pcs"],["rejection","Rejection","pcs"],["rework","Rework","pcs"],["scrap","Scrap","pcs"]];
let state = null;
let view = "today";
let lastLookup = null;
let switchActorDraft = "";
let switchReasonDraft = "";

document.getElementById("nav").innerHTML = screens.map(function (name) {
  return '<button type="button" data-tab="' + name + '">' + titles[name] + "</button>";
}).join("");

function latest(id) {
  let found = null;
  state.attempts.forEach(function (row) { if (row.id === id) found = row; });
  return found;
}

function toneOf(row) {
  if (row.code) return "stop";
  if (row.status === "Posted" || row.status === "Sent") return "ok";
  return "wait";
}

function badge(row) {
  if (!row) return "";
  const label = (row.code || row.status) + (row.document ? " " + row.document : "");
  return '<span class="badge ' + toneOf(row) + '">' + label + "</span>";
}

function cards(screen) {
  let group = "";
  return state.catalog.filter(function (item) { return item.screen === screen; }).map(function (item) {
    let head = "";
    if (item.group !== group) {
      group = item.group;
      head = '<div class="group">' + group + "</div>";
    }
    const cls = item.id === state.suggested ? "msg next" : "msg";
    const lines = item.lines.map(function (line) {
      return '<div class="row"><span>' + line[0] + "</span><b>" + line[1] + "</b></div>";
    }).join("");
    return head + '<article class="' + cls + '"><h3>' + item.title + '</h3>' + lines +
      '<div class="foot">' + (badge(latest(item.id)) || '<span class="muted">Not sent</span>') +
      '<button class="send" type="button" data-act="' + item.id + '">Send</button></div></article>';
  }).join("");
}

function paint() {
  document.getElementById("strip").innerHTML = bins.map(function (spec) {
    return '<div class="bin"><span>' + spec[1] + '</span><b>' + state.bins[spec[0]] + '</b><em>' + spec[2] + "</em></div>";
  }).join("");
  const flash = document.getElementById("flash");
  if (state.result) {
    const tone = toneOf(state.result);
    flash.innerHTML = '<div class="flash ' + tone + '">' + state.result.message + "</div>";
  } else {
    flash.innerHTML = "";
  }
  const next = state.catalog.filter(function (item) { return item.id === state.suggested; })[0];
  const route = state.operations.map(function (op) {
    const tone = op.state === "Confirmed" ? "ok" : "wait";
    return '<div class="step"><span>' + op.op + '</span><b>' + op.name + '</b><div class="pill ' + tone + '">' + op.state + "</div></div>";
  }).join("") + '<div class="step"><span>QC</span><b>Final hold</b><div class="pill ' + (state.bins.hold ? "ok" : "wait") + '">' + state.bins.hold + " pieces</div></div>";
  document.getElementById("view-today").innerHTML =
    '<div class="grid2"><section class="card"><h2>WO-2401 is the only job on this desk</h2>' +
    '<p>100 cylinder rods. Each rod needs 1.20 kg of ST-20. The heat on the bar is H-441. Opening stock is 500 kg, already received in ERPNext.</p>' +
    '<div class="route">' + route + "</div></section>" +
    '<section class="card"><h2>On the ledger</h2><table>' +
    "<tr><td>Steel issued</td><td>" + state.issued + " kg</td></tr>" +
    "<tr><td>Steel returned</td><td>" + state.returned + " kg</td></tr>" +
    "<tr><td>Pieces accounted</td><td>" + state.accounted + " of 100</td></tr>" +
    "<tr><td>Finished goods</td><td>" + state.bins.finished + "</td></tr>" +
    "<tr><td>CAPA</td><td>" + state.capa + "</td></tr>" +
    "<tr><td>Connector documents</td><td>" + state.entries.length + "</td></tr></table>" +
    '<div class="bar"><i class="hold" style="width:' + state.bins.hold + '%"></i><i class="rej" style="width:' + state.bins.rejection + '%"></i><i class="rw" style="width:' + state.bins.rework + '%"></i><i class="sc" style="width:' + state.bins.scrap + '%"></i></div>' +
    '<p class="muted">The bar is the 100 pieces: hold, rejection, rework, scrap.</p>' +
    (next ? '<p><button class="go" type="button" data-tab="' + next.screen + '">Next: ' + next.title + "</button></p>" : '<p class="muted">The walk for this job is done. Open Trace and look up B-1.</p>') +
    "</section></div>" +
    '<section class="panel" style="margin-top:12px"><h2>Switches</h2>' +
    '<p class="muted">Switch A stops stock posts and still writes the log. Turning it off does not post the queue. Switch B stops the release. Neither one calls Jinchen.</p>' +
    '<p><label>Operator <input id="switch-actor" placeholder="Enter your name" style="width:140px"></label> ' +
    '<label>Reason <input id="switch-reason" placeholder="Optional reason" style="width:200px"></label></p>' +
    '<p><button class="ghost" type="button" data-switch="A">Switch A is ' + (state.switch_a ? "on" : "off") + '</button> ' +
    '<button class="ghost" type="button" data-switch="B">Switch B is ' + (state.switch_b ? "on" : "off") + '</button> ' +
    '<button class="send" type="button" data-release="1">Release WO-2401</button></p>' +
    '<p class="muted">Switch A last: ' + (state.switch_last_changed && state.switch_last_changed.A ? esc(state.switch_last_changed.A.actor + " @ " + state.switch_last_changed.A.timestamp) : "never") +
    ' | Switch B last: ' + (state.switch_last_changed && state.switch_last_changed.B ? esc(state.switch_last_changed.B.actor + " @ " + state.switch_last_changed.B.timestamp) : "never") + '</p>' +
    (state.switch_notifications_warning ? '<p class="muted">' + esc(state.switch_notifications_warning) + '</p>' : '') +
    ((state.switch_audit || []).length
      ? '<table><tr><th>Switch</th><th>From</th><th>To</th><th>Actor</th><th>Time</th><th>Reason</th></tr>' +
        state.switch_audit.slice(-10).map(function (ev) {
          return '<tr><td>' + esc(ev.switch) + '</td><td>' + (ev.previous_state ? 'on' : 'off') + '</td><td>' + (ev.new_state ? 'on' : 'off') +
            '</td><td>' + esc(ev.actor) + '</td><td>' + esc(ev.timestamp) + '</td><td>' + esc(ev.reason || '-') + '</td></tr>';
        }).join('') + '</table>'
      : '') +
    '<p class="muted">' + (state.released ? "Release is recorded on this desk." : "Not released.") + "</p></section>" +
    '<section class="panel" style="margin-top:12px"><h2>Not on this desk</h2><ul class="plain">' +
    "<li>No call to Jinchen. The API document is not agreed, so these buttons are the local stand-in.</li>" +
    "<li>No purchase, invoice, dispatch, packing, or tool life.</li>" +
    "<li>No CAPA. Quality release of the hold stays a click inside ERPNext.</li></ul></section>";
  const switchActorInput = document.getElementById("switch-actor");
  const switchReasonInput = document.getElementById("switch-reason");
  if (switchActorInput) {
    switchActorInput.value = switchActorDraft;
    switchActorInput.oninput = function (event) { switchActorDraft = event.target.value; };
  }
  if (switchReasonInput) {
    switchReasonInput.value = switchReasonDraft;
    switchReasonInput.oninput = function (event) { switchReasonDraft = event.target.value; };
  }

  document.getElementById("view-order").innerHTML =
    '<section class="panel"><h2>WO-2401</h2><table>' +
    "<tr><th>Field</th><th>Value</th></tr>" +
    "<tr><td>Company</td><td>Motaxle Demo Company</td></tr>" +
    "<tr><td>Item</td><td>CR-100 Cylinder rod</td></tr>" +
    "<tr><td>Order qty</td><td>100 pieces</td></tr>" +
    "<tr><td>BOM</td><td>ST-20, 1.20 kg each, 120 kg for the order</td></tr>" +
    "<tr><td>Heat</td><td>H-441, batch tracked</td></tr>" +
    "<tr><td>Issued</td><td>" + state.issued + " kg</td></tr>" +
    "<tr><td>Returned</td><td>" + state.returned + " kg</td></tr>" +
    "<tr><td>Still in forging WIP</td><td>" + state.bins.wip + " kg</td></tr>" +
    "<tr><td>State</td><td>" + state.order_state + "</td></tr></table></section>" +
    '<section class="panel" style="margin-top:12px"><h2>Route</h2><table><tr><th>Op</th><th>Name</th><th>Where</th><th>Status</th></tr>' +
    state.operations.map(function (op) {
      return "<tr><td>" + op.op + "</td><td>" + op.name + "</td><td>" + op.where + "</td><td>" + op.state + "</td></tr>";
    }).join("") + '</table><p class="muted">Confirming an operation does not receive the rod into stock.</p></section>' +
    '<section class="panel" style="margin-top:12px"><h2>Hold and cancel</h2><p class="muted">A held or cancelled order refuses issue, return, confirmation, disposition and receipt with E-CLOSED. Cancel is final, and is refused while steel is still out.</p>' + cards("order") + "</section>";

  document.getElementById("view-material").innerHTML = '<section class="panel"><h2>Steel for heat H-441</h2><p class="muted">Raw store and forging WIP are kilograms. A repeated message must not move the metal twice.</p>' + cards("material") + "</section>";
  document.getElementById("view-operations").innerHTML = '<section class="panel"><h2>Report what the floor finished</h2><p class="muted">Cutting and forging can be confirmed. Heat treatment is vendor work. Finished goods does not change on this screen.</p>' + cards("operations") + "</section>";
  document.getElementById("view-quality").innerHTML = '<section class="panel"><h2>Where the 100 pieces go</h2><p class="muted">Good pieces wait in Final QC Hold. Rejected pieces must not become finished goods. Pieces are not added to kilograms.</p>' + cards("quality") + "</section>";

  const batches = state.entries.filter(function (entry) { return entry.kind === "receipt"; });
  document.getElementById("view-trace").innerHTML =
    '<section class="panel"><h2>Read the heat from a rod batch</h2>' +
    '<form class="lookup" id="find"><input id="batch" placeholder="B-1" autocomplete="off"><button class="go" type="submit">Look up</button></form>' +
    '<div id="answer"></div>' +
    '<p><button class="ghost" type="button" data-batch="B-1">Look up B-1</button> <button class="ghost" type="button" data-batch="B-2">Look up B-2</button> <button class="ghost" type="button" data-batch="H441">Look up H441</button></p>' +
    '<p class="muted">Received batches: ' + (batches.map(function (entry) { return entry.batch + " (" + entry.qty + ")"; }).join(", ") || "none yet") + ".</p></section>";
  const find = document.getElementById("find");
  if (find) find.onsubmit = lookup;
  if (lastLookup) document.getElementById("answer").innerHTML = answerHtml(lastLookup);

  const counts = state.counts || {date: "", Posted: 0, "Business Rejected": 0, Dead: 0};
  const lastCall = state.last_jinchen_call || "None yet";
  document.getElementById("view-counts").innerHTML =
    '<section class="panel"><h2>Daily counts (' + esc(counts.date || "today") + ')</h2>' +
    '<table><tr><th>Status</th><th>Count</th></tr>' +
    '<tr><td>Posted</td><td>' + esc(counts.Posted) + '</td></tr>' +
    '<tr><td>Business Rejected</td><td>' + esc(counts["Business Rejected"]) + '</td></tr>' +
    '<tr><td>Dead</td><td>' + esc(counts.Dead) + '</td></tr></table>' +
    '<p style="margin-top:12px"><strong>Last successful call to Jinchen:</strong> ' + esc(lastCall) + '</p>' +
    '<p class="muted">Counts are derived from persisted message log rows (one per message identity).</p></section>';

  const woFilter = (document.getElementById("log-wo-filter").value || "").trim();
  const query = (document.getElementById("log-filter").value || "").toLowerCase();
  const logRows = (state.message_log || []).filter(function (row) {
    if (woFilter && row.work_order !== woFilter) return false;
    const blob = (row.message_id + " " + row.work_order + " " + row.operation + " " + row.status + " " + row.code + " " + row.document + " " + row.detail).toLowerCase();
    return !query || blob.indexOf(query) >= 0;
  });
  document.getElementById("view-log").innerHTML = '<section class="panel"><h2>Message log</h2>' +
    (logRows.length ? '<table><tr><th>Message ID</th><th>Work Order</th><th>Operation</th><th>Status</th><th>Code</th><th>Created</th><th>Updated</th><th>Response / Document</th></tr>' +
      logRows.map(function (row) {
        return "<tr><td>" + esc(row.message_id) + "</td><td>" + esc(row.work_order || "-") + "</td><td>" + esc(row.operation || "-") + "</td><td>" + esc(row.status) + "</td><td>" + esc(row.code || "-") + "</td><td>" + esc(row.created_at || "-") + "</td><td>" + esc(row.updated_at || "-") + "</td><td>" + esc(row.detail || "-") + "</td></tr>";
      }).join("") + "</table>" : '<p class="muted">No matching messages.</p>') +
    (state.entries.length ? '<h2 style="margin-top:16px">Stock documents</h2><table><tr><th>Document</th><th>Message</th><th>From</th><th>To</th><th>Qty</th></tr>' +
      state.entries.map(function (entry) {
        return "<tr><td>" + esc(entry.name) + "</td><td>" + esc(entry.ref) + "</td><td>" + esc(entry.source || "-") + "</td><td>" + esc(entry.target || "-") + "</td><td>" + esc(entry.qty) + " " + esc(entry.uom) + "</td></tr>";
      }).join("") + "</table>" : "") +
    "</section>";

  paintExceptions();

  const inboxFiles = state.inbox_files || [];
  const inboxList = inboxFiles.map(function (name) {
    const item = document.createElement("li");
    item.textContent = name;
    return item.outerHTML;
  }).join("");

  document.getElementById("view-inbox").innerHTML =
    '<section class="panel"><h2>Files waiting in inbox/in</h2>' +
    '<p><button class="go" type="button" data-copy-samples>Copy samples</button> '
    + '<button class="send" type="button" data-read-inbox>Read inbox</button></p>' +
    '<p class="muted" id="inbox-message"></p>' +
    (inboxFiles.length
      ? '<ul class="plain">' + inboxList + '</ul>'
      : '<p class="muted">No waiting JSON files.</p>') +
    '</section>';
  // The message comes from the server as text. Set it as text, never as markup.
  document.getElementById("inbox-message").textContent = state.inbox_message || "";

  document.querySelectorAll("#nav button").forEach(function (button) {
    button.className = button.getAttribute("data-tab") === view ? "on" : "";
  });
  screens.forEach(function (name) {
    document.getElementById("view-" + name).className = name === view ? "" : "hidden";
  });
  document.getElementById("heading").textContent = titles[view];
  const own = view === "material" || view === "operations" || view === "quality";
  document.getElementById("composer").className = own ? "panel" : "panel hidden";
  document.getElementById("logtools").className = view === "log" ? "panel" : "panel hidden";
}

// Text from the log is shown as text, never as markup.
function esc(value) {
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

let replayRole = "Support";
let payloadText = "";

function paintExceptions() {
  const rows = state.exceptions || [];
  const health = state.health || {};
  const roleOptions = ["Support", "Planner"].map(function (name) {
    return '<option' + (name === replayRole ? " selected" : "") + ">" + name + "</option>";
  }).join("");
  document.getElementById("view-exceptions").innerHTML =
    '<section class="panel"><h2>Health</h2><table>' +
    "<tr><th>Check</th><td>" + esc(health.status) + "</td></tr>" +
    "<tr><th>Last success</th><td>" + esc(health.last_success) + "</td></tr>" +
    "<tr><th>Last failure</th><td>" + esc(health.last_failure) + "</td></tr>" +
    "<tr><th>Dead</th><td>" + esc(health.dead) + "</td></tr></table>" +
    (health.message ? '<p class="muted">' + esc(health.message) + "</p>" : "") +
    '<p class="muted">The health view only reads the log. It creates no work order and no stock entry.</p></section>' +
    '<section class="panel" style="margin-top:12px"><h2>Failed messages to fix</h2>' +
    '<p>Acting as <select id="replay-role">' + roleOptions + "</select></p>" +
    '<p class="muted">Posted rows are not listed. A row leaves the list once a replay posts it. Only Support can open the payload or replay.</p>' +
    (rows.length
      ? "<table><tr><th>Work order</th><th>Message</th><th>Item and qty</th><th>Code</th><th>Explanation</th><th>Action</th><th>Age (h)</th><th>Status</th><th></th></tr>" +
        rows.map(function (row) {
          const qty = row.item ? esc(row.item) + " " + esc(row.qty) + " " + esc(row.uom) : "-";
          const age = row.age_hours === null ? "-" : esc(row.age_hours);
          return "<tr><td>" + esc(row.work_order || "-") + "</td><td>" + esc(row.message || "-") + "</td><td>" + qty +
            "</td><td>" + esc(row.code) + "</td><td>" + esc(row.explanation || "-") + "</td><td>" + esc(row.action || "-") + "</td><td>" + age + "</td><td>" + esc(row.status) + "</td><td>" +
            '<button type="button" data-payload="' + row.row + '">Payload</button> ' +
            '<button class="send" type="button" data-replay="' + row.row + '">Replay</button></td></tr>';
        }).join("") + "</table>"
      : '<p class="muted">No failed messages.</p>') +
    '<pre id="payload-box" class="muted"></pre></section>' +
    '<section class="panel" style="margin-top:12px"><h2>Notifications</h2>' +
    (state.notifications_warning ? '<p class="muted">' + esc(state.notifications_warning) + "</p>" : "") +
    ((state.notifications_count || 0) > (state.notifications || []).length
      ? '<p class="muted">Showing latest ' + esc((state.notifications || []).length) + " of " + esc(state.notifications_count) + " notifications.</p>"
      : "") +
    ((state.notifications || []).length
      ? "<table><tr><th>Recipient</th><th>Type</th><th>Code</th><th>Row</th><th>Work order</th><th>Time</th><th>Message</th></tr>" +
        (state.notifications || []).map(function (n) {
          return "<tr><td>" + esc(n.recipient) + "</td><td>" + esc(n.type) + "</td><td>" + esc(n.code) +
            "</td><td>" + esc(n.row_id || "-") + "</td><td>" + esc(n.work_order || "-") +
            "</td><td>" + esc(n.timestamp) + "</td><td>" + esc(n.message) + "</td></tr>";
        }).join("") + "</table>"
      : '<p class="muted">No notifications.</p>') +
    "</section>";
  document.getElementById("payload-box").textContent = payloadText;
  document.getElementById("replay-role").onchange = function (event) { replayRole = event.target.value; };
}

async function replayRow(row) {
  const response = await fetch("/api/replay", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({row: Number(row), role: replayRole})});
  state = await response.json();
  payloadText = "";
  paint();
}

async function openPayload(row) {
  const response = await fetch("/api/payload", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({row: Number(row), role: replayRole})});
  const answer = await response.json();
  payloadText = answer.ok ? JSON.stringify(answer.payload, null, 2) : answer.message;
  paint();
}

function show(name) {
  view = name;
  window.location.hash = "#" + name;
  const kindFor = {material: "issue", operations: "confirm", quality: "receipt"};
  if (kindFor[name]) {
    document.getElementById("m-kind").value = kindFor[name];
    syncComposer();
  }
  paint();
}

const unitFor = {issue: "Kg", return: "Kg", receipt: "Nos"};
const itemFor = {issue: "ST-20", return: "ST-20", receipt: "CR-100", disposition: "CR-100"};
let lastComposerKind = "";

function syncComposer() {
  const kind = document.getElementById("m-kind").value;
  document.querySelectorAll("#composer [data-for]").forEach(function (el) {
    const ok = el.getAttribute("data-for").split(" ").indexOf(kind) >= 0;
    el.className = ok ? "" : "hidden";
  });
  // The unit and item follow the kind: a receipt is in Nos, steel is in Kg.
  // The user may still type over them, so a wrong unit stays sendable.
  if (kind !== lastComposerKind) {
    if (unitFor[kind]) document.getElementById("m-uom").value = unitFor[kind];
    if (itemFor[kind]) document.getElementById("m-item").value = itemFor[kind];
    lastComposerKind = kind;
  }
}

async function load() {
  state = await (await fetch("/api/state")).json();
  const h = (window.location.hash || "").replace("#", "");
  if (screens.indexOf(h) >= 0) {
    show(h);
  } else {
    paint();
  }
}

async function send(id) {
  state = await (await fetch("/api/act", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({id:id})})).json();
  paint();
}

function answerHtml(data) {
  if (!data) return "";
  if (data.result === "found") {
    return '<div class="answer"><b>Found ' + data.heat + '</b><p>Batch ' + data.batch + ' belongs to ' + data.work_order + '. Stock document ' + data.document + '.</p></div>';
  }
  return '<div class="answer"><b>Missing</b><p>' + (data.batch || "") + ' does not match a received rod. The desk does not invent a heat.</p></div>';
}

async function lookup(event) {
  event.preventDefault();
  const batch = document.getElementById("batch").value.trim();
  lastLookup = await (await fetch("/api/lookup?batch=" + encodeURIComponent(batch))).json();
  const box = document.getElementById("answer");
  if (box) box.innerHTML = answerHtml(lastLookup);
}

async function readInbox() {
  const response = await fetch("/api/read-inbox", {method:"POST"});
  const payload = await response.json();

  if (!response.ok) {
    window.alert(payload.error || "Could not read inbox.");
    return;
  }

  state = payload;
  paint();
}

async function copySamples() {
  const response = await fetch("/api/copy-samples", {method:"POST"});
  const payload = await response.json();

  if (!response.ok) {
    window.alert(payload.error || "Could not copy samples.");
    return;
  }

  state = payload;
  paint();
}

async function toggleSwitch(name) {
  const on = name === "A" ? !state.switch_a : !state.switch_b;
  const actorEl = document.getElementById("switch-actor");
  const reasonEl = document.getElementById("switch-reason");
  const actor = actorEl ? actorEl.value : switchActorDraft;
  const reason = reasonEl ? reasonEl.value : switchReasonDraft;
  switchActorDraft = actor;
  switchReasonDraft = reason;
  let resp = null;
  let data = null;
  try {
    resp = await fetch("/api/switch", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({name: name, on: on, actor: actor, reason: reason})});
    try {
      data = await resp.json();
    } catch (_parseErr) {
      data = null;
    }
  } catch (netErr) {
    state = Object.assign({}, state, {
      result: {status: "Refused", code: "", message: "Network error while toggling switch: " + (netErr && netErr.message ? netErr.message : "request failed")}
    });
    paint();
    return;
  }
  if (!resp.ok || !data || typeof data.switch_a !== "boolean") {
    const errMsg = (data && data.error) || ("Switch toggle failed (HTTP " + resp.status + ").");
    if (data && typeof data.switch_a === "boolean") {
      state = Object.assign({}, data, {
        result: {status: "Refused", code: "", message: errMsg}
      });
    } else {
      state = Object.assign({}, state, {
        result: {status: "Refused", code: "", message: errMsg}
      });
    }
    paint();
    return;
  }
  state = data;
  paint();
}

async function releaseJob() {
  state = await (await fetch("/api/release", {method:"POST"})).json();
  paint();
}

document.body.addEventListener("click", function (event) {
  const act = event.target.closest("[data-act]");
  if (act) { send(act.getAttribute("data-act")); return; }
  const tab = event.target.closest("[data-tab]");
  if (tab) { show(tab.getAttribute("data-tab")); return; }
  const sw = event.target.closest("[data-switch]");
  if (sw) { toggleSwitch(sw.getAttribute("data-switch")); return; }
  if (event.target.closest("[data-release]")) { releaseJob(); return; }
  const replayButton = event.target.closest("[data-replay]");
  if (replayButton) { replayRow(replayButton.getAttribute("data-replay")); return; }
  const payloadButton = event.target.closest("[data-payload]");
  if (payloadButton) { openPayload(payloadButton.getAttribute("data-payload")); return; }
  if (event.target.closest("[data-read-inbox]")) {
    readInbox();
    return;
  }
  if (event.target.closest("[data-copy-samples]")) {
    copySamples();
    return;
  }
  const chip = event.target.closest("[data-batch]");
  if (chip) {
    const input = document.getElementById("batch");
    if (input) input.value = chip.getAttribute("data-batch");
    lookup({preventDefault: function () {}});
  }
});
document.getElementById("reset").onclick = async function () {
  if (!window.confirm("Start WO-2401 again from 500 kg?")) return;
  lastLookup = null;
  try {
    const resp = await fetch("/api/reset", {method:"POST"});
    const data = await resp.json();
    if (!resp.ok) {
      const errResult = data.result || {status: "Refused", code: "", message: data.error || "Reset refused."};
      if (data && typeof data.switch_a === "boolean") {
        state = Object.assign({}, data, {result: errResult});
      } else {
        state = Object.assign({}, state, {result: errResult});
      }
      paint();
      return;
    }
    state = data;
    show("today");
  } catch (netErr) {
    state = Object.assign({}, state, {result: {status: "Refused", code: "", message: "Network error during reset."}});
    paint();
  }
};
document.getElementById("m-kind").onchange = syncComposer;
document.getElementById("log-filter").oninput = function () { if (state) paint(); };
document.getElementById("log-wo-filter").oninput = function () { if (state) paint(); };
document.getElementById("log-wo-clear").onclick = function () {
  document.getElementById("log-wo-filter").value = "";
  if (state) paint();
};
document.getElementById("own").onsubmit = async function (event) {
  event.preventDefault();
  const kind = document.getElementById("m-kind").value;
  const message = {kind: kind, work_order: "WO-2401", id: document.getElementById("m-id").value.trim()};
  if (kind === "issue" || kind === "return" || kind === "receipt" || kind === "disposition") {
    message.item = document.getElementById("m-item").value.trim();
    message.qty = Number(document.getElementById("m-qty").value);
  }
  if (kind === "issue" || kind === "return" || kind === "receipt") {
    message.uom = document.getElementById("m-uom").value.trim();
    message.batch = document.getElementById("m-batch").value.trim();
  }
  if (kind === "issue") {
    message.from_warehouse = document.getElementById("m-from").value.trim();
    message.to_warehouse = document.getElementById("m-to").value.trim();
  }
  if (kind === "return") {
    message.against = document.getElementById("m-against").value.trim();
    message.as_scrap = document.getElementById("m-scrap").checked;
  }
  if (kind === "confirm") {
    message.operation = Number(document.getElementById("m-op").value);
    message.completed = Number(document.getElementById("m-done").value);
    message.rejected = 0;
    message.rework = 0;
    message.scrap = 0;
  }
  if (kind === "disposition") {
    message.decision = document.getElementById("m-decision").value;
    message.reason = document.getElementById("m-reason").value;
  }
  if (kind === "receipt" && document.getElementById("m-dest").value) {
    message.to_warehouse = document.getElementById("m-dest").value;
  }
  state = await (await fetch("/api/message", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({message: message})})).json();
  paint();
};
syncComposer();
load();
</script>
</body>
</html>
"""


def read_body(handler):
    length = int(handler.headers.get("Content-Length") or 0)
    if length <= 0:
        return {}
    raw = handler.rfile.read(length).decode("utf-8")
    if not raw:
        return {}
    return json.loads(raw)


class Handler(BaseHTTPRequestHandler):
    def send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, html):
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)
        wo = params.get("work_order", [""])[0]
        if path in ("/", "/index.html"):
            self.send_html(PAGE)
            return
        if path == "/api/state":
            with LOCK:
                payload = DESK.payload(work_order=wo or None)
            self.send_json(payload)
            return
        if path == "/api/log":
            with LOCK:
                rows = DESK.message_log(work_order=wo or None)
                counts = DESK.counts()
            self.send_json({"rows": rows, "counts": counts, "work_order": wo})
            return
        if path == "/api/lookup":
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            batch = ""
            for part in query.split("&"):
                if part.startswith("batch="):
                    batch = unquote(part.split("=", 1)[1])
            with LOCK:
                found = DESK.connector.lookup(batch)
            self.send_json(found)
            return
        self.send_error(404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/read-inbox":
            with LOCK:
                payload = DESK.read_inbox()
            self.send_json(payload)
            return
        if path == "/api/copy-samples":
            with LOCK:
                result = copy_samples()
                payload = DESK.payload()
                payload["inbox_message"] = result["message"]
            self.send_json(payload)
            return
        if path == "/api/reset":
            with LOCK:
                reset_res = DESK.reset()
                if isinstance(reset_res, dict) and reset_res.get("status") == "Refused":
                    payload = DESK.payload(reset_res)
                    payload["error"] = reset_res["message"]
                    self.send_json(payload, 409)
                    return
                payload = DESK.payload()
            self.send_json(payload)
            return
        if path == "/api/act":
            try:
                body = read_body(self)
            except json.JSONDecodeError:
                self.send_json({"error": "Bad JSON"}, 400)
                return
            with LOCK:
                result = DESK.run(body.get("id") or "")
                if result is None:
                    self.send_json({"error": "Unknown message"}, 400)
                    return
                payload = DESK.payload(result)
            self.send_json(payload)
            return
        if path == "/api/message":
            try:
                body = read_body(self)
            except json.JSONDecodeError:
                self.send_json({"error": "Bad JSON"}, 400)
                return
            message = body.get("message") or {}
            if not isinstance(message, dict):
                self.send_json({"error": "Message must be an object"}, 400)
                return
            with LOCK:
                result = DESK.apply(message.get("id") or "custom", message, False)
                payload = DESK.payload(result)
            self.send_json(payload)
            return
        if path == "/api/switch":
            try:
                body = read_body(self)
            except json.JSONDecodeError:
                self.send_json({"error": "Bad JSON"}, 400)
                return
            actor = body.get("actor") if body.get("actor") is not None else self.headers.get("X-User")
            reason = body.get("reason") or ""
            if not isinstance(actor, str) or not actor.strip():
                self.send_json({"error": "Authenticated actor is required to toggle a switch."}, 403)
                return
            name = body.get("name") or ""
            if name not in ("A", "B"):
                self.send_json({"error": "Unknown switch"}, 400)
                return
            with LOCK:
                try:
                    ok = DESK.set_switch(
                        name,
                        bool(body.get("on")),
                        actor=actor,
                        reason=reason,
                    )
                except ValueError as exc:
                    self.send_json({"error": str(exc)}, 403)
                    return
                except OSError as exc:
                    self.send_json({"error": f"Switch audit failed: {exc}"}, 500)
                    return
                if not ok:
                    state_word = "on" if bool(body.get("on")) else "off"
                    payload = DESK.payload()
                    payload["error"] = f"Switch {name} is already {state_word}."
                    self.send_json(payload, 409)
                    return
                payload = DESK.payload()
            self.send_json(payload)
            return
        if path in ("/api/replay", "/api/payload"):
            try:
                body = read_body(self)
            except json.JSONDecodeError:
                self.send_json({"error": "Bad JSON"}, 400)
                return
            with LOCK:
                if path == "/api/payload":
                    answer = exception_view.open_payload(DESK.connector, body.get("row"), body.get("role"))
                    self.send_json(answer, 200 if answer["ok"] else 403)
                    return
                result = DESK.replay(body.get("row"), body.get("role"))
                payload = DESK.payload(result)
            self.send_json(payload, 403 if result["status"] == "Refused" else 200)
            return
        if path == "/api/release":
            with LOCK:
                result = DESK.release()
                payload = DESK.payload(result)
            self.send_json(payload)
            return
        self.send_error(404)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s\n" % (fmt % args))


def start_notification_evaluator(desk=None, lock=None, interval_seconds=60.0):
    """Run periodic background notification evaluation so old failures fire without Desk clicks."""
    target_desk = DESK if desk is None else desk
    target_lock = LOCK if lock is None else lock
    stop_event = threading.Event()

    def _loop():
        while not stop_event.wait(interval_seconds):
            with target_lock:
                target_desk._evaluate_notifications()

    thread = threading.Thread(target=_loop, name="notification-evaluator", daemon=True)
    thread.start()
    return stop_event, thread


def main():
    global DESK
    try:
        config = load_config()
    except ConfigError as exc:
        print(str(exc), flush=True)
        print("The desk did not start.", flush=True)
        return 1
    DESK = Desk(
        weight=config["weight"],
        log_path=LOG_PATH,
        reload_config=True,
        retry_config=config.get("retry"),
        notifications_config=config.get("notifications"),
    )
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    stop_eval, eval_thread = start_notification_evaluator(
        DESK, LOCK, interval_seconds=DESK._eval_interval_seconds
    )
    print("Open http://%s:%d" % (HOST, PORT), flush=True)
    print("Ctrl+C stops it.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_eval.set()
        eval_thread.join(timeout=2.0)
        server.server_close()
    print("The desk stopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
