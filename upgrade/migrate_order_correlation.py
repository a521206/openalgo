#!/usr/bin/env python3
"""
Migration: Order correlation

Adds two tables to the main database:

- order_position_bindings: the strategy a position reference was first
  reserved under, scoped by user, broker, brokerage account, and mode
- order_correlations: one client order id, reserved before the order is sent,
  and the outcome of that send

Nothing is backfilled. strategy_order_tags, its order-id uniqueness, and its
fill watermarks are not changed. The app creates the same tables at startup
through database.order_correlation_db.ensure_order_correlation_tables; this
script is that function for installs that upgrade before they restart.

This migration is idempotent - safe to run multiple times.

Usage:
    cd upgrade
    uv run migrate_order_correlation.py           # Apply migration
    uv run migrate_order_correlation.py --status  # Check status without changing anything
"""

import argparse
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# Register the app's SQLite pragmas on this process's engines, so a migration
# waits the same 15s for a write lock the running app does instead of the
# sqlite3 default of 5s (GitHub issue #1726).
import _pragmas  # noqa: F401,E402


def resolve_sqlite_path(db_url):
    """Make a relative sqlite:/// path absolute against the project root.

    Args:
        db_url: The database URL.

    Returns:
        str: The URL with any relative SQLite path made absolute.
    """
    prefix = "sqlite:///"
    if not db_url.startswith(prefix):
        return db_url
    path = db_url[len(prefix) :]
    if not path or path == ":memory:" or os.path.isabs(path):
        return db_url
    return prefix + os.path.join(PROJECT_ROOT, path)


def get_database_url():
    """The database this instance uses.

    Returns:
        str: The SQLAlchemy URL.
    """
    from dotenv import load_dotenv

    load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
    return resolve_sqlite_path(os.getenv("DATABASE_URL", "sqlite:///db/openalgo.db"))


def sqlite_file(db_url):
    """The file a sqlite URL points at, or None for any other backend.

    Args:
        db_url: The database URL.

    Returns:
        str | None: The file path.
    """
    prefix = "sqlite:///"
    if not db_url.startswith(prefix):
        return None
    path = db_url[len(prefix) :]
    return path if path and path != ":memory:" else None


def main():
    """Entry point.

    Returns:
        int: 0 on success, 1 on failure.
    """
    parser = argparse.ArgumentParser(description="Add the order correlation tables")
    parser.add_argument(
        "--status", action="store_true", help="Report what would change without changing it"
    )
    args = parser.parse_args()

    db_url = get_database_url()
    path = sqlite_file(db_url)
    if path is not None and not os.path.exists(path):
        print("No database yet. The app creates these tables on first start.")
        return 0

    # The correlation module builds its engine from DATABASE_URL at import.
    os.environ["DATABASE_URL"] = db_url
    from sqlalchemy import inspect

    from database.order_correlation_db import (
        BINDING_TABLE,
        CORRELATION_TABLE,
        engine,
        ensure_order_correlation_tables,
        tables_present,
    )
    present = tables_present()
    missing = [name for name, exists in present.items() if not exists]
    indexes = (
        {index["name"] for index in inspect(engine).get_indexes(CORRELATION_TABLE)}
        if present[CORRELATION_TABLE]
        else set()
    )
    index_missing = "uq_order_correlation_client_scope" not in indexes
    if args.status:
        print("Order correlation tables")
        print("-" * 62)
        for name in (BINDING_TABLE, CORRELATION_TABLE):
            print(f"  {name:<32} {'present' if present[name] else 'missing'}")
        print(f"  {'uq_order_correlation_client_scope':<32} {'missing' if index_missing else 'present'}")
        print(
            "Would create missing tables/index."
            if missing or index_missing
            else "Nothing to change."
        )
        return 0

    print("=" * 62)
    print("Migration: Order correlation")
    print("=" * 62)
    try:
        ensure_order_correlation_tables()
    except Exception as exc:
        print(f"  [FAIL] Could not apply the migration: {type(exc).__name__}: {exc}")
        return 1
    present = tables_present()
    still_missing = [name for name, exists in present.items() if not exists]
    if still_missing:
        print(f"  [FAIL] Still missing: {', '.join(still_missing)}")
        return 1
    for name in missing:
        print(f"  [OK] Created {name}")
    if index_missing:
        print("  [OK] Created uq_order_correlation_client_scope")
    print("-" * 62)
    print("Migration complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
