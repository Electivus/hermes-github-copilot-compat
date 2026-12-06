#!/usr/bin/env python3
"""List what in the whole history of every remote branch looks like a secret or private data.

    python3 scripts/audit_history.py [repo-path]

It reads the lines each commit added, the author and committer identities, and the commit messages,
and prints `commit file:line kind text`. It only reports: a person reads each line and decides.
Run `git fetch --all` first. Tokens that tests use on purpose (`gho_fake-...`) show up as findings.
"""

from __future__ import annotations

import re
import subprocess
import sys

PATTERNS = {
    "token": r"(gh[pousr]_[A-Za-z0-9_-]{8,}|github_pat_[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}"
             r"|xox[baprs]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)",
    "secret-assignment": r"(?i)(token|secret|password|passwd|api[_-]?key|authorization)[\"']?\s*[:=]\s*[\"'][^\"'\s]{12,}[\"']",
    "bearer": r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{16,}",
    "email": r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    "local-path": r"(/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+|/private/var|/var/folders)",
    "host": r"(?i)([A-Za-z0-9-]+\.(local|lan|internal|corp|intra)\b|macbook|ngrok|tailscale"
            r"|\b(10|192\.168)\.\d+\.\d+(\.\d+)?\b|\b172\.(1[6-9]|2\d|3[01])\.\d+\.\d+)",
    "account-id": r"(?i)(account[_-]?id|org[_-]?id|user[_-]?id|tenant|login)[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9-]{6,}",
    "customer": r"(?i)(ntt\s*data|nttdata|cliente|customer|00D[A-Za-z0-9]{12})",
}
COMPILED = {kind: re.compile(rx) for kind, rx in PATTERNS.items()}


def git(repo: str, *args: str) -> str:
    done = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, errors="replace", check=True)
    return done.stdout


def scan(line: str):
    for kind, rx in COMPILED.items():
        if rx.search(line):
            yield kind


def main() -> int:
    repo = sys.argv[1] if len(sys.argv) > 1 else "."
    refs = [r for r in git(repo, "for-each-ref", "--format=%(refname)", "refs/remotes").split() if not r.endswith("/HEAD")]
    commits = git(repo, "rev-list", *refs).split()
    print(f"# {len(commits)} commits on {', '.join(refs)}")
    for commit in commits:
        short = commit[:7]
        who = git(repo, "show", "-s", "--format=%an <%ae> | %cn <%ce>", commit).strip()
        print(f"{short} <identity> identity {who}")
        for number, line in enumerate(git(repo, "show", "-s", "--format=%B", commit).splitlines(), 1):
            for kind in scan(line):
                print(f"{short} <message>:{number} {kind} {line.strip()[:140]}")
        path, number = "?", 0
        for line in git(repo, "show", "--format=", "-p", "-U0", "--no-color", "--no-renames", commit).splitlines():
            if line.startswith("+++ "):
                path = line[6:] if line.startswith("+++ b/") else line[4:]
            elif line.startswith("@@"):
                number = int(re.search(r"\+(\d+)", line).group(1)) - 1
            elif line.startswith("+"):
                number += 1
                for kind in scan(line[1:]):
                    print(f"{short} {path}:{number} {kind} {line[1:].strip()[:140]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
