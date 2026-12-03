# ABOUTME: Integration test for the consolidation worker started without spaCy.
# ABOUTME: Runs in the web container, which deliberately has no spaCy installed.
import importlib.util
from io import StringIO

import pytest
from django.core.management import call_command

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        importlib.util.find_spec("spacy") is not None,
        reason="only meaningful where spaCy is absent",
    ),
]


def test_worker_exits_cleanly_when_spacy_is_missing():
    err = StringIO()
    with pytest.raises(SystemExit) as exc:
        call_command("run_consolidation", "--skip-boot-gate", stderr=err)
    assert exc.value.code == 1
    assert "[nlp] FATAL" in err.getvalue()
