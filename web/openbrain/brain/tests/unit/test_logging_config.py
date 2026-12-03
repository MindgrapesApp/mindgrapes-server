# ABOUTME: Unit tests for the LOGGING settings that make openbrain INFO/DEBUG lines reach stdout.
# ABOUTME: Covers the default level, the LOG_LEVEL override, and leaving uvicorn's loggers enabled (#130).

import logging
import os
import subprocess
import sys
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parents[4]


def _run_django(snippet, **env_overrides):
    env = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "config.settings.test",
        **env_overrides,
    }
    script = "import logging, django\n" + snippet
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=WEB_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def test_openbrain_loggers_default_to_info_with_one_stream_handler():
    child = logging.getLogger("openbrain.brain.consolidation")
    assert child.getEffectiveLevel() == logging.INFO

    handlers = logging.getLogger("openbrain").handlers
    assert len(handlers) == 1
    assert isinstance(handlers[0], logging.StreamHandler)


def test_log_level_env_var_sets_openbrain_level():
    level = _run_django(
        "django.setup()\n"
        "print(logging.getLevelName(logging.getLogger('openbrain').level))\n",
        LOG_LEVEL="DEBUG",
    )
    assert level == "DEBUG"


def test_existing_uvicorn_logger_stays_enabled_after_setup():
    disabled = _run_django(
        "uvicorn_logger = logging.getLogger('uvicorn')\n"
        "django.setup()\n"
        "print(uvicorn_logger.disabled)\n"
    )
    assert disabled == "False"
