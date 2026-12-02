# ABOUTME: Unit tests for the SPACY_MODEL setting that selects the worker's spaCy pipeline.
# ABOUTME: Reloads config.settings.base under a controlled env; no spaCy import needed.

import importlib

import pytest


@pytest.fixture
def reload_base():
    import config.settings.base as base

    yield lambda: importlib.reload(base)
    importlib.reload(base)


def test_spacy_model_defaults_to_trf(monkeypatch, reload_base):
    monkeypatch.delenv("SPACY_MODEL", raising=False)
    assert reload_base().SPACY_MODEL == "en_core_web_trf"


def test_spacy_model_reads_env(monkeypatch, reload_base):
    monkeypatch.setenv("SPACY_MODEL", "en_core_web_sm")
    assert reload_base().SPACY_MODEL == "en_core_web_sm"
