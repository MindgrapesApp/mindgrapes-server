# ABOUTME: Seeding, login and cleanup helpers for brain e2e tests that run against the dev Postgres.
# ABOUTME: Rows are committed so the browser sees them; cleanup deletes only what was seeded.
import random
import string
import uuid

from django.conf import settings
from django.contrib.auth import (
    BACKEND_SESSION_KEY,
    HASH_SESSION_KEY,
    SESSION_KEY,
    get_user_model,
)
from django.contrib.sessions.backends.db import SessionStore
from django.db import connection

# A fixed, non-constant direction: cosine distance 0 to itself, and not parallel
# to the constant-valued vectors other test seeds use.
SEED_VECTOR = [((i * 7919) % 13 - 6) / 10 or 0.05 for i in range(1536)]
_SEED_VECTOR_LITERAL = "[" + ",".join(str(v) for v in SEED_VECTOR) + "]"

EMBED_FN = "openbrain.tests.e2e.brain_fixtures.seed_embedding"


def seed_embedding(text):
    return list(SEED_VECTOR)


def make_token():
    """One lowercase alphabetic word, so websearch_to_tsquery keeps it whole."""
    return "bulkretract" + "".join(random.choices(string.ascii_lowercase, k=12))


def create_member(token):
    return get_user_model().objects.create_user(email=f"{token}@e2e.example.net")


def login_session(user):
    """A logged-in session for user, without the passkey ceremony."""
    session = SessionStore()
    session[SESSION_KEY] = str(user.pk)
    session[BACKEND_SESSION_KEY] = settings.AUTHENTICATION_BACKENDS[0]
    session[HASH_SESSION_KEY] = user.get_session_auth_hash()
    session.create()
    return session.session_key


def seed_experience(owner, token, visibility="private", n=0):
    """Insert one committed experience the consolidation worker will skip."""
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences "
            "(id, content, embedding, owner, visibility, consolidation_status) "
            "values (%s::uuid, %s, %s::vector, %s, %s::brain.visibility, 'complete')",
            [
                eid,
                f"{token} e2e bulk retract seed {n}",
                _SEED_VECTOR_LITERAL,
                owner,
                visibility,
            ],
        )
    return eid


def mark_superseded(experience_id, by_id):
    with connection.cursor() as cur:
        cur.execute(
            "update brain.experiences set superseded_by = %s::uuid where id = %s::uuid",
            [by_id, experience_id],
        )


def is_retracted(experience_id):
    with connection.cursor() as cur:
        cur.execute(
            "select deleted_at is not null from brain.experiences where id = %s::uuid",
            [experience_id],
        )
        return cur.fetchone()[0]


def cleanup(experience_ids, session_key, user, token):
    """Delete exactly what a test seeded, children first, and nothing else.

    Each phase runs even if an earlier one raised; the first error is re-raised
    at the end so a failed delete is never silent.
    """
    errors = []
    for phase in (
        lambda: _delete_seeded_rows(experience_ids, token),
        lambda: session_key and SessionStore(session_key=session_key).delete(),
        lambda: user is not None and user.delete(),
    ):
        try:
            phase()
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise errors[0]


def _delete_seeded_rows(experience_ids, token):
    with connection.cursor() as cur:
        # Fallback for a row committed before its id was tracked: the content
        # starts with this test's unique token, so nothing else can match.
        cur.execute(
            "select id::text from brain.experiences where content like %s",
            [f"{token} %"],
        )
        ids = sorted(set(experience_ids) | {r[0] for r in cur.fetchall()})
        if not ids:
            return
        cur.execute(
            "select cs.claim_id::text from brain.claim_sources cs "
            "where cs.experience_id = any(%s::uuid[]) "
            "and not exists (select 1 from brain.claim_sources o "
            "where o.claim_id = cs.claim_id "
            "and o.experience_id <> all(%s::uuid[]))",
            [ids, ids],
        )
        claim_ids = [r[0] for r in cur.fetchall()]
        cur.execute(
            "delete from brain.correction_events where target_id = any(%s::uuid[])",
            [ids + claim_ids],
        )
        if claim_ids:
            cur.execute(
                "delete from brain.claims where id = any(%s::uuid[])", [claim_ids]
            )
        cur.execute(
            "update brain.experiences set superseded_by = null "
            "where id = any(%s::uuid[])",
            [ids],
        )
        cur.execute("delete from brain.experiences where id = any(%s::uuid[])", [ids])
