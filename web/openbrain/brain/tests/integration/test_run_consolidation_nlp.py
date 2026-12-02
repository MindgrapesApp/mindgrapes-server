# ABOUTME: Integration test for the consolidation worker's spaCy startup path.
# ABOUTME: Skips when spaCy is absent; runs in the consolidation (worker) container.
from io import StringIO

import pytest

pytest.importorskip("spacy", reason="spaCy is only installed in the worker image")

from django.core.management import call_command  # noqa: E402
from django.test import override_settings  # noqa: E402

pytestmark = pytest.mark.integration


@override_settings(SPACY_MODEL="en_core_web_nonexistent")
def test_worker_exits_when_model_missing(brain_db):
    err = StringIO()
    with pytest.raises(SystemExit) as exc:
        call_command("run_consolidation", "--skip-boot-gate", stderr=err)
    assert exc.value.code == 1
    assert "en_core_web_nonexistent" in err.getvalue()
