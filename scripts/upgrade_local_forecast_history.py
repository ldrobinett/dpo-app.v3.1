"""Install only the additive financial evidence table in an existing SQLite pilot.

Run with the pilot's Python after stopping the server. No database creation,
deletion, or Alembic stamping. A consistent SQLite backup precedes the upgrade.
"""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import URL
from models import FinancialPeriodEvidence

TABLE = FinancialPeriodEvidence.__table__


def install(path, expected_store):
    path = Path(path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Choose an existing pilot SQLite database.")
    with path.open("rb") as file:
        if file.read(16) != b"SQLite format 3\x00":
            raise ValueError("Not an initialized SQLite database.")
    source = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
    try:
        existing = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"managed_store", "financial_forecast", "store_forecast_inputs", "daily_metrics", "user"} <= existing:
            raise ValueError("This is not the initialized V5 pilot database. No changes made.")
        names = [r[0] for r in source.execute("SELECT name FROM managed_store")]
        if not any(str(name).strip().casefold() == expected_store.strip().casefold() for name in names):
            raise ValueError("Expected store not found. Existing stores: " + ", ".join(map(str, names)))
        engine = create_engine(URL.create("sqlite", database=str(path)))
        try:
            if TABLE.name in existing:
                inspector = inspect(engine)
                expected = {c.name for c in TABLE.columns}
                if {c["name"] for c in inspector.get_columns(TABLE.name)} != expected or not any(
                    c["column_names"] == ["store_id", "year", "month", "kind", "revision"]
                    for c in inspector.get_unique_constraints(TABLE.name)
                ):
                    raise ValueError("Existing evidence table has unexpected schema. No changes made.")
                print("Financial period evidence table already installed.")
                return
            backup = path.with_name(path.name + ".before-forecast-history-" +
                                    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".bak")
            # Exclusive creation protects against accidental replacement.
            with backup.open("xb"):
                pass
            target = sqlite3.connect(backup)
            try:
                source.backup(target)
            finally:
                target.close()
            print(f"Backup saved: {backup}")
            TABLE.create(engine)
            print(f"Installed {TABLE.name} for {expected_store} in {path}")
        finally:
            engine.dispose()
    finally:
        source.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--expect-store", required=True)
    args = parser.parse_args()
    try:
        install(args.database, args.expect_store)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise SystemExit(str(exc))
