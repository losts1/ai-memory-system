"""A typo in a NEO4J_* tuning variable must not make the package unimportable.

`ai_memory._config` parses these at import time, so a bad value used to raise a
`ValueError` before any CLI command, script or test could run — the same failure class
as the `AI_MEMORY_CONNECTION_ACQUISITION_TIMEOUT` bug fixed earlier, one scope wider
(module level, so unrecoverable by the caller).
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.resolve()


def test_env_number_reads_a_good_value():
    from ai_memory._config import _env_number

    assert _env_number("X_TEST_NUM", 50, int, env={"X_TEST_NUM": "7"}) == 7
    assert _env_number("X_TEST_NUM", 30.0, float, env={"X_TEST_NUM": "2.5"}) == 2.5


def test_env_number_uses_the_default_when_unset():
    from ai_memory._config import _env_number

    assert _env_number("X_TEST_NUM", 50, int, env={}) == 50
    assert _env_number("X_TEST_NUM", 30.0, float, env={}) == 30.0


def test_env_number_falls_back_and_warns_on_a_typo(caplog):
    from ai_memory._config import _env_number

    with caplog.at_level("WARNING"):
        assert _env_number("X_TEST_NUM", 50, int, env={"X_TEST_NUM": "fifty"}) == 50
    assert "X_TEST_NUM" in caplog.text
    assert "fifty" in caplog.text


@pytest.mark.parametrize(
    "var",
    ["NEO4J_MAX_POOL_SIZE", "NEO4J_MAX_CONNECTION_LIFETIME", "NEO4J_QUERY_TIMEOUT_S"],
)
def test_package_still_imports_with_a_typo_in_a_tuning_var(var):
    """The real regression: `import ai_memory._config` must survive a bad value and
    fall back to the documented defaults."""
    env = dict(os.environ)
    env[var] = "not-a-number"
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import ai_memory._config as c; "
            "print(c._DEFAULT_POOL_SIZE, c._DEFAULT_CONNECTION_LIFETIME, c._DEFAULT_QUERY_TIMEOUT)",
        ],
        env=env,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["50", "3600", "30.0"]
