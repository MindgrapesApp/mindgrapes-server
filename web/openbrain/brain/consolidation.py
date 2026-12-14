# ABOUTME: pg_cron consolidation bridge (the run_consolidation worker process).
# ABOUTME: handle_notification runs extraction for one in_progress experience and writes claims.

import json
import logging
import time

import psycopg
from django.db import connections, transaction

from openbrain.brain.db import brain_cursor, dictfetchall, to_vector_literal
from openbrain.brain.embeddings import embed_query
from openbrain.brain.extraction.claims import extract_claims
from openbrain.brain.services.claim_validity import (
    lock_claim_validity,
    reconcile_claim_validity,
)
from openbrain.brain.services.claim_writer import (
    load_experience_bindings,
    new_accumulator,
    write_claim_for_experience,
)

# Retry policy is split between SQL and Python by design:
#   - init/05-consolidation.sql owns the eligibility windows (5/30-min backoff,
#     15-min stale recovery) and increments consolidation_attempts before it
#     NOTIFYs, so by the time we see a row the failing attempt is already counted.
#   - This module owns only the terminal decision after an extraction fails:
#     leave the row 'pending' (a later cron tick retries it) or mark it 'failed'.
# MAX_CONSOLIDATION_ATTEMPTS must match c_max_attempts in the SQL proc.
CONSOLIDATION_CHANNEL = "brain_consolidate"
MAX_CONSOLIDATION_ATTEMPTS = 3
# v2 (#11) is the first prompt that carries the excluded-predicate families.
# Bump this with every behavior-changing prompt edit — it is what lets a backfill
# tell v1 claims apart from v2 ones.
# v4 (#129) reviews extracted entity names with spaCy before binding, so v4
# claims can differ from v3 ones on the same experience even with the same prompt.
CONSOLIDATION_EXTRACTED_BY = "anthropic/claude-haiku-4.5-consolidation-v4"
# Claims written when the spaCy review did not run (no reviewer, or it raised)
# carry this suffix, so they can be found and reprocessed without the logs.
UNREVIEWED_SUFFIX = "-unreviewed"
CONSOLIDATION_UNREVIEWED_EXTRACTED_BY = CONSOLIDATION_EXTRACTED_BY + UNREVIEWED_SUFFIX


def decide_after_failure(
    current_attempts: int, max_attempts: int = MAX_CONSOLIDATION_ATTEMPTS
) -> str:
    """Decide whether a failed extraction leaves the row 'pending' or 'failed'.

    The SQL proc has already incremented attempts before notifying, so
    ``current_attempts`` is the attempt that just failed. Returns 'failed' once
    the budget is exhausted, else 'pending' (the next eligible cron tick retries).
    """
    return "failed" if current_attempts >= max_attempts else "pending"


_logger = logging.getLogger(__name__)

_FETCH_INPROGRESS_SQL = """
    select id::text                 as id,
           content,
           captured_at,
           embedding::text          as embedding,
           consolidation_attempts   as attempts
      from brain.experiences
     where id = %s::uuid
       and consolidation_status = 'in_progress'
"""

# Only fills a vector the capture could not write (#74); never overwrites one.
FILL_EMBEDDING_SQL = """
    update brain.experiences
       set embedding = %s::vector
     where id = %s::uuid
       and embedding is null
"""

_SET_STATUS_SQL = """
    update brain.experiences
       set consolidation_status = %s::brain.consolidation_status
     where id = %s::uuid
"""


def default_consolidation_extractor(*, experience_id, content, captured_at) -> dict:
    """Production extractor: Slice B's claim extractor; ignores experience_id.

    Injectable as a seam — tests pass their
    own callable so they never hit OpenRouter.
    """
    return extract_claims(content=content, captured_at=captured_at)


def _set_status(experience_id: str, status: str, logger) -> None:
    # Best-effort: runs OUTSIDE any rolled-
    # back write txn so the terminal status still lands even if the claim write
    # was what failed.
    try:
        with brain_cursor() as cursor:
            cursor.execute(_SET_STATUS_SQL, [status, experience_id])
    except Exception as err:  # noqa: BLE001 — last-ditch; we can only log.
        logger.error(
            "consolidation: %s also failed to record %s -> %s",
            experience_id,
            status,
            err,
        )


