"""Describe saved RO queues and compare matched source snapshots without inventing exits."""

import hashlib
import json
from collections import Counter
from datetime import datetime, timezone

STAGES = {
    "dispatch": "Awaiting dispatch",
    "working": "Work in progress",
    "waiting": "Held / waiting",
    "closure": "Review for closure",
    "closed": "Explicitly closed",
    "unknown": "Status needs review",
}


def saved_route_rows(store_id):
    from models import RepairOrder
    return [dict(id=ro.id, ro=ro.ro_number, status=ro.status or "",
                 promise=ro.promised_time.isoformat() if ro.promised_time else None,
                 tech_id=ro.team_member_id, asm_id=ro.asm_id,
                 technician=ro.team_member.name if ro.team_member else "Unassigned",
                 advisor=ro.asm.name if ro.asm else "Unassigned")
            for ro in RepairOrder.query.filter_by(store_id=store_id).all()]


def stage_for_status(value):
    status = " ".join((value or "").upper().replace(".", "").replace("-", " ").split())
    if status == "CLOSED":
        return "closed"
    if status in {"READY TO POST", "ALL LAB POSTED", "ALL LABOR POSTED", "PRE INVOICED"}:
        return "closure"
    if "HOLD" in status.split() or status in {"VEH DISABLED", "VEHICLE DISABLED"}:
        return "waiting"
    if status in {"OPENED", "PREASSIGNED", "DISPATCH"}:
        return "dispatch"
    if status == "WORKING":
        return "working"
    return "unknown"


def queue_review(rows, now):
    """Inventory is saved application state, not a measured event history."""
    rows = [dict(row) for row in rows]
    counts = Counter(stage_for_status(row["status"]) for row in rows)
    payload = [{k: row.get(k) for k in ("id", "ro", "status", "promise", "tech_id", "asm_id")}
               for row in sorted(rows, key=lambda item: item["id"])]
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    open_rows = []
    for row in rows:
        row["stage"] = stage_for_status(row["status"])
        if row["stage"] == "closed":
            continue
        promise = datetime.fromisoformat(row["promise"]) if row.get("promise") else None
        row["past_promise"] = bool(promise and promise < now)
        row["check"] = (
            "Confirm work and paperwork are complete; resolve what prevents closure."
            if row["stage"] == "closure" else
            "Verify the customer promise and agree on the next update." if row["past_promise"] else
            "Identify the exact hold, the next action, and who can resolve it." if row["stage"] == "waiting" else
            "Confirm the appropriate technician and when this job can start." if row["stage"] == "dispatch" else
            "Confirm the actual repair stage and the next handoff."
        )
        open_rows.append(row)
    priority = {"closure": 0, "waiting": 2, "dispatch": 3, "unknown": 4, "working": 5}
    open_rows.sort(key=lambda row: (1 if row["past_promise"] and row["stage"] != "closure"
                                    else priority[row["stage"]], row["promise"] or "9999", row["ro"]))
    return dict(counts={key: counts[key] for key in STAGES}, rows=open_rows,
                open_count=len(open_rows), past_promises=sum(row["past_promise"] for row in open_rows),
                missing_promises=sum(not row.get("promise") for row in open_rows),
                fingerprint=fingerprint)


def compare_snapshots(previous, current, store_id):
    """Count observed state changes only across explicitly matched full-WIP extracts.

    Missing rows stay unresolved. Newly observed rows are not asserted to be new
    arrivals. Booked labor, physical completion, closure and posted gross are separate.
    """
    indexed = []
    dates = []
    for snapshot in (previous, current):
        if snapshot.get("store_id") != store_id:
            raise ValueError("Snapshot store does not match the signed-in store.")
        if snapshot.get("population") != "full_wip" or snapshot.get("complete") is not True:
            raise ValueError("Compare complete full-WIP snapshots with the same filters.")
        if not snapshot.get("source_reference") or not snapshot.get("scope_key"):
            raise ValueError("Each snapshot needs a source reference and filter scope.")
        when = datetime.fromisoformat(snapshot["as_of"])
        if when.tzinfo is None or when.utcoffset() is None:
            raise ValueError("Snapshot cutoffs need explicit time zones.")
        dates.append(when.astimezone(timezone.utc))
        rows = {}
        for row in snapshot["rows"]:
            ro = row.get("ro")
            if not isinstance(ro, str) or not ro.strip() or ro in rows or not row.get("status"):
                raise ValueError("Snapshot repair orders need unique identifiers and explicit statuses.")
            rows[ro] = row
        indexed.append(rows)
    if previous["scope_key"] != current["scope_key"] or dates[1] <= dates[0]:
        raise ValueError("Snapshots need identical filters and increasing cutoffs.")
    before, after = indexed
    closed = lambda row: stage_for_status(row["status"]) == "closed"
    prior_open = {ro for ro, row in before.items() if not closed(row)}
    current_open = {ro for ro, row in after.items() if not closed(row)}
    newly_observed = current_open - before.keys()
    reopened = {ro for ro in current_open & before.keys() if closed(before[ro])}
    explicit_closures = {ro for ro in prior_open & after.keys() if closed(after[ro])}
    missing = prior_open - after.keys()
    carryover = prior_open & current_open
    bridge = len(prior_open) + len(newly_observed) + len(reopened) - len(explicit_closures) - len(missing)
    assert bridge == len(current_open)
    return dict(previous_as_of=previous["as_of"], current_as_of=current["as_of"],
                references=[previous["source_reference"], current["source_reference"]],
                beginning_open=len(prior_open), ending_open=len(current_open),
                newly_observed=sorted(newly_observed), reopened=sorted(reopened),
                explicit_closures=sorted(explicit_closures), missing=sorted(missing), carryover=sorted(carryover),
                stage_changes=[dict(ro=ro, before=before[ro]["status"], after=after[ro]["status"])
                               for ro in sorted(before.keys() & after.keys())
                               if before[ro]["status"] != after[ro]["status"]])
