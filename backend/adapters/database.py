"""SQL dialect differences stay here; qmark SQL and transaction ownership stay shared."""

import time
from ..config import settings


class SQLiteDatabase:
    name = "sqlite"
    distributed = False

    def connect(self, *, timeout=30):
        from ..db import _connection

        return _connection(timeout=timeout)

    def lock(self, transaction, name):
        if not transaction.in_transaction:
            transaction.execute("BEGIN IMMEDIATE")

    def clock(self, transaction):
        return time.time()

    def claim_clause(self, tables=("jobs",)):
        return ""


class PostgreSQLDatabase:
    name = "postgresql"
    distributed = True

    def connect(self, *, timeout=30):
        from ..postgres import connection

        return connection(timeout=timeout)

    def lock(self, transaction, name):
        transaction.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(?,0))", (name,)
        )

    def clock(self, transaction):
        # Lease expiry is judged by the database clock, never a worker host's clock.
        return float(
            transaction.execute(
                "SELECT extract(epoch FROM clock_timestamp())"
            ).fetchone()[0]
        )

    def claim_clause(self, tables=("jobs",)):
        if not set(tables) <= {"jobs", "job_claims"}:
            raise ValueError("Unsupported queue locking target")
        return " FOR UPDATE OF " + ",".join(tables) + " SKIP LOCKED"


def database():
    return PostgreSQLDatabase() if settings.database_url else SQLiteDatabase()


def dialect(transaction):
    return (
        PostgreSQLDatabase()
        if getattr(transaction, "postgres", False)
        else SQLiteDatabase()
    )
