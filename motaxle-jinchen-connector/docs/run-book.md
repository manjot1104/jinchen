# Test-environment run book (US-066)

For the local stand-in only. There is no production and no go-live handover in this POC. Start with the [README](../README.md) for clone, tests, demo, prove and server.

## Who owns what

| Thing | Owner | Where it lives |
|---|---|---|
| Test passwords: `live_password` in `config.json`, and the ERPNext test-site user when Part B opens | Manjot (Tech Lead) | Never in the repository. Sent to a person directly, never in a chat thread, a commit or a pull request. The committed `config.json` keeps `live_password` empty. |
| Weight rule (`kg_per_piece`, `loss_allowance`) | Manjot; the BA may change it | `config.json` under `weight`. See D-6 in [decisions.md](decisions.md). |
| Merging into main | Manjot | GitHub. Main needs the `test` check to be green. |

If you find a filled password anywhere in the repository, stop and tell the lead. Do not delete it in a new commit: it is already in the history.

## Restart the desk

1. Press Ctrl+C in the terminal where `python3 server.py` runs.
2. Run `python3 server.py` again and open http://127.0.0.1:8765.
3. The ledger is persisted in `inbox/ledger.jsonl`. The desk starts where the last session ended (raw, WIP, hold, stock entries and the Message log). Files already in `inbox/done/` stay there and are not read again.

If the desk does not start:

| What it prints | What to do |
|---|---|
| *Test mode refuses to start when a live password is set.* | Empty `live_password` in `config.json`. |
| *Mode must be test or live.* | Set `mode` to `test`. |
| *config.json weight needs kg_per_piece above 0 and loss_allowance from 0 to 1.* | Fix the `weight` block, or remove it to use 1.20 and 0.05. |
| `Address already in use` | Another desk holds 8765. `lsof -i :8765` names it. Stop that one, not a stranger's process. |

**Reset job** on the Today screen clears the ledger, the message log, the STE counter, reloads `config.json` (including updated `weight` settings), and moves previous files in `inbox/done/` and `inbox/results/` to `inbox/archive/<time>/done/` and `inbox/archive/<time>/results/` when the message log is cleared, so document numbering starts fresh from STE-0001.

## The two switches

- **Switch A** stops stock posts (`issue`, `return`, `disposition`, and `receipt`). Messages are logged as `Queued` (inbox files stay in `inbox/in/`) and create 0 stock entries. Confirmations, hold, resume and cancel are still processed. **Warning: Turning Switch A off never auto-flushes or posts previously queued rows.** Only explicitly selected rows replayed manually (or inbox files re-read when Switch A is off) are posted.
- **Switch B** stops the WO-2401 release independently of Switch A. Release is refused (`Stopped`, logged as `Business Rejected`) while Switch B is on; turning it off allows normal validated release without auto-releasing previously blocked records.
- Neither switch calls Jinchen.

### Switch audit and notifications

- Every ON/OFF toggle of Switch A or Switch B requires an authenticated `actor` (anonymous toggles are rejected) and appends an audit record to `inbox/switch_audit.jsonl` with `event_id`, `switch` (`A`/`B`), `previous_state`, `new_state`, `actor`, timezone-aware `timestamp`, and scrubbed `reason`. A failed audit write prevents the switch state from changing, and same-state toggles are ignored without creating duplicate audit events.
- Every successful toggle (both ON and OFF) notifies `Support`, `ERPNext Lead`, and `Tech Lead` in `inbox/notifications.jsonl`. Delivery failures are surfaced on the Desk via `switch_notifications_warning` and retried automatically on startup or `/api/state`.
- Resetting the job is refused while Switch A or Switch B is ON, and append-only switch audit/notification files are preserved across resets.
- While Switch A is ON, Support replay for stock-posting rows is also blocked without posting stock.

### E-WH selective replay acceptance flow

1. Failed `E-WH` rows remain unposted in the log and appear on the **Exceptions** tab.
2. Engage Switch A (`on`) so new stock postings queue safely without creating stock entries.
3. Fix the warehouse mapping, disengage Switch A (`off`) — 0 queued rows are auto-posted.
4. Explicitly select and replay only the target rows as `Support`; unselected `E-WH` / `Queued` rows remain unposted and preserve their original history.

## Replay a message

A replay must never move stock twice. This is how to show it:

1. Read the nine samples once (Inbox: **Copy samples**, then **Read inbox**). The tiles read raw 384, hold 96, entries 7.
2. Copy one file back from `inbox/done/` to `inbox/in/`, for example `08-receipt-C-1.json`.
3. Press **Read inbox**. The result is Posted with E-DUP and document STE-0006. Hold stays 96 and there are still 7 entries.
4. `inbox/results/08-receipt-C-1.dup1.json` records the E-DUP result while `inbox/results/08-receipt-C-1.json` stays as it was, and `inbox/done/` keeps both `08-receipt-C-1.json` and `08-receipt-C-1.dup1.json`.

Replay on the desk: **Send J-100 again**, **Send R-1 again** and **Send C-1 again** do the same from buttons.

