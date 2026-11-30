"""Audited stop switches (Switch A & Switch B) with role notifications (US-030)."""

from datetime import datetime
import json
from pathlib import Path
import threading

from connector.poc import mask_text

SWITCH_RECIPIENTS = ("Support", "ERPNext Lead", "Tech Lead")
_FILE_LOCK = threading.Lock()
_mask_text = mask_text


def _aware_timestamp(clock):
    dt = clock()
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.isoformat(timespec="seconds")


class SwitchAuditStore:
    """Append-only audit trail and role notifications for Switch A and Switch B."""

    def __init__(self, audit_path=None, mailbox_path=None, clock=None):
        self.audit_path = Path(audit_path) if audit_path is not None else None
        self.mailbox_path = Path(mailbox_path) if mailbox_path is not None else None
        self.clock = clock or datetime.now
        self.events = []
        self.notifications = []
        self.pending_notifications = []
        self.warnings = []
        self.switch_a = False
        self.switch_b = False
        self.last_changed = {"A": None, "B": None}
        self._next_seq = 1
        self._load()

    def _add_warning(self, message):
        if message and message not in self.warnings:
            self.warnings.append(message)

    def _build_notice(self, event, recipient):
        switch = event["switch"]
        prev_word = "on" if event.get("previous_state") else "off"
        state_word = "on" if event.get("new_state") else "off"
        actor_clean = event.get("actor", "")
        reason_clean = event.get("reason", "")
        msg = f"Switch {switch} changed from {prev_word} to {state_word} by {actor_clean}."
        if reason_clean:
            msg += f" Reason: {reason_clean}"
        return {
            "notification_id": f"{event['event_id']}|{recipient}",
            "event_id": event["event_id"],
            "type": "switch_toggle",
            "recipient": recipient,
            "switch": switch,
            "previous_state": bool(event.get("previous_state")),
            "new_state": bool(event.get("new_state")),
            "actor": actor_clean,
            "timestamp": event.get("timestamp", ""),
            "reason": reason_clean,
            "message": msg,
        }

    def _load(self):
        if self.audit_path is not None and self.audit_path.exists():
            try:
                lines = self.audit_path.read_text(encoding="utf-8").splitlines()
            except OSError as exc:
                self._add_warning(f"Switch audit read failed: {exc}")
                lines = []
            for lineno, line in enumerate(lines, 1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    self._add_warning(f"Skipped malformed switch audit line {lineno}.")
                    continue
                if (
                    not isinstance(event, dict)
                    or event.get("switch") not in ("A", "B")
                    or not isinstance(event.get("new_state"), bool)
                    or not event.get("event_id")
                ):
                    self._add_warning(f"Skipped invalid switch audit record on line {lineno}.")
                    continue
                self.events.append(event)
                sw = event["switch"]
                if sw == "A":
                    self.switch_a = event["new_state"]
                    self.last_changed["A"] = {
                        "actor": event.get("actor", ""),
                        "timestamp": event.get("timestamp", ""),
                        "state": self.switch_a,
                    }
                else:
                    self.switch_b = event["new_state"]
                    self.last_changed["B"] = {
                        "actor": event.get("actor", ""),
                        "timestamp": event.get("timestamp", ""),
                        "state": self.switch_b,
                    }

        max_seq = 0
        for event in self.events:
            parts = str(event.get("event_id", "")).rsplit("-", 1)
            if len(parts) == 2 and parts[1].isdigit():
                max_seq = max(max_seq, int(parts[1]))
        self._next_seq = max(max_seq + 1, len(self.events) + 1)

        delivered_ids = set()
        if self.mailbox_path is not None and self.mailbox_path.exists():
            try:
                lines = self.mailbox_path.read_text(encoding="utf-8").splitlines()
            except OSError as exc:
                self._add_warning(f"Switch notification read failed: {exc}")
                lines = []
            for lineno, line in enumerate(lines, 1):
                if not line.strip():
                    continue
                try:
                    notice = json.loads(line)
                except json.JSONDecodeError:
                    self._add_warning(f"Skipped malformed notification line {lineno}.")
                    continue
                if not isinstance(notice, dict):
                    self._add_warning(f"Skipped invalid notification record on line {lineno}.")
                    continue
                nid = notice.get("notification_id")
                if nid:
                    delivered_ids.add(nid)
                if notice.get("type") == "switch_toggle":
                    self.notifications.append(notice)

        # Rebuild any missing per-recipient notifications from persisted audit events.
        queued_ids = set()
        for event in self.events:
            for recipient in SWITCH_RECIPIENTS:
                notice = self._build_notice(event, recipient)
                nid = notice["notification_id"]
                if nid not in delivered_ids and nid not in queued_ids:
                    self.pending_notifications.append(notice)
                    queued_ids.add(nid)

        if self.pending_notifications:
            self.flush_pending_notifications()

    def _append_jsonl(self, path, record):
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record) + "\n"
        with _FILE_LOCK:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()

    def flush_pending_notifications(self):
        """Retry delivering any pending switch notifications that failed earlier."""
        if not self.pending_notifications:
            return 0
        delivered_ids = {
            n.get("notification_id") for n in self.notifications if n.get("notification_id")
        }
        delivered = 0
        remaining = []
        for idx, notice in enumerate(self.pending_notifications):
            nid = notice.get("notification_id")
            if nid and nid in delivered_ids:
                continue
            try:
                self._append_jsonl(self.mailbox_path, notice)
            except OSError as exc:
                self._add_warning(f"Switch notification delivery failed: {exc}")
                remaining = self.pending_notifications[idx:]
                break
            else:
                self.notifications.append(notice)
                if nid:
                    delivered_ids.add(nid)
                delivered += 1
        self.pending_notifications = remaining
        if not remaining:
            self.warnings = [
                w for w in self.warnings if not w.startswith("Switch notification delivery failed: ")
            ]
        return delivered

    def record_toggle(self, switch, previous_state, new_state, actor, reason=""):
        """Audit a switch toggle and notify Support, ERPNext Lead, and Tech Lead."""
        if switch not in ("A", "B"):
            raise ValueError(f"Unknown switch: {switch!r}")
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("Authenticated actor is required to toggle a switch.")

        actor_clean = mask_text(actor.strip())
        reason_clean = mask_text(str(reason or "").strip())
        ts_iso = _aware_timestamp(self.clock)
        seq = self._next_seq
        self._next_seq += 1
        event = {
            "event_id": f"sw-{switch}-{seq}",
            "switch": switch,
            "previous_state": bool(previous_state),
            "new_state": bool(new_state),
            "actor": actor_clean,
            "timestamp": ts_iso,
            "reason": reason_clean,
        }

        # Persist audit record first; if this fails, the toggle must not succeed.
        self._append_jsonl(self.audit_path, event)
        self.events.append(event)
        if switch == "A":
            self.switch_a = bool(new_state)
        else:
            self.switch_b = bool(new_state)
        self.last_changed[switch] = {
            "actor": actor_clean,
            "timestamp": ts_iso,
            "state": bool(new_state),
        }

        new_notices = [self._build_notice(event, recipient) for recipient in SWITCH_RECIPIENTS]
        self.pending_notifications.extend(new_notices)
        self.flush_pending_notifications()
        return event