def handle_notification(
    experience_id: str,
    *,
    extract,
    max_attempts: int = MAX_CONSOLIDATION_ATTEMPTS,
    extracted_by: str = CONSOLIDATION_EXTRACTED_BY,
    logger=None,
    review=None,
    embed=None,
) -> dict:
    """Handle one consolidation notification for ``experience_id``.

    Loads the in_progress row, runs ``extract`` against it, and on success writes
    its claims + claim_sources and flips the row to 'complete'. On extraction or
    write failure, applies decide_after_failure to leave the row 'pending' (a
    later cron tick retries) or 'failed'. Returns an outcome dict for the log.
    Safe to call directly from tests; the listen loop just fans ids into here.

    A row captured during an embeddings outage has no vector (#74). ``embed``
    (default: the configured embed_query) fills it in first, because claim
    writing uses the experience embedding; an embed failure is a failed attempt
    like any other, so claims never complete on a row still missing its vector.
    """
    logger = logger or _logger
    embed = embed or embed_query

    with brain_cursor() as cursor:
        cursor.execute(_FETCH_INPROGRESS_SQL, [experience_id])
        rows = dictfetchall(cursor)
    if not rows:
        # Lost the race to another worker (already complete/failed/pending) or
        # the SP rolled back. Either way: nothing to do.
        return {
            "experience_id": experience_id,
            "status": "skipped",
            "reason": "not_in_progress",
        }
    row = rows[0]
    attempts = row["attempts"]

    if row["embedding"] is None:
        try:
            vector = to_vector_literal(embed(row["content"]))
            with brain_cursor() as cursor:
                cursor.execute(FILL_EMBEDDING_SQL, [vector, row["id"]])
            row["embedding"] = vector
        except Exception as err:  # noqa: BLE001 — any embed failure is a retry.
            next_status = decide_after_failure(attempts, max_attempts)
            _set_status(experience_id, next_status, logger)
            logger.warning(
                "consolidation: %s attempt=%s embed failed -> %s (%s)",
                experience_id,
                attempts,
                next_status,
                err,
            )
            return {
                "experience_id": experience_id,
                "status": next_status,
                "attempts": attempts,
                "error": str(err),
            }

    try:
        extracted = extract(
            experience_id=row["id"],
            content=row["content"],
            captured_at=row["captured_at"],
        )
    except Exception as err:  # noqa: BLE001 — any extractor failure is a retry.
        next_status = decide_after_failure(attempts, max_attempts)
        _set_status(experience_id, next_status, logger)
        logger.warning(
            "consolidation: %s attempt=%s extract failed -> %s (%s)",
            experience_id,
            attempts,
            next_status,
            err,
        )
        return {
            "experience_id": experience_id,
            "status": next_status,
            "attempts": attempts,
            "error": str(err),
        }

    review_surface = None
    spacy_ms = 0.0
    if review is not None:
        started = time.perf_counter()
        try:
            review_surface = review(row["content"])
        except Exception as err:  # noqa: BLE001 — review is advisory; never fail the row.
            logger.warning(
                "consolidation: %s surface review unavailable, continuing without (%s)",
                experience_id,
                type(err).__name__,
            )
        spacy_ms = (time.perf_counter() - started) * 1000

    if review_surface is None:
        extracted_by += UNREVIEWED_SUFFIX
    acc = new_accumulator()
    acc["spacy_ms"] = round(spacy_ms)
    try:
        with transaction.atomic(), brain_cursor() as cursor:
            lock_claim_validity(cursor)
            # What the capture already resolved wins over re-resolving the surfaces
            # the extractor emitted (#73).
            bindings = load_experience_bindings(cursor, row["id"])
            for claim in extracted["claims"]:
                write_claim_for_experience(
                    cursor,
                    row["id"],
                    row["embedding"],
                    claim,
                    extracted_by,
                    acc,
                    bindings,
                    review_surface,
                )
            reconcile_claim_validity(cursor)
            cursor.execute(_SET_STATUS_SQL, ["complete", row["id"]])
    except Exception as err:  # noqa: BLE001 — a failed write is also a retry.
        next_status = decide_after_failure(attempts, max_attempts)
        _set_status(experience_id, next_status, logger)
        logger.error(
            "consolidation: %s attempt=%s write failed -> %s (%s)",
            experience_id,
            attempts,
            next_status,
            err,
        )
        return {
            "experience_id": experience_id,
            "status": next_status,
            "attempts": attempts,
            "error": str(err),
        }

    logger.info(
        "consolidation: %s attempt=%s complete claims=%s skipped_self=%s skipped_code=%s "
        "queued=%s "
        "surfaces_repaired=%s surfaces_dropped=%s surfaces_flagged=%s "
        "claims_skipped_surface=%s open_loops_detected=%s spacy_ms=%s",
        experience_id,
        attempts,
        acc["claims_inserted"],
        acc["claims_skipped_self"],
        acc["claims_skipped_code"],
        acc["provisional_binds_queued"],
        acc["surfaces_repaired"],
        acc["surfaces_dropped"],
        acc["surfaces_flagged"],
        acc["claims_skipped_surface"],
        acc["open_loops_detected"],
        acc["spacy_ms"],
    )
    return {
        "experience_id": experience_id,
        "status": "complete",
        "attempts": attempts,
        "claims_inserted": acc["claims_inserted"],
        "claim_sources_inserted": acc["claim_sources_inserted"],
        "claims_skipped_self": acc["claims_skipped_self"],
        "claims_skipped_code": acc["claims_skipped_code"],
        "provisional_binds_queued": acc["provisional_binds_queued"],
        "surfaces_repaired": acc["surfaces_repaired"],
        "surfaces_dropped": acc["surfaces_dropped"],
        "surfaces_flagged": acc["surfaces_flagged"],
        "claims_skipped_surface": acc["claims_skipped_surface"],
        "open_loops_detected": acc["open_loops_detected"],
        "spacy_ms": acc["spacy_ms"],
    }