A replayed confirmation gives E-DUP (*Already confirmed. Not stored again.*) and is not stored a second time. It moves no stock.

- **Retry and Dead status (US-027):** Only genuine network/connection errors (`ConnectionError`, `TimeoutError`, `socket.timeout`, `socket.gaierror`, `http.client.RemoteDisconnected`, `ssl.SSLError`, and `urllib.error.URLError` whose `.reason` is one of those network errors) and `E-TIMEOUT` are retried up to `max_retries` (default 5) with exponential backoff (`initial_delay_seconds` 1.0, `backoff_multiplier` 2.0, capped at 300 seconds per pause). Local `OSError`s (`FileNotFoundError`, `PermissionError`) and programming errors (`KeyError`, etc.) are not retried and propagate normally. Each failed intermediate attempt appends a `Technical Failed` (`E-TIMEOUT`) row, and exhausting all retries appends a `Dead` row that appears in **Exceptions** and the **Health** `Dead` count. Non-replay resends of a `Dead` row are refused without adding extra `Dead` rows; `Dead` rows are re-run via Support **Replay**. `E-AUTH` and `Business Rejected` rows are never auto-retried and can be resent once credentials or data are fixed. Fault injection (`fault_mode`) is test-only; the Desk uses the configured retry policy directly.

## Hold and cancel

On the Work order screen:

- **Hold WO-2401** (H-1): every stock message and confirmation returns E-CLOSED until **Resume WO-2401** (RS-1).
- **Cancel WO-2401** (X-1) is refused with E-QTY while steel is out. Return the 120 kg (or what is left) first. After cancel, nothing reopens the order, and Release is refused with E-CLOSED. **Reset job** is the only way back on the stand-in.

## Daily counts and message log

- The **Counts** screen shows the current day's deduplicated totals from the persisted message log (`inbox/log.jsonl`) for `Posted`, `Business Rejected`, and `Dead` (counted once per message identity using its latest status on that day, in local time).
- **Last successful call to Jinchen** records the timezone-aware timestamp of the latest successful outbound call to Jinchen (`Sent`/`Posted` on outbound operations or `record_jinchen_call(True)`), persisted in `inbox/jinchen_status.json`. Failed calls, timeouts, exceptions, and local-only stock posts do not update it; when none has occurred, it displays `None yet`.
- The **Message log** screen displays persisted log rows (`Message ID`, `Work Order`, `Operation`, `Status`, `Code`, `Created`, `Updated`, `Response / Document`). Use the **Work order** filter (for example `WO-2401`) for an exact work-order match without modifying or deleting log rows, and click **Clear** to restore the full list.

## Clean up after a run

`inbox/in/`, `inbox/done/` and `inbox/results/` are local. Do not commit them. To start the inbox fresh, empty those three folders by hand; Copy samples only copies when `inbox/in/` holds no JSON file.

## Notification rules

The connector can generate notifications for unresolved failures and specific
order events. Notification settings are optional and use these defaults:

| Setting | Default |
|---|---:|
| Old failure threshold | 4 working hours |
| Working hours | 09:00–17:00 |
| Working days | Monday–Friday |
| E-STOCK threshold | 3 events |

### Notification triggers

- **Old unresolved failure:** Notify Support and Stores Manager after the
  configured number of working hours for failure statuses only
  (`Business Rejected`, `Technical Failed`, `Dead`). `Posted` and `Sent` are
  successful statuses, and `Queued` / `Replayed` do not generate failure
  notifications.
- **E-AMEND:** Notify Planner once for each eligible failure row.
- **Repeated E-STOCK:** Notify Stores when the configured number of distinct
  unsuppressed `E-STOCK` attempts (`event_id` if provided, or each non-replay
  `E-STOCK` attempt at a distinct log position with `replay_of < 0`) occurs for
  the same work order on the same date. Only Desk `Replay` rows
  (`replay_of >= 0`) and repeated evaluation/polling of the same log row do not
  count. Resending the same message creates a new non-replay log row and does
  count unless suppressed by a matching later `Posted` row.
- **Posted suppression:** Rows with status `Posted` do not generate
  notifications, and a matching later `Posted` row (later in log order)
  suppresses old-failure, E-AMEND, and E-STOCK notifications for that earlier
  failure. An earlier `Posted` row does not suppress a later genuine failure.

### Delivery and safety

- Notifications contain safe metadata only, with secret-like tokens in
  identifiers masked. Raw payload text and secrets are never included.
- Notification keys include record kind/operation (falling back to `attempt_id`
  when ID is empty) to prevent duplicate or colliding alerts.
- Sent notification state (`inbox/notifications_state.json`) and append-only
  JSONL mailbox (`inbox/notifications.jsonl`) persist across restarts under the
  gitignored `inbox/` directory, and are surfaced on the Desk Exceptions view.
- A notification is marked as sent only after mailbox delivery succeeds, and
  mailbox entries are also restored into `sent_keys` on restart.

### Configuration

The optional `notifications` configuration block supports:
`old_failure_working_hours`, `work_start_hour`, `work_end_hour`,
`working_weekdays`, and `estock_threshold`.

Invalid notification settings are rejected during configuration validation.
