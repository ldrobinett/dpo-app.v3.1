"""Reviewed daily report snapshots for an isolated local store pilot."""
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
import sqlite3

METRICS = {
    "posted_gross": "Posted gross",
    "posted_ros": "Posted RO count",
    "open_ros": "Open RO count",
    "open_gross": "Gross in open work",
}


def validate_snapshot(row, store_id):
    if row.get("store_id") != store_id:
        raise ValueError("The source snapshot belongs to a different store.")
    day = date.fromisoformat(row["business_date"])
    cutoff = datetime.fromisoformat(row["as_of"])
    if cutoff.tzinfo is None or cutoff.utcoffset() is None or cutoff.date() < day:
        raise ValueError("Use a known source cutoff with a time zone, on or after the business date.")
    if row["posted_basis"] not in {"daily", "mtd"}:
        raise ValueError("Identify daily posted results or an MTD snapshot.")
    if row["open_gross_basis"] not in {"actual_cost", "estimated_margin"}:
        raise ValueError("Identify actual recorded open-work gross or a margin-based estimate.")
    for name in ["scope_key", "posted_source", "wip_source", "valuation_reference"]:
        if not str(row.get(name, "")).strip():
            raise ValueError("Record the population, posted source, WIP source, and valuation reference.")
    for name in METRICS:
        value = row.get(name)
        if value is None or str(value).strip() == "":
            raise ValueError("Missing figures must be supplied; an explicit zero is valid.")
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            raise ValueError("Enter finite numeric figures.") from None
        if not number.is_finite() or abs(number) > Decimal("1000000000000"):
            raise ValueError("Enter finite numeric figures within the supported range.")
        if name.endswith("ros") and (number < 0 or number != number.to_integral_value()):
            raise ValueError("RO counts must be nonnegative whole numbers.")


def compare_daily(previous, current, store_id):
    for row in [previous, current]:
        validate_snapshot(row, store_id)
    if date.fromisoformat(current["business_date"]) - date.fromisoformat(previous["business_date"]) != timedelta(days=1):
        raise ValueError("Day-over-day comparison needs consecutive business dates. Missing dates are not zero days.")
    if datetime.fromisoformat(current["as_of"]) <= datetime.fromisoformat(previous["as_of"]):
        raise ValueError("Source cutoffs must increase.")
    for key in ["scope_key", "posted_basis", "open_gross_basis"]:
        if previous[key] != current[key]:
            raise ValueError("Match the population, posted-result basis and open-gross valuation basis.")
    if current["posted_basis"] == "mtd" and current["business_date"][:7] != previous["business_date"][:7]:
        raise ValueError("MTD snapshot changes cannot cross a month boundary.")
    metrics = []
    for key, label in METRICS.items():
        before, after = Decimal(str(previous[key])), Decimal(str(current[key]))
        metrics.append(dict(key=key, label=label, previous=before, current=after, change=after-before,
                            percent=(after-before)/abs(before)*100 if before else None,
                            count=key.endswith("ros")))
    return dict(previous=previous, current=current, metrics=metrics,
                posted_basis=current["posted_basis"], estimated=current["open_gross_basis"] == "estimated_margin",
                valuation_changed=previous["valuation_reference"] != current["valuation_reference"])


@contextmanager
def daily_records(database):
    path = Path(database).with_suffix(".throughput.sqlite")
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("""CREATE TABLE IF NOT EXISTS daily_review_snapshots (
          id INTEGER PRIMARY KEY, store_id INTEGER NOT NULL, business_date TEXT NOT NULL,
          as_of TEXT NOT NULL, scope_key TEXT NOT NULL, posted_basis TEXT NOT NULL,
          open_gross_basis TEXT NOT NULL, posted_gross TEXT NOT NULL, posted_ros TEXT NOT NULL,
          open_ros TEXT NOT NULL, open_gross TEXT NOT NULL, posted_source TEXT NOT NULL,
          wip_source TEXT NOT NULL, valuation_reference TEXT NOT NULL, entered_by TEXT NOT NULL,
          entered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        yield connection


def record_snapshot(connection, row, store_id, entered_by):
    validate_snapshot(row, store_id)
    keys = ["store_id", "business_date", "as_of", "scope_key", "posted_basis", "open_gross_basis",
            *METRICS, "posted_source", "wip_source", "valuation_reference"]
    values = [str(row[key]).strip() for key in keys] + [entered_by]
    # Preserve revisions as separate records; repeat submissions add no duplicate.
    where = " AND ".join(f"{key} = ?" for key in keys)
    prior = connection.execute(f"SELECT id FROM daily_review_snapshots WHERE {where}", values[:-1]).fetchone()
    if prior:
        return prior["id"]
    cursor = connection.execute(
        f"INSERT INTO daily_review_snapshots ({','.join(keys)},entered_by) VALUES ({','.join('?' for _ in values)})", values)
    return cursor.lastrowid


def latest_comparable(connection, store_id, scope=None):
    # No client-selected store ID. A scope may select an existing population for this store.
    rows = [dict(row) for row in connection.execute(
        "SELECT * FROM daily_review_snapshots WHERE store_id = ? ORDER BY business_date DESC, id DESC", (store_id,))]
    if scope:
        rows = [row for row in rows if row["scope_key"] == scope]
    if not rows:
        return None, None
    current = rows[0]
    prior_day = (date.fromisoformat(current["business_date"]) - timedelta(days=1)).isoformat()
    previous = next((row for row in rows if row["business_date"] == prior_day
                     and all(row[key] == current[key] for key in ["scope_key", "posted_basis", "open_gross_basis"])), None)
    return previous, current
