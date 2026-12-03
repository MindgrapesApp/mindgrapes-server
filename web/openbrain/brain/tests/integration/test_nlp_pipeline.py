# ABOUTME: Integration tests for the spaCy adapter and the live-entity name matcher.
# ABOUTME: Skips when spaCy is absent; runs in the consolidation (worker) container.
import uuid

import pytest

pytest.importorskip("spacy", reason="spaCy is only installed in the worker image")

from django.conf import settings  # noqa: E402
from django.db import connection  # noqa: E402

from openbrain.brain.nlp.pipeline import (  # noqa: E402
    KnownNames,
    ModelNotInstalled,
    db_reviewer,
    load_known_names,
    load_pipeline,
    make_reviewer,
    parse,
)

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def nlp():
    return load_pipeline(settings.SPACY_MODEL)


@pytest.fixture(scope="module")
def acme(nlp):
    return KnownNames(nlp, [("org", "Acme")])


def test_reviewer_repairs_reconnect_phrase(nlp, acme):
    text = "Need to reconnect with Dana at Acme after the process concludes."
    verdict = make_reviewer(nlp, text, acme)("reconnect with Dana", "person")
    assert verdict.action == "repair"
    assert verdict.surface == "Dana"


def test_known_lowercase_name_hits_entity_ruler(nlp, acme):
    verdict = make_reviewer(nlp, "met the acme team", acme)("acme", "org")
    assert verdict.action == "keep"
    assert not verdict.flagged


def test_missing_model_raises():
    with pytest.raises(ModelNotInstalled):
        load_pipeline("en_core_web_nonexistent")


def _seed(kind, name, aliases=(), merged_into=None):
    eid = str(uuid.uuid4())
    with connection.cursor() as cur:
        cur.execute(
            "insert into brain.entities (id, kind, canonical_name, aliases, merged_into) "
            "values (%s::uuid, %s::brain.entity_kind, %s, %s::text[], %s::uuid)",
            [eid, kind, name, list(aliases), merged_into],
        )
    return eid


def test_load_known_names_returns_live_names_and_aliases(brain_write_txn):
    live = _seed("person", "Dana Zztest", ["Dani Zztest"])
    _seed("org", "Acme Zzmerged", ["Acme Zzalias"], merged_into=live)
    _seed("concept", "Zzconcept")
    with connection.cursor() as cur:
        names = load_known_names(cur)
    assert ("person", "Dana Zztest") in names
    assert ("person", "Dani Zztest") in names
    assert not any("Zzmerged" in n or "Zzalias" in n for _, n in names)
    assert not any(n == "Zzconcept" for _, n in names)
    assert len(names) == len(set(names))


def test_known_name_keeps_the_ner_label(nlp):
    known = KnownNames(nlp, [("person", "Barack Obama")])
    tokens = parse(nlp, "I had lunch with Barack Obama yesterday.", known)
    obama = next(t for t in tokens if t.text == "Obama")
    assert obama.known
    assert obama.ent_type == "PERSON"


def test_refresh_makes_new_names_known(nlp):
    known = KnownNames(nlp, [])
    text = "met the zzfoo labs team"
    assert not any(t.known for t in parse(nlp, text, known))
    assert known.refresh([("org", "Zzfoo Labs")])
    assert [t.text for t in parse(nlp, text, known) if t.known] == ["zzfoo", "labs"]
    assert not known.refresh([("org", "Zzfoo Labs")])


def test_db_reviewer_picks_up_entities_created_after_startup(nlp, brain_write_txn):
    known = KnownNames(nlp, [])
    review = db_reviewer(nlp, known, connection.cursor)
    _seed("org", "Zzbar Collective")
    review("Donated to Zzbar Collective today")
    assert ("org", "Zzbar Collective") in known.names


def test_sentence_start_is_marked(nlp):
    tokens = parse(nlp, "Head to Boston. Then call Rob.", KnownNames(nlp, []))
    starts = [t.text for t in tokens if t.sent_start]
    assert starts[:2] == ["Head", "Then"]
