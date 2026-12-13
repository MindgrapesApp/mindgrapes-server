# ABOUTME: HTTP integration tests for returning to /review after retracting a note opened from it (#160).
# ABOUTME: Real brain.* schema and cascade; a local next lands on the tab with a notice, off-site next is ignored.
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import connection

from openbrain.brain.services.reviews import open_provisional_binding_on_cursor

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("brain_write_txn")]

_VEC = "[" + ",".join(["0.07"] * 1536) + "]"
REVIEW_NEXT = "/review?surface=disambiguations"
NOTICE = 'data-testid="brain-notice"'


@pytest.fixture
def operator(client, brain_write_txn):
    user = get_user_model().objects.create_superuser(
        email="op160@example.com", password="x"
    )
    client.force_login(user)
    return str(user.pk)


def _junk_note(owner):
    """A note with one sole-source claim and one pending guess, so the retract
    cascade has something to close."""
    tag = uuid.uuid4().hex[:8]
    note, entity, claim = (str(uuid.uuid4()) for _ in range(3))
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.experiences (id, content, embedding, owner) "
            "values (%s::uuid, %s, %s::vector, %s)",
            [note, f"Zqjunk note {tag} about nothing", _VEC, owner],
        )
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name) "
            "values (%s::uuid, 'org', %s)",
            [entity, f"Zqreturn {tag}"],
        )
        cur.execute(
            "insert into brain.claims (id, subject_id, predicate, object_literal, "
            "confidence) values (%s::uuid, %s::uuid, 'discussed', %s, 0.9)",
            [claim, entity, f"fact {tag}"],
        )
        cur.execute(
            "insert into brain.claim_sources (claim_id, experience_id, support_kind, "
            "source_confidence, extracted_by) values "
            "(%s::uuid, %s::uuid, 'verbatim', 0.9, 'itest')",
            [claim, note],
        )
        open_provisional_binding_on_cursor(
            cur,
            experience_id=note,
            surface=f"zqreturn {tag} inc",
            field="topics",
            entity_kind="org",
            candidate_entity_id=entity,
            candidate_name=f"Zqreturn {tag}",
            trgm_score=0.7,
            verification_score=0.7,
        )
    return note, tag


def _deleted(note):
    with connection.cursor() as cur:
        cur.execute(
            "select deleted_at is not null from brain.experiences where id = %s::uuid",
            [note],
        )
        return cur.fetchone()[0]


def test_retract_with_local_next_lands_on_the_tab_with_the_notice(client, operator):
    note, tag = _junk_note(operator)
    before = client.get(REVIEW_NEXT).content.decode().lower()
    assert f"zqreturn {tag} inc" in before

    resp = client.post(f"/experience/{note}/delete", {"next": REVIEW_NEXT}, follow=True)

    assert resp.redirect_chain == [(REVIEW_NEXT, 302)]
    body = resp.content.decode()
    notice = body.split(NOTICE)[1].split("</div>")[0]
    assert f"Zqjunk note {tag}" in notice
    assert "1 guess " in notice and "1 claim " in notice
    assert _deleted(note)
    # The guess the retract closed is gone from the tab it returned to.
    assert f"zqreturn {tag} inc" not in body.lower()


def test_retract_over_htmx_redirects_the_client_to_next(client, operator):
    note, _ = _junk_note(operator)
    resp = client.post(
        f"/experience/{note}/delete", {"next": REVIEW_NEXT}, HTTP_HX_REQUEST="true"
    )
    assert resp.status_code == 204
    assert resp["HX-Redirect"] == REVIEW_NEXT


@pytest.mark.parametrize("bad", ["https://evil.example/", "//evil.example"])
def test_retract_ignores_an_off_site_next(client, operator, bad):
    note, _ = _junk_note(operator)

    resp = client.post(f"/experience/{note}/delete", {"next": bad}, follow=True)

    assert resp.redirect_chain == [(f"/experience/{note}", 302)]
    assert NOTICE not in resp.content.decode()
    assert _deleted(note)


def test_retract_without_next_stays_on_the_note(client, operator):
    note, _ = _junk_note(operator)

    resp = client.post(f"/experience/{note}/delete", follow=True)

    assert resp.redirect_chain == [(f"/experience/{note}", 302)]
    assert NOTICE not in resp.content.decode()
    assert _deleted(note)