def open_listen_connection() -> psycopg.Connection:
    """Open a DEDICATED autocommit psycopg connection for LISTEN.

    Not Django's connection and not pool-borrowed: a pool client can be returned
    to the pool, which silently drops the LISTEN subscription and its events. A
    standalone connection owns its lifetime. Built from the Django 'default'
    database config so it points at the same Postgres as the work connection.
    """
    cfg = connections["default"].settings_dict
    return psycopg.connect(
        dbname=cfg.get("NAME") or None,
        user=cfg.get("USER") or None,
        password=cfg.get("PASSWORD") or None,
        host=cfg.get("HOST") or None,
        port=str(cfg["PORT"]) if cfg.get("PORT") else None,
        autocommit=True,
    )


def _parse_payload(payload, logger) -> str | None:
    """Extract experience_id from a NOTIFY payload; None (with a warning) if bad."""
    try:
        data = json.loads(payload or "{}")
    except (TypeError, ValueError) as err:
        logger.warning(
            "consolidation: malformed payload on %s: %s", CONSOLIDATION_CHANNEL, err
        )
        return None
    experience_id = data.get("experience_id") if isinstance(data, dict) else None
    if not isinstance(experience_id, str) or not experience_id:
        logger.warning("consolidation: payload missing experience_id")
        return None
    return experience_id


def _drain_notifications(conn, handle, should_stop, logger) -> None:
    """Process one ~1s batch of notifications, then return so the caller can
    re-check should_stop(). Sequential: each id is fully handled before the next.
    """
    for note in conn.notifies(timeout=1.0):
        experience_id = _parse_payload(note.payload, logger)
        if experience_id is not None:
            try:
                handle(experience_id)
            except Exception:  # noqa: BLE001 — one bad id can't kill the loop.
                logger.exception(
                    "consolidation: unhandled handler error for %s", experience_id
                )
        if should_stop():
            return


def run_consolidation_listener(
    *,
    handle,
    should_stop,
    on_ready=None,
    logger=None,
    reconnect_delay: float = 1.0,
) -> None:
    """LISTEN on brain_consolidate and dispatch each id to ``handle``.

    Reconnect loop: on any psycopg error (connection drop, DB restart) it logs,
    backs off ``reconnect_delay`` seconds, and reconnects — nothing queued is lost
    because the SQL cron tick re-NOTIFYs still-pending rows and reclaims stale
    in_progress rows. ``on_ready`` fires once per successful LISTEN (tests wait on
    it before NOTIFYing, since NOTIFY only reaches sessions already listening).

    Processing is SEQUENTIAL — one id fully handled before the next. A slow
    extraction blocks the next id, but psycopg buffers inbound NOTIFYs and the
    15-min stale-recovery window re-NOTIFYs anything we fall behind on, so at
    personal-brain volume nothing is dropped. A synchronous loop was chosen over
    fire-and-forget concurrency to match the rest of
    the service layer.
    """
    logger = logger or _logger
    while not should_stop():
        conn = None
        try:
            conn = open_listen_connection()
            conn.execute(f"LISTEN {CONSOLIDATION_CHANNEL}")
            logger.info("consolidation: listening on %s", CONSOLIDATION_CHANNEL)
            if on_ready is not None:
                on_ready()
            while not should_stop():
                # Each drain returns after ~1s so should_stop() is re-checked
                # roughly every second for a responsive shutdown.
                _drain_notifications(conn, handle, should_stop, logger)
        except psycopg.Error as err:
            logger.error(
                "consolidation: listen connection error -> reconnecting in %ss (%s)",
                reconnect_delay,
                err,
            )
            if not should_stop():
                time.sleep(reconnect_delay)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except psycopg.Error:
                    pass
