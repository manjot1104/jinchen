"""Audited stop switches (Switch A & Switch B) with role notifications (US-030)."""

from datetime import datetime
import json
from pathlib import Path
import re
import threading

from connector.poc import MASK, SECRET_WORDS, _scrub

SWITCH_RECIPIENTS = ("Support", "ERPNext Lead", "Tech Lead")
_SECRET_PATTERN = re.compile(
    r"(?i)\b(" + "|".join(re.escape(w) for w in SECRET_WORDS) + r")\s*([:=])\s*([^\s,;]+)"
)
_FILE_LOCK = threading.Lock()


def _mask_text(value):
    scrubbed = _scrub(value)
    text = str(scrubbed if scrubbed is not None else "")
    return _SECRET_PATTERN.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", text)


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
        self._load()

    def _load(self):
        if self.audit_path is not None and self.audit_path.exists():
            for line in self.audit_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                event = json.loads(line)
                self.events.append(event)
                sw = event.get("switch")
                if sw == "A":
                    self.switch_a = bool(event.get("new_state"))
                    self.last_changed["A"] = {
                        "actor": event.get("actor", ""),
                        "timestamp": event.get("timestamp", ""),
                        "state": self.switch_a,
                    }
                elif sw == "B":
                    self.switch_b = bool(event.get("new_state"))
                    self.last_changed["B"] = {
                        "actor": event.get("actor", ""),
                        "timestamp": event.get("timestamp", ""),
                        "state": self.switch_b,
                    }

        if self.mailbox_path is not None and self.mailbox_path.exists():
            for line in self.mailbox_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                self.notifications.append(json.loads(line))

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
        delivered = 0
        remaining = []
        for idx, notice in enumerate(self.pending_notifications):
            try:
                self._append_jsonl(self.mailbox_path, notice)
            except OSError as exc:
                msg = f"Switch notification delivery failed: {exc}"
                if msg not in self.warnings:
                    self.warnings.append(msg)
                remaining = self.pending_notifications[idx:]
                break
            else:
                self.notifications.append(notice)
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

        actor_clean = _mask_text(actor.strip())
        reason_clean = _mask_text(str(reason or "").strip())
        ts_iso = _aware_timestamp(self.clock)
        seq = len(self.events) + 1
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

        state_word = "on" if new_state else "off"
        prev_word = "on" if previous_state else "off"
        msg = f"Switch {switch} changed from {prev_word} to {state_word} by {actor_clean}."
        if reason_clean:
            msg += f" Reason: {reason_clean}"

        new_notices = []
        for recipient in SWITCH_RECIPIENTS:
            new_notices.append({
                "notification_id": f"{event['event_id']}|{recipient}",
                "event_id": event["event_id"],
                "type": "switch_toggle",
                "recipient": recipient,
                "switch": switch,
                "previous_state": bool(previous_state),
                "new_state": bool(new_state),
                "actor": actor_clean,
                "timestamp": ts_iso,
                "reason": reason_clean,
                "message": msg,
            })

        self.pending_notifications.extend(new_notices)
        self.flush_pending_notifications()
        return event
