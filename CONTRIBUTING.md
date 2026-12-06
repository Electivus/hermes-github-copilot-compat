# Contributing

## Run the tests

The offline tests need no Hermes, no token and no network beyond a loopback fake Copilot:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
```

This is the `test` job of CI. It installs `requirements-dev.txt` (there is no `pyproject.toml` or lock file) and runs on every pull request and on every push to `main`, not on pushes to other branches. A pull request cannot merge without it.

The `check-forbidden` job runs `python3 scripts/check_forbidden.py`. It fails when a tracked file is a `.env` file, a database (`*.db`, `*.sqlite`, `*.sqlite3`), a `*.pem`, `*.key`, `*.p12` or `*.pfx` file, or is over 1 MiB. Run the same command before you push. It is a required check too.

The `hermes` job loads the plugin into a real Hermes at a pinned commit, with fake credentials. It runs only by hand: Actions, CI, Run workflow. It is not a required check. The README's Development section says how to run the same tests locally.

Never put a real token in a test, a fixture or an issue.

## Commits and pull requests

- Open a pull request against `main`. `main` takes pull requests only, and merges are squash merges.
- Use a [Conventional Commits](https://www.conventionalcommits.org/) title: `type(scope): subject`, such as `fix(wire): refuse a token Copilot does not take`.
- Say why in the pull request, and what you ran. Keep one concern per pull request.
- Add or change a test with every behavior change.

## Reporting problems

Use the issue templates. For a vulnerability, follow [SECURITY.md](SECURITY.md) and do not file an issue. Never paste a token or a request or response body in a report.
