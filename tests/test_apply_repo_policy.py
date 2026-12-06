"""The policy applier skips the push ruleset on a public repository, where GitHub does not accept it."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "apply_repo_policy.py"


@pytest.fixture
def applier():
    spec = importlib.util.spec_from_file_location("apply_repo_policy", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_applier(applier, monkeypatch, visibility):
    calls = []

    def fake_gh(method, path, body=None, *, dry=False):
        calls.append((method, path, body))
        if method == "GET" and path.endswith("/rulesets?includes_parents=false&targets=branch,tag,push&per_page=100"):
            return []
        if method == "GET":
            return {"visibility": visibility}
        return None

    monkeypatch.setattr(applier, "gh", fake_gh)
    monkeypatch.setattr(sys, "argv", ["apply_repo_policy.py", "Electivus/example"])
    assert applier.main() == 0
    return [body["target"] for method, path, body in calls if method == "POST" and path.endswith("/rulesets")]


def test_public_repository_gets_no_push_ruleset(applier, monkeypatch):
    assert run_applier(applier, monkeypatch, "public") == ["branch", "tag"]


def test_private_repository_still_gets_the_push_ruleset(applier, monkeypatch):
    assert run_applier(applier, monkeypatch, "private") == ["branch", "tag", "push"]
