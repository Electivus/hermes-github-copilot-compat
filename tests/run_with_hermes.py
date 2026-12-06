"""Run the tests with a Hermes checkout's providers and agent importable, through Hermes' own interpreter.

    HERMES_AGENT_SRC=<hermes-agent checkout> PYTEST_SITE=<site-packages that holds pytest> \\
        <the Python Hermes runs on> -I tests/run_with_hermes.py [pytest arguments]

Hermes imports its providers only from its managed environment, so this script lets that bootstrap pick the
interpreter and then adds the pytest directory at the end of ``sys.path``, behind everything Hermes ships.
Without these variables, ``python -m pytest`` runs the offline tests and skips the Hermes ones.
"""

import os
import sys

source = os.environ["HERMES_AGENT_SRC"]
site = os.environ["PYTEST_SITE"]
sys.path.insert(0, source)
import hermes_bootstrap  # noqa: E402,F401  (re-executes this script under Hermes' managed environment)

sys.path.append(site)
import pytest  # noqa: E402

sys.exit(pytest.main(sys.argv[1:] or ["tests"]))
