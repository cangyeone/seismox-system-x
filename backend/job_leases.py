"""Database-fenced scientific leases; a stale worker cannot publish catalog changes."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os
import socket
import uuid
from .adapters.database import dialect
from .config import settings
from .db import connect, now


class LeaseLost(RuntimeError):
    pass


@dataclass(frozen=True)
class Claim:
    job_id: str
    owner: str
    token: str


current_claim = ContextVar("scientific_claim", default=None)


def identity():
    return (
        settings.worker_id
        or f"{settings.node_id}:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    )


def fence(con, claim=None):
    claim = claim or current_claim.get()
    if claim is None:
        return
    backend = dialect(con)
    if not backend.distributed:
        backend.lock(con, "job-lease")
    lock = " FOR UPDATE OF jobs,job_claims" if backend.distributed else ""
    row = con.execute(
        "SELECT jobs.status,job_claims.token,job_claims.expires_at FROM jobs JOIN job_claims ON job_claims.job_id=jobs.id WHERE jobs.id=?"
        + lock,
        (claim.job_id,),
    ).fetchone()
    if (
        not row
        or row["status"] != "running"
        or row["token"] != claim.token
        or row["expires_at"] <= backend.clock(con)
    ):
        raise LeaseLost("Scientific lease lost; refusing stale output")


@contextmanager
def bind(claim):
    token = current_claim.set(claim)
    try:
        yield
    finally:
        current_claim.reset(token)


def workdir(job_id):
    claim = current_claim.get()
    root = settings.data_dir / "runs" / job_id
    return root / claim.token if claim else root


def recover_expired(con):
    backend = dialect(con)
    stamp = backend.clock(con)
    if not backend.distributed:
        backend.lock(con, "job-lease")
    rows = con.execute(
        """SELECT jobs.id,jobs.kind,job_claims.attempts FROM jobs
        JOIN job_claims ON job_claims.job_id=jobs.id
        WHERE jobs.status='running' AND job_claims.expires_at<=?
        ORDER BY jobs.created_at LIMIT 100"""
        + backend.claim_clause(("jobs", "job_claims")),
        (stamp,),
    ).fetchall()
    for row in rows:
        retry = (
            row["kind"] in {"detect", "magnitude", "quality"}
            and row["attempts"] is not None
            and row["attempts"] < settings.worker_max_attempts
        )
        con.execute(
            "UPDATE jobs SET status=?,error=?,updated_at=? WHERE id=?",
            (
                "queued" if retry else "failed",
                "工作租约过期；幂等科学任务重试"
                if retry
                else "工作租约过期；保留现场，请人工重试",
                now(),
                row["id"],
            ),
        )
    return len(rows)


def claim_next(owner, kinds=None):
    if kinds is not None and (
        not kinds or set(kinds) - {"detect", "relocate", "magnitude", "sync", "quality", "refine", "dataset", "train"}
    ):
        raise ValueError("Unknown scientific task kind")
    with connect() as con:
        backend = dialect(con)
        if not backend.distributed:
            backend.lock(con, "job-lease")
        recover_expired(con)
        row = con.execute(
            "SELECT * FROM jobs WHERE status='queued'"
            + (" AND kind IN (" + ",".join("?" for _ in kinds) + ")" if kinds else "")
            + " ORDER BY created_at,id LIMIT 1"
            + backend.claim_clause(),
            tuple(kinds or ()),
        ).fetchone()
        if not row:
            return None
        job = dict(row)
        claim = Claim(job["id"], owner, uuid.uuid4().hex)
        stamp = backend.clock(con)
        con.execute(
            """INSERT INTO job_claims(job_id,owner,token,expires_at,heartbeat) VALUES (?,?,?,?,?)
            ON CONFLICT(job_id) DO UPDATE SET owner=excluded.owner,token=excluded.token,
            expires_at=excluded.expires_at,heartbeat=excluded.heartbeat,attempts=job_claims.attempts+1""",
            (
                claim.job_id,
                claim.owner,
                claim.token,
                stamp + settings.worker_lease_seconds,
                stamp,
            ),
        )
        con.execute(
            "UPDATE jobs SET status='running',error=NULL,progress='',updated_at=? WHERE id=?",
            (now(), claim.job_id),
        )
    return job, claim


def renew(claim):
    with connect(timeout=3) as con:
        stamp = dialect(con).clock(con)
        changed = con.execute(
            "UPDATE job_claims SET heartbeat=?,expires_at=? WHERE job_id=? AND token=? AND expires_at>?",
            (
                stamp,
                stamp + settings.worker_lease_seconds,
                claim.job_id,
                claim.token,
                stamp,
            ),
        ).rowcount
        if changed != 1:
            raise LeaseLost("Cannot renew an expired or replaced job lease")
