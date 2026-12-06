"""Installing this plugin next to the built-in ``copilot`` provider changes neither one, in any load order.

Hermes answers some questions by the endpoint's host, not by the provider's name: the Responses quirks and
the reasoning issuer (``agent/codex_responses_adapter.py``), the reasoning payload of the endpoint
(``agent/reasoning_params.py``) and the reasoning carriers (``agent/reasoning_carriers.py``) all ask
``providers.profile_for_host``, which takes the first registered profile that claims the host. Each test
lays out a throwaway Hermes home with both plugins in one of the orders Hermes loads them in and asks a fresh
process. The built-in provider is the stand-in in ``tests/standin_github_copilot``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest
from conftest import FAKE_PAT, ROOT

pytest.importorskip("providers", reason="needs a Hermes checkout: tests/run_with_hermes.py")

TESTS = ROOT / "tests"
PLUGIN_FILES = ("__init__.py", "plugin.yaml", *(p.name for p in ROOT.glob("*.py") if p.name != "__init__.py"))
LAYOUTS = {
    # Both cloned flat by `hermes plugins install`: sorted by directory name, the built-in one first.
    "copilot first": {"github-copilot": "plugins/github-copilot", "compat": "plugins/github-copilot-compat"},
    # This plugin in plugins/model-providers, which Hermes scans before the flat directory.
    "compat first": {"github-copilot": "plugins/github-copilot", "compat": "plugins/model-providers/github-copilot-compat"},
}


def lay_out(home, layout):
    shutil.copytree(TESTS / "standin_github_copilot", home / layout["github-copilot"])
    target = home / layout["compat"]
    target.mkdir(parents=True)
    for name in PLUGIN_FILES:
        shutil.copy(ROOT / name, target / name)


def ask(tmp_path, layout):
    home = tmp_path / "hermes"
    lay_out(home, LAYOUTS[layout])
    env = {
        "PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "HERMES_HOME": str(home), "TMPDIR": str(tmp_path),
        "HERMES_AGENT_SRC": os.environ["HERMES_AGENT_SRC"], "COPILOT_GITHUB_TOKEN": FAKE_PAT,
        # The packages Hermes' bootstrap put on this process's path (its managed environment).
        "PYTHONPATH": os.pathsep.join(p for p in sys.path if p),
    }
    done = subprocess.run([sys.executable, str(TESTS / "coexistence_probe.py")], env=env, capture_output=True,
                          text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_the_builtin_copilot_keeps_its_own_answers(tmp_path, layout):
    copilot = ask(tmp_path, layout)["copilot"]

    assert copilot["host_profile"] == copilot["carriers_profile"] == "copilot"
    assert copilot["issuer"] == "github_responses"
    assert copilot["reasoning"] == {"effort": "rounded-by-the-copilot-stand-in"}
    assert "github-copilot-compat" not in copilot["header_profiles"]


@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_this_provider_keeps_its_own_answers(tmp_path, layout):
    result = ask(tmp_path, layout)
    compat = result["compat"]

    assert result["registered"] == ["copilot", "github-copilot-compat"]
    assert compat["host_profile"] == compat["carriers_profile"] == "github-copilot-compat"
    assert compat["issuer"] == "github_copilot_compat_ws"
    assert compat["reasoning"] is None
    assert compat["header_profiles"] == ["github-copilot-compat"]
