"""Stage one durable scoring job per sealed roast and expose its provenance."""
from hashlib import sha256
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from psycopg.types.json import Jsonb

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from core.jobs import enqueue
from domain.batches import get_batch
from domain.classifier import MIN_SAMPLE_DAYS, train_and_grade
from domain.features import from_record
from domain.reference import prior_samples
from domain.traces import current_traces

router = APIRouter(tags=["Roast grading"])
ROASTERY_ZONE = ZoneInfo("Asia/Shanghai")
SCORE_FIELDS = ("batch_code,job_id,predicted_class,confidence,balanced_accuracy,evidence,"
                "probe_count,review_required,sealed,pairing_key,scored_at")


def read_score(conn, code: str):
    row = conn.execute(f"SELECT {SCORE_FIELDS} FROM roast_scores WHERE batch_code=%s", (code,)).fetchone()
    if row is None:
        raise DomainError(404, "A finished score is required")
    return row


def training_set(conn, batch):
    day = batch["roasted_at"].astimezone(ROASTERY_ZONE).date()
    return prior_samples(conn, batch["blend_code"], batch["roaster"], day)


def pairing_key(traces) -> str:
    """Identify the exact probe pairing a score was computed from, so a curve
    recovered later starts a fresh pairing and never reuses an old result."""
    material = "|".join(f"{row['probe_slot']}:{row['revision']}" for row in traces)
    return sha256(material.encode()).hexdigest()


def ready_traces(conn, batch):
    traces = current_traces(conn, batch["code"])
    if len(traces) < batch["probe_count"]:
        raise DomainError(409, "Both probe curves are required before a dual roast is graded")
    return traces


@router.post("/roasts/{code}/grade", status_code=202)
def request_grade(code: str, _actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        batch = get_batch(conn, code, lock=True)
        traces = ready_traces(conn, batch)
        key = pairing_key(traces)
        sealed = conn.execute(
            "SELECT 1 FROM roast_scores WHERE batch_code=%s AND sealed", (code,)
        ).fetchone()
        if sealed:
            raise DomainError(409, "This roast already has a sealed model score")
        # A job that failed before writing left no row, so it may be retried. A pairing
        # that already emitted a verdict (sealed or review) must not emit again.
        scored = conn.execute(
            "SELECT 1 FROM roast_scores WHERE batch_code=%s AND pairing_key=%s", (code, key)
        ).fetchone()
        if scored:
            raise DomainError(409, "This probe pairing already has a verdict; supplement a curve to regrade")
        queued = conn.execute("""
            SELECT id,kind,status FROM jobs WHERE kind='roast_profile'
            AND payload->>'batch_code'=%s AND payload->>'pairing_key'=%s AND status='queued'
            """, (code, key)).fetchone()
        if queued:
            return queued
        samples = training_set(conn, batch)
        if len({row["roast_day"] for row in samples}) < MIN_SAMPLE_DAYS:
            raise DomainError(409, "No sufficient prior roast days for this recipe and drum")
        return enqueue(conn, "roast_profile", {"batch_code": code, "pairing_key": key})


@router.get("/roasts/{code}/score")
def grade_detail(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return read_score(conn, code)


def run_grade(conn, code: str, enqueued_key: str):
    # Supplement and seal race on the same batch lock; whichever commits first wins.
    # If a supplement landed before this seal committed, the curves on file are the
    # new pairing, so the seal is computed from those and the stale result is never
    # written. A competing supplement then finds the sealed row and is refused.
    batch = get_batch(conn, code, lock=True)
    traces = ready_traces(conn, batch)
    key = pairing_key(traces)
    job = conn.execute("""
        SELECT id FROM jobs WHERE kind='roast_profile' AND payload->>'batch_code'=%s
        AND payload->>'pairing_key'=%s AND status='queued'
        """, (code, enqueued_key)).fetchone()
    existing = conn.execute(
        f"SELECT {SCORE_FIELDS} FROM roast_scores WHERE batch_code=%s", (code,)
    ).fetchone()
    if existing is not None and (existing["sealed"] or existing["pairing_key"] == key):
        # Already sealed or this exact pairing already scored: never emit a duplicate.
        return {"batch_code": code, "pairing_key": key, "duplicate": True,
                "predicted_class": existing["predicted_class"], "confidence": existing["confidence"],
                "review_required": existing["review_required"]}
    result = train_and_grade(training_set(conn, batch), [from_record(trace) for trace in traces])
    conn.execute("""
        INSERT INTO roast_scores(batch_code,job_id,predicted_class,confidence,balanced_accuracy,evidence,
            probe_count,review_required,sealed,pairing_key)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (batch_code) DO UPDATE SET
            job_id=EXCLUDED.job_id, predicted_class=EXCLUDED.predicted_class,
            confidence=EXCLUDED.confidence, balanced_accuracy=EXCLUDED.balanced_accuracy,
            evidence=EXCLUDED.evidence, probe_count=EXCLUDED.probe_count,
            review_required=EXCLUDED.review_required, sealed=EXCLUDED.sealed,
            pairing_key=EXCLUDED.pairing_key, scored_at=now()
        WHERE NOT roast_scores.sealed
        """, (code, job["id"], result["predicted_class"], result["confidence"],
              result["balanced_accuracy"], Jsonb(result["evidence"]), len(traces),
              result["review_required"], not result["review_required"], key),
    )
    return {"batch_code": code, "pairing_key": key, **result}
