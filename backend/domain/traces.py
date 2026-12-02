"""Immutable probe capture preserves exactly what was graded."""
from fastapi import APIRouter, Depends
from psycopg.types.json import Jsonb

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain.batches import get_batch
from domain.contracts import TraceIn
from domain.features import extract

router = APIRouter(tags=["Probe trace"])
FIELDS = """
batch_code,probe_slot,revision,probe_file,first_crack_seconds,drop_seconds,drop_celsius,development_percent,
final_rise_celsius_per_min,mean_exhaust_celsius,points,recorded_at,superseded_at
"""


def current_traces(conn, code: str, *, lock=False):
    """Every probe slot that has not been superseded, ordered by slot."""
    return conn.execute(f"""
        SELECT {FIELDS},recorded_by FROM roast_traces
        WHERE batch_code=%s AND superseded_at IS NULL ORDER BY probe_slot
        {"FOR UPDATE" if lock else ""}
        """, (code,)).fetchall()


def seal_new_trace(conn, code, body: TraceIn, actor_id, slot: int):
    """Insert the next revision of a probe slot. Callers archive the live row first."""
    measurements = extract(body)
    revision = conn.execute("""
        SELECT coalesce(max(revision),0) AS revision FROM roast_traces
        WHERE batch_code=%s AND probe_slot=%s
        """, (code, slot)).fetchone()["revision"]
    return conn.execute(f"""
        INSERT INTO roast_traces(
            batch_code,probe_slot,revision,probe_file,first_crack_seconds,drop_seconds,drop_celsius,
            development_percent,final_rise_celsius_per_min,mean_exhaust_celsius,points,recorded_by
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING {FIELDS}
        """, (code, slot, revision + 1, body.probe_file, body.first_crack_seconds, *measurements.row(),
              Jsonb([point.model_dump() for point in body.points]), actor_id),
    ).fetchone()


def archive_live_trace(conn, code: str, slot: int):
    """Keep the superseded capture on file instead of overwriting it."""
    conn.execute("""
        UPDATE roast_traces SET superseded_at=now()
        WHERE batch_code=%s AND probe_slot=%s AND superseded_at IS NULL
        """, (code, slot))


def supplement_trace(conn, code, body: TraceIn, actor_id, slot: int):
    """Record a curve recovered from a probe. The original stays archived, never
    overwritten. Works before and after sealing, but never once a score is sealed."""
    batch = get_batch(conn, code, lock=True)
    if slot not in (1, 2) or slot > batch["probe_count"]:
        raise DomainError(404, "This roast does not carry that probe")
    if conn.execute("SELECT 1 FROM roast_scores WHERE batch_code=%s AND sealed", (code,)).fetchone():
        raise DomainError(409, "The roast score is already sealed")
    archive_live_trace(conn, code, slot)
    return seal_new_trace(conn, code, body, actor_id, slot)


@router.get("/roasts/{code}/trace")
def read_trace(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        rows = current_traces(conn, code)
        if not rows:
            raise DomainError(404, "Probe trace not recorded")
        for row in rows:
            row.pop("recorded_by")
        return rows[0] if len(rows) == 1 else {"batch_code": code, "traces": rows}


@router.get("/roasts/{code}/trace/{slot}/history")
def trace_history(code: str, slot: int, _actor=Depends(allow())):
    """Every revision ever captured for a probe, newest first, originals included."""
    with transaction() as conn:
        get_batch(conn, code)
        rows = conn.execute(f"""
            SELECT {FIELDS},recorded_by FROM roast_traces
            WHERE batch_code=%s AND probe_slot=%s ORDER BY revision DESC
            """, (code, slot)).fetchall()
        if not rows:
            raise DomainError(404, "Probe trace not recorded")
        for row in rows:
            row.pop("recorded_by")
        return {"batch_code": code, "probe_slot": slot, "revisions": rows}


@router.post("/roasts/{code}/trace", status_code=201)
def seal_trace(code: str, body: TraceIn, actor=Depends(allow("operator", "admin"))):
    """Seal the first curve for probe one. A second curve goes through supplement."""
    with transaction() as conn:
        get_batch(conn, code, lock=True)
        if conn.execute(
            "SELECT 1 FROM roast_traces WHERE batch_code=%s AND probe_slot=1", (code,)
        ).fetchone():
            raise DomainError(409, "A sealed probe trace already exists for this roast")
        return seal_new_trace(conn, code, body, actor["id"], slot=1)


@router.post("/roasts/{code}/trace/{slot}", status_code=201)
def supplement(code: str, slot: int, body: TraceIn, actor=Depends(allow("operator", "admin"))):
    """Add the recovered second curve, or replace a slot before the score seals."""
    with transaction() as conn:
        return supplement_trace(conn, code, body, actor["id"], slot)
