# Going public

Steps for the day the repository changes from private to public. Run them in order. The visibility change is the last one and is a maintainer decision.

`R=Electivus/hermes-github-copilot-compat`, and `gh` must be logged in as an admin of it.

## State already in place while private

- The `main` ruleset, once the policy is applied (step 6), needs a pull request and the `test` and `check-forbidden` checks. It allows squash merges only, keeps history linear, and forbids force-push and deletion. Nobody can bypass it. Until step 6, the live rule requires only `test`.
- The tag ruleset forbids moving or deleting `v*` tags.
- The push ruleset (`Block secrets and runtime files`) blocks `.env` files, databases, keys and files over 1 MB. GitHub turns push rulesets off when a private repository becomes public, so this one stops protecting the repository at the change (see step 10).
- Dependabot alerts and security updates are on. `.github/dependabot.yml` covers GitHub Actions and pip.
- `.github/repository-policy.json` holds these rules. `python3 scripts/apply_repo_policy.py $R --dry-run` shows what it would change, and without `--dry-run` it applies them again. It never changes visibility. It still tries to apply the push ruleset, which a public repository does not accept, so run it only while the repository is private, and never after the change (see step 10).

## Before the change

1. Merge the open pull requests that carry the code, so the audit covers what will be public.
2. Audit the whole history again:
   ```bash
   git fetch --all --prune
   python3 scripts/audit_history.py .
   ```
   Read every line. The tokens in `tests/` are made-up placeholders on purpose. Anything else (a real token, a home path, a host name, a customer name) means stop and decide whether to rewrite history before opening. The author e-mail of the commits is public once the repository is.
3. Read `README.md` as a stranger: no private path, no internal host, install command correct, status line true.
4. Check that the manual `hermes` job exposes nothing: `gh secret list -R $R` and `gh variable list -R $R` are empty, and `.github/workflows/ci.yml` has `permissions: contents: read`, `persist-credentials: false` on every checkout, and no `secrets.` reference. The `hermes` job runs only on `workflow_dispatch`, which needs write access.

5. Review the Actions history, because the runs and their logs become public with the repository. List them, read the logs of anything unusual, and delete a run that should not be public (`gh run delete <id> -R $R`):
   ```bash
   gh run list -R $R --limit 200 --json databaseId,workflowName,event,headBranch,conclusion,createdAt,url
   gh api repos/$R/actions/artifacts --jq '.total_count'
   gh run view <id> -R $R --log
   ```
   The audit in step 2 does not cover Actions logs, tags or pull request text.

6. Still private, with this pull request merged into `main`: apply the policy, which makes `check-forbidden` a required check of `main`. This is what replaces the push ruleset, so do not skip it.
   ```bash
   python3 scripts/apply_repo_policy.py $R
   ```
   Then read the effective rules of `main` ([endpoint](https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch)) and list the required checks:
   ```bash
   gh api repos/$R/rules/branches/main --jq '.[]|select(.type=="required_status_checks").parameters.required_status_checks[].context'
   ```
   It must print both `test` and `check-forbidden`. If either is missing, stop: do not change the visibility until it is fixed.

## Last step before opening

Only after step 6 showed both checks:

```bash
gh repo edit $R --visibility public --accept-visibility-change-consequences
```

## Right after the change

These need a public repository, and the API refuses them while it is private. Do 7 to 10 in this order, and do not announce the repository until they are done.

7. Private vulnerability reporting first, because `SECURITY.md` and the issue chooser point to it:
   ```bash
   gh api -X PUT repos/$R/private-vulnerability-reporting
   gh api repos/$R/private-vulnerability-reporting --jq .enabled
   ```
   The second command must print `true` ([endpoint](https://docs.github.com/en/rest/repos/repos#check-if-private-vulnerability-reporting-is-enabled-for-a-repository)). Then open `https://github.com/Electivus/hermes-github-copilot-compat/security/advisories/new` in a private window, signed in as a user who is not an admin, and see that the report form works.
8. Make fork pull requests wait for approval before their workflows run:
   ```bash
   gh api -X PUT repos/$R/actions/permissions/fork-pr-contributor-approval -f approval_policy=all_external_contributors
   ```
9. Secret scanning and push protection:
   ```bash
   gh api -X PATCH repos/$R \
     -f 'security_and_analysis[secret_scanning][status]=enabled' \
     -f 'security_and_analysis[secret_scanning_push_protection][status]=enabled' \
     -f 'security_and_analysis[secret_scanning_non_provider_patterns][status]=enabled'
   ```
   Validity checks are separate and optional: `secret_scanning_validity_checks` is [not in the documented PATCH body](https://docs.github.com/en/rest/repos/repos#update-a-repository), and partner validity checks [need GitHub Secret Protection](https://docs.github.com/en/code-security/how-tos/secure-your-secrets/customize-leak-detection/enable-validity-checks). Turn them on in the repository's Settings, Advanced Security, only if the plan has it.
10. Check the rulesets. GitHub [disables push rulesets when a private repository becomes public](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/managing-repository-settings/setting-repository-visibility#changing-from-private-to-public), and they cannot be turned on again there: [push rulesets exist only in private and internal repositories](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets#push-rulesets). So do not run `scripts/apply_repo_policy.py` again (with or without `--dry-run`: it would try to recreate the push ruleset and fail) and do not use the Settings page to bring it back. The `check-forbidden` job of CI replaces it: it fails a pull request that adds a `.env` file, a database, a `*.pem`, `*.key`, `*.p12` or `*.pfx` file, or a file over 1 MiB. It runs on pull requests, on pushes to `main` and on a manual run of the workflow, and step 6 made it required. Secret scanning and push protection (step 9) cover the secrets themselves. Check all of it, then drop the dead ruleset:
    ```bash
    gh api repos/$R/rulesets --jq '.[]|"\(.name) \(.target) \(.enforcement)"'
    gh api repos/$R/rules/branches/main --jq '.[]|select(.type=="required_status_checks").parameters.required_status_checks[].context'
    gh api repos/$R --jq '.security_and_analysis|"\(.secret_scanning.status) \(.secret_scanning_push_protection.status)"'
    ```
    `Protect default branch` and `Protect release tags` must say `active`, the contexts must include `test` and `check-forbidden`, and the last line must print `enabled enabled`. `Block secrets and runtime files` (target `push`) is expected to say `disabled`, or to be missing. If it is still listed, delete it ([endpoint](https://docs.github.com/en/rest/repos/rules#delete-a-repository-ruleset)):
    ```bash
    ID=$(gh api repos/$R/rulesets --jq '.[]|select(.name=="Block secrets and runtime files").id')
    test -n "$ID" && gh api -X DELETE repos/$R/rulesets/$ID
    ```
    A push of such a file to a branch is no longer refused by GitHub; it is caught on the pull request, and a secret in it by push protection. Direct pushes to `main` are already closed by the `main` ruleset.
11. Optional: CodeQL default setup, free on public repositories:
   ```bash
   gh api -X PATCH repos/$R/code-scanning/default-setup -f state=configured -f 'languages[]=python' -f 'languages[]=actions'
   ```
